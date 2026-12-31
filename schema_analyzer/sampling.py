"""Which documents a snapshot reads (PRD §3.4, "Which documents are read").

Every sampled read used to take the first documents ArangoDB returns (``FOR d IN c
LIMIT n``): storage order, roughly oldest first. ArangoDB 4.0 adds
``COLLECTION_SAMPLE(collection, n, seed)``, ``n`` keys drawn uniformly from the whole
collection, the same keys for the same documents and seed. A :class:`Sampler` decides
once per snapshot whether the server has it, draws each collection's keys once, and
records what it did for ``metadata.sampling``.

The server is asked, not its version read: one ``COLLECTION_SAMPLE`` call at the start
of the snapshot. Without the function (every 3.x release) each read is the first
documents, exactly as before, and the snapshot is unchanged.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, Literal

from ._arango import aql_execute
from .defaults import DEFAULT_SAMPLING_SEED
from .errors import SchemaAnalyzerError

if TYPE_CHECKING:
    from arango.database import StandardDatabase

logger = logging.getLogger(__name__)

#: ``analysisOptions.sampling``: ``auto`` samples where the server can, ``first`` reads
#: the first documents on any server.
SAMPLING_MODES: tuple[str, ...] = ("auto", "first")

#: ArangoDB's "unknown function" AQL error: the server has no ``COLLECTION_SAMPLE``.
UNKNOWN_FUNCTION_ERROR = 1540

_SEED = re.compile(r"[0-9]{1,20}")
_U64_MAX = 2**64 - 1

#: The capability probe. ``IS_ARRAY`` makes a real answer one ``true`` row, which no
#: stand-in that answers every query with nothing can give.
_PROBE = "RETURN IS_ARRAY(COLLECTION_SAMPLE(@@c, 0, @seed))"
#: One collection's draw: ``n`` bare ``_key`` strings. A smaller ``n`` with the same
#: seed is a prefix of a larger one, so every read takes a prefix of one draw.
_DRAW = "RETURN COLLECTION_SAMPLE(@@c, @n, @seed)"


def normalize_seed(seed: Any) -> str:
    """The seed as the server takes it: decimal digits, an unsigned 64-bit integer.

    ``None`` is :data:`DEFAULT_SAMPLING_SEED`. Leading zeros are dropped, so ``"007"``
    and ``"7"`` (one draw on the server) are one seed in the cache key too.
    """
    if seed is None:
        return DEFAULT_SAMPLING_SEED
    if isinstance(seed, str) and _SEED.fullmatch(seed) and int(seed) <= _U64_MAX:
        return str(int(seed))
    raise SchemaAnalyzerError(
        f"sampling seed must be a string of decimal digits up to {_U64_MAX}, got {seed!r}",
        code="INVALID_ARGUMENT",
    )


def _server_version(db: StandardDatabase, quiet: bool = False) -> str | None:
    """The ArangoDB version string, as provenance; ``None`` when the handle cannot say."""
    try:
        version = db.version()
    except Exception as exc:  # noqa: BLE001 - provenance only, never fails a snapshot
        logger.debug("could not read the server version: %s", type(exc).__name__ if quiet else exc)
        return None
    return version if isinstance(version, str) and version else None


class Sampler:
    """The document choice for one snapshot: random where the server can, else first.

    Built from the caller's options, then :meth:`start`-ed by the snapshot, which
    probes the server. :meth:`keys` gives a collection's draw (``None``: read its first
    documents); :meth:`report` is ``metadata.sampling``.
    """

    def __init__(self, mode: Any = "auto", seed: Any = None) -> None:
        if mode is None:
            mode = "auto"
        if mode not in SAMPLING_MODES:
            raise SchemaAnalyzerError(
                f"sampling must be one of {', '.join(SAMPLING_MODES)}, got {mode!r}", code="INVALID_ARGUMENT"
            )
        self.mode: str = mode
        self.seed: str = normalize_seed(seed)
        self.method: Literal["random", "first"] = "first"
        self.fallback_reason: str | None = None
        self.fallback_collections: list[str] = []
        self.server_version: str | None = None
        self.started = False
        # Under a consent declaration (issue #70) an error is described by its type only,
        # in logs and in ``fallback_reason``: a server message could repeat a withheld name.
        # The snapshot sets it before :meth:`start`.
        self.quiet = False
        self._draw_size = 0
        self._draws: dict[str, list[str] | None] = {}

    @property
    def random(self) -> bool:
        return self.method == "random"

    def start(self, db: StandardDatabase, probe_collection: str | None, *, draw_size: int) -> None:
        """Read the server version and, under ``auto``, probe for ``COLLECTION_SAMPLE``.

        *probe_collection* is any collection the snapshot reads (``None`` when there
        is none, and so nothing to sample). *draw_size* is the most documents any read
        of one collection takes, so each collection is drawn once.
        """
        self.started = True
        self.server_version = _server_version(db, self.quiet)
        self._draw_size = draw_size
        if self.mode != "auto":
            return
        if probe_collection is None:
            self.fallback_reason = "no collections to sample"
            return
        try:
            rows = list(aql_execute(db, _PROBE, bind_vars={"@c": probe_collection, "seed": self.seed}))
        except Exception as exc:  # noqa: BLE001 - any failure means first documents
            if getattr(exc, "error_code", None) == UNKNOWN_FUNCTION_ERROR:
                self.fallback_reason = "COLLECTION_SAMPLE is not available on this server"
            else:
                self.fallback_reason = f"COLLECTION_SAMPLE probe failed: {self._describe(exc)}"
                logger.warning("random sampling unavailable, reading first documents: %s", self._describe(exc))
            return
        if rows != [True]:
            self.fallback_reason = "COLLECTION_SAMPLE probe gave an unexpected answer"
            return
        self.method = "random"

    def _describe(self, exc: BaseException) -> str:
        return type(exc).__name__ if self.quiet else str(exc)

    def keys(self, db: StandardDatabase, collection: str, n: int) -> list[str] | None:
        """The first *n* keys of *collection*'s draw, or ``None`` to read its first documents.

        ``None`` throughout without random sampling, and for a collection whose draw
        failed: it falls back on its own, with a warning, and is reported.
        """
        if not self.random:
            return None
        if collection not in self._draws:
            drawn: list[str] | None
            try:
                rows = list(
                    aql_execute(
                        db,
                        _DRAW,
                        bind_vars={"@c": collection, "n": max(self._draw_size, n), "seed": self.seed},
                    )
                )
                drawn = rows[0] if rows else None
                if not isinstance(drawn, list) or not all(isinstance(k, str) for k in drawn):
                    raise ValueError(f"unexpected answer {type(drawn).__name__}")
            except Exception as exc:  # noqa: BLE001 - this collection reads first documents
                logger.warning("could not sample %s, reading its first documents: %s", collection, self._describe(exc))
                self.fallback_collections.append(collection)
                drawn = None
            self._draws[collection] = drawn
        drawn = self._draws[collection]
        return None if drawn is None else drawn[:n]

    def snapshot_block(self) -> dict[str, Any] | None:
        """What the snapshot records, so a random snapshot never shares a fingerprint
        (and so a cache key) with a first-documents one. ``None`` without random
        sampling: such a snapshot is exactly what it was before sampling existed."""
        if not self.random:
            return None
        block: dict[str, Any] = {"method": "random", "seed": self.seed}
        if self.fallback_collections:
            block["fallback_collections"] = sorted(self.fallback_collections)
        return block

    def report(self) -> dict[str, Any]:
        """``metadata.sampling``: the method, the seed with ``random``, and any fallback."""
        out: dict[str, Any] = {"method": self.method}
        if self.random:
            out["seed"] = self.seed
            if self.fallback_collections:
                out["fallbackCollections"] = sorted(self.fallback_collections)
        elif self.fallback_reason:
            out["fallbackReason"] = self.fallback_reason
        return out


def report_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """``metadata.sampling`` for a snapshot taken without a :class:`Sampler` at hand."""
    block = snapshot.get("sampling") if isinstance(snapshot, dict) else None
    if isinstance(block, dict) and block.get("method") == "random":
        out: dict[str, Any] = {"method": "random", "seed": block.get("seed")}
        if block.get("fallback_collections"):
            out["fallbackCollections"] = list(block["fallback_collections"])
        return out
    return {"method": "first"}
