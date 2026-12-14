"""Duplication fraction for denormalized edge fields (PRD §6.2, REQ-082).

VCI detection names edge fields that share a name with an endpoint vertex's field, from
the snapshot alone. ``measureDenormalization`` (opt-in) measures how many sampled edges
actually hold the vertex's value. The AQL itself is exercised against a live database in
``tests/integration/test_vci_duplication_live.py``.
"""

from __future__ import annotations

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.tool_contract_v1 import validate_request_v1
from schema_analyzer.vci import detect_vci, measure_denormalization

from .test_vci import SNAPSHOT, _data


class _StubDB:
    """Answers every probe with the next canned row; records the bind variables."""

    def __init__(self, rows: list) -> None:
        self._rows = list(rows)
        self.calls: list[dict] = []
        self.aql = self

    def execute(self, query: str, bind_vars: dict | None = None):
        self.calls.append(dict(bind_vars or {}))
        row = self._rows.pop(0)
        if isinstance(row, Exception):
            raise row
        return iter([row])


def _detected() -> dict:
    data = _data()
    detect_vci(data, SNAPSHOT)
    return data


def _entry(data: dict) -> dict:
    (entry,) = data["physicalMapping"]["relationships"]["FRIEND"]["vci"]["denormalization"]["duplicatedFields"]
    return entry


def test_each_side_of_each_source_collection_is_measured():
    data = _detected()
    db = _StubDB([{"sampled": 50, "matched": 48}, {"sampled": 40, "matched": 0}])
    status = measure_denormalization(db, data, SNAPSHOT)

    assert [(c["field"], c["vertices"], c["side"]) for c in db.calls] == [
        ("tier", "users", "_from"),
        ("tier", "users", "_to"),
    ]
    assert db.calls[0]["@edges"] == "follows"
    assert _entry(data)["duplication"] == [
        {
            "sourceCollection": "users",
            "endpoint": "_from",
            "sampledEdges": 50,
            "matchingEdges": 48,
            "duplicationFraction": 0.96,
        },
        {
            "sourceCollection": "users",
            "endpoint": "_to",
            "sampledEdges": 40,
            "matchingEdges": 0,
            "duplicationFraction": 0.0,
        },
    ]
    assert status == {"status": "ok", "probes": 2, "maxProbes": 64, "sampleSize": 100}


def test_no_sampled_edge_means_no_fraction():
    data = _detected()
    measure_denormalization(_StubDB([{"sampled": 0, "matched": None}] * 2), data, SNAPSHOT)
    first = _entry(data)["duplication"][0]
    assert first["sampledEdges"] == 0
    assert "duplicationFraction" not in first


def test_an_exhausted_budget_is_reported_not_hidden():
    data = _detected()
    status = measure_denormalization(_StubDB([{"sampled": 10, "matched": 10}]), data, SNAPSHOT, max_probes=1)
    assert len(_entry(data)["duplication"]) == 1
    assert status["status"] == "degraded"
    assert status["unmeasured"] == 1


def test_a_failed_probe_degrades_without_failing():
    data = _detected()
    status = measure_denormalization(_StubDB([RuntimeError("boom"), {"sampled": 5, "matched": 5}]), data, SNAPSHOT)
    assert [d["endpoint"] for d in _entry(data)["duplication"]] == ["_to"]
    assert status["status"] == "degraded"
    assert status["failed"] == 1


def test_nothing_to_measure_returns_none():
    data = _data()  # no detect_vci, so no duplicatedFields
    db = _StubDB([])
    assert measure_denormalization(db, data, SNAPSHOT) is None
    assert db.calls == []


# ── Opt-in, reachable, keyed ────────────────────────────────────────────────────


def test_off_by_default():
    assert AgenticSchemaAnalyzer().measure_denormalization is False


def test_the_option_changes_the_cache_key():
    assert AgenticSchemaAnalyzer()._options_cache_segment("auto") is None
    assert AgenticSchemaAnalyzer(measure_denormalization=True)._options_cache_segment("auto") is not None


def _request(value) -> dict:
    return {
        "contractVersion": "1",
        "operation": "analyze",
        "connection": {"url": "http://localhost:8529", "database": "d", "username": "root", "password": "x"},
        "analysisOptions": {"measureDenormalization": value},
    }


def test_the_option_is_declared_in_the_contract():
    assert validate_request_v1(_request(True)) == []


@pytest.mark.parametrize("value", ["yes", 1])
def test_the_option_is_a_boolean(value):
    assert validate_request_v1(_request(value)) != []
