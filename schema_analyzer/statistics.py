"""
Per-relationship cardinality + selectivity statistics for a physical mapping.

Issue #3. Every cost-aware downstream of the analyzer (query planner, NL
prompt enricher, index advisor) has historically re-implemented the same
bundle of LENGTH()+COLLECT queries to derive counts, average degrees, and
cardinality buckets. This module centralises that work so the analyzer's
export carries a statistics block the rest of the ecosystem can consume
as-is.

The computation is deterministic: given the same snapshot + physical
mapping + database state, the output is byte-equal across invocations
(up to the ``computed_at`` timestamp, which is intentionally bumped each
run so downstream cachers can reason about freshness).

Bounded AQL cost by design:

* One ``LENGTH(@@c)`` per non-system collection.
* One ``COLLECT WITH COUNT`` per type field that several ``LABEL`` entities or
  ``GENERIC_WITH_TYPE`` relationships of a collection share, else one per
  subset; one per ``LABELS`` / ``MULTI_LABEL`` entity, whose documents may carry
  several labels.
* No per-document scans; no joins; no DOCUMENT() lookups.

A 100-collection / 1_000-relationship schema completes well inside the
issue's 2-second target against a 100 k-row DB.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from ._arango import aql_execute, aql_first
from .defaults import (
    STATISTICS_CARDINALITY_THRESHOLD,
    STATISTICS_DEGREE_ROUND,
    STATISTICS_SELECTIVITY_ROUND,
)
from .errors import SchemaAnalyzerError
from .mapping import PhysicalMapping, type_value_ref

if TYPE_CHECKING:
    from arango.database import StandardDatabase

logger = logging.getLogger(__name__)

# Re-exported aliases preserved for backward compatibility with any
# downstream caller importing the constants from this module.
CARDINALITY_THRESHOLD: float = STATISTICS_CARDINALITY_THRESHOLD
DEGREE_ROUND: int = STATISTICS_DEGREE_ROUND
SELECTIVITY_ROUND: int = STATISTICS_SELECTIVITY_ROUND

STATISTICS_STATUS_OK: str = "ok"
STATISTICS_STATUS_SKIPPED_NO_DB: str = "skipped_no_db"
STATISTICS_STATUS_PARTIAL: str = "partial"


def compute_statistics(
    db: StandardDatabase | None,
    snapshot: dict[str, Any],
    physical_mapping: dict[str, Any],
    conceptual_schema: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Compute the ``statistics`` block for the analyzer's export.

    Parameters
    ----------
    db :
        Live ArangoDB handle. When ``None`` (snapshot-only analysis) the
        function returns ``None`` so the caller can stamp
        ``metadata.statistics_status = "skipped_no_db"`` and continue.
    snapshot :
        The physical-schema snapshot dict. Used to determine per-collection
        ``is_edge`` flags deterministically without an extra round trip.
    physical_mapping :
        The ``physicalMapping`` portion of the analysis result. Drives
        which entity / relationship entries to compute counts for.
    conceptual_schema :
        Optional. Consulted to look up ``fromEntity`` / ``toEntity``
        labels for relationship endpoints. When absent the statistics
        block still populates ``edge_count`` but sets
        ``source_count`` / ``target_count`` / ``avg_*`` / ``selectivity``
        to their degenerate defaults.

    Returns
    -------
    dict | None
        The statistics block, or ``None`` if no DB handle was provided.
    """
    if db is None:
        return None

    collections_snapshot = {
        name: c
        for c in (snapshot.get("collections") or [])
        if isinstance(c, dict) and isinstance((name := c.get("name")), str)
    }

    collections_out: dict[str, dict[str, Any]] = {}
    entities_out: dict[str, dict[str, Any]] = {}
    relationships_out: dict[str, dict[str, Any]] = {}

    any_failure = False

    # ── Collections: one LENGTH per collection ─────────────────────────
    counts: dict[str, int] = {}
    for name, snap_entry in collections_snapshot.items():
        total = _safe_collection_length(db, name)
        if total is None:
            any_failure = True
            continue
        counts[name] = total
        collections_out[name] = {
            "count": total,
            "is_edge": snap_entry.get("type") == "edge",
        }

    type_counts = _TypeCounts(db, physical_mapping)

    # ── Entities ───────────────────────────────────────────────────────
    entity_mapping = PhysicalMapping.from_json(physical_mapping)
    for ent_name, ent_mapping in (physical_mapping.get("entities") or {}).items():
        if not isinstance(ent_mapping, dict):
            continue
        col = ent_mapping.get("collectionName")
        if not isinstance(col, str):
            continue
        style = ent_mapping.get("style")
        if style == "LABEL" and type_counts.shared(ent_mapping):
            est = type_counts.count(ent_mapping)
        elif style in ("LABEL", "LABELS", "MULTI_LABEL"):
            # A subset of a shared collection: count the documents
            # PhysicalMapping.aql_entity_match matches for it, by its type value or,
            # for LABELS / MULTI_LABEL (a node may carry several labels), its label.
            est = _safe_entity_count(db, entity_mapping, ent_name)
        elif style == "UNION":
            continue  # its members' counts, summed below
        else:
            est = counts.get(col)
        if est is None:
            any_failure = True
            continue
        entities_out[ent_name] = {"estimated_count": int(est)}

    # A ``UNION`` supertype (arango-query-core) has no collection of its own: it
    # is every document of its members.
    for ent_name, ent_mapping in (physical_mapping.get("entities") or {}).items():
        if isinstance(ent_mapping, dict) and ent_mapping.get("style") == "UNION":
            members = _union_members(ent_name, ent_mapping, conceptual_schema)
            if members and all(m in entities_out for m in members):
                entities_out[ent_name] = {
                    "estimated_count": sum(int(entities_out[m]["estimated_count"]) for m in members)
                }
            else:
                any_failure = True

    # ── Relationships ──────────────────────────────────────────────────
    rel_endpoints = _endpoint_map_from_conceptual(conceptual_schema)
    for rel_type, rel_mapping in (physical_mapping.get("relationships") or {}).items():
        if not isinstance(rel_mapping, dict):
            continue
        col = rel_mapping.get("edgeCollectionName") or rel_mapping.get("collectionName")
        if not isinstance(col, str):
            continue
        style = rel_mapping.get("style")
        if style == "GENERIC_WITH_TYPE":
            type_field = rel_mapping.get("typeField")
            type_value = rel_mapping.get("typeValue")
            edge_count = (
                type_counts.count(rel_mapping)
                if type_counts.shared(rel_mapping)
                else _safe_filtered_count(db, col, type_field, type_value, rel_mapping)
            )
        else:
            edge_count = counts.get(col)
        if edge_count is None:
            any_failure = True
            continue

        domain, range_ = rel_endpoints.get(rel_type, (None, None))
        # The conceptual schema's endpoints, else the physical mapping's own.
        domain = domain or rel_mapping.get("domain")
        range_ = range_ or rel_mapping.get("range")
        source_count = _endpoint_count(domain, entities_out)
        target_count = _endpoint_count(range_, entities_out)

        avg_out = round(edge_count / source_count, DEGREE_ROUND) if source_count > 0 else 0.0
        avg_in = round(edge_count / target_count, DEGREE_ROUND) if target_count > 0 else 0.0
        if source_count > 0 and target_count > 0:
            selectivity = round(edge_count / (source_count * target_count), SELECTIVITY_ROUND)
        else:
            selectivity = 1.0

        relationships_out[rel_type] = {
            "edge_count": int(edge_count),
            "source_count": source_count,
            "target_count": target_count,
            "avg_out_degree": avg_out,
            "avg_in_degree": avg_in,
            "cardinality_pattern": _classify_cardinality(avg_out, avg_in),
            "selectivity": selectivity,
        }

    # If the DB handle is present but every AQL call failed (e.g. a test
    # double without an ``aql`` attribute) treat this as no-DB rather
    # than fabricating a status="partial" block full of empty dicts.
    if collections_snapshot and not counts:
        return None

    status = STATISTICS_STATUS_OK if not any_failure else STATISTICS_STATUS_PARTIAL

    return {
        "computed_at": _now_iso(),
        "status": status,
        "collections": collections_out,
        "entities": entities_out,
        "relationships": relationships_out,
    }


