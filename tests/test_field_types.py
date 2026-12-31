"""Property types come from the sample; declared datatypes are kept (PRD §3.2, #21, #86).

Before: every property was typed ``string`` whatever it held, so a consumer could not
tell "observed to be text" from "not looked at", and there was no datatype a person
could declare that survived regenerating the CSI.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from schema_analyzer.csi import to_csi, validate_csi
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.field_types import FieldType, apply_field_types, infer_type
from schema_analyzer.owl_export import export_conceptual_model_as_owl_turtle
from schema_analyzer.redaction import RedactionOptions, build_field_name_map, redact_snapshot_for_egress
from schema_analyzer.snapshot import snapshot_physical_schema
from schema_analyzer.tool import run_tool

from .test_nested_fields import NestedFakeDB

# ── Kinds → type ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "kinds, expected",
    [
        ({"integer": 5}, FieldType("integer", "xsd:integer")),
        ({"integer": 5, "null": 3}, FieldType("integer", "xsd:integer")),  # nulls say nothing
        ({"integer": 5, "decimal": 1}, FieldType("number", "xsd:double")),
        ({"decimal": 2}, FieldType("number", "xsd:double")),
        ({"boolean": 2}, FieldType("boolean", "xsd:boolean")),
        ({"date": 2}, FieldType("date", "xsd:date", "iso8601")),
        ({"datetime": 2}, FieldType("datetime", "xsd:dateTime", "iso8601")),
        ({"string": 2}, FieldType("string", "xsd:string")),
        ({"string": 1, "date": 1}, FieldType("string", "xsd:string")),  # text that sometimes looks like a date
        ({"date": 1, "datetime": 1}, FieldType("string", "xsd:string")),  # two date forms: not one temporal type
        ({"object": 2}, FieldType("object")),
        ({"integer": 1, "string": 1}, FieldType("unknown")),
        ({"boolean": 1, "integer": 1}, FieldType("unknown")),
        ({"array": 1}, FieldType("unknown")),  # a list of lists
        ({"null": 4}, FieldType("unknown")),
        ({}, FieldType("unknown")),
        (None, FieldType("unknown")),
    ],
)
def test_the_type_a_sample_supports(kinds, expected):
    assert infer_type(kinds) == expected


# ── Through the analysis ────────────────────────────────────────────────────

PEOPLE = [
    {
        "_key": f"{i:02}",
        "age": 20 + i,
        "score": 1.5 * i,
        "active": i % 2 == 0,
        "born": f"1990-01-{i + 1:02}",
        "seen": f"2024-02-03T10:{i:02}:00Z",
        "name": f"n{i}",
        "ids": [1, 2],
        "address": {"city": "x"},
        "mixed": i if i < 3 else str(i),
        "bad_date": "2020-13-45",
        "created_ms": 1_700_000_000_000 + i,
        "nothing": None,
    }
    for i in range(6)
]


def _analyze(monkeypatch, samples: dict[str, list[dict[str, Any]]], **options: Any) -> dict[str, Any]:
    import schema_analyzer.tool as tool_mod

    monkeypatch.setattr(tool_mod, "_connect_db", lambda conn: NestedFakeDB(samples))
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {"url": "http://localhost:8529", "database": "x", "username": "u", "password": "p"},
            "analysisOptions": {"useCache": False, **options},
        }
    )
    assert resp["ok"] is True, resp
    return resp["result"]["analysis"]


def _props(analysis: dict[str, Any], owner: str) -> tuple[dict[str, Any], dict[str, Any]]:
    concept = next(e for e in analysis["conceptualSchema"]["entities"] if e["name"] == owner)
    return {p["name"]: p for p in concept["properties"]}, analysis["physicalMapping"]["entities"][owner]["properties"]


def test_each_property_is_typed_from_its_values(monkeypatch):
    concept, mapping = _props(_analyze(monkeypatch, {"people": PEOPLE}), "Person")
    expected = {
        "age": "integer",
        "score": "number",
        "active": "boolean",
        "born": "date",
        "seen": "datetime",
        "name": "string",
        "ids": "integer",  # one element of the list
        "address": "object",
        "mixed": "unknown",
        "bad_date": "string",  # not a date the database reads
        "created_ms": "integer",  # epoch milliseconds are not guessed
        "nothing": "unknown",
    }
    assert {name: concept[name]["type"] for name in expected} == expected
    assert {name: mapping[name]["type"] for name in expected} == expected

    assert concept["age"]["datatype"] == "xsd:integer"
    assert concept["age"]["datatypeSource"] == "sampled"
    assert concept["age"]["typeEvidence"] == {"values": 6, "kinds": {"integer": 6}}
    assert concept["mixed"]["typeEvidence"] == {"values": 6, "kinds": {"integer": 3, "string": 3}}
    for name in ("mixed", "address", "nothing"):
        assert "datatype" not in concept[name] and "datatypeSource" not in concept[name]

    assert mapping["born"]["encoding"] == "iso8601"
    assert mapping["seen"]["encoding"] == "iso8601"
    assert "encoding" not in mapping["created_ms"]


def test_types_are_per_record_type_in_a_shared_collection(monkeypatch):
    things = [{"_key": f"p{i}", "type": "Person", "code": i} for i in range(3)]
    things += [{"_key": f"c{i}", "type": "Company", "code": f"C-{i}"} for i in range(3)]
    analysis = _analyze(monkeypatch, {"things": things})
    assert _props(analysis, "Person")[0]["code"]["type"] == "integer"
    assert _props(analysis, "Company")[0]["code"]["type"] == "string"
    # Mapped whole, the collection's evidence is every type value's together: mixed.
    whole = _analyze(monkeypatch, {"things": things}, entityStrategy="collection")
    (entity,) = whole["conceptualSchema"]["entities"]
    code = next(p for p in entity["properties"] if p["name"] == "code")
    assert code["type"] == "unknown"
    assert code["typeEvidence"]["kinds"] == {"integer": 3, "string": 3}


def _llm_written(snapshot: dict[str, Any]) -> dict[str, Any]:
    """An analysis as an LLM might write it: its own names and guessed types."""
    return {
        "conceptualSchema": {
            "entities": [
                {
                    "name": "Person",
                    "properties": [
                        {"name": "years", "type": "string"},
                        {"name": "label", "type": "integer"},
                        {"name": "amount", "type": "string", "datatype": "xsd:decimal", "datatypeSource": "declared"},
                        {"name": "city", "type": "string"},
                    ],
                }
            ],
            "relationships": [],
        },
        "physicalMapping": {
            "entities": {
                "Person": {
                    "style": "COLLECTION",
                    "collectionName": "people",
                    "properties": {
                        "years": {"field": "age"},
                        "label": {"field": "name"},
                        "amount": {"field": "score"},
                        "city": {"path": ["address", "city"]},
                    },
                }
            },
            "relationships": {},
        },
    }


def test_evidence_replaces_a_guessed_type_but_never_a_declared_datatype():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    data = _llm_written(snapshot)
    assert apply_field_types(data, snapshot) == 3
    props = {p["name"]: p for p in data["conceptualSchema"]["entities"][0]["properties"]}
    assert props["years"]["type"] == "integer"  # the stored field `age`
    assert props["label"]["type"] == "string"
    assert props["label"]["datatype"] == "xsd:string"
    # The type is observed, the declared datatype is kept.
    assert props["amount"]["type"] == "number"
    assert (props["amount"]["datatype"], props["amount"]["datatypeSource"]) == ("xsd:decimal", "declared")
    # A nested value has no evidence: the model's type stands.
    assert props["city"] == {"name": "city", "type": "string"}


def test_a_property_only_the_mapping_has_is_typed_too():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    data = _llm_written(snapshot)
    data["conceptualSchema"]["entities"][0]["properties"] = []
    assert apply_field_types(data, snapshot) == 3
    entries = data["physicalMapping"]["entities"]["Person"]["properties"]
    assert {name: entry.get("type") for name, entry in entries.items()} == {
        "years": "integer",
        "label": "string",
        "amount": "number",
        "city": None,
    }


def test_a_nested_value_is_not_typed_from_a_top_level_attribute_of_its_name():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    data = _llm_written(snapshot)
    data["conceptualSchema"]["entities"][0]["properties"] = [{"name": "age", "type": "string"}]
    entry = {"path": ["address", "age"]}
    data["physicalMapping"]["entities"]["Person"]["properties"] = {"age": dict(entry)}
    assert apply_field_types(data, snapshot) == 0
    assert data["conceptualSchema"]["entities"][0]["properties"] == [{"name": "age", "type": "string"}]
    assert data["physicalMapping"]["entities"]["Person"]["properties"] == {"age": entry}


def test_every_row_of_a_repeated_entity_is_typed():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    data = _llm_written(snapshot)
    entities = data["conceptualSchema"]["entities"]
    entities.append({"name": "Person", "properties": [{"name": "years", "type": "string"}]})
    apply_field_types(data, snapshot)
    assert [e["properties"][0]["type"] for e in entities] == ["integer", "integer"]


def test_an_older_snapshot_leaves_types_alone():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    for col in snapshot["collections"]:
        col["observed_fields"].pop("field_kinds")
    data = _llm_written(snapshot)
    before = copy.deepcopy(data)
    assert apply_field_types(data, snapshot) == 0
    assert data == before


def test_redaction_masks_the_kind_maps():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    name_map = build_field_name_map(snapshot["collections"])
    out = redact_snapshot_for_egress(snapshot, RedactionOptions(mask_field_names=True), field_name_map=name_map)
    (col,) = out["collections"]
    kinds = col["observed_fields"]["field_kinds"]
    assert "created_ms" not in kinds
    assert kinds[name_map["created_ms"]] == {"integer": 6}


# ── CSI and OWL ─────────────────────────────────────────────────────────────


def test_the_csi_carries_the_datatype_and_validates(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    doc = to_csi(analysis)
    assert validate_csi(doc) == []
    (person,) = doc["conceptualModel"]["entities"]
    born = next(p for p in person["properties"] if p["name"] == "born")
    assert (born["datatype"], born["datatypeSource"]) == ("xsd:date", "sampled")
    # A strict 1.x reader allows `type` on a property mapping; `encoding` rides as `x-encoding`.
    mapping = doc["arangoPhysicalMapping"]["entities"]["Person"]["properties"]["born"]
    assert mapping["type"] == "date"
    assert mapping["x-encoding"] == "iso8601"
    assert doc["csiVersion"] == "1.2"  # `ids` is a list: CSI 1.2 for multiValued, not for types


def test_the_csi_schema_refuses_an_unknown_datatype(monkeypatch):
    doc = to_csi(_analyze(monkeypatch, {"people": PEOPLE}))
    doc["conceptualModel"]["entities"][0]["properties"][0]["datatype"] = "xsd:widget"
    assert validate_csi(doc)


def _declared(doc: dict[str, Any], prop: str, datatype: str) -> dict[str, Any]:
    previous = copy.deepcopy(doc)
    for p in previous["conceptualModel"]["entities"][0]["properties"]:
        if p["name"] == prop:
            p["datatype"] = datatype
            p["datatypeSource"] = "declared"
    return previous


def test_a_declared_datatype_survives_regeneration_and_a_contradiction_is_reported(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    first = to_csi(analysis)
    previous = _declared(_declared(first, "score", "xsd:decimal"), "name", "xsd:string")

    doc = to_csi(analysis, previous=previous)
    assert validate_csi(doc) == []
    props = {p["name"]: p for p in doc["conceptualModel"]["entities"][0]["properties"]}
    assert (props["score"]["datatype"], props["score"]["datatypeSource"]) == ("xsd:decimal", "declared")
    assert (props["name"]["datatype"], props["name"]["datatypeSource"]) == ("xsd:string", "declared")
    assert props["age"]["datatypeSource"] == "sampled"
    # The sample said xsd:double; the declaration wins, and the disagreement is listed.
    assert doc["provenance"]["datatypeConflicts"] == [
        {"owner": "Person", "property": "score", "declared": "xsd:decimal", "sampled": "xsd:double"}
    ]


def test_without_declarations_the_previous_document_changes_nothing(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    first = to_csi(analysis)
    assert to_csi(analysis, previous=first) == first


def test_a_previous_that_is_not_a_csi_document_is_refused(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    with pytest.raises(SchemaAnalyzerError, match="previous must be a CSI document") as err:
        to_csi(analysis, previous={"entities": []})
    assert err.value.code == "INVALID_REQUEST"


def test_csi_previous_is_reachable_through_the_contract(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    previous = _declared(to_csi(analysis), "score", "xsd:decimal")
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "csi",
            "input": {"analysis": analysis},
            "outputOptions": {"csiPrevious": previous},
        }
    )
    assert resp["ok"] is True, resp
    conflicts = resp["result"]["csi"]["provenance"]["datatypeConflicts"]
    assert conflicts == [{"owner": "Person", "property": "score", "declared": "xsd:decimal", "sampled": "xsd:double"}]


def test_the_owl_range_comes_from_the_datatype(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    ttl = export_conceptual_model_as_owl_turtle(analysis)
    assert "rdfs:range xsd:date" in ttl
    assert "rdfs:range xsd:dateTime" in ttl
    assert "rdfs:range xsd:integer" in ttl
    assert "rdfs:range xsd:double" in ttl
    # A declared datatype wins over the type.
    person = next(e for e in analysis["conceptualSchema"]["entities"] if e["name"] == "Person")
    score = next(p for p in person["properties"] if p["name"] == "score")
    score.update(datatype="xsd:decimal", datatypeSource="declared")
    assert "rdfs:range xsd:decimal" in export_conceptual_model_as_owl_turtle(analysis)


def test_a_csi_1_2_document_passes_the_tool_response_schema(monkeypatch):
    # Issue #51: the response schema listed csiVersion 1 and 1.1 only, so a CSI with
    # a list attribute (1.2) failed run_tool with INTERNAL_ERROR.
    analysis = _analyze(monkeypatch, {"people": [{"_key": "1", "tags": ["a", "b"]}]})
    resp = run_tool({"contractVersion": "1", "operation": "csi", "input": {"analysis": analysis}})
    assert resp["ok"] is True, resp
    assert resp["result"]["csi"]["csiVersion"] == "1.2"
