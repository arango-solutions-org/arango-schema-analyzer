"""The no-LLM path, the LLM path and its baseline fallback build the same result blocks.

The two result builders used to be separate copies of a 25-field metadata block and of
the conceptual-schema normalisation, and they had drifted: only the no-LLM copy carried
``abstractClasses`` / ``subClassOfProposals`` across ``ConceptualSchema``, so the LLM path
dropped taxonomy proposals (while ``taxonomyStatus`` counted them) and its baseline
fallback dropped the secondary-label subtype proposals the baseline had made.

No database: ``analyze_physical_schema`` accepts a prepared ``_snapshot``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
import schema_analyzer.taxonomy as taxonomy_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.defaults import BASELINE_NO_LLM_CONFIDENCE
from schema_analyzer.errors import SchemaAnalyzerError

PATHS = ["no_llm", "llm", "llm_fallback"]


def _lpg_snapshot() -> dict[str, Any]:
    """One LPG collection where ``Premium`` rides on some ``Account`` nodes: a subtype proposal."""
    totals = {"Account": 30, "Order": 40}
    return {
        "version": 2,
        "collections": [
            {
                "name": "nodes",
                "type": "document",
                "count": sum(totals.values()),
                "indexes": [],
                "candidate_type_fields": ["labels"],
                "sample_field_value_counts": {"labels": [{"value": k, "count": v} for k, v in totals.items()]},
                "sample_field_distinct_counts": {"labels": len(totals)},
                "label_cooccurrence": {"labels": {"Account": {"Customer": 30, "Premium": 10}}},
                "observed_fields": {"fields": ["labels", "name"]},
            }
        ],
        "graphs": [],
    }


def _llm_payload() -> dict[str, Any]:
    return {
        "conceptualSchema": {
            "entities": [{"name": "Account", "labels": ["Account"], "properties": []}],
            "relationships": [],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {
                "Account": {
                    "style": "LABEL",
                    "collectionName": "nodes",
                    "typeField": "labels",
                    "typeValue": "Account",
                }
            },
            "relationships": {},
        },
        "metadata": {
            "confidence": 0.9,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
            "detectedPatterns": [],
        },
    }


class _Provider:
    """Answers with ``_llm_payload()``, or fails non-transiently (no retry sleeps) when ``fail``."""

    def __init__(self, *, fail: bool) -> None:
        self.fail = fail

    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int):
        if self.fail:
            raise SchemaAnalyzerError("model rejected the request", code="PROVIDER_REJECTED")

        class R:
            text = json.dumps(_llm_payload())

        return R()


def _analyze(path: str, monkeypatch: pytest.MonkeyPatch, snapshot: dict[str, Any], **flags: Any):
    if path == "no_llm":
        analyzer = AgenticSchemaAnalyzer(**flags)
    else:
        provider = _Provider(fail=path == "llm_fallback")
        monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
        analyzer = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m", **flags)
    return analyzer.analyze_physical_schema(db=None, use_cache=False, _snapshot=snapshot)


@pytest.mark.parametrize("path", PATHS)
def test_analysis_WhenTheSnapshotPassesWriteMetadata_ShouldCarryEveryBlockOnEveryPath(path, monkeypatch):
    # metadata key the passes write -> AnalysisMetadata field it must reach
    written = {
        "statistics": "statistics",
        "statistics_status": "statistics_status",
        "shardingProfile": "sharding_profile",
        "shardingProfileStatus": "sharding_profile_status",
        "multitenancy": "multitenancy",
        "multitenancyStatus": "multitenancy_status",
        "vci": "vci",
        "nestedFields": "nested_fields",
        "rdfTopology": "rdf_topology",
        "graphRag": "graph_rag",
        "graphMembership": "graph_membership",
        "tenantScopeReport": "tenant_scope_report",
    }

    def passes(db, data, snapshot):
        md = data.setdefault("metadata", {})
        for key in written:
            md[key] = "ok" if key.endswith(("Status", "_status")) else {"from": key}

    monkeypatch.setattr(analyzer_mod, "_apply_snapshot_passes", passes)
    meta = _analyze(path, monkeypatch, _lpg_snapshot()).metadata

    for key, field in written.items():
        expected = "ok" if key.endswith(("Status", "_status")) else {"from": key}
        assert getattr(meta, field) == expected, f"{path}: {field} lost"
    assert meta.analyzed_collection_counts == {"documentCollections": 1, "edgeCollections": 0}


@pytest.mark.parametrize("path", ["no_llm", "llm_fallback"])
def test_baselineAnswer_WhenALabelRidesOnSomeNodes_ShouldKeepTheSubtypeProposal(path, monkeypatch):
    """The LLM fallback answers with the same baseline as the no-LLM path, proposals included."""
    proposals = _analyze(path, monkeypatch, _lpg_snapshot()).conceptual_schema.get("subClassOfProposals") or []
    assert [(p["subClass"], p["superClass"], p["method"]) for p in proposals] == [
        ("Premium", "Account", "secondary_label")
    ]


@pytest.mark.parametrize("path", PATHS)
def test_taxonomy_WhenDiscoveryProposesClasses_ShouldReachTheConceptualSchemaOnEveryPath(path, monkeypatch):
    """``taxonomyStatus`` counted the classes on the LLM path while the result had none."""
    found = {
        "abstractClasses": [{"conceptualClass": "Party", "members": ["Account", "Order"], "sharedProperties": []}],
        "subClassOf": [{"subClass": "Account", "superClass": "Party", "mechanism": "shared_properties"}],
    }
    monkeypatch.setattr(taxonomy_mod, "TAXONOMY_AVAILABLE", True)
    monkeypatch.setattr(taxonomy_mod, "discover", lambda data, **kwargs: found)

    result = _analyze(path, monkeypatch, _lpg_snapshot(), discover_taxonomy=True)

    assert result.metadata.taxonomy_status == {"status": "ok", "abstractClasses": 1}
    assert [c["conceptualClass"] for c in result.conceptual_schema.get("abstractClasses") or []] == ["Party"]
    pairs = {(p["subClass"], p["superClass"]) for p in result.conceptual_schema.get("subClassOfProposals") or []}
    assert ("Account", "Party") in pairs


@pytest.mark.parametrize(("probe", "status"), [({"status": "ok"}, "ok"), ({"status": "degraded"}, "degraded")])
def test_taxonomyStatus_WhenContainmentIsMeasured_ShouldCarryTheProbeAccounting(probe, status, monkeypatch):
    """A probe that ran out of budget used to read ``ok``."""

    def discover(data, *, report, **kwargs):
        report.update({**probe, "probes": 64, "maxProbes": 64, "unmeasured": 8})
        return {"abstractClasses": [], "subClassOf": []}

    monkeypatch.setattr(taxonomy_mod, "TAXONOMY_AVAILABLE", True)
    monkeypatch.setattr(taxonomy_mod, "discover", discover)
    result = _analyze("no_llm", monkeypatch, _lpg_snapshot(), discover_taxonomy=True)
    assert result.metadata.taxonomy_status == {
        "status": status,
        "abstractClasses": 0,
        "probes": 64,
        "maxProbes": 64,
        "unmeasured": 8,
    }


@pytest.mark.parametrize("path", ["no_llm", "llm_fallback"])
def test_baselineAnswer_ShouldBeMarkedForReviewWhateverTheThreshold(path, monkeypatch):
    result = _analyze(path, monkeypatch, _lpg_snapshot(), review_threshold=0.0)
    assert (result.metadata.review_required, result.metadata.used_baseline) == (True, True)
    assert {e["source"] for e in result.conceptual_schema["entities"]} == {"baseline"}


def test_noLlmAnswer_ShouldBeCachedAndNameNoModel(tmp_path):
    analyzer = AgenticSchemaAnalyzer(cache=FilesystemCache(tmp_path))
    first, second = (analyzer.analyze_physical_schema(db=None, _snapshot=_lpg_snapshot()) for _ in range(2))
    assert (first.metadata.cache_hit, second.metadata.cache_hit) == (False, True)
    assert first.metadata.model is None and first.metadata.repair_attempts == 0
    assert first.metadata.confidence == BASELINE_NO_LLM_CONFIDENCE
    assert len(first.metadata.warnings) == 1
