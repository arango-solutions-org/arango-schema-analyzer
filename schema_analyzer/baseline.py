from __future__ import annotations

from collections.abc import Container
from typing import Any

from ._arango import geo_index_flag
from .conceptual import ConceptualSchema
from .defaults import UNRESOLVED_ENDPOINT
from .field_types import UNKNOWN
from .fk_inference import _qualified_name
from .mapping import PhysicalMapping
from .nested_fields import conflicted_names
from .type_detection import (
    _pick_best_type_field,
    _type_values_for_field,
    infer_entity_type_from_collection_name,
    type_field_max_distinct,
)
from .utils import index_edge_definitions_by_collection, pascal_case


def _snapshot_max_distinct(snapshot: dict[str, Any]) -> int:
    """Discriminator acceptance bound for this snapshot (:func:`type_field_max_distinct`)."""
    return type_field_max_distinct(snapshot.get("sample_value_top_k"), snapshot.get("min_type_value_count"))


def type_value_caps_from_snapshot(snapshot: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Report discriminator values dropped by the snapshot's top-K sampling.

    For every collection whose chosen type-discriminator field has more
    distinct values than the snapshot captured, emit a cap record naming the
    dropped classes (from ``sample_field_value_overflow``) and their counts —
    so a downstream consumer sees *why* a perfectly-spelled label is absent
    from the mapping instead of a bare ``MAPPING_NOT_FOUND``.

    Returns ``(entity_caps, relationship_caps)`` — document collections feed
    the first list, edge collections the second. Both empty when nothing was
    dropped (the common case).
    """
    return _type_value_caps(snapshot, {})


def _type_value_caps(
    snapshot: dict[str, Any], picked: dict[int, str | None]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """:func:`type_value_caps_from_snapshot`, reusing type fields already picked.

    ``picked`` maps ``id()`` of a collection entry to the field the caller chose for
    it with this snapshot's bound (:func:`infer_baseline_from_snapshot`'s own loops);
    an entry not in it is picked here.
    """
    entity_caps: list[dict[str, Any]] = []
    relationship_caps: list[dict[str, Any]] = []
    collections = snapshot.get("collections") or []
    if not isinstance(collections, list):
        return entity_caps, relationship_caps
    max_distinct = _snapshot_max_distinct(snapshot)

    for col in collections:
        if not isinstance(col, dict):
            continue
        is_edge = col.get("type") == "edge"
        if id(col) in picked:
            type_field = picked[id(col)]
        else:
            type_field = _pick_best_type_field(col, is_edge=is_edge, max_distinct_values=max_distinct)
        if not type_field:
            continue
        captured = _type_values_for_field(col, type_field)
        distinct = (col.get("sample_field_distinct_counts") or {}).get(type_field)
        if not isinstance(distinct, int) or distinct <= len(captured):
            continue
        overflow = (col.get("sample_field_value_overflow") or {}).get(type_field)
        dropped_values = [
            {"value": str(it["value"]), "count": it.get("count")}
            for it in (overflow if isinstance(overflow, list) else [])
            if isinstance(it, dict) and "value" in it
        ]
        cap: dict[str, Any] = {
            "collectionName": col.get("name"),
            "typeField": type_field,
            "distinctValues": distinct,
            "exported": len(captured),
            "dropped": distinct - len(captured),
            "droppedValues": dropped_values,
        }
        if distinct - len(captured) > len(dropped_values):
            cap["droppedValuesTruncated"] = True
        (relationship_caps if is_edge else entity_caps).append(cap)

    return entity_caps, relationship_caps


def untyped_documents_from_snapshot(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Documents whose collection's chosen type field holds no value (PRD §3.4, #92).

    Such documents belong to no ``LABEL`` entity or ``GENERIC_WITH_TYPE`` relationship,
    so they are reported rather than silently left out: one record per collection,
    ``{"collectionName", "typeField", "count"}``, from the collection count less the
    type field's whole-collection count of documents with a value. Empty when every
    document has a type, and for snapshots made before the count was recorded.
    """
    return _untyped_documents(snapshot, {})


def _untyped_documents(snapshot: dict[str, Any], picked: dict[int, str | None]) -> list[dict[str, Any]]:
    """:func:`untyped_documents_from_snapshot`, reusing type fields already picked."""
    out: list[dict[str, Any]] = []
    collections = snapshot.get("collections") or []
    if not isinstance(collections, list):
        return out
    max_distinct = _snapshot_max_distinct(snapshot)
    for col in collections:
        if not isinstance(col, dict):
            continue
        if id(col) in picked:
            type_field = picked[id(col)]
        else:
            type_field = _pick_best_type_field(col, is_edge=col.get("type") == "edge", max_distinct_values=max_distinct)
        if not type_field:
            continue
        total = col.get("count")
        present = (col.get("sample_field_present_counts") or {}).get(type_field)
        if not isinstance(total, int) or not isinstance(present, int) or total <= present:
            continue
        out.append({"collectionName": col.get("name"), "typeField": type_field, "count": total - present})
    return out


