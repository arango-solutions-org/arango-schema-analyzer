"""
Tests for issue #5: post-LLM reconciliation of missing snapshot collections.

Two layers:

* Unit tests for :mod:`schema_analyzer.reconcile` against synthetic data /
  snapshot inputs.
* End-to-end tests through :class:`AgenticSchemaAnalyzer` with a stubbed
  LLM provider that returns a deliberately incomplete physical mapping
  (acceptance criterion #6).
"""

from __future__ import annotations

import json

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.enrichment import _apply_reconciliation
from schema_analyzer.reconcile import (
    collections_referenced_by_mapping,
    reconcile_physical_mapping,
    strip_unknown_collection_names,
)

# ── collections_referenced_by_mapping ────────────────────────────────────


def test_collections_referenced_by_mapping_covers_entities_and_relationships() -> None:
    pm = {
        "entities": {
            "User": {"style": "COLLECTION", "collectionName": "users"},
            "Admin": {"style": "LABEL", "collectionName": "users", "typeField": "kind", "typeValue": "admin"},
        },
        "relationships": {
            "FOLLOWS": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "follows"},
            "LIKES": {"style": "DEDICATED_COLLECTION", "collectionName": "likes"},
        },
    }
    assert collections_referenced_by_mapping(pm) == {"users", "follows", "likes"}


def test_collections_referenced_by_mapping_handles_empty_and_garbage() -> None:
    assert collections_referenced_by_mapping({}) == set()
    assert collections_referenced_by_mapping({"entities": None, "relationships": 42}) == set()
    assert (
        collections_referenced_by_mapping(
            {"entities": {"X": "not a dict"}, "relationships": {"Y": {"noCollectionKey": True}}}
        )
        == set()
    )


# ── reconcile_physical_mapping (unit) ─────────────────────────────────────


def _minimal_snapshot(*collections: dict) -> dict:
    return {"collections": list(collections), "graphs": []}


def _doc_col(name: str, *, inferred_entity_type: str | None = None) -> dict:
    entry: dict = {
        "name": name,
        "type": "document",
        "count": 10,
        "candidate_type_fields": [],
        "sample_field_value_counts": {},
        "observed_fields": {"fields": []},
    }
    if inferred_entity_type is not None:
        entry["inferred_entity_type"] = inferred_entity_type
    return entry


def _edge_col(name: str, *, inferred_relationship_type: str | None = None) -> dict:
    entry: dict = {
        "name": name,
        "type": "edge",
        "count": 5,
        "candidate_type_fields": [],
        "sample_field_value_counts": {},
        "observed_fields": {"fields": []},
        "edge_endpoints": {"from_collections": [], "to_collections": []},
    }
    if inferred_relationship_type is not None:
        entry["inferred_relationship_type"] = inferred_relationship_type
    return entry


def test_reconcile_returns_none_when_mapping_already_complete() -> None:
    snapshot = _minimal_snapshot(_doc_col("users"))
    data = {
        "conceptualSchema": {"entities": [{"name": "User"}], "relationships": []},
        "physicalMapping": {
            "entities": {"User": {"style": "COLLECTION", "collectionName": "users"}},
            "relationships": {},
        },
    }
    assert reconcile_physical_mapping(data, snapshot) is None
    # data must not be mutated
    assert "reconciliation" not in data.get("metadata", {})


