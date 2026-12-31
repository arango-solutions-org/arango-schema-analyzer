"""Property types from the sample, against a real ArangoDB (PRD §3.2, #21, #86).

The unit tests run a Python imitation of the kinds query. This runs the real AQL:
``IS_DATESTRING`` rejecting an impossible date, ``FLOOR`` telling whole numbers from
fractions, the per-type split, and a list's elements standing for the list.
"""

from __future__ import annotations

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.csi import to_csi, validate_csi

from ..conftest import env

pytestmark = pytest.mark.integration


def test_types_are_read_from_the_stored_values(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_field_types")
    things = db.create_collection("things")
    things.insert_many(
        [
            {
                "type": "Person",
                "age": 20 + i,
                "score": 1.5 * i,
                "active": i % 2 == 0,
                "born": f"1990-01-{i + 1:02}",
                "seen": f"2024-02-03T10:{i:02}:00.250+01:00",
                "bad_date": "2020-13-45",
                "created_ms": 1_700_000_000_000 + i,
                "ids": [1, 2, 3],
                "code": i,
            }
            for i in range(12)
        ]
    )
    things.insert_many([{"type": "Company", "code": f"C-{i}"} for i in range(5)])

    result = AgenticSchemaAnalyzer(llm_provider=None).analyze_physical_schema(db, use_cache=False)
    analysis = {"conceptualSchema": result.conceptual_schema, "physicalMapping": result.physical_mapping}
    person = next(e for e in analysis["conceptualSchema"]["entities"] if e["name"] == "Person")
    types = {p["name"]: p["type"] for p in person["properties"]}
    assert types == {
        "active": "boolean",
        "age": "integer",
        "bad_date": "string",
        "born": "date",
        "code": "integer",
        "created_ms": "integer",
        "ids": "integer",
        "score": "number",
        "seen": "datetime",
    }
    company = next(e for e in analysis["conceptualSchema"]["entities"] if e["name"] == "Company")
    assert {p["name"]: p["type"] for p in company["properties"]} == {"code": "string"}

    mapping = analysis["physicalMapping"]["entities"]["Person"]["properties"]
    assert mapping["seen"] == {"field": "seen", "type": "datetime", "encoding": "iso8601"}

    doc = to_csi(result)
    assert validate_csi(doc) == []
