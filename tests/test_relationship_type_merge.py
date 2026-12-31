"""Relationship rows sharing a type are merged before the analysis is returned (issue #53).

A CSI document carries one conceptual relationship per type, and the physical mapping is
keyed by type, so rows sharing a type describe the same edges. An LLM may still write one
row per endpoint pair of a generic edge type. The analyzer merges them: an endpoint the
rows disagree on becomes ``UNRESOLVED_ENDPOINT`` (``Any``), as the baseline writes a type
spanning several entity types, and a warning lists the pairs. ``to_csi`` itself stays
strict for analyses that never went through the analyzer.
"""

from __future__ import annotations

import copy
import itertools
import json
from pathlib import Path

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import (
    AgenticSchemaAnalyzer,
    _merge_repeated_relationship_types,
    _schema_json,
)
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.csi import _relationship_uniqueness_issues, to_csi, validate_csi
from schema_analyzer.defaults import UNRESOLVED_ENDPOINT
from schema_analyzer.errors import SchemaAnalyzerError

_CITES = {"style": "GENERIC_WITH_TYPE", "edgeCollectionName": "links", "typeField": "relation", "typeValue": "cites"}


def _rel(frm: str, to: str, rel_type: str = "CITES", **extra) -> dict:
    return {"type": rel_type, "fromEntity": frm, "toEntity": to, **extra}


def _data(rels: list) -> dict:
    return {
        "conceptualSchema": {
            "entities": [{"name": "Paper"}, {"name": "Dataset"}, {"name": "Person"}],
            "relationships": rels,
            "properties": [],
        },
        "physicalMapping": {
            "entities": {
                "Paper": {"style": "COLLECTION", "collectionName": "papers"},
                "Dataset": {"style": "COLLECTION", "collectionName": "datasets"},
                "Person": {"style": "COLLECTION", "collectionName": "people"},
            },
            "relationships": {"CITES": dict(_CITES)},
        },
        "metadata": {},
    }


def _merged(rels: list) -> tuple[list, list]:
    data = _data(rels)
    _merge_repeated_relationship_types(data)
    return data["conceptualSchema"]["relationships"], data["metadata"].get("warnings", [])


# ── merging ─────────────────────────────────────────────────────────


def test_identical_endpoints_collapse_without_a_warning():
    rels, warnings = _merged([_rel("Paper", "Paper"), _rel("Paper", "Paper", properties=[{"name": "year"}])])
    assert rels == [_rel("Paper", "Paper", properties=[{"name": "year"}])]
    assert warnings == []


def test_exact_duplicates_collapse():
    rels, warnings = _merged([_rel("Paper", "Dataset"), _rel("Paper", "Dataset")])
    assert rels == [_rel("Paper", "Dataset")]
    assert warnings == []


def test_differing_to_entity_becomes_any():
    rels, warnings = _merged([_rel("Paper", "Paper"), _rel("Paper", "Dataset")])
    assert rels == [_rel("Paper", UNRESOLVED_ENDPOINT)]
    assert warnings == [
        "relationship 'CITES': merged 2 rows (Paper→Dataset, Paper→Paper) into Paper→Any; "
        "toEntity generalized to 'Any'. Its physical mapping (edges and typeValue) is unchanged"
    ]


def test_differing_from_entity_becomes_any():
    rels, warnings = _merged([_rel("Paper", "Dataset"), _rel("Person", "Dataset")])
    assert rels == [_rel(UNRESOLVED_ENDPOINT, "Dataset")]
    assert "fromEntity generalized" in warnings[0] and "toEntity" not in warnings[0]


def test_both_endpoints_differing_become_any():
    rels, warnings = _merged([_rel("Paper", "Dataset"), _rel("Person", "Paper")])
    assert rels == [_rel(UNRESOLVED_ENDPOINT, UNRESOLVED_ENDPOINT)]
    assert "fromEntity and toEntity generalized" in warnings[0]


def test_identical_property_definitions_merge_by_name():
    year = {"name": "year", "type": "integer"}
    rels, _ = _merged(
        [
            _rel("Paper", "Paper", properties=[year, {"name": "page"}]),
            _rel("Paper", "Dataset", properties=[dict(year), {"name": "doi"}]),
        ]
    )
    assert rels[0]["properties"] == [{"name": "doi"}, {"name": "page"}, year]


