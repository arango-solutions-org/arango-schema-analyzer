"""LABEL mappings are label-faithful on every analysis path (PRD §3.3, REQ-009).

The raw discriminator value (``FIN_METRIC``) is kept in ``aliases`` when the entity's
name differs from it, so a query author who writes the label from the data resolves the
entity. Only the deterministic baseline used to add it; an LLM names entities too
(``FinMetric``), and its mappings came back with no alias.
"""

from __future__ import annotations

import json

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.baseline import add_label_alias
from schema_analyzer.exports import build_cypher_resolution_index, export_mapping

from .test_nested_fields import NestedFakeDB

NODES = [{"_key": f"m{i}", "type": "FIN_METRIC", "name": f"m{i}"} for i in range(6)] + [
    {"_key": f"o{i}", "type": "Org", "name": f"o{i}"} for i in range(4)
]


class _Provider:
    """Answers with LABEL mappings named the way a model names them."""

    def __init__(self, entities: dict[str, dict]) -> None:
        self._entities = entities

    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int):
        entities = self._entities

        class R:
            text = json.dumps(
                {
                    "conceptualSchema": {
                        "entities": [{"name": n, "labels": [n], "properties": []} for n in entities],
                        "relationships": [],
                        "properties": [],
                    },
                    "physicalMapping": {"entities": entities, "relationships": {}},
                    "metadata": {
                        "confidence": 0.9,
                        "timestamp": "2026-01-01T00:00:00Z",
                        "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
                        "detectedPatterns": [],
                    },
                }
            )

        return R()


def _label(type_value: str, **extra) -> dict:
    return {"style": "LABEL", "collectionName": "nodes", "typeField": "type", "typeValue": type_value, **extra}


def _analyze(monkeypatch, entities: dict[str, dict]) -> dict:
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: _Provider(entities))
    result = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m").analyze_physical_schema(
        NestedFakeDB({"nodes": NODES}), use_cache=False
    )
    assert result.metadata.used_baseline is False, "the LLM answer was not used"
    return {
        "conceptualSchema": result.conceptual_schema,
        "physicalMapping": result.physical_mapping,
        "metadata": {},
    }


def test_an_llm_named_label_entity_keeps_its_raw_value(monkeypatch):
    analysis = _analyze(monkeypatch, {"FinMetric": _label("FIN_METRIC"), "Org": _label("Org")})
    entities = analysis["physicalMapping"]["entities"]
    assert entities["FinMetric"]["aliases"] == ["FIN_METRIC"]
    assert "aliases" not in entities["Org"], "a name equal to its label needs no alias"


def test_the_alias_reaches_the_cypher_export_and_resolution_index(monkeypatch):
    analysis = _analyze(monkeypatch, {"FinMetric": _label("FIN_METRIC"), "Org": _label("Org")})
    exported = export_mapping(analysis, target="cypher")
    assert exported["physicalMapping"]["entities"]["FinMetric"]["aliases"] == ["FIN_METRIC"]
    index = build_cypher_resolution_index(analysis)
    assert index["entities"]["FinMetric"]["aliases"] == ["FIN_METRIC"]


def test_aliases_the_model_gave_are_kept(monkeypatch):
    analysis = _analyze(monkeypatch, {"FinMetric": _label("FIN_METRIC", aliases=["metric"]), "Org": _label("Org")})
    assert analysis["physicalMapping"]["entities"]["FinMetric"]["aliases"] == ["metric", "FIN_METRIC"]


# ── The rule itself ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "mapping", "aliases"),
    [
        ("FinMetric", {"style": "LABEL", "typeValue": "FIN_METRIC"}, ["FIN_METRIC"]),
        ("FinMetric", {"style": "LABELS", "labelValue": "FIN_METRIC"}, ["FIN_METRIC"]),
        ("Org", {"style": "LABEL", "typeValue": "Org"}, None),
        ("Things", {"style": "COLLECTION", "collectionName": "things"}, None),
        ("X", {"style": "LABEL", "typeValue": 5}, None),
        ("X", {"style": "LABEL", "typeValue": ""}, None),
        ("FinMetric", {"style": "LABEL", "typeValue": "FIN_METRIC", "aliases": ["FIN_METRIC"]}, ["FIN_METRIC"]),
        ("FinMetric", {"style": "LABEL", "typeValue": "FIN_METRIC", "aliases": "bad"}, ["FIN_METRIC"]),
    ],
)
def test_add_label_alias(name, mapping, aliases):
    add_label_alias(name, mapping)
    assert mapping.get("aliases") == aliases
