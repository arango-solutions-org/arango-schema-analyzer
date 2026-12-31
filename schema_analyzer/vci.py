"""Vertex-Centric Index (VCI) detection (PRD §6.1 / §6.2).

ArangoDB query planners can serve a traversal directly from a persistent index
rooted at ``_from`` / ``_to`` when that index also carries the discriminator (and
sometimes denormalized) fields a filter touches — the classic *vertex-centric
index* optimization. Surfacing this lets downstream transpilers/planners emit a
VCI-aware traversal instead of a generic edge scan + filter.

Two complementary, deterministic signals are computed straight from the
snapshot (no extra DB round-trip):

* **Index-level** — persistent indexes on an edge collection whose first field
  is ``_from`` or ``_to`` plus one or more trailing discriminator fields
  (e.g. ``[_from, type]``, ``[_to, type, validFrom]``). Reports the
  participating discriminator fields, ``unique`` / ``sparse``, and the access
  pattern (``out-edge`` / ``in-edge`` / ``both``).
* **Denormalization** — edge attributes that duplicate properties of their
  endpoint vertex collections (denormalized onto the edge for VCI lookups).
  Reports the duplicated field and its source vertex collection(s).

When either signal fires for a relationship, the relationship's physical mapping
entry gains a ``vci`` block and ``vciCandidate: true`` *alongside* its existing
``DEDICATED_COLLECTION`` / ``GENERIC_WITH_TYPE`` style (the style is never
overwritten). A ``metadata.vci`` summary lists the relationships involved.

**Array-expanded fields are flagged, not advertised.** A persistent index stores one
entry per array element, and a traversal scans every entry under the ``_from`` /
``_to`` prefix -- so an edge index such as ``[_from, type, toLabels[*]]`` returns each
edge once *per element*: inflated counts, no error (measured on ArangoDB 3.12.9 at
20 labels per edge: 20x the rows at one hop, 400x at two). Such an index is still
reported, marked ``traversalSafe: false`` with a ``risk`` code, its ``[*]`` fields
listed under ``arrayExpandedFields`` rather than ``discriminatorFields``, and a
``metadata.vci.warnings`` entry. It never makes a relationship a ``vciCandidate`` on
its own, and ``accessPattern`` counts only traversal-safe indexes (it is omitted when
there are none). It remains correct for a pattern-match lookup (``FOR e IN edges FILTER
e._from == ...``), which is why r2g can provision it on request.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ._arango import aql_first
from .defaults import DENORMALIZATION_MAX_PROBES, DENORMALIZATION_SAMPLE_SIZE
from .utils import SYSTEM_FIELDS, collections_by_name, observed_field_names

if TYPE_CHECKING:
    from .consent import ConsentPolicy

logger = logging.getLogger(__name__)

# Of the first @sample edges that hold a non-null @field and point into @vertices on
# @side, how many hold the same value as the vertex they point to. Field names are bind
# parameters read with [] so a dotted or reserved-word name is one literal attribute.
# ``{head}`` opens the read (``FOR e IN @@edges`` without a consent policy; see
# :func:`measure_denormalization`).
_DUPLICATION_AQL = """
{head}
  FILTER e[@field] != null AND IS_SAME_COLLECTION(@vertices, e[@side])
  LIMIT @sample
  LET v = DOCUMENT(e[@side])
  COLLECT AGGREGATE sampled = COUNT(1), matched = SUM(v != null AND v[@field] == e[@field] ? 1 : 0)
  RETURN {sampled, matched}
