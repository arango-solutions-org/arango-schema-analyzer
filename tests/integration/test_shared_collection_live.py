"""Several record types in one collection, against a real ArangoDB (PRD §3.4, #92, #46).

The unit tests run the snapshot against a fake that imitates the counting query in
Python. This runs the real AQL: the type-field probe, the counting pass (its
``PUSH(ATTRIBUTES(d), null)`` document count and ``AGGREGATE``), and the per-type
read for a type value the pass does not reach.
"""

from __future__ import annotations

import pytest

from schema_analyzer.baseline import infer_baseline_from_snapshot
from schema_analyzer.snapshot import snapshot_physical_schema

from ..conftest import env

pytestmark = pytest.mark.integration


def _seed(db):
    things = db.create_collection("things")
    things.insert({"_key": "000", "note": "untyped, stored first"})
    people = []
    for i in range(30):
        person = {"_key": f"p{i:02}", "type": "Person", "name": f"n{i}", "tags": ["a", "b"]}
        if i == 25:
            person["nickname"] = "rare"
        people.append(person)
    things.insert_many(people)
    things.insert_many([{"_key": f"c{i:02}", "type": "Company", "name": f"co{i}", "revenue": i} for i in range(30)])


def test_an_untyped_first_document_and_a_rare_field(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_shared_collection")
    _seed(db)

    snapshot = snapshot_physical_schema(db)
    col = next(c for c in snapshot["collections"] if c["name"] == "things")
    assert col["candidate_type_fields"] == ["type"]
    assert col["sample_field_present_counts"]["type"] == 60
    observed = col["observed_fields"]
    assert observed["sampled_by_type"] == {"Company": 30, "Person": 30}
    assert observed["field_counts_by_type"]["Person"] == {"name": 30, "nickname": 1, "tags": 30}
    assert observed["list_fields"] == ["tags"]

    out = infer_baseline_from_snapshot(snapshot)
    assert sorted(out["physicalMapping"]["entities"]) == ["Company", "Person"]
    person = next(e for e in out["conceptualSchema"]["entities"] if e["name"] == "Person")
    nickname = next(p for p in person["properties"] if p["name"] == "nickname")
    assert nickname["presence"] == {"count": 1, "sampled": 30}
    assert out["untypedDocuments"] == [{"collectionName": "things", "typeField": "type", "count": 1}]


def test_a_type_value_past_the_limit_is_read_on_its_own(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_shared_collection_limit")
    _seed(db)

    # First documents on any server: under random sampling (ArangoDB 4.0) both values,
    # rare in an 11-document sample, would be read on their own.
    snapshot = snapshot_physical_schema(db, property_sample_limit=11, sampling="first")
    observed = next(c for c in snapshot["collections"] if c["name"] == "things")["observed_fields"]
    # The first 11 documents are the untyped one and 10 Persons; Company is read alone.
    assert observed["sampled_by_type"] == {"Company": 30, "Person": 10}
    assert observed["by_type"]["Company"] == ["name", "revenue"]
