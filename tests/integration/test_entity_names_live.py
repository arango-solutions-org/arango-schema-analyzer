"""Entities with one name keep their own documents, counts and edges on a live server
(PRD §3.4)."""

from __future__ import annotations

import pytest

from schema_analyzer.csi import to_csi, validate_csi
from schema_analyzer.mapping import PhysicalMapping
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import validate_response_v1

from ..conftest import env

pytestmark = pytest.mark.integration


def test_clashing_entities_keep_their_documents_and_edges(fresh_database):
    name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_entity_names"
    db = fresh_database(name)
    for collection, people, other in (("crm", 7, "Order"), ("erp", 4, "Invoice")):
        db.create_collection(collection).insert_many(
            [{"_key": f"p{i}", "type": "Person", f"{collection}_id": i} for i in range(people)]
            + [{"_key": f"o{i}", "type": other, "n": i} for i in range(5)]
        )
    db.create_collection("user").insert_many([{"_key": str(i), "login": "a"} for i in range(3)])
    db.create_collection("users").insert_many([{"_key": str(i), "email": "b"} for i in range(6)])
    db.create_collection("links", edge=True).insert_many(
        [{"_from": f"erp/p{i}", "_to": f"erp/o{i}", "type": "BILLED"} for i in range(4)]
        + [{"_from": f"erp/p{i}", "_to": f"erp/p{i + 1}", "type": "KNOWS"} for i in range(3)]
    )
    db.create_collection("same_as", edge=True).insert_many(
        [{"_from": f"users/{i}", "_to": f"user/{i}"} for i in range(3)]
    )

    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {
                "url": env("ARANGO_URL", "http://localhost:8529"),
                "database": name,
                "username": env("ARANGO_USER", "root"),
                "password": env("ARANGO_PASS", "openSesame"),
            },
            "analysisOptions": {"useCache": False},
        }
    )
    assert resp["ok"] is True, resp
    assert validate_response_v1(resp) == []
    analysis = resp["result"]["analysis"]

    expected = {"Person": 7, "Person_VIA_ERP": 4, "Order": 5, "Invoice": 5, "User": 3, "User_VIA_USERS": 6}
    pm = PhysicalMapping.from_json(analysis["physicalMapping"])
    matched = {}
    for entity in pm.entities:
        q = pm.aql_entity_match(variable="n", entity_type=entity)
        matched[entity] = len(list(db.aql.execute(q["query"] + " RETURN 1", bind_vars=q["bind_vars"])))
    assert matched == expected
    stats = analysis["metadata"]["statistics"]["entities"]
    assert {k: v["estimated_count"] for k, v in stats.items()} == expected
    ends = {r["type"]: (r["fromEntity"], r["toEntity"]) for r in analysis["conceptualSchema"]["relationships"]}
    assert ends == {
        "BILLED": ("Person_VIA_ERP", "Invoice"),
        "KNOWS": ("Person_VIA_ERP", "Person_VIA_ERP"),
        "SAME_AS": ("User_VIA_USERS", "User"),
    }
    assert validate_csi(to_csi(analysis)) == []