def test_reconcile_backfills_missing_entity_collections() -> None:
    snapshot = _minimal_snapshot(
        _doc_col("users"),
        _doc_col("audit_log"),
        _doc_col("session_cache"),
    )
    data = {
        "conceptualSchema": {
            "entities": [{"name": "User", "labels": ["User"], "properties": []}],
            "relationships": [],
        },
        "physicalMapping": {
            "entities": {"User": {"style": "COLLECTION", "collectionName": "users"}},
            "relationships": {},
        },
    }

    summary = reconcile_physical_mapping(data, snapshot)

    assert summary is not None
    assert summary["strategy"] == "baseline_per_missing_collection"
    assert summary["snapshot_collections"] == 3
    assert summary["llm_covered_collections"] == 1
    assert summary["backfilled_collections"] == ["audit_log", "session_cache"]

    # Physical mapping now references all three collections.
    covered = collections_referenced_by_mapping(data["physicalMapping"])
    assert covered == {"users", "audit_log", "session_cache"}

    # Conceptual schema got backfilled entities too.
    entity_names = {e["name"] for e in data["conceptualSchema"]["entities"]}
    assert "User" in entity_names
    assert len(entity_names) >= 3  # at minimum one baseline entity per backfilled collection


def test_reconcile_backfills_missing_edge_collection() -> None:
    snapshot = _minimal_snapshot(
        _doc_col("users"),
        _doc_col("posts"),
        _edge_col("authored", inferred_relationship_type="AUTHORED"),
    )
    data = {
        "conceptualSchema": {
            "entities": [{"name": "User"}, {"name": "Post"}],
            "relationships": [],
        },
        "physicalMapping": {
            "entities": {
                "User": {"style": "COLLECTION", "collectionName": "users"},
                "Post": {"style": "COLLECTION", "collectionName": "posts"},
            },
            "relationships": {},
        },
    }

    summary = reconcile_physical_mapping(data, snapshot)

    assert summary is not None
    assert summary["backfilled_collections"] == ["authored"]
    rels = data["physicalMapping"]["relationships"]
    assert "AUTHORED" in rels
    assert rels["AUTHORED"]["style"] == "DEDICATED_COLLECTION"
    assert rels["AUTHORED"]["edgeCollectionName"] == "authored"


def test_reconcile_is_idempotent_on_second_call() -> None:
    snapshot = _minimal_snapshot(_doc_col("a"), _doc_col("b"))
    data = {
        "conceptualSchema": {"entities": [], "relationships": []},
        "physicalMapping": {"entities": {}, "relationships": {}},
    }
    first = reconcile_physical_mapping(data, snapshot)
    assert first is not None
    assert set(first["backfilled_collections"]) == {"a", "b"}

    second = reconcile_physical_mapping(data, snapshot)
    assert second is None


# ── analyzer end-to-end (acceptance criterion #6) ────────────────────────


class _FakeProvider:
    def __init__(self, text: str) -> None:
        self._text = text

    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int):
        class _R:
            def __init__(self, t: str) -> None:
                self.text = t

        return _R(self._text)


class _FakeCollection:
    def __init__(self, col_type: int) -> None:
        self._type = col_type

    def properties(self) -> dict:
        return {"type": self._type}

    def count(self) -> int:
        return 0

    def indexes(self) -> list:
        return []


class _FakeDBWithTenCollections:
    """Mimics a DB with 10 non-system document collections."""

    def __init__(self) -> None:
        self._cols = {f"col_{i:02d}": _FakeCollection(2) for i in range(10)}

    def collections(self) -> dict:
        return self._cols

    def graphs(self) -> list:
        return []


def _llm_payload_with_seven_of_ten() -> str:
    """LLM-style response emitting only 7 of 10 collections."""
    payload = {
        "conceptualSchema": {
            "entities": [{"name": f"Col{i:02d}", "labels": [f"Col{i:02d}"], "properties": []} for i in range(7)],
            "relationships": [],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {
                f"Col{i:02d}": {
                    "style": "COLLECTION",
                    "collectionName": f"col_{i:02d}",
                }
                for i in range(7)
            },
            "relationships": {},
        },
        "metadata": {
            "confidence": 0.85,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": 10, "edgeCollections": 0},
            "detectedPatterns": [],
        },
    }
    return json.dumps(payload)


