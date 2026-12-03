"""Quality grounding and reconciliation read a mapping's collection names the same way."""

from __future__ import annotations

from schema_analyzer.quality import compute_grounding_metrics
from schema_analyzer.reconcile import collections_referenced_by_mapping, snapshot_collection_names
from schema_analyzer.utils import mapping_collection_names


def test_relationship_mapped_by_collection_name_is_grounded_like_reconcile_reads_it() -> None:
    pm = {"entities": {}, "relationships": {"R": {"collectionName": "ghost"}}}
    g = compute_grounding_metrics({}, pm, {"collections": []})
    assert collections_referenced_by_mapping(pm) == {"ghost"}
    assert g["mappedCollectionCount"] == 1
    assert g["ungroundedCollections"] == ["ghost"]
    assert g["mappingGroundingRatio"] == 0.0


def test_relationship_collection_name_found_in_snapshot_counts_as_grounded() -> None:
    pm = {"entities": {}, "relationships": {"R": {"collectionName": "r"}}}
    g = compute_grounding_metrics({}, pm, {"collections": [{"name": "r", "type": "edge"}]})
    assert (g["groundedCollectionCount"], g["mappingGroundingRatio"]) == (1, 1.0)


def test_edge_collection_name_wins_over_collection_name() -> None:
    pm = {"relationships": {"R": {"edgeCollectionName": "edges", "collectionName": "old"}}}
    assert mapping_collection_names(pm) == ["edges"]
    assert collections_referenced_by_mapping(pm) == {"edges"}


def test_shared_collection_counts_once_per_mapping_entry() -> None:
    pm = {
        "entities": {
            "Person": {"style": "LABEL", "collectionName": "nodes"},
            "Movie": {"style": "LABEL", "collectionName": "nodes"},
        },
        "relationships": {"ACTED_IN": {"edgeCollectionName": "edges"}},
    }
    assert mapping_collection_names(pm) == ["nodes", "nodes", "edges"]
    assert collections_referenced_by_mapping(pm) == {"nodes", "edges"}
    g = compute_grounding_metrics({}, pm, {"collections": [{"name": "nodes"}]})
    assert (g["mappedCollectionCount"], g["groundedCollectionCount"]) == (3, 2)
    assert g["ungroundedCollections"] == ["edges"]


def test_empty_or_non_string_names_reference_no_collection() -> None:
    pm = {
        "entities": {"A": {"collectionName": ""}, "B": {"collectionName": 7}, "C": "not-a-dict"},
        "relationships": {"R": {"edgeCollectionName": ""}, "S": {"edgeCollectionName": None}},
    }
    assert mapping_collection_names(pm) == []
    g = compute_grounding_metrics({}, pm, {"collections": []})
    assert (g["mappedCollectionCount"], g["ungroundedCollections"], g["mappingGroundingRatio"]) == (0, [], None)


def test_malformed_mappings_give_no_names() -> None:
    for pm in (None, [], {}, {"entities": None, "relationships": 42}, {"entities": [], "relationships": "x"}):
        assert mapping_collection_names(pm) == []


def test_snapshot_names_skip_empty_and_malformed_entries() -> None:
    snap = {"collections": [{"name": "users"}, {"name": ""}, {"name": 3}, "junk", {"type": "edge"}]}
    assert snapshot_collection_names(snap) == {"users"}
    assert snapshot_collection_names({"collections": None}) == set()


def test_abstract_and_unnamed_entities_are_not_unmapped() -> None:
    conceptual = {
        "entities": [
            {"name": "Thing", "abstract": True},
            {"name": "User"},
            {"name": ""},
            {"abstract": True},
            "junk",
        ]
    }
    g = compute_grounding_metrics(conceptual, {"entities": {}}, {"collections": []})
    assert g["unmappedEntities"] == ["User"]