#: A plain entity name → ``(collection, type value or None, final name)`` of each entity
#: that would have it.
_EntitiesByPlainName = dict[str, list[tuple[str, str | None, str]]]


def _unique_names(rows: list[tuple[str, str, str]]) -> list[str]:
    """A name of its own for each ``(name, collection, type value)`` row, in the rows' order.

    The physical mapping is keyed by name, so two rows with one name would overwrite each
    other. The first by collection, then type value, keeps the plain name; the others are
    qualified as foreign keys are (``<name>_VIA_<COLLECTION>``). So a name does not depend
    on the order collections are listed in, and never takes a plain name in use.
    """
    taken = {name for name, _, _ in rows}
    claimed: set[str] = set()
    out = [name for name, _, _ in rows]
    for i in sorted(range(len(rows)), key=lambda i: rows[i][1:]):
        name, collection, _ = rows[i]
        if name in claimed:
            name = _qualified_name(name, collection, taken)
            taken.add(name)
        claimed.add(name)
        out[i] = name
    return out


def _entity_of_type(raw: str, cols: list[str], by_plain_name: _EntitiesByPlainName) -> str:
    """The entity an edge's endpoint type *raw* stands for, when its endpoints are in *cols*.

    Only a name that several entities share needs the collections: the one there is meant,
    and :data:`UNRESOLVED_ENDPOINT` when it is not one.
    """
    plain = pascal_case(raw)
    sharing = by_plain_name.get(plain) or []
    if len(sharing) < 2:
        return plain
    here = [(value, name) for collection, value, name in sharing if not cols or collection in cols]
    exact = [name for value, name in here if value == raw]
    names = exact or [name for _, name in here]
    return names[0] if len(names) == 1 else UNRESOLVED_ENDPOINT


def _resolve_endpoints(
    col: dict[str, Any],
    rel_type: str,
    *,
    is_generic: bool,
    collection_to_entities: dict[str, list[str]],
    by_plain_name: _EntitiesByPlainName,
) -> tuple[str, str]:
    """
    Resolve fromEntity / toEntity for a relationship type.

    Resolution chain for generic edges:
    1. entity_types_by_relation (LPG — per-relation entity type via DOCUMENT())
    2. collections_by_relation (hybrid — per-relation from/to collections)
    3. from_collections / to_collections (union across all relation types)
    4. UNRESOLVED_ENDPOINT ("Any")
    """
    endpoints = col.get("edge_endpoints") or {}
    from_cols = endpoints.get("from_collections") or []
    to_cols = endpoints.get("to_collections") or []

    if is_generic:
        # Strategy 1: LPG entity type resolution
        by_rel = endpoints.get("entity_types_by_relation") or {}
        rel_ep = by_rel.get(rel_type)
        if rel_ep:
            from_types = rel_ep.get("from_entity_types") or []
            to_types = rel_ep.get("to_entity_types") or []
            from_ent = (
                _entity_of_type(from_types[0], from_cols, by_plain_name)
                if len(from_types) == 1
                else UNRESOLVED_ENDPOINT
            )
            to_ent = _entity_of_type(to_types[0], to_cols, by_plain_name) if len(to_types) == 1 else UNRESOLVED_ENDPOINT
            return from_ent, to_ent

        # Strategy 2: Hybrid per-relation collection resolution
        cols_by_rel = endpoints.get("collections_by_relation") or {}
        rel_cols = cols_by_rel.get(rel_type)
        if rel_cols:
            from_cols = rel_cols.get("from_collections") or []
            to_cols = rel_cols.get("to_collections") or []
            from_ent = _resolve_single_entity(from_cols, collection_to_entities)
            to_ent = _resolve_single_entity(to_cols, collection_to_entities)
            return from_ent, to_ent

    # Strategy 3 (union-level fallback), and the only one for a dedicated edge collection
    from_ent = _resolve_single_entity(from_cols, collection_to_entities)
    to_ent = _resolve_single_entity(to_cols, collection_to_entities)
    return from_ent, to_ent


def _resolve_single_entity(cols: list[str], collection_to_entities: dict[str, list[str]]) -> str:
    """Map a list of collections to a single entity type if unambiguous."""
    if not cols:
        return UNRESOLVED_ENDPOINT
    entity_types: set[str] = set()
    for c in cols:
        ents = collection_to_entities.get(c)
        if ents:
            entity_types.update(ents)
        else:
            entity_types.add(infer_entity_type_from_collection_name(c))
    if len(entity_types) == 1:
        return next(iter(entity_types))
    return UNRESOLVED_ENDPOINT


