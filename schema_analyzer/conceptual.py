from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .defaults import UNRESOLVED_ENDPOINT
from .errors import SchemaAnalyzerError


@dataclass
class ConceptualSchema:
    entities: list[dict[str, Any]] = field(default_factory=list)
    relationships: list[dict[str, Any]] = field(default_factory=list)
    properties: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def empty(cls) -> ConceptualSchema:
        return cls()

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ConceptualSchema:
        return cls(
            entities=list(data.get("entities", [])) if isinstance(data.get("entities", []), list) else [],
            relationships=list(data.get("relationships", []))
            if isinstance(data.get("relationships", []), list)
            else [],
            properties=list(data.get("properties", [])) if isinstance(data.get("properties", []), list) else [],
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "entities": self.entities,
            "relationships": self.relationships,
            "properties": self.properties,
        }


def _merge_repeated_relationship_types(data: dict[str, Any]) -> None:
    """One conceptual relationship per type (issue #53), as a CSI document requires.

    The physical mapping is keyed by type, so rows sharing a type (an LLM may write one
    per endpoint pair of a generic edge type) describe the same edges. They become one
    row at the first one's place: an endpoint the rows disagree on becomes
    ``UNRESOLVED_ENDPOINT``, as the baseline writes a type spanning several entity types,
    and a warning in ``metadata.warnings`` lists the pairs. Properties are merged by name.
    Raises ``VALIDATION_ERROR`` when the rows disagree on a property's definition or on
    any other key, rather than pick one. A key a row omits is unstated there, not a
    competing value: a ``description`` or ``reference`` only some rows give is kept, as
    properties only some rows give are. Only well-formed rows are merged (an object with
    a non-empty string ``type``, string endpoints, and ``properties`` absent or a list of
    objects with a string ``name``); others are left for validation. A schema with one
    row per type is left unchanged.
    """
    cs = data.get("conceptualSchema")
    rels = cs.get("relationships") if isinstance(cs, dict) else None
    if not isinstance(cs, dict) or not isinstance(rels, list):
        return
    groups: dict[str, list[int]] = {}
    for i, rel in enumerate(rels):
        if _mergeable_relationship(rel):
            groups.setdefault(rel["type"], []).append(i)
    repeated = {rel_type: idx for rel_type, idx in groups.items() if len(idx) > 1}
    if not repeated:
        return
    merged: dict[int, dict[str, Any]] = {}
    warnings: list[str] = []
    for rel_type, idx in repeated.items():
        rows = [rels[i] for i in idx]
        row: dict[str, Any] = {}
        generalized: list[str] = []
        for key in dict.fromkeys(k for r in rows for k in r):
            values = [r[key] for r in rows if key in r]
            if key == "properties":
                row[key] = _merge_relationship_properties(rel_type, values)
            elif key in ("fromEntity", "toEntity"):
                agreed = all(v == values[0] for v in values)
                row[key] = values[0] if agreed else UNRESOLVED_ENDPOINT
                if not agreed:
                    generalized.append(key)
            elif any(v != values[0] for v in values):
                raise SchemaAnalyzerError(
                    f"relationship {rel_type!r} is given {len(rows)} times with different {key!r} values; "
                    "rows of one type describe the same edges and must agree",
                    code="VALIDATION_ERROR",
                )
            else:
                row[key] = values[0]
        if generalized:
            pairs = sorted({f"{r.get('fromEntity')}→{r.get('toEntity')}" for r in rows})
            warnings.append(
                f"relationship {rel_type!r}: merged {len(rows)} rows ({', '.join(pairs)}) into "
                f"{row.get('fromEntity')}→{row.get('toEntity')}; {' and '.join(generalized)} generalized to "
                f"{UNRESOLVED_ENDPOINT!r}. Its physical mapping (edges and typeValue) is unchanged"
            )
        merged[idx[0]] = row
    dropped = {i for idx in repeated.values() for i in idx[1:]}
    cs["relationships"] = [merged.get(i, rel) for i, rel in enumerate(rels) if i not in dropped]
    if warnings:
        md = data.get("metadata")
        if not isinstance(md, dict):
            md = data["metadata"] = {}
        md.setdefault("warnings", []).extend(warnings)


def _mergeable_relationship(rel: Any) -> bool:
    """Whether *rel* is well-formed enough for :func:`_merge_repeated_relationship_types`."""
    if not isinstance(rel, dict) or not isinstance(rel.get("type"), str) or not rel["type"]:
        return False
    if not isinstance(rel.get("fromEntity"), str) or not isinstance(rel.get("toEntity"), str):
        return False
    props = rel.get("properties", [])
    return isinstance(props, list) and all(isinstance(p, dict) and isinstance(p.get("name"), str) for p in props)


def _merge_relationship_properties(rel_type: str, lists: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """The properties of rows sharing a type, once each, by name (identical definitions only)."""
    named: dict[str, dict[str, Any]] = {}
    for props in lists:
        for prop in props:
            name = prop["name"]
            if name not in named:
                named[name] = prop
            elif named[name] != prop:
                raise SchemaAnalyzerError(
                    f"relationship {rel_type!r} is given several times with different definitions of "
                    f"property {name!r}: {named[name]!r} and {prop!r}; one type has one definition per property",
                    code="VALIDATION_ERROR",
                )
    return [named[n] for n in sorted(named)]
