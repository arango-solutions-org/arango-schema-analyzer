"""Redaction of physical snapshots before LLM egress (PRD §4.3).

When an LLM provider is configured, the physical schema snapshot — which can
include sampled documents and sampled field-value distributions — is sent to a
third-party API. That is customer-configured data egress, and some deployments
need to scrub the actual *data values* first while still letting the model see
the *structure* (collections, field names, indexes) it needs to infer a good
conceptual model.

Redaction is applied only to the copy of the snapshot handed to
``_build_prompt``; the local snapshot used for fingerprinting, baseline
inference, reconciliation, and statistics is always the unredacted original, so
output quality and grounding are unaffected by what was withheld from the
vendor.

Four independent, composable modes are supported:

* ``strip_samples`` — drop ``sample_documents`` / ``sample_edges`` entirely.
* ``mask_field_values`` — replace concrete *data values* (type-discriminator
  values) with opaque tokens while preserving field names, distinct-value
  counts, and structure. A single snapshot-wide value→token map is used so the
  same value masks to the same token everywhere it appears:
  ``sample_field_value_counts`` / ``sample_field_value_overflow`` values,
  ``observed_fields.by_type`` keys (and the ``field_counts_by_type`` /
  ``field_kinds_by_type`` / ``sampled_by_type`` keys beside them), ``label_cooccurrence`` labels, and
  ``edge_endpoints``: the relation keys of ``entity_types_by_relation`` and
  ``collections_by_relation``, and the endpoint entity types. Those come from every edge,
  so they get tokens even when no count lists them. Collection names are left intact
  because they are not field data.
  A collection's validation rule keeps its structure (field names, types, which fields
  are required, sizes) and loses everything that can state a value: ``enum``, ``const``,
  ``default`` and ``examples`` become the same tokens, and patterns, numeric limits,
  descriptions and the rule's message become ``<redacted>``, as does the expression of a
  computed value. ``_RULE_KEYS_WITHOUT_VALUES`` lists what is kept, so a keyword nobody
  has checked is withheld.
* ``mask_field_names`` — replace document *field names* with opaque, name-like
  ``redacted_field_N`` tokens before egress, then **round-trip** them back to the
  real names in the LLM output. A single snapshot-wide name→token map masks
  every field-name occurrence (``candidate_type_fields``, ``list_type_fields``,
  ``sample_field_value_counts`` / ``sample_field_value_overflow`` /
  ``sample_field_distinct_counts`` / ``sample_field_present_counts`` keys,
  ``observed_fields.fields`` / ``list_fields`` / ``by_type`` value lists, the
  ``field_counts`` / ``field_kinds`` keys (whole and by type), ``indexes[*].fields``, ``label_cooccurrence`` keys,
  ``edge_endpoints.endpoint_type_fields``, and sample-document keys at any depth),
  excluding ArangoDB system fields (``_key`` / ``_from`` / ``_to`` / …). The
  caller (:class:`AgenticSchemaAnalyzer`) applies the map to the prompt snapshot
  and then calls :func:`unmask_field_names` on the model's response so the
  conceptual schema and physical mapping carry the real names again. Because the
  token pattern ``redacted_field_<int>`` is un-masked by exact regex match, it is
  robust to the tokens appearing standalone (property names) or embedded in prose
  (descriptions). What can name a field but tells the model nothing it needs is
  withheld instead: a collection's server ``properties`` (shard keys, validation schema,
  computed values), a graph's ``smartGraphAttribute``, and every index setting outside
  ``_INDEX_KEYS_WITHOUT_NAMES`` (its name, stored values, sort).
* ``screen_field_values`` — the per-field form of ``mask_field_values``. The
  caller passes a function ``(collection, field, values) -> bool``; it is asked
  once per field that has sampled values in a collection, and a field it picks
  has its values masked the way ``mask_field_values`` masks every field (same
  ``<redacted>:N`` tokens, also in ``by_type`` keys and edge endpoints), and its
  values in sample documents replaced by ``<redacted>``. A nested object or a
  list is offered under its top-level field, with every string and number inside
  it, and picking it withholds the whole value. The screen is also asked about each
  collection's ``_key``, with every key of it the samples show: its documents' own
  keys and the key part of any sampled ``_id`` / ``_from`` / ``_to``, or of any other
  sampled ``<collection>/<key>`` string, pointing into it, so a collection that is
  only referenced is asked about too. Picking it gives
  each of those documents a ``<redacted-key>:N`` token (numbered in the order first
  seen) as its ``_key``, and in place of every string in a sample document that is
  exactly its id (``_id``, ``_from`` / ``_to``, or an ordinary reference field such
  as ``personId``), keeping the ``collection/`` prefix so the model still sees what
  connects to what. A bare key in an ordinary field (``customerKey``) cannot be told
  from an ordinary value, so it is left to the screen, which is asked about that
  field with those values; a picked field is withheld whole. A collection with a picked
  field also has its validation rule and computed values masked, all fields of them: a
  rule can state a field's values far from its name (``$ref``, ``if``/``then``). Every other
  value goes out unchanged, so a caller can withhold personal data and still let the
  model see type values like ``"Person"``. Library-only: a function cannot come from
  a request, so ``from_dict`` never sets it. With ``mask_field_values`` also set, that
  mode's tokens mask the value counts, and the screen still withholds the picked
  fields and keys in sample documents (which ``mask_field_values`` leaves as they are).
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

REDACTED_VALUE_TOKEN = "<redacted>"
REDACTED_KEY_TOKEN = "<redacted-key>"
FIELD_NAME_TOKEN_PREFIX = "redacted_field_"

_SAMPLE_KEYS = ("sample_documents", "sample_edges")

#: The index settings that cannot name a field. With field names masked, an index keeps
#: these and its masked ``fields``; an allowlist, so a setting a later server adds is
#: withheld until someone checks it.
_INDEX_KEYS_WITHOUT_NAMES = ("type", "unique", "sparse", "deduplicate", "vci")

# ArangoDB system / structural fields that are not sensitive user data and must
# stay intact so the LLM (and downstream reconciliation) can reason about edges.
_SYSTEM_FIELD_NAMES = frozenset({"_key", "_id", "_rev", "_from", "_to"})

# A key can hold personal data (``persons/ann.lee@example.com``), so the screen is asked
# about each collection's keys, gathered from these fields across all samples.
_DOCUMENT_ID_FIELDS = ("_id", "_from", "_to")

_FIELD_TOKEN_RE = re.compile(re.escape(FIELD_NAME_TOKEN_PREFIX) + r"\d+")

_VALUE_COUNT_KEYS = ("sample_field_value_counts", "sample_field_value_overflow")

#: The parts of ``observed_fields`` keyed by type value.
_BY_TYPE_KEYS = ("by_type", "nested_paths_by_type", "field_counts_by_type", "field_kinds_by_type", "sampled_by_type")

#: The parts of ``edge_endpoints`` keyed by relation type value, and the lists of entity
#: type values inside them. ``collections_by_relation`` lists collection names, kept.
_BY_RELATION_KEYS = ("entity_types_by_relation", "collections_by_relation")
_ENTITY_TYPE_SIDES = ("from_entity_types", "to_entity_types")

#: JSON Schema keywords that cannot hold a data value, so masking values keeps them. An
#: allowlist: everything else in a rule is withheld, apart from the keywords below, which
#: hold subschemas or values.
_RULE_KEYS_WITHOUT_VALUES = frozenset(
    {
        *("type", "format", "required", "dependentRequired", "$ref", "uniqueItems"),
        *("minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties"),
        *("minContains", "maxContains", "nullable", "readOnly", "writeOnly", "deprecated"),
    }
)
#: Keywords holding one subschema, or a list of them.
_RULE_SUBSCHEMAS = frozenset(
    {
        *("items", "additionalItems", "prefixItems", "unevaluatedItems", "contains"),
        *("additionalProperties", "unevaluatedProperties", "propertyNames"),
        *("allOf", "anyOf", "oneOf", "not", "if", "then", "else"),
    }
)
#: Keywords holding subschemas by name; the names are field or definition names.
_RULE_SUBSCHEMA_MAPS = frozenset(
    {"properties", "patternProperties", "definitions", "$defs", "dependentSchemas", "dependencies"}
)
_RULE_VALUE_LISTS = frozenset({"enum", "examples"})
_RULE_VALUES = frozenset({"const", "default"})
#: The same allowlist for the settings around the rule, and for one computed value.
_SCHEMA_KEYS_WITHOUT_VALUES = frozenset({"level", "type"})
_COMPUTED_KEYS_WITHOUT_VALUES = frozenset({"name", "overwrite", "computeOn", "failOnWarning", "keepNull"})

#: ``(collection, field, sampled values) -> True`` withholds that field's values.
FieldValueScreen = Callable[[str, str, list[str]], bool]


@dataclass(frozen=True)
class RedactionOptions:
    strip_samples: bool = False
    mask_field_values: bool = False
    mask_field_names: bool = False
    screen_field_values: FieldValueScreen | None = None

    @property
    def active(self) -> bool:
        return (
            self.strip_samples
            or self.mask_field_values
            or self.mask_field_names
            or self.screen_field_values is not None
        )

    @classmethod
    def from_dict(cls, data: Any) -> RedactionOptions:
        if not isinstance(data, dict):
            return cls()
        return cls(
            strip_samples=bool(data.get("stripSamples", False)),
            mask_field_values=bool(data.get("maskFieldValues", False)),
            mask_field_names=bool(data.get("maskFieldNames", False)),
        )


def _collect_sensitive_values(collections: list[Any]) -> dict[str, str]:
    """Build a deterministic value→token map from every data value in the snapshot.

    Sources are the discriminator-value spaces (``sample_field_value_counts``
    values and ``observed_fields.by_type`` keys), the relation and entity types of edge
    endpoints, and the values a validation rule states. Sorting before assignment keeps the mapping stable across runs.
    """
    values: set[str] = set()
    for entry in collections:
        if not isinstance(entry, dict):
            continue
        for svc_key in ("sample_field_value_counts", "sample_field_value_overflow"):
            svc = entry.get(svc_key)
            if isinstance(svc, dict):
                for items in svc.values():
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and "value" in item:
                                values.add(str(item["value"]))
        observed = entry.get("observed_fields")
        if isinstance(observed, dict):
            for key in _BY_TYPE_KEYS:
                if isinstance(observed.get(key), dict):
                    values.update(str(k) for k in observed[key])
        values.update(_cooccurring_labels(entry))
        relations, entity_types = _endpoint_values(entry)
        values.update(relations, entity_types)
        _mask_stated_values(entry, lambda value: values.add(str(value)))
    return {v: f"{REDACTED_VALUE_TOKEN}:{i}" for i, v in enumerate(sorted(values))}


def _endpoint_values(entry: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The relation types and the entity types that ``edge_endpoints`` names."""
    relations: set[str] = set()
    entity_types: set[str] = set()
    endpoints = entry.get("edge_endpoints")
    if isinstance(endpoints, dict):
        for key in _BY_RELATION_KEYS:
            by_rel = endpoints.get(key)
            if isinstance(by_rel, dict):
                relations.update(str(rel) for rel in by_rel)
                for info in by_rel.values():
                    if isinstance(info, dict):
                        for side in _ENTITY_TYPE_SIDES:
                            entity_types.update(str(v) for v in info.get(side) or [])
    return relations, entity_types


