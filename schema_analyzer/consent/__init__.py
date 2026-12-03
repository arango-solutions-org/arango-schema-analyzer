"""Source-owner consent declarations (contextual-data-fabric ADR-0008, issue #70).

A data-source owner lists the collections and attributes that are not offered to
the fabric (or, in ``allow`` mode, the only ones that are). ADR-0008 D1 defines the
document; this package publishes its JSON Schema, ``consent/v1/consent_v1.schema.json``.
This library is the canonical publisher: contextual-data-fabric and r2g-arango keep
byte-identical copies pinned to a release, and ``docs/consent/v1/`` carries the same
schema plus the shared policy vectors they run.

For an ArangoDB source, ``tables`` lists collections (document and edge alike) and
``columns`` lists attributes under their collection, with a dotted path for a nested
attribute (``"columns": {"accounts": ["tax_id", "address.street"]}``). Excluding an
attribute excludes everything nested under it; allowing a nested path allows only that
path.

:func:`load_consent` reads a declaration once, validates it and returns a
:class:`ConsentPolicy`: the one immutable object every analysis step asks what it may
touch. Names match the way contextual-data-fabric's admission matches them (case-folded,
quotes stripped, a collection by its whole or last dotted part), so the analyzer never
offers what admission would refuse. Refusals use fixed messages and never repeat a value
from the declaration or the source.

A known difference from contextual-data-fabric: this loader refuses a declaration that
repeats a key in any JSON object (``"exclude"`` twice, or one collection twice under
``"columns"``). contextual-data-fabric reads declarations with ``json.loads``, which keeps
the last occurrence, so the same file can be refused here and admitted there. The refusal
is deliberate and provisional: with a repeated key, the owner's intent is ambiguous, and
which occurrence counts depends on the reader. Aligning the two repositories is still an
open question for the declaration's owners (U12).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, cast

from jsonschema import Draft202012Validator

from ..defaults import (
    CONSENT_MAX_BYTES,
    CONSENT_MAX_NAMES,
    CONSENT_MAX_PATH_LENGTH,
    CONSENT_MAX_PATH_SEGMENTS,
)
from ..errors import SchemaAnalyzerError
from ..utils import SYSTEM_FIELDS, sha256_bytes_hex

CONSENT_VERSION = "1"
MODES = ("exclude", "allow")

# Refusal messages. Each names the check that failed and nothing else: never a name, id
# or value from the declaration or the source (#70 "no trace"; provisional U6).
INVALID = "consent declaration is not valid"
TOO_LARGE = "consent declaration exceeds the size limit"
UNREADABLE = "consent declaration could not be read"
SOURCE_MISMATCH = "consent declaration's sourceId does not match this source"
AMBIGUOUS = "consent declaration is ambiguous for this source"
NOT_APPLIED = "snapshot was not taken under this consent declaration"


class ConsentError(SchemaAnalyzerError, ValueError):
    """A consent declaration is refused, or cannot be applied unambiguously.

    A ``SchemaAnalyzerError`` with code ``INVALID_ARGUMENT``. The message is one of this
    module's fixed refusal messages, and the exception carries no cause, so neither a
    message nor a traceback repeats the declaration.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, code="INVALID_ARGUMENT")


