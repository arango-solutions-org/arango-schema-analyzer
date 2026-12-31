from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

_AQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: ArangoDB's system attributes, which no schema property maps to.
SYSTEM_FIELDS = frozenset({"_key", "_id", "_rev", "_from", "_to"})


def assert_aql_identifier(name: str, value: str) -> None:
    if not isinstance(value, str) or not _AQL_IDENT_RE.match(value):
        raise ValueError(f"Invalid AQL identifier for {name}")


def stable_dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entity_property_names(entity: dict[str, Any]) -> list[str]:
    """
    Return the property-name list declared on a schema entity, tolerating
    every shape the analyzer ever emits.

    Three shapes are accepted:

    * ``properties`` is a **dict** keyed by property name (the
      ``physicalMapping.entities[*].properties`` shape used by the LLM
      output and by ``infer_baseline_from_snapshot``).
    * ``properties`` is a **list of dicts** with a ``name`` key (the
      ``conceptualSchema.entities[*].properties`` shape).
    * ``properties`` is a **list of bare strings** (older fixtures /
      truncated LLM output).

    Any other shape (including ``None``) yields ``[]``. Order of the
    returned list mirrors the input order; callers that need a stable
    order should sort.
    """
    props = entity.get("properties")
    if isinstance(props, dict):
        return [str(k) for k in props]
    if isinstance(props, list):
        out: list[str] = []
        for item in props:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict) and isinstance(item.get("name"), str):
                out.append(item["name"])
        return out
    return []


def _named_items(conceptual: Any, section: str, key: str) -> list[dict[str, Any]]:
    items = conceptual.get(section) if isinstance(conceptual, dict) else None
    if not isinstance(items, list):
        return []
    return [i for i in items if isinstance(i, dict) and isinstance(i.get(key), str) and i[key]]


def conceptual_entities(conceptual: Any) -> list[dict[str, Any]]:
    """The entities of a conceptual schema that are dicts with a non-empty string ``name``.

    Malformed rows are dropped; order and any repeated names are kept as given.
    """
    return _named_items(conceptual, "entities", "name")


def conceptual_relationships(conceptual: Any) -> list[dict[str, Any]]:
    """The relationships of a conceptual schema that are dicts with a non-empty string ``type``.

    Malformed rows are dropped; order and any repeated types are kept as given.
    """
    return _named_items(conceptual, "relationships", "type")


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_domain_tokens(name: str) -> list[str]:
    """Lowercase ``name`` and split on common separators (``-`` / ``_``),
    returning the non-empty token list.

    Used by domain-detection scoring to derive matchable keyword tokens
    from collection / graph / type-value names. Empty input or
    non-strings yield ``[]``.
    """
    if not isinstance(name, str) or not name:
        return []
    return [p for p in name.lower().replace("-", "_").split("_") if p]


