"""``entity_strategy="collection"`` is deterministic even with an LLM configured (PRD §3.4).

Two gaps behind REQ-018:

* With an LLM provider configured the model wrote the mapping and the strategy was
  ignored, so a shared collection could still be split into one entity per type value.
* The analysis cache key held only the schema fingerprint (and the model, on the LLM
  path), so a cached ``auto`` analysis was served for a ``collection`` request, and a
  cached plain one for a request asking for foreign keys or a taxonomy.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.redaction import RedactionOptions
from schema_analyzer.utils import analysis_cache_storage_key

from .test_nested_fields import NestedFakeDB

THINGS = [{"_key": f"p{i}", "type": "Person", "name": f"p{i}"} for i in range(6)] + [
    {"_key": f"c{i}", "type": "Company", "name": f"c{i}"} for i in range(4)
]


def _db() -> NestedFakeDB:
    return NestedFakeDB({"things": THINGS})


class _SplittingProvider:
    """Answers the way a model would for a shared collection: one entity per type value."""

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int):
        self.calls += 1
        entities = {
            name: {"style": "LABEL", "collectionName": "things", "typeField": "type", "typeValue": name}
            for name in ("Person", "Company")
        }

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


@pytest.fixture
def provider(monkeypatch) -> _SplittingProvider:
    p = _SplittingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: p)
    return p


def _llm_analyzer(**kwargs) -> AgenticSchemaAnalyzer:
    return AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m", **kwargs)


def _styles(result) -> dict[str, str]:
    return {name: m["style"] for name, m in result.physical_mapping["entities"].items()}


# ── The strategy holds with an LLM configured ─────────────────────────────────


def test_collection_strategy_does_not_ask_the_llm(provider):
    result = _llm_analyzer().analyze_physical_schema(_db(), use_cache=False, entity_strategy="collection")
    assert provider.calls == 0
    assert list(_styles(result).values()) == ["COLLECTION"]
    assert result.metadata.used_baseline is True
    assert any("'collection' is deterministic" in w for w in result.metadata.warnings)


def test_collection_strategy_does_not_ask_the_llm_async(provider):
    result = asyncio.run(
        _llm_analyzer().analyze_physical_schema_async(_db(), use_cache=False, entity_strategy="collection")
    )
    assert provider.calls == 0
    assert list(_styles(result).values()) == ["COLLECTION"]


def test_auto_strategy_still_asks_the_llm(provider):
    result = _llm_analyzer().analyze_physical_schema(_db(), use_cache=False)
    assert provider.calls == 1
    assert _styles(result) == {"Person": "LABEL", "Company": "LABEL"}


def test_without_an_llm_the_warning_is_unchanged():
    result = AgenticSchemaAnalyzer().analyze_physical_schema(_db(), use_cache=False, entity_strategy="collection")
    assert result.metadata.warnings == ["LLM provider not configured; returning deterministic baseline inference"]


# ── The cache key carries the options ─────────────────────────────────────────


def test_a_cached_auto_analysis_is_not_served_for_collection(tmp_path: Path):
    cache = FilesystemCache(tmp_path)
    auto = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(_db())
    assert set(_styles(auto).values()) == {"LABEL"}

    collection = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(_db(), entity_strategy="collection")
    assert collection.metadata.cache_hit is False
    assert list(_styles(collection).values()) == ["COLLECTION"]

    again = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(_db(), entity_strategy="collection")
    assert again.metadata.cache_hit is True
    assert list(_styles(again).values()) == ["COLLECTION"]


def test_a_cached_plain_analysis_is_not_served_when_enrichment_is_asked(tmp_path: Path):
    cache = FilesystemCache(tmp_path)
    AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(_db())
    enriched = AgenticSchemaAnalyzer(cache=cache, detect_foreign_keys=True).analyze_physical_schema(_db())
    assert enriched.metadata.cache_hit is False
    assert enriched.metadata.foreign_key_status is not None


def test_default_options_keep_the_key_they_had():
    analyzer = AgenticSchemaAnalyzer()
    assert analyzer._options_cache_segment("auto") is None
    assert analysis_cache_storage_key("fp", llm_cache_segment=None, options_segment=None) == "fp"
    with_llm = analysis_cache_storage_key("fp", llm_cache_segment="seg")
    assert analysis_cache_storage_key("fp", llm_cache_segment="seg", options_segment=None) == with_llm


def _screen(collection: str, field: str, values: list[str]) -> bool:
    return False


@pytest.mark.parametrize(
    ("strategy", "options"),
    [
        ("collection", {}),
        ("labels", {}),
        ("auto", {"detect_foreign_keys": True}),
        ("auto", {"sample_fk_overlap": True}),
        ("auto", {"declared_references": {"references": [{"fromCollection": "a"}]}}),
        ("auto", {"discover_taxonomy": True}),
        ("auto", {"measure_key_containment": True}),
        ("auto", {"gold_reference": {"entities": ["Person"]}}),
        ("auto", {"domain_context": "finance"}),
        ("auto", {"redaction": RedactionOptions(mask_field_names=True)}),
        ("auto", {"redaction": RedactionOptions(screen_field_values=_screen)}),
    ],
)
def test_each_result_changing_option_changes_the_key(strategy, options):
    segment = AgenticSchemaAnalyzer(**options)._options_cache_segment(strategy)
    assert segment is not None
    for llm in (None, "seg"):
        plain = analysis_cache_storage_key("fp", llm_cache_segment=llm)
        assert analysis_cache_storage_key("fp", llm_cache_segment=llm, options_segment=segment) != plain


def test_inactive_redaction_does_not_change_the_key():
    assert AgenticSchemaAnalyzer(redaction=RedactionOptions())._options_cache_segment("auto") is None
