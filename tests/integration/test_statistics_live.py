"""Type values sharing a field are counted in one query; a live server must agree with
counting each on its own (``metadata.statistics``, PRD §3.2)."""

from __future__ import annotations

import pytest

from schema_analyzer.mapping import PhysicalMapping
from schema_analyzer.statistics import compute_statistics

from ..conftest import env

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("as_list", [False, True])
def test_shared_counts_match_one_query_per_type(fresh_database, as_list):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_statistics")
    values = ["Person"] * 7 + ["Order"] * 4 + ["Été"] * 2 + ["person"] * 3
    docs = [{"kind": [v, "Other"] if as_list else v} for v in values] + [{"n": 1}, {"kind": None}, {"kind": 5}]
    db.create_collection("nodes").insert_many(docs)
    db.create_collection("edges", edge=True).insert_many(
        [{"_from": "nodes/a", "_to": "nodes/b", **d} for d in docs],
    )
    shape = {"typeField": "kind", **({"labelsField": "kind"} if as_list else {})}
    names = ["Person", "Order", "Été", "person", "Absent"]
    mapping = {
        "entities": {n: {"style": "LABEL", "collectionName": "nodes", "typeValue": n, **shape} for n in names},
        "relationships": {
            n: {"style": "GENERIC_WITH_TYPE", "edgeCollectionName": "edges", "typeValue": n, **shape} for n in names
        },
    }
    snapshot = {"collections": [{"name": "nodes", "type": "document"}, {"name": "edges", "type": "edge"}]}
    out = compute_statistics(db, snapshot, mapping)

    expected = {"Person": 7, "Order": 4, "Été": 2, "person": 3, "Absent": 0}
    assert out["status"] == "ok"
    assert {n: e["estimated_count"] for n, e in out["entities"].items()} == expected
    assert {n: r["edge_count"] for n, r in out["relationships"].items()} == expected
    pm = PhysicalMapping.from_json(mapping)
    for name in names:
        q = pm.aql_entity_match(variable="n", entity_type=name)
        assert len(list(db.aql.execute(q["query"] + " RETURN 1", bind_vars=q["bind_vars"]))) == expected[name]