def iter_edge_definitions(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """Yield well-formed ``edge_definitions`` records from a snapshot
    graph entry, dropping any malformed (non-dict / no-collection) rows.

    Centralises the common ``for ed in graph.get("edge_definitions") or []:
    if not isinstance(ed, dict): continue ...`` pattern that previously
    appeared in ``baseline.py`` and ``sharding_profile.py``.
    """
    out: list[dict[str, Any]] = []
    for ed in graph.get("edge_definitions") or []:
        if not isinstance(ed, dict):
            continue
        col = ed.get("collection")
        if not isinstance(col, str) or not col:
            continue
        out.append(ed)
    return out


def graph_collections(graph: dict[str, Any]) -> tuple[set[str], set[str]]:
    """``(vertex collections, edge collections)`` of a snapshot graph entry.

    Vertices are every edge definition's ``from`` / ``to`` plus the orphan
    collections; edges are the edge definitions' collections. Non-string and
    empty names are dropped on both sides.
    """
    vertices: set[str] = set()
    edges: set[str] = set()
    for ed in iter_edge_definitions(graph):
        edges.add(str(ed["collection"]))
        for side in ("from", "to"):
            vals = ed.get(side)
            if isinstance(vals, list):
                vertices.update(v for v in vals if isinstance(v, str) and v)
    orphans = graph.get("orphan_collections")
    if isinstance(orphans, list):
        vertices.update(v for v in orphans if isinstance(v, str) and v)
    return vertices, edges


def index_edge_definitions_by_collection(
    graphs: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Build a deterministic ``{edge_collection_name: edge_def}`` index
    over every named graph in ``graphs``.

    When two graphs declare the same edge collection the
    lexicographically first graph name wins (baseline endpoint
    enrichment relies on this determinism).
    """
    out: dict[str, dict[str, Any]] = {}
    if not graphs:
        return out
    dicts = [g for g in graphs if isinstance(g, dict)]
    for g in sorted(dicts, key=lambda x: str(x.get("name") or "")):
        for ed in iter_edge_definitions(g):
            out.setdefault(str(ed["collection"]), ed)
    return out


def observed_field_names(entry: dict[str, Any]) -> set[str]:
    """Union of field names observed on a snapshot collection entry (PG
    ``fields`` or LPG ``by_type`` groupings)."""
    observed = entry.get("observed_fields")
    names: set[str] = set()
    if not isinstance(observed, dict):
        return names
    fields = observed.get("fields")
    if isinstance(fields, list):
        names.update(f for f in fields if isinstance(f, str))
    by_type = observed.get("by_type")
    if isinstance(by_type, dict):
        for field_list in by_type.values():
            if isinstance(field_list, list):
                names.update(f for f in field_list if isinstance(f, str))
    return names


def collections_by_name(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The snapshot's collection entries keyed by name (entries without a
    string name are skipped)."""
    out: dict[str, dict[str, Any]] = {}
    for c in snapshot.get("collections") or []:
        if isinstance(c, dict) and isinstance(c.get("name"), str):
            out[c["name"]] = c
    return out


@dataclass
class MappedProperty:
    """One property of a mapping entry, from the conceptual side, the mapping side or both."""

    name: str
    #: The stored top-level attribute it reads: the mapping's ``field``, else its own name.
    attribute: str
    #: The conceptual properties of that name; several only when rows repeat an owner.
    conceptual: list[dict[str, Any]]
    #: Its entry in the mapping's ``properties``, or ``None`` when it has none.
    entry: dict[str, Any] | None


def iter_mapped_owners(
    data: dict[str, Any], collections: dict[str, dict[str, Any]]
) -> Iterator[tuple[dict[str, Any], dict[str, Any], list[MappedProperty]]]:
    """``(mapping entry, snapshot collection, properties)`` for each entity and relationship.

    The one walk for the passes that write what the sample says about an attribute, so that
    they cover the same properties: every conceptual property, mapped or not (a model may
    leave its mapping entry out), then those only the mapping has. A value inside a nested
    object (``path``) is left out, since it reads no top-level attribute, and so is an owner
    whose collection *collections* does not hold.
    """
    pm = data.get("physicalMapping")
    cs = data.get("conceptualSchema")
    for kind, coll_key, key in (
        ("entities", "collectionName", "name"),
        ("relationships", "edgeCollectionName", "type"),
    ):
        specs = pm.get(kind) if isinstance(pm, dict) else None
        if not isinstance(specs, dict):
            continue
        conceptual: dict[str, dict[str, list[dict[str, Any]]]] = {}
        elements = cs.get(kind) if isinstance(cs, dict) else None
        for element in elements if isinstance(elements, list) else []:
            props = element.get("properties") if isinstance(element, dict) else None
            for prop in props if isinstance(props, list) else []:
                if isinstance(prop, dict) and isinstance(prop.get("name"), str):
                    conceptual.setdefault(str(element.get(key)), {}).setdefault(prop["name"], []).append(prop)
        for owner, spec in specs.items():
            if not isinstance(spec, dict):
                continue
            col = collections.get(str(spec.get(coll_key) or spec.get("collectionName") or ""))
            if col is None:
                continue
            raw_entries = spec.get("properties")
            entries: dict[str, Any] = raw_entries if isinstance(raw_entries, dict) else {}
            named = conceptual.get(str(owner), {})
            rows: list[MappedProperty] = []
            for name in dict.fromkeys([*named, *(str(n) for n in entries)]):
                entry = entries.get(name)
                entry = entry if isinstance(entry, dict) else None
                if entry is not None and "path" in entry:
                    continue
                field = entry.get("field") if entry is not None else None
                attribute = field if isinstance(field, str) and field else name
                rows.append(MappedProperty(name, attribute, named.get(name, []), entry))
            yield spec, col, rows


def mapping_collection_names(physical_mapping: Any) -> list[str]:
    """Every non-empty collection name a physical mapping references, one per entry, in order.

    Entities give ``collectionName``; relationships give ``edgeCollectionName``, else the
    pre-#6 ``collectionName``. A collection shared by several entries appears once per entry.
    """
    if not isinstance(physical_mapping, dict):
        return []
    names: list[str] = []
    sections = (("entities", ("collectionName",)), ("relationships", ("edgeCollectionName", "collectionName")))
    for section, keys in sections:
        entries = physical_mapping.get(section)
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if isinstance(entry, dict):
                col = next((entry[k] for k in keys if entry.get(k)), None)
                if isinstance(col, str):
                    names.append(col)
    return names


def meta_get(meta: Any, *keys: str) -> Any:
    """The first non-``None`` value of ``keys`` in ``meta``, else ``None``.

    For metadata read under its camelCase name with a snake_case fallback, as in a
    hand-built dict that uses the model's field names.
    """
    for k in keys:
        if isinstance(meta, dict) and meta.get(k) is not None:
            return meta[k]
    return None


def normalize_analysis_dict(analysis: Any) -> dict[str, Any]:
    """
    Coerce an ``AnalysisResult`` (pydantic model) or already-serialized
    dict into a plain ``dict`` and normalize the snake_case vs camelCase
    aliases under the ``conceptual_schema`` / ``physical_mapping`` keys.

    Returns a shallow copy where:

    * ``conceptualSchema`` is always present (sourced from
      ``conceptual_schema`` if needed) — and ``conceptual_schema`` is
      removed once it has been hoisted.
    * ``physicalMapping`` is always present (sourced from
      ``physical_mapping`` if needed) — and ``physical_mapping`` is
      removed once it has been hoisted.

    Centralises the conversion the OWL / docs / cypher exporters used to
    repeat (``analysis.model_dump() if hasattr(...) else analysis`` plus
    ``data.get("conceptual_schema") or data.get("conceptualSchema")``).
    """
    if hasattr(analysis, "model_dump"):
        # By alias, so a model's metadata has the same camelCase keys as the contract
        # (``healthScore``, not ``health_score``) and readers need only one spelling.
        data = dict(analysis.model_dump(by_alias=True))
    elif isinstance(analysis, dict):
        data = dict(analysis)
    else:
        raise TypeError(f"normalize_analysis_dict: unsupported type {type(analysis).__name__}")

    if "conceptualSchema" not in data and "conceptual_schema" in data:
        data["conceptualSchema"] = data.pop("conceptual_schema")
    elif "conceptual_schema" in data:
        data.pop("conceptual_schema")

    if "physicalMapping" not in data and "physical_mapping" in data:
        data["physicalMapping"] = data.pop("physical_mapping")
    elif "physical_mapping" in data:
        data.pop("physical_mapping")

    return data


def llm_cache_segment(*, provider: str, model: str, prompt_version: str | None, system_prompt: str) -> str:
    """
    The LLM-specific part of an analysis cache key.

    Everything that changes what the model is asked, or which model answers, belongs
    here: provider, model, prompt version and the effective system prompt. Without
    provider and model, switching ``--model`` (or provider) on an unchanged schema
    returned the previous model's cached answer. The provider is lower-cased so
    ``"OpenAI"`` and ``"openai"`` share entries, as they share a provider.
    """
    return "\x00".join((provider.strip().lower(), model.strip(), prompt_version or "", system_prompt))


def analysis_cache_storage_key(
    physical_fingerprint: str,
    *,
    llm_cache_segment: str | None,
    options_segment: str | None = None,
) -> str:
    """
    Filesystem-safe cache filename stem.

    Baseline / no-LLM analysis with default options is keyed only by the physical
    schema fingerprint. LLM runs also incorporate the segment built by
    :func:`llm_cache_segment` (provider, model, prompt version and effective system
    prompt), and an analysis with any result-changing option set away from its default
    incorporates ``options_segment``, so cache entries do not collide when any of
    those differ. Each segment is added only when present, so keys computed without
    one are unchanged.
    """
    if not options_segment:
        if not llm_cache_segment:
            return physical_fingerprint
        return sha256_hex(f"{physical_fingerprint}\n{llm_cache_segment}")
    return sha256_hex(f"{physical_fingerprint}\n{llm_cache_segment or ''}\noptions\n{options_segment}")


def singularize(name: str) -> str:
    """Best-effort English singularization for collection/entity names.

    Delegates to :func:`schema_analyzer.csi.naming.singularize`, so FK
    inference, type detection, quality checks and CSI class names agree. The
    two used to be separate copies that disagreed (this one turned ``buses``
    into ``buse``; the other turned ``warehouses`` into ``warehous``;
    arango-solutions-org/r2g-arango#30). Surrounding whitespace is ignored.
    """
    from .csi.naming import singularize as _singularize

    return _singularize(name.strip())


def pascal_case(name: str) -> str:
    """Convert snake_case, kebab-case, or space-separated name to PascalCase."""
    parts = [p for p in str(name).replace("-", "_").replace(" ", "_").split("_") if p]
    return "".join(p[:1].upper() + p[1:] for p in parts) or "Unknown"


def extract_first_json_object(text: str) -> str:
    """
    Extract the first top-level JSON object from a string.
    Works with model outputs that include preamble/postamble.
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")

    start = text.find("{")
    if start == -1:
        raise ValueError("No JSON object start found")

    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue

        if ch == '"':
            in_str = True
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]

    raise ValueError("Unterminated JSON object")