def test_incompatible_property_definitions_are_refused():
    data = _data(
        [
            _rel("Paper", "Paper", properties=[{"name": "year", "type": "integer"}]),
            _rel("Paper", "Dataset", properties=[{"name": "year", "type": "string"}]),
        ]
    )
    before = copy.deepcopy(data)
    with pytest.raises(SchemaAnalyzerError, match="'CITES'.*property 'year'") as err:
        _merge_repeated_relationship_types(data)
    assert err.value.code == "VALIDATION_ERROR"
    assert data == before


def test_other_keys_that_disagree_are_refused_and_ones_that_agree_are_kept():
    rels, _ = _merged([_rel("Paper", "Paper", source="llm"), _rel("Paper", "Dataset", source="llm")])
    assert rels[0]["source"] == "llm"
    with pytest.raises(SchemaAnalyzerError, match="different 'description'") as err:
        _merged([_rel("Paper", "Paper", description="x"), _rel("Paper", "Dataset", description="y")])
    assert err.value.code == "VALIDATION_ERROR"


# A key one row omits is unstated there, not a competing value: the only value given is
# kept, as properties one row omits are kept. Rows that state different values still refuse.


def test_a_description_every_row_agrees_on_is_kept():
    rels, _ = _merged([_rel("Paper", "Paper", description="cites"), _rel("Paper", "Dataset", description="cites")])
    assert rels[0]["description"] == "cites"


def test_descriptions_that_differ_are_refused():
    data = _data([_rel("Paper", "Paper", description="cites"), _rel("Paper", "Dataset", description="uses")])
    before = copy.deepcopy(data)
    with pytest.raises(SchemaAnalyzerError, match="different 'description'") as err:
        _merge_repeated_relationship_types(data)
    assert err.value.code == "VALIDATION_ERROR"
    assert data == before


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize(
    ("key", "value"),
    [("description", "cites"), ("reference", {"fromCollection": "papers", "fromFields": ["cited_id"]})],
)
def test_a_key_only_one_row_states_is_kept(key, value, first):
    rows = [_rel("Paper", "Paper"), _rel("Paper", "Dataset")]
    rows[0 if first else 1][key] = value
    rels, _ = _merged(rows)
    assert len(rels) == 1
    assert rels[0][key] == value


def test_properties_only_one_row_states_are_kept_and_others_merge_by_name():
    rels, _ = _merged(
        [
            _rel("Paper", "Paper", properties=[{"name": "year"}]),
            _rel("Paper", "Dataset"),
            _rel("Paper", "Person", properties=[{"name": "year"}, {"name": "role"}]),
        ]
    )
    assert rels[0]["properties"] == [{"name": "role"}, {"name": "year"}]


def test_different_types_stay_separate_and_in_place():
    rels, warnings = _merged(
        [_rel("Paper", "Paper"), _rel("Person", "Paper", "WROTE"), _rel("Paper", "Dataset"), _rel("A", "B", "X")]
    )
    assert rels == [_rel("Paper", UNRESOLVED_ENDPOINT), _rel("Person", "Paper", "WROTE"), _rel("A", "B", "X")]
    assert len(warnings) == 1


@pytest.mark.parametrize("entry", ["CITES", None, 3, ["CITES"]])
def test_malformed_entries_are_left_for_validation(entry):
    rels, _ = _merged([entry, _rel("Paper", "Paper"), entry])
    assert rels == [entry, _rel("Paper", "Paper"), entry]


@pytest.mark.parametrize(
    "malformed",
    [
        {"type": "CITES", "toEntity": "Dataset"},
        {"type": "CITES", "fromEntity": None, "toEntity": "Dataset"},
        _rel("Paper", "Dataset", properties={"year": {}}),
        _rel("Paper", "Dataset", properties=["year"]),
        _rel("Paper", "Dataset", properties=[{"type": "string"}]),
    ],
)
def test_rows_with_malformed_endpoints_or_properties_are_left_for_validation(malformed):
    rows = [_rel("Paper", "Paper"), malformed]
    rels, warnings = _merged(copy.deepcopy(rows))
    assert rels == rows and warnings == []


