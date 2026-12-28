"""CSI naming and validation of relationship properties, and line breaks in ids and paths."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.tool import run_tool

URI = "https://ex.org/doc"


def _analysis(*names: str, mapped: dict[str, Any] | None = None, **spec: Any) -> dict[str, Any]:
    mapping = {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "knows", **spec}
    if mapped is not None:
        mapping["properties"] = mapped
    return {
        "conceptualSchema": {
            "entities": [{"name": "User", "labels": ["User"], "properties": []}],
            "relationships": [
                {
                    "type": "KNOWS",
                    "fromEntity": "User",
                    "toEntity": "User",
                    "properties": [{"name": n} for n in names],
                }
            ],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {"User": {"style": "COLLECTION", "collectionName": "users"}},
            "relationships": {"KNOWS": mapping},
        },
        "metadata": {},
    }


def _names(doc: dict[str, Any]) -> list[str]:
    return [p["name"] for p in doc["conceptualModel"]["relationships"][0]["properties"]]


def _mapping(doc: dict[str, Any]) -> dict[str, Any]:
    return next(iter(doc["arangoPhysicalMapping"]["relationships"].values()))


@pytest.mark.parametrize("mapped", [None, {}, {"since_date": {}}, {"since_date": {"field": "since_date"}}])
def test_a_relationship_property_is_renamed_and_its_field_recorded(mapped):
    analysis = _analysis("since_date", mapped=mapped)
    before = copy.deepcopy(analysis)
    doc = to_csi(analysis)
    assert _names(doc) == ["sinceDate"]
    assert _mapping(doc)["properties"] == {"sinceDate": {"field": "since_date"}}
    assert validate_csi(doc) == []
    assert analysis == before


def test_a_stored_field_or_path_already_mapped_is_kept():
    doc = to_csi(_analysis("a_b", "c_d", mapped={"a_b": {"field": "ab", "type": "date"}, "c_d": {"path": ["c", "d"]}}))
    assert _mapping(doc)["properties"] == {"aB": {"field": "ab", "type": "date"}, "cD": {"path": ["c", "d"]}}
    assert doc["csiVersion"] == "1.1"
    assert validate_csi(doc) == []


def test_conforming_names_are_left_alone():
    assert "properties" not in _mapping(to_csi(_analysis("since", "_uri")))
    assert _names(to_csi(_analysis("since", "_uri"))) == ["since", "_uri"]


def test_naming_off_leaves_the_names():
    assert _names(to_csi(_analysis("since_date"), owl_naming=False)) == ["since_date"]


@pytest.mark.parametrize("names, mapped", [(("a_b", "aB"), None), (("a_b",), {"aB": {"field": "x"}, "a_b": {}})])
def test_names_that_would_merge_are_refused_and_an_override_resolves_it(names, mapped):
    with pytest.raises(SchemaAnalyzerError, match="'aB'.*'a_b'") as err:
        to_csi(_analysis(*names, mapped=mapped))
    assert err.value.code == "INVALID_REQUEST"
    assert _names(to_csi(_analysis(*names, mapped=mapped), property_overrides={"a_b": "other"}))[0] == "other"


def test_ids_and_column_references_follow_the_rename():
    analysis = _analysis(
        "since_date",
        mapped={"since_date": {"field": "since_date"}},
        columns=[{"name": "SINCE", "sqlType": "date", "property": "since_date"}],
        propertyIds={"since_date": f"{URI}/kept"},
    )
    mapping = _mapping(to_csi(analysis, publisher_uri=URI))
    assert mapping["propertyIds"] == {"sinceDate": f"{URI}/kept"}
    assert mapping["columns"] == [{"name": "SINCE", "sqlType": "date", "property": "sinceDate"}]


def _published_before_the_rename() -> dict[str, Any]:
    """What a release that did not rename relationship properties published."""
    raw = _analysis("since_date", mapped={"since_date": {"field": "since_date"}})
    raw["conceptualSchema"]["relationships"][0]["type"] = "knows"
    raw["physicalMapping"]["relationships"] = {"knows": raw["physicalMapping"]["relationships"]["KNOWS"]}
    doc = to_csi(raw, owl_naming=False, publisher_uri=URI)
    prop = doc["conceptualModel"]["relationships"][0]["properties"][0]
    prop.update(datatype="xsd:date", datatypeSource="declared")
    return doc


@pytest.mark.parametrize("overrides, name", [(None, "sinceDate"), ({"since_date": "start"}, "start")])
def test_an_older_previous_document_still_carries_ids_and_declared_datatypes(overrides, name):
    previous = _published_before_the_rename()
    doc = to_csi(
        _analysis("since_date", mapped={"since_date": {"field": "since_date"}}),
        publisher_uri=URI,
        previous=previous,
        property_overrides=overrides,
    )
    assert _mapping(doc)["propertyIds"] == {name: _mapping(previous)["propertyIds"]["since_date"]}
    assert doc["conceptualModel"]["relationships"][0]["properties"] == [
        {"name": name, "datatype": "xsd:date", "datatypeSource": "declared"}
    ]
    assert validate_csi(doc) == []


def test_the_new_document_round_trips():
    doc = to_csi(_analysis("since_date"), publisher_uri=URI)
    again = to_csi(from_csi(doc))
    assert again["conceptualModel"] == doc["conceptualModel"]
    assert again["arangoPhysicalMapping"] == doc["arangoPhysicalMapping"]


def test_validate_csi_checks_relationship_property_names():
    doc = to_csi(_analysis("since_date"), owl_naming=False)
    issues = [i for i in validate_csi(doc) if "since_date" in i]
    assert len(issues) == 1 and issues[0].startswith("property KNOWS.'since_date' violates CC-12 naming")
    assert validate_csi(doc, naming=False) == []


@pytest.mark.parametrize("uri", [f"{URI}\n", f"{URI}\n/"])
@pytest.mark.parametrize("where", ["argument", "metadata", "tool"])
def test_a_publisher_uri_with_a_line_break_is_refused(uri, where):
    analysis = _analysis()
    if where == "tool":
        analysis["metadata"] = {
            "confidence": 1.0,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 1},
            "detectedPatterns": [],
            "warnings": [],
            "assumptions": [],
        }
        request = {"contractVersion": "1", "operation": "csi", "input": {"analysis": analysis}}
        assert run_tool(request)["ok"] is True
        response = run_tool({**request, "outputOptions": {"csiPublisherUri": uri}})
        assert response["error"]["code"] == "INVALID_REQUEST"
        assert "does not match" in response["error"]["message"]  # refused by the request schema itself
        return
    if where == "metadata":
        analysis["metadata"]["publisherUri"] = uri
    with pytest.raises(SchemaAnalyzerError, match="must be an absolute http") as err:
        to_csi(analysis, publisher_uri=uri if where == "argument" else None)
    assert err.value.code == "INVALID_REQUEST"


def test_validate_csi_refuses_an_id_ending_in_a_line_break():
    doc = to_csi(_analysis(), publisher_uri=URI)
    for key in ("arangoPhysicalMapping", "physicalMapping"):
        doc[key]["entities"]["User"]["id"] += "\n"
    assert any("does not match" in issue for issue in validate_csi(doc))


@pytest.mark.parametrize("value", [["a", "b"], None])
def test_a_version_1_document_must_not_carry_a_relationship_path(value):
    doc = to_csi(_analysis("x", mapped={"x": {"path": ["a", "b"]}}))
    assert doc["csiVersion"] == "1.1" and validate_csi(doc) == []
    doc["csiVersion"] = "1"
    _mapping(doc)["properties"]["x"]["path"] = value
    assert validate_csi(doc)


@pytest.mark.parametrize("name, ok", [("a\n", False), ("a\x7f", False), ("a\x85b", False), ("naïve.é", True)])
def test_a_path_name_has_no_control_character(name, ok):
    doc = to_csi(_analysis())
    user = doc["arangoPhysicalMapping"]["entities"]["User"]
    user["properties"] = {"p": {"path": [name]}}
    doc["csiVersion"] = "1.1"
    assert (validate_csi(doc) == []) is ok