"""
_SIDES = (("_from", "from_collections"), ("_to", "to_collections"))

_EDGE_ROOTS = ("_from", "_to")
_ARRAY_EXPANSION_RISK = "ARRAY_EXPANSION_DUPLICATES_TRAVERSAL_ROWS"
_ARRAY_EXPANSION_MESSAGE = (
    "Edge index rooted at {root} contains array-expanded field(s) {fields}: a traversal "
    "that selects it returns each edge once per array element. Do not hint it in "
    "traversals; it is correct only for pattern-match lookups on the edge collection."
)


def _index_level_vci(collection: dict[str, Any]) -> list[dict[str, Any]]:
    """Persistent indexes rooted at _from/_to with trailing discriminator fields."""
    found: list[dict[str, Any]] = []
    for idx in collection.get("indexes", []) or []:
        if not isinstance(idx, dict) or idx.get("type") != "persistent":
            continue
        fields = idx.get("fields")
        if not isinstance(fields, list) or len(fields) < 2:
            continue
        root = fields[0]
        if root not in _EDGE_ROOTS:
            continue
        trailing = [f for f in fields[1:] if isinstance(f, str)]
        if not trailing:
            continue
        expanded = [f for f in trailing if "[*]" in f]
        entry: dict[str, Any] = {
            "root": root,
            "fields": [f for f in fields if isinstance(f, str)],
            "discriminatorFields": [f for f in trailing if f not in expanded],
            "unique": bool(idx.get("unique", False)),
            "sparse": bool(idx.get("sparse", False)),
        }
        if expanded:
            entry["traversalSafe"] = False
            entry["arrayExpandedFields"] = expanded
            entry["risk"] = _ARRAY_EXPANSION_RISK
        found.append(entry)
    return found


def _access_pattern(indexes: list[dict[str, Any]]) -> str:
    roots = {i["root"] for i in indexes}
    if "_from" in roots and "_to" in roots:
        return "both"
    if "_from" in roots:
        return "out-edge"
    return "in-edge"


def _denormalized_fields(
    edge_entry: dict[str, Any],
    endpoints: dict[str, Any],
    collections: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Edge fields that also appear on an endpoint vertex collection."""
    edge_fields = observed_field_names(edge_entry) - SYSTEM_FIELDS
    if not edge_fields:
        return []
    endpoint_names: list[str] = []
    for key in ("from_collections", "to_collections"):
        vals = endpoints.get(key)
        if isinstance(vals, list):
            endpoint_names.extend(v for v in vals if isinstance(v, str))

    by_field: dict[str, set[str]] = {}
    for cname in endpoint_names:
        vertex = collections.get(cname)
        if not isinstance(vertex, dict):
            continue
        shared = (observed_field_names(vertex) - SYSTEM_FIELDS) & edge_fields
        for f in shared:
            by_field.setdefault(f, set()).add(cname)

    return [{"field": f, "sourceCollections": sorted(srcs)} for f, srcs in sorted(by_field.items())]


def measure_denormalization(
    db: Any,
    data: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    sample_size: int = DENORMALIZATION_SAMPLE_SIZE,
    max_probes: int = DENORMALIZATION_MAX_PROBES,
    consent: ConsentPolicy | None = None,
) -> dict[str, Any] | None:
    """Measure how often each denormalized edge field copies its endpoint vertex (PRD §6.2).

    Under ``consent`` (issue #70) the edges are read as every other query reads them:
    edges into a withheld collection are left out, and the edge is projected. A field
    with a withheld attribute nested under it, on the edge or the vertex, is not
    measured: the comparison reads the stored values whole.

    :func:`detect_vci` finds edge fields that share a name with an endpoint vertex's field,
    from the snapshot alone. A shared name is not a copy (``name``, ``createdAt``), so this
    reads up to ``sample_size`` edges per field, endpoint collection and side, and records
    under each ``duplicatedFields`` entry a ``duplication`` list of
    ``{sourceCollection, endpoint, sampledEdges, matchingEdges, duplicationFraction}``.
    ``duplicationFraction`` is absent when no sampled edge held the field.

    Opt-in (``measureDenormalization``): it issues one query per probe, capped at
    ``max_probes``. Returns the status for ``metadata.vci.denormalizationStatus``, or
    ``None`` when nothing was there to measure.
    """
    rels = (data.get("physicalMapping") or {}).get("relationships")
    if not isinstance(rels, dict):
        return None
    collections = collections_by_name(snapshot)
    probes = unmeasured = failed = 0
    if consent is not None:
        from .snapshot import _reads_for

        offered = list(collections)

    for mapping in rels.values():
        if not isinstance(mapping, dict):
            continue
        denorm = (mapping.get("vci") or {}).get("denormalization") or {}
        duplicated = denorm.get("duplicatedFields")
        edge_name = mapping.get("edgeCollectionName")
        if not isinstance(duplicated, list) or not isinstance(edge_name, str):
            continue
        raw_endpoints = (collections.get(edge_name) or {}).get("edge_endpoints")
        endpoints = raw_endpoints if isinstance(raw_endpoints, dict) else {}

        for entry in duplicated:
            if not isinstance(entry, dict) or not isinstance(entry.get("field"), str):
                continue
            sources = set(entry.get("sourceCollections") or [])
            measured: list[dict[str, Any]] = []
            for side, key in _SIDES:
                for vertices in endpoints.get(key) or []:
                    if vertices not in sources:
                        continue
                    if consent is not None and (
                        consent.serves_withheld(edge_name, entry["field"])
                        or consent.serves_withheld(vertices, entry["field"])
                    ):
                        continue
                    if probes >= max_probes:
                        unmeasured += 1
                        continue
                    probes += 1
                    reads = _reads_for(consent, edge_name, True, offered) if consent is not None else None
                    row = aql_first(
                        db,
                        _DUPLICATION_AQL.replace("{head}", reads.head("e", "@@edges") if reads else "FOR e IN @@edges"),
                        {
                            **(reads.binds if reads else {}),
                            "@edges": edge_name,
                            "field": entry["field"],
                            "vertices": vertices,
                            "side": side,
                            "sample": sample_size,
                        },
                        log=logger,
                        what=f"denormalization probe for {edge_name}.{entry['field']} vs {vertices} ({side})",
                        level=logging.WARNING,
                        quiet=consent is not None,
                    )
                    if not isinstance(row, dict):
                        failed += 1
                        continue
                    sampled = int(row.get("sampled") or 0)
                    matched = int(row.get("matched") or 0)
                    result: dict[str, Any] = {
                        "sourceCollection": vertices,
                        "endpoint": side,
                        "sampledEdges": sampled,
                        "matchingEdges": matched,
                    }
                    if sampled:
                        result["duplicationFraction"] = round(matched / sampled, 4)
                    measured.append(result)
            if measured:
                entry["duplication"] = measured

    if probes == 0 and unmeasured == 0:
        return None
    status: dict[str, Any] = {
        "status": "degraded" if unmeasured or failed else "ok",
        "probes": probes,
        "maxProbes": max_probes,
        "sampleSize": sample_size,
    }
    if unmeasured:
        status["unmeasured"] = unmeasured
    if failed:
        status["failed"] = failed
    return status


