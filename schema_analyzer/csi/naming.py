"""W3C-community OWL naming for CSI conceptual models (CDF CC-12).

Every CSI-conforming conceptual model follows the OWL ecosystem convention:

* **entity (class) names** — singular ``PascalCase``: ``Account``,
  ``UsageMetric`` — never ``accounts`` or ``usage_metrics``;
* **property names** — ``lowerCamel``: ``accountId``, ``citableUrl`` — never
  ``account_id`` or ``HAS_NAME``;
* **relationship names** — ``lowerCamel`` verb phrases: ``hasPart``.

Only the *conceptual* layer is renamed. The physical mapping keeps raw
collection/field names, and every renamed property records its physical
realization under ``arangoPhysicalMapping.entities.<E>.properties.<name>.field``
so transpilers (arango-sparql-py ``phys:attributeName``, R2RML ``rr:column``)
resolve the conceptual name back to the stored one.

:func:`apply_owl_naming` is the shared producer transform (used by ``to_csi``
here and available to any CSI producer); :func:`naming_issues` is the
validation half wired into ``validate_csi``. Singularization is best-effort
English with a per-call ``overrides`` map — the curation "confirm" step is the
human backstop for the irregular cases.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Any

from ..errors import SchemaAnalyzerError
from .id_carry import is_lat_lon_pair

__all__ = [
    "lower_camel",
    "pascal_singular",
    "singularize",
    "apply_owl_naming",
    "naming_issues",
]

_ENTITY_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")
_PROPERTY_RE = re.compile(r"^[a-z][A-Za-z0-9]*$")
# Overrides may keep a system field's leading underscores, as lower_camel does.
_PROPERTY_OVERRIDE_RE = re.compile(r"^_*[a-z][A-Za-z0-9]*$")
# Split camelCase / PascalCase / snake / kebab / space / acronym runs:
# "HTTPServer" → HTTP, Server; "HAS_NAME" → HAS, NAME; "accountId" → account, Id.
_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z][a-z0-9]+|[A-Z]+|[a-z0-9]+")


def _words(name: str) -> list[str]:
    return _SPLIT_RE.findall(str(name)) or [str(name)]


#: Same word in singular and plural; :func:`singularize` leaves it alone.
_INVARIANT = frozenset({"data", "metadata", "media", "news", "series", "species", "gps", "sms", "dns", "analytics"})

#: Singular words that already end in ``s`` (``status``, ``analysis``).
_SINGULAR_ENDING_IN_S = frozenset(
    {
        "status",
        "bus",
        "campus",
        "virus",
        "alias",
        "bonus",
        "census",
        "corpus",
        "lens",
        "gas",
        "canvas",
        "atlas",
        "chassis",
        "analysis",
        "diagnosis",
        "crisis",
        "thesis",
        "hypothesis",
        "synopsis",
        "synthesis",
        "parenthesis",
        "emphasis",
    }
)

#: Irregular plural -> singular.
_IRREGULAR = {
    "people": "person",
    "children": "child",
    "men": "man",
    "women": "woman",
    "heroes": "hero",
    "potatoes": "potato",
    "tomatoes": "tomato",
    "echoes": "echo",
    "quizzes": "quiz",
    "criteria": "criterion",
    "phenomena": "phenomenon",
    "matrices": "matrix",
    "oxen": "ox",
    # Data-modelling usage, not the dictionary's: a table of customer demographics
    # holds rows that are each one demographic (Northwind models CustomerDemographic).
    "demographics": "demographic",
    "vertices": "vertex",
}
#: Plural -> singular that does not reverse (``index`` pluralizes to ``indexes``).
_SINGULARIZE_ONLY = {"indices": "index"}

#: ``-ie`` singulars, whose plural ``-ies`` must not become ``-y``.
_IE_SINGULARS = frozenset(
    {
        "movie",
        "cookie",
        "calorie",
        "zombie",
        "rookie",
        "selfie",
        "hoodie",
        "pie",
        "tie",
        "lie",
        "brownie",
        "genie",
        "smoothie",
        "collie",
        "magpie",
        "birdie",
        "prairie",
        "reverie",
        "sortie",
        "lingerie",
    }
)
#: ``-che`` singulars, whose plural ``-ches`` must not lose its ``e``.
_CHE_SINGULARS = frozenset({"cache", "niche", "avalanche", "headache", "moustache", "cliche"})


def _same_case(target: str, like: str) -> str:
    """Spell ``target`` in the case of ``like`` (UPPER, Capitalized or lower)."""
    if like.isupper():
        return target.upper()
    if like[:1].isupper():
        return target[:1].upper() + target[1:]
    return target


def _split_tail(word: str) -> tuple[str, str]:
    """``(head, tail)`` where ``tail`` is the last word of the identifier, so a
    compound (``ORDER_STATUS``, ``usage_metrics``) inflects only its last word."""
    words = _SPLIT_RE.findall(word)
    if words and word.endswith(words[-1]):
        tail = words[-1]
        return word[: len(word) - len(tail)], tail
    return "", word


def _singular_by_rules(word: str) -> str:
    low = word.lower()
    if low in _INVARIANT or low in _SINGULAR_ENDING_IN_S:
        return word
    irregular = _IRREGULAR.get(low) or _SINGULARIZE_ONLY.get(low)
    if irregular is not None:
        return _same_case(irregular, word)
    if low.endswith("ies") and len(word) > 3:
        if low[:-1] in _IE_SINGULARS:
            return word[:-1]
        return word[:-3] + ("Y" if word[-1].isupper() else "y")
    if low.endswith("es") and len(word) > 3:
        stem = low[:-2]
        if stem + "is" in _SINGULAR_ENDING_IN_S:  # analyses -> analysis
            return word[:-2] + ("IS" if word[-1].isupper() else "is")
        if stem in _SINGULAR_ENDING_IN_S or stem.endswith(("ss", "x", "sh", "zz")):
            return word[:-2]
        if stem.endswith("ch") and stem + "e" not in _CHE_SINGULARS:
            return word[:-2]
        # Otherwise the singular ends in e (warehouses, sizes, caches): drop only the s.
    if low.endswith("s") and not low.endswith("ss") and len(word) > 1:
        return word[:-1]
    return word


@dataclass(frozen=True)
class NounLexicon:
    """The dictionary layer, vendored from relational-schema-analyzer (identical bytes).

    ``plural_to_singular`` maps an inflected form to its lemma(s), primary
    reading first; ``nouns`` is every noun the lexicon knows. Generated by RSA's
    ``tools/build_noun_lexicon.py`` from LemmInflect 0.2.3 (MIT; see
    ``data/NOTICE-noun-lexicon.md``). r2g's tests check that its SHA-256 equals RSA's.
    """

    plural_to_singular: dict[str, tuple[str, ...]]
    nouns: frozenset[str]
    sha256: str


@lru_cache(maxsize=1)
def noun_lexicon() -> NounLexicon:
    """Load the vendored noun lexicon once."""
    raw = resources.files("schema_analyzer.csi.data").joinpath("noun_lexicon.json.gz").read_bytes()
    table = json.loads(gzip.decompress(raw))
    p2s = {k: tuple(v) for k, v in table["plural_to_singular"].items()}
    nouns = (
        frozenset(table["singular_to_plural"])
        | frozenset(x for v in p2s.values() for x in v)
        | frozenset(table["lemmas_only"])
    )
    return NounLexicon(p2s, nouns, hashlib.sha256(raw).hexdigest())


def _singular_word(word: str) -> str:
    """Named lists, then the dictionary, then the rules (r2g-arango#30)."""
    low = word.lower()
    if (
        low in _INVARIANT
        or low in _SINGULAR_ENDING_IN_S
        or low in _IRREGULAR
        or low in _SINGULARIZE_ONLY
        or (low.endswith("ies") and low[:-1] in _IE_SINGULARS)
    ):
        return _singular_by_rules(word)
    lexicon = noun_lexicon()
    readings = lexicon.plural_to_singular.get(low)
    if readings:
        return _same_case(readings[0], word)
    if low in lexicon.nouns:  # a noun in its own right: cactus, logistics
        return word
    return _singular_by_rules(word)


def singularize(word: str) -> str:
    """Best-effort English singular, shared with relational-schema-analyzer and r2g.

    ``ies`` -> ``y`` (but ``movies`` -> ``movie``); ``-es`` is dropped only
    after a sibilant (``addresses``, ``boxes``, ``batches``) or a singular that
    already ends in ``s`` (``statuses`` -> ``status``); any other ``-es`` keeps
    its ``e`` (``warehouses`` -> ``warehouse``); a trailing ``s`` (not ``ss``)
    is dropped; ``status``, ``analysis``, ``news``, ``series`` and a short
    irregular table (``people`` -> ``person``) are handled by name. Only the
    last word of a compound is inflected. Case-insensitive; the replacement
    follows the word's case.

    Every copy of this function is tested against the same list,
    :mod:`schema_analyzer.csi.naming_known_answers` (vendored from
    relational-schema-analyzer; arango-solutions-org/r2g-arango#30). Pass
    ``overrides`` to :func:`apply_owl_naming` for anything it still gets wrong;
    the curation step reviews the result (CDF CC-12).
    """
    if not word:
        return word
    head, tail = _split_tail(word)
    return head + _singular_word(tail)


def pascal_singular(name: str, overrides: dict[str, str] | None = None) -> str:
    """``usage_metrics`` → ``UsageMetric``; ``tickets`` → ``Ticket``."""
    if overrides and name in overrides:
        return overrides[name]
    words = _words(name)
    if words:
        words[-1] = singularize(words[-1])
    return "".join(w[:1].upper() + w[1:].lower() for w in words if w) or str(name)


def lower_camel(name: str, overrides: dict[str, str] | None = None) -> str:
    """``account_id`` → ``accountId``; ``HAS_NAME`` → ``hasName``.

    Leading underscores (ArangoDB system fields like ``_uri``) are preserved
    so physical passthrough names stay recognizable.
    """
    if overrides and name in overrides:
        return overrides[name]
    prefix = ""
    core = str(name)
    while core.startswith("_"):
        prefix += "_"
        core = core[1:]
    words = _words(core)
    if not words:
        return str(name)
    head = words[0].lower()
    tail = "".join(w[:1].upper() + w[1:].lower() for w in words[1:])
    return prefix + head + tail


def apply_owl_naming(
    csi: dict[str, Any],
    *,
    entity_overrides: dict[str, str] | None = None,
    property_overrides: dict[str, str] | None = None,
    option_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return a copy of a CSI document with OWL-conforming conceptual names.

    Renames conceptual entities/properties/relationships and the matching
    ``arangoPhysicalMapping`` keys; records each renamed property's physical
    field (``properties.<name>.field``) when not already recorded. Idempotent:
    conforming names pass through unchanged. Shard-family members, subclass
    proposals, abstract classes and ``tenantScope.tenantEntity`` follow the entity
    renames, and a relationship's ``inverseOf`` the relationship ones.

    Raises :class:`SchemaAnalyzerError` (``INVALID_REQUEST``) when two different names
    would become one (``user`` and ``users`` both ``User``): the mapping is keyed by
    name, so one of them would be dropped. The overrides resolve a clash.
    An override map that is not a dict, or an override value that is not itself a
    CC-12 name, is refused too. ``option_names`` names the options in these errors,
    keyed like :data:`PYTHON_OPTION_NAMES` (missing keys fall back to it), so the tool
    can point at its own request fields.
    """
    import copy

    option_text = {**PYTHON_OPTION_NAMES, **(option_names or {})}
    for overrides, pattern, option, form in (
        (entity_overrides, _ENTITY_RE, "entity_overrides", "PascalCase"),
        (property_overrides, _PROPERTY_OVERRIDE_RE, "property_overrides", "lowerCamel"),
    ):
        if overrides is not None and not isinstance(overrides, dict):
            raise SchemaAnalyzerError(
                f"{option_text[option]} must be a dict of raw name to name, not {type(overrides).__name__}",
                code="INVALID_REQUEST",
            )
        for raw, target in (overrides or {}).items():
            if not isinstance(target, str) or not pattern.fullmatch(target):
                raise SchemaAnalyzerError(
                    f"{option_text[option]} maps {raw!r} to {target!r}, which is not a {form} name "
                    f"(CC-12, {pattern.pattern})",
                    code="INVALID_REQUEST",
                )

    doc = copy.deepcopy(csi)
    conceptual = doc.get("conceptualModel") or {}
    physical = doc.get("arangoPhysicalMapping") or {}
    phys_entities = physical.get("entities") or {}

    entity_renames: dict[str, str] = {}
    raw_properties: dict[str, list[str]] = {}
    # Each realization of an abstract class repeats the mapping of the entity it names, and
    # may share its nested objects; detach them, so that no name is renamed twice.
    abstracts = [a for a in conceptual.get("abstractClasses") or [] if isinstance(a, dict)]
    realizations: list[dict[str, Any]] = []
    for abstract in abstracts:
        if isinstance(abstract.get("realizations"), list):
            abstract["realizations"] = copy.deepcopy(abstract["realizations"])
            realizations += [r for r in abstract["realizations"] if isinstance(r, dict)]
    for ent in conceptual.get("entities") or []:
        if not isinstance(ent, dict) or not isinstance(ent.get("name"), str):
            continue
        old = ent["name"]
        new = pascal_singular(old, entity_overrides)
        entity_renames[old] = new
        ent["name"] = new
        if isinstance(ent.get("labels"), list):
            ent["labels"] = [entity_renames.get(lb, lb) if lb == old else lb for lb in ent["labels"]]

        spec = phys_entities.get(old)
        raw_properties[old] = [
            p["name"] for p in ent.get("properties") or [] if isinstance(p, dict) and isinstance(p.get("name"), str)
        ]
        _rename_properties(ent, spec if isinstance(spec, dict) else None, new, property_overrides, option_text)
        _keep_label_value(spec, old, new)

    _refuse_clashes("entity names", entity_renames, "entity_overrides", option_text)
    # Physical-mapping entity keys follow the conceptual rename; the physical
    # collection name stays what it is.
    if isinstance(phys_entities, dict) and entity_renames:
        phys_renames: dict[str, str] = {name: entity_renames.get(name, str(name)) for name in phys_entities}
        _refuse_clashes("mapped entity names", phys_renames, "entity_overrides", option_text)
        physical["entities"] = {phys_renames[name]: spec for name, spec in phys_entities.items()}

    # Relationships: lowerCamel the type and property names; keys in the physical map follow.
    phys_rels = physical.get("relationships")
    rel_renames: dict[str, str] = {}
    for rel in conceptual.get("relationships") or []:
        if not isinstance(rel, dict):
            continue
        rtype = rel.get("type")
        if isinstance(rtype, str) and rtype:
            new = lower_camel(rtype, property_overrides)
            rel_renames[rtype] = new
            rel["type"] = new
            spec = phys_rels.get(rtype) if isinstance(phys_rels, dict) else None
            _rename_properties(
                rel,
                spec if isinstance(spec, dict) else None,
                new,
                property_overrides,
                option_text,
                only_renamed=True,
            )
        for endpoint in ("fromEntity", "toEntity"):
            val = rel.get(endpoint)
            if isinstance(val, str) and val in entity_renames:
                rel[endpoint] = entity_renames[val]
    for rel in conceptual.get("relationships") or []:
        if isinstance(rel, dict) and isinstance(rel.get("inverseOf"), str):
            rel["inverseOf"] = lower_camel(rel["inverseOf"], property_overrides)
    _refuse_clashes("relationship names", rel_renames, "property_overrides", option_text)
    if isinstance(phys_rels, dict) and rel_renames:
        rel_keys: dict[str, str] = {name: rel_renames.get(name, str(name)) for name in phys_rels}
        _refuse_clashes("mapped relationship names", rel_keys, "property_overrides", option_text)
        physical["relationships"] = {rel_keys[name]: spec for name, spec in phys_rels.items()}

    # Entity names are referenced from more places; leave none on the old name.
    families = [f for f in physical.get("shardFamilies") or [] if isinstance(f, dict)]
    refs = [(m, "entity") for f in families for m in f.get("members") or [] if isinstance(m, dict)]
    proposals = [p for p in conceptual.get("subClassOfProposals") or [] if isinstance(p, dict)]
    refs += [(p, end) for p in proposals for end in ("subClass", "superClass")]
    refs += [(a, "conceptualClass") for a in abstracts]
    for spec in realizations:
        old = spec.get("entity")
        if isinstance(old, str) and old in entity_renames:
            owner = {"properties": [{"name": n} for n in raw_properties[old]]}
            _rename_properties(owner, spec, entity_renames[old], property_overrides, option_text)
            _keep_label_value(spec, old, entity_renames[old])
    refs += [(r, "entity") for r in realizations]
    mapped = physical.get("entities")
    specs = [*(mapped.values() if isinstance(mapped, dict) else []), *realizations]
    scopes = [s.get("tenantScope") for s in specs if isinstance(s, dict)]
    refs += [(scope, "tenantEntity") for scope in scopes if isinstance(scope, dict)]
    for holder, key in refs:
        if isinstance(holder.get(key), str) and holder[key] in entity_renames:
            holder[key] = entity_renames[holder[key]]
    partial = [p for a in abstracts for p in a.get("partialProperties") or [] if isinstance(p, dict)]
    lists = [(a, key) for a in abstracts for key in ("subClasses", "members")] + [(p, "presentOn") for p in partial]
    for holder, key in lists:
        names = holder.get(key)
        if isinstance(names, list):
            holder[key] = [entity_renames.get(n, n) if isinstance(n, str) else n for n in names]
    shared = [p for a in abstracts for p in a.get("sharedProperties") or [] if isinstance(p, dict)]
    for prop in shared + partial:
        if isinstance(prop.get("name"), str):
            prop["name"] = lower_camel(prop["name"], property_overrides)

    return doc


def _keep_label_value(spec: Any, old: str, new: str) -> None:
    """Record the stored label of a ``LABELS`` mapping that left it to its entity name.

    Without a ``labelValue`` such a mapping matches the entity's name, so renaming the
    entity would change which documents it reads.
    """
    if old != new and isinstance(spec, dict) and spec.get("style") in ("LABELS", "MULTI_LABEL"):
        spec["labelValue"] = spec.get("labelValue") or old


def _rename_properties(
    owner: dict[str, Any],
    spec: dict[str, Any] | None,
    owner_name: str,
    overrides: dict[str, str] | None,
    option_text: dict[str, str],
    *,
    only_renamed: bool = False,
) -> None:
    """lowerCamel the property names of one conceptual entity or relationship, in place.

    *spec* is its physical mapping: the ``properties`` keys, ``propertyIds`` keys and
    ``columns[].property`` references follow, and the stored attribute is recorded as
    ``field``. With ``only_renamed`` a property that keeps its name and has no mapping
    entry is not given one.
    """
    renames: dict[str, str] = {}
    for prop in owner.get("properties") or []:
        if not isinstance(prop, dict) or not isinstance(prop.get("name"), str):
            continue
        old = prop["name"]
        renames[old] = prop["name"] = lower_camel(old, overrides)
    _refuse_clashes(f"property names on {owner_name!r}", renames, "property_overrides", option_text)
    if spec is None:
        return

    prop_map = spec.get("properties")
    if not isinstance(prop_map, dict):
        prop_map = {}
    # A mapped property with no conceptual one keeps its key; a rename onto it would drop it.
    _refuse_clashes(
        f"mapped property names on {owner_name!r}",
        {k: renames.get(k, k) for k in prop_map},
        "property_overrides",
        option_text,
    )
    new_prop_map: dict[str, Any] = {}
    for old, new in renames.items():
        if only_renamed and old == new and old not in prop_map:
            continue
        entry = prop_map.get(old) or prop_map.get(new) or {}
        if not isinstance(entry, dict):
            entry = {}
        # A nested value already names its location with ``path``; adding
        # ``field`` too would make the mapping invalid (never both, CSI 1.1).
        # So does a point stored in two attributes, with ``geometry.fields`` (CSI 1.3).
        if "path" not in entry and not is_lat_lon_pair(entry):
            entry.setdefault("field", old)
        new_prop_map[new] = entry
    # Preserve any pre-existing mapped properties we didn't rename.
    for k, v in prop_map.items():
        if k not in renames and k not in new_prop_map:
            new_prop_map[k] = v
    # An embedding names the property it was made from; follow the rename.
    for entry in new_prop_map.values():
        embedding = entry.get("embedding") if isinstance(entry, dict) else None
        if isinstance(embedding, dict) and isinstance(embedding.get("of"), str):
            embedding["of"] = renames.get(embedding["of"], embedding["of"])
    if new_prop_map:
        spec["properties"] = new_prop_map
    # Mapping ids (issue #42) are keyed like ``properties``; follow the rename.
    prop_ids = spec.get("propertyIds")
    if isinstance(prop_ids, dict):
        spec["propertyIds"] = {renames.get(k, k): v for k, v in prop_ids.items()}
    # So do column references; the column's own name is the physical one and stays.
    columns = spec.get("columns")
    for column in columns if isinstance(columns, list) else []:
        if isinstance(column, dict) and isinstance(column.get("property"), str):
            column["property"] = renames.get(column["property"], column["property"])


PYTHON_OPTION_NAMES = {
    "how": "call to_csi with",
    "entity_overrides": "entity_overrides",
    "property_overrides": "property_overrides",
    "owl_naming": "owl_naming=False",
}


def _refuse_clashes(what: str, renames: dict[str, str], override_arg: str, names: dict[str, str]) -> None:
    """Raise when two different raw names in *renames* map to one new name."""
    by_new: dict[str, list[str]] = {}
    for old, new in renames.items():
        by_new.setdefault(new, []).append(old)
    clashes = [
        f"{', '.join(map(repr, sorted(olds)))} all become {new!r}" for new, olds in by_new.items() if len(olds) > 1
    ]
    if clashes:
        raise SchemaAnalyzerError(
            f"OWL naming would merge {what}: {'; '.join(clashes)}. "
            f"Rename one of each at the source, or {names['how']} {names[override_arg]} or {names['owl_naming']}",
            code="INVALID_REQUEST",
        )


def naming_issues(csi: dict[str, Any]) -> list[str]:
    """CC-12 naming checks for ``validate_csi``.

    Pattern-level only (singularity is a convention reviewed in curation):
    entity names must be PascalCase identifiers, property/relationship names
    lowerCamel identifiers.
    """
    issues: list[str] = []
    conceptual = csi.get("conceptualModel") or {}
    for ent in conceptual.get("entities") or []:
        if not isinstance(ent, dict):
            continue
        name = ent.get("name")
        if isinstance(name, str) and not _ENTITY_RE.fullmatch(name):
            issues.append(f"entity {name!r} violates CC-12 naming (expected singular PascalCase, e.g. 'UsageMetric')")
        issues.extend(_property_naming_issues(ent, name))
    for rel in conceptual.get("relationships") or []:
        if not isinstance(rel, dict):
            continue
        rtype = rel.get("type")
        if isinstance(rtype, str) and not _PROPERTY_RE.fullmatch(rtype):
            issues.append(f"relationship {rtype!r} violates CC-12 naming (expected lowerCamel, e.g. 'hasPart')")
        issues.extend(_property_naming_issues(rel, rtype))
    return issues


def _property_naming_issues(owner: dict[str, Any], owner_name: Any) -> list[str]:
    return [
        f"property {owner_name}.{p!r} violates CC-12 naming (expected lowerCamel, e.g. 'accountId')"
        for prop in owner.get("properties") or []
        if isinstance(prop, dict)
        and isinstance(p := prop.get("name"), str)
        and not p.startswith("_")
        and not _PROPERTY_RE.fullmatch(p)
    ]
