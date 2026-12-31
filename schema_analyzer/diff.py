"""Structural diff between two analyses (PRD §3.13.3).

Consumers re-analyzing a database after a schema change need to know *what*
moved — which conceptual entities/relationships appeared or vanished, and which
physical mapping styles flipped (e.g. a concept that used to live in its own
collection now shares a generic collection with a type discriminator) or now
read another place (a renamed collection). This module compares two
``AnalysisResult`` payloads (or their JSON dicts) and returns a deterministic,
JSON-safe diff.

It is intentionally schema-derived and side-effect free: no database, no LLM,
no clock. The OWL/Turtle exports of two analyses can be diffed by first running
each through the analyzer and diffing the results here.
"""

from __future__ import annotations

from typing import Any

from .exports import _ENTITY_RESOLUTION_KEYS, _RELATIONSHIP_RESOLUTION_KEYS
from .owl_export import _property_field, _property_path
from .utils import (
    conceptual_entities,
    conceptual_relationships,
    entity_property_names,
    meta_get,
    normalize_analysis_dict,
)


def _mapping_entries(physical_mapping: dict[str, Any], key: str) -> dict[str, dict[str, Any]]:
    entries = physical_mapping.get(key)
    if not isinstance(entries, dict):
        return {}
    return {k: v for k, v in entries.items() if isinstance(v, dict)}