def _mask_stated_values(entry: dict[str, Any], token: Callable[[Any], Any]) -> dict[str, Any]:
    """The collection properties that state data values, masked: validation rule, computed values.

    ``token`` maps one stated value to its replacement. Returns only the properties the
    collection has; the caller puts them back.
    """
    props = entry.get("properties")
    if not isinstance(props, dict):
        return {}
    masked: dict[str, Any] = {}
    schema = props.get("schema")
    if isinstance(schema, dict):
        masked["schema"] = {
            k: _mask_rule(v, token) if k == "rule" else v if k in _SCHEMA_KEYS_WITHOUT_VALUES else REDACTED_VALUE_TOKEN
            for k, v in schema.items()
        }
    computed = props.get("computedValues")
    if isinstance(computed, list):
        masked["computedValues"] = [
            {k: v if k in _COMPUTED_KEYS_WITHOUT_VALUES else REDACTED_VALUE_TOKEN for k, v in c.items()}
            for c in computed
            if isinstance(c, dict)
        ]
    return masked


def _mask_rule(node: Any, token: Callable[[Any], Any]) -> Any:
    """A validation rule (or a list of rules) with every value it states replaced.

    Structure is kept; a keyword that is not known to be free of values becomes
    ``<redacted>``.
    """
    if isinstance(node, list):
        return [_mask_rule(item, token) for item in node]
    if isinstance(node, bool):  # a boolean schema: anything, or nothing, is allowed
        return node
    if not isinstance(node, dict):
        return REDACTED_VALUE_TOKEN
    masked: dict[str, Any] = {}
    for key, value in node.items():
        if key in _RULE_KEYS_WITHOUT_VALUES:
            masked[key] = value
        elif key in _RULE_SUBSCHEMAS:
            masked[key] = _mask_rule(value, token)
        elif key in _RULE_SUBSCHEMA_MAPS and isinstance(value, dict):
            masked[key] = {
                # ``dependencies`` may list field names instead of holding a subschema.
                name: sub if key == "dependencies" and isinstance(sub, list) else _mask_rule(sub, token)
                for name, sub in value.items()
            }
        elif key in _RULE_VALUE_LISTS and isinstance(value, list):
            # A null says the field may be empty; it is not a data value.
            masked[key] = [None if item is None else token(item) for item in value]
        elif key in _RULE_VALUES:
            masked[key] = None if value is None else token(value)
        else:
            masked[key] = REDACTED_VALUE_TOKEN
    return masked