def detect_vci(data: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Annotate relationship mappings with VCI signals and return a summary.

    Returns ``None`` when there is nothing to report. Otherwise returns
    ``{"status": "ok", "relationships": [..candidates..]}`` -- plus ``warnings``
    when an edge index has array-expanded fields -- and mutates
    ``data["physicalMapping"]["relationships"][rt]`` in place, adding a ``vci``
    block to each relationship with a signal and ``vciCandidate: true`` to each
    one with a traversal-safe index or a denormalized field.
    """
    pm = data.get("physicalMapping")
    if not isinstance(pm, dict):
        return None
    rels = pm.get("relationships")
    if not isinstance(rels, dict) or not rels:
        return None

    collections = collections_by_name(snapshot)
    matched: list[str] = []
    warnings: list[dict[str, Any]] = []

    for rtype, mapping in rels.items():
        if not isinstance(mapping, dict):
            continue
        edge_name = mapping.get("edgeCollectionName")
        if not isinstance(edge_name, str) or edge_name not in collections:
            continue
        edge_entry = collections[edge_name]

        index_vci = _index_level_vci(edge_entry)
        raw_endpoints = edge_entry.get("edge_endpoints")
        endpoints = raw_endpoints if isinstance(raw_endpoints, dict) else {}
        denorm = _denormalized_fields(edge_entry, endpoints, collections)

        if not index_vci and not denorm:
            continue

        # An index a traversal cannot safely use is reported, never advertised.
        safe = [i for i in index_vci if i.get("traversalSafe") is not False]
        vci_block: dict[str, Any] = {}
        if index_vci:
            index_level: dict[str, Any] = {"indexes": index_vci}
            if safe:
                index_level["accessPattern"] = _access_pattern(safe)
            vci_block["indexLevel"] = index_level
        if denorm:
            vci_block["denormalization"] = {"duplicatedFields": denorm}

        mapping["vci"] = vci_block
        for i in index_vci:
            if i.get("traversalSafe") is False:
                warnings.append(
                    {
                        "relationship": rtype,
                        "edgeCollection": edge_name,
                        "fields": i["fields"],
                        "code": _ARRAY_EXPANSION_RISK,
                        "message": _ARRAY_EXPANSION_MESSAGE.format(
                            root=i["root"], fields=", ".join(i["arrayExpandedFields"])
                        ),
                    }
                )
        if denorm or safe:
            mapping["vciCandidate"] = True
            matched.append(rtype)

    if not matched and not warnings:
        return None

    summary: dict[str, Any] = {"status": "ok", "relationships": sorted(matched)}
    if warnings:
        summary["warnings"] = warnings
    return summary
