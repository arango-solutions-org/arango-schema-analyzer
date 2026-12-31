"""Incremental options, diff and collection-per-tenant, against a real ArangoDB (PRD §3.13.3, §6.2).

The unit tests use a fake that holds no documents, so only here do new options change
what is read, and a renamed collection come from two real analyses.
"""

from __future__ import annotations

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.diff import diff_analyses

from ..conftest import env

pytestmark = pytest.mark.integration


def _allowed(result):
    return {
        p["name"]
        for e in result.conceptual_schema["entities"]
        for p in e.get("properties") or []
        if "allowedValues" in p
    }


def test_new_options_and_a_renamed_collection(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_incremental_diff")
    rows = [{"status": s, "age": i} for i, s in enumerate(["ON", "OFF"] * 5)]
    db.create_collection("users").insert_many(rows)
    analyzer = AgenticSchemaAnalyzer(llm_provider=None)

    prior = analyzer.analyze_physical_schema(db, use_cache=False)
    assert _allowed(prior) == set()
    asked = analyzer.analyze_incremental(db, prior=prior, use_cache=False, allowed_value_limit=5)
    assert _allowed(asked) == {"status"}
    assert asked.metadata.valid_time == prior.metadata.valid_time
    same = analyzer.analyze_incremental(db, prior=asked, use_cache=False, allowed_value_limit=5)
    assert same.metadata.incremental_refresh == "unchanged"
    assert _allowed(same) == {"status"}
    assert diff_analyses(prior, same)["changed"] is False

    # The same documents with one attribute stored as another type.
    db.collection("users").truncate()
    db.collection("users").insert_many([{**row, "age": str(row["age"])} for row in rows])
    retyped = analyzer.analyze_physical_schema(db, use_cache=False)
    assert diff_analyses(prior, retyped)["entities"]["changed"] == ["User"]

    # A rename keeps the entity only when its name does: "user" is still ``User``.
    db.collection("users").rename("user")
    renamed = diff_analyses(retyped, analyzer.analyze_physical_schema(db, use_cache=False))
    assert renamed["changed"] is True
    assert renamed["entities"] == {"added": [], "removed": [], "changed": []}
    assert renamed["mappingLocations"]["entities"] == [
        {"name": "User", "changes": [{"key": "collectionName", "from": "users", "to": "user"}]}
    ]


def test_collection_per_tenant_takes_a_repeated_set(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_per_tenant")
    analyzer = AgenticSchemaAnalyzer(llm_provider=None)

    def style():
        return analyzer.analyze_physical_schema(db, use_cache=False).metadata.multitenancy["style"]

    for name in ("acme_Orders", "globex_Orders"):
        db.create_collection(name).insert({"total": 1})
    assert style() == "none"
    for name in ("acme_Users", "globex_Users"):
        db.create_collection(name).insert({"name": "x"})
    assert style() == "collection_per_tenant"
