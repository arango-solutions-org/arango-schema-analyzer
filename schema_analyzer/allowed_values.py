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

from .field_types import _TYPE_VALUE_KEY, infer_type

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


def _evidence(col: dict[str, Any], spec: dict[str, Any], limit: int) -> dict[str, Any]:
    """``{attribute: allowedValues record}`` for one mapping entry."""
    observed = col.get("observed_fields")
    if not isinstance(observed, dict):
        return {}
    by_type = observed.get(BY_TYPE_KEY)
    key = _TYPE_VALUE_KEY.get(str(spec.get("style") or ""))
    if key and isinstance(by_type, dict):
        bucket = by_type.get(str(spec.get(key)))
        return bucket if isinstance(bucket, dict) else {}
    whole = observed.get(WHOLE_KEY)
    if isinstance(whole, dict):
        return whole
    if isinstance(by_type, dict):
        return _merged(observed, by_type, limit, documents=col.get("count"))
    return {}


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
        kinds: dict[str, int] = {}
        for tv in tvs:
            bucket = by_type.get(tv)
            record = bucket.get(attribute) if isinstance(bucket, dict) else None
            counts = _as_counts(record)
            if counts is None or not isinstance(record, dict):
                break
            complete = complete and bool(record.get("complete"))
            for value, n in counts.items():
                total[value] = total.get(value, 0) + n
            for kind, n in ((kinds_by_type.get(tv) or {}).get(attribute) or {}).items():
                if isinstance(n, int):
                    kinds[kind] = kinds.get(kind, 0) + n
        else:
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
            evidence = _evidence(col, spec, limit)
            if not evidence:
                continue
            raw_entries = spec.get("properties")
            entries: dict[str, Any] = raw_entries if isinstance(raw_entries, dict) else {}
            for prop in element.get("properties") or []:
                if not isinstance(prop, dict) or not isinstance(prop.get("name"), str):
                    continue
                mapping = entries.get(prop["name"])
                if isinstance(mapping, dict) and "path" in mapping:
                    continue
                field = mapping.get("field") if isinstance(mapping, dict) else None
                record = evidence.get(field if isinstance(field, str) and field else prop["name"])
                counts = _as_counts(record)
                if not counts or prop.get("type") != "string" or not isinstance(record, dict):
                    prop.pop("allowedValues", None)
                    continue
                prop["allowedValues"] = entry(counts, complete=bool(record.get("complete")))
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
