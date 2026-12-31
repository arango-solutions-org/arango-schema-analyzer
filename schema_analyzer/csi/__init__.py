"""Conceptual Schema Interchange (CSI) v1 — a direction-agnostic interop format.

CSI is the minimal contract two tools standardize on to exchange a conceptual
model + its ArangoDB physical mapping, independent of *which direction* produced
it:

* ``arango-schema-analyzer`` (this library) emits CSI by reverse-engineering an
  existing ArangoDB graph (``direction = "reverse"``).
* A forward relational→graph tool (e.g. R2G) emits CSI for the graph it built
  (``direction = "forward"``), and can consume an analyzer CSI as a target
  shape.

The document is deliberately the same three blocks this library already
produces — ``conceptualModel`` (≡ ``conceptualSchema``), ``arangoPhysicalMapping``
(≡ ``physicalMapping``) — plus a small ``provenance`` envelope. Detection
enrichments (vci/rdfTopology/graphRag/source/… ) ride along as optional
additive fields; a CSI consumer never requires them.

``to_csi`` / ``from_csi`` are the producer / consumer adapters: ``from_csi``
returns the ``{conceptualSchema, physicalMapping, metadata}`` shape this
library's ``diff_analyses`` / ``compute_gold_comparison`` / quality / export
helpers already accept, so an R2G-produced CSI can be audited here directly.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import quote

from jsonschema import Draft202012Validator

from ..errors import SchemaAnalyzerError
from ..field_types import DECLARED, SAMPLED
from ..provenance import library_version
from ..utils import meta_get as _meta_get
from ..utils import normalize_analysis_dict

CSI_VERSION = "1"
#: The version a document declares when some property mapping uses ``path`` (a value
#: inside a nested object). Readers of version 1 refuse it rather than read the wrong
#: field, so :func:`to_csi` writes it only when ``path`` is actually used.
CSI_VERSION_NESTED = "1.1"
#: The version a document declares when some property mapping carries ``multiValued``
#: (its attribute holds a list, one value per element; CDF #220). It includes 1.1. A
#: reader that does not know the key would read the whole list as one value, so
#: :func:`to_csi` writes it only when the key is actually used.
CSI_VERSION_LISTS = "1.2"
#: The version a document declares when some entity property mapping carries ``geometry``
#: or ``embedding`` (how a stored geometry or vector is to be read; issue #45). It
#: includes 1.2, and is written only when one of the keys is actually used.
CSI_VERSION_SEARCH = "1.3"
CSI_VERSIONS = (CSI_VERSION, CSI_VERSION_NESTED, CSI_VERSION_LISTS, CSI_VERSION_SEARCH)

#: Keys an entity property mapping may hold besides its location (``field`` / ``path``),
#: plus any key starting with ``x-``. Everything else is refused by readers.
PROPERTY_LOCATION_KEYS = ("field", "path")
PROPERTY_SEARCH_KEYS = ("geometry", "embedding")
PROPERTY_DESCRIPTIVE_KEYS = (
    "type",
    "indexed",
    "unique",
    "required",
    "role",
    "sentinelValues",
    "numericLike",
    "sampleValues",
    "multiValued",
    *PROPERTY_SEARCH_KEYS,
)

#: A publisher URI or mapping id: absolute http(s), no query or fragment (``$defs/MappingId``).
_MAPPING_ID_RE = re.compile(r"^https?://[^\s?#]+$")


def _default_source(metadata: dict[str, Any]) -> dict[str, Any]:
    """The ``provenance.source`` of an analysis this library ran: the ArangoDB snapshot."""
    fingerprint = _meta_get(metadata, "physicalSchemaFingerprint", "physical_schema_fingerprint")
    return {"kind": "arangodb", "fingerprint": fingerprint}


def build_provenance(
    metadata: dict[str, Any] | None,
    *,
    direction: str | None = None,
    source: dict[str, Any] | None = None,
    producer: str = "arango-schema-analyzer",
    producer_version: str | None = None,
    publisher_uri: str | None = None,
) -> dict[str, Any]:
    """Build the CSI ``provenance`` envelope from analysis metadata.

    ``source`` and ``direction`` default to the ones :func:`from_csi` kept from the
    document the metadata came from (``csiSource`` / ``csiDirection``), else to an
    ArangoDB descriptor keyed off the snapshot fingerprint already on the metadata, and
    ``"reverse"``; callers (e.g. the tool layer) may pass a richer
    ``{"kind", "ref", "fingerprint"}``. ``publisher_uri`` is recorded as
    ``publisher.uri``, the namespace the document's mapping ids are minted under.
    """
    meta = metadata if isinstance(metadata, dict) else {}
    if not (isinstance(source, dict) and source):
        kept = meta.get("csiSource")
        if isinstance(kept, dict) and isinstance(kept.get("kind"), str) and kept["kind"]:
            source = copy.deepcopy(kept)
        else:
            source = _default_source(meta)
    if direction is None:
        direction = meta["csiDirection"] if meta.get("csiDirection") in ("reverse", "forward") else "reverse"
    prov: dict[str, Any] = {
        "producer": producer,
        "producerVersion": producer_version or library_version(),
        "direction": direction,
        "source": source,
        "generatedAt": _meta_get(meta, "analysisCompletedAt", "analysis_completed_at", "timestamp"),
    }
    confidence = _meta_get(meta, "confidence")
    if isinstance(confidence, (int, float)):
        prov["confidence"] = confidence
    # Bitemporal stamping (PRD §3.13.5). transactionTime is mandatory (an explicit
    # alias of the completion timestamp); validTime is always present, defaulting to
    # observed-at-transaction when the analysis metadata predates §3.13.5, so CSI
    # documents from older runs still carry the two clocks the temporal store needs.
    tx = _meta_get(
        meta, "transactionTime", "transaction_time", "analysisCompletedAt", "analysis_completed_at", "timestamp"
    )
    if isinstance(tx, str) and tx:
        prov["transactionTime"] = tx
    vt = _meta_get(meta, "validTime", "valid_time")
    vts = _meta_get(meta, "validTimeSource", "valid_time_source")
    if isinstance(vt, dict) and isinstance(vt.get("from"), str):
        prov["validTime"] = {"from": vt["from"]}
        prov["validTimeSource"] = vts if isinstance(vts, str) and vts else "observed"
    elif isinstance(tx, str) and tx:
        prov["validTime"] = {"from": tx}
        prov["validTimeSource"] = "observed"
    predecessor = _meta_get(meta, "predecessorFingerprint", "predecessor_fingerprint")
    if isinstance(predecessor, str) and predecessor:
        prov["predecessorFingerprint"] = predecessor
    if publisher_uri:
        prov["publisher"] = {"uri": publisher_uri}
    return prov


def to_csi(
    analysis: Any,
    *,
    direction: str | None = None,
    source: dict[str, Any] | None = None,
    producer: str = "arango-schema-analyzer",
    producer_version: str | None = None,
    owl_naming: bool = True,
    entity_overrides: dict[str, str] | None = None,
    property_overrides: dict[str, str] | None = None,
    publisher_uri: str | None = None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Produce a CSI v1 document from an ``AnalysisResult`` or serialized dict.

    ``owl_naming`` (default on, per CDF CC-12) normalizes the *conceptual*
    layer to the W3C-community OWL style — entities singular PascalCase,
    properties/relationships lowerCamel — recording each renamed property's
    physical field so consumers resolve back to stored names. Pass
    ``owl_naming=False`` for a raw, physically-named document.

    ``publisher_uri`` (issue #42; else the analysis's ``metadata.publisherUri``, which
    :func:`from_csi` keeps) is the namespace of this one published document. With it,
    every mapping entry gets a mapping id under it — ids already on an entry are kept,
    only missing ones are minted — and the mapping is also written under
    ``physicalMapping``, equal to ``arangoPhysicalMapping``. Without it the document is
    exactly what it was before: no ids, no ``physicalMapping`` key.

    ``previous`` (issue #86) is the last published CSI document. A conceptual property
    whose ``datatypeSource`` there is ``"declared"`` keeps that ``datatype`` and source;
    when this run's sample supports a different one, ``provenance.datatypeConflicts``
    lists it (``owner``, ``property``, ``declared``, ``sampled``). Properties are matched
    by entity name or relationship type and property name, as the document names them.

    With a publisher URI, ``previous`` also carries mapping ids (issue #52): when it was
    published under the same URI, each entry at the same physical location keeps its id
    there, whatever it is now called, and no id ``previous`` used is minted for another
    location (see :mod:`.id_carry` for the locations and :func:`_mint_mapping_ids` for
    the ``<id>/<n>`` rule). A ``previous`` under another URI carries and reserves no ids.
    Passing ``previous`` with this export's URI attests that it is the predecessor
    publication; ``provenance.source.ref``, when both documents state it, must agree.
    Without a ``ref`` on either side, a wrong ``previous`` under the same URI cannot be
    detected.

    Raises :class:`SchemaAnalyzerError` (``INVALID_REQUEST``) rather than return a
    document :func:`validate_csi` would refuse: a malformed publisher URI, ids carried
    from another publisher (never re-minted), a ``propertyIds`` key whose property
    is gone (never dropped silently), a ``columns[].property`` naming no property or
    one another column already names, a malformed ``geometry`` or ``embedding``, two
    conceptual relationships sharing a ``type``,
    or OWL naming merging two properties into one name.
    It also refuses a ``previous`` whose ids are invalid or whose ``provenance.source``
    ``kind`` or ``ref`` differs or is stated on one side only, two entries sharing a
    physical location that ``previous`` also has, an entry whose id differs from its
    location's old one, or a foreign-key relationship that matches several conceptual
    relationships of its type (rather than attach its ``reference`` to one of them).
    A ``previous`` document may itself repeat a relationship ``type``; only the
    document produced here must not.
    """
    return _to_csi(
        analysis,
        direction=direction,
        source=source,
        producer=producer,
        producer_version=producer_version,
        owl_naming=owl_naming,
        entity_overrides=entity_overrides,
        property_overrides=property_overrides,
        publisher_uri=publisher_uri,
        previous=previous,
    )