@pytest.mark.parametrize("rel_type", [None, "", 3, ["CITES"]])
def test_non_string_or_empty_types_are_not_grouped(rel_type):
    rows = [
        {"type": rel_type, "fromEntity": "A", "toEntity": "B"},
        {"type": rel_type, "fromEntity": "C", "toEntity": "D"},
    ]
    rels, warnings = _merged(copy.deepcopy(rows))
    assert rels == rows and warnings == []


def test_row_order_does_not_change_the_result():
    rows = [
        _rel("Paper", "Paper", properties=[{"name": "year"}]),
        _rel("Paper", "Dataset", properties=[{"name": "doi"}]),
        _rel("Person", "Paper"),
    ]
    results = {json.dumps(_merged(list(p)), sort_keys=True) for p in itertools.permutations(rows)}
    assert len(results) == 1


def test_merging_is_idempotent_and_one_row_per_type_is_untouched():
    data = _data([_rel("Paper", "Paper"), _rel("Paper", "Dataset")])
    _merge_repeated_relationship_types(data)
    once = copy.deepcopy(data)
    _merge_repeated_relationship_types(data)
    assert data == once
    assert len(data["metadata"]["warnings"]) == 1

    unique = _data([_rel("Paper", "Paper", properties=[{"name": "z"}, {"name": "a"}]), _rel("A", "B", "X")])
    before = copy.deepcopy(unique)
    _merge_repeated_relationship_types(unique)
    assert unique == before  # property order kept, no metadata.warnings added


# ── _schema_json, to_csi and validate_csi ───────────────────────────


def test_schema_json_merges_and_keeps_the_physical_mapping():
    data = _data([_rel("Paper", "Paper"), _rel("Paper", "Dataset")])
    conceptual, physical = _schema_json(data)
    assert conceptual["relationships"] == [_rel("Paper", UNRESOLVED_ENDPOINT)]
    assert physical["relationships"]["CITES"] == _CITES
    assert "merged 2 rows" in data["metadata"]["warnings"][0]


def test_a_merged_analysis_exports_and_a_raw_one_is_refused():
    raw = _data([_rel("Paper", "Paper"), _rel("Paper", "Dataset")])
    with pytest.raises(SchemaAnalyzerError) as err:
        to_csi(copy.deepcopy(raw))
    assert err.value.code == "INVALID_REQUEST"

    conceptual, physical = _schema_json(raw)
    csi = to_csi({"conceptualSchema": conceptual, "physicalMapping": physical, "metadata": {}})
    assert validate_csi(csi) == []
    assert [(r["type"], r["toEntity"]) for r in csi["conceptualModel"]["relationships"]] == [("cites", "Any")]
    assert csi["arangoPhysicalMapping"]["relationships"]["cites"]["typeValue"] == "cites"
    assert _relationship_uniqueness_issues(csi) == []


# ── through the analyzer and its cache ──────────────────────────────


class _Col:
    def __init__(self, col_type: int) -> None:
        self._type = col_type

    def properties(self):
        return {"type": self._type}

    def count(self):
        return 0

    def indexes(self):
        return []


class _DB:
    def collections(self):
        return {"papers": _Col(2), "datasets": _Col(2), "links": _Col(3)}

    def graphs(self):
        return []


class _Provider:
    def __init__(self, payload: dict) -> None:
        self.text, self.calls = json.dumps(payload), 0

    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int):
        self.calls += 1

        class R:
            text = self.text

        return R()


def _llm_answer(rels: list) -> dict:
    data = _data(rels)
    data["conceptualSchema"]["entities"] = [{"name": "Paper"}, {"name": "Dataset"}]
    del data["physicalMapping"]["entities"]["Person"]
    data["metadata"] = {
        "confidence": 0.8,
        "timestamp": "2026-01-01T00:00:00Z",
        "analyzedCollectionCounts": {"documentCollections": 2, "edgeCollections": 1},
        "detectedPatterns": [],
    }
    return data


