"""A collection's validation rule and computed values state data values, which must not
reach the LLM when values are masked (PRD §4.3)."""

from __future__ import annotations

import copy
import json

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.redaction import RedactionOptions, redact_snapshot_for_egress

MASK = RedactionOptions(mask_field_values=True)


def _snapshot(rule, **properties):
    return {
        "collections": [
            {
                "name": "orders",
                "type": "document",
                "properties": {
                    "name": "orders",
                    "schema": {"rule": rule, "level": "strict", "type": "json", "message": "SECRET"},
                    **properties,
                },
                "sample_field_value_counts": {"status": [{"value": "active", "count": 3}]},
            }
        ]
    }


def _masked_rule(rule, options=MASK):
    out = redact_snapshot_for_egress(_snapshot(rule), options)
    return out["collections"][0]["properties"]["schema"]["rule"]


@pytest.mark.parametrize(
    "stated",
    [
        {"enum": ["SECRET"]},
        {"const": "SECRET"},
        {"const": {"nested": "SECRET"}},
        {"default": "SECRET"},
        {"examples": ["SECRET"]},
        {"pattern": "^SECRET$"},
        {"description": "always SECRET"},
        {"title": "SECRET"},
        {"$comment": "SECRET"},
        {"x-unknown": {"deep": ["SECRET"]}},
        {"name": "SECRET"},
        {"enum": "SECRET"},
        {"properties": "SECRET"},
    ],
    ids=lambda s: f"{next(iter(s))}-{type(next(iter(s.values()))).__name__}",
)
@pytest.mark.parametrize(
    "wrap",
    [
        lambda s: s,
        lambda s: {"properties": {"f": s}},
        lambda s: {"patternProperties": {"^f": s}},
        lambda s: {"items": s},
        lambda s: {"items": [s]},
        lambda s: {"anyOf": [{"type": "string"}, s]},
        lambda s: {"if": s, "then": s, "else": s, "not": s},
        lambda s: {"additionalProperties": s},
        lambda s: {"dependencies": {"f": s}},
        lambda s: {"definitions": {"D": s}, "properties": {"f": {"$ref": "#/definitions/D"}}},
    ],
    ids=["root", "property", "pattern", "items", "tuple", "anyOf", "if", "additional", "dependencies", "ref"],
)
def test_no_stated_value_survives(stated, wrap):
    out = redact_snapshot_for_egress(_snapshot(wrap(stated)), MASK)
    assert "SECRET" not in json.dumps(out)


def test_numeric_limits_are_values_and_sizes_are_not():
    rule = {"properties": {"salary": {"type": "integer", "minimum": 41000, "maximum": 98000}, "code": {"maxLength": 8}}}
    masked = _masked_rule(rule)["properties"]
    assert masked["salary"] == {"type": "integer", "minimum": "<redacted>", "maximum": "<redacted>"}
    assert masked["code"] == {"maxLength": 8}


def test_the_structure_the_model_reads_is_kept():
    rule = {
        "type": "object",
        "required": ["status"],
        "additionalProperties": False,
        "dependencies": {"status": ["since"]},
        # Fields may be called what a keyword is called.
        "properties": {
            "enum": {"type": "string", "format": "date"},
            "default": {"type": ["string", "null"]},
            "tags": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
        },
        "patternProperties": {"^x_": {"type": "string"}},
        "definitions": {"D": {"type": "string"}},
        "allOf": [{"anyOf": [{"$ref": "#/definitions/D"}]}, {"oneOf": [{"not": {"type": "null"}}]}],
        "if": {"required": ["a"]},
        "then": {"required": ["b"]},
        "else": {"required": ["c"]},
    }
    assert _masked_rule(rule) == rule


def test_enum_values_share_the_tokens_of_the_value_counts():
    snapshot = _snapshot({"properties": {"status": {"enum": ["active", "banned", 7, None]}}})
    entry = redact_snapshot_for_egress(snapshot, MASK)["collections"][0]
    enum = entry["properties"]["schema"]["rule"]["properties"]["status"]["enum"]
    assert enum[0] == entry["sample_field_value_counts"]["status"][0]["value"]
    assert enum[3] is None  # says the field may be empty; not a data value
    assert len(set(enum)) == 4 and all(v.startswith("<redacted>:") for v in enum[:3])


def test_the_message_and_computed_value_expressions_are_withheld():
    computed = [{"name": "tier", "expression": "RETURN 'SECRET'", "overwrite": True, "computeOn": ["insert"]}]
    props = redact_snapshot_for_egress(_snapshot({}, computedValues=computed), MASK)["collections"][0]["properties"]
    assert props["schema"] == {"rule": {}, "level": "strict", "type": "json", "message": "<redacted>"}
    assert props["computedValues"] == [{**computed[0], "expression": "<redacted>"}]


@pytest.mark.parametrize("properties", [None, {}, {"schema": None, "computedValues": None}, {"error": "denied"}])
def test_a_collection_without_a_rule_is_unchanged(properties):
    snapshot = {"collections": [{"name": "c", "properties": properties}]}
    assert redact_snapshot_for_egress(snapshot, MASK) == snapshot


def test_the_local_snapshot_keeps_its_rule():
    snapshot = _snapshot({"enum": ["SECRET"]})
    before = copy.deepcopy(snapshot)
    redact_snapshot_for_egress(snapshot, MASK)
    assert snapshot == before


def test_a_screened_field_withholds_its_collections_rule_only():
    snapshot = _snapshot(
        {"properties": {"status": {"$ref": "#/definitions/S"}}, "definitions": {"S": {"enum": ["x9"]}}}
    )
    snapshot["collections"].append({**copy.deepcopy(snapshot["collections"][0]), "name": "public"})
    screen = RedactionOptions(screen_field_values=lambda collection, field, values: collection == "orders")
    orders, public = redact_snapshot_for_egress(snapshot, screen)["collections"]
    assert orders["properties"]["schema"]["rule"]["definitions"]["S"]["enum"] == ["<redacted>"]
    assert orders["properties"]["schema"]["message"] == "<redacted>"
    assert public["properties"] == snapshot["collections"][1]["properties"]


@pytest.mark.parametrize("options", [None, RedactionOptions(strip_samples=True)])
def test_the_rule_is_sent_when_values_are_not_masked(options):
    rule = {"properties": {"status": {"enum": ["active"]}}}
    assert _masked_rule(rule, options) == rule


def test_the_prompt_does_not_state_the_values(monkeypatch):
    prompts = []

    class Provider:
        def generate(self, *, model, system, prompt, timeout_ms):
            prompts.append(prompt)
            raise RuntimeError("the prompt is all this test needs")

    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: Provider())
    snapshot = _snapshot({"properties": {"status": {"enum": ["SECRET"]}}})
    analyzer = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m", redaction=MASK)
    with pytest.raises(RuntimeError, match="all this test needs"):
        analyzer.analyze_physical_schema(object(), use_cache=False, _snapshot=snapshot)
    assert prompts and all("SECRET" not in p and '"status"' in p for p in prompts)
