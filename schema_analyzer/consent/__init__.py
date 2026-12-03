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
touch. Names match the way contextual-data-fabric's admission matches them (case-folded,
quotes stripped, a collection by its whole or last dotted part), so the analyzer never
offers what admission would refuse. Refusals use fixed messages and never repeat a value
from the declaration or the source.

A known difference from contextual-data-fabric: this loader refuses a declaration that
repeats a key in any JSON object (``"exclude"`` twice, or one collection twice under
``"columns"``). contextual-data-fabric reads declarations with ``json.loads``, which keeps
the last occurrence, so the same file can be refused here and admitted there. The refusal
is deliberate and provisional: with a repeated key, the owner's intent is ambiguous, and
which occurrence counts depends on the reader. Aligning the two repositories is still an
open question for the declaration's owners (U12).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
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

#: AQL normalizing an attribute name the way :func:`_fold` does (provisional U8). AQL has
#: no Unicode case folding. Python's ``casefold(s)`` equals ``lower(s)`` with a fixed
#: table of characters replaced (``ß`` -> ``ss``, ``ς`` -> ``σ``, ligatures; see
#: :func:`fold_table`), so ``LOWER`` and that table fold exactly as Python does wherever
#: the server lower-cases as Python does. Where it does not (a server with older Unicode
#: data), :func:`unsafe_characters` finds the characters, and a name holding one is never
#: offered (``@consentUnsafe``).
#:
#: Two ``LET``s after a loop over names ``{k}``, binding the folded name to ``{k}Folded``,
#: so each name folds once. The table costs about a millisecond a name on ArangoDB 3.12,
#: so a name ``LOWER`` leaves all ASCII skips it: no table entry is ASCII.
_AQL_FOLD_LETS = (
    "LET {k}Lower = LOWER(SUBSTITUTE({k}, '\"', '')) "
    r"LET {k}Folded = REGEX_TEST({k}Lower, '^[\\x00-\\x7F]*$') ? {k}Lower : SUBSTITUTE({k}Lower, @consentFold) "
)
_AQL_UNSAFE = "LENGTH(FOR {u} IN @consentUnsafe FILTER CONTAINS({k}, {u}) LIMIT 1 RETURN 1) > 0"

#: The loop variable a consent-aware query reads raw documents into; the offered
#: (projected) document is then bound to the variable the rest of the query uses.
RAW_DOC = "consentDoc"


def _code_points() -> Iterator[str]:
    return (chr(cp) for cp in range(sys.maxunicode + 1) if not 0xD800 <= cp <= 0xDFFF)


@lru_cache(maxsize=1)
def fold_table() -> dict[str, str]:
    """Lower-case characters whose case folding still changes them. For every string,
    ``s.casefold()`` equals ``s.lower()`` with each of these replaced (the tests check
    every code point)."""
    return {c: c.casefold() for c in _code_points() if c.casefold() != c and c.lower() == c}


@lru_cache(maxsize=1)
def fold_parity_blocks() -> tuple[tuple[tuple[int, int], ...], dict[int, str]]:
    """The 256-code-point blocks holding every cased character, and per block the MD5 of
    its characters lower-cased by Python and joined with ``|``: what a server whose
    ``LOWER`` agrees with Python's ``lower`` returns for the snapshot's parity query."""
    starts = sorted({ord(c) // 256 for c in _code_points() if c.lower() != c or c.upper() != c or c.casefold() != c})
    spans = tuple((b * 256, b * 256 + 255) for b in starts)
    expected = {lo: _md5("|".join(c.lower() for c in _block(lo, hi))) for lo, hi in spans}
    return spans, expected


def _block(lo: int, hi: int) -> list[str]:
    return [chr(cp) for cp in range(lo, hi + 1) if not 0xD800 <= cp <= 0xDFFF]


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def unsafe_characters(lowered: Mapping[int, str], blocks: Iterable[tuple[int, int]]) -> tuple[str, ...]:
    """The characters of ``blocks`` that a server folds differently from Python.

    ``lowered`` holds the server's ``LOWER`` of every character of those blocks it changes;
    a character missing from it is one the server leaves unchanged.
    """
    table = fold_table()
    out = []
    for lo, hi in blocks:
        for c in _block(lo, hi):
            server = "".join(table.get(x, x) for x in lowered.get(ord(c), c))
            if server != c.casefold():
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
    return name.replace('"', "").casefold()


def _table_matches(declared: str, actual: str) -> bool:
    # ``declared`` is already folded. A qualified actual name also matches on its last part.
    folded = _fold(actual)
    return declared in (folded, folded.rsplit(".", 1)[-1])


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
        if any(_table_matches(name, collection) for name in self.tables):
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
        if self.mode != "allow" or any(_table_matches(name, collection) for name in self.tables):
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
        too. Returns how many elements were removed; the caller reports only the count.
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
                    if not self.allows_attribute(collection, _property_path(prop, mapping)):
                        del props[prop]
                        _drop_conceptual_property(cs, conceptual_key, name_key, element, prop)
                        removed += 1
        return removed

    def output_violations(self, data: dict[str, Any]) -> int:
        """How many places in an analysis name something this policy does not offer.

        The backstop after :meth:`withhold_from_analysis`, never the enforcement: the
        same names contextual-data-fabric admission reads (collections, property
        locations) plus type fields and foreign-key fields.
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
                    continue
                if isinstance(entry.get("typeField"), str) and not self.allows_attribute(
                    collection, entry["typeField"]
                ):
                    count += 1
                props = entry.get("properties")
                for prop, mapping in props.items() if isinstance(props, dict) else []:
                    if not self.allows_attribute(collection, _property_path(prop, mapping)):
                        count += 1
        return count

    def _foreign_key_offered(self, entry: Mapping[str, Any]) -> bool:
        def side(collection: Any, fields: Any) -> bool:
            return (
                isinstance(collection, str)
                and self.allows_collection(collection)
                and all(
                    isinstance(f, str) and (f in SYSTEM_FIELDS or self.allows_attribute(collection, f))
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

    def _listed(self, collection: str) -> list[str]:
        return [path for key, paths in self.columns if _table_matches(key, collection) for path in paths]

    def _offered(self, collection: str, path: str | None) -> bool:
        whole = any(_table_matches(name, collection) for name in self.tables)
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
    the schema cannot express (provisional U12), and its ``sourceId`` must equal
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