def _cooccurring_labels(entry: dict[str, Any], fields: set[str] | None = None) -> set[str]:
    """Every label in ``label_cooccurrence``, only under ``fields`` when given."""
    labels: set[str] = set()
    lc = entry.get("label_cooccurrence")
    if isinstance(lc, dict):
        for field, by_primary in lc.items():
            if (fields is None or field in fields) and isinstance(by_primary, dict):
                for primary, others in by_primary.items():
                    labels.add(str(primary))
                    if isinstance(others, dict):
                        labels.update(str(o) for o in others)
    return labels


def _mask_label_cooccurrence(entry: dict[str, Any], token_map: dict[str, str]) -> None:
    lc = entry.get("label_cooccurrence")
    if not isinstance(lc, dict):
        return
    masked: dict[str, Any] = {}
    for field, by_primary in lc.items():
        if not isinstance(by_primary, dict):
            masked[field] = by_primary
            continue
        masked[field] = {
            token_map.get(str(p), str(p)): (
                {token_map.get(str(o), str(o)): n for o, n in others.items()} if isinstance(others, dict) else others
            )
            for p, others in by_primary.items()
        }
    entry["label_cooccurrence"] = masked


def _scalar_leaves(value: Any) -> list[str]:
    """Every string and number in ``value``, however deep in objects and lists."""
    if isinstance(value, dict):
        return [leaf for v in value.values() for leaf in _scalar_leaves(v)]
    if isinstance(value, list):
        return [leaf for v in value for leaf in _scalar_leaves(v)]
    return [str(value)] if isinstance(value, (str, int, float)) else []


