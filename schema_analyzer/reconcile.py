"""
Post-LLM reconciliation: ensure every non-system collection in the physical
schema snapshot is represented in the exported mapping.

Issue #5. The LLM path is free to omit collections (token pressure,
salience bias, etc.) and historically every downstream consumer had to
re-implement a completeness backfill. This module runs that backfill once,
as a property of the analyzer itself, using deterministic baseline
inference.

Exported surface:

* :func:`reconcile_physical_mapping` — in-place merge missing collections
  from the baseline into the LLM's ``data`` dict, returning a summary
  suitable for ``metadata.reconciliation`` (or ``None`` when no backfill
  was needed).
* :func:`collections_referenced_by_mapping` — helper exposed for tests and
  downstream diagnostics.
"""

from __future__ import annotations

from typing import Any

from .baseline import infer_baseline_from_snapshot
from .defaults import UNRESOLVED_ENDPOINT
from .fk_inference import _qualified_name
from .utils import collections_by_name, mapping_collection_names

RECONCILIATION_STRATEGY = "baseline_per_missing_collection"


def snapshot_collection_names(snapshot: dict[str, Any]) -> set[str]:
    """
    Return the set of physical collection names present in ``snapshot``.

    Used by :func:`strip_unknown_collection_names` to allowlist
    LLM-supplied ``collectionName`` / ``edgeCollectionName`` values
    before they are persisted in the analysis output.
    """
    return {name for name in collections_by_name(snapshot) if name}


def strip_unknown_collection_names(
    data: dict[str, Any],
    snapshot: dict[str, Any],
) -> list[str]:
    """
    Remove any ``collectionName`` / ``edgeCollectionName`` value supplied
    by the LLM that does not correspond to a real collection in
    ``snapshot``. Returns the list of warning strings to append to
    ``metadata.warnings`` (one per stripped reference).

    This guards against LLM hallucinations leaking into the
    ``physicalMapping`` and being treated as authoritative by downstream
    consumers (transpilers, NL→Cypher prompt builders, etc.). Stripped
    entries become eligible for backfill by
    :func:`reconcile_physical_mapping`.

    Under a consent declaration (the snapshot records ``consent``; issue #70) an
    unknown name may be a collection the owner withheld, guessed by the model. The
    whole element is removed instead (see :func:`_remove_unknown_elements`), and the
    one warning names nothing.
    """
    allowed = snapshot_collection_names(snapshot)
    if "consent" in snapshot:
        return _remove_unknown_elements(data, allowed)
    if not allowed:
        return []
    pm = data.get("physicalMapping")
    if not isinstance(pm, dict):
        return []
    warnings: list[str] = []

    entities = pm.get("entities")
    if isinstance(entities, dict):
        for ent_name, entry in entities.items():
            if not isinstance(entry, dict):
                continue
            col = entry.get("collectionName")
            if isinstance(col, str) and col and col not in allowed:
                warnings.append(f"Stripped LLM-hallucinated collectionName {col!r} from entity {ent_name!r}")
                entry.pop("collectionName", None)

    relationships = pm.get("relationships")
    if isinstance(relationships, dict):
        for rel_name, entry in relationships.items():
            if not isinstance(entry, dict):
                continue
            for field in ("edgeCollectionName", "collectionName"):
                col = entry.get(field)
                if isinstance(col, str) and col and col not in allowed:
                    warnings.append(f"Stripped LLM-hallucinated {field} {col!r} from relationship {rel_name!r}")
                    entry.pop(field, None)

    return warnings