def load_consent_schema_v1() -> dict[str, Any]:
    """Load the bundled consent declaration v1 JSON Schema."""
    from importlib.resources import files

    p = files("schema_analyzer.consent.v1").joinpath("consent_v1.schema.json")
    return cast("dict[str, Any]", json.loads(p.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(load_consent_schema_v1())


def default_source_id(database: str) -> str:
    """The ``sourceId`` a declaration for ``database`` is expected to carry.

    Provisional (U2): a caller whose source is registered under another id passes that
    id to :func:`load_consent` instead.
    """
    return f"arango:{database}"


def _fold(name: str) -> str:
    return name.replace('"', "").casefold()


def _table_matches(declared: str, actual: str) -> bool:
    # ``declared`` is already folded. A qualified actual name also matches on its last part.
    folded = _fold(actual)
    return declared in (folded, folded.rsplit(".", 1)[-1])


def _column_matches(declared: str, actual: str) -> bool:
    # Excluding (or allowing) an attribute covers everything nested under it.
    folded = _fold(actual)
    return folded == declared or folded.startswith(declared + ".")


@dataclass(frozen=True)
class ConsentPolicy:
    """One validated declaration, frozen for the analysis that loaded it.

    ``sha256``, ``revision`` and ``mode`` are its identity (:meth:`provenance`). The names
    are held case-folded and never appear in ``repr``.
    """

    sha256: str
    revision: int
    mode: str
    source_id: str = field(repr=False)
    tables: frozenset[str] = field(repr=False)
    columns: tuple[tuple[str, frozenset[str]], ...] = field(repr=False)

    def provenance(self) -> dict[str, Any]:
        """The ``consent`` record an analysis made under this policy carries."""
        return {"sha256": self.sha256, "revision": self.revision, "mode": self.mode}

    def allows_collection(self, collection: str) -> bool:
        """Whether ``collection`` (document or edge) may be touched at all."""
        return self._offered(collection, None)

    def allows_attribute(self, collection: str, path: str) -> bool:
        """Whether the attribute at dotted ``path`` in ``collection`` may be touched."""
        return self._offered(collection, path)

    def allowed_collections(self, names: Iterable[str]) -> list[str]:
        """The names in ``names`` this policy offers, in their order.

        Refuses (:data:`AMBIGUOUS`) when two of them differ only in case or quoting and
        ``allow`` mode would offer them: the owner named one, and which one is unknowable.
        In ``exclude`` mode such names share one decision, so both are left out.
        """
        names = list(names)
        self._refuse_ambiguous(names, self.allows_collection)
        return [n for n in names if self.allows_collection(n)]

    def allowed_attributes(self, collection: str, paths: Iterable[str]) -> list[str]:
        """The dotted ``paths`` of ``collection`` this policy offers, in their order.

        The same case-collision rule as :meth:`allowed_collections`.
        """
        paths = list(paths)
        self._refuse_ambiguous(paths, lambda p: self.allows_attribute(collection, p))
        return [p for p in paths if self.allows_attribute(collection, p)]

    def _refuse_ambiguous(self, names: list[str], offered: Callable[[str], bool]) -> None:
        # Provisional (U8): only allow mode can be fooled by a collision.
        if self.mode != "allow":
            return
        seen: dict[str, str] = {}
        for name in names:
            folded = _fold(name)
            if folded in seen and seen[folded] != name and offered(name):
                raise ConsentError(AMBIGUOUS)
            seen.setdefault(folded, name)

    def _listed(self, collection: str) -> list[str]:
        return [path for key, paths in self.columns if _table_matches(key, collection) for path in paths]

    def _offered(self, collection: str, path: str | None) -> bool:
        whole = any(_table_matches(name, collection) for name in self.tables)
        listed = self._listed(collection)
        if self.mode == "exclude":
            if whole:
                return False
            return path is None or not any(_column_matches(name, path) for name in listed)
        if whole:
            return True
        if path is None:
            return bool(listed)
        # Allowing ``address.street`` offers nothing else under ``address``.
        return any(_column_matches(name, path) for name in listed)


def same_consent(recorded: Any, policy: ConsentPolicy | None) -> bool:
    """Whether a result's recorded ``consent`` is exactly ``policy``'s identity.

    No policy matches only a result recorded without one. Anything else recorded
    (another declaration, a missing, partial or malformed record) does not match, so
    a cached or prior result is never reused across consent.
    """
    return bool(recorded == (policy.provenance() if policy is not None else None))


def load_consent(declaration: bytes | str | os.PathLike[str], *, expected_source_id: str) -> ConsentPolicy:
    """Read, validate and freeze one consent declaration.

    ``declaration`` is the document's bytes, its text (a ``str`` is always the document,
    never a file name), or a path, which is read once. The fingerprint is the SHA-256 of
    exactly those bytes, so it equals the hash contextual-data-fabric records for the file
    (provisional U1). The declaration must pass the published JSON Schema and the checks
    the schema cannot express (provisional U12), and its ``sourceId`` must equal
    ``expected_source_id`` (see :func:`default_source_id`).

    Raises :class:`ConsentError`, with a fixed message, for anything else.
    """
    raw = _read(declaration)
    document = _parse(raw)
    if not _validator().is_valid(document):
        raise ConsentError(INVALID)
    mode = document.get("mode", "exclude")
    scope = document[mode]
    _check_semantics(document, scope)
    if document["sourceId"] != expected_source_id:
        raise ConsentError(SOURCE_MISMATCH)
    return ConsentPolicy(
        sha256=sha256_bytes_hex(raw),
        revision=document["revision"],
        mode=mode,
        source_id=document["sourceId"],
        tables=frozenset(_fold(name) for name in scope.get("tables", [])),
        columns=_normalized_columns(scope.get("columns", {})),
    )


def _read(declaration: bytes | str | os.PathLike[str]) -> bytes:
    if isinstance(declaration, (bytes, bytearray)):
        raw = bytes(declaration)
    elif isinstance(declaration, str):
        raw = declaration.encode("utf-8")
    elif isinstance(declaration, os.PathLike):
        try:
            with open(declaration, "rb") as f:
                raw = f.read(CONSENT_MAX_BYTES + 1)
        except OSError:
            raise ConsentError(UNREADABLE) from None
    else:
        raise ConsentError(INVALID)
    if len(raw) > CONSENT_MAX_BYTES:
        raise ConsentError(TOO_LARGE)
    return raw


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            # A repeated key is ambiguous: JSON readers disagree on which one wins.
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_constant(_: str) -> Any:
    raise ValueError("not JSON")


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise ConsentError(INVALID) from None


def _check_semantics(document: Mapping[str, Any], scope: Mapping[str, Any]) -> None:
    # What contextual-data-fabric's parser also refuses: blank text where a name belongs.
    if not document["sourceId"].strip() or not document["owner"].strip():
        raise ConsentError(INVALID)
    tables = scope.get("tables", [])
    columns = scope.get("columns", {})
    if sum(len(paths) for paths in columns.values()) + len(tables) > CONSENT_MAX_NAMES:
        raise ConsentError(INVALID)
    if any(not name.strip() for name in [*tables, *columns]):
        raise ConsentError(INVALID)
    for paths in columns.values():
        for path in paths:
            segments = path.split(".")
            if (
                len(path) > CONSENT_MAX_PATH_LENGTH
                or len(segments) > CONSENT_MAX_PATH_SEGMENTS
                or any(not s.strip() for s in segments)
                # Provisional (U4): system attributes are always kept, so a declaration
                # naming one is refused rather than silently not honoured.
                or _fold(segments[0]) in SYSTEM_FIELDS
            ):
                raise ConsentError(INVALID)


def _normalized_columns(columns: Mapping[str, list[str]]) -> tuple[tuple[str, frozenset[str]], ...]:
    merged: dict[str, set[str]] = {}
    for table, paths in columns.items():
        merged.setdefault(_fold(table), set()).update(_fold(p) for p in paths)
    # A path under another listed path adds nothing: the parent already covers it.
    return tuple(
        (table, frozenset(p for p in paths if not any(p.startswith(q + ".") for q in paths)))
        for table, paths in sorted(merged.items())
    )