def _sampled_values_by_field(entry: dict[str, Any]) -> dict[str, list[str]]:
    """Every sampled value of each non-system field in one collection entry.

    A nested object or list counts as one top-level field holding every value inside it.
    """
    by_field: dict[str, list[str]] = {}
    for svc_key in _VALUE_COUNT_KEYS:
        svc = entry.get(svc_key)
        if isinstance(svc, dict):
            for field, items in svc.items():
                if isinstance(items, list):
                    by_field.setdefault(field, []).extend(
                        str(item["value"]) for item in items if isinstance(item, dict) and "value" in item
                    )
    for sk in _SAMPLE_KEYS:
        for doc in entry.get(sk) or []:
            if isinstance(doc, dict):
                for field, value in doc.items():
                    leaves = [] if field in _SYSTEM_FIELD_NAMES else _scalar_leaves(value)
                    if leaves:
                        by_field.setdefault(field, []).extend(leaves)
    return by_field


def _screened_fields(collections: list[Any], screen: FieldValueScreen) -> dict[int, set[str]]:
    """The fields ``screen`` withholds, keyed by the entry's position in ``collections``."""
    picked: dict[int, set[str]] = {}
    for i, entry in enumerate(collections):
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        fields = {f for f, values in _sampled_values_by_field(entry).items() if screen(name, f, values)}
        if fields:
            picked[i] = fields
    return picked


def _screened_value_tokens(collections: list[Any], picked: dict[int, set[str]]) -> dict[str, str]:
    """Value→token map over the screened fields' values only, stable across runs.

    ``edge_endpoints`` can name relation and entity types that no count lists. All of them
    get tokens when a screened field is where they come from: the endpoint-type field it
    names, or a field counted with one of the same values.
    """
    counted: dict[int, set[str]] = {}
    for i, fields in picked.items():
        counted[i] = _cooccurring_labels(collections[i], fields)
        for svc_key in _VALUE_COUNT_KEYS:
            svc = collections[i].get(svc_key)
            if isinstance(svc, dict):
                for field in fields:
                    items = svc.get(field)
                    if isinstance(items, list):
                        counted[i].update(
                            str(item["value"]) for item in items if isinstance(item, dict) and "value" in item
                        )
    values = set().union(*counted.values()) if counted else set()
    by_name = {collections[i].get("name"): found for i, found in counted.items()}
    for i, entry in enumerate(collections):
        if not isinstance(entry, dict):
            continue
        relations, entity_types = _endpoint_values(entry)
        if relations & counted.get(i, set()):
            values |= relations
        if entity_types:
            endpoints = entry["edge_endpoints"]
            vertices = [*(endpoints.get("from_collections") or []), *(endpoints.get("to_collections") or [])]
            if picked.get(i, set()) & set(_endpoint_type_fields(entry).values()) or any(
                entity_types & by_name.get(name, set()) for name in vertices
            ):
                values |= entity_types
    return {v: f"{REDACTED_VALUE_TOKEN}:{i}" for i, v in enumerate(sorted(values))}