def _remove_unknown_elements(data: dict[str, Any], allowed: set[str]) -> list[str]:
    """Remove every element mapped to a collection outside ``allowed``, with no trace.

    An entity or relationship whose ``collectionName`` / ``edgeCollectionName`` is not
    an analyzed collection leaves both the physical mapping and the conceptual schema,
    as does every relationship from or to a removed entity. Its name is the model's
    guess at a withheld collection, so neither it nor the collection is repeated: the
    warning gives a count only.
    """
    pm = data.get("physicalMapping")
    if not isinstance(pm, dict):
        return []
    raw_entities, raw_relationships = pm.get("entities"), pm.get("relationships")
    entities: dict[str, Any] = raw_entities if isinstance(raw_entities, dict) else {}
    relationships: dict[str, Any] = raw_relationships if isinstance(raw_relationships, dict) else {}

    def unknown(entry: Any, fields: tuple[str, ...]) -> bool:
        return isinstance(entry, dict) and any(
            isinstance(entry.get(f), str) and entry.get(f) and entry.get(f) not in allowed for f in fields
        )

    gone_entities = {n for n, e in entities.items() if unknown(e, ("collectionName",))}
    gone_relationships = {n for n, e in relationships.items() if unknown(e, ("edgeCollectionName", "collectionName"))}
    cs = data.get("conceptualSchema")
    conceptual_rels = cs.get("relationships") if isinstance(cs, dict) else None
    for rel in conceptual_rels if isinstance(conceptual_rels, list) else []:
        touches_gone = isinstance(rel, dict) and (
            rel.get("fromEntity") in gone_entities or rel.get("toEntity") in gone_entities
        )
        if touches_gone and isinstance(rel.get("type"), str):
            gone_relationships.add(rel["type"])
    if not gone_entities and not gone_relationships:
        return []
    for name in gone_entities:
        entities.pop(name, None)
    for name in gone_relationships:
        relationships.pop(name, None)
    if isinstance(cs, dict):
        if isinstance(cs.get("entities"), list):
            cs["entities"] = [e for e in cs["entities"] if not (isinstance(e, dict) and e.get("name") in gone_entities)]
        if isinstance(conceptual_rels, list):
            cs["relationships"] = [
                r for r in conceptual_rels if not (isinstance(r, dict) and r.get("type") in gone_relationships)
            ]
    removed = len(gone_entities) + len(gone_relationships)
    plural = "s" if removed != 1 else ""
    return [f"Removed {removed} LLM-proposed element{plural} mapped outside the analyzed collections"]


def collections_referenced_by_mapping(physical_mapping: dict[str, Any]) -> set[str]:
    """
    Return the set of physical collection names that are referenced by at
    least one entity or relationship entry in ``physical_mapping``.

    Relationships may legitimately carry either ``edgeCollectionName``
    (preferred; the only form after issue #6 lands) or the pre-#6
    ``collectionName`` — both are recognised so this helper is stable
    across the rename.
    """
    return set(mapping_collection_names(physical_mapping))


#: Styles that must name their collection. A ``UNION`` or ``FOREIGN_KEY`` entry has none by
#: design, so only these are filled in when the collection name is missing.
_COLLECTION_BOUND_STYLES = frozenset(
    {None, "COLLECTION", "LABEL", "LABELS", "MULTI_LABEL", "DEDICATED_COLLECTION", "GENERIC_WITH_TYPE"}
)


def _is_unplaced(entry: Any) -> bool:
    """True for a mapping entry that should name a collection and does not, such as one
    whose hallucinated name :func:`strip_unknown_collection_names` removed."""
    if not isinstance(entry, dict):
        return True
    return entry.get("style") in _COLLECTION_BOUND_STYLES and not _collection_of(entry)


def _collection_of(entry: dict[str, Any]) -> str | None:
    col = entry.get("edgeCollectionName") or entry.get("collectionName")
    return col if isinstance(col, str) and col else None


def _entity_renames(baseline_entities: dict[str, Any], entities: dict[str, Any]) -> dict[str, str]:
    """``{baseline entity name: mapped entity name}`` for the same stored documents.

    The model may call ``users`` a ``Person`` where the baseline says ``Users``. Entries are
    the same when they share a collection and a type value, or when the model maps the whole
    collection to one entity; anything else stays unresolved.
    """

    def place(entry: Any) -> tuple[str, str | None] | None:
        col = _collection_of(entry) if isinstance(entry, dict) else None
        if col is None:
            return None
        value = entry.get("typeValue") or entry.get("labelValue")
        return col, None if value is None else str(value)

    by_place: dict[tuple[str, str | None], list[str]] = {}
    for name, entry in entities.items():
        key = place(entry)
        if key is not None:
            by_place.setdefault(key, []).append(name)
    renames: dict[str, str] = {}
    for name, entry in baseline_entities.items():
        key = place(entry)
        if key is None:
            continue
        names = by_place.get(key) or by_place.get((key[0], None), [])
        if name not in names:
            renames[name] = names[0] if len(names) == 1 else UNRESOLVED_ENDPOINT
    return renames