def test_an_llm_answer_repeating_a_type_is_merged_cached_and_exported(monkeypatch, tmp_path: Path):
    provider = _Provider(_llm_answer([_rel("Paper", "Paper"), _rel("Paper", "Dataset")]))
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    cache = FilesystemCache(tmp_path)

    def analyze():
        return AgenticSchemaAnalyzer(
            llm_provider="openai", api_key="k", model="m", cache=cache
        ).analyze_physical_schema(_DB(), sample_limit_per_collection=0)

    first = analyze()
    assert first.metadata.used_baseline is False
    cites = [r for r in first.conceptual_schema["relationships"] if r["type"] == "CITES"]
    assert [(r["fromEntity"], r["toEntity"]) for r in cites] == [("Paper", UNRESOLVED_ENDPOINT)]
    assert first.physical_mapping["relationships"]["CITES"]["typeValue"] == "cites"
    # _finish_llm_analysis merged; _schema_json's second pass adds no second warning.
    merges = [w for w in first.metadata.warnings if "merged 2 rows" in w]
    assert len(merges) == 1
    warning = merges[0]
    assert "Paper→Dataset, Paper→Paper" in warning

    again = analyze()
    assert again.metadata.cache_hit is True and provider.calls == 1
    assert warning in again.metadata.warnings
    assert again.conceptual_schema["relationships"] == first.conceptual_schema["relationships"]

    csi = to_csi(again)
    assert validate_csi(csi) == []


def test_an_llm_answer_that_cannot_be_merged_falls_back_to_the_baseline(monkeypatch, tmp_path: Path):
    rels = [
        _rel("Paper", "Paper", properties=[{"name": "year", "type": "integer"}]),
        _rel("Paper", "Dataset", properties=[{"name": "year", "type": "string"}]),
    ]
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: _Provider(_llm_answer(rels)))
    res = AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", cache=FilesystemCache(tmp_path)
    ).analyze_physical_schema(_DB(), sample_limit_per_collection=0)
    assert res.metadata.used_baseline is True
    # The refusal is reported in the result's diagnostics, not only logged (the fallback
    # path lists every workflow error as a warning and again as an error).
    assert any("relationship 'CITES'" in w and "property 'year'" in w for w in res.metadata.warnings)
    assert "LLM workflow failed; returning deterministic baseline inference" in res.metadata.warnings
    assert list(tmp_path.glob("*.json")) == []


# ── analyses carried from an earlier release: the cache and analyze_incremental ──


def _plant_cached_rows(tmp_path: Path, rels: list) -> None:
    (entry,) = tmp_path.glob("*.json")
    cached = json.loads(entry.read_text("utf-8"))
    cached["conceptual_schema"]["relationships"] = rels
    entry.write_text(json.dumps(cached), "utf-8")


def _cached_analyzer(monkeypatch, tmp_path: Path) -> tuple[_Provider, object]:
    provider = _Provider(_llm_answer([_rel("Paper", "Paper")]))
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    cache = FilesystemCache(tmp_path)

    def analyze():
        return AgenticSchemaAnalyzer(
            llm_provider="openai", api_key="k", model="m", cache=cache
        ).analyze_physical_schema(_DB(), sample_limit_per_collection=0)

    analyze()
    return provider, analyze


def test_a_cached_analysis_repeating_a_type_is_merged_when_reused(monkeypatch, tmp_path: Path):
    provider, analyze = _cached_analyzer(monkeypatch, tmp_path)
    _plant_cached_rows(tmp_path, [_rel("Paper", "Paper"), _rel("Paper", "Dataset")])
    for _ in range(2):  # each reuse merges once; the entry itself is not rewritten
        res = analyze()
        assert res.metadata.cache_hit is True and provider.calls == 1
        cites = [r for r in res.conceptual_schema["relationships"] if r["type"] == "CITES"]
        assert [(r["fromEntity"], r["toEntity"]) for r in cites] == [("Paper", UNRESOLVED_ENDPOINT)]
        assert len([w for w in res.metadata.warnings if "merged 2 rows" in w]) == 1
        assert validate_csi(to_csi(res)) == []


def test_a_cached_analysis_that_cannot_be_merged_is_ignored(monkeypatch, tmp_path: Path):
    provider, analyze = _cached_analyzer(monkeypatch, tmp_path)
    _plant_cached_rows(tmp_path, [_rel("Paper", "Paper", source="a"), _rel("Paper", "Dataset", source="b")])
    res = analyze()
    assert res.metadata.cache_hit is False and provider.calls == 2