# ── Classification + helpers ──────────────────────────────────────────────


def _classify_cardinality(avg_out: float, avg_in: float) -> str:
    hi_out = avg_out > CARDINALITY_THRESHOLD
    hi_in = avg_in > CARDINALITY_THRESHOLD
    if hi_out and hi_in:
        return "N:M"
    if hi_out:
        return "1:N"
    if hi_in:
        return "N:1"
    return "1:1"


def _endpoint_labels(endpoint: Any) -> list[str]:
    """A relationship endpoint's labels: one label, or several (a polymorphic
    relationship, ``["Post", "Comment"]``)."""
    if isinstance(endpoint, str):
        return [endpoint] if endpoint else []
    if isinstance(endpoint, list):
        return list(dict.fromkeys(e for e in endpoint if isinstance(e, str) and e))
    return []


def _endpoint_count(endpoint: Any, entities_out: dict[str, dict[str, Any]]) -> int:
    """The documents an endpoint stands for: the sum over its labels' counts.

    A list-valued endpoint used to be looked up as a dict key, which raised
    ``TypeError`` and lost the whole statistics block for any schema with a
    polymorphic relationship.
    """
    return sum(int(entities_out.get(label, {}).get("estimated_count", 0)) for label in _endpoint_labels(endpoint))


def _union_members(name: str, mapping: dict[str, Any], conceptual_schema: dict[str, Any] | None) -> list[str]:
    """A ``UNION`` supertype's members: its ``members`` list, else the conceptual
    entity's ``subtypes`` (arango-query-core reads them the same way)."""
    members = mapping.get("members")
    if members is None and isinstance(conceptual_schema, dict):
        for ent in conceptual_schema.get("entities") or []:
            if isinstance(ent, dict) and ent.get("name") == name:
                members = ent.get("subtypes")
                break
    return _endpoint_labels(members)


