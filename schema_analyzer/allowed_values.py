"""A text property's observed allowed values, opt-in (PRD §3.2, issue #93).

When the caller sets ``allowed_value_limit``, the snapshot counts each distinct text
value of each top-level attribute over the same documents the attribute-counting pass
reads (:data:`.snapshot._ALLOWED_VALUES`), and keeps a list only when the evidence
supports one (:func:`qualifies`). :func:`apply_allowed_values` writes it on the
conceptual property as ``allowedValues``.

The lists are real data values: they are off by default, never part of a prompt
(:func:`without_allowed_values`), and **observed, not enforced**: nothing here turns one
into a closed range.
"""

from __future__ import annotations

from typing import Any

from .field_types import infer_type, merge_kinds, owner_evidence

#: Observed-field keys holding the lists, whole-collection and per type value.
WHOLE_KEY = "allowed_values"
BY_TYPE_KEY = "allowed_values_by_type"

#: The tool contract's range for ``analysisOptions.allowedValueLimit``.
ALLOWED_VALUE_LIMIT_MAX = 1000

#: Values read per distinct value, at least: five documents holding five different
#: names are not a list of five.
MIN_REPEAT = 2


def valid_limit(limit: Any) -> int | None:
    """*limit* when it turns the pass on (an int from 1 to the maximum), else ``None``."""
    if isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= ALLOWED_VALUE_LIMIT_MAX:
        return limit
    return None


def qualifies(values: dict[str, int], kinds: Any, limit: int) -> bool:
    """Whether a sample's ``{value: count}`` is evidence of a list (PRD §3.2).

    The attribute's type is ``string``, it has at most *limit* distinct values, and the
    values repeat: at least :data:`MIN_REPEAT` values read per distinct one.
    """
    if not values or len(values) > limit:
        return False
    if infer_type(kinds).type != "string":
        return False
    return sum(values.values()) >= MIN_REPEAT * len(values)


def entry(values: dict[str, int], *, complete: bool) -> dict[str, Any]:
    """The ``allowedValues`` record: values most frequent first (ties by value)."""
    ordered = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    return {"values": [{"value": v, "count": n} for v, n in ordered], "complete": bool(complete)}


def _as_counts(record: Any) -> dict[str, int] | None:
    if not isinstance(record, dict) or not isinstance(record.get("values"), list):
        return None
    out: dict[str, int] = {}
    for item in record["values"]:
        if isinstance(item, dict) and isinstance(item.get("value"), str) and isinstance(item.get("count"), int):
            out[item["value"]] = item["count"]
    return out


def _merged(observed: dict[str, Any], by_type: dict[str, Any], limit: int, *, documents: Any = None) -> dict[str, Any]:
    """Lists for a collection mapped whole over its type values.

    An attribute gets one only when every type value holding it has one (a type value
    over the limit has no list to add), and the sum still qualifies. ``complete`` is
    true only when every document in the collection was read across those buckets
    (untyped documents, overflow type values or a partially-sampled bucket leave it
    false).
    """
    counts_by_type = observed.get("field_counts_by_type")
    kinds_by_type = observed.get("field_kinds_by_type")
    if not isinstance(counts_by_type, dict) or not isinstance(kinds_by_type, dict):
        return {}
    sampled_by_type = observed.get("sampled_by_type")
    all_docs_read = (
        isinstance(documents, int)
        and not isinstance(documents, bool)
        and isinstance(sampled_by_type, dict)
        and sum(n for n in sampled_by_type.values() if isinstance(n, int) and not isinstance(n, bool)) == documents
    )
    holders: dict[str, list[str]] = {}
    for tv, counts in counts_by_type.items():
        for attribute in counts if isinstance(counts, dict) else {}:
            holders.setdefault(attribute, []).append(str(tv))
    out: dict[str, Any] = {}
    for attribute, tvs in holders.items():
        total: dict[str, int] = {}
        complete = all_docs_read
        for tv in tvs:
            bucket = by_type.get(tv)
            record = bucket.get(attribute) if isinstance(bucket, dict) else None
            counts = _as_counts(record)
            if counts is None or not isinstance(record, dict):
                break
            complete = complete and bool(record.get("complete"))
            for value, n in counts.items():
                total[value] = total.get(value, 0) + n
        else:
            kinds = merge_kinds([(kinds_by_type.get(tv) or {}).get(attribute) for tv in tvs])
            if qualifies(total, kinds, limit):
                out[attribute] = entry(total, complete=complete)
    return out


def apply_allowed_values(data: dict[str, Any], snapshot: dict[str, Any]) -> int:
    """Write ``allowedValues`` on each conceptual property the sample supports one for.

    Only for a snapshot made with ``allowed_value_limit``; a property whose type is not
    ``string`` after :func:`.field_types.apply_field_types` gets none. Mutates *data*;
    returns how many properties got a list.
    """
    limit = valid_limit(snapshot.get("allowed_value_limit"))
    if limit is None:
        return 0
    from .utils import collections_by_name, iter_mapped_owners

    count = 0
    for spec, col, properties in iter_mapped_owners(data, collections_by_name(snapshot)):
        evidence = owner_evidence(
            col,
            spec,
            whole_key=WHOLE_KEY,
            by_type_key=BY_TYPE_KEY,
            merge=lambda c, by_type: _merged(c["observed_fields"], by_type, limit, documents=c.get("count")),
        )
        if not evidence:
            continue
        for prop in properties:
            record = evidence.get(prop.attribute)
            counts = _as_counts(record)
            for conceptual in prop.conceptual:
                if not counts or conceptual.get("type") != "string" or not isinstance(record, dict):
                    conceptual.pop("allowedValues", None)
                    continue
                conceptual["allowedValues"] = entry(counts, complete=bool(record.get("complete")))
                count += 1
    return count


def without_allowed_values(snapshot: dict[str, Any]) -> dict[str, Any]:
    """*snapshot* without any allowed-value list (PRD §3.2: never sent to a model).

    Returns *snapshot* itself when it holds none, so a prompt is byte-identical to one
    built before the option existed.
    """
    collections = snapshot.get("collections")
    if not isinstance(collections, list):
        return snapshot
    if not any(
        isinstance(c, dict)
        and isinstance(c.get("observed_fields"), dict)
        and (WHOLE_KEY in c["observed_fields"] or BY_TYPE_KEY in c["observed_fields"])
        for c in collections
    ):
        return snapshot
    cleaned = []
    for c in collections:
        observed = c.get("observed_fields") if isinstance(c, dict) else None
        if isinstance(observed, dict) and (WHOLE_KEY in observed or BY_TYPE_KEY in observed):
            observed = {k: v for k, v in observed.items() if k not in (WHOLE_KEY, BY_TYPE_KEY)}
            c = {**c, "observed_fields": observed}
        cleaned.append(c)
    return {**snapshot, "collections": cleaned}
