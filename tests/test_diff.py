"""Tests for the analysis diff (PRD §3.13.3)."""

from __future__ import annotations

import pytest

from schema_analyzer.diff import diff_analyses
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import validate_response_v1


def _analysis(entities, relationships, pm_entities, pm_rels, health=None):
    meta = {"confidence": 0.9}
    if health is not None:
        meta["healthScore"] = health
    return {
        "conceptualSchema": {
            "entities": entities,
            "relationships": relationships,
            "properties": [],
        },
        "physicalMapping": {"entities": pm_entities, "relationships": pm_rels},
        "metadata": meta,
    }


def test_diff_identical_reports_no_change():
    a = _analysis(
        [{"name": "User"}],
        [],
        {"User": {"style": "COLLECTION", "collectionName": "users"}},
        {},
    )
    d = diff_analyses(a, a)
    assert d["changed"] is False
    assert d["summary"]["entitiesAdded"] == 0


def test_diff_added_and_removed_entities():
    prev = _analysis([{"name": "User"}, {"name": "Old"}], [], {}, {})
    curr = _analysis([{"name": "User"}, {"name": "New"}], [], {}, {})
    d = diff_analyses(prev, curr)
    assert d["entities"]["added"] == ["New"]
    assert d["entities"]["removed"] == ["Old"]
    assert d["changed"] is True


def test_diff_changed_entity_properties():
    prev = _analysis([{"name": "User", "properties": [{"name": "email"}]}], [], {}, {})
    curr = _analysis([{"name": "User", "properties": [{"name": "email"}, {"name": "age"}]}], [], {}, {})
    d = diff_analyses(prev, curr)
    assert d["entities"]["changed"] == ["User"]


def test_diff_relationship_endpoint_change():
    prev = _analysis(
        [{"name": "A"}, {"name": "B"}],
        [{"type": "R", "fromEntity": "A", "toEntity": "B"}],
        {},
        {},
    )
    curr = _analysis(
        [{"name": "A"}, {"name": "B"}],
        [{"type": "R", "fromEntity": "B", "toEntity": "A"}],
        {},
        {},
    )
    d = diff_analyses(prev, curr)
    assert d["relationships"]["changed"] == ["R"]


def test_diff_mapping_style_flip():
    prev = _analysis(
        [{"name": "User"}],
        [],
        {"User": {"style": "COLLECTION", "collectionName": "users"}},
        {},
    )
    curr = _analysis(
        [{"name": "User"}],
        [],
        {"User": {"style": "LABEL", "collectionName": "nodes", "typeField": "t", "typeValue": "User"}},
        {},
    )
    d = diff_analyses(prev, curr)
    assert d["mappingStyles"]["entities"] == [{"name": "User", "from": "COLLECTION", "to": "LABEL"}]
    assert d["changed"] is True


def test_diff_health_score_delta():
    prev = _analysis([{"name": "User"}], [], {}, {}, health=60)
    curr = _analysis([{"name": "User"}], [], {}, {}, health=85)
    d = diff_analyses(prev, curr)
    assert d["healthScore"] == {"previous": 60, "current": 85, "delta": 25}


def test_diff_health_score_delta_none_when_missing():
    prev = _analysis([{"name": "User"}], [], {}, {})
    curr = _analysis([{"name": "User"}], [], {}, {}, health=85)
    d = diff_analyses(prev, curr)
    assert d["healthScore"]["delta"] is None


def test_diff_sees_property_changes_in_every_property_shape():
    """``properties`` as bare names or a dict keyed by name (``utils.entity_property_names``)."""
    for before, after in (
        (["email"], ["email", "phone"]),
        ({"email": {}}, {"email": {}, "phone": {}}),
    ):
        prev = _analysis([{"name": "User", "properties": before}], [], {}, {})
        curr = _analysis([{"name": "User", "properties": after}], [], {}, {})
        d = diff_analyses(prev, curr)
        assert d["entities"]["changed"] == ["User"], before
        assert d["changed"] is True
    same = _analysis([{"name": "User", "properties": ["email"]}], [], {}, {})
    assert diff_analyses(same, same)["changed"] is False


# ── Properties, property types and places (PRD §3.13.3) ─────────────────────


def _shop(**overrides):
    """A small analysis; each override replaces one part of it."""
    user = [{"name": "age", "type": "number"}, {"name": "joined", "type": "string", "datatype": "xsd:date"}]
    parts = {
        "user_props": user,
        "rel_props": [{"name": "since", "type": "number"}],
        "user_map": {"style": "COLLECTION", "collectionName": "users", "properties": {"age": {"field": "age"}}},
        "rel_map": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "follows"},
        **overrides,
    }
    return _analysis(
        [{"name": "User", "properties": parts["user_props"]}],
        [{"type": "FOLLOWS", "fromEntity": "User", "toEntity": "User", "properties": parts["rel_props"]}],
        {"User": parts["user_map"]},
        {"FOLLOWS": parts["rel_map"]},
    )


@pytest.mark.parametrize(
    "rel_props",
    [
        [],
        [{"name": "since", "type": "number"}, {"name": "note", "type": "string"}],
        [{"name": "since", "type": "string"}],
    ],
    ids=["lost", "added", "other type"],
)
def test_diff_relationship_properties(rel_props):
    d = diff_analyses(_shop(), _shop(rel_props=rel_props))
    assert d["changed"] is True
    assert d["relationships"]["changed"] == ["FOLLOWS"]
    assert d["entities"]["changed"] == []


