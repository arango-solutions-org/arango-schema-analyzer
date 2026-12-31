"""Source-owner consent declarations (contextual-data-fabric ADR-0008, issue #70).

A data-source owner lists the collections and attributes that are not offered to
the fabric (or, in ``allow`` mode, the only ones that are). ADR-0008 D1 defines the
document; this package publishes its JSON Schema, ``consent/v1/consent_v1.schema.json``.
This library is the canonical publisher: contextual-data-fabric and r2g-arango keep
byte-identical copies pinned to a release, and ``docs/consent/v1/`` carries the same
schema plus the shared policy vectors they run.

For an ArangoDB source, ``tables`` lists collections (document and edge alike) and
``columns`` lists attributes under their collection, with a dotted path for a nested
attribute (``"columns": {"accounts": ["tax_id", "address.street"]}``). Excluding an
attribute excludes everything nested under it; allowing a nested path allows only that
path.

:func:`load_consent` reads a declaration once, validates it and returns a
:class:`ConsentPolicy`: the one immutable object every analysis step asks what it may
touch. Names match the way contextual-data-fabric's admission matches them (ADR-0008 D1:
case-folded, quotes stripped, compared as whole dot-separated segments), so the analyzer
never offers what admission would refuse. In ``exclude`` mode a declared collection and a
physical one match when either name ends with the other (excluding ``public.payroll``
withholds ``payroll``, and excluding ``payroll`` withholds ``crm.payroll``); in ``allow``
mode a declared name must equal the physical name or its last part. Refusals use fixed messages and never repeat a value
from the declaration or the source.

A declaration that repeats a key in any JSON object (``"exclude"`` twice, or one
collection twice under ``"columns"``) is refused: which occurrence counts depends on the
reader, so the owner's intent is ambiguous. That is the shared contract (ADR-0008 D1,
amended 2026-12-09); contextual-data-fabric refuses such a file too, and r2g-arango is to
(``docs/consent/v1/README.md``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, cast

from jsonschema import Draft202012Validator

from ..defaults import (
    CONSENT_MAX_BYTES,
    CONSENT_MAX_NAMES,
    CONSENT_MAX_PATH_LENGTH,
    CONSENT_MAX_PATH_SEGMENTS,
    CONSENT_MAX_PROJECTION_DEPTH,
)
from ..errors import SchemaAnalyzerError
from ..utils import SYSTEM_FIELDS, sha256_bytes_hex

CONSENT_VERSION = "1"
MODES = ("exclude", "allow")

# Refusal messages. Each names the check that failed and nothing else: never a name, id
# or value from the declaration or the source (#70 "no trace"; provisional U6).
INVALID = "consent declaration is not valid"
TOO_LARGE = "consent declaration exceeds the size limit"
UNREADABLE = "consent declaration could not be read"
SOURCE_MISMATCH = "consent declaration's sourceId does not match this source"
AMBIGUOUS = "consent declaration is ambiguous for this source"
NOT_APPLIED = "snapshot was not taken under this consent declaration"
UNBUILDABLE = "consent declaration names a path the analysis cannot withhold"
OUTPUT_REFUSED = "analysis output failed the consent check"
REFERENCE_REFUSED = "a declared reference names something the consent declaration does not offer"
FOLD_UNVERIFIED = "the database's name matching could not be verified for the consent declaration"
#: Every refusal message above: safe to return verbatim, since none repeats a name.
REFUSALS = frozenset(
    {
        INVALID,
        TOO_LARGE,
        UNREADABLE,
        SOURCE_MISMATCH,
        AMBIGUOUS,
        NOT_APPLIED,
        UNBUILDABLE,
        OUTPUT_REFUSED,
        REFERENCE_REFUSED,
        FOLD_UNVERIFIED,
    }
)

#: AQL normalizing an attribute name the way :func:`_fold` does (U8, Option A). AQL has
#: no Unicode case folding. ``LOWER`` and then the published folding table
#: (:func:`fold_table`) give the table's folding wherever the server lower-cases by
#: Unicode's mappings: case folding is unchanged by lower-casing first. Where the server
#: does not (other Unicode data), :func:`unsafe_characters` finds the characters, and a
#: name holding one is never offered (``@consentUnsafe``).
#:
#: The table is applied one code point at a time (``SPLIT(x, '')`` and a lookup in
#: ``@consentFold``), never with ``SUBSTITUTE``: AQL ``SUBSTITUTE`` matches its search
#: strings by the server locale's ICU collation, so a table key also rewrites other
#: characters (``U+2DE1`` as ``U+1C80``, ``U+A785`` as ``s``), and differently per
#: locale. With the lookup, ``LOWER`` is the only server-dependent step, which the
#: parity check reads.
#:
#: Two ``LET``s after a loop over names ``{k}``, binding the folded name to ``{k}Folded``,
#: so each name folds once. An all-ASCII result of ``LOWER`` is already folded (no table
#: entry is ASCII); the server may still evaluate the lookup for it.
_AQL_FOLD_LETS = (
    "LET {k}Lower = LOWER(SUBSTITUTE({k}, '\"', '')) "
    r"LET {k}Folded = REGEX_TEST({k}Lower, '^[\\x00-\\x7F]*$') ? {k}Lower : "
    "CONCAT(FOR {k}Ch IN SPLIT({k}Lower, '') RETURN HAS(@consentFold, {k}Ch) ? @consentFold[{k}Ch] : {k}Ch) "
)
_AQL_UNSAFE = "LENGTH(FOR {u} IN @consentUnsafe FILTER CONTAINS({k}, {u}) LIMIT 1 RETURN 1) > 0"

#: The loop variable a consent-aware query reads raw documents into; the offered
#: (projected) document is then bound to the variable the rest of the query uses.
RAW_DOC = "consentDoc"


@lru_cache(maxsize=1)
def case_folding() -> dict[str, Any]:
    """The published case-folding table (``case_folding.json``, U8 Option A): full case
    folding (``CaseFolding.txt`` statuses C and F) at one Unicode version, with that
    version and the source file's SHA-256. Names are folded with it, never with the
    interpreter's ``str.casefold()``, so every Python, and contextual-data-fabric and
    r2g-arango with the same table, match a name alike."""
    from importlib.resources import files

    p = files("schema_analyzer.consent.v1").joinpath("case_folding.json")
    return cast("dict[str, Any]", json.loads(p.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def _folding() -> dict[str, str]:
    return {chr(int(cp, 16)): folded for cp, folded in case_folding()["fold"].items()}


@lru_cache(maxsize=1)
def fold_table() -> dict[str, str]:
    """The AQL substitution after ``LOWER``: the table's entries but the ASCII ones,
    which ``LOWER`` already folds."""
    return {c: f for c, f in _folding().items() if not c.isascii()}


@lru_cache(maxsize=1)
def fold_parity_blocks() -> tuple[tuple[int, int], ...]:
    """The 256-code-point blocks holding every character the table folds or folds to:
    those the snapshot checks the server's ``LOWER`` over."""
    chars = set(_folding()) | {x for f in _folding().values() for x in f}
    return tuple((b * 256, b * 256 + 255) for b in sorted({ord(c) // 256 for c in chars}))


def _block(lo: int, hi: int) -> list[str]:
    return [chr(cp) for cp in range(lo, hi + 1) if not 0xD800 <= cp <= 0xDFFF]


def unsafe_characters(lowered: Mapping[int, str], blocks: Iterable[tuple[int, int]]) -> tuple[str, ...]:
    """The characters of ``blocks`` that a server's ``LOWER`` and :func:`fold_table` do
    not fold as the published table does.

    ``lowered`` holds the server's ``LOWER`` of every character of those blocks it changes;
    a character missing from it is one the server leaves unchanged.
    """
    table, folding = fold_table(), _folding()
    out = []
    for lo, hi in blocks:
        for c in _block(lo, hi):
            server = "".join(table.get(x, x) for x in lowered.get(ord(c), c))
            if server != folding.get(c, c):
                out.append(c)
    return tuple(out)


def safe_error(exc: BaseException, policy: ConsentPolicy | None) -> str:
    """How an error is described in output and logs: in full without a policy, by its
    type only under one, since a database or parser message can repeat a withheld name."""
    return str(exc) if policy is None else type(exc).__name__


class ConsentError(SchemaAnalyzerError, ValueError):
    """A consent declaration is refused, or cannot be applied unambiguously.

    A ``SchemaAnalyzerError`` with code ``INVALID_ARGUMENT``. The message is one of this
    module's fixed refusal messages, and the exception carries no cause, so neither a
    message nor a traceback repeats the declaration.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, code="INVALID_ARGUMENT")


def load_consent_schema_v1() -> dict[str, Any]:
    """Load the bundled consent declaration v1 JSON Schema."""
    from importlib.resources import files

    p = files("schema_analyzer.consent.v1").joinpath("consent_v1.schema.json")
    return cast("dict[str, Any]", json.loads(p.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    return Draft202012Validator(load_consent_schema_v1())


def default_source_id(database: str) -> str:
    """The ``sourceId`` a declaration for ``database`` is expected to carry.

    Provisional (U2): a caller whose source is registered under another id passes that
    id to :func:`load_consent` instead.
    """
    return f"arango:{database}"


def _fold(name: str) -> str:
    folding = _folding()
    return "".join(folding.get(c, c) for c in name.replace('"', ""))


def _table_matches(declared: str, actual: str) -> bool:
    # Allow mode. ``declared`` is already folded. A qualified actual name also matches on
    # its last part.
    folded = _fold(actual)
    return declared in (folded, folded.rsplit(".", 1)[-1])


def _table_may_be(declared: str, actual: str) -> bool:
    # Exclude mode (ADR-0008 D1, as contextual-data-fabric admission matches): whole
    # segments, and either name may be a suffix of the other, since an unstated
    # qualification may be the excluded one. ``declared`` is already folded.
    theirs, ours = declared.split("."), _fold(actual).split(".")
    n = min(len(theirs), len(ours))
    return theirs[-n:] == ours[-n:]


def _column_matches(declared: str, actual: str) -> bool:
    # Excluding (or allowing) an attribute covers everything nested under it.
    folded = _fold(actual)
    return folded == declared or folded.startswith(declared + ".")


@dataclass(frozen=True)
class ConsentPolicy:
    """One validated declaration, frozen for the analysis that loaded it.

    ``sha256``, ``revision`` and ``mode`` are its identity (:meth:`provenance`). The names
    are held case-folded and never appear in ``repr``.
    """

    sha256: str
    revision: int
    mode: str
    source_id: str = field(repr=False)
    tables: frozenset[str] = field(repr=False)
    columns: tuple[tuple[str, frozenset[str]], ...] = field(repr=False)

    def provenance(self) -> dict[str, Any]:
        """The ``consent`` record an analysis made under this policy carries."""
        return {"sha256": self.sha256, "revision": self.revision, "mode": self.mode}

    def allows_collection(self, collection: str) -> bool:
        """Whether ``collection`` (document or edge) may be touched at all."""
        return self._offered(collection, None)

    def allows_attribute(self, collection: str, path: str) -> bool:
        """Whether the attribute at dotted ``path`` in ``collection`` may be touched."""
        return self._offered(collection, path)

    def serves_withheld(self, collection: str, path: str) -> bool:
        """Whether a mapping that reads attribute ``path`` of ``collection`` would serve
        something this policy withholds: the attribute itself, or one nested under it.

        Reading and emitting differ. Excluding ``address.street`` still lets the analysis
        read ``address`` with ``street`` projected out, so ``address.city`` is sampled;
        but a mapping of ``address`` is read by consumers from the stored object, which
        holds ``street``, so it is never emitted (ADR-0008 D1, the rule
        contextual-data-fabric admission applies). ``allow`` mode needs no second test:
        a parent of an allowed nested path is not offered at all.
        """
        if not self.allows_attribute(collection, path):
            return True
        folded = _fold(path)
        return self.mode == "exclude" and any(name.startswith(folded + ".") for name in self._listed(collection))

    def allowed_collections(self, names: Iterable[str]) -> list[str]:
        """The names in ``names`` this policy offers, in their order.

        Refuses (:data:`AMBIGUOUS`) when two of them differ only in case or quoting and
        ``allow`` mode would offer them: the owner named one, and which one is unknowable.
        In ``exclude`` mode such names share one decision, so both are left out.
        """
        names = list(names)
        self._refuse_ambiguous(names, self.allows_collection)
        return [n for n in names if self.allows_collection(n)]

    def allowed_attributes(self, collection: str, paths: Iterable[str]) -> list[str]:
        """The dotted ``paths`` of ``collection`` this policy offers, in their order.

        The same case-collision rule as :meth:`allowed_collections`.
        """
        paths = list(paths)
        self._refuse_ambiguous(paths, lambda p: self.allows_attribute(collection, p))
        return [p for p in paths if self.allows_attribute(collection, p)]

    def projection(
        self, collection: str, root: str = RAW_DOC, unsafe: Iterable[str] = ()
    ) -> tuple[str, dict[str, Any]] | None:
        """An AQL expression over ``root`` giving the part of a document of ``collection``
        this policy offers, with its bind variables; ``None`` when nothing is withheld.

        Withheld attributes are removed inside the database, so their values never reach
        the analyzer. Names are matched as :meth:`allows_attribute` matches them and are
        passed only as bind variables. A withheld path through a list of objects removes
        the whole list (provisional U5): one field cannot be taken out of every element.
        Under ``allow``, the system attributes are always kept (provisional U4), and an
        allowed nested path keeps its parents as objects holding only that path. A
        dotted path also matches an attribute literally named with the dots (provisional
        T2.4).

        ``unsafe`` are the characters the server folds differently from Python
        (:func:`unsafe_characters`): an attribute whose name holds one is never offered,
        in either mode, since it cannot be matched as the declaration means (U8).

        Raises :class:`ConsentError` (:data:`UNBUILDABLE`) when the paths nest deeper than
        the projection supports (provisional T9.2: refuse rather than read the rest).
        """
        if any(self._table(name, collection) for name in self.tables):
            # Exclude: the collection is withheld and never read. Allow: offered whole.
            return None
        listed = self._listed(collection)
        if self.mode == "exclude" and not listed:
            return None
        tree = _path_tree(listed)
        if self.mode == "allow":
            tree.whole |= SYSTEM_FIELDS
        binds: dict[str, Any] = {"consentFold": fold_table()}
        unsafe = tuple(unsafe)
        if unsafe:
            binds["consentUnsafe"] = list(unsafe)
        return self._project(root, tree, 0, binds, bool(unsafe)), binds

    def ambiguity_rules(self, collection: str, var: str = "d") -> list[list[tuple[str, dict[str, Any]]]]:
        """When ``allow`` mode cannot say what the owner meant for ``collection``.

        Each rule is a list of AQL conditions on an offered document ``var``; the
        analysis refuses (:data:`AMBIGUOUS`) when every condition of a rule holds for
        some document. Each condition is checked by its own yes/no query, so no name or
        value returns. The rules (provisional U8, T2.4): two top-level attributes that
        differ only in case; an allowed dotted path present both as one attribute
        literally named with the dots and as a nested one. Empty outside ``allow`` mode,
        and for a collection allowed whole.
        """
        if self.mode != "allow" or any(self._table(name, collection) for name in self.tables):
            return []
        lets = _AQL_FOLD_LETS.format(k="k")
        names = f"(FOR k IN ATTRIBUTES({var}) {lets}RETURN kFolded)"
        collision = f"(LET consentNames = {names} RETURN LENGTH(consentNames) != LENGTH(UNIQUE(consentNames)))[0]"
        fold = {"consentFold": fold_table()}
        rules: list[list[tuple[str, dict[str, Any]]]] = [[(collision, fold)]]
        for path in sorted(p for p in self._listed(collection) if "." in p):
            segments = path.split(".")
            literal = f"LENGTH(FOR k IN ATTRIBUTES({var}) {lets}FILTER kFolded == @consentLit RETURN 1) > 0"
            nested = _nested_exists(var, segments, 0)
            rules.append(
                [
                    (literal, {"consentLit": path, **fold}),
                    (nested, {**{f"consentSeg{j}": s for j, s in enumerate(segments)}, **fold}),
                ]
            )
        return rules

    def withhold_from_analysis(self, data: dict[str, Any]) -> int:
        """Remove from an analysis every property mapping this policy does not offer.

        The snapshot never held withheld attributes, but a model can still guess one, and
        an allowed nested path keeps its parent object in the sample, which the parent's
        own mapping must not claim. Foreign-key relationships over a withheld field go
        too, and so does an entity property the conceptual model declares with no mapping,
        which is read from the attribute named after it (ADR-0008 D3). Returns how many
        elements were removed; the caller reports only the count.
        """
        pm = data.get("physicalMapping")
        if not isinstance(pm, dict):
            return 0
        raw_cs = data.get("conceptualSchema")
        cs: dict[str, Any] = raw_cs if isinstance(raw_cs, dict) else {}
        removed = 0
        for section, conceptual_key, name_key in (
            ("entities", "entities", "name"),
            ("relationships", "relationships", "type"),
        ):
            entries = pm.get(section)
            if not isinstance(entries, dict):
                continue
            for element, entry in list(entries.items()):
                if not isinstance(entry, dict):
                    continue
                if entry.get("style") == "FOREIGN_KEY" and not self._foreign_key_offered(entry):
                    del entries[element]
                    _drop_conceptual(cs, conceptual_key, name_key, element)
                    removed += 1
                    continue
                collection = _mapping_collection(entry)
                props = entry.get("properties")
                if collection is None or not isinstance(props, dict):
                    continue
                for prop, mapping in list(props.items()):
                    if self.serves_withheld(collection, _property_path(prop, mapping)):
                        del props[prop]
                        _drop_conceptual_property(cs, conceptual_key, name_key, element, prop)
                        removed += 1
        for element, collection, prop in _unmapped_entity_properties(cs, pm):
            if self.serves_withheld(collection, prop):
                _drop_conceptual_property(cs, "entities", "name", element, prop)
                removed += 1
        return removed

    def output_violations(self, data: dict[str, Any]) -> int:
        """How many places in an analysis name something this policy does not offer.

        The backstop after :meth:`withhold_from_analysis`, never the enforcement: the
        same names contextual-data-fabric admission reads (collections, property
        locations, an entity property with no mapping by its name) plus type and labels
        fields and foreign-key fields. A document entity mapping that names no collection
        counts too: what it reads cannot be checked.
        """
        pm = data.get("physicalMapping")
        if not isinstance(pm, dict):
            return 0
        count = 0
        for section in ("entities", "relationships"):
            entries = pm.get(section)
            for entry in entries.values() if isinstance(entries, dict) else []:
                if not isinstance(entry, dict):
                    continue
                for key in ("collectionName", "edgeCollectionName", "fromCollection", "toCollection"):
                    if isinstance(entry.get(key), str) and not self.allows_collection(entry[key]):
                        count += 1
                if entry.get("style") == "FOREIGN_KEY" and not self._foreign_key_offered(entry):
                    count += 1
                collection = _mapping_collection(entry)
                if collection is None:
                    # A document entity's mapping names no collection: nothing it reads can
                    # be checked (admission skips it too), so it is not offered.
                    count += section == "entities"
                    continue
                for key in ("typeField", "labelsField"):
                    if isinstance(entry.get(key), str) and self.serves_withheld(collection, entry[key]):
                        count += 1
                props = entry.get("properties")
                for prop, mapping in props.items() if isinstance(props, dict) else []:
                    if self.serves_withheld(collection, _property_path(prop, mapping)):
                        count += 1
        raw_cs = data.get("conceptualSchema")
        for _, collection, prop in _unmapped_entity_properties(raw_cs if isinstance(raw_cs, dict) else {}, pm):
            if self.serves_withheld(collection, prop):
                count += 1
        return count

    def _foreign_key_offered(self, entry: Mapping[str, Any]) -> bool:
        def side(collection: Any, fields: Any) -> bool:
            return (
                isinstance(collection, str)
                and self.allows_collection(collection)
                and all(
                    isinstance(f, str) and (f in SYSTEM_FIELDS or not self.serves_withheld(collection, f))
                    for f in (fields if isinstance(fields, list) else [])
                )
            )

        return side(entry.get("fromCollection"), entry.get("fromFields")) and side(
            entry.get("toCollection"), entry.get("toKeyFields")
        )

    def _project(self, x: str, node: _PathNode, depth: int, binds: dict[str, Any], unsafe: bool) -> str:
        if depth >= CONSENT_MAX_PROJECTION_DEPTH:
            raise ConsentError(UNBUILDABLE)
        k = f"consentKey{depth}"
        key = f"{k}Folded"
        # A name the server cannot fold as Python does is never offered (U8).
        safe = f"FILTER NOT ({_AQL_UNSAFE.format(k=k, u=f'consentU{depth}')}) " if unsafe else ""

        def bind(value: Any) -> str:
            name = f"consent{len(binds)}"
            binds[name] = value
            return f"@{name}"

        # One pass over the names, each folded once, giving each attribute's offered part:
        # the first branch its folded name matches. The whole names and the children are
        # disjoint (``_prune``), so at most one matches.
        whole = bind(sorted(node.whole))
        value = f"{x}[{k}]"
        if self.mode == "exclude":
            branches = [(f"{key} IN {whole}", "{}")]
        else:
            branches = [(f"{key} IN {whole}", f"{{[{k}]: {value}}}")]
        for child in sorted(node.children):
            name = bind(child)
            inner = self._project(value, node.children[child], depth + 1, binds, unsafe)
            if self.mode == "exclude":
                # An object is projected; a list is withheld whole (U5); a scalar or null
                # has nothing under it to withhold.
                kept = f"IS_OBJECT({value}) ? {{[{k}]: {inner}}} : (IS_ARRAY({value}) ? {{}} : {{[{k}]: {value}}})"
                branches.append((f"{key} == {name}", f"({kept})"))
            else:
                # Only an object can hold the allowed path; anything else offers nothing.
                branches.append((f"{key} == {name} AND IS_OBJECT({value})", f"{{[{k}]: {inner}}}"))
        # Exclude offers an unlisted attribute as it is; allow offers nothing else.
        offered = f"{{[{k}]: {value}}}" if self.mode == "exclude" else "{}"
        for condition, part in reversed(branches):
            offered = f"({condition} ? {part} : {offered})"
        return f"MERGE(FOR {k} IN ATTRIBUTES({x}) {_AQL_FOLD_LETS.format(k=k)}{safe}RETURN {offered})"

    def _refuse_ambiguous(self, names: list[str], offered: Callable[[str], bool]) -> None:
        # Provisional (U8): only allow mode can be fooled by a collision.
        if self.mode != "allow":
            return
        seen: dict[str, str] = {}
        for name in names:
            folded = _fold(name)
            if folded in seen and seen[folded] != name and offered(name):
                raise ConsentError(AMBIGUOUS)
            seen.setdefault(folded, name)

    def _table(self, declared: str, collection: str) -> bool:
        # One rule per mode, for ``tables`` and ``columns`` keys alike (ADR-0008 D1).
        return (_table_may_be if self.mode == "exclude" else _table_matches)(declared, collection)

    def _listed(self, collection: str) -> list[str]:
        return [path for key, paths in self.columns if self._table(key, collection) for path in paths]

    def _offered(self, collection: str, path: str | None) -> bool:
        whole = any(self._table(name, collection) for name in self.tables)
        listed = self._listed(collection)
        if self.mode == "exclude":
            if whole:
                return False
            return path is None or not any(_column_matches(name, path) for name in listed)
        if whole:
            return True
        if path is None:
            return bool(listed)
        # Allowing ``address.street`` offers nothing else under ``address``.
        return any(_column_matches(name, path) for name in listed)


@dataclass
class _PathNode:
    """One level of a collection's listed attribute paths: the names listed whole here,
    and the names listed only through a nested path."""

    whole: set[str] = field(default_factory=set)
    children: dict[str, _PathNode] = field(default_factory=dict)


def _path_tree(paths: Iterable[str]) -> _PathNode:
    root = _PathNode()
    for path in paths:
        segments = path.split(".")
        node = root
        for i, segment in enumerate(segments[:-1]):
            if segment in node.whole:
                break  # a listed parent already covers the rest
            # The remainder may also be one attribute literally named with its dots (T2.4).
            node.whole.add(".".join(segments[i:]))
            node = node.children.setdefault(segment, _PathNode())
        else:
            node.whole.add(segments[-1])
    _prune(root)
    return root


def _prune(node: _PathNode) -> None:
    for name in list(node.children):
        if name in node.whole:
            del node.children[name]
        else:
            _prune(node.children[name])


def _nested_exists(var: str, segments: list[str], depth: int) -> str:
    k = f"consentSegKey{depth}"
    cond = f"{k}Folded == @consentSeg{depth}"
    if depth < len(segments) - 1:
        inner = _nested_exists(f"{var}[{k}]", segments, depth + 1)
        cond += f" AND IS_OBJECT({var}[{k}]) AND {inner}"
    return f"LENGTH(FOR {k} IN ATTRIBUTES({var}) {_AQL_FOLD_LETS.format(k=k)}FILTER {cond} RETURN 1) > 0"


def _mapping_collection(entry: Mapping[str, Any]) -> str | None:
    for key in ("collectionName", "edgeCollectionName"):
        if isinstance(entry.get(key), str) and entry[key]:
            return str(entry[key])
    return None


def _property_path(prop: str, mapping: Any) -> str:
    # A property mapping names its attribute by ``field`` (one name, dots included) or
    # ``path`` (one name per level); with neither, the property name is the attribute.
    if isinstance(mapping, dict):
        if isinstance(mapping.get("field"), str):
            return str(mapping["field"])
        if isinstance(mapping.get("path"), list):
            return ".".join(str(s) for s in mapping["path"])
    return prop


def _drop_conceptual(cs: Mapping[str, Any], key: str, name_key: str, element: str) -> None:
    items = cs.get(key)
    if isinstance(items, list):
        items[:] = [i for i in items if not (isinstance(i, dict) and i.get(name_key) == element)]


def _drop_conceptual_property(cs: Mapping[str, Any], key: str, name_key: str, element: str, prop: str) -> None:
    items = cs.get(key)
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get(name_key) == element and isinstance(item.get("properties"), list):
            item["properties"][:] = [
                p for p in item["properties"] if (p.get("name") if isinstance(p, dict) else p) != prop
            ]


def _unmapped_entity_properties(cs: Mapping[str, Any], pm: Mapping[str, Any]) -> Iterator[tuple[str, str, str]]:
    """``(entity, collection, property)`` for each property a conceptual entity declares
    with no mapping in its physical entity: read from the attribute named after it
    (ADR-0008 D3), as :func:`.csi.to_csi` writes it. Relationships are not read by name."""
    entities, mapped = cs.get("entities"), pm.get("entities")
    if not isinstance(entities, list) or not isinstance(mapped, dict):
        return
    for item in entities:
        entry = mapped.get(item.get("name")) if isinstance(item, dict) else None
        collection = _mapping_collection(entry) if isinstance(entry, dict) else None
        if collection is None or not isinstance(entry, dict):
            continue
        raw = entry.get("properties")
        props: dict[str, Any] = raw if isinstance(raw, dict) else {}
        for p in list(item.get("properties") or []):
            name = p.get("name") if isinstance(p, dict) else p
            if isinstance(name, str) and name not in props:
                yield item["name"], collection, name


def same_consent(recorded: Any, policy: ConsentPolicy | None) -> bool:
    """Whether a result's recorded ``consent`` is exactly ``policy``'s identity.

    No policy matches only a result recorded without one. Anything else recorded
    (another declaration, a missing, partial or malformed record) does not match, so
    a cached or prior result is never reused across consent.
    """
    return bool(recorded == (policy.provenance() if policy is not None else None))


def load_consent(declaration: bytes | str | os.PathLike[str], *, expected_source_id: str) -> ConsentPolicy:
    """Read, validate and freeze one consent declaration.

    ``declaration`` is the document's bytes, its text (a ``str`` is always the document,
    never a file name), or a path, which is read once. The fingerprint is the SHA-256 of
    exactly those bytes, so it equals the hash contextual-data-fabric records for the file
    (provisional U1). The declaration must pass the published JSON Schema and the checks
    the schema cannot express (no repeated keys, ADR-0008 D1), and its ``sourceId`` must equal
    ``expected_source_id`` (see :func:`default_source_id`).

    Raises :class:`ConsentError`, with a fixed message, for anything else.
    """
    raw = _read(declaration)
    document = _parse(raw)
    if not _validator().is_valid(document):
        raise ConsentError(INVALID)
    mode = document.get("mode", "exclude")
    scope = document[mode]
    _check_semantics(document, scope)
    if document["sourceId"] != expected_source_id:
        raise ConsentError(SOURCE_MISMATCH)
    return ConsentPolicy(
        sha256=sha256_bytes_hex(raw),
        revision=document["revision"],
        mode=mode,
        source_id=document["sourceId"],
        tables=frozenset(_fold(name) for name in scope.get("tables", [])),
        columns=_normalized_columns(scope.get("columns", {})),
    )


def _read(declaration: bytes | str | os.PathLike[str]) -> bytes:
    if isinstance(declaration, (bytes, bytearray)):
        raw = bytes(declaration)
    elif isinstance(declaration, str):
        raw = declaration.encode("utf-8")
    elif isinstance(declaration, os.PathLike):
        try:
            with open(declaration, "rb") as f:
                raw = f.read(CONSENT_MAX_BYTES + 1)
        except OSError:
            raise ConsentError(UNREADABLE) from None
    else:
        raise ConsentError(INVALID)
    if len(raw) > CONSENT_MAX_BYTES:
        raise ConsentError(TOO_LARGE)
    return raw


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            # A repeated key is ambiguous: JSON readers disagree on which one wins.
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _no_constant(_: str) -> Any:
    raise ValueError("not JSON")


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise ConsentError(INVALID) from None


def _check_semantics(document: Mapping[str, Any], scope: Mapping[str, Any]) -> None:
    # What contextual-data-fabric's parser also refuses: blank text where a name belongs.
    if not document["sourceId"].strip() or not document["owner"].strip():
        raise ConsentError(INVALID)
    tables = scope.get("tables", [])
    columns = scope.get("columns", {})
    if sum(len(paths) for paths in columns.values()) + len(tables) > CONSENT_MAX_NAMES:
        raise ConsentError(INVALID)
    if any(not name.strip() for name in [*tables, *columns]):
        raise ConsentError(INVALID)
    for paths in columns.values():
        for path in paths:
            segments = path.split(".")
            if (
                len(path) > CONSENT_MAX_PATH_LENGTH
                or len(segments) > CONSENT_MAX_PATH_SEGMENTS
                or any(not s.strip() for s in segments)
                # Provisional (U4): system attributes are always kept, so a declaration
                # naming one is refused rather than silently not honoured.
                or _fold(segments[0]) in SYSTEM_FIELDS
            ):
                raise ConsentError(INVALID)


def _normalized_columns(columns: Mapping[str, list[str]]) -> tuple[tuple[str, frozenset[str]], ...]:
    merged: dict[str, set[str]] = {}
    for table, paths in columns.items():
        merged.setdefault(_fold(table), set()).update(_fold(p) for p in paths)
    # A path under another listed path adds nothing: the parent already covers it.
    return tuple(
        (table, frozenset(p for p in paths if not any(p.startswith(q + ".") for q in paths)))
        for table, paths in sorted(merged.items())
    )