def test_analyzer_reconciles_when_llm_omits_collections(monkeypatch) -> None:
    import schema_analyzer.analyzer as analyzer_mod

    def _fake_create_provider(name, *, api_key):
        return _FakeProvider(_llm_payload_with_seven_of_ten())

    monkeypatch.setattr(analyzer_mod, "create_provider", _fake_create_provider)

    analyzer = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m")
    res = analyzer.analyze_physical_schema(_FakeDBWithTenCollections(), sample_limit_per_collection=0, use_cache=False)

    pm = res.physical_mapping
    covered = collections_referenced_by_mapping(pm)
    assert covered == {f"col_{i:02d}" for i in range(10)}

    reconciliation = res.metadata.reconciliation
    assert reconciliation is not None
    assert reconciliation["snapshot_collections"] == 10
    assert reconciliation["llm_covered_collections"] == 7
    assert reconciliation["backfilled_collections"] == [
        "col_07",
        "col_08",
        "col_09",
    ]
    assert reconciliation["strategy"] == "baseline_per_missing_collection"

    # Warning must surface the backfill for tool-contract consumers.
    assert any("backfilled" in w for w in res.metadata.warnings)


def test_analyzer_omits_reconciliation_when_llm_coverage_is_complete(monkeypatch) -> None:
    import schema_analyzer.analyzer as analyzer_mod

    class _FakeDBTwo:
        def collections(self) -> dict:
            return {"users": _FakeCollection(2), "follows": _FakeCollection(3)}

        def graphs(self) -> list:
            return []

    complete_payload = {
        "conceptualSchema": {
            "entities": [{"name": "User", "labels": ["User"], "properties": []}],
            "relationships": [{"type": "FOLLOWS", "fromEntity": "User", "toEntity": "User", "properties": []}],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {"User": {"style": "COLLECTION", "collectionName": "users"}},
            "relationships": {"FOLLOWS": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "follows"}},
        },
        "metadata": {
            "confidence": 0.9,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 1},
            "detectedPatterns": [],
        },
    }

    def _fake_create_provider(name, *, api_key):
        return _FakeProvider(json.dumps(complete_payload))

    monkeypatch.setattr(analyzer_mod, "create_provider", _fake_create_provider)

    analyzer = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m")
    res = analyzer.analyze_physical_schema(_FakeDBTwo(), sample_limit_per_collection=0, use_cache=False)

    assert res.metadata.reconciliation is None
    assert not any("backfilled" in w for w in res.metadata.warnings)


def test_baseline_only_path_does_not_attach_reconciliation(monkeypatch) -> None:
    """When the LLM workflow fails, the baseline-fallback path is already
    complete by construction and must not carry a reconciliation summary."""
    import schema_analyzer.analyzer as analyzer_mod

    def _fake_create_provider(name, *, api_key):
        return _FakeProvider("not valid json at all")

    monkeypatch.setattr(analyzer_mod, "create_provider", _fake_create_provider)

    analyzer = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m")
    res = analyzer.analyze_physical_schema(_FakeDBWithTenCollections(), sample_limit_per_collection=0, use_cache=False)

    assert res.metadata.reconciliation is None
    assert res.metadata.used_baseline is True


def test_no_llm_provider_path_does_not_attach_reconciliation() -> None:
    analyzer = AgenticSchemaAnalyzer()  # no provider
    res = analyzer.analyze_physical_schema(_FakeDBWithTenCollections(), sample_limit_per_collection=0, use_cache=False)

    assert res.metadata.reconciliation is None
    assert res.metadata.used_baseline is True


# ── name clashes, unplaced entries, endpoints, strategy ──────────────────


def _mapping(entities: dict, relationships: dict | None = None) -> dict:
    return {
        "conceptualSchema": {
            "entities": [{"name": n} for n in entities],
            "relationships": [{"type": t, "fromEntity": "X", "toEntity": "X"} for t in relationships or {}],
        },
        "physicalMapping": {"entities": dict(entities), "relationships": dict(relationships or {})},
    }