def _endpoint_map_from_conceptual(
    conceptual_schema: dict[str, Any] | None,
) -> dict[str, tuple[Any, Any]]:
    """Build rel_type → (fromEntity, toEntity) map from the conceptual schema.

    Each endpoint is a label or, for a polymorphic relationship, a list of them.
    """
    out: dict[str, tuple[Any, Any]] = {}
    if not isinstance(conceptual_schema, dict):
        return out
    for rel in conceptual_schema.get("relationships") or []:
        if not isinstance(rel, dict):
            continue
        rtype = rel.get("type")
        if not isinstance(rtype, str):
            continue
        out[rtype] = (rel.get("fromEntity"), rel.get("toEntity"))
    return out


def _safe_count(db: StandardDatabase, query: str, bind_vars: dict[str, Any], what: str) -> int | None:
    row = aql_first(db, query, bind_vars, log=logger, what=what)
    return None if row is None else int(row)


def _safe_collection_length(db: StandardDatabase, name: str) -> int | None:
    return _safe_count(db, "RETURN LENGTH(@@c)", {"@c": name}, f"LENGTH({name})")


def _safe_entity_count(db: StandardDatabase, mapping: PhysicalMapping, entity_type: str) -> int | None:
    """COLLECT WITH COUNT over the documents ``aql_entity_match`` matches for an entity.

    Returns ``None`` on any AQL failure or when the entity's mapping is incomplete
    (``aql_entity_match`` rejects it) — the caller treats that as "this subset is not
    countable" rather than silently reporting 0.
    """
    try:
        match = mapping.aql_entity_match(variable="d", entity_type=entity_type)
    except SchemaAnalyzerError as exc:
        logger.debug("entity count for %s skipped: %s", entity_type, exc)
        return None
    return _safe_count(
        db,
        f"{match['query']} COLLECT WITH COUNT INTO c RETURN c",
        match["bind_vars"],
        f"entity count for {entity_type}",
    )