def _mask_screened_counts(entry: dict[str, Any], fields: set[str], token_map: dict[str, str]) -> None:
    for svc_key in _VALUE_COUNT_KEYS:
        svc = entry.get(svc_key)
        if isinstance(svc, dict):
            screened = _mask_value_counts({f: v for f, v in svc.items() if f in fields}, token_map)
            entry[svc_key] = {f: screened.get(f, v) for f, v in svc.items()}


def _mask_screened_samples(entry: dict[str, Any], fields: set[str]) -> None:
    for sk in _SAMPLE_KEYS:
        docs = entry.get(sk)
        if isinstance(docs, list):
            entry[sk] = [
                {k: (REDACTED_VALUE_TOKEN if k in fields else v) for k, v in doc.items()}
                if isinstance(doc, dict)
                else doc
                for doc in docs
            ]


def _sampled_document_keys(collections: list[Any]) -> dict[str, list[str]]:
    """Each collection's document keys as the samples show them, in the order first seen.

    A key counts whether it is a sampled document's own ``_key``, the key part of a
    sampled ``_id`` / ``_from`` / ``_to`` pointing into the collection (so a collection
    seen only as an edge endpoint is listed too), or the key part of any other sampled
    string ``<collection>/<key>`` naming a collection the snapshot knows: an id held in
    an ordinary reference field.
    """
    docs = [
        (str(entry.get("name") or ""), doc)
        for entry in collections
        if isinstance(entry, dict)
        for sk in _SAMPLE_KEYS
        for doc in entry.get(sk) or []
        if isinstance(doc, dict)
    ]
    keys: dict[str, dict[str, None]] = {}
    for name, doc in docs:
        if name and isinstance(doc.get("_key"), (str, int)):
            keys.setdefault(name, {})[str(doc["_key"])] = None
        for field in _DOCUMENT_ID_FIELDS:
            ref = doc.get(field)
            if isinstance(ref, str) and "/" in ref:
                collection, _, key = ref.partition("/")
                keys.setdefault(collection, {})[key] = None
    known = set(keys) | {str(e.get("name") or "") for e in collections if isinstance(e, dict)}
    for _, doc in docs:
        for field, value in doc.items():
            if field in _SYSTEM_FIELD_NAMES:
                continue
            for leaf in _scalar_leaves(value):
                collection, slash, key = leaf.partition("/")
                if slash and key and "/" not in key and collection in known:
                    keys.setdefault(collection, {})[key] = None
    return {collection: list(seen) for collection, seen in keys.items()}


def _screened_key_collections(collections: list[Any], screen: FieldValueScreen) -> set[str]:
    """The collections whose ``_key`` the screen withholds."""
    return {c for c, keys in _sampled_document_keys(collections).items() if screen(c, "_key", keys)}


def _document_key_tokens(collections: list[Any], keyed: set[str]) -> dict[str, str]:
    """Document id → key token for every sampled document of a ``keyed`` collection.

    Numbered in the order first seen, so a token says nothing about the key it hides.
    """
    tokens: dict[str, str] = {}
    for collection, keys in _sampled_document_keys(collections).items():
        if collection in keyed:
            for key in keys:
                tokens[f"{collection}/{key}"] = f"{REDACTED_KEY_TOKEN}:{len(tokens)}"
    return tokens


def _tokenize_ids(value: Any, id_tokens: dict[str, str]) -> Any:
    """``value`` with every string that is exactly a tokenized document id replaced, at any depth."""
    if isinstance(value, str):
        token = id_tokens.get(value)
        return f"{value.partition('/')[0]}/{token}" if token else value
    if isinstance(value, list):
        return [_tokenize_ids(v, id_tokens) for v in value]
    if isinstance(value, dict):
        return {k: _tokenize_ids(v, id_tokens) for k, v in value.items()}
    return value


def _mask_document_keys(entry: dict[str, Any], keyed: set[str], id_tokens: dict[str, str]) -> None:
    name = str(entry.get("name") or "")
    for sk in _SAMPLE_KEYS:
        docs = entry.get(sk)
        if not isinstance(docs, list):
            continue
        masked: list[Any] = []
        for doc in docs:
            if isinstance(doc, dict):
                doc = {k: (v if k == "_key" else _tokenize_ids(v, id_tokens)) for k, v in doc.items()}
                if name in keyed and "_key" in doc:
                    doc["_key"] = id_tokens.get(f"{name}/{doc['_key']}", REDACTED_KEY_TOKEN)
            masked.append(doc)
        entry[sk] = masked