class _CountedCol(_Col):
    def __init__(self, col_type: int, count: int) -> None:
        super().__init__(col_type)
        self._count = count

    def count(self):
        return self._count


class _FingerprintDB:
    def __init__(self) -> None:
        self.name = "db"
        self.cols = {"papers": _CountedCol(2, 3), "links": _CountedCol(3, 2)}

    def collections(self):
        return [{"name": n, "type": c._type} for n, c in self.cols.items()]

    def collection(self, name):
        return self.cols[name]


def _prior_with(db: _FingerprintDB, rels: list):
    prior = AgenticSchemaAnalyzer().analyze_physical_schema(db, use_cache=False)
    return prior.model_copy(update={"conceptual_schema": {**prior.conceptual_schema, "relationships": rels}})


@pytest.mark.parametrize("stats_changed", [False, True])
def test_an_incremental_prior_repeating_a_type_is_merged(stats_changed):
    db = _FingerprintDB()
    prior = _prior_with(db, [_rel("Paper", "Paper"), _rel("Paper", "Dataset")])
    before = copy.deepcopy(prior.model_dump())
    if stats_changed:
        db.cols["papers"]._count = 50
    res = AgenticSchemaAnalyzer().analyze_incremental(db, prior=prior, use_cache=False)
    assert res.metadata.incremental_refresh == ("stats_only" if stats_changed else "unchanged")
    rels = res.conceptual_schema["relationships"]
    assert [(r["type"], r["fromEntity"], r["toEntity"]) for r in rels] == [("CITES", "Paper", UNRESOLVED_ENDPOINT)]
    assert len([w for w in res.metadata.warnings if "merged 2 rows" in w]) == 1
    assert prior.model_dump() == before  # the prior is never mutated

    again = AgenticSchemaAnalyzer().analyze_incremental(db, prior=res, use_cache=False)
    assert again.metadata.warnings == res.metadata.warnings  # no second warning


def test_an_incremental_prior_that_cannot_be_merged_is_reanalyzed():
    db = _FingerprintDB()
    prior = _prior_with(db, [_rel("Paper", "Paper", source="a"), _rel("Paper", "Dataset", source="b")])
    res = AgenticSchemaAnalyzer().analyze_incremental(db, prior=prior, use_cache=False)
    assert res.metadata.incremental_refresh is None  # a full analysis
    assert _relationship_uniqueness_issues({"conceptualModel": res.conceptual_schema}) == []


def test_refresh_statistics_refuses_a_prior_that_cannot_be_merged():
    from schema_analyzer.incremental import refresh_statistics

    db = _FingerprintDB()
    prior = _prior_with(db, [_rel("Paper", "Paper", source="a"), _rel("Paper", "Dataset", source="b")])
    before = copy.deepcopy(prior.model_dump())
    with pytest.raises(SchemaAnalyzerError, match="different 'source'") as err:
        refresh_statistics(db, prior)
    assert err.value.code == "VALIDATION_ERROR"
    assert prior.model_dump() == before


def test_a_prior_with_conflicting_relationship_properties_is_refused_then_reanalyzed():
    from schema_analyzer.incremental import refresh_statistics

    db = _FingerprintDB()
    prior = _prior_with(
        db,
        [
            _rel("Paper", "Paper", properties=[{"name": "year", "type": "integer"}]),
            _rel("Paper", "Dataset", properties=[{"name": "year", "type": "string"}]),
        ],
    )
    before = copy.deepcopy(prior.model_dump())
    with pytest.raises(SchemaAnalyzerError, match="'CITES'.*property 'year'") as err:
        refresh_statistics(db, prior)
    assert err.value.code == "VALIDATION_ERROR"
    assert prior.model_dump() == before

    for stats_changed in (False, True):
        if stats_changed:
            db.cols["papers"]._count = 50
        res = AgenticSchemaAnalyzer().analyze_incremental(db, prior=prior, use_cache=False)
        assert res.metadata.incremental_refresh is None  # a fresh full analysis, not a carried prior
        assert not any(r.get("type") == "CITES" for r in res.conceptual_schema["relationships"])
        assert _relationship_uniqueness_issues({"conceptualModel": res.conceptual_schema}) == []
        assert prior.model_dump() == before
