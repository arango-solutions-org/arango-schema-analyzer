from __future__ import annotations

from schema_analyzer.conceptual import ConceptualSchema


def test_empty():
    cs = ConceptualSchema.empty()
    assert cs.entities == []
    assert cs.relationships == []
    assert cs.properties == []


def test_from_json_roundtrip():
    data = {
        "entities": [{"name": "A", "labels": ["A"], "properties": []}],
        "relationships": [{"type": "R", "fromEntity": "A", "toEntity": "A"}],
        "properties": [{"name": "p"}],
    }
    cs = ConceptualSchema.from_json(data)
    out = cs.to_json()
    assert out["entities"] == data["entities"]
    assert out["relationships"] == data["relationships"]
    assert out["properties"] == data["properties"]


def test_from_json_handles_bad_types():
    cs = ConceptualSchema.from_json({"entities": "not-a-list", "relationships": 42})
    assert cs.entities == []
    assert cs.relationships == []
