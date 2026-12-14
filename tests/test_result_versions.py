"""The library + contract versions are stamped on the analysis result (PRD §3.13.1).

The tool response already carries them in ``tooling``; a result saved or cached
outside the tool, or returned by the Python API, has to say what produced it too.
Every path that returns an ``AnalysisResult`` stamps the versions of the run that
returned it: a fresh run, the LLM run, a cache hit, and incremental revalidation.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
import schema_analyzer.provenance as provenance_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.incremental import coerce_prior
from schema_analyzer.provenance import library_version, producer_versions
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import CONTRACT_VERSION
from schema_analyzer.types import AnalysisResult

_OLD = "0.1.0"


class _Col:
    def __init__(self, col_type: int, count: int = 0) -> None:
        self._t = col_type
        self._c = count

    def properties(self) -> dict[str, Any]:
        return {"type": self._t}

    def count(self) -> int:
        return self._c

    def indexes(self) -> list[Any]:
        return []


class _FakeDB:
    def __init__(self) -> None:
        self.name = "db"
        self._cols = {"users": _Col(2, count=3), "follows": _Col(3, count=2)}

    def collections(self) -> list[dict[str, Any]]:
        return [{"name": n, "type": c._t} for n, c in self._cols.items()]

    def collection(self, name: str) -> _Col:
        return self._cols[name]

    def graphs(self) -> list[Any]:
        return []


def _assert_current(result: AnalysisResult) -> None:
    assert result.metadata.library_version == library_version()
    assert result.metadata.contract_version == CONTRACT_VERSION
    dumped = result.metadata.model_dump(by_alias=True)
    assert dumped["libraryVersion"] == library_version()
    assert dumped["contractVersion"] == CONTRACT_VERSION


def _pin_old_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provenance_mod, "library_version", lambda: _OLD)


def test_producer_versions_names_metadata_fields() -> None:
    versions = producer_versions()
    assert versions == {"library_version": library_version(), "contract_version": CONTRACT_VERSION}
    assert set(versions) <= set(AnalysisResult.model_fields["metadata"].annotation.model_fields)  # type: ignore[union-attr]


def test_tool_and_csi_share_the_one_library_version() -> None:
    import schema_analyzer.csi as csi_mod
    import schema_analyzer.tool as tool_mod

    assert tool_mod.library_version is library_version
    assert csi_mod.library_version is library_version


def test_no_llm_run_stamps_versions() -> None:
    _assert_current(AgenticSchemaAnalyzer().analyze_physical_schema(_FakeDB(), use_cache=False))


_PAYLOAD = {
    "conceptualSchema": {"entities": [], "relationships": [], "properties": []},
    "physicalMapping": {"entities": {}, "relationships": {}},
    "metadata": {
        "confidence": 0.8,
        "timestamp": "2026-01-01T00:00:00Z",
        "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 1},
        "detectedPatterns": [],
        # A model that echoes a version must not be believed: the library stamps its own.
        "libraryVersion": "9.9.9",
        "contractVersion": "42",
    },
}


class _Provider:
    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int) -> Any:
        class R:
            text = json.dumps(_PAYLOAD)

        return R()


def test_llm_run_stamps_versions_over_whatever_the_model_wrote(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: _Provider())
    a = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m")
    res = a.analyze_physical_schema(_FakeDB(), sample_limit_per_collection=0, use_cache=False)
    assert res.metadata.used_baseline is False
    _assert_current(res)


def test_cache_hit_names_the_run_that_returned_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache = FilesystemCache(tmp_path)
    with monkeypatch.context() as m:
        _pin_old_version(m)
        first = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(_FakeDB())
    assert first.metadata.library_version == _OLD

    (entry,) = tmp_path.glob("*.json")
    stored = json.loads(entry.read_text())
    # Per-run stamps are not frozen into the cache (the entry is a snake_case model_dump).
    assert not {"library_version", "contract_version"} & set(stored["metadata"])

    again = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(_FakeDB())
    assert again.metadata.cache_hit is True
    _assert_current(again)


def _old_prior(monkeypatch: pytest.MonkeyPatch, db: _FakeDB) -> AnalysisResult:
    with monkeypatch.context() as m:
        _pin_old_version(m)
        prior = AgenticSchemaAnalyzer().analyze_physical_schema(db, use_cache=False)
    assert prior.metadata.library_version == _OLD
    return prior


def test_incremental_unchanged_is_restamped(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    prior = _old_prior(monkeypatch, db)
    res = AgenticSchemaAnalyzer().analyze_incremental(db, prior=prior, use_cache=False)
    assert res.metadata.incremental_refresh == "unchanged"
    _assert_current(res)
    assert prior.metadata.library_version == _OLD  # the prior is not mutated


def test_incremental_stats_only_is_restamped(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    prior = _old_prior(monkeypatch, db)
    db._cols["users"]._c = 500
    res = AgenticSchemaAnalyzer().analyze_incremental(db, prior=prior, use_cache=False)
    assert res.metadata.incremental_refresh == "stats_only"
    _assert_current(res)


def test_a_result_saved_before_the_fields_existed_still_loads() -> None:
    legacy = {
        "conceptualSchema": {"entities": [], "relationships": [], "properties": []},
        "physicalMapping": {"entities": {}, "relationships": {}},
        "metadata": {
            "confidence": 0.5,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": 0, "edgeCollections": 0},
            "detectedPatterns": [],
        },
    }
    res = coerce_prior(legacy)
    assert res.metadata.library_version is None
    assert res.metadata.contract_version is None


def test_versions_reach_the_tool_response_and_match_tooling(monkeypatch: pytest.MonkeyPatch) -> None:
    import schema_analyzer.tool as tool_mod

    monkeypatch.setattr(tool_mod, "_connect_db", lambda conn: _FakeDB())
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {"url": "http://localhost:8529", "database": "x", "username": "u", "password": "p"},
            "analysisOptions": {"useCache": False},
        }
    )
    assert resp["ok"] is True, resp  # run_tool validated the response against the schema
    meta = resp["result"]["analysis"]["metadata"]
    assert meta["libraryVersion"] == resp["tooling"]["libraryVersion"] == library_version()
    assert meta["contractVersion"] == resp["tooling"]["contractVersion"] == CONTRACT_VERSION


def test_response_schema_declares_both_fields_nullable() -> None:
    from schema_analyzer.tool_contract_v1 import load_contract_schemas_v1

    props = load_contract_schemas_v1().response_schema["$defs"]["AnalysisOutput"]["properties"]["metadata"][
        "properties"
    ]
    for name in ("libraryVersion", "contractVersion"):
        assert props[name]["type"] == ["string", "null"]