def _build_index_lookup(col: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """
    Build a field_name → index info lookup from the snapshot's index list.

    For compound indexes, only the first field gets the "indexed" flag since
    ArangoDB persistent indexes are prefix-usable.  All participating fields
    get listed in the compound entry.

    Vertex-centric indexes (VCI) are excluded: they are edge-traversal
    indexes keyed on ``_from``/``_to`` plus an edge property, not
    property-scan indexes, so they must not flip ``indexed=True`` on a
    conceptual property.
    """
    lookup: dict[str, dict[str, Any]] = {}
    for idx in col.get("indexes") or []:
        if not isinstance(idx, dict):
            continue
        idx_type = idx.get("type", "")
        if idx_type == "primary":
            continue
        if idx.get("vci") or idx_type in _VCI_INDEX_TYPES:
            continue
        fields = idx.get("fields")
        if not isinstance(fields, list) or not fields:
            continue
        is_unique = bool(idx.get("unique"))
        is_sparse = bool(idx.get("sparse"))
        for i, f in enumerate(fields):
            if not isinstance(f, str):
                continue
            entry: dict[str, Any] = {
                "indexType": idx_type,
                "unique": is_unique,
                "sparse": is_sparse,
            }
            if len(fields) > 1:
                entry["compound"] = [str(x) for x in fields]
                entry["positionInCompound"] = i
            if f not in lookup or is_unique and not lookup[f].get("unique"):
                lookup[f] = entry
    return lookup


def _extract_properties(
    col: dict[str, Any],
    type_value: str | None = None,
) -> list[dict[str, Any]]:
    """Extract property list from observed_fields in the snapshot."""
    observed = col.get("observed_fields") or {}
    fields: list[str] = []
    counts, sampled = _field_counts(observed, type_value)

    if type_value and isinstance(observed.get("by_type"), dict):
        fields = observed["by_type"].get(type_value, [])
    elif isinstance(observed.get("fields"), list):
        fields = observed["fields"]
    elif isinstance(observed.get("by_type"), dict):
        # collection_per_entity over a collection the snapshot profiled by
        # discriminator: the entity IS the whole collection, so its property
        # set is the union of every type bucket (sorted for determinism).
        # Without this, a heterogeneous collection yields an entity with NO
        # properties — Document lost accountId and broke the join contract.
        # The discriminator column itself (factored out of the buckets, e.g.
        # Document.source) is an observed field too and must survive.
        union: set[str] = set()
        for bucket in observed["by_type"].values():
            if isinstance(bucket, list):
                union.update(f for f in bucket if isinstance(f, str))
        candidates = col.get("candidate_type_fields")
        if isinstance(candidates, list):
            union.update(f for f in candidates if isinstance(f, str))
        fields = sorted(union)

    if not isinstance(fields, list):
        return []

    index_lookup = _build_index_lookup(col)
    # Dotted names the sample holds in two shapes are left out entirely: a person
    # settles them (metadata.nestedFields.conflicts), the analyzer never guesses.
    conflicted = conflicted_names(observed)

    props: list[dict[str, Any]] = []
    for f in fields:
        if not isinstance(f, str) or not f or f in conflicted:
            continue
        # ``unknown`` until the sample's kinds say otherwise (PRD §3.2): a default must
        # never look like an observation. ``apply_field_types`` writes the evidence.
        prop: dict[str, Any] = {"name": f, "type": UNKNOWN}
        if f in counts:
            prop["presence"] = {"count": counts[f], "sampled": sampled}
        # An ArangoDB index field "a.b" means the nested attribute, never a literal
        # top-level "a.b", so a dotted literal name takes no index information.
        idx_info = index_lookup.get(f) if "." not in f else None
        if idx_info:
            prop["indexed"] = True
            if idx_info.get("unique"):
                prop["unique"] = True
        props.append(prop)

    for path in _nested_paths(observed, type_value):
        name = ".".join(path)
        if name in conflicted:
            continue
        prop = {"name": name, "type": UNKNOWN, "path": list(path)}
        idx_info = index_lookup.get(name)
        if idx_info:
            prop["indexed"] = True
            if idx_info.get("unique"):
                prop["unique"] = True
        props.append(prop)
    return props


def _field_counts(observed: dict[str, Any], type_value: str | None) -> tuple[dict[str, int], int]:
    """How many sampled documents hold each attribute, and how many were sampled (§3.4).

    Per type value when the entity is one; summed over every type value when a
    discriminated collection is mapped whole (``collection_per_entity``). Empty for a
    snapshot made before the counts were recorded: such properties carry no ``presence``.
    """
    by_type = observed.get("field_counts_by_type")
    sampled_by_type = observed.get("sampled_by_type")
    if isinstance(by_type, dict) and isinstance(sampled_by_type, dict):
        keys = [type_value] if type_value else list(by_type)
        counts: dict[str, int] = {}
        sampled = 0
        for key in keys:
            bucket = by_type.get(key)
            n = sampled_by_type.get(key)
            if not isinstance(bucket, dict) or not isinstance(n, int):
                continue
            sampled += n
            for name, c in bucket.items():
                if isinstance(name, str) and isinstance(c, int):
                    counts[name] = counts.get(name, 0) + c
        return counts, sampled
    flat = observed.get("field_counts")
    total = observed.get("sampled")
    if isinstance(flat, dict) and isinstance(total, int):
        return {k: v for k, v in flat.items() if isinstance(k, str) and isinstance(v, int)}, total
    return {}, 0


def _nested_paths(observed: dict[str, Any], type_value: str | None) -> list[tuple[str, ...]]:
    """Nested paths the snapshot found for this entity (issue #33; empty when off)."""
    raw: list[Any] = []
    by_type = observed.get("nested_paths_by_type")
    if type_value and isinstance(by_type, dict):
        raw = by_type.get(type_value) or []
    elif isinstance(observed.get("nested_paths"), list):
        raw = observed["nested_paths"]
    elif isinstance(by_type, dict):
        # collection_per_entity over a discriminated collection: the union, as for fields.
        raw = [p for bucket in by_type.values() if isinstance(bucket, list) for p in bucket]
    paths = {tuple(p) for p in raw if isinstance(p, list) and len(p) > 1 and all(isinstance(s, str) and s for s in p)}
    return sorted(paths)


def _conceptual_properties(props: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The conceptual copy of ``props``: where a value is stored belongs to the mapping."""
    return [{k: v for k, v in p.items() if k != "path"} for p in props]


_VCI_INDEX_TYPES: frozenset[str] = frozenset({"vci", "vertex_centric_index"})


def _extract_indexes_for_mapping(col: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Extract the list of non-primary indexes from a collection entry for
    inclusion in the physical mapping.

    In addition to the core shape (type, fields, unique, sparse, name) the
    exporter propagates four flags that downstream transpilers need but
    that the raw python-arango response carries unobtrusively:

      - ``vci`` — vertex-centric index marker. Surfaced when either the
        ``vci`` boolean is truthy on the index dict or the index type is
        one of the known VCI aliases. Edge traversal planners need this to
        emit correct ``OPTIONS.indexHint`` clauses in AQL ``FOR ... IN
        OUTBOUND/INBOUND`` statements.

      - ``deduplicate`` — emitted only when explicitly ``False`` on an
        array index. The default is ``True`` on ArangoDB array indexes so
        the absence of the key signals the default; explicit ``False`` is
        the signal to wrap a scan in ``DISTINCT`` to avoid duplicate rows.

      - ``storedValues`` — when present and non-empty, lets projection
        planners read columns from the index without a document fetch.

      - ``geoJson`` — on a geo index, true or false as the database reports it
        (issue #45). A ``false`` index finds no GeoJSON value and reads an array
        as ``[latitude, longitude]``. Absent means the flag is not known.
    """
    result: list[dict[str, Any]] = []
    for idx in col.get("indexes") or []:
        if not isinstance(idx, dict):
            continue
        idx_type = idx.get("type", "")
        if idx_type == "primary":
            continue
        entry: dict[str, Any] = {
            "type": idx_type,
            "fields": [str(f) for f in idx.get("fields", []) if isinstance(f, str)],
        }
        if idx.get("unique"):
            entry["unique"] = True
        if idx.get("sparse"):
            entry["sparse"] = True
        name = idx.get("name")
        if isinstance(name, str) and name:
            entry["name"] = name
        if idx.get("vci") or idx_type in _VCI_INDEX_TYPES:
            entry["vci"] = True
        if idx.get("deduplicate") is False:
            entry["deduplicate"] = False
        stored_values = idx.get("storedValues")
        if isinstance(stored_values, list) and stored_values:
            filtered = [str(f) for f in stored_values if isinstance(f, str) and f]
            if filtered:
                entry["storedValues"] = filtered
        flag = geo_index_flag(idx)
        if flag is not None:
            entry["geoJson"] = flag
        result.append(entry)
    return result


def add_label_alias(name: str, mapping: dict[str, Any], used: Container[str] = ()) -> bool:
    """Keep a label's raw discriminator value as an alias when its entity name differs (PRD §3.3).

    PascalCase collapses separators (``FIN_METRIC`` → ``FINMETRIC``), so the raw value —
    the label a query author actually sees in the data — is kept in ``aliases``. Applies
    to ``LABEL`` (``typeValue``) and ``LABELS`` (``labelValue``) mappings, whoever named
    the entity, and merges into aliases already present. A value in ``used``, which already
    resolves to another entity, is left out. Returns whether it added one.
    """
    style = mapping.get("style")
    raw = mapping.get("typeValue") if style == "LABEL" else mapping.get("labelValue") if style == "LABELS" else None
    if not isinstance(raw, str) or not raw or raw == name:
        return False
    aliases = mapping.get("aliases")
    current = [a for a in aliases if isinstance(a, str)] if isinstance(aliases, list) else []
    if raw in current or raw in used:
        return False
    mapping["aliases"] = [*current, raw]
    return True


def add_label_aliases(entities: dict[str, Any]) -> int:
    """:func:`add_label_alias` over every entity mapping; returns how many aliases it added.

    A label names one entity: a value that is another entity's name or alias is not added.
    When several collections hold the label, the first by name gets it, as it gets the plain
    entity name (:func:`_unique_names`).
    """
    rows = [(name, m) for name, m in entities.items() if isinstance(name, str) and isinstance(m, dict)]
    used = {name for name, _ in rows}
    for _, mapping in rows:
        aliases = mapping.get("aliases")
        used.update(a for a in (aliases if isinstance(aliases, list) else []) if isinstance(a, str))
    added = 0
    for name, mapping in sorted(
        rows, key=lambda row: (str(row[1].get("collectionName")), str(row[1].get("typeValue") or ""), row[0])
    ):
        if add_label_alias(name, mapping, used):
            used.add(mapping["aliases"][-1])
            added += 1
    return added


def mark_list_type_fields(physical_mapping: Any, snapshot: dict[str, Any]) -> None:
    """Set ``labelsField`` to the type field on each mapping whose type field holds lists (PRD §3.3).

    A ``LABEL`` entity or ``GENERIC_WITH_TYPE`` relationship is matched by
    ``typeField == typeValue``, which a list never equals: the entity matched nothing
    and was counted as 0. The marker makes readers match the first label instead. The
    snapshot names the fields (``list_type_fields``); one made before it did still
    shows a list where nodes carry several labels (``label_cooccurrence``).
    """
    if not isinstance(physical_mapping, dict):
        return
    lists: set[tuple[Any, str]] = set()
    for col in snapshot.get("collections") or []:
        if isinstance(col, dict):
            fields = [*(col.get("list_type_fields") or []), *(col.get("label_cooccurrence") or {})]
            lists.update((col.get("name"), f) for f in fields)
    if not lists:
        return
    for section, style, collection_key in (
        ("entities", "LABEL", "collectionName"),
        ("relationships", "GENERIC_WITH_TYPE", "edgeCollectionName"),
    ):
        for mapping in (physical_mapping.get(section) or {}).values():
            if not isinstance(mapping, dict) or mapping.get("style") != style:
                continue
            if (mapping.get(collection_key), mapping.get("typeField")) in lists:
                mapping["labelsField"] = mapping["typeField"]


def mark_geo_index_flags(physical_mapping: Any, snapshot: dict[str, Any]) -> None:
    """Set ``geoJson`` on every geo index entry to what the database reports (issue #45).

    An LLM writes the ``indexes`` of its own mapping and is not asked for the flag; a
    value it wrote anyway is replaced. An entry is matched by index name, else by its
    fields. Where no index matches, or two on the same fields disagree, the key is left
    out: absent means the flag is not known.
    """
    if not isinstance(physical_mapping, dict):
        return
    by_name: dict[tuple[Any, Any], bool | None] = {}
    by_fields: dict[tuple[Any, tuple[Any, ...]], set[bool | None]] = {}
    for col in snapshot.get("collections") or []:
        for idx in (col.get("indexes") or []) if isinstance(col, dict) else []:
            if isinstance(idx, dict) and idx.get("type") == "geo":
                flag = geo_index_flag(idx)
                by_name[col.get("name"), idx.get("name")] = flag
                by_fields.setdefault((col.get("name"), tuple(idx.get("fields") or [])), set()).add(flag)
    for section, collection_key in (("entities", "collectionName"), ("relationships", "edgeCollectionName")):
        for mapping in (physical_mapping.get(section) or {}).values():
            if not isinstance(mapping, dict):
                continue
            collection = mapping.get(collection_key)
            for entry in mapping.get("indexes") or []:
                if not isinstance(entry, dict) or entry.get("type") != "geo":
                    continue
                entry.pop("geoJson", None)
                flags = by_fields.get((collection, tuple(entry.get("fields") or [])), set())
                flag = by_name.get((collection, entry.get("name")), next(iter(flags)) if len(flags) == 1 else None)
                if flag is not None:
                    entry["geoJson"] = flag


def _add_indexes_and_properties(
    mapping: dict[str, Any], indexes: list[dict[str, Any]], props: list[dict[str, Any]]
) -> None:
    """Attach a mapping's ``indexes`` and ``properties``, each only when non-empty."""
    if indexes:
        mapping["indexes"] = indexes
    prop_map = _build_property_mapping(props)
    if prop_map:
        mapping["properties"] = prop_map


def _build_property_mapping(props: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """
    Build a conceptual-property-name → physical-field-info mapping.

    Since the baseline uses field names directly as property names, the
    mapping is identity, but it records physical field name, index status,
    and uniqueness so downstream consumers (transpilers, query planners)
    can use it.
    """
    mapping: dict[str, dict[str, Any]] = {}
    for p in props:
        name = p.get("name")
        if not isinstance(name, str) or not name:
            continue
        path = p.get("path")
        entry: dict[str, Any] = {"path": list(path)} if isinstance(path, list) and len(path) > 1 else {"field": name}
        if p.get("indexed"):
            entry["indexed"] = True
        if p.get("unique"):
            entry["unique"] = True
        mapping[name] = entry
    return mapping


def infer_baseline_from_snapshot(
    snapshot: dict[str, Any], *, collection_per_entity: bool = False, multi_label: bool = False
) -> dict[str, Any]:
    """
    Deterministic baseline inference from a physical schema snapshot.

    Detects LPG vs PG physical model style, extracts the correct ontology
    (entities + relationships), resolves domain/range from edge endpoints,
    and populates properties from observed fields.

    When ``collection_per_entity`` is True, type-discriminator inference is
    skipped entirely: every document collection maps to exactly one entity
    (``COLLECTION`` style) and every edge collection to one relationship
    (``DEDICATED_COLLECTION`` style). This is the correct model for a pure
    property-graph schema (one collection per type) where the collections
    already *are* the types, so attribute fields (e.g. ``region``) must not be
    mistaken for type tags. Default (False) preserves the auto LPG/PG heuristic.

    When ``multi_label`` is True, a collection whose type field holds label arrays
    (nodes with more than one label were sampled) maps each primary label to a
    ``LABELS``-style entity — ``{"style": "LABELS", "collectionName", "labelsField",
    "labelValue"}``, matched as ``labelValue IN doc[labelsField]`` — instead of
    ``LABEL``, so a node carrying several labels matches each of them. Conceptual
    output (aliases, subtype proposals, facets) is unchanged. Default (False)
    preserves today's ``LABEL`` output.

    ``LABEL``-style entity mappings whose PascalCase name is lossy relative to
    the raw discriminator value (``FIN_METRIC`` → ``FINMETRIC``) carry the raw
    value in ``aliases`` so downstream consumers can resolve the label that
    actually appears in the data. The returned dict also includes
    ``entityTypeCaps`` / ``relationshipTypeCaps`` (see
    :func:`type_value_caps_from_snapshot`) reporting discriminator values the
    snapshot's top-K sampling dropped, and ``untypedDocuments`` (see
    :func:`untyped_documents_from_snapshot`) the documents a chosen type field
    leaves out of every entity and relationship.
    """
    cs = ConceptualSchema.empty()
    # Secondary labels found on only some nodes of a primary label (issue #28): subtype
    # candidates, proposed as rdfs:subClassOf the primary's entity.
    label_subclass_proposals: list[dict[str, Any]] = []
    pm = PhysicalMapping.empty()
    detected_patterns: list[str] = []
    max_distinct = _snapshot_max_distinct(snapshot)
    # id(collection entry) → the type field picked for it, handed to the caps report
    # so each collection's field is decided once.
    picked: dict[int, str | None] = {}

    collections = snapshot.get("collections") or []
    if not isinstance(collections, list):
        collections = []

    # collection_name → [entity_type, ...] for endpoint resolution
    collection_to_entities: dict[str, list[str]] = {}

    # Entity names first: endpoints and subtype proposals refer to them.
    plain_names: dict[tuple[str, str | None], str] = {}  # (collection, type value) → name
    for col in collections:
        if not isinstance(col, dict) or col.get("type") != "document":
            continue
        collection_name = col.get("name")
        if not isinstance(collection_name, str) or not collection_name:
            continue
        type_field = (
            None
            if collection_per_entity
            else _pick_best_type_field(col, is_edge=False, max_distinct_values=max_distinct)
        )
        picked[id(col)] = type_field
        if type_field:
            for raw in _type_values_for_field(col, type_field):
                plain_names[collection_name, raw] = pascal_case(raw)
        else:
            plain_names[collection_name, None] = col.get("inferred_entity_type") or pascal_case(collection_name)
    unique = _unique_names([(name, c, v or "") for (c, v), name in plain_names.items()])
    entity_names = dict(zip(plain_names, unique, strict=True))
    by_plain_name: _EntitiesByPlainName = {}
    for (collection_name, value), name in plain_names.items():
        by_plain_name.setdefault(name, []).append((collection_name, value, entity_names[collection_name, value]))

    # ── Entities ────────────────────────────────────────────────────────
    for col in collections:
        if not isinstance(col, dict):
            continue
        if col.get("type") != "document":
            continue

        collection_name = col.get("name")
        if not isinstance(collection_name, str) or not collection_name:
            continue

        col_indexes = _extract_indexes_for_mapping(col)

        type_field = picked[id(col)]
        if type_field:
            if "LPG_LABEL" not in detected_patterns:
                detected_patterns.append("LPG_LABEL")
            cooccurrence = (col.get("label_cooccurrence") or {}).get(type_field) or {}
            # A secondary label riding on two or more *different* primary labels cuts across
            # the types — a provenance tag (``SourceCRM``), tenant, or status — not a subtype
            # of any one of them. Only a label nested inside a single primary is a subtype.
            primaries_by_label: dict[str, int] = {}
            for labels_on_primary in cooccurrence.values():
                for label in labels_on_primary:
                    primaries_by_label[label] = primaries_by_label.get(label, 0) + 1
            facet_labels = {label for label, n in primaries_by_label.items() if n >= 2}
            primary_totals = {
                str(it.get("value")): int(it.get("count") or 0)
                for it in (col.get("sample_field_value_counts") or {}).get(type_field) or []
                if isinstance(it, dict)
            }
            for raw in _type_values_for_field(col, type_field):
                ent_name = entity_names[collection_name, raw]
                props = _extract_properties(col, type_value=raw)
                entity: dict[str, Any] = {
                    "name": ent_name,
                    "labels": [ent_name],
                    "properties": _conceptual_properties(props),
                }
                if cooccurrence.get(raw):
                    _apply_secondary_labels(
                        entity,
                        cooccurrence[raw],
                        primary_totals.get(raw, 0),
                        label_subclass_proposals,
                        facet_labels=facet_labels,
                    )
                cs.entities.append(entity)
                ent_mapping: dict[str, Any] = {
                    "style": "LABEL",
                    "collectionName": collection_name,
                    "typeField": type_field,
                    "typeValue": raw,
                }
                # shortcut: label arrays are recognised by sampled multi-label nodes (label_cooccurrence);
                # a collection whose arrays all hold one label stays LABEL, upgrade if that matters.
                if multi_label and cooccurrence:
                    ent_mapping = {
                        "style": "LABELS",
                        "collectionName": collection_name,
                        "labelsField": type_field,
                        # labelValue, as in arango-query-core's MULTI_LABEL: the two
                        # styles share one field set (#36).
                        "labelValue": raw,
                    }
                _add_indexes_and_properties(ent_mapping, col_indexes, props)
                pm.entities[ent_name] = ent_mapping
                collection_to_entities.setdefault(collection_name, []).append(ent_name)
        else:
            if "PG_ENTITY_COLLECTION" not in detected_patterns:
                detected_patterns.append("PG_ENTITY_COLLECTION")
            ent_name = entity_names[collection_name, None]
            props = _extract_properties(col)
            cs.entities.append({"name": ent_name, "labels": [ent_name], "properties": _conceptual_properties(props)})
            ent_mapping = {"style": "COLLECTION", "collectionName": collection_name}
            _add_indexes_and_properties(ent_mapping, col_indexes, props)
            pm.entities[ent_name] = ent_mapping
            collection_to_entities.setdefault(collection_name, []).append(ent_name)

    # ── Relationships ───────────────────────────────────────────────────
    # Also use graph definitions for PG endpoint resolution
    _enrich_endpoints_from_graphs(collections, snapshot, collection_to_entities)

    edge_rels: list[tuple[str, dict[str, Any], dict[str, Any]]] = []  # (type, conceptual, mapping)
    for col in collections:
        if not isinstance(col, dict):
            continue
        if col.get("type") != "edge":
            continue

        collection_name = col.get("name")
        if not isinstance(collection_name, str) or not collection_name:
            continue

        edge_indexes = _extract_indexes_for_mapping(col)

        type_field = (
            None
            if collection_per_entity
            else _pick_best_type_field(col, is_edge=True, max_distinct_values=max_distinct)
        )
        picked[id(col)] = type_field
        if type_field:
            if "LPG_GENERIC_EDGE" not in detected_patterns:
                detected_patterns.append("LPG_GENERIC_EDGE")
            for raw in _type_values_for_field(col, type_field):
                rel_type = str(raw).strip()
                if not rel_type:
                    continue
                from_ent, to_ent = _resolve_endpoints(
                    col,
                    rel_type,
                    is_generic=True,
                    collection_to_entities=collection_to_entities,
                    by_plain_name=by_plain_name,
                )
                props = _extract_properties(col, type_value=raw)
                rel_mapping: dict[str, Any] = {
                    "style": "GENERIC_WITH_TYPE",
                    "edgeCollectionName": collection_name,
                    "typeField": type_field,
                    "typeValue": raw,
                }
                _add_indexes_and_properties(rel_mapping, edge_indexes, props)
                edge_rels.append(
                    (
                        rel_type,
                        {
                            "type": rel_type,
                            "fromEntity": from_ent,
                            "toEntity": to_ent,
                            "properties": _conceptual_properties(props),
                        },
                        rel_mapping,
                    )
                )
        else:
            if "PG_DEDICATED_EDGE" not in detected_patterns:
                detected_patterns.append("PG_DEDICATED_EDGE")
            rel_type = col.get("inferred_relationship_type") or collection_name.upper()
            from_ent, to_ent = _resolve_endpoints(
                col,
                rel_type,
                is_generic=False,
                collection_to_entities=collection_to_entities,
                by_plain_name=by_plain_name,
            )
            props = _extract_properties(col)
            rel_mapping = {"style": "DEDICATED_COLLECTION", "edgeCollectionName": collection_name}
            _add_indexes_and_properties(rel_mapping, edge_indexes, props)
            edge_rels.append(
                (
                    rel_type,
                    {
                        "type": rel_type,
                        "fromEntity": from_ent,
                        "toEntity": to_ent,
                        "properties": _conceptual_properties(props),
                    },
                    rel_mapping,
                )
            )

    rel_names = _unique_names([(t, str(m["edgeCollectionName"]), str(m.get("typeValue", ""))) for t, _, m in edge_rels])
    for rel_type, (_, rel, rel_mapping) in zip(rel_names, edge_rels, strict=True):
        rel["type"] = rel_type
        cs.relationships.append(rel)
        pm.relationships[rel_type] = rel_mapping

    entity_caps: list[dict[str, Any]] = []
    relationship_caps: list[dict[str, Any]] = []
    untyped: list[dict[str, Any]] = []
    if not collection_per_entity:
        entity_caps, relationship_caps = _type_value_caps(snapshot, picked)
        untyped = _untyped_documents(snapshot, picked)

    conceptual_json = cs.to_json()
    if label_subclass_proposals:
        own_entity = {e.get("name") for e in cs.entities}
        # A label that is itself some node's primary label already has an entity of its
        # own; proposing it as a subtype of another would assert a hierarchy the data does
        # not show, so only labels with no entity of their own are proposed.
        proposals = [pr for pr in label_subclass_proposals if pr["subClass"] not in own_entity]
        if proposals:
            conceptual_json["subClassOfProposals"] = proposals
    add_label_aliases(pm.entities)
    physical = pm.to_json()
    mark_list_type_fields(physical, snapshot)
    return {
        "conceptualSchema": conceptual_json,
        "physicalMapping": physical,
        "detectedPatterns": detected_patterns,
        "entityTypeCaps": entity_caps,
        "relationshipTypeCaps": relationship_caps,
        "untypedDocuments": untyped,
    }


def _apply_secondary_labels(
    entity: dict[str, Any],
    secondary: dict[str, int],
    total: int,
    proposals: list[dict[str, Any]],
    *,
    facet_labels: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Fold a primary label's co-occurring labels into its entity (issue #28).

    A label carried by *every* node of the primary is another name the node answers to
    (r2g's ``extra_labels``) and joins the entity's conceptual ``labels``, mirroring r2g's
    forward CSI so a round trip is lossless. A label on only *some* nodes is a subtype
    candidate: recorded on the entity under ``partialLabels`` with its share, and proposed
    as ``rdfs:subClassOf`` the entity — unless it is in ``facet_labels`` (it also rides on
    other primary labels), in which case it is a cross-cutting tag recorded under
    ``facetLabels`` and never proposed as a subtype. The physical ``typeValue`` stays the
    primary label.
    """
    partial: dict[str, dict[str, int]] = {}
    facets: dict[str, dict[str, int]] = {}
    for label, count in sorted(secondary.items()):
        name = pascal_case(label)
        if total and count >= total:
            if name not in entity["labels"]:
                entity["labels"].append(name)
            continue
        if label in facet_labels:
            facets[name] = {"count": count, "of": total}
            continue
        partial[name] = {"count": count, "of": total}
        proposals.append(
            {
                "subClass": name,
                "superClass": entity["name"],
                "method": "secondary_label",
                "evidence": f"label '{label}' on {count} of {total} '{entity['name']}' nodes",
                "source": "baseline",
            }
        )
    if partial:
        entity["partialLabels"] = partial
    if facets:
        entity["facetLabels"] = facets


def _enrich_endpoints_from_graphs(
    collections: list[dict[str, Any]],
    snapshot: dict[str, Any],
    collection_to_entities: dict[str, list[str]],
) -> None:
    """
    For PG-style edge collections without edge_endpoints data, fill in
    from/to collections from named graph edge_definitions.
    """
    graphs_detailed = snapshot.get("graphs_detailed") or []
    if not isinstance(graphs_detailed, list):
        return

    edge_def_map: dict[str, dict[str, list[str]]] = {
        ec: {"from_collections": edef.get("from") or [], "to_collections": edef.get("to") or []}
        for ec, edef in index_edge_definitions_by_collection(graphs_detailed).items()
    }

    for col in collections:
        if not isinstance(col, dict) or col.get("type") != "edge":
            continue
        cname = col.get("name", "")
        endpoints = col.get("edge_endpoints")
        if endpoints and (endpoints.get("from_collections") or endpoints.get("to_collections")):
            continue
        if cname in edge_def_map:
            col.setdefault("edge_endpoints", {}).update(edge_def_map[cname])
