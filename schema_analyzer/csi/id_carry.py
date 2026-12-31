"""Carry mapping ids forward from the last published CSI document (issue #52).

An id names a physical location, not a conceptual name: a mapping entry keeps the id
it had in ``previous`` for as long as it describes the same location, whatever the
entity or property is now called. :func:`carry_mapping_ids` copies those ids onto the
document before :func:`._mint_mapping_ids` mints the rest, and returns every id
``previous`` used so minting never hands one of them to a different location.

Locations (each compared only against the same kind in ``previous``):

* entity: ``relation`` (``kind``, ``schema``, ``name``) when present, else
  ``collectionName`` plus the style's discriminator (``typeField``/``typeValue`` for
  ``LABEL``, ``labelsField``/``labelValue`` for ``LABELS``);
* relationship: ``relation`` when present, else ``edgeCollectionName`` plus
  ``typeField``/``typeValue`` for ``GENERIC_WITH_TYPE``;
* property, within a matched entry: on a relational entry the column whose
  ``property`` names it (no column, no match); otherwise ``path``, else ``field``,
  else the property name (CSI: "with neither, the property name is the attribute").
  A literal dotted ``field`` and a ``path`` are different locations;
* foreign-key ``reference``: ``fromCollection``, ``fromFields``, ``toCollection``,
  ``toKeyFields``, field order included.

An entry with no location (no collection, edge collection or relation) is never
matched; it is minted as before. Two entries on either side sharing a location that
the other side also has is ambiguous and refused, never resolved by picking one.
"""

from __future__ import annotations

import copy
from typing import Any

from ..errors import SchemaAnalyzerError

Location = tuple[Any, ...]


def _relation(spec: dict[str, Any]) -> Location | None:
    rel = spec.get("relation")
    if isinstance(rel, dict) and isinstance(rel.get("name"), str):
        return ("relation", rel.get("kind"), rel.get("schema"), rel["name"])
    return None


def entity_location(spec: dict[str, Any]) -> Location | None:
    """Where an entity mapping reads its records, or ``None`` when it does not say."""
    relation = _relation(spec)
    if relation:
        return relation
    collection = spec.get("collectionName")
    if not isinstance(collection, str) or not collection:
        return None
    if spec.get("style") == "LABEL":
        return ("label", collection, spec.get("typeField"), spec.get("typeValue"))
    if spec.get("style") == "LABELS":
        return ("labels", collection, spec.get("labelsField"), spec.get("labelValue"))
    return ("collection", collection)


def relationship_location(spec: dict[str, Any]) -> Location | None:
    """Where a physical relationship mapping reads its edges, or ``None``."""
    relation = _relation(spec)
    if relation:
        return relation
    edges = spec.get("edgeCollectionName")
    if not isinstance(edges, str) or not edges:
        return None
    if spec.get("style") == "GENERIC_WITH_TYPE":
        return ("edge", edges, spec.get("typeField"), spec.get("typeValue"))
    return ("edge", edges)


def is_lat_lon_pair(entry: dict[str, Any]) -> bool:
    """Whether a property mapping stores a point in two attributes (``geometry.fields``, CSI 1.3)."""
    geometry = entry.get("geometry")
    return isinstance(geometry, dict) and geometry.get("encoding") == "latLonPair"


def property_locations(spec: dict[str, Any]) -> dict[str, Location]:
    """Property name → where its value is stored, for each locatable property of *spec*."""
    props = spec.get("properties")
    if not isinstance(props, dict):
        return {}
    if _relation(spec):  # relational: only a column's ``property`` reference locates a value
        columns = spec.get("columns")
        return {
            c["property"]: ("column", c["name"])
            for c in (columns if isinstance(columns, list) else [])
            if isinstance(c, dict)
            and isinstance(c.get("name"), str)
            and isinstance(c.get("property"), str)
            and c["property"] in props
        }
    out: dict[str, Location] = {}
    for name, entry in props.items():
        entry = entry if isinstance(entry, dict) else {}
        if is_lat_lon_pair(entry):  # stored in two attributes, not under the property's name
            fields = entry["geometry"].get("fields")
            names = fields if isinstance(fields, list) else []
            out[name] = ("latLonPair", tuple(tuple(n) if isinstance(n, list) else (n,) for n in names))
        elif isinstance(entry.get("path"), list):
            out[name] = ("path", tuple(entry["path"]))
        elif isinstance(entry.get("field"), str):
            out[name] = ("field", entry["field"])
        else:
            out[name] = ("field", name)
    return out


