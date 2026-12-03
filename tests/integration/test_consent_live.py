"""Consent projections on a real ArangoDB (issue #70).

The unit tests prove every query carries the projection; this proves the projection's
AQL does what it promises on a real server: the offered document equals the one
``allows_attribute`` describes, nothing withheld comes back from any query of a full
analysis, and the cost of projecting is measured (reported, not asserted).
"""

from __future__ import annotations

import json
import sys
import time

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.consent import RAW_DOC, load_consent

from ..conftest import env
from ..test_consent_attributes import offered_document

pytestmark = pytest.mark.integration

SECRETS = ("SECRET-TAX", "SECRET-STREET", "SECRET-SKU", "SECRET-NEST", "SECRET-LIT")


def declaration(db_name: str, mode: str, scope: dict) -> str:
    return json.dumps(
        {
            "consentVersion": "1",
            "sourceId": f"arango:{db_name}",
            "owner": "integration",
            "decidedAt": "2026-12-03",
            "revision": 1,
            "mode": mode,
            mode: scope,
        }
    )


DOCS = [
    {
        "_key": "1",
        "name": "Ann",
        "Tax_ID": "SECRET-TAX",
        "address": {"street": "SECRET-STREET", "city": "Oslo", "geo": {"lat": 1, "lng": 2}},
        "items": [{"sku": "SECRET-SKU", "qty": 1}],
    },
    {"_key": "2", "name": "Bo", "address": None, "items": "none"},
    {"_key": "3", "name": "Cy", "address": "a string", "items": []},
    {"_key": "4", "name": "Di", "a": {"b": "SECRET-NEST", "c": "keep"}},
]


@pytest.fixture
def seeded(fresh_database):
    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_consent"
    db = fresh_database(db_name)
    db.create_collection("accounts").insert_many(DOCS)
    db.create_collection("products").insert_many([{"_key": "p1", "title": "Lamp"}])
    db.create_collection("payroll").insert_many([{"_key": "x1", "salary": "SECRET-TAX"}])
    pays = db.create_collection("pays", edge=True)
    pays.insert_many(
        [
            {"_from": "accounts/1", "_to": "products/p1"},
            {"_from": "accounts/1", "_to": "payroll/x1"},
        ]
    )
    return db_name, db


@pytest.mark.parametrize(
    "mode, scope",
    [
        ("exclude", {"columns": {"accounts": ["tax_id", "address.street", "address.geo.lat", "items.sku", "a.b"]}}),
        ("allow", {"tables": ["products"], "columns": {"accounts": ["name", "address.city", "a.c"]}}),
    ],
)
def test_the_projection_offers_exactly_what_the_policy_describes(seeded, mode, scope):
    db_name, db = seeded
    policy = load_consent(declaration(db_name, mode, scope), expected_source_id=f"arango:{db_name}")
    expr, binds = policy.projection("accounts")
    rows = list(db.aql.execute(f"FOR {RAW_DOC} IN accounts SORT {RAW_DOC}._key RETURN {expr}", bind_vars=binds))
    raw = list(db.aql.execute("FOR d IN accounts SORT d._key RETURN UNSET(d, '_rev')"))
    expected = [offered_document(policy, "accounts", d) for d in raw]
    assert [{k: v for k, v in r.items() if k != "_rev"} for r in rows] == expected
    assert not any(s in json.dumps(rows) for s in SECRETS)


def test_a_full_analysis_returns_nothing_withheld_from_any_query(seeded, monkeypatch):
    db_name, db = seeded
    policy = load_consent(
        declaration(
            db_name, "exclude", {"tables": ["payroll"], "columns": {"accounts": ["tax_id", "address", "items", "a"]}}
        ),
        expected_source_id=f"arango:{db_name}",
    )
    returned: list = []
    real_execute = db.aql.execute

    def recording(query, bind_vars=None, **kwargs):
        rows = list(real_execute(query, bind_vars=bind_vars, **kwargs))
        returned.extend(rows)
        return iter(rows)

    monkeypatch.setattr(db.aql, "execute", recording)
    result = AgenticSchemaAnalyzer(llm_provider=None).analyze_physical_schema(
        db,
        consent=policy,
        use_cache=False,
        nested_field_depth=3,
        include_samples_in_snapshot=True,
        sample_limit_per_collection=10,
    )
    text = json.dumps(returned, default=str) + json.dumps(result.model_dump(), default=str)
    for secret in (*SECRETS, "payroll", "tax_id", "Tax_ID"):
        assert secret not in text, secret


def test_projection_cost_is_measured(seeded, capsys):
    db_name, db = seeded
    db.collection("accounts").insert_many(
        [{"name": f"n{i}", "tax_id": "SECRET-TAX", "address": {"street": "s", "city": "c"}} for i in range(5000)]
    )
    policy = load_consent(
        declaration(db_name, "exclude", {"columns": {"accounts": ["tax_id", "address.street"]}}),
        expected_source_id=f"arango:{db_name}",
    )
    expr, binds = policy.projection("accounts")
    started = time.perf_counter()
    list(db.aql.execute("FOR d IN accounts RETURN d"))
    plain = time.perf_counter() - started
    started = time.perf_counter()
    list(db.aql.execute(f"FOR {RAW_DOC} IN accounts RETURN {expr}", bind_vars=binds))
    projected = time.perf_counter() - started
    with capsys.disabled():
        print(f"\nconsent projection over 5004 documents: plain {plain:.3f}s, projected {projected:.3f}s")


def test_unicode_names_fold_on_the_server_as_the_declaration_means(seeded):
    """U8: ``ß`` / ``STRASSE``, final sigma and ligatures match as Python (and CDF) fold them."""
    from schema_analyzer.snapshot import _unsafe_fold_characters

    db_name, db = seeded
    db.create_collection("places").insert_many(
        [{"_key": "1", "Straße": "S1", "STRASSE": "S2", "ΟΔΟΣ": "G1", "ﬁle": "F1", "keep": "K"}]
    )
    unsafe = _unsafe_fold_characters(db)
    for mode, scope in [
        ("exclude", {"columns": {"places": ["strasse", "οδος", "file"]}}),
        ("allow", {"columns": {"places": ["straße", "keep"]}}),
    ]:
        policy = load_consent(declaration(db_name, mode, scope), expected_source_id=f"arango:{db_name}")
        expr, binds = policy.projection("places", unsafe=unsafe)
        (row,) = db.aql.execute(f"FOR {RAW_DOC} IN places RETURN UNSET({expr}, '_rev', '_id')", bind_vars=binds)
        (raw,) = db.aql.execute("FOR d IN places RETURN UNSET(d, '_rev', '_id')")
        assert row == {k: v for k, v in offered_document(policy, "places", raw).items() if k not in ("_rev", "_id")}
    print(f"\nserver folds {len(unsafe)} character(s) differently from Python {sys.version.split()[0]}")
