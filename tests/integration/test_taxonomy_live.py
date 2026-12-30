"""Class-hierarchy discovery through the tool contract, against a live ArangoDB (PRD §6.3).

``discoverTaxonomy`` and ``measureKeyContainment`` were read by ``tool.py`` but not
declared in the request schema, so ``run_tool`` rejected any request that set them. The
containment probe is real AQL across collections, which only a live database exercises.
"""

import pytest

from schema_analyzer.csi import to_csi, validate_csi
from schema_analyzer.tool import run_tool

from ..conftest import env

pytestmark = pytest.mark.integration

pytest.importorskip("conceptual_taxonomy")

CORE = {"accountId": "A", "name": "n", "description": "d", "balance": 1.0}


@pytest.fixture
def accounts(fresh_database):
    """``Account`` holds every key; each subtype collection holds a disjoint slice of them."""
    name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_taxonomy"
    db = fresh_database(name)
    db.create_collection("Account")
    db.collection("Account").insert_many([{"_key": str(i), **CORE} for i in range(24)])
    subtypes = {
        "CheckingAccount": {"routingNumber": "r", "overdraftLimit": 1},
        "SavingsAccount": {"routingNumber": "r", "apy": 0.1},
    }
    for offset, (coll, extra) in enumerate(subtypes.items()):
        db.create_collection(coll)
        db.collection(coll).insert_many([{"_key": str(offset * 6 + i), **CORE, **extra} for i in range(6)])
    return name


def _request(name, **options):
    return {
        "contractVersion": "1",
        "operation": "analyze",
        "connection": {
            "url": env("ARANGO_URL", "http://localhost:8529"),
            "database": name,
            "username": env("ARANGO_USER", "root"),
            "password": env("ARANGO_PASS", "openSesame"),
        },
        "analysisOptions": {"entityStrategy": "collection", **options},
    }


def _analyze(name, **options):
    resp = run_tool(_request(name, **options))
    assert resp["ok"] is True, resp.get("error")
    analysis = resp["result"]["analysis"]
    assert validate_csi(to_csi(analysis)) == []
    return analysis


def _shared_key_edges(analysis):
    return {
        (p["subClass"], p["superClass"])
        for p in analysis["conceptualSchema"].get("subClassOfProposals") or []
        if p.get("mechanism") == "shared_key"
    }


def test_discover_taxonomy_is_reachable_through_the_contract(accounts):
    analysis = _analyze(accounts, discoverTaxonomy=True)
    # "ok", not "degraded": discovery swallows its own failures as degraded.
    assert analysis["metadata"]["taxonomyStatus"]["status"] == "ok"
    assert analysis["conceptualSchema"].get("abstractClasses")
    assert not _shared_key_edges(analysis), "key containment is measured only on request"


def test_measure_key_containment_is_reachable_through_the_contract(accounts):
    analysis = _analyze(accounts, discoverTaxonomy=True, measureKeyContainment=True)
    status = analysis["metadata"]["taxonomyStatus"]
    # Every ordered pair of the three collections was compared.
    assert (status["status"], status["probes"]) == ("ok", 6)
    # Only the live _key probe can find that each subtype's keys sit inside Account's.
    assert _shared_key_edges(analysis) == {("CheckingAccount", "Account"), ("SavingsAccount", "Account")}


def test_taxonomy_stays_off_by_default(accounts):
    analysis = _analyze(accounts)
    assert analysis["metadata"].get("taxonomyStatus") is None
    assert not analysis["conceptualSchema"].get("abstractClasses")
