"""Duplication fraction through the tool contract, against a live ArangoDB (PRD §6.2).

The probe is AQL across an edge collection and its endpoint vertices, which only a live
database exercises. ``knows`` edges copy their source person's ``name`` (one edge in ten
does not) and carry a ``status`` that only shares its name with the vertex field.
"""

import pytest

from schema_analyzer.tool import run_tool

from ..conftest import env

pytestmark = pytest.mark.integration


@pytest.fixture
def people(fresh_database):
    name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_vci_dup"
    db = fresh_database(name)
    db.create_collection("persons")
    db.create_collection("knows", edge=True)
    db.collection("persons").insert_many([{"_key": str(i), "name": f"p{i}", "status": "active"} for i in range(20)])
    db.collection("knows").insert_many(
        [
            {
                "_from": f"persons/{i}",
                "_to": f"persons/{(i + 1) % 20}",
                "name": f"p{i}" if i % 10 else "renamed",
                "status": "pending",
            }
            for i in range(20)
        ]
    )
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
    return resp["result"]["analysis"]


def _duplicated(analysis) -> dict[str, dict]:
    (rel,) = [r for r in analysis["physicalMapping"]["relationships"].values() if r.get("vci")]
    return {e["field"]: e for e in rel["vci"]["denormalization"]["duplicatedFields"]}


def _by_side(entry) -> dict[str, dict]:
    return {d["endpoint"]: d for d in entry["duplication"]}


def test_duplication_is_measured_on_request(people):
    analysis = _analyze(people, measureDenormalization=True)
    fields = _duplicated(analysis)

    name = _by_side(fields["name"])
    assert name["_from"]["sampledEdges"] == 20
    assert name["_from"]["duplicationFraction"] == 0.9  # copied from the source vertex
    assert name["_to"]["duplicationFraction"] == 0.0  # never the target's name

    status = _by_side(fields["status"])
    assert status["_from"]["duplicationFraction"] == 0.0  # a shared name, not a copy
    assert analysis["metadata"]["vci"]["denormalizationStatus"]["status"] == "ok"


def test_default_analysis_does_not_measure(people):
    analysis = _analyze(people)
    fields = _duplicated(analysis)
    assert set(fields) == {"name", "status"}
    assert all("duplication" not in e for e in fields.values())
    assert "denormalizationStatus" not in analysis["metadata"]["vci"]