def test_an_entity_name_clash_is_backfilled_under_a_qualified_name() -> None:
    snapshot = _minimal_snapshot(_doc_col("staff"), _doc_col("users", inferred_entity_type="User"), _doc_col("logs"))
    data = _mapping({"User": {"style": "COLLECTION", "collectionName": "staff"}})
    warnings: list[str] = []
    _apply_reconciliation(data, snapshot, warnings)

    summary = data["metadata"]["reconciliation"]
    assert summary["backfilled_collections"] == ["logs", "users"]
    entities = data["physicalMapping"]["entities"]
    assert entities["User"]["collectionName"] == "staff"
    assert entities["User_VIA_USERS"]["collectionName"] == "users"
    conceptual = {e["name"]: e for e in data["conceptualSchema"]["entities"]}
    assert set(conceptual) == set(entities)
    assert conceptual["User_VIA_USERS"]["labels"] == ["User_VIA_USERS"]


def test_a_backfilled_relationship_points_at_the_qualified_entity() -> None:
    edge = _edge_col("follows")
    edge["edge_endpoints"] = {"from_collections": ["users"], "to_collections": ["staff"]}
    snapshot = _minimal_snapshot(_doc_col("staff"), _doc_col("users", inferred_entity_type="User"), edge)
    data = _mapping({"User": {"style": "COLLECTION", "collectionName": "staff"}})
    reconcile_physical_mapping(data, snapshot)
    (rel,) = data["conceptualSchema"]["relationships"]
    assert (rel["fromEntity"], rel["toEntity"]) == ("User_VIA_USERS", "User")


def test_a_backfilled_name_is_free_in_the_conceptual_schema_too() -> None:
    snapshot = _minimal_snapshot(_doc_col("staff"), _doc_col("users", inferred_entity_type="User"))
    data = _mapping({"User": {"style": "COLLECTION", "collectionName": "staff"}})
    data["conceptualSchema"]["entities"].append({"name": "User_VIA_USERS", "properties": []})
    reconcile_physical_mapping(data, snapshot)
    assert data["physicalMapping"]["entities"]["User_VIA_USERS_2"]["collectionName"] == "users"


def test_an_entry_whose_collection_was_stripped_is_filled_in() -> None:
    snapshot = _minimal_snapshot(_doc_col("users", inferred_entity_type="User"))
    data = _mapping({"User": {"style": "COLLECTION", "collectionName": "no_such_collection"}})
    strip_unknown_collection_names(data, snapshot)
    summary = reconcile_physical_mapping(data, snapshot)
    assert summary is not None and summary["backfilled_collections"] == ["users"]
    assert data["physicalMapping"]["entities"]["User"]["collectionName"] == "users"
    assert [e["name"] for e in data["conceptualSchema"]["entities"]] == ["User"]


def test_a_union_entry_is_not_taken_for_one_missing_its_collection() -> None:
    snapshot = _minimal_snapshot(_doc_col("users", inferred_entity_type="User"))
    union = {"style": "UNION", "members": ["Admin", "Guest"]}
    data = _mapping({"User": union})
    summary = reconcile_physical_mapping(data, snapshot)
    assert summary is not None and summary["backfilled_collections"] == ["users"]
    entities = data["physicalMapping"]["entities"]
    assert entities["User"] == union
    assert entities["User_VIA_USERS"]["collectionName"] == "users"


def test_a_relationship_type_clash_is_backfilled_under_a_qualified_type() -> None:
    snapshot = _minimal_snapshot(_edge_col("rates"), _edge_col("likes", inferred_relationship_type="LIKES"))
    data = _mapping({}, {"LIKES": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "rates"}})
    summary = reconcile_physical_mapping(data, snapshot)
    assert summary is not None and summary["backfilled_collections"] == ["likes"]
    rels = data["physicalMapping"]["relationships"]
    assert {t: r["edgeCollectionName"] for t, r in rels.items()} == {"LIKES": "rates", "LIKES_VIA_LIKES": "likes"}
    assert [r["type"] for r in data["conceptualSchema"]["relationships"]] == ["LIKES", "LIKES_VIA_LIKES"]