def reference_location(reference: dict[str, Any]) -> Location | None:
    """The join a foreign-key ``reference`` describes, or ``None`` when incomplete."""
    from_fields, to_fields = reference.get("fromFields"), reference.get("toKeyFields")
    if not (
        isinstance(reference.get("fromCollection"), str)
        and isinstance(reference.get("toCollection"), str)
        and isinstance(from_fields, list)
        and isinstance(to_fields, list)
    ):
        return None
    return ("reference", reference["fromCollection"], tuple(from_fields), reference["toCollection"], tuple(to_fields))


def _publisher(document: dict[str, Any]) -> str | None:
    prov = document.get("provenance")
    publisher = prov.get("publisher") if isinstance(prov, dict) else None
    uri = publisher.get("uri") if isinstance(publisher, dict) else None
    return uri.rstrip("/") if isinstance(uri, str) and uri else None


def _source(document: dict[str, Any]) -> dict[str, Any]:
    prov = document.get("provenance")
    source = prov.get("source") if isinstance(prov, dict) else None
    return source if isinstance(source, dict) else {}


def mapping_ids(document: dict[str, Any]) -> set[str]:
    """Every mapping id *document* uses."""
    out: set[str] = set()
    physical = document.get("arangoPhysicalMapping") or document.get("physicalMapping")
    for kind in ("entities", "relationships"):
        specs = physical.get(kind) if isinstance(physical, dict) else None
        for spec in specs.values() if isinstance(specs, dict) else []:
            if not isinstance(spec, dict):
                continue
            if isinstance(spec.get("id"), str):
                out.add(spec["id"])
            prop_ids = spec.get("propertyIds")
            out.update(v for v in (prop_ids.values() if isinstance(prop_ids, dict) else []) if isinstance(v, str))
    for _, ref in _references(document):
        if isinstance(ref.get("id"), str):
            out.add(ref["id"])
    return out


def _check_same_source(ours: dict[str, Any], theirs: dict[str, Any], field: str) -> None:
    """Refuse a *previous* whose stated source is not this analysis's (see :func:`carry_mapping_ids`)."""

    def stated(source: dict[str, Any], key: str) -> str | None:
        value = source.get(key)
        return value if isinstance(value, str) and value else None

    for key in ("kind", "ref"):
        now, before = stated(ours, key), stated(theirs, key)
        if (now is None) != (before is None):
            side, other = ("this analysis", field) if now else (field, "this analysis")
            raise SchemaAnalyzerError(
                f"{side} names provenance.source.{key} {now or before!r} and {other} names none; "
                "mapping ids are carried only when both documents state the same source, or neither does",
                code="INVALID_REQUEST",
            )
        if now and before and now != before:
            raise SchemaAnalyzerError(
                f"{field} describes source {key} {before!r}, this analysis {now!r}; "
                "mapping ids are carried only within one source",
                code="INVALID_REQUEST",
            )


