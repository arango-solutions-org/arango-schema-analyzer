"""Geo index entries carry ``geoJson`` as the database reports it (issue #45)."""

from __future__ import annotations

from typing import Any

import pytest

from schema_analyzer.baseline import _extract_indexes_for_mapping, mark_geo_index_flags


def _geo(name: str, flag: Any, fields: tuple[str, ...] = ("loc",), key: str = "geo_json") -> dict[str, Any]:
    return {"type": "geo", "name": name, "fields": list(fields), key: flag}


def _snapshot(*indexes: dict[str, Any], collection: str = "places") -> dict[str, Any]:
    return {"collections": [{"name": collection, "type": "document", "indexes": list(indexes)}]}


def _mapping(*indexes: dict[str, Any]) -> dict[str, Any]:
    return {
        "entities": {"Place": {"style": "COLLECTION", "collectionName": "places", "indexes": list(indexes)}},
        "relationships": {},
    }


def _marked(mapping: dict[str, Any], snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    mark_geo_index_flags(mapping, snapshot)
    return mapping["entities"]["Place"]["indexes"]


@pytest.mark.parametrize("key", ["geo_json", "geoJson"])
@pytest.mark.parametrize("flag", [True, False])
def test_baseline_writes_the_flag_either_way(key: str, flag: bool) -> None:
    (entry,) = _extract_indexes_for_mapping({"indexes": [_geo("g", flag, key=key)]})
    assert entry == {"type": "geo", "fields": ["loc"], "name": "g", "geoJson": flag}


def test_baseline_leaves_the_flag_out_when_not_reported_or_not_geo() -> None:
    entries = _extract_indexes_for_mapping(
        {"indexes": [{"type": "geo", "fields": ["loc"]}, {"type": "persistent", "fields": ["a"], "geo_json": True}]}
    )
    assert all("geoJson" not in e for e in entries)


def test_an_llm_mapping_gets_the_flag_by_name() -> None:
    snapshot = _snapshot(_geo("a", True), _geo("b", False))
    written = [{"type": "geo", "fields": ["loc"], "name": n} for n in ("b", "a")]
    assert [e["geoJson"] for e in _marked(_mapping(*written), snapshot)] == [False, True]


def test_an_entry_without_a_name_is_matched_by_fields() -> None:
    # Masked field names withhold index names from the LLM, so its answer has none.
    snapshot = _snapshot(_geo("a", True), _geo("b", False, fields=("lat", "lon")))
    (entry,) = _marked(_mapping({"type": "geo", "fields": ["loc"]}), snapshot)
    assert entry["geoJson"] is True


def test_a_flag_the_llm_wrote_is_replaced_or_removed() -> None:
    wrong = {"type": "geo", "fields": ["loc"], "name": "a", "geoJson": True}
    assert _marked(_mapping(dict(wrong)), _snapshot(_geo("a", False)))[0]["geoJson"] is False
    assert "geoJson" not in _marked(_mapping(dict(wrong)), _snapshot())[0]
    assert "geoJson" not in _marked(_mapping(dict(wrong)), _snapshot(_geo("a", True), collection="other"))[0]


def test_two_indexes_that_disagree_leave_the_flag_unknown() -> None:
    (entry,) = _marked(_mapping({"type": "geo", "fields": ["loc"]}), _snapshot(_geo("a", True), _geo("b", False)))
    assert "geoJson" not in entry


def test_edge_collections_are_marked_too() -> None:
    mapping = {
        "entities": {},
        "relationships": {
            "VISITED": {"edgeCollectionName": "visits", "indexes": [{"type": "geo", "fields": ["loc"], "name": "a"}]}
        },
    }
    mark_geo_index_flags(mapping, _snapshot(_geo("a", True), collection="visits"))
    assert mapping["relationships"]["VISITED"]["indexes"][0]["geoJson"] is True