def _to_csi(
    analysis: Any,
    *,
    direction: str | None = None,
    source: dict[str, Any] | None = None,
    producer: str = "arango-schema-analyzer",
    producer_version: str | None = None,
    owl_naming: bool = True,
    entity_overrides: dict[str, str] | None = None,
    property_overrides: dict[str, str] | None = None,
    publisher_uri: str | None = None,
    publisher_field: str = "publisher_uri",
    option_names: dict[str, str] | None = None,
    previous: dict[str, Any] | None = None,
    previous_field: str = "previous",
) -> dict[str, Any]:
    """:func:`to_csi`, naming the publisher URI as ``publisher_field`` in its errors.

    The tool passes ``outputOptions.csiPublisherUri`` so a caller is pointed at the
    field they set, and ``option_names`` (see :func:`.naming.apply_owl_naming`) so a
    naming clash names the request fields that resolve it.
    """
    data = normalize_analysis_dict(analysis)
    conceptual = data.get("conceptualSchema")
    physical = data.get("physicalMapping")
    metadata = data.get("metadata")
    # Both sources are checked, so a malformed or conflicting one is never hidden by the other.
    supplied = {publisher_field: publisher_uri}
    if isinstance(metadata, dict) and metadata.get("publisherUri") is not None:
        supplied["metadata.publisherUri"] = metadata["publisherUri"]
    uris: dict[str, str] = {}
    for field, value in supplied.items():
        if value is None:
            continue
        if not isinstance(value, str) or not _MAPPING_ID_RE.fullmatch(value.rstrip("/")):
            raise SchemaAnalyzerError(
                f"{field} must be an absolute http(s) URI without query or fragment: {value!r}",
                code="INVALID_REQUEST",
            )
        uris[field] = value.rstrip("/")
    if len(set(uris.values())) > 1:
        raise SchemaAnalyzerError(
            f"{publisher_field} {uris[publisher_field]!r} differs from metadata.publisherUri "
            f"{uris['metadata.publisherUri']!r}, under which this analysis's mapping ids were published; "
            "ids are kept, never re-minted under another publisher",
            code="INVALID_REQUEST",
        )
    publisher_uri = next(iter(uris.values()), None)

    doc = {
        "csiVersion": CSI_VERSION,
        "conceptualModel": conceptual
        if isinstance(conceptual, dict)
        else {"entities": [], "relationships": [], "properties": []},
        "arangoPhysicalMapping": physical if isinstance(physical, dict) else {"entities": {}, "relationships": {}},
        "provenance": build_provenance(
            metadata if isinstance(metadata, dict) else {},
            direction=direction,
            source=source,
            producer=producer,
            producer_version=producer_version,
            publisher_uri=publisher_uri,
        ),
    }
    if not owl_naming and (entity_overrides or property_overrides):
        from .naming import PYTHON_OPTION_NAMES

        names = {**PYTHON_OPTION_NAMES, **(option_names or {})}
        set_overrides = {"entity_overrides": entity_overrides, "property_overrides": property_overrides}
        given = " and ".join(names[k] for k, v in set_overrides.items() if v)
        raise SchemaAnalyzerError(
            f"OWL naming is off ({names['owl_naming']}), so {given} would be ignored; "
            "remove the overrides or the switch",
            code="INVALID_REQUEST",
        )
    if owl_naming:
        from .naming import apply_owl_naming

        doc = apply_owl_naming(
            doc,
            entity_overrides=entity_overrides,
            property_overrides=property_overrides,
            option_names=option_names,
        )
    doc = _lift_attribute_references(doc)
    doc = _settle_property_mappings(doc, metadata if isinstance(metadata, dict) else {})
    _refuse_bad_search_keys(doc)
    reserved: frozenset[str] | None = None
    if previous is not None:
        from .naming import lower_camel

        doc = _carry_declared_datatypes(
            doc,
            previous,
            previous_field,
            (lambda name: lower_camel(name, property_overrides)) if owl_naming else (lambda name: name),
        )
        if publisher_uri:
            from .id_carry import carry_mapping_ids

            doc, reserved = carry_mapping_ids(doc, previous, publisher_uri, previous_field)
    if publisher_uri:
        doc = _mint_mapping_ids(doc, publisher_uri, reserved)
        doc["physicalMapping"] = copy.deepcopy(doc["arangoPhysicalMapping"])
    issues = _identity_issues(doc)
    if issues:
        raise SchemaAnalyzerError(
            "refusing to write a CSI document with invalid mapping ids: " + "; ".join(issues),
            code="INVALID_REQUEST",
        )
    issues = _relational_reference_issues(doc)
    if issues:
        raise SchemaAnalyzerError(
            "refusing to write a CSI document with invalid column references: " + "; ".join(issues),
            code="INVALID_REQUEST",
        )
    issues = _relationship_uniqueness_issues(doc)
    if issues:
        raise SchemaAnalyzerError(
            "refusing to write a CSI document with duplicate relationship types: " + "; ".join(issues),
            code="INVALID_REQUEST",
        )
    return doc