def _style_changes(prev: dict[str, dict[str, Any]], curr: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for name in sorted(set(prev) & set(curr)):
        prev_style = prev[name].get("style")
        curr_style = curr[name].get("style")
        if prev_style != curr_style:
            changes.append({"name": name, "from": prev_style, "to": curr_style})
    return changes


#: What says where a mapping reads. ``style`` has its own list; ``aliases`` are other
#: spellings of a type value, not a place.
_NOT_A_LOCATION = ("style", "aliases")


def _location_changes(
    prev: dict[str, dict[str, Any]], curr: dict[str, dict[str, Any]], keys: tuple[str, ...]
) -> list[dict[str, Any]]:
    """Mappings in both analyses that read another place, with each key's old and new value.

    A property is compared by the attribute it reads (``properties.<name>``: a name, or
    a path as a list), and only when both mappings list it.
    """
    out: list[dict[str, Any]] = []
    for name in sorted(set(prev) & set(curr)):
        p, c = prev[name], curr[name]
        changes = [
            {"key": key, "from": p.get(key), "to": c.get(key)}
            for key in keys
            if key not in _NOT_A_LOCATION and p.get(key) != c.get(key)
        ]
        for prop in sorted(set(entity_property_names(p)) & set(entity_property_names(c))):
            before, after = (_property_path(m, prop) or _property_field(m, prop) for m in (p, c))
            if before != after:
                changes.append({"key": f"properties.{prop}", "from": before, "to": after})
        if changes:
            out.append({"name": name, "changes": changes})
    return out


def _property_rows(element: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The properties of an entity or relationship that are more than a bare name, by name."""
    props = element.get("properties")
    if isinstance(props, dict):
        return {str(name): spec for name, spec in props.items() if isinstance(spec, dict)}
    rows = props if isinstance(props, list) else []
    return {p["name"]: p for p in rows if isinstance(p, dict) and isinstance(p.get("name"), str)}


def _properties_differ(prev: dict[str, Any], curr: dict[str, Any]) -> bool:
    """Whether two versions of an entity or relationship have other properties or property types.

    ``type`` and ``datatype`` are compared only where both analyses know them. One that is
    absent or ``unknown`` was not measured (an older release, an unreadable collection),
    which is not a change in the database.
    """
    if set(entity_property_names(prev)) != set(entity_property_names(curr)):
        return True
    before, after = _property_rows(prev), _property_rows(curr)
    for name in set(before) & set(after):
        p, c = before[name], after[name]
        for key in ("type", "datatype"):
            old, new = p.get(key), c.get(key)
            if old != new and all(value not in (None, "", "unknown") for value in (old, new)):
                return True
        if (p.get("multiValued") is True) != (c.get("multiValued") is True):
            return True
    return False


def _added_removed(prev_keys: set[str], curr_keys: set[str]) -> tuple[list[str], list[str]]:
    return sorted(curr_keys - prev_keys), sorted(prev_keys - curr_keys)


def diff_analyses(
    previous: Any,
    current: Any,
) -> dict[str, Any]:
    """Compare two analyses and return added/removed/changed elements.

    The result has stable, sorted lists so two diffs of the same inputs are
    byte-identical. ``changed`` entities/relationships are those present in both
    analyses whose conceptual definition differs: the property set, a property's type
    or, for relationships, the endpoints. Mapping-style flips are reported separately
    under ``mappingStyles``, and mappings that read another collection, type value or
    attribute under ``mappingLocations``. Counts, presence, allowed values, indexes and
    descriptions are not compared.
    """
    prev = normalize_analysis_dict(previous)
    curr = normalize_analysis_dict(current)

    prev_cs = prev.get("conceptualSchema") or {}
    curr_cs = curr.get("conceptualSchema") or {}
    prev_pm = prev.get("physicalMapping") or {}
    curr_pm = curr.get("physicalMapping") or {}

    prev_entities = {e["name"]: e for e in conceptual_entities(prev_cs)}
    curr_entities = {e["name"]: e for e in conceptual_entities(curr_cs)}
    ent_added, ent_removed = _added_removed(set(prev_entities), set(curr_entities))
    ent_changed: list[str] = []
    for name in sorted(set(prev_entities) & set(curr_entities)):
        if _properties_differ(prev_entities[name], curr_entities[name]):
            ent_changed.append(name)

    prev_rels = {r["type"]: r for r in conceptual_relationships(prev_cs)}
    curr_rels = {r["type"]: r for r in conceptual_relationships(curr_cs)}
    rel_added, rel_removed = _added_removed(set(prev_rels), set(curr_rels))
    rel_changed: list[str] = []
    for rtype in sorted(set(prev_rels) & set(curr_rels)):
        p, c = prev_rels[rtype], curr_rels[rtype]
        endpoints_differ = any(p.get(end) != c.get(end) for end in ("fromEntity", "toEntity"))
        if endpoints_differ or _properties_differ(p, c):
            rel_changed.append(rtype)

    prev_ent_maps, curr_ent_maps = (_mapping_entries(pm, "entities") for pm in (prev_pm, curr_pm))
    prev_rel_maps, curr_rel_maps = (_mapping_entries(pm, "relationships") for pm in (prev_pm, curr_pm))
    entity_style_changes = _style_changes(prev_ent_maps, curr_ent_maps)
    rel_style_changes = _style_changes(prev_rel_maps, curr_rel_maps)
    entity_moves = _location_changes(prev_ent_maps, curr_ent_maps, _ENTITY_RESOLUTION_KEYS)
    rel_moves = _location_changes(prev_rel_maps, curr_rel_maps, _RELATIONSHIP_RESOLUTION_KEYS)

    prev_health = _health_score(prev)
    curr_health = _health_score(curr)
    delta = curr_health - prev_health if prev_health is not None and curr_health is not None else None

    changed = bool(
        ent_added
        or ent_removed
        or ent_changed
        or rel_added
        or rel_removed
        or rel_changed
        or entity_style_changes
        or rel_style_changes
        or entity_moves
        or rel_moves
    )

    return {
        "changed": changed,
        "entities": {"added": ent_added, "removed": ent_removed, "changed": ent_changed},
        "relationships": {"added": rel_added, "removed": rel_removed, "changed": rel_changed},
        "mappingStyles": {"entities": entity_style_changes, "relationships": rel_style_changes},
        "mappingLocations": {"entities": entity_moves, "relationships": rel_moves},
        "healthScore": {"previous": prev_health, "current": curr_health, "delta": delta},
        "summary": {
            "entitiesAdded": len(ent_added),
            "entitiesRemoved": len(ent_removed),
            "entitiesChanged": len(ent_changed),
            "relationshipsAdded": len(rel_added),
            "relationshipsRemoved": len(rel_removed),
            "relationshipsChanged": len(rel_changed),
            "entityStyleChanges": len(entity_style_changes),
            "relationshipStyleChanges": len(rel_style_changes),
            "entityLocationChanges": len(entity_moves),
            "relationshipLocationChanges": len(rel_moves),
        },
    }


def _health_score(analysis: dict[str, Any]) -> int | None:
    meta = analysis.get("metadata")
    if not isinstance(meta, dict):
        return None
    score = meta_get(meta, "healthScore", "health_score")
    return int(score) if isinstance(score, (int, float)) else None
