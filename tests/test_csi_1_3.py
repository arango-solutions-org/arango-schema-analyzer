"""CSI 1.3: ``geometry`` and ``embedding`` on an entity property mapping (issue #45).

``CASES`` were compared with the reader in arango-sparql-py 0.18.0: it accepts and refuses
the same mappings.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.csi import CSI_VERSION_SEARCH, from_csi, to_csi, validate_csi
from schema_analyzer.csi.id_carry import property_locations
from schema_analyzer.enrichment import _set_aside_llm_search_keys
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import validate_response_v1

from .test_label_aliases_llm import _Provider
from .test_nested_fields import NestedFakeDB

PAIR = {"encoding": "latLonPair", "fields": ["lat", "lon"]}

#: property mapping of ``p`` (beside a plain ``body``) -> whether a reader accepts it
CASES: dict[str, tuple[dict[str, Any], bool]] = {
    "geojson": ({"field": "loc", "geometry": {"encoding": "geojson"}}, True),
    "geojson nested": ({"path": ["a", "loc"], "geometry": {"encoding": "geojson"}}, True),
    "wkt planar": ({"geometry": {"encoding": "wkt", "model": "planar", "srid": 3857}}, True),
    "lonLatArray": ({"field": "loc", "geometry": {"encoding": "lonLatArray"}}, True),
    "pair": ({"geometry": PAIR}, True),
    "pair nested": ({"geometry": {"encoding": "latLonPair", "fields": [["pos", "lat"], ["pos", "lon"]]}}, True),
    "geometry x- key": ({"geometry": {"encoding": "geojson", "x-note": 1}}, True),
    "geojson list": ({"multiValued": True, "geometry": {"encoding": "geojson"}}, True),
    "no encoding": ({"geometry": {}}, False),
    "geometry not an object": ({"geometry": "point"}, False),
    "geometry null": ({"geometry": None}, False),
    "unknown encoding": ({"geometry": {"encoding": "latLonArray"}}, False),
    "unknown geometry key": ({"geometry": {"encoding": "geojson", "crs": "x"}}, False),
    "unknown model": ({"geometry": {"encoding": "geojson", "model": "sphere"}}, False),
    "srid text": ({"geometry": {"encoding": "geojson", "srid": "4326"}}, False),
    "srid boolean": ({"geometry": {"encoding": "geojson", "srid": True}}, False),
    "pair without fields": ({"geometry": {"encoding": "latLonPair"}}, False),
    "pair with one field": ({"geometry": {"encoding": "latLonPair", "fields": ["lat"]}}, False),
    "pair with an empty name": ({"geometry": {"encoding": "latLonPair", "fields": ["lat", ""]}}, False),
    "pair with a backtick": ({"geometry": {"encoding": "latLonPair", "fields": ["lat", "lo`n"]}}, False),
    "pair with field": ({"field": "loc", "geometry": PAIR}, False),
    "pair with path": ({"path": ["a", "loc"], "geometry": PAIR}, False),
    "pair list": ({"multiValued": True, "geometry": PAIR}, False),
    "array list": ({"multiValued": True, "geometry": {"encoding": "lonLatArray"}}, False),
    "fields on geojson": ({"geometry": {"encoding": "geojson", "fields": ["lat", "lon"]}}, False),
    "embedding empty": ({"embedding": {}}, True),
    "embedding full": (
        {"embedding": {"of": "body", "space": "m-v2", "metric": "cosine", "dimensions": 384, "index": "v"}},
        True,
    ),
    "embedding x- key": ({"embedding": {"x-note": 1}}, True),
    "embedding not an object": ({"embedding": "body"}, False),
    "unknown embedding key": ({"embedding": {"model": "m"}}, False),
    "of itself": ({"embedding": {"of": "p"}}, False),
    "of nothing": ({"embedding": {"of": "bdy"}}, False),
    "of empty": ({"embedding": {"of": ""}}, False),
    "unknown metric": ({"embedding": {"metric": "dot"}}, False),
    "no dimensions": ({"embedding": {"dimensions": 0}}, False),
    "dimensions boolean": ({"embedding": {"dimensions": True}}, False),
}


def _doc(version: str, mapping: dict[str, Any]) -> dict[str, Any]:
    return {
        "csiVersion": version,
        "conceptualModel": {
            "entities": [{"name": "Place", "properties": [{"name": "p"}, {"name": "body"}]}],
            "relationships": [],
        },
        "arangoPhysicalMapping": {
            "entities": {
                "Place": {
                    "style": "COLLECTION",
                    "collectionName": "places",
                    "properties": {"p": copy.deepcopy(mapping), "body": {"field": "body"}},
                }
            },
            "relationships": {},
        },
        "provenance": {"producer": "test", "direction": "reverse", "source": {"kind": "arangodb"}},
    }


def _analysis(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "conceptualSchema": {
            "entities": [{"name": "Place", "properties": [{"name": n} for n in props]}],
            "relationships": [],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {"Place": {"style": "COLLECTION", "collectionName": "places", "properties": props}},
            "relationships": {},
        },
        "metadata": {},
    }


def _props(csi: dict[str, Any]) -> dict[str, Any]:
    return csi["arangoPhysicalMapping"]["entities"]["Place"]["properties"]


@pytest.mark.parametrize("name", CASES)
def test_validate_csi_and_to_csi_agree_on_every_mapping(name: str) -> None:
    mapping, ok = CASES[name]
    assert (validate_csi(_doc("1.3", mapping)) == []) is ok
    analysis = _analysis({"p": copy.deepcopy(mapping), "body": {"field": "body"}})
    if ok:
        csi = to_csi(analysis)
        assert csi["csiVersion"] == CSI_VERSION_SEARCH == "1.3"
        assert validate_csi(csi) == []
    else:
        with pytest.raises(SchemaAnalyzerError, match=r"Place\.p") as err:
            to_csi(analysis)
        assert err.value.code == "INVALID_REQUEST"


@pytest.mark.parametrize("version", ["1", "1.1", "1.2"])
@pytest.mark.parametrize("name", ["geojson", "embedding empty"])
def test_an_earlier_version_must_not_carry_either_key(version: str, name: str) -> None:
    assert validate_csi(_doc(version, CASES[name][0]))


def test_1_3_includes_path_and_multi_valued() -> None:
    assert validate_csi(_doc("1.3", {"path": ["a", "tags"], "multiValued": True})) == []


def test_a_document_that_uses_neither_key_keeps_its_version() -> None:
    assert to_csi(_analysis({"p": {"field": "p"}}))["csiVersion"] == "1"
    assert to_csi(_analysis({"p": {"path": ["a", "p"]}}))["csiVersion"] == "1.1"
    assert to_csi(_analysis({"p": {"field": "p", "multiValued": True}}))["csiVersion"] == "1.2"


def test_owl_naming_follows_of_and_adds_no_field_to_a_pair() -> None:
    analysis = _analysis(
        {
            "body_text": {"field": "body_text"},
            "body_vec": {"embedding": {"of": "body_text"}},
            "geo_pos": {"geometry": PAIR},
        }
    )
    before = copy.deepcopy(analysis)
    csi = to_csi(analysis)
    assert _props(csi) == {
        "bodyText": {"field": "body_text"},
        "bodyVec": {"field": "body_vec", "embedding": {"of": "bodyText"}},
        "geoPos": {"geometry": PAIR},
    }
    assert validate_csi(csi) == []
    assert analysis == before  # the caller's analysis is not touched


def test_both_keys_round_trip() -> None:
    csi = to_csi(_analysis({"body": {}, "vec": {"embedding": {"of": "body"}}, "pos": {"geometry": PAIR}}))
    again = to_csi(from_csi(csi))
    assert again["csiVersion"] == "1.3"
    assert _props(again) == _props(csi)


def test_a_pair_is_located_by_its_two_fields() -> None:
    spec = {"properties": {"pos": {"geometry": PAIR}, "loc": {"field": "loc", "geometry": {"encoding": "geojson"}}}}
    assert property_locations(spec) == {"pos": ("latLonPair", (("lat",), ("lon",))), "loc": ("field", "loc")}


def test_a_renamed_pair_keeps_its_mapping_id() -> None:
    uri = "https://example.com/csi"
    old = to_csi(_analysis({"pos": {"geometry": PAIR}}), publisher_uri=uri)
    nested = {"encoding": "latLonPair", "fields": [["lat"], ["lon"]]}  # the same place, spelled per level
    new = to_csi(_analysis({"position": {"geometry": nested}}), publisher_uri=uri, previous=old)
    ids = [d["arangoPhysicalMapping"]["entities"]["Place"]["propertyIds"] for d in (old, new)]
    assert ids[1]["position"] == ids[0]["pos"]


def test_malformed_pair_fields_are_refused_not_crashed_on_with_a_previous() -> None:
    uri = "https://example.com/csi"
    old = to_csi(_analysis({"pos": {"geometry": PAIR}}), publisher_uri=uri)
    bad = _analysis({"pos": {"geometry": {"encoding": "latLonPair", "fields": [{}, {}]}}})
    with pytest.raises(SchemaAnalyzerError):
        to_csi(bad, publisher_uri=uri, previous=old)


def test_an_llm_written_key_is_set_aside() -> None:
    data = _analysis({"p": {"field": "p", "geometry": "point", "embedding": {"of": "zzz"}}, "body": {"field": "body"}})
    _set_aside_llm_search_keys(data)
    props = data["physicalMapping"]["entities"]["Place"]["properties"]
    assert props == {
        "p": {"field": "p", "x-geometry": "point", "x-embedding": {"of": "zzz"}},
        "body": {"field": "body"},
    }
    csi = to_csi(data)
    assert csi["csiVersion"] == "1"
    assert validate_csi(csi) == []


def test_an_llm_mapping_is_corrected_in_a_whole_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    """The model guesses the geometry, and gets the index flag wrong; neither reaches a reader."""
    db = NestedFakeDB({"places": [{"_key": str(i), "loc": [i, 1]} for i in range(3)]})
    index = {"type": "geo", "name": "g", "fields": ["loc"], "geo_json": False}
    monkeypatch.setattr(type(db.collections()["places"]), "indexes", lambda self: [index])
    written = {
        "style": "COLLECTION",
        "collectionName": "places",
        "indexes": [{"type": "geo", "name": "g", "fields": ["loc"], "geoJson": True}],
        "properties": {"loc": {"field": "loc", "geometry": {"encoding": "lonLatArray"}}},
    }
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: _Provider({"Place": written}))
    result = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m").analyze_physical_schema(
        db, use_cache=False
    )
    assert result.metadata.used_baseline is False, "the LLM answer was not used"
    place = result.physical_mapping["entities"]["Place"]
    assert place["indexes"][0]["geoJson"] is False
    assert "geometry" not in place["properties"]["loc"]
    assert place["properties"]["loc"]["x-geometry"] == {"encoding": "lonLatArray"}
    assert to_csi(result)["csiVersion"] != "1.3"


def test_both_keys_are_reachable_through_run_tool() -> None:
    analysis = _analysis({"body": {"field": "body"}, "vec": {"field": "vec", "embedding": {"of": "body"}}})
    analysis["metadata"] = {
        "confidence": 1.0,
        "timestamp": "2026-01-01T00:00:00Z",
        "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
        "detectedPatterns": [],
    }
    resp = run_tool({"contractVersion": "1", "operation": "csi", "input": {"analysis": analysis}})
    assert resp["ok"] is True, resp
    assert validate_response_v1(resp) == []
    assert resp["result"]["csi"]["csiVersion"] == "1.3"