def _declared_datatypes(
    previous: dict[str, Any], field: str, relationship_property: Callable[[str], str]
) -> dict[tuple[str, str, str], str]:
    """``(kind, owner, property) → datatype`` for every ``"declared"`` datatype in *previous*.

    Releases before OWL naming reached relationship properties published them under their
    stored names, so those are also found under the name *relationship_property* gives them.
    """
    model = previous.get("conceptualModel") if isinstance(previous, dict) else None
    if not isinstance(model, dict):
        raise SchemaAnalyzerError(f"{field} must be a CSI document with a conceptualModel", code="INVALID_REQUEST")
    out: dict[tuple[str, str, str], str] = {}
    for kind, key in (("entities", "name"), ("relationships", "type")):
        for element in model.get(kind) or []:
            if not isinstance(element, dict):
                continue
            for prop in element.get("properties") or []:
                if (
                    isinstance(prop, dict)
                    and prop.get("datatypeSource") == DECLARED
                    and isinstance(prop.get("datatype"), str)
                ):
                    out[(kind, str(element.get(key)), str(prop.get("name")))] = prop["datatype"]
    for (kind, owner, name), datatype in list(out.items()):
        if kind == "relationships":
            out.setdefault((kind, owner, relationship_property(name)), datatype)
    return out


