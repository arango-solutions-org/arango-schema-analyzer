"""Observed allowed values, against a real ArangoDB (PRD §3.2, issue #93).

The unit tests run a Python imitation of the query. This runs the real AQL: the
two-step ``COLLECT … INTO`` that drops an attribute over the limit, the per-type split,
a list's elements standing for the list, and system attributes left unread.
"""

from __future__ import annotations

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.csi import to_csi, validate_csi

from ..conftest import env

pytestmark = pytest.mark.integration


def test_allowed_values_are_read_from_the_stored_values(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_allowed_values")
    things = db.create_collection("things")
    statuses = ["ACTIVE"] * 6 + ["SUSPENDED"] * 2 + ["CLOSED"] * 4
    things.insert_many(
        [
            {
                "type": "Person",
                "status": s,
                "name": f"person {i}",
                "tags": ["vip", "new"] if i % 3 == 0 else ["new"],
                "level": i % 3,
            }
            for i, s in enumerate(statuses)
        ]
    )
    things.insert_many([{"type": "Company", "status": "OPEN"} for _ in range(3)])

    analyzer = AgenticSchemaAnalyzer(llm_provider=None)
    result = analyzer.analyze_physical_schema(db, use_cache=False, allowed_value_limit=5)
    person = next(e for e in result.conceptual_schema["entities"] if e["name"] == "Person")
    props = {p["name"]: p for p in person["properties"]}
    assert props["status"]["allowedValues"] == {
        "values": [
            {"value": "ACTIVE", "count": 6},
            {"value": "CLOSED", "count": 4},
            {"value": "SUSPENDED", "count": 2},
        ],
        "complete": True,
    }
    assert props["tags"]["allowedValues"]["values"] == [{"value": "new", "count": 12}, {"value": "vip", "count": 4}]
    for name in ("name", "level"):
        assert "allowedValues" not in props[name], name

    company = next(e for e in result.conceptual_schema["entities"] if e["name"] == "Company")
    assert company["properties"][0]["allowedValues"]["values"] == [{"value": "OPEN", "count": 3}]

    # Over the limit, the database returns nothing for the attribute.
    narrow = analyzer.analyze_physical_schema(db, use_cache=False, allowed_value_limit=2)
    person = next(e for e in narrow.conceptual_schema["entities"] if e["name"] == "Person")
    assert "allowedValues" not in next(p for p in person["properties"] if p["name"] == "status")

    doc = to_csi(result)
    assert validate_csi(doc) == []
