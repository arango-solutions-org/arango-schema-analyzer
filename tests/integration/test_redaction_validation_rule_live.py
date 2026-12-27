"""``maskFieldValues`` on a rule and computed values the server really returns (PRD §4.3).

The unit tests write the collection properties by hand. This reads them through
python-arango, so a renamed key would show up here.
"""

from __future__ import annotations

import json

import pytest

from schema_analyzer.redaction import RedactionOptions, redact_snapshot_for_egress
from schema_analyzer.snapshot import snapshot_physical_schema

from ..conftest import env

pytestmark = pytest.mark.integration


def test_a_real_validation_rule_is_masked(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_redaction_rule")
    rule = {
        "type": "object",
        "required": ["status"],
        "properties": {"status": {"type": "string", "enum": ["SECRETA", "SECRETB"]}},
    }
    orders = db.create_collection(
        "orders",
        schema={"rule": rule, "level": "strict", "message": "status is SECRETA or SECRETB"},
        computedValues=[{"name": "tier", "expression": "RETURN 'SECRETC'", "overwrite": True}],
    )
    orders.insert_many([{"status": "SECRETA"}, {"status": "SECRETB"}])

    snapshot = snapshot_physical_schema(db)
    sent = json.dumps(snapshot["collections"][0]["properties"])
    assert all(value in sent for value in ("SECRETA", "SECRETB", "SECRETC"))  # there is something to mask

    entry = redact_snapshot_for_egress(snapshot, RedactionOptions(mask_field_values=True))["collections"][0]
    assert "SECRET" not in json.dumps(entry)
    status = entry["properties"]["schema"]["rule"]["properties"]["status"]
    assert status["type"] == "string" and len(set(status["enum"])) == 2
    assert entry["properties"]["schema"]["rule"]["required"] == ["status"]
