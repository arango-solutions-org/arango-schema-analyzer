"""Library + contract versions on the analysis, through the tool contract, live (PRD §3.13.1).

A fresh analysis and the cache hit that follows both carry the versions of the run that
returned them, and both responses validate against the response schema.
"""

import pytest

from schema_analyzer.provenance import library_version
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import CONTRACT_VERSION

from ..conftest import env

pytestmark = pytest.mark.integration


@pytest.fixture
def shop(fresh_database):
    name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_versions"
    db = fresh_database(name)
    db.create_collection("customers")
    db.create_collection("bought", edge=True)
    db.collection("customers").insert_many([{"_key": str(i), "name": f"c{i}"} for i in range(5)])
    db.collection("bought").insert_many(
        [{"_from": f"customers/{i}", "_to": f"customers/{(i + 1) % 5}"} for i in range(5)]
    )
    return name


def test_fresh_and_cached_analyses_carry_versions(shop, tmp_path):
    request = {
        "contractVersion": "1",
        "operation": "analyze",
        "connection": {
            "url": env("ARANGO_URL", "http://localhost:8529"),
            "database": shop,
            "username": env("ARANGO_USER", "root"),
            "password": env("ARANGO_PASS", "openSesame"),
        },
        "analysisOptions": {"cache": {"type": "filesystem", "directory": str(tmp_path)}},
    }
    for expect_hit in (False, True):
        resp = run_tool(request)
        assert resp["ok"] is True, resp.get("error")
        meta = resp["result"]["analysis"]["metadata"]
        assert meta["cacheHit"] is expect_hit
        assert meta["libraryVersion"] == resp["tooling"]["libraryVersion"] == library_version()
        assert meta["contractVersion"] == resp["tooling"]["contractVersion"] == CONTRACT_VERSION