@pytest.mark.parametrize(
    "change", [{"type": "string"}, {"datatype": "xsd:integer"}, {"multiValued": True}], ids=lambda c: next(iter(c))
)
def test_diff_property_type(change):
    before = [{"name": "age", "type": "number", "datatype": "xsd:decimal"}]
    after = [{**before[0], **change}]
    for prev, curr in ((before, after), (after, before)):
        d = diff_analyses(_shop(user_props=prev), _shop(user_props=curr))
        assert d["entities"]["changed"] == ["User"]
        assert d["changed"] is True


@pytest.mark.parametrize("unmeasured", [{}, {"type": "unknown"}, {"type": None}], ids=str)
def test_diff_a_type_only_one_analysis_knows_is_not_a_change(unmeasured):
    known = [{"name": "age", "type": "number", "datatype": "xsd:decimal"}]
    unknown = [{"name": "age", **unmeasured}]
    for prev, curr in ((known, unknown), (unknown, known)):
        assert diff_analyses(_shop(user_props=prev), _shop(user_props=curr))["changed"] is False


def test_diff_ignores_what_only_describes_the_data():
    noisy = [{"name": "age", "type": "number", "presence": {"count": 1}, "indexed": True, "allowedValues": [1]}]
    plain = [{"name": "age", "type": "number", "presence": {"count": 2}, "description": "years"}]
    assert diff_analyses(_shop(user_props=noisy), _shop(user_props=plain))["changed"] is False


def test_diff_renamed_collections():
    curr = _shop(
        user_map={"style": "COLLECTION", "collectionName": "customers", "properties": {"age": {"field": "age"}}},
        rel_map={"style": "DEDICATED_COLLECTION", "edgeCollectionName": "following"},
    )
    d = diff_analyses(_shop(), curr)
    assert d["changed"] is True
    assert d["mappingLocations"] == {
        "entities": [
            {"name": "User", "changes": [{"key": "collectionName", "from": "users", "to": "customers"}]},
        ],
        "relationships": [
            {"name": "FOLLOWS", "changes": [{"key": "edgeCollectionName", "from": "follows", "to": "following"}]},
        ],
    }
    assert d["mappingStyles"] == {"entities": [], "relationships": []}
    for side in ("user_map", "rel_map"):  # either one alone is a change
        moved = {"collectionName": "x", "edgeCollectionName": "x"}
        only = _shop(**{side: {**moved, "style": "COLLECTION" if side == "user_map" else "DEDICATED_COLLECTION"}})
        assert diff_analyses(_shop(), only)["changed"] is True
    assert d["summary"]["entityLocationChanges"] == d["summary"]["relationshipLocationChanges"] == 1


def test_diff_moved_type_value_and_foreign_key():
    label = {"style": "LABEL", "collectionName": "nodes", "typeField": "type", "typeValue": "User"}
    fk = {"style": "FOREIGN_KEY", "fromCollection": "a", "fromFields": ["b_id"], "toCollection": "b"}
    d = diff_analyses(
        _shop(user_map=label, rel_map=fk),
        _shop(user_map={**label, "typeValue": "user"}, rel_map={**fk, "fromFields": ["bId"]}),
    )
    assert d["mappingLocations"]["entities"][0]["changes"] == [{"key": "typeValue", "from": "User", "to": "user"}]
    assert d["mappingLocations"]["relationships"][0]["changes"] == [
        {"key": "fromFields", "from": ["b_id"], "to": ["bId"]}
    ]


def test_diff_property_read_from_another_attribute():
    def mapped(spec):
        return _shop(user_map={"style": "COLLECTION", "collectionName": "users", "properties": {"age": spec}})

    d = diff_analyses(mapped({"field": "age"}), mapped({"path": ["profile", "age"]}))
    assert d["changed"] is True
    assert d["mappingLocations"]["entities"] == [
        {"name": "User", "changes": [{"key": "properties.age", "from": "age", "to": ["profile", "age"]}]}
    ]
    # No ``field`` reads the attribute the property is named after; an unlisted one likewise.
    assert diff_analyses(mapped({"field": "age"}), mapped({}))["changed"] is False
    unlisted = _shop(user_map={"style": "COLLECTION", "collectionName": "users"})
    assert diff_analyses(mapped({"field": "age"}), unlisted)["changed"] is False


def test_diff_through_the_tool_reports_a_renamed_collection():
    meta = {
        "confidence": 0.9,
        "timestamp": "2026-01-01T00:00:00Z",
        "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 1},
        "detectedPatterns": [],
    }
    prev = {**_shop(), "metadata": meta}
    curr = {**_shop(user_map={"style": "COLLECTION", "collectionName": "customers"}), "metadata": meta}
    response = run_tool(
        {"contractVersion": "1", "operation": "diff", "input": {"previousAnalysis": prev, "analysis": curr}}
    )
    assert response["ok"], response
    assert validate_response_v1(response) == []
    assert response["result"]["diff"]["mappingLocations"]["entities"][0]["name"] == "User"
