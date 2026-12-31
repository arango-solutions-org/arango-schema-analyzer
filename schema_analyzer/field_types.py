"""Property types from the kinds of value a sample holds (PRD §3.2, issues #21 and #86).

The snapshot's attribute-counting pass (:data:`.snapshot._COUNT_ATTRIBUTES`) sorts every
sampled value of an attribute into one of :data:`KINDS`; a list contributes its elements,
because ``type`` names one element of a multi-valued attribute. :func:`infer_type` turns
those counts into a ``type``, an XSD ``datatype`` and, for a date or date-time, the
storage ``encoding`` arango-query-core reads (``PropertyInfo.encoding``).

**No evidence, no claim.** A mix of kinds, or no non-null value, is ``unknown``: a
default must never look like an observation. A number is never read as a date: epoch
milliseconds stay ``integer``, since nothing in a number says it is one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Every kind the counting pass reports, in the order the snapshot writes them.
KINDS: tuple[str, ...] = ("null", "boolean", "integer", "decimal", "string", "date", "datetime", "array", "object")

#: ``YYYY-MM-DD``, and only that: a date the database's date functions read as a day.
DATE_PATTERN = "^[0-9]{4}-[0-9]{2}-[0-9]{2}$"
#: ``YYYY-MM-DDThh:mm``, then seconds, a fraction and a zone as given (ISO 8601).
DATETIME_PATTERN = (
    "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}([.][0-9]+)?)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)?$"
)

#: Elements of one list sorted into kinds; the rest of a long list is not read.
LIST_ELEMENTS_SAMPLED = 50

#: The value ``type`` takes when the sample does not support one.
UNKNOWN = "unknown"

#: Where a datatype was decided: from this run's sample, or by a person or producer.
SAMPLED = "sampled"
DECLARED = "declared"

#: The storage encoding of a date or date-time string (arango-query-core
#: ``TEMPORAL_ENCODINGS``).
ISO8601 = "iso8601"


@dataclass(frozen=True)
class FieldType:
    """What a sample says about one attribute."""

    type: str
    datatype: str | None = None
    encoding: str | None = None


_SINGLE_KIND: dict[str, FieldType] = {
    "integer": FieldType("integer", "xsd:integer"),
    "boolean": FieldType("boolean", "xsd:boolean"),
    "date": FieldType("date", "xsd:date", ISO8601),
    "datetime": FieldType("datetime", "xsd:dateTime", ISO8601),
    "object": FieldType("object"),
}
_NUMBERS = frozenset({"integer", "decimal"})
_TEXT = frozenset({"string", "date", "datetime"})


def observed_kinds(kinds: Any) -> dict[str, int]:
    """The non-zero counts of a ``{kind: count}`` map, in :data:`KINDS` order."""
    if not isinstance(kinds, dict):
        return {}
    return {k: kinds[k] for k in KINDS if isinstance(kinds.get(k), int) and kinds[k] > 0}


def infer_type(kinds: Any) -> FieldType:
    """The type a sample's ``{kind: count}`` supports (PRD §3.2).

    All ``integer`` → ``integer``; ``integer`` and ``decimal`` → ``number``
    (``xsd:double``, what ArangoDB stores); all ``boolean`` → ``boolean``; all ``date``
    → ``date``; all ``datetime`` → ``datetime``; any other mix of text, dates included,
    → ``string``; all ``object`` → ``object``; anything else, or no non-null value,
    → ``unknown``.
    """
    present = {k for k in observed_kinds(kinds) if k != "null"}
    if not present:
        return FieldType(UNKNOWN)
    if len(present) == 1:
        (only,) = present
        if only in _SINGLE_KIND:
            return _SINGLE_KIND[only]
    if present <= _NUMBERS:
        return FieldType("number", "xsd:double")
    if present <= _TEXT:
        return FieldType("string", "xsd:string")
    return FieldType(UNKNOWN)


def merge_kinds(maps: list[Any]) -> dict[str, int]:
    """Sum several ``{kind: count}`` maps (a collection mapped whole over its type values)."""
    out: dict[str, int] = {}
    for kinds in maps:
        for k, n in observed_kinds(kinds).items():
            out[k] = out.get(k, 0) + n
    return {k: out[k] for k in KINDS if k in out}


# ── Writing the types into an analysis ───────────────────────────────────────

#: The mapping key holding an owner's type value, per style; a style not listed maps a
#: whole collection, so its evidence is every type value's together.
_TYPE_VALUE_KEY: dict[str, str] = {"LABEL": "typeValue", "LABELS": "labelValue", "GENERIC_WITH_TYPE": "typeValue"}


def _evidence(col: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """``{attribute: {kind: count}}`` for one mapping entry (empty when the snapshot has none)."""
    observed = col.get("observed_fields")
    if not isinstance(observed, dict):
        return {}
    by_type = observed.get("field_kinds_by_type")
    key = _TYPE_VALUE_KEY.get(str(spec.get("style") or ""))
    if key and isinstance(by_type, dict):
        bucket = by_type.get(str(spec.get(key)))
        return bucket if isinstance(bucket, dict) else {}
    whole = observed.get("field_kinds")
    if isinstance(whole, dict):
        return whole
    if isinstance(by_type, dict):
        merged: dict[str, list[Any]] = {}
        for bucket in by_type.values():
            for attribute, kinds in (bucket if isinstance(bucket, dict) else {}).items():
                merged.setdefault(attribute, []).append(kinds)
        return {attribute: merge_kinds(maps) for attribute, maps in merged.items()}
    return {}


def _write_conceptual(prop: dict[str, Any], ft: FieldType, kinds: dict[str, int]) -> None:
    prop["type"] = ft.type
    prop["typeEvidence"] = {"values": sum(kinds.values()), "kinds": kinds}
    if prop.get("datatypeSource") == DECLARED:
        return  # a person's or producer's datatype is never replaced by a sample (#86)
    if ft.datatype:
        prop["datatype"] = ft.datatype
        prop["datatypeSource"] = SAMPLED
    else:
        prop.pop("datatype", None)
        prop.pop("datatypeSource", None)


def apply_field_types(data: dict[str, Any], snapshot: dict[str, Any]) -> int:
    """Write each property's sampled type (PRD §3.2); return how many were typed.

    For every entity and relationship whose mapping reads a collection with kind counts
    (snapshot format 4), each conceptual property that reads a top-level attribute (the
    mapping entry's ``field``, or its own name) the sample holds gets ``type``,
    ``typeEvidence`` and, when the type has one, ``datatype`` with ``datatypeSource:
    "sampled"``; its property mapping entry gets ``type`` and, for a date or date-time,
    ``encoding``. Evidence replaces whatever type the baseline or the LLM wrote; a
    property with no evidence (a nested ``path`` value, an older snapshot) is left as it
    is. Mutates *data*.
    """
    from .utils import collections_by_name

    collections = collections_by_name(snapshot)
    pm = data.get("physicalMapping")
    cs = data.get("conceptualSchema")
    count = 0
    for kind, coll_key, key in (
        ("entities", "collectionName", "name"),
        ("relationships", "edgeCollectionName", "type"),
    ):
        specs = pm.get(kind) if isinstance(pm, dict) else None
        elements = cs.get(kind) if isinstance(cs, dict) else None
        if not isinstance(specs, dict) or not isinstance(elements, list):
            continue
        by_owner = {str(e.get(key)): e for e in elements if isinstance(e, dict)}
        for owner, spec in specs.items():
            if not isinstance(spec, dict):
                continue
            col = collections.get(str(spec.get(coll_key) or spec.get("collectionName") or ""))
            element = by_owner.get(str(owner))
            if col is None or element is None:
                continue
            evidence = _evidence(col, spec)
            if not evidence:
                continue
            raw_entries = spec.get("properties")
            entries: dict[str, Any] = raw_entries if isinstance(raw_entries, dict) else {}
            for prop in element.get("properties") or []:
                if not isinstance(prop, dict) or not isinstance(prop.get("name"), str):
                    continue
                entry = entries.get(prop["name"])
                if isinstance(entry, dict) and "path" in entry:
                    continue
                field = entry.get("field") if isinstance(entry, dict) else None
                kinds = observed_kinds(evidence.get(field if isinstance(field, str) and field else prop["name"]))
                if not kinds:
                    continue
                ft = infer_type(kinds)
                _write_conceptual(prop, ft, kinds)
                if isinstance(entry, dict):
                    entry["type"] = ft.type
                    if ft.encoding:
                        entry["encoding"] = ft.encoding
                    else:
                        entry.pop("encoding", None)
                count += 1
    return count