def reconcile_physical_mapping(
    data: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    multi_label: bool = False,
) -> dict[str, Any] | None:
    """
    In-place backfill of collections that are present in the snapshot but
    absent from the LLM's physical mapping.

    Mutates ``data`` (the LLM's raw output dict) to add any missing entity
    or relationship entries, using the deterministic baseline's
    classification (``COLLECTION`` / ``LABEL`` / ``DEDICATED_COLLECTION`` /
    ``GENERIC_WITH_TYPE``, and ``LABELS`` when ``multi_label`` is set, as
    ``entityStrategy: "labels"`` asks). Conceptual-schema counterparts for the
    backfilled mappings are merged alongside, their endpoints named as the
    mapping names those entities.

    A name the mapping already uses is never overwritten, unless that entry names
    no collection. A relationship is then added as ``<type>_VIA_<COLLECTION>``, the
    rule for repeated types (PRD §3.4); an entity is left out and its collection
    returned in ``unmapped_collections``.

    Returns a reconciliation summary dict when a collection was missing, or
    ``None`` when the LLM output already covered every snapshot collection
    (so callers can omit the ``metadata.reconciliation`` key entirely —
    the contract says do not emit an empty key).
    """
    snapshot_col_names = [name for name in collections_by_name(snapshot) if name]
    if not snapshot_col_names:
        return None

    pm = data.get("physicalMapping")
    if not isinstance(pm, dict):
        pm = {}
        data["physicalMapping"] = pm

    covered = collections_referenced_by_mapping(pm)
    missing_set = {n for n in snapshot_col_names if n not in covered}
    if not missing_set:
        return None

    baseline = infer_baseline_from_snapshot(snapshot, multi_label=multi_label)
    baseline_pm = baseline.get("physicalMapping") or {}
    baseline_cs = baseline.get("conceptualSchema") or {}

    pm_entities = pm.setdefault("entities", {})
    pm_rels = pm.setdefault("relationships", {})
    cs = data.setdefault("conceptualSchema", {})
    if not isinstance(cs, dict):
        cs = {}
        data["conceptualSchema"] = cs
    cs_entities = cs.setdefault("entities", [])
    cs_rels = cs.setdefault("relationships", [])

    cs_entity_names = {e.get("name") for e in cs_entities if isinstance(e, dict)}
    cs_rel_types = {r.get("type") for r in cs_rels if isinstance(r, dict)}
    unmapped: set[str] = set()

    for name, entry in (baseline_pm.get("entities") or {}).items():
        col = _collection_of(entry)
        if col not in missing_set:
            continue
        if name in pm_entities and not _is_unplaced(pm_entities[name]):
            unmapped.add(col)
            continue
        pm_entities[name] = entry
        if name not in cs_entity_names:
            cs_entities.extend(
                e for e in baseline_cs.get("entities") or [] if isinstance(e, dict) and e.get("name") == name
            )
            cs_entity_names.add(name)

    renames = _entity_renames(baseline_pm.get("entities") or {}, pm_entities)
    taken = set(pm_rels) | {t for t in cs_rel_types if isinstance(t, str)}
    for rtype, entry in (baseline_pm.get("relationships") or {}).items():
        col = _collection_of(entry)
        if col not in missing_set:
            continue
        name = rtype
        if rtype in pm_rels and not _is_unplaced(pm_rels[rtype]):
            name = _qualified_name(rtype, col, taken)
        taken.add(name)
        pm_rels[name] = entry
        if name not in cs_rel_types:
            for rel in baseline_cs.get("relationships") or []:
                if isinstance(rel, dict) and rel.get("type") == rtype:
                    ends = {k: renames.get(rel[k], rel[k]) for k in ("fromEntity", "toEntity") if k in rel}
                    cs_rels.append({**rel, "type": name, **ends})
            cs_rel_types.add(name)

    # What the mapping gained, read back from it rather than counted along the way.
    backfilled = missing_set & collections_referenced_by_mapping(pm)
    unmapped -= backfilled
    if not backfilled and not unmapped:
        return None

    summary: dict[str, Any] = {
        "llm_covered_collections": len(covered & set(snapshot_col_names)),
        "snapshot_collections": len(snapshot_col_names),
        "backfilled_collections": sorted(backfilled),
        "strategy": RECONCILIATION_STRATEGY,
    }
    if unmapped:
        summary["unmapped_collections"] = sorted(unmapped)
    return summary