def _carry_declared_datatypes(
    doc: dict[str, Any], previous: dict[str, Any], field: str, relationship_property: Callable[[str], str]
) -> dict[str, Any]:
    """Keep the datatypes a person declared in the last published document (issue #86).

    A declared datatype replaces the sampled one; a sample that supports a different
    datatype is reported in ``provenance.datatypeConflicts``, never resolved silently.
    """
    declared = _declared_datatypes(previous, field, relationship_property)
    if not declared:
        return doc
    doc = copy.deepcopy(doc)
    conflicts: list[dict[str, str]] = []
    for kind, key in (("entities", "name"), ("relationships", "type")):
        for element in doc["conceptualModel"].get(kind) or []:
            if not isinstance(element, dict):
                continue
            for prop in element.get("properties") or []:
                if not isinstance(prop, dict):
                    continue
                datatype = declared.get((kind, str(element.get(key)), str(prop.get("name"))))
                if datatype is None:
                    continue
                sampled = prop.get("datatype") if prop.get("datatypeSource") == SAMPLED else None
                if isinstance(sampled, str) and sampled != datatype:
                    conflicts.append(
                        {
                            "owner": str(element.get(key)),
                            "property": str(prop["name"]),
                            "declared": datatype,
                            "sampled": sampled,
                        }
                    )
                prop["datatype"] = datatype
                prop["datatypeSource"] = DECLARED
    if conflicts:
        doc["provenance"]["datatypeConflicts"] = conflicts
    return doc


def _mint_mapping_ids(doc: dict[str, Any], base: str, reserved: frozenset[str] | None = None) -> dict[str, Any]:
    """Give every mapping entry without an id one under *base* (issue #42).

    An id an entry already carries is never replaced, so an id survives a rename once
    it has been published. A new id is built from names, not positions, so exporting
    again or reordering mints the same ids.

    *reserved* (issue #52) holds the ids the previous published document used. With it,
    a name-built id that is reserved, or already carried by another entry, is not reused:
    the entry gets ``<id>/<n>`` with the smallest ``n >= 2`` that is free. No name-built
    id has that form, since a name is percent-encoded and never contains ``/``, so the
    result does not depend on the order entries are visited. r2g's mirror
    (``csi_identities.mint_mapping_ids``) must allocate the same way. Without *reserved*
    minting is unchanged.
    """
    doc = copy.deepcopy(doc)  # never mutate the caller's analysis

    def seg(name: str) -> str:
        return quote(name, safe="")

    taken: set[str] = set()
    if reserved is not None:
        from .id_carry import mapping_ids

        taken = set(reserved) | mapping_ids(doc)

    def free(candidate: str, shared: bool = False) -> str:
        # Two new entries built from one name (*shared*) are a duplicate that
        # _identity_issues refuses, not a reservation clash; they keep the plain id.
        if reserved is None or shared or candidate not in taken:
            return candidate
        n = 2
        while f"{candidate}/{n}" in taken:
            n += 1
        taken.add(f"{candidate}/{n}")
        return f"{candidate}/{n}"

    physical = doc["arangoPhysicalMapping"]
    for kind, label in (("entities", "entity"), ("relationships", "relationship")):
        specs = physical.get(kind)
        for name, spec in specs.items() if isinstance(specs, dict) else []:
            if not isinstance(spec, dict):
                continue
            prefix = f"{base}/mapping/{label}/{seg(name)}"
            if "id" not in spec:
                spec["id"] = free(prefix)
            props = spec.get("properties")
            ids = spec.setdefault("propertyIds", {}) if isinstance(props, dict) and props else None
            if isinstance(props, dict) and isinstance(ids, dict):  # a value present, valid or not, is kept
                for p in props:
                    if p not in ids:
                        ids[p] = free(f"{prefix}/property/{seg(p)}")
    conceptual = doc.get("conceptualModel")
    rels = [
        r
        for r in (conceptual.get("relationships") or [] if isinstance(conceptual, dict) else [])
        if isinstance(r, dict) and isinstance(r.get("reference"), dict)
    ]
    # Only references still without an id are new; a carried one never makes a name shared.
    types = Counter(str(r.get("type")) for r in rels if "id" not in r["reference"])
    for rel in rels:
        if "id" not in rel["reference"]:
            rel_type = str(rel.get("type"))
            candidate = f"{base}/mapping/relationship/{seg(rel_type)}/reference"
            rel["reference"]["id"] = free(candidate, shared=types[rel_type] > 1)
    return doc


