"""A text property's observed allowed values, opt-in (PRD §3.2, issue #93).

Before: nothing told a consumer that ``status`` holds only ``ACTIVE``, ``SUSPENDED`` and
``CLOSED``, so a query writer had to guess a value's spelling. The lists are real data
values, so they are off unless asked for and never part of a prompt.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.allowed_values import apply_allowed_values, qualifies, without_allowed_values
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.csi import to_csi, validate_csi
from schema_analyzer.snapshot import fingerprint_physical_schema, snapshot_physical_schema
from schema_analyzer.tool import run_tool

from .test_nested_fields import NestedFakeDB

STATUSES = ["ACTIVE", "ACTIVE", "ACTIVE", "SUSPENDED", "CLOSED", "CLOSED"]
PEOPLE = [
    {
        "_key": f"{i:02}",
        "status": status,
        "name": f"n{i}",  # every value different: not a list
        "level": i % 2,  # numbers: not text
        "tags": ["a", "b"] if i % 2 else ["a"],  # a list's elements are its values
        "note": "x" * (i + 1) if i < 5 else None,
    }
    for i, status in enumerate(STATUSES)
]


# ── The rules ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "values, kinds, limit, expected",
    [
        ({"A": 3, "B": 1}, {"string": 4}, 5, True),
        ({"A": 2}, {"string": 2, "null": 9}, 5, True),  # nulls say nothing
        ({"A": 1, "B": 1}, {"string": 2}, 5, False),  # no repetition: two names are not a list
        ({"A": 2, "B": 1}, {"string": 3}, 5, False),  # 3 values for 2 distinct: still too few
        ({"A": 3, "B": 1}, {"string": 4}, 1, False),  # more distinct values than the limit
        ({"A": 3, "B": 1}, {"string": 3, "integer": 1}, 5, False),  # not a text attribute
        ({"2020-01-01": 4}, {"date": 4}, 5, False),  # a date is not text
        ({"x": 2, "2020-01-01": 2}, {"string": 2, "date": 2}, 5, True),  # text that sometimes looks like a date
        ({}, {"string": 2}, 5, False),
    ],
)
def test_when_a_sample_supports_a_list(values, kinds, limit, expected):
    assert qualifies(values, kinds, limit) is expected


# ── Through the analysis ────────────────────────────────────────────────────


def _analyze(monkeypatch, samples: dict[str, list[dict[str, Any]]], **options: Any) -> dict[str, Any]:
    import schema_analyzer.tool as tool_mod

    db = NestedFakeDB(samples)
    monkeypatch.setattr(tool_mod, "_connect_db", lambda conn: db)
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {"url": "http://localhost:8529", "database": "x", "username": "u", "password": "p"},
            "analysisOptions": {"useCache": False, **options},
        }
    )
    assert resp["ok"] is True, resp
    resp["result"]["analysis"]["_queries"] = db.queries
    return resp["result"]["analysis"]


def _props(analysis: dict[str, Any], owner: str) -> dict[str, Any]:
    concept = next(e for e in analysis["conceptualSchema"]["entities"] if e["name"] == owner)
    return {p["name"]: p for p in concept["properties"]}


def test_off_unless_asked(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE})
    assert not any("allowedValues" in p for p in _props(analysis, "Person").values())
    assert not [q for q in analysis["_queries"] if "INTO g = {v: val, n}" in q]  # not even read


def test_a_text_property_with_a_short_list_reports_it(monkeypatch):
    props = _props(_analyze(monkeypatch, {"people": PEOPLE}, allowedValueLimit=5), "Person")
    assert props["status"]["allowedValues"] == {
        "values": [
            {"value": "ACTIVE", "count": 3},
            {"value": "CLOSED", "count": 2},
            {"value": "SUSPENDED", "count": 1},
        ],
        "complete": True,  # all six documents were read
    }
    assert props["tags"]["allowedValues"]["values"] == [{"value": "a", "count": 6}, {"value": "b", "count": 3}]
    for name in ("name", "level", "note"):
        assert "allowedValues" not in props[name], name


def test_more_distinct_values_than_the_limit_give_no_list(monkeypatch):
    props = _props(_analyze(monkeypatch, {"people": PEOPLE}, allowedValueLimit=2), "Person")
    assert "allowedValues" not in props["status"]
    assert props["tags"]["allowedValues"]["values"][0] == {"value": "a", "count": 6}


def test_a_partial_sample_is_not_complete(monkeypatch):
    props = _props(_analyze(monkeypatch, {"people": PEOPLE}, allowedValueLimit=5, propertySampleLimit=4), "Person")
    assert props["status"]["allowedValues"] == {
        "values": [{"value": "ACTIVE", "count": 3}, {"value": "SUSPENDED", "count": 1}],
        "complete": False,  # two documents were not read; other values may exist
    }


def test_lists_are_per_record_type_in_a_shared_collection(monkeypatch):
    things = [{"_key": f"p{i}", "type": "Person", "state": "ON" if i < 3 else "OFF"} for i in range(4)]
    things += [{"_key": f"c{i}", "type": "Company", "state": "OPEN"} for i in range(2)]
    analysis = _analyze(monkeypatch, {"things": things}, allowedValueLimit=5)
    assert _props(analysis, "Person")["state"]["allowedValues"] == {
        "values": [{"value": "ON", "count": 3}, {"value": "OFF", "count": 1}],
        "complete": True,
    }
    assert _props(analysis, "Company")["state"]["allowedValues"]["values"] == [{"value": "OPEN", "count": 2}]
    # Mapped whole, the collection's list is every type value's together.
    whole = _analyze(monkeypatch, {"things": things}, allowedValueLimit=5, entityStrategy="collection")
    (entity,) = whole["conceptualSchema"]["entities"]
    state = next(p for p in entity["properties"] if p["name"] == "state")
    assert state["allowedValues"]["values"] == [
        {"value": "ON", "count": 3},
        {"value": "OPEN", "count": 2},
        {"value": "OFF", "count": 1},
    ]


def test_a_type_value_read_on_its_own_gets_its_list(monkeypatch):
    # The counting pass reads the first 2 documents: Company sits past them.
    things = [{"_key": f"p{i}", "type": "Person", "state": "ON"} for i in range(4)]
    things += [{"_key": f"c{i}", "type": "Company", "state": "OPEN"} for i in range(2)]
    analysis = _analyze(monkeypatch, {"things": things}, allowedValueLimit=5, propertySampleLimit=2)
    assert _props(analysis, "Company")["state"]["allowedValues"] == {
        "values": [{"value": "OPEN", "count": 2}],
        "complete": True,
    }
    assert _props(analysis, "Person")["state"]["allowedValues"]["complete"] is False


def test_the_limit_is_part_of_the_cache_key():
    db = NestedFakeDB({"people": PEOPLE})
    off = snapshot_physical_schema(db)
    on = snapshot_physical_schema(db, allowed_value_limit=5)
    assert "allowed_value_limit" not in off
    assert on["allowed_value_limit"] == 5
    assert fingerprint_physical_schema(off) != fingerprint_physical_schema(on)
    # Out of range is off, as the contract's 1 to 1,000 allows nothing else.
    assert "allowed_value_limit" not in snapshot_physical_schema(db, allowed_value_limit=0)


def test_a_snapshot_made_without_the_option_writes_nothing():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    data = {
        "conceptualSchema": {"entities": [{"name": "Person", "properties": [{"name": "status", "type": "string"}]}]},
        "physicalMapping": {"entities": {"Person": {"style": "COLLECTION", "collectionName": "people"}}},
    }
    before = copy.deepcopy(data)
    assert apply_allowed_values(data, snapshot) == 0
    assert data == before


# ── Never sent to a model ───────────────────────────────────────────────────


class _CapturingProvider:
    def __init__(self, text: str) -> None:
        self._text = text
        self.last_prompt = ""

    def generate(self, *, model: str, system: str, prompt: str, timeout_ms: int):
        self.last_prompt = prompt

        class R:
            text = self._text

        return R()


_LLM_OUTPUT = json.dumps(
    {
        "conceptualSchema": {
            "entities": [{"name": "Person", "labels": ["Person"], "properties": [{"name": "state", "type": "text"}]}],
            "relationships": [],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {
                "Person": {
                    "style": "COLLECTION",
                    "collectionName": "people",
                    "properties": {"state": {"field": "status"}},
                }
            },
            "relationships": {},
        },
        "metadata": {
            "confidence": 0.8,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
            "detectedPatterns": [],
        },
    }
)


def test_the_llm_path_writes_the_list_but_the_model_never_sees_it(monkeypatch):
    provider = _CapturingProvider(_LLM_OUTPUT)
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    db = NestedFakeDB({"people": PEOPLE})
    result = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m").analyze_physical_schema(
        db, use_cache=False, allowed_value_limit=5
    )
    assert provider.last_prompt
    assert "SUSPENDED" not in provider.last_prompt
    assert "allowed_values" not in provider.last_prompt
    (person,) = result.conceptual_schema["entities"]
    (state,) = person["properties"]
    assert state["type"] == "string"  # the model's guess gave way to the sample
    assert [v["value"] for v in state["allowedValues"]["values"]] == ["ACTIVE", "CLOSED", "SUSPENDED"]


def test_a_snapshot_without_lists_is_passed_through_unchanged():
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    assert without_allowed_values(snapshot) is snapshot
    with_lists = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}), allowed_value_limit=5)
    stripped = without_allowed_values(with_lists)
    assert "allowed_values" in with_lists["collections"][0]["observed_fields"]  # the caller's copy is untouched
    assert "allowed_values" not in stripped["collections"][0]["observed_fields"]


def test_redact_snapshot_for_egress_always_removes_allowed_values():
    from schema_analyzer.redaction import RedactionOptions, redact_snapshot_for_egress

    plain = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}))
    assert redact_snapshot_for_egress(plain, None) is plain
    assert redact_snapshot_for_egress(plain, RedactionOptions()) is plain

    whole = snapshot_physical_schema(NestedFakeDB({"people": PEOPLE}), allowed_value_limit=5)
    for opts in (None, RedactionOptions(), RedactionOptions(mask_field_values=True, mask_field_names=True)):
        redacted = redact_snapshot_for_egress(whole, opts)
        assert "allowed_values" not in redacted["collections"][0]["observed_fields"]
        assert "SUSPENDED" not in json.dumps(redacted)
    assert "allowed_values" in whole["collections"][0]["observed_fields"]

    things = [{"_key": f"p{i}", "type": "Person", "state": "ON" if i < 3 else "OFF"} for i in range(4)]
    things += [{"_key": f"c{i}", "type": "Company", "state": "OPEN"} for i in range(2)]
    by_type = snapshot_physical_schema(NestedFakeDB({"things": things}), allowed_value_limit=5)
    for opts in (None, RedactionOptions(mask_field_values=True, mask_field_names=True)):
        redacted = redact_snapshot_for_egress(by_type, opts)
        assert "allowed_values_by_type" not in redacted["collections"][0]["observed_fields"]
        assert "OPEN" not in json.dumps(redacted)
    assert "allowed_values_by_type" in by_type["collections"][0]["observed_fields"]


def test_whole_collection_merge_is_not_complete_when_documents_were_unread(monkeypatch):
    things = [{"_key": f"p{i}", "type": "Person", "state": "ON" if i < 4 else "OFF"} for i in range(6)]
    things += [{"_key": f"c{i}", "type": "Company", "state": "OPEN"} for i in range(4)]
    # All documents typed and read -> complete is True.
    full = _analyze(monkeypatch, {"things": things}, allowedValueLimit=5, entityStrategy="collection")
    state_full = next(p for p in full["conceptualSchema"]["entities"][0]["properties"] if p["name"] == "state")
    assert state_full["allowedValues"]["complete"] is True

    # An untyped document sits outside the per-type buckets -> complete must be False.
    with_untyped = [*things, {"_key": "u0", "state": "UNSEEN"}]
    partial = _analyze(monkeypatch, {"things": with_untyped}, allowedValueLimit=5, entityStrategy="collection")
    state_partial = next(p for p in partial["conceptualSchema"]["entities"][0]["properties"] if p["name"] == "state")
    assert state_partial["allowedValues"]["complete"] is False


# ── CSI and the contract ────────────────────────────────────────────────────


def test_the_csi_carries_the_list_and_validates(monkeypatch):
    analysis = _analyze(monkeypatch, {"people": PEOPLE}, allowedValueLimit=5)
    analysis.pop("_queries")
    doc = to_csi(analysis)
    assert validate_csi(doc) == []
    (person,) = doc["conceptualModel"]["entities"]
    status = next(p for p in person["properties"] if p["name"] == "status")
    assert status["allowedValues"]["values"][0] == {"value": "ACTIVE", "count": 3}
    broken = copy.deepcopy(doc)
    del next(p for p in broken["conceptualModel"]["entities"][0]["properties"] if p["name"] == "status")[
        "allowedValues"
    ]["complete"]
    assert validate_csi(broken)


@pytest.mark.parametrize("limit", [0, 1001, "5"])
def test_the_contract_refuses_a_limit_out_of_range(limit):
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {"url": "http://localhost:8529", "database": "x", "username": "u", "password": "p"},
            "analysisOptions": {"allowedValueLimit": limit},
        }
    )
    assert resp["ok"] is False
    assert resp["error"]["code"] == "INVALID_REQUEST"
