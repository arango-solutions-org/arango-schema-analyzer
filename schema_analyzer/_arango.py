"""Typed helpers around python-arango's union return types.

python-arango annotates database and collection methods as returning
``Result[T] = T | AsyncJob[T] | BatchJob[T]`` so the same surface can drive
synchronous, async, and batch execution. This library only ever uses the
synchronous ``StandardDatabase`` path, where the concrete ``T`` is always
returned. Centralizing the ``cast`` here keeps call sites readable and lets
mypy stay strict everywhere else instead of drowning in union-attr noise.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from arango.collection import StandardCollection
    from arango.cursor import Cursor
    from arango.database import StandardDatabase


def aql_execute(
    db: StandardDatabase,
    query: str,
    bind_vars: dict[str, Any] | None = None,
) -> Cursor:
    """Execute AQL synchronously and return the concrete cursor."""
    return cast("Cursor", db.aql.execute(query, bind_vars=bind_vars))


def aql_first(
    db: StandardDatabase,
    query: str,
    bind_vars: dict[str, Any] | None = None,
    *,
    log: logging.Logger,
    what: str,
    level: int = logging.DEBUG,
) -> Any:
    """Run a one-row AQL probe and return its first row, or ``None``.

    ``None`` also when the query fails: the failure is logged on the caller's ``log`` as
    ``"<what> failed: <error>"`` and swallowed, since a probe feeds a best-effort estimate
    that degrades to "unknown" rather than failing the analysis.
    """
    try:
        return next(iter(aql_execute(db, query, bind_vars)), None)
    except Exception as exc:  # noqa: BLE001
        log.log(level, "%s failed: %s", what, exc)
        return None


def collection_properties(col: StandardCollection) -> dict[str, Any]:
    return cast("dict[str, Any]", col.properties())


def is_edge_type(collection_type: Any) -> bool:
    """Whether a collection's ``type`` says edge, in either spelling python-arango returns.

    ``db.collections()`` gives ``"edge"``; ``collection.properties()`` gives the server's ``3``.
    """
    return collection_type in (3, "edge")


def collection_count(col: StandardCollection) -> int:
    return cast(int, col.count())


def collection_indexes(col: StandardCollection) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", col.indexes() or [])


def geo_index_flag(index: dict[str, Any]) -> bool | None:
    """The ``geoJson`` flag of a geo index; ``None`` for another index or when not reported.

    python-arango calls the key ``geo_json``, the server ``geoJson``.
    """
    if index.get("type") != "geo":
        return None
    flag = index.get("geo_json", index.get("geoJson"))
    return flag if isinstance(flag, bool) else None


def database_graphs(db: StandardDatabase) -> Any:
    return db.graphs()


def graph_properties(db: StandardDatabase, name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", db.graph(name).properties())