def _references(document: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """``(relationship type, reference)`` for each lifted foreign-key reference."""
    conceptual = document.get("conceptualModel")
    rels = conceptual.get("relationships") if isinstance(conceptual, dict) else None
    return [
        (str(r.get("type")), r["reference"])
        for r in (rels if isinstance(rels, list) else [])
        if isinstance(r, dict) and isinstance(r.get("reference"), dict)
    ]


def _by_location(items: list[tuple[str, Location | None]]) -> dict[Location, list[str]]:
    out: dict[Location, list[str]] = {}
    for name, location in items:
        if location is not None:
            out.setdefault(location, []).append(name)
    return out


class _Carry:
    """Collects carried ids and the problems that stop the carry."""

    def __init__(self, field: str) -> None:
        self.field = field
        self.problems: list[str] = []

    def pairs(self, what: str, current: dict[Location, list[str]], previous: dict[Location, list[str]]):
        """``(current, previous)`` name pairs sharing one location; ambiguity is recorded."""
        for location, names in sorted(current.items(), key=lambda kv: repr(kv[0])):
            before = previous.get(location)
            if not before:
                continue
            if len(names) > 1 or len(before) > 1:
                self.problems.append(
                    f"{what} {sorted(names)} and {self.field} {what} {sorted(before)} share the physical location "
                    f"{list(location)}; a location must match one entry on each side"
                )
                continue
            yield names[0], before[0]

    def put(self, target: dict[str, Any], key: str, value: Any, where: str) -> None:
        """Carry *value* to ``target[key]``; an id already there must be the same one."""
        if not isinstance(value, str):
            return
        held = target.get(key)
        if held is None:
            target[key] = value
        elif held != value:
            self.problems.append(
                f"{where} carries id {held!r}, but its physical location had {value!r} in {self.field}"
            )


def carry_mapping_ids(
    doc: dict[str, Any], previous: dict[str, Any], base: str, field: str = "previous"
) -> tuple[dict[str, Any], frozenset[str] | None]:
    """Copy *previous*'s ids onto *doc*'s entries at the same physical locations.

    Returns the new document and the ids to reserve while minting, or ``(doc, None)``
    when *previous* was not published under *base*: its ids belong to another
    namespace (a deliberate publisher move, or a document without ids), so there is
    nothing to carry or reserve.

    Source: the caller passing *previous* with the publisher URI of this export is the
    attestation that *previous* is this publication's immediate predecessor. When both
    documents state ``provenance.source.ref`` they must also agree on it and on
    ``kind``; a ``kind`` or ``ref`` on only one side, or a differing ``kind`` or ``ref``,
    is refused and nothing is carried. When neither states a ``ref``, the attestation stands
    alone: a wrong *previous* published under the same URI cannot be detected from the
    documents. ``fingerprint`` is ignored: it hashes the whole schema snapshot and
    changes with any schema change, so it names a state, not a source.

    Raises :class:`SchemaAnalyzerError` (``INVALID_REQUEST``) for such a source
    mismatch, invalid ids in *previous*, an ambiguous location, or an entry whose id
    conflicts with its location's old one. *doc* is copied before any write; *previous*
    is only read.
    """
    if _publisher(previous) != base.rstrip("/"):
        return doc, None
    from . import _identity_issues

    issues = _identity_issues(previous)
    if issues:
        raise SchemaAnalyzerError(f"{field} has invalid mapping ids: " + "; ".join(issues), code="INVALID_REQUEST")
    _check_same_source(_source(doc), _source(previous), field)

    doc = copy.deepcopy(doc)  # never mutate the caller's analysis; *previous* is only read
    carry = _Carry(field)
    before_physical = previous.get("arangoPhysicalMapping") or previous.get("physicalMapping") or {}
    physical = doc["arangoPhysicalMapping"]
    for kind, locate in (("entities", entity_location), ("relationships", relationship_location)):
        raw_now, raw_before = physical.get(kind), before_physical.get(kind)
        now: dict[str, Any] = raw_now if isinstance(raw_now, dict) else {}
        before: dict[str, Any] = raw_before if isinstance(raw_before, dict) else {}
        located_now = _by_location([(n, locate(s)) for n, s in now.items() if isinstance(s, dict)])
        located_before = _by_location([(n, locate(s)) for n, s in before.items() if isinstance(s, dict)])
        for name, old in carry.pairs(kind, located_now, located_before):
            spec, old_spec = now[name], before[old]
            where = f"arangoPhysicalMapping.{kind}.{name}"
            carry.put(spec, "id", old_spec.get("id"), where)
            old_ids = old_spec.get("propertyIds")
            # A non-object propertyIds on the analysis is left for _identity_issues to refuse.
            if not isinstance(old_ids, dict) or not isinstance(spec.get("propertyIds", {}), dict):
                continue
            props_now = _by_location([(p, loc) for p, loc in property_locations(spec).items()])
            props_before = _by_location([(p, loc) for p, loc in property_locations(old_spec).items()])
            for prop, old_prop in carry.pairs(f"{where} properties", props_now, props_before):
                if isinstance(old_ids.get(old_prop), str):
                    carry.put(
                        spec.setdefault("propertyIds", {}), prop, old_ids[old_prop], f"{where}.propertyIds.{prop}"
                    )

    refs_now, refs_before = _references(doc), _references(previous)
    # Keyed by position: two relationships may share a type (issue #53), a position is unique.
    located_now = _by_location([(str(i), reference_location(r)) for i, (_, r) in enumerate(refs_now)])
    located_before = _by_location([(str(i), reference_location(r)) for i, (_, r) in enumerate(refs_before)])
    for i, old in carry.pairs("references", located_now, located_before):
        rel_type, ref = refs_now[int(i)]
        carry.put(ref, "id", refs_before[int(old)][1].get("id"), f"conceptualModel.relationships.{rel_type}.reference")

    if carry.problems:
        raise SchemaAnalyzerError(
            f"cannot carry mapping ids from {field}: " + "; ".join(carry.problems), code="INVALID_REQUEST"
        )
    return doc, frozenset(mapping_ids(previous))