def _property_key_used(physical: Any, key: str, kinds: tuple[str, ...]) -> bool:
    """Whether any property mapping under *kinds* (``entities`` / ``relationships``) carries *key*."""
    if not isinstance(physical, dict):
        return False
    for kind in kinds:
        specs = physical.get(kind)
        for spec in specs.values() if isinstance(specs, dict) else []:
            props = spec.get("properties") if isinstance(spec, dict) else None
            for entry in props.values() if isinstance(props, dict) else []:
                if isinstance(entry, dict) and key in entry:
                    return True
    return False


def _csi_version_for(physical: Any) -> str:
    """The lowest version whose readers can read *physical*'s property mappings."""
    if any(_property_key_used(physical, key, ("entities",)) for key in PROPERTY_SEARCH_KEYS):
        return CSI_VERSION_SEARCH
    if _property_key_used(physical, "multiValued", ("entities",)):
        return CSI_VERSION_LISTS
    return CSI_VERSION_NESTED if _property_key_used(physical, "path", ("entities", "relationships")) else CSI_VERSION


def prefix_unknown_keys(entry: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    """*entry* with each key CSI does not allow kept under an ``x-`` prefix.

    The prefix is repeated until the key is free (``description`` beside an existing
    ``x-description`` becomes ``x-x-description``), so no value is overwritten.
    """
    out = {k: v for k, v in entry.items() if k in allowed or k.startswith("x-")}
    for k, v in entry.items():
        if k in allowed or k.startswith("x-"):
            continue
        key = f"x-{k}"
        while key in out:
            key = f"x-{key}"
        out[key] = v
    return out


def _settle_property_mappings(doc: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    """Make the document's property mappings valid CSI and pick its version (issue #33).

    * ``csiVersion`` is ``"1.1"`` only when some property mapping uses ``path``,
      ``"1.2"`` only when some entity property mapping carries ``multiValued``, and
      ``"1.3"`` only when one carries ``geometry`` or ``embedding``, so an
      analyzer upgrade never turns a document an older reader can read into one it
      refuses.
    * An entity property mapping is strict: a key that is neither a location, a
      descriptive key nor ``x-`` prefixed (an LLM-written ``description``, say) is kept
      under ``x-<key>`` rather than dropped, so nothing is lost and readers accept it.
    * Dotted names the analyzer left unmapped because a collection holds them in two
      shapes travel in ``provenance.unresolvedFieldLocations`` for a person to settle.
    """
    physical = doc.get("arangoPhysicalMapping")
    entities = physical.get("entities") if isinstance(physical, dict) else None
    allowed = set(PROPERTY_LOCATION_KEYS) | set(PROPERTY_DESCRIPTIVE_KEYS)
    needs_copy = isinstance(entities, dict) and any(
        isinstance(entry, dict) and any(k not in allowed and not k.startswith("x-") for k in entry)
        for spec in entities.values()
        if isinstance(spec, dict) and isinstance(spec.get("properties"), dict)
        for entry in spec["properties"].values()
    )
    raw_nested = _meta_get(metadata, "nestedFields", "nested_fields")
    nested: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
    raw_conflicts = nested.get("conflicts")
    conflicts: list[Any] = raw_conflicts if isinstance(raw_conflicts, list) else []
    if needs_copy or conflicts:
        doc = copy.deepcopy(doc)  # never mutate the caller's analysis
    if needs_copy:
        for spec in doc["arangoPhysicalMapping"]["entities"].values():
            props = spec.get("properties") if isinstance(spec, dict) else None
            if not isinstance(props, dict):
                continue
            for name, entry in list(props.items()):
                if isinstance(entry, dict):
                    props[name] = prefix_unknown_keys(entry, allowed)
    if conflicts:
        doc.setdefault("provenance", {})["unresolvedFieldLocations"] = conflicts
    doc["csiVersion"] = _csi_version_for(doc.get("arangoPhysicalMapping"))
    return doc


def _lift_attribute_references(doc: dict[str, Any]) -> dict[str, Any]:
    """Move ``FOREIGN_KEY`` relationships from the physical mapping onto the conceptual one.

    CSI's physical relationship ``style`` admits only edge-backed styles
    (``DEDICATED_COLLECTION`` / ``GENERIC_WITH_TYPE``): an attribute-carried reference has
    no edge collection to name. Emitting it physically produced an invalid document, so the
    relationship rides the conceptual layer — which CSI leaves open to additive fields — with
    its join described under ``reference`` (``origin`` = ``declared`` or ``inferred``).
    Every key of the mapping travels there except ``style``, which :func:`from_csi` puts
    back, and ``enforced: false``, which it assumes; so the round trip is lossless. ``id``
    is the mapping identity (issue #42).
    """
    physical = doc.get("arangoPhysicalMapping")
    rels = physical.get("relationships") if isinstance(physical, dict) else None
    if not isinstance(rels, dict) or not any(
        isinstance(spec, dict) and spec.get("style") == "FOREIGN_KEY" for spec in rels.values()
    ):
        return doc

    doc = copy.deepcopy(doc)  # never mutate the caller's analysis
    rels = doc["arangoPhysicalMapping"]["relationships"]
    conceptual = doc.get("conceptualModel")
    concept_rels = conceptual.get("relationships") if isinstance(conceptual, dict) else None
    by_type: dict[Any, list[dict[str, Any]]] = {}
    for r in concept_rels if isinstance(concept_rels, list) else []:
        if isinstance(r, dict):
            by_type.setdefault(r.get("type"), []).append(r)

    unattributed: list[str] = []
    for name in [n for n, spec in rels.items() if isinstance(spec, dict) and spec.get("style") == "FOREIGN_KEY"]:
        spec = rels.pop(name)
        reference = {k: v for k, v in spec.items() if k != "style" and not (k == "enforced" and v is False)}
        reference["origin"] = "declared" if spec.get("method") == "declared" else "inferred"
        targets = by_type.get(name, [])
        if not targets:
            unattributed.append(name)
            continue
        if len(targets) > 1:
            # Attaching to one of them would be a guess, and the others would read as unjoined.
            raise SchemaAnalyzerError(
                f"foreign-key relationship {name!r} matches {len(targets)} conceptual relationships "
                "of that type; it can be lifted onto exactly one",
                code="INVALID_REQUEST",
            )
        targets[0]["reference"] = reference
    if unattributed:
        # Never silent: a reference with no conceptual relationship cannot be carried.
        doc.setdefault("provenance", {})["unattributedReferences"] = sorted(unattributed)
    return doc


def _restore_attribute_references(conceptual: Any, physical: Any) -> tuple[Any, Any]:
    """Inverse of :func:`_lift_attribute_references`, for :func:`from_csi`."""
    concept_rels = conceptual.get("relationships") if isinstance(conceptual, dict) else None
    if not isinstance(concept_rels, list) or not any(
        isinstance(r, dict) and isinstance(r.get("reference"), dict) for r in concept_rels
    ):
        return conceptual, physical

    conceptual = copy.deepcopy(conceptual)
    physical = copy.deepcopy(physical) if isinstance(physical, dict) else {"entities": {}, "relationships": {}}
    pm_rels = physical.setdefault("relationships", {})
    for rel in conceptual["relationships"]:
        if not isinstance(rel, dict) or not isinstance(rel.get("reference"), dict):
            continue
        if rel["type"] in pm_rels:
            # The physical mapping is keyed by type: restoring would overwrite a mapping.
            raise ValueError(
                f"conceptual relationship {rel['type']!r} carries a reference, but the physical mapping "
                "already has a relationship of that type; a CSI document must not map one type twice"
            )
        reference = dict(rel.pop("reference"))
        reference.pop("origin", None)
        reference.pop("style", None)
        pm_rels[rel["type"]] = {"style": "FOREIGN_KEY", "enforced": False, **reference}
    return conceptual, physical


def from_csi(csi: dict[str, Any]) -> dict[str, Any]:
    """Adapt a CSI v1 document into the ``{conceptualSchema, physicalMapping,
    metadata}`` shape this library's consumers (diff, gold, quality, exports)
    accept. Provenance is folded into ``metadata``: confidence, timestamp, the
    transaction and valid time, the predecessor fingerprint and, when they are not what
    :func:`to_csi` would write by itself, the source and direction (``csiSource`` /
    ``csiDirection``). ``to_csi`` writes them all again; ``producer`` is not kept, since
    it names the tool that writes a document.

    Accepts every ``csiVersion`` in :data:`CSI_VERSIONS`; a property mapping's ``path``
    (a value inside a nested object), ``multiValued`` (an attribute holding a list),
    ``geometry`` and ``embedding`` are carried through unchanged, so ``to_csi`` →
    ``from_csi`` round-trips them.

    The mapping is read from ``arangoPhysicalMapping``, else from its alias
    ``physicalMapping``; a document carrying both with different values is refused, as is
    a ``reference`` whose relationship type the mapping already maps (restoring it would
    overwrite that mapping). Mapping ids, ``relation`` / ``columns`` and ``provenance.publisher.uri`` (as
    ``metadata.publisherUri``) are kept, so ``to_csi`` writes the same ids again.
    """
    conceptual = csi.get("conceptualModel")
    physical = csi.get("arangoPhysicalMapping")
    if "physicalMapping" in csi:
        if physical is None:
            physical = csi["physicalMapping"]
        elif csi["physicalMapping"] != physical:
            raise ValueError("physicalMapping and arangoPhysicalMapping differ; a CSI document must carry one mapping")
    prov = csi.get("provenance")
    prov = prov if isinstance(prov, dict) else {}

    metadata: dict[str, Any] = {}
    if isinstance(prov.get("confidence"), (int, float)):
        metadata["confidence"] = prov["confidence"]
    if isinstance(prov.get("generatedAt"), str):
        metadata["timestamp"] = prov["generatedAt"]
    src = prov.get("source")
    if isinstance(src, dict) and isinstance(src.get("fingerprint"), str):
        metadata["physicalSchemaFingerprint"] = src["fingerprint"]
    if isinstance(src, dict) and src and src != _default_source(metadata):
        metadata["csiSource"] = copy.deepcopy(src)
    if prov.get("direction") == "forward":
        metadata["csiDirection"] = "forward"
    for key in ("transactionTime", "validTimeSource", "predecessorFingerprint"):
        if isinstance(prov.get(key), str):
            metadata[key] = prov[key]
    if isinstance(prov.get("validTime"), dict):
        metadata["validTime"] = dict(prov["validTime"])
    publisher = prov.get("publisher")
    if isinstance(publisher, dict) and isinstance(publisher.get("uri"), str):
        metadata["publisherUri"] = publisher["uri"]

    conceptual, physical = _restore_attribute_references(conceptual, physical)
    return {
        "conceptualSchema": conceptual
        if isinstance(conceptual, dict)
        else {"entities": [], "relationships": [], "properties": []},
        "physicalMapping": physical if isinstance(physical, dict) else {"entities": {}, "relationships": {}},
        "metadata": metadata,
    }


#: Marks a ``propertyIds`` key with no matching ``properties`` key in :func:`_identity_issues`.
_NO_PROPERTY = object()


def _identity_issues(document: dict[str, Any]) -> list[str]:
    """What JSON Schema cannot check about the alias and the mapping ids (issue #42).

    * ``physicalMapping``, when present beside ``arangoPhysicalMapping``, equals it.
    * Once any mapping id is present the set is complete — every entity and relationship
      mapping, every property (``propertyIds`` keys are exactly the ``properties`` keys)
      and every lifted ``reference`` — and every id is unique and lies under
      ``provenance.publisher.uri``. A document without ids claims no identity.
    """
    if not isinstance(document, dict):
        return []
    issues: list[str] = []
    physical = document.get("arangoPhysicalMapping")
    if "physicalMapping" in document and physical is not None and document["physicalMapping"] != physical:
        issues.append("physicalMapping differs from arangoPhysicalMapping")

    ids: list[tuple[str, Any]] = []  # (where, id; None when absent, _NO_PROPERTY for a stray propertyIds key)
    for kind in ("entities", "relationships"):
        specs = physical.get(kind) if isinstance(physical, dict) else None
        for name, spec in specs.items() if isinstance(specs, dict) else []:
            if not isinstance(spec, dict):
                continue
            where = f"arangoPhysicalMapping.{kind}.{name}"
            ids.append((where, spec.get("id")))
            raw_props, raw_ids = spec.get("properties"), spec.get("propertyIds")
            props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
            prop_ids: dict[str, Any] = raw_ids if isinstance(raw_ids, dict) else {}
            ids.extend((f"{where}.propertyIds.{p}", prop_ids.get(p)) for p in props)
            ids.extend((f"{where}.propertyIds.{p}", _NO_PROPERTY) for p in prop_ids if p not in props)
    conceptual = document.get("conceptualModel")
    for rel in conceptual.get("relationships") or [] if isinstance(conceptual, dict) else []:
        if isinstance(rel, dict) and isinstance(rel.get("reference"), dict):
            ids.append((f"conceptualModel.relationships.{rel.get('type')}.reference", rel["reference"].get("id")))

    # Any id-carrying key present, even empty or stray, claims identity and is checked.
    if all(i is None for _, i in ids):
        return issues
    prov = document.get("provenance")
    publisher = prov.get("publisher") if isinstance(prov, dict) else None
    base = publisher.get("uri") if isinstance(publisher, dict) else None
    if not isinstance(base, str) or not base:
        issues.append("mapping ids are present but provenance.publisher.uri is missing")
    for where, mapping_id in ids:
        if mapping_id is _NO_PROPERTY:
            issues.append(f"{where} names no property in properties")
        elif not isinstance(mapping_id, str) or not mapping_id:
            issues.append(f"{where} has no mapping id")
        elif isinstance(base, str) and base and not mapping_id.startswith(base.rstrip("/") + "/"):
            issues.append(f"{where} id {mapping_id!r} is not under publisher {base!r}")
    counts = Counter(i for _, i in ids if isinstance(i, str) and i)
    issues.extend(f"duplicate mapping id {i!r}" for i, n in sorted(counts.items()) if n > 1)
    return issues


def _relational_reference_issues(document: dict[str, Any]) -> list[str]:
    """What JSON Schema cannot check about ``columns[].property`` (issue #42).

    A column's ``property`` names a key of the sibling ``properties`` on the same entity
    or relationship mapping. At most one column may name a property: a value fed by
    several columns is multi-source and carries no reference. A column without
    ``property`` claims no link. Checked on ``arangoPhysicalMapping`` only: the alias
    must equal it (:func:`_identity_issues`).
    """
    if not isinstance(document, dict):
        return []
    physical = document.get("arangoPhysicalMapping")
    issues: list[str] = []
    for kind in ("entities", "relationships"):
        specs = physical.get(kind) if isinstance(physical, dict) else None
        for name, spec in specs.items() if isinstance(specs, dict) else []:
            if not isinstance(spec, dict) or not isinstance(spec.get("columns"), list):
                continue
            raw_props = spec.get("properties")
            props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
            claimed: dict[str, int] = {}
            for i, column in enumerate(spec["columns"]):
                if not isinstance(column, dict) or "property" not in column:
                    continue
                ref = column["property"]
                where = f"arangoPhysicalMapping.{kind}.{name}.columns[{i}].property"
                if not isinstance(ref, str) or ref == "":
                    issues.append(f"{where} must be a non-empty string, not {ref!r}")
                elif ref not in props:
                    issues.append(f"{where} {ref!r} names no property in properties")
                elif ref in claimed:
                    issues.append(f"{where} {ref!r} duplicates the property reference of columns[{claimed[ref]}]")
                else:
                    claimed[ref] = i
    return issues


def _search_key_entries(document: dict[str, Any]) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """``(entity, property, mapping, the entity's property mappings)`` for each entity
    property mapping that carries ``geometry`` or ``embedding``."""
    physical = document.get("arangoPhysicalMapping")
    entities = physical.get("entities") if isinstance(physical, dict) else None
    return [
        (entity, name, entry, spec["properties"])
        for entity, spec in (entities.items() if isinstance(entities, dict) else ())
        if isinstance(spec, dict) and isinstance(spec.get("properties"), dict)
        for name, entry in spec["properties"].items()
        if isinstance(entry, dict) and any(key in entry for key in PROPERTY_SEARCH_KEYS)
    ]


def _embedding_source_issues(document: dict[str, Any]) -> list[str]:
    """Each ``embedding.of`` that names no other mapped property of its entity (issue #45).

    A reader would search a text by vectors of something else. JSON Schema cannot
    compare the two names.
    """
    issues: list[str] = []
    for entity, name, entry, props in _search_key_entries(document):
        embedding = entry.get("embedding")
        of = embedding.get("of") if isinstance(embedding, dict) else None
        if isinstance(of, str) and (of == name or of not in props):
            issues.append(f"property {entity}.{name}: embedding.of {of!r} is not another mapped property of {entity}")
    return issues


def _refuse_bad_search_keys(document: dict[str, Any]) -> None:
    """Raise when a ``geometry`` or ``embedding`` is one :func:`validate_csi` would refuse."""
    entries = _search_key_entries(document)
    if not entries:
        return
    rules = {"$ref": "#/$defs/PropertyMapping", "$defs": load_csi_schema_v1()["$defs"]}
    validator = Draft202012Validator(rules)
    issues = [
        f"property {entity}.{name}: {err.message}"
        for entity, name, entry, _ in entries
        for err in sorted(validator.iter_errors(entry), key=str)
    ]
    issues.extend(_embedding_source_issues(document))
    if issues:
        raise SchemaAnalyzerError(
            "refusing to write a CSI document with an invalid geometry or embedding: " + "; ".join(issues),
            code="INVALID_REQUEST",
        )


def _relationship_uniqueness_issues(document: dict[str, Any]) -> list[str]:
    """What JSON Schema cannot check about ``conceptualModel.relationships[].type`` (issue #53).

    Each relationship type names one conceptual relationship in a document, whatever its
    endpoints: the type keys its ``arangoPhysicalMapping.relationships`` entry. Only
    non-empty string types on object entries are compared; JSON Schema reports the rest.
    """
    if not isinstance(document, dict):
        return []
    conceptual = document.get("conceptualModel")
    rels = conceptual.get("relationships") if isinstance(conceptual, dict) else None
    seen: dict[str, int] = {}
    issues: list[str] = []
    for i, rel in enumerate(rels if isinstance(rels, list) else []):
        rel_type = rel.get("type") if isinstance(rel, dict) else None
        if not isinstance(rel_type, str) or rel_type == "":
            continue
        if rel_type in seen:
            issues.append(
                f"conceptualModel.relationships[{i}].type {rel_type!r} duplicates relationships[{seen[rel_type]}]; "
                "each relationship type must be unique in a document"
            )
        else:
            seen[rel_type] = i
    return issues


def load_csi_schema_v1() -> dict[str, Any]:
    """Load the bundled CSI v1 JSON Schema."""
    from importlib.resources import files

    p = files("schema_analyzer.csi.v1").joinpath("csi.schema.json")
    return cast("dict[str, Any]", json.loads(p.read_text(encoding="utf-8")))


def validate_csi(document: dict[str, Any], *, naming: bool = True) -> list[str]:
    """Return a sorted list of CSI v1 validation error messages (empty = valid).

    Checks the JSON Schema, the mapping alias and mapping ids (:func:`_identity_issues`),
    column-to-property references (:func:`_relational_reference_issues`), the text each
    ``embedding`` was made from (:func:`_embedding_source_issues`), unique
    relationship types (:func:`_relationship_uniqueness_issues`) and, unless
    ``naming=False``, the CC-12 OWL naming convention on the conceptual layer (entities
    singular PascalCase, properties/relationships lowerCamel).
    """
    validator = Draft202012Validator(load_csi_schema_v1())
    issues = [err.message for err in sorted(validator.iter_errors(document), key=str)]
    issues.extend(_identity_issues(document))
    issues.extend(_relational_reference_issues(document))
    issues.extend(_embedding_source_issues(document))
    issues.extend(_relationship_uniqueness_issues(document))
    if naming:
        from .naming import naming_issues

        issues.extend(naming_issues(document))
    return issues
