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

from collections.abc import Callable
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


def owner_evidence(
    col: dict[str, Any],
    spec: dict[str, Any],
    *,
    whole_key: str,
    by_type_key: str,
    merge: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """What the sample recorded per attribute for one mapping entry (empty when nothing).

    A style with a type value reads that value's bucket under *by_type_key*. Any other
    reads the whole collection's record under *whole_key*, else what
    *merge* makes of the collection and the buckets of every type value.
    """
    observed = col.get("observed_fields")
    if not isinstance(observed, dict):
        return {}
    by_type = observed.get(by_type_key)
    key = _TYPE_VALUE_KEY.get(str(spec.get("style") or ""))
    if key and isinstance(by_type, dict):
        bucket = by_type.get(str(spec.get(key)))
        return bucket if isinstance(bucket, dict) else {}
    whole = observed.get(whole_key)
    if isinstance(whole, dict):
        return whole
    return merge(col, by_type) if isinstance(by_type, dict) else {}


def _merged_kinds(_col: dict[str, Any], by_type: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, list[Any]] = {}
    for bucket in by_type.values():
        for attribute, kinds in (bucket if isinstance(bucket, dict) else {}).items():
            merged.setdefault(attribute, []).append(kinds)
    return {attribute: merge_kinds(maps) for attribute, maps in merged.items()}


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
    (snapshot format 4), each property that reads a top-level attribute (the mapping
    entry's ``field``, or its own name) the sample holds is typed: conceptually with ``type``,
    ``typeEvidence`` and, when the type has one, ``datatype`` with ``datatypeSource:
    "sampled"``; its property mapping entry gets ``type`` and, for a date or date-time,
    ``encoding``. Evidence replaces whatever type the baseline or the LLM wrote; a
    property with no evidence (a nested ``path`` value, an older snapshot) is left as it
    is. Mutates *data*.
    """
    from .utils import collections_by_name, iter_mapped_owners

    count = 0
    for spec, col, properties in iter_mapped_owners(data, collections_by_name(snapshot)):
        evidence = owner_evidence(
            col, spec, whole_key="field_kinds", by_type_key="field_kinds_by_type", merge=_merged_kinds
        )
        for prop in properties:
            kinds = observed_kinds(evidence.get(prop.attribute))
            if not kinds:
                continue
            ft = infer_type(kinds)
            for conceptual in prop.conceptual:
                _write_conceptual(conceptual, ft, kinds)
            if prop.entry is not None:
                prop.entry["type"] = ft.type
                if ft.encoding:
                    prop.entry["encoding"] = ft.encoding
                else:
                    prop.entry.pop("encoding", None)
            count += 1
    return count
