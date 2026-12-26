"""Label lists as the type field, on a real server and through ``run_tool`` (PRD §3.3).

The unit tests check the AQL text; only a server shows that it matches the documents.
"""

from __future__ import annotations

import pytest

from schema_analyzer.mapping import PhysicalMapping
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import validate_response_v1

from ..conftest import env

pytestmark = pytest.mark.integration

_AS_TEXT = {"node": lambda label, i: label, "edge": lambda t: t}
_CASES = {
    "scalar": _AS_TEXT,
    "one_label": {**_AS_TEXT, "node": lambda label, i: [label]},
    # Every other node carries a second label, Port among them: a Device listing Port
    # second is still a Device, as in every other count.
    "several_labels": {**_AS_TEXT, "node": lambda label, i: [label, "Port"] if i % 2 else [label]},
    # Text in the documents loaded first, lists after them.
    "text_then_lists": {**_AS_TEXT, "node": lambda label, i: label if i < 15 else [label]},
    "edge_lists": {**_AS_TEXT, "edge": lambda t: [t]},
}


@pytest.mark.parametrize("strategy", ["auto", "labels"])
@pytest.mark.parametrize("case", _CASES)
def test_counts_and_queries_find_the_documents(fresh_database, case, strategy):
    if case == "several_labels" and strategy == "labels":
        pytest.skip("LABELS matches every label a node carries; see test_labels_live")
    shape = _CASES[case]
    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_label_lists"
    db = fresh_database(db_name)
    nodes, edges = db.create_collection("nodes"), db.create_collection("edges", edge=True)
    nodes.insert_many([{"_key": f"d{i}", "labels": shape["node"]("Device", i), "serial": i} for i in range(30)])
    nodes.insert_many([{"_key": f"p{i}", "labels": shape["node"]("Port", i), "speed": i} for i in range(20)])
    edges.insert_many(
        [{"_from": f"nodes/d{i % 30}", "_to": f"nodes/p{i % 20}", "type": shape["edge"]("HAS_PORT")} for i in range(40)]
        + [
            {"_from": f"nodes/p{i % 20}", "_to": f"nodes/p{(i + 1) % 20}", "type": shape["edge"]("LINKS_TO")}
            for i in range(25)
        ]
    )

    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {
                "url": env("ARANGO_URL", "http://localhost:8529"),
                "database": db_name,
                "username": env("ARANGO_USER", "root"),
                "password": env("ARANGO_PASS", "openSesame"),
            },
            "analysisOptions": {"entityStrategy": strategy, "useCache": False},
        }
    )
    assert resp["ok"] is True, resp
    assert validate_response_v1(resp) == []
    analysis = resp["result"]["analysis"]
    mapping = PhysicalMapping.from_json(analysis["physicalMapping"])
    stats = analysis["metadata"]["statistics"]

    expected = {"Device": 30, "Port": 20}
    assert {n: s["estimated_count"] for n, s in stats["entities"].items()} == expected
    for name, count in expected.items():
        q = mapping.aql_entity_match(variable="d", entity_type=name)
        assert len(list(db.aql.execute(q["query"] + " RETURN 1", bind_vars=q["bind_vars"]))) == count

    rels = stats["relationships"]
    assert {t: (r["edge_count"], r["source_count"], r["target_count"]) for t, r in rels.items()} == {
        "HAS_PORT": (40, 30, 20),
        "LINKS_TO": (25, 20, 20),
    }
    hop = mapping.aql_relationship_traversal(from_variable="a", rel_type="HAS_PORT", to_variable="b")
    query = f"FOR a IN nodes FILTER a._key == 'd0' {hop['query']} RETURN b._key"
    assert sorted(db.aql.execute(query, bind_vars=hop["bind_vars"])) == ["p0", "p10"]

    marked = {
        n for n, m in analysis["physicalMapping"]["entities"].items() if m["style"] == "LABEL" and "labelsField" in m
    }
    assert marked == (set() if case in ("scalar", "edge_lists") else set(expected))