def test_a_backfilled_relationship_points_at_the_models_entity_names() -> None:
    edge = _edge_col("follows")
    edge["edge_endpoints"] = {"from_collections": ["users"], "to_collections": ["pages"]}
    snapshot = _minimal_snapshot(_doc_col("users"), _doc_col("pages"), edge)
    data = _mapping({"Person": {"style": "COLLECTION", "collectionName": "users"}})  # pages is backfilled too
    reconcile_physical_mapping(data, snapshot)
    (rel,) = data["conceptualSchema"]["relationships"]
    names = {e["name"] for e in data["conceptualSchema"]["entities"]}
    assert rel["fromEntity"] == "Person"
    assert {rel["fromEntity"], rel["toEntity"]} <= names


def test_an_endpoint_the_model_split_differently_is_left_unresolved() -> None:
    edge = _edge_col("follows")
    edge["edge_endpoints"] = {"from_collections": ["users"], "to_collections": ["users"]}
    label = {"style": "LABEL", "collectionName": "users", "typeField": "kind"}
    data = _mapping({"Admin": {**label, "typeValue": "admin"}, "Guest": {**label, "typeValue": "guest"}})
    reconcile_physical_mapping(data, _minimal_snapshot(_doc_col("users"), edge))
    (rel,) = data["conceptualSchema"]["relationships"]
    assert (rel["fromEntity"], rel["toEntity"]) == ("Any", "Any")


def test_an_endpoint_in_a_collection_the_model_left_whole_is_that_entity() -> None:
    users = _doc_col("users")
    users["candidate_type_fields"] = ["type"]
    users["sample_field_value_counts"] = {"type": [{"value": "Admin", "count": 4}, {"value": "Guest", "count": 6}]}
    edge = _edge_col("follows")
    edge["candidate_type_fields"] = ["relation"]
    edge["sample_field_value_counts"] = {"relation": [{"value": "FOLLOWS", "count": 5}, {"value": "MUTES", "count": 2}]}
    ends = {"from_entity_types": ["Admin"], "to_entity_types": ["Guest"]}
    edge["edge_endpoints"] = {"entity_types_by_relation": {"FOLLOWS": ends, "MUTES": ends}}
    data = _mapping({"Person": {"style": "COLLECTION", "collectionName": "users"}})
    reconcile_physical_mapping(data, _minimal_snapshot(users, edge))
    rels = data["conceptualSchema"]["relationships"]
    assert {(r["type"], r["fromEntity"], r["toEntity"]) for r in rels} == {
        ("FOLLOWS", "Person", "Person"),
        ("MUTES", "Person", "Person"),
    }


@pytest.mark.parametrize(("strategy", "style"), [("auto", "LABEL"), ("labels", "LABELS")])
def test_a_backfill_follows_the_entity_strategy(monkeypatch, strategy: str, style: str) -> None:
    import schema_analyzer.analyzer as analyzer_mod

    nodes = _doc_col("nodes")
    nodes["candidate_type_fields"] = ["labels"]
    nodes["sample_field_value_counts"] = {"labels": [{"value": "Device", "count": 6}, {"value": "Port", "count": 4}]}
    nodes["label_cooccurrence"] = {"labels": {"Device": {"Managed": 3}}}
    snapshot = _minimal_snapshot(*(_doc_col(f"col_{i:02d}") for i in range(7)), nodes)
    provider = _FakeProvider(_llm_payload_with_seven_of_ten())
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    res = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m").analyze_physical_schema(
        _FakeDBWithTenCollections(), use_cache=False, entity_strategy=strategy, _snapshot=snapshot
    )
    assert res.metadata.reconciliation["backfilled_collections"] == ["nodes"]
    entities = res.physical_mapping["entities"]
    assert {n: entities[n]["style"] for n in ("Device", "Port")} == {"Device": style, "Port": style}
