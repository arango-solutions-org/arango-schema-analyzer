"""Random document sampling against a live server (PRD §3.4, "Which documents are read").

One collection loaded one type at a time (Device, then Port, then Site), with an
attribute only the newest Devices carry. On a server with ``COLLECTION_SAMPLE``
(ArangoDB 4.0) the analysis finds it; reading the first documents, as every 3.x server
does, it cannot. Each test skips on the server it does not apply to, so CI on 3.12 runs
the fallback and a 4.0 run the sample.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from schema_analyzer.tool import run_tool

from ..conftest import env

pytestmark = pytest.mark.integration


def _has_collection_sample(db: Any) -> bool:
    try:
        return list(db.aql.execute('RETURN IS_ARRAY(COLLECTION_SAMPLE("assets", 0, "1"))')) == [True]
    except Exception:
        return False


@pytest.fixture
def assets(fresh_database):
    name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_sampling"
    db = fresh_database(name)
    col = db.create_collection("assets")
    devices = [
        {"_key": f"d{i:05d}", "type": "Device", "name": f"dev{i}", **({"firmware": "v2"} if i >= 8010 else {})}
        for i in range(9000)
    ]
    for start in range(0, len(devices), 3000):
        col.insert_many(devices[start : start + 3000])
    col.insert_many([{"_key": f"p{i:05d}", "type": "Port", "speed": 10} for i in range(850)])
    col.insert_many([{"_key": f"s{i:05d}", "type": "Site", "city": "Oslo"} for i in range(150)])
    return name, db


def _analyze(database: str, **options: Any) -> dict[str, Any]:
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "analyze",
            "connection": {
                "url": env("ARANGO_URL", "http://localhost:8529"),
                "database": database,
                "username": env("ARANGO_USER", "root"),
                "password": env("ARANGO_PASS", "openSesame"),
            },
            "analysisOptions": {"useCache": False, "propertySampleLimit": 1000, **options},
        }
    )
    assert resp["ok"] is True, resp.get("error")
    return resp["result"]["analysis"]


def _device_mapping(analysis: dict[str, Any]) -> str:
    return json.dumps(analysis["physicalMapping"]["entities"]["Device"], sort_keys=True)


def test_without_the_function_the_first_documents_are_read(assets):
    name, db = assets
    if _has_collection_sample(db):
        pytest.skip("server has COLLECTION_SAMPLE")
    analysis = _analyze(name)
    meta = analysis["metadata"]
    assert meta["sampling"] == {
        "method": "first",
        "fallbackReason": "COLLECTION_SAMPLE is not available on this server",
    }
    assert meta["serverVersion"] == db.version()
    assert "firmware" not in _device_mapping(analysis)


def test_a_random_sample_finds_what_the_first_documents_miss(assets):
    name, db = assets
    if not _has_collection_sample(db):
        pytest.skip("server has no COLLECTION_SAMPLE (ArangoDB 4.0)")
    analysis = _analyze(name)
    meta = analysis["metadata"]
    assert meta["sampling"]["method"] == "random"
    assert meta["sampling"]["seed"]
    assert meta["serverVersion"] == db.version()
    assert "firmware" in _device_mapping(analysis)

    # Repeatable: the same seed reads the same documents.
    assert _analyze(name)["physicalMapping"] == analysis["physicalMapping"]

    # "first" reads the first documents on any server, and misses it.
    first = _analyze(name, sampling="first")
    assert first["metadata"]["sampling"] == {"method": "first"}
    assert "firmware" not in _device_mapping(first)
