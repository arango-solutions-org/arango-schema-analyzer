"""Attributes that hold a list of values: find them in the sample and mark them.

ArangoDB stores a multi-valued property as one attribute holding an array
(``questionsServed: ["Q1", "Q2"]``). A reader that takes the attribute as one
value binds the whole array: a lookup of one element finds nothing, and a count
of values counts documents. Reading it one element per value is right for such an
attribute and wrong for every other one (an equality an index can serve becomes a
membership test, and a document whose array is empty has no value), so a reader
needs to know which attributes are lists. This module tells it.

**What the snapshot records.** For each collection, ``observed_fields.list_fields``
names the top-level attributes that some sampled document holds as an array of
scalars (strings, numbers, booleans, null), an empty array included. The key is
written only when there is one, so a collection without lists snapshots as before.
An attribute some sampled document holds as an array containing an object or an
array is left out: its elements are not values a reader can compare, and the nested
lookup already reports a list of objects as skipped. A scalar in one document and a
list in another is a list: a scalar is a one-element list, so reading it that way
loses nothing.

**What the analysis says.** :func:`apply_list_values` marks each property mapping
whose attribute is listed, on the baseline and the LLM path alike, with
``multiValued: true``, and the conceptual property of the same name too. ``type``
keeps naming the type of one value (an element), not ``array``. Two exceptions,
taken from the collection's indexes: an attribute a geo index covers holds one point
(``[lat, lon]``) and one a vector index covers holds one embedding, so neither is
marked.

**It is a sample.** The snapshot's attribute-counting pass reads up to
``property_sample_limit`` documents per collection (``PROPERTY_SAMPLE_LIMIT``, PRD
§3.4). An attribute that holds a list only in documents the sample missed is not
marked, and a reader then binds its arrays whole, as it did before this marker existed.

A value inside a nested object (``path``) is never marked: lists below the top
level are a later step, as in :mod:`.nested_fields`.
"""

from __future__ import annotations

from typing import Any

from .utils import collections_by_name, iter_mapped_owners

#: The key a property mapping (and a conceptual property) carries when its
#: attribute holds a list, one value per element.
MULTI_VALUED_KEY = "multiValued"

#: Index types whose field holds one value even though it is stored as an array.
_ONE_VALUE_INDEX_TYPES = frozenset({"geo", "geo1", "geo2", "vector"})


def _one_value_fields(col: dict[str, Any]) -> set[str]:
    """Attributes a geo or vector index covers: stored as an array, one value."""
    out: set[str] = set()
    for idx in col.get("indexes") or []:
        if not isinstance(idx, dict):
            continue
        if str(idx.get("type", "")).lower() not in _ONE_VALUE_INDEX_TYPES:
            continue
        for field in idx.get("fields") or []:
            if isinstance(field, str):
                out.add(field)
    return out


def observed_list_fields(col: dict[str, Any]) -> set[str]:
    """The attributes of a snapshot collection to read one element per value."""
    observed = col.get("observed_fields")
    if not isinstance(observed, dict):
        return set()
    listed = {f for f in observed.get("list_fields") or [] if isinstance(f, str) and f}
    return listed - _one_value_fields(col)


def apply_list_values(data: dict[str, Any], snapshot: dict[str, Any]) -> int:
    """Mark the property mappings whose attribute holds a list; return how many.

    For each entity and relationship property that reads a top-level attribute (its
    mapping's ``field``, or the property name when there is none) of a collection whose
    sample holds that attribute as a list (:func:`observed_list_fields`), set
    ``multiValued: true`` on the mapping and on the conceptual property. A property whose
    mapping entry a model left out gets one, since that is where a reader looks. Mutates
    *data*; writes nothing when no attribute is a list, so the output of a database
    without lists is unchanged.
    """
    collections = collections_by_name(snapshot)
    lists = {name: fields for name, col in collections.items() if (fields := observed_list_fields(col))}
    count = 0
    for spec, col, properties in iter_mapped_owners(data, {name: collections[name] for name in lists}):
        fields = lists[col["name"]]
        for prop in properties:
            if prop.attribute not in fields:
                continue
            entry = prop.entry
            if entry is None:
                entries = spec.get("properties")
                if not isinstance(entries, dict):
                    entries = spec["properties"] = {}
                entry = entries[prop.name] = {"field": prop.attribute}
            entry[MULTI_VALUED_KEY] = True
            for conceptual in prop.conceptual:
                conceptual[MULTI_VALUED_KEY] = True
            count += 1
    return count
