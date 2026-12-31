"""Exports keep what the analysis says: superclasses, line breaks, foreign-key locations,
provenance, and every reference to a name the CSI export changes."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.exports import build_cypher_resolution_index, export_mapping
from schema_analyzer.mapping import PhysicalMapping
from schema_analyzer.owl_export import export_conceptual_model_as_jsonld, export_conceptual_model_as_owl_turtle
from schema_analyzer.tool import run_tool

FK = {
    "style": "FOREIGN_KEY",
    "fromCollection": "orders",
    "fromFields": ["user_id"],
    "toCollection": "users",
    "toKeyFields": ["_key"],
    "enforced": False,
    "confidence": 0.9,
    "method": "name+overlap",
    "evidence": ["name match"],
    "source": "baseline",
    "graphs": ["shop"],
    "firstSeenAt": "2026-01-01T00:00:00Z",
    "lastValidatedAt": "2026-02-01T00:00:00Z",
}
JOIN = {
    "style": "JOIN_TABLE",
    "joinCollection": "memberships",
    "fromCollection": "users",
    "joinFromFields": ["user_id"],
    "joinFromParentFields": ["_key"],
    "toCollection": "orders",
    "joinToFields": ["order_id"],
    "joinToParentFields": ["_key"],
}


def _analysis(**conceptual: Any) -> dict[str, Any]:
    return {
        "conceptualSchema": {
            "entities": [{"name": "users"}, {"name": "orders"}],
            "relationships": [{"type": "PLACED_BY", "fromEntity": "orders", "toEntity": "users"}],
            "properties": [],
            **conceptual,
        },
        "physicalMapping": {
            "entities": {
                "users": {"style": "COLLECTION", "collectionName": "users"},
                "orders": {"style": "COLLECTION", "collectionName": "orders"},
            },
            "relationships": {"PLACED_BY": copy.deepcopy(FK)},
        },
        "metadata": {},
    }


def _call(operation: str, analysis: dict[str, Any], **options: Any) -> dict[str, Any]:
    counts = {"documentCollections": 2, "edgeCollections": 0}
    required = {"confidence": 0.5, "timestamp": "x", "analyzedCollectionCounts": counts, "detectedPatterns": []}
    analysis = {**analysis, "metadata": {**required, **analysis["metadata"]}}
    out = run_tool(
        {
            "contractVersion": "1",
            "operation": operation,
            "input": {"analysis": analysis},
            **({"outputOptions": options} if options else {}),
        }
    )
    assert out["ok"], out.get("error")
    return out["result"]


# ── OWL ──────────────────────────────────────────────────────────────────


def _subclass_of(jsonld: dict[str, Any], name: str) -> Any:
    (node,) = [n for n in jsonld["@graph"] if n["@id"].endswith(f"#{name}")]
    return node.get("rdfs:subClassOf")


@pytest.mark.parametrize("parents", [["users"], ["users", "orders"], ["users", "orders", "Party"]])
def test_jsonld_keeps_every_superclass(parents):
    analysis = _analysis(subClassOfProposals=[{"subClass": "Admin", "superClass": p} for p in parents])
    held = _subclass_of(export_conceptual_model_as_jsonld(analysis), "Admin")
    ids = [{"@id": f"http://arangodb.com/schema/hybrid#{p}"} for p in parents]
    assert held == (ids[0] if len(ids) == 1 else ids)


def test_turtle_and_jsonld_state_the_same_hierarchy():
    rdflib = pytest.importorskip("rdflib")
    analysis = _analysis(
        subClassOfProposals=[
            {"subClass": "Admin", "superClass": "users"},
            {"subClass": "Admin", "superClass": "orders"},
            {"subClass": "users", "superClass": "Party"},
        ]
    )
    turtle = rdflib.Graph().parse(data=export_conceptual_model_as_owl_turtle(analysis), format="turtle")
    jsonld = rdflib.Graph().parse(data=json.dumps(export_conceptual_model_as_jsonld(analysis)), format="json-ld")
    pairs = [set(g.subject_objects(rdflib.RDFS.subClassOf)) for g in (turtle, jsonld)]
    assert pairs[0] == pairs[1] and len(pairs[0]) == 3


@pytest.mark.parametrize("name", ["a\nb", "a\r\nb", 'a\\n"b"\n', "a\\"])
def test_a_line_break_in_a_name_leaves_the_turtle_valid(name):
    rdflib = pytest.importorskip("rdflib")
    analysis = _analysis()
    analysis["conceptualSchema"]["entities"][0]["properties"] = [{"name": name}]
    turtle = export_conceptual_model_as_owl_turtle(analysis)
    graph = rdflib.Graph().parse(data=turtle, format="turtle")
    assert rdflib.Literal(name) in set(graph.objects(None, rdflib.RDFS.label))


# ── Foreign-key and join-table locations ─────────────────────────────────


@pytest.mark.parametrize("spec", [FK, JOIN], ids=["foreign-key", "join-table"])
def test_a_relationship_without_an_edge_collection_says_where_its_join_is(spec):
    analysis = _analysis()
    analysis["physicalMapping"]["relationships"]["PLACED_BY"] = copy.deepcopy(spec)
    bookkeeping = ("enforced", "confidence", "method", "evidence", "source", "graphs", "firstSeenAt", "lastValidatedAt")
    location = {k: v for k, v in spec.items() if k not in bookkeeping}

    (prop,) = export_mapping(analysis, target="sparql")["objectProperties"]
    assert prop["physical"] == location
    entry = build_cypher_resolution_index(analysis)["relationships"]["PLACED_BY"]
    assert {k: v for k, v in entry.items() if k != "aql"} == location
    # The block alone is enough to compile the relationship.
    rebuilt = PhysicalMapping.from_json({"entities": {}, "relationships": {"PLACED_BY": prop["physical"]}})
    aql = rebuilt.aql_relationship_traversal(from_variable="a", rel_type="PLACED_BY", to_variable="b")
    assert aql["query"] == entry["aql"]["query"]


def test_the_foreign_key_location_is_reachable_through_the_tool():
    (prop,) = _call("export", _analysis(), exportTarget="sparql")["export"]["objectProperties"]
    assert prop["physical"]["fromFields"] == ["user_id"]
    entry = _call("resolve", _analysis())["resolution"]["relationships"]["PLACED_BY"]
    assert entry["toKeyFields"] == ["_key"]


# ── CSI: from_csi keeps what to_csi wrote ────────────────────────────────


@pytest.mark.parametrize("extra", [{}, {"enforced": True}, {"note": "kept"}])
def test_the_foreign_key_round_trip_is_lossless(extra):
    analysis = _analysis()
    spec = analysis["physicalMapping"]["relationships"]["PLACED_BY"]
    spec.update(extra)
    csi = to_csi(analysis, owl_naming=False)
    assert validate_csi(csi, naming=False) == []
    assert from_csi(csi)["physicalMapping"]["relationships"]["PLACED_BY"] == spec


FOREIGN = {
    "direction": "forward",
    "source": {"kind": "postgresql", "ref": "crm", "fingerprint": "sha256:rel"},
    "generatedAt": "2026-12-01T00:00:00Z",
    "transactionTime": "2026-11-30T00:00:00Z",
    "validTime": {"from": "2026-01-01T00:00:00Z"},
    "validTimeSource": "catalog",
    "predecessorFingerprint": "sha256:old",
}


def test_a_round_trip_keeps_the_provenance():
    doc = {**to_csi(_analysis()), "provenance": {"producer": "r2g", **FOREIGN}}
    again = to_csi(from_csi(doc))
    assert validate_csi(again) == []
    assert {k: again["provenance"][k] for k in FOREIGN} == FOREIGN
    assert again["provenance"]["producer"] == "arango-schema-analyzer"  # who wrote *this* document
    assert again["conceptualModel"] == doc["conceptualModel"]
    through_tool = _call("csi", from_csi(doc))["csi"]["provenance"]
    assert {k: through_tool[k] for k in FOREIGN} == FOREIGN


def test_a_republished_document_carries_ids_from_its_original():
    uri = "https://ex.org/doc"
    doc = to_csi(_analysis(), publisher_uri=uri, source=FOREIGN["source"], direction="forward")
    again = to_csi(from_csi(doc), previous=doc)
    assert again["arangoPhysicalMapping"] == doc["arangoPhysicalMapping"]


def test_an_explicit_source_and_direction_win():
    analysis = from_csi({**to_csi(_analysis()), "provenance": {"producer": "r2g", **FOREIGN}})
    prov = to_csi(analysis, source={"kind": "arangodb"}, direction="reverse")["provenance"]
    assert prov["source"] == {"kind": "arangodb"} and prov["direction"] == "reverse"


def test_the_analyzers_own_document_adds_no_source_to_the_metadata():
    analysis = _analysis()
    analysis["metadata"] = {"physicalSchemaFingerprint": "sha256:abc", "timestamp": "2026-12-01T00:00:00Z"}
    doc = to_csi(analysis)
    back = from_csi(doc)
    assert not {"csiSource", "csiDirection"} & set(back["metadata"])
    assert to_csi(back) == doc


@pytest.mark.parametrize("bad", ["postgresql", {}, {"ref": "crm"}, {"kind": 1}])
def test_a_malformed_kept_source_is_ignored(bad):
    analysis = _analysis()
    analysis["metadata"] = {"csiSource": bad, "csiDirection": "sideways"}
    doc = to_csi(analysis)
    assert doc["provenance"]["source"] == {"kind": "arangodb", "fingerprint": None}
    assert doc["provenance"]["direction"] == "reverse"
    assert validate_csi(doc) == []


# ── CSI: a rename reaches every reference ────────────────────────────────


def _strings(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {s for v in value.values() for s in _strings(v)}
    if isinstance(value, list):
        return {s for v in value for s in _strings(v)}
    return {value} if isinstance(value, str) else set()


def test_no_reference_keeps_an_old_name():
    """Entity, relationship and property names that occur in no physical place."""
    scope = {"role": "tenant_scoped", "tenantEntity": "ent_tenants", "tenantField": "t"}
    tenant = {"style": "COLLECTION", "collectionName": "c1", "tenantScope": {"role": "tenant_root"}}
    order = {
        "style": "COLLECTION",
        "collectionName": "c2",
        "tenantScope": scope,
        "properties": {"prop_a": {"field": "f1"}},
        "columns": [{"name": "f1", "sqlType": "text", "property": "prop_a"}],
    }
    analysis = {
        "conceptualSchema": {
            "entities": [
                {"name": "ent_tenants", "labels": ["ent_tenants"]},
                {"name": "ent_orders", "labels": ["ent_orders"], "properties": [{"name": "prop_a"}]},
                {"name": "ent_things", "abstract": True, "properties": [{"name": "prop_a"}]},
            ],
            "relationships": [
                {
                    "type": "REL_ONE",
                    "fromEntity": "ent_orders",
                    "toEntity": "ent_tenants",
                    "inverseOf": "REL_TWO",
                },
                {"type": "REL_TWO", "fromEntity": "ent_tenants", "toEntity": "ent_orders", "inverseOf": "REL_ONE"},
            ],
            "subClassOfProposals": [{"subClass": "ent_orders", "superClass": "ent_things"}],
            "abstractClasses": [
                {
                    "conceptualClass": "ent_things",
                    "subClasses": ["ent_orders"],
                    "members": ["ent_orders", "ent_tenants"],
                    "sharedProperties": [{"name": "prop_a", "coverage": 1.0}],
                    "partialProperties": [{"name": "prop_b", "presentOn": ["ent_orders"], "coverage": 0.5}],
                    # As conceptual-taxonomy builds them: a shallow copy of each mapping.
                    "realizations": [{"entity": "ent_orders", **order}, {"entity": "ent_tenants", **tenant}],
                }
            ],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {"ent_tenants": tenant, "ent_orders": order},
            "relationships": {
                "REL_ONE": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "e1"},
                "REL_TWO": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "e2"},
            },
            "shardFamilies": [{"name": "Fam", "members": [{"entity": "ent_orders", "collectionName": "c2"}]}],
        },
        "metadata": {},
    }
    before = copy.deepcopy(analysis)
    doc = to_csi(analysis)
    assert validate_csi(doc) == []
    assert {s for s in _strings(doc) if s.startswith(("ent_", "prop_", "REL_"))} == set()
    mapped = doc["arangoPhysicalMapping"]["entities"]
    for realization in doc["conceptualModel"]["abstractClasses"][0]["realizations"]:
        assert realization == {"entity": realization["entity"], **mapped[realization["entity"]]}
    assert analysis == before


def test_chained_overrides_rename_a_shared_reference_once():
    """``Tenant`` becomes ``Customer`` while ``Customer`` becomes ``Client``."""
    order = {
        "style": "COLLECTION",
        "collectionName": "orders",
        "tenantScope": {"role": "tenant_scoped", "tenantEntity": "Tenant"},
        "properties": {"a": {"field": "f1"}, "b": {"field": "f2"}},
        "columns": [{"name": "f1", "sqlType": "text", "property": "a"}],
    }
    analysis = _analysis(
        entities=[
            {"name": "Tenant"},
            {"name": "Customer"},
            {"name": "Order", "properties": [{"name": "a"}, {"name": "b"}]},
        ],
        relationships=[],
        abstractClasses=[{"conceptualClass": "Thing", "realizations": [{"entity": "Order", **order}]}],
    )
    analysis["physicalMapping"] = {"entities": {"Order": order}, "relationships": {}}
    doc = to_csi(
        analysis,
        entity_overrides={"Tenant": "Customer", "Customer": "Client"},
        property_overrides={"a": "b", "b": "c"},
    )
    mapped = doc["arangoPhysicalMapping"]["entities"]["Order"]
    (realization,) = doc["conceptualModel"]["abstractClasses"][0]["realizations"]
    for spec in (mapped, realization):
        assert spec["tenantScope"]["tenantEntity"] == "Customer"
        assert spec["properties"] == {"b": {"field": "f1"}, "c": {"field": "f2"}}
        assert spec["columns"][0]["property"] == "b"


@pytest.mark.parametrize("label", [None, "stored_people"])
def test_a_rename_does_not_change_which_label_is_matched(label):
    analysis = _analysis()
    spec: dict[str, Any] = {"style": "LABELS", "collectionName": "nodes", "labelsField": "labels"}
    if label:
        spec["labelValue"] = label
    analysis["physicalMapping"]["entities"]["users"] = spec
    renamed = PhysicalMapping.from_json(to_csi(analysis)["arangoPhysicalMapping"])
    original = PhysicalMapping.from_json(analysis["physicalMapping"])
    assert renamed.aql_entity_match(variable="d", entity_type="User") == original.aql_entity_match(
        variable="d", entity_type="users"
    )


def test_a_label_mapping_that_keeps_its_name_is_unchanged():
    analysis = _analysis()
    spec = {"style": "LABELS", "collectionName": "nodes", "labelsField": "labels"}
    analysis["conceptualSchema"]["entities"].append({"name": "Person"})
    analysis["physicalMapping"]["entities"]["Person"] = spec
    assert to_csi(analysis)["arangoPhysicalMapping"]["entities"]["Person"] == spec