def _safe_filtered_count(
    db: StandardDatabase,
    collection: str,
    type_field: Any,
    type_value: Any,
    mapping: dict[str, Any],
) -> int | None:
    """COLLECT WITH COUNT where ``d[type_field] == type_value`` (a ``GENERIC_WITH_TYPE``
    relationship's edges), by first label when *mapping* says the field holds lists.

    Returns ``None`` on any AQL failure or when ``type_field`` /
    ``type_value`` are missing — the caller treats that as "this subset
    is not countable" rather than silently reporting 0.
    """
    if not isinstance(type_field, str) or type_field == "":
        return None
    if type_value is None:
        return None
    return _safe_count(
        db,
        f"FOR d IN @@c FILTER {type_value_ref('d[@field]', mapping)} == @val COLLECT WITH COUNT INTO c RETURN c",
        {"@c": collection, "field": type_field, "val": type_value},
        f"filtered COLLECT({collection}, {type_field}={type_value})",
    )


class _TypeCounts:
    """Documents per type value, read once for all the mappings that share a type field.

    A collection with twenty types used to be scanned twenty times. A mapping whose type
    field, value or collection is not a non-empty string is never shared; the caller counts
    or rejects it on its own.
    """

    def __init__(self, db: StandardDatabase, physical_mapping: dict[str, Any]) -> None:
        self._db = db
        self._values: dict[tuple[str, str, str], set[str]] = {}
        self._counts: dict[tuple[str, str, str], dict[str, int] | None] = {}
        for kind, style in (("entities", "LABEL"), ("relationships", "GENERIC_WITH_TYPE")):
            for mapping in (physical_mapping.get(kind) or {}).values():
                key = self._key(mapping) if isinstance(mapping, dict) and mapping.get("style") == style else None
                if key is not None:
                    self._values.setdefault(key, set()).add(mapping["typeValue"])

    @staticmethod
    def _key(mapping: dict[str, Any]) -> tuple[str, str, str] | None:
        """``(collection, type field, the AQL that reads a document's type)``."""
        collection = mapping.get("edgeCollectionName") or mapping.get("collectionName")
        type_field = mapping.get("typeField")
        if not all(isinstance(v, str) and v for v in (collection, type_field, mapping.get("typeValue"))):
            return None
        return str(collection), str(type_field), type_value_ref("d[@field]", mapping)

    def shared(self, mapping: dict[str, Any]) -> bool:
        key = self._key(mapping)
        return key is not None and len(self._values.get(key, ())) > 1

    def count(self, mapping: dict[str, Any]) -> int | None:
        """The documents of *mapping*'s type value, or ``None`` when the query failed."""
        key = self._key(mapping)
        if key is None:
            return None
        if key not in self._counts:
            self._counts[key] = self._read(key)
        counts = self._counts[key]
        return None if counts is None else counts.get(mapping["typeValue"], 0)

    def _read(self, key: tuple[str, str, str]) -> dict[str, int] | None:
        collection, type_field, ref = key
        query = (
            f"FOR d IN @@c FILTER {ref} IN @values "
            f"COLLECT value = {ref} WITH COUNT INTO n RETURN {{value: value, count: n}}"
        )
        bind_vars = {"@c": collection, "field": type_field, "values": sorted(self._values[key])}
        try:
            return {row["value"]: int(row["count"]) for row in aql_execute(self._db, query, bind_vars)}
        except Exception as exc:  # noqa: BLE001 - statistics degrade to "partial", never fail an analysis
            logger.debug("type counts for %s.%s failed: %s", collection, type_field, exc)
            return None


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