def _mask_value_counts(value_counts: dict[str, Any], token_map: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field, items in value_counts.items():
        if not isinstance(items, list):
            out[field] = items
            continue
        masked: list[Any] = []
        for item in items:
            if isinstance(item, dict) and "value" in item:
                new_item = dict(item)
                new_item["value"] = token_map.get(str(item["value"]), f"{REDACTED_VALUE_TOKEN}")
                masked.append(new_item)
            else:
                masked.append(item)
        out[field] = masked
    return out


def _mask_observed_fields(observed: dict[str, Any], token_map: dict[str, str]) -> None:
    for key in _BY_TYPE_KEYS:
        by_type = observed.get(key)
        if isinstance(by_type, dict):
            observed[key] = {token_map.get(str(k), str(k)): v for k, v in by_type.items()}


def _mask_edge_endpoints(endpoints: dict[str, Any], token_map: dict[str, str]) -> None:
    for key in _BY_RELATION_KEYS:
        by_rel = endpoints.get(key)
        if not isinstance(by_rel, dict):
            continue
        new_by_rel: dict[str, Any] = {}
        for rel, info in by_rel.items():
            masked_info = info
            if isinstance(info, dict):
                masked_info = dict(info)
                for side in _ENTITY_TYPE_SIDES:
                    vals = masked_info.get(side)
                    if isinstance(vals, list):
                        masked_info[side] = [token_map.get(str(v), str(v)) for v in vals]
            new_by_rel[token_map.get(str(rel), str(rel))] = masked_info
        endpoints[key] = new_by_rel


def build_field_name_map(collections: list[Any]) -> dict[str, str]:
    """Build a deterministic real-name→token map for every document field name.

    Gathers names from every field-bearing location in the snapshot
    (``candidate_type_fields``, ``sample_field_value_counts`` keys,
    ``observed_fields.fields`` / ``by_type`` value lists, ``indexes[*].fields``,
    ``edge_endpoints.endpoint_type_fields``, and sample-document keys), excluding ArangoDB system fields. Sorting before
    token assignment keeps the mapping stable across runs.
    """
    names: set[str] = set()

    def _add(name: Any) -> None:
        if isinstance(name, str) and name and name not in _SYSTEM_FIELD_NAMES:
            names.add(name)

    def _add_keys(value: Any) -> None:
        if isinstance(value, dict):
            for key, nested in value.items():
                _add(key)
                _add_keys(nested)
        elif isinstance(value, list):
            for item in value:
                _add_keys(item)

    for entry in collections:
        if not isinstance(entry, dict):
            continue
        for f in entry.get("candidate_type_fields") or []:
            _add(f)
        for f in entry.get("list_type_fields") or []:
            _add(f)
        for svc_key in (
            "sample_field_value_counts",
            "sample_field_value_overflow",
            "sample_field_distinct_counts",
            "sample_field_present_counts",
        ):
            svc = entry.get(svc_key)
            if isinstance(svc, dict):
                for k in svc:
                    _add(k)
        observed = entry.get("observed_fields")
        if isinstance(observed, dict):
            for key in ("fields", "list_fields"):
                for f in observed.get(key) or []:
                    _add(f)
            by_type = observed.get("by_type")
            if isinstance(by_type, dict):
                for field_list in by_type.values():
                    if isinstance(field_list, list):
                        for f in field_list:
                            _add(f)
            for counts in _field_count_maps(observed):
                for f in counts:
                    _add(f)
            # Nested lookup (issue #33): every path segment is a field name, and a
            # conflict's dotted name is one too (it may match no single segment).
            for path in _nested_paths_of(observed):
                for segment in path:
                    _add(segment)
            for conflict in observed.get("nested_conflicts") or []:
                if isinstance(conflict, dict):
                    _add(conflict.get("name"))
        indexes = entry.get("indexes")
        if isinstance(indexes, list):
            for idx in indexes:
                if isinstance(idx, dict) and isinstance(idx.get("fields"), list):
                    for f in idx["fields"]:
                        _add(_index_field_name(f))
        for f in _endpoint_type_fields(entry).values():
            _add(f)
        for sk in _SAMPLE_KEYS:
            _add_keys(entry.get(sk))

    return {name: f"{FIELD_NAME_TOKEN_PREFIX}{i}" for i, name in enumerate(sorted(names))}


def _index_field_name(field: Any) -> Any:
    """The name in one ``indexes[*].fields`` item; an inverted index lists ``{"name", ...}``."""
    return field.get("name") if isinstance(field, dict) else field


def _endpoint_type_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """The edge attributes naming each endpoint's type, by side (``from`` / ``to``)."""
    endpoints = entry.get("edge_endpoints")
    fields = endpoints.get("endpoint_type_fields") if isinstance(endpoints, dict) else None
    return fields if isinstance(fields, dict) else {}


def _field_count_maps(observed: dict[str, Any]) -> list[dict[str, Any]]:
    """The attribute-count maps of one ``observed_fields`` (PRD §3.4), whole and per type."""
    maps: list[dict[str, Any]] = []
    for whole, per_type in (("field_counts", "field_counts_by_type"), ("field_kinds", "field_kinds_by_type")):
        if isinstance(observed.get(whole), dict):
            maps.append(observed[whole])
        by_type = observed.get(per_type)
        if isinstance(by_type, dict):
            maps.extend(c for c in by_type.values() if isinstance(c, dict))
    return maps


def _nested_paths_of(observed: dict[str, Any]) -> list[list[Any]]:
    """Every path list under the nested-lookup keys of ``observed_fields``."""
    out: list[list[Any]] = []
    for key in ("nested_paths", "nested_arrays_skipped"):
        out.extend(p for p in observed.get(key) or [] if isinstance(p, list))
    by_type = observed.get("nested_paths_by_type")
    if isinstance(by_type, dict):
        for bucket in by_type.values():
            out.extend(p for p in bucket or [] if isinstance(p, list))
    for conflict in observed.get("nested_conflicts") or []:
        if isinstance(conflict, dict):
            out.extend(p for p in conflict.get("locations") or [] if isinstance(p, list))
    return out


def _mask_nested_names(observed: dict[str, Any], name_map: dict[str, str]) -> None:
    def mask_path(p: Any) -> Any:
        return [_mask_name(seg, name_map) for seg in p] if isinstance(p, list) else p

    for key in ("nested_paths", "nested_arrays_skipped"):
        if isinstance(observed.get(key), list):
            observed[key] = [mask_path(p) for p in observed[key]]
    by_type = observed.get("nested_paths_by_type")
    if isinstance(by_type, dict):
        observed["nested_paths_by_type"] = {
            k: [mask_path(p) for p in v] if isinstance(v, list) else v for k, v in by_type.items()
        }
    if isinstance(observed.get("nested_conflicts"), list):
        observed["nested_conflicts"] = [
            {
                **c,
                "name": _mask_name(c.get("name"), name_map),
                "locations": [mask_path(p) for p in c.get("locations") or []],
            }
            if isinstance(c, dict)
            else c
            for c in observed["nested_conflicts"]
        ]


def _mask_name(name: Any, name_map: dict[str, str]) -> Any:
    return name_map.get(name, name) if isinstance(name, str) else name


def _mask_keys(value: Any, name_map: dict[str, str]) -> Any:
    """*value* with every dict key masked, at any depth."""
    if isinstance(value, dict):
        return {_mask_name(k, name_map): _mask_keys(v, name_map) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_keys(v, name_map) for v in value]
    return value


def _mask_index(index: dict[str, Any], name_map: dict[str, str]) -> dict[str, Any]:
    masked = {key: index[key] for key in _INDEX_KEYS_WITHOUT_NAMES if key in index}
    fields = index.get("fields")
    if isinstance(fields, list):
        masked["fields"] = [_mask_name(_index_field_name(f), name_map) for f in fields]
    return masked


def _mask_field_names_in_entry(entry: dict[str, Any], name_map: dict[str, str]) -> None:
    entry.pop("properties", None)

    for names_key in ("candidate_type_fields", "list_type_fields"):
        names = entry.get(names_key)
        if isinstance(names, list):
            entry[names_key] = [_mask_name(f, name_map) for f in names]

    for svc_key in (
        "sample_field_value_counts",
        "sample_field_value_overflow",
        "sample_field_distinct_counts",
        "sample_field_present_counts",
    ):
        svc = entry.get(svc_key)
        if isinstance(svc, dict):
            entry[svc_key] = {_mask_name(k, name_map): v for k, v in svc.items()}

    observed = entry.get("observed_fields")
    if isinstance(observed, dict):
        for key in ("fields", "list_fields"):
            names = observed.get(key)
            if isinstance(names, list):
                observed[key] = [_mask_name(f, name_map) for f in names]
        by_type = observed.get("by_type")
        if isinstance(by_type, dict):
            observed["by_type"] = {
                k: ([_mask_name(f, name_map) for f in v] if isinstance(v, list) else v) for k, v in by_type.items()
            }
        for whole, per_type in (("field_counts", "field_counts_by_type"), ("field_kinds", "field_kinds_by_type")):
            counts = observed.get(whole)
            if isinstance(counts, dict):
                observed[whole] = {_mask_name(k, name_map): v for k, v in counts.items()}
            counts_by_type = observed.get(per_type)
            if isinstance(counts_by_type, dict):
                observed[per_type] = {
                    t: ({_mask_name(k, name_map): v for k, v in c.items()} if isinstance(c, dict) else c)
                    for t, c in counts_by_type.items()
                }
        _mask_nested_names(observed, name_map)

    lc = entry.get("label_cooccurrence")
    if isinstance(lc, dict):
        entry["label_cooccurrence"] = {_mask_name(k, name_map): v for k, v in lc.items()}

    indexes = entry.get("indexes")
    if isinstance(indexes, list):
        entry["indexes"] = [_mask_index(idx, name_map) for idx in indexes if isinstance(idx, dict)]

    endpoint_fields = _endpoint_type_fields(entry)
    for side, field in endpoint_fields.items():
        endpoint_fields[side] = _mask_name(field, name_map)

    for sk in _SAMPLE_KEYS:
        if sk in entry:
            entry[sk] = _mask_keys(entry[sk], name_map)


def unmask_field_names(obj: Any, name_map: dict[str, str]) -> Any:
    """Round-trip: replace ``redacted_field_N`` tokens back to real field names.

    Deep-walks ``obj`` (dict keys + values, lists, strings) and substitutes each
    token via exact regex match, so tokens are restored whether they appear as a
    standalone property name or embedded in a description string. Unknown tokens
    are left as-is. Returns a new structure; ``obj`` is not mutated.
    """
    inverse = {token: real for real, token in name_map.items()}
    if not inverse:
        return obj

    def _sub(s: str) -> str:
        return _FIELD_TOKEN_RE.sub(lambda m: inverse.get(m.group(0), m.group(0)), s)

    def _walk(o: Any) -> Any:
        if isinstance(o, dict):
            return {(_sub(k) if isinstance(k, str) else k): _walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [_walk(v) for v in o]
        if isinstance(o, str):
            return _sub(o)
        return o

    return _walk(obj)


def redact_snapshot_for_egress(
    snapshot: dict[str, Any],
    options: RedactionOptions | None,
    *,
    field_name_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return a redacted deep copy of ``snapshot`` for LLM egress.

    Observed allowed-value lists (PRD §3.2, issue #93) are always removed,
    whatever the redaction settings. When ``options`` is ``None`` or inactive
    and the snapshot holds no lists, returns the snapshot unchanged (same
    object) to preserve byte-identical prompts and avoid needless copies.
    """
    from .allowed_values import without_allowed_values

    snapshot = without_allowed_values(snapshot)
    if options is None or not options.active:
        return snapshot

    redacted = copy.deepcopy(snapshot)
    collections = redacted.get("collections")
    if not isinstance(collections, list):
        return redacted

    screened: dict[int, set[str]] = {}
    if options.screen_field_values is not None:
        screened = _screened_fields(collections, options.screen_field_values)
    if options.mask_field_values:
        token_map = _collect_sensitive_values(collections)
    else:
        token_map = _screened_value_tokens(collections, screened)
    keyed: set[str] = set()
    if options.screen_field_values is not None:
        keyed = _screened_key_collections(collections, options.screen_field_values)
    id_tokens = _document_key_tokens(collections, keyed) if keyed else {}
    name_map: dict[str, str] = {}
    if options.mask_field_names:
        name_map = field_name_map if field_name_map is not None else build_field_name_map(collections)

    for i, entry in enumerate(collections):
        if not isinstance(entry, dict):
            continue
        if options.strip_samples:
            for key in _SAMPLE_KEYS:
                entry.pop(key, None)
        if options.mask_field_values:
            for svc_key in _VALUE_COUNT_KEYS:
                svc = entry.get(svc_key)
                if isinstance(svc, dict):
                    entry[svc_key] = _mask_value_counts(svc, token_map)
        elif i in screened:
            _mask_screened_counts(entry, screened[i], token_map)
        if options.mask_field_values or i in screened:
            stated = _mask_stated_values(entry, lambda value: token_map.get(str(value), REDACTED_VALUE_TOKEN))
            if stated:
                entry["properties"].update(stated)
        if i in screened:
            _mask_screened_samples(entry, screened[i])
        if id_tokens:
            _mask_document_keys(entry, keyed, id_tokens)
        if token_map:
            # A masked value is masked everywhere it appears, in any collection.
            observed = entry.get("observed_fields")
            if isinstance(observed, dict):
                _mask_observed_fields(observed, token_map)
            endpoints = entry.get("edge_endpoints")
            if isinstance(endpoints, dict):
                _mask_edge_endpoints(endpoints, token_map)
            _mask_label_cooccurrence(entry, token_map)
        if options.mask_field_names:
            _mask_field_names_in_entry(entry, name_map)
    if options.mask_field_names:
        for graph in redacted.get("graphs_detailed") or []:
            if isinstance(graph, dict):
                graph.pop("smartGraphAttribute", None)
    return redacted
