"""Readers are tested on what their writers really produce.

Each defect here had passing tests, because the tests wrote the reader's expected shape
by hand: ``shardKeys`` where python-arango returns ``shard_fields``, ``from`` / ``to``
where the analyzer writes ``fromEntity`` / ``toEntity``. So the input below comes from
the writer: python-arango's own formatters, or the package's own analysis.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from arango.formatter import format_collection, format_database, format_graph_properties, format_index

import schema_analyzer.analyzer as analyzer_mod
import schema_analyzer.tool as tool_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer, _build_prompt
from schema_analyzer.baseline import infer_baseline_from_snapshot
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.fk_inference import apply_to_analysis
from schema_analyzer.incremental import refresh_statistics
from schema_analyzer.redaction import RedactionOptions, build_field_name_map, redact_snapshot_for_egress
from schema_analyzer.snapshot import snapshot_physical_schema
from schema_analyzer.tenant_scope import annotate_tenant_scope
from schema_analyzer.tool_contract_v1 import validate_response_v1


class _Collection:
    def __init__(self, body: dict[str, Any], indexes: list[dict[str, Any]]) -> None:
        self._body, self._indexes = body, indexes

    def properties(self) -> dict[str, Any]:
        return format_collection(self._body)

    def count(self) -> int:
        return 1

    def indexes(self) -> list[dict[str, Any]]:
        return [format_index(i) for i in self._indexes]


class _Graph:
    def __init__(self, body: dict[str, Any]) -> None:
        self._body = body

    def properties(self) -> dict[str, Any]:
        server = {"_id": "_graphs/g", "_key": "g", "_rev": "1", "orphanCollections": [], "edgeDefinitions": []}
        return format_graph_properties({**server, **self._body})


class _Aql:
    def execute(self, query: str, bind_vars: dict[str, Any] | None = None) -> Any:
        return iter([1] if query.startswith("RETURN LENGTH") else [])


class _DB:
    """A database whose server bodies pass through python-arango's formatters."""

    name = "app"

    def __init__(self, collections: list[dict[str, Any]], graphs: list[dict[str, Any]] | None = None) -> None:
        self.aql = _Aql()
        self._collections = {c["name"]: _Collection(c, c.get("indexes", [])) for c in collections}
        self._types = {c["name"]: {2: "document", 3: "edge"}[c["type"]] for c in collections}
        self._graphs = {g["name"]: _Graph(g) for g in graphs or []}

    def properties(self) -> dict[str, Any]:
        return format_database({"name": "app", "sharding": "", "replicationFactor": 2, "writeConcern": 1})

    def collections(self) -> list[dict[str, Any]]:
        return [{"name": n, "type": t} for n, t in self._types.items()]  # a string, unlike properties()

    def collection(self, name: str) -> _Collection:
        return self._collections[name]

    def graphs(self) -> list[dict[str, Any]]:
        return [{"name": n} for n in self._graphs]

    def graph(self, name: str) -> _Graph:
        return self._graphs[name]


def _collection(name: str, type_: int = 2, **server: Any) -> dict[str, Any]:
    return {"name": name, "type": type_, "numberOfShards": 3, "replicationFactor": 2, "shardKeys": ["_key"], **server}


def _metadata(db: _DB) -> dict[str, Any]:
    result = AgenticSchemaAnalyzer().analyze_physical_schema(db, use_cache=False)
    return result.metadata.model_dump(by_alias=True)


# ── Sharding profile and multitenancy ─────────────────────────────────────


def test_a_shared_tenant_shard_key_is_found():
    md = _metadata(_DB([_collection(n, shardKeys=["tenantId"]) for n in ("orders", "invoices")]))
    assert md["multitenancy"]["style"] == "shard_key"
    assert md["multitenancy"]["tenantKey"] == ["tenantId"]
    orders = md["shardingProfile"]["collections"]["orders"]
    assert (orders["shardKeys"], orders["numberOfShards"], orders["replicationFactor"]) == (["tenantId"], 3, 2)
    assert md["shardingProfile"]["database"]["replicationFactor"] == 2


def test_satellite_collections_are_found():
    md = _metadata(_DB([_collection(n, replicationFactor="satellite") for n in ("countries", "currencies")]))
    assert md["shardingProfile"]["style"] == "SatelliteGraph"
    assert md["shardingProfile"]["satelliteCollections"] == ["countries", "currencies"]


def test_a_disjoint_smart_graph_names_its_tenant_key():
    graph = {
        "name": "g",
        "isSmart": True,
        "isDisjoint": True,
        "smartGraphAttribute": "tenantId",
        "edgeDefinitions": [{"collection": "owns", "from": ["devices"], "to": ["devices"]}],
    }
    md = _metadata(_DB([_collection("devices", isSmart=True), _collection("owns", 3, isSmart=True)], [graph]))
    assert md["shardingProfile"]["collectionKindCounts"]["smartgraph"] == 2
    assert md["multitenancy"]["tenantKey"] == ["tenantId"]
    assert md["multitenancyStatus"] == "ok"


# ── Tenant scope ──────────────────────────────────────────────────────────


def _edge(name: str, source: str, target: str) -> dict[str, Any]:
    endpoints = {"from_collections": [source] if source else [], "to_collections": [target]}
    return {"name": name, "type": "edge", "edge_endpoints": endpoints}


def _roles(edges: list[dict[str, Any]]) -> dict[str, str]:
    names = ("tenants", "devices", "probes", "cves")
    snapshot = snapshot_physical_schema(_DB([_collection(n) for n in names]))
    snapshot["collections"] += edges
    data = infer_baseline_from_snapshot(snapshot)
    annotate_tenant_scope(data)
    return {name: e["tenantScope"]["role"] for name, e in data["physicalMapping"]["entities"].items()}


def test_an_entity_reached_from_the_tenant_is_not_global():
    roles = _roles([_edge("owns", "tenants", "devices"), _edge("measures", "probes", "devices")])
    assert roles == {"Tenant": "tenant_root", "Device": "tenant_scoped", "Probe": "tenant_scoped", "Cve": "global"}


def test_unresolved_endpoints_do_not_connect_entities():
    # Both edges have an unresolved source ("Any"), which is not one shared entity.
    roles = _roles([_edge("audits", "", "tenants"), _edge("mentions", "", "cves")])
    assert roles["Cve"] == "global"


# ── Statistics refresh ────────────────────────────────────────────────────


def test_a_statistics_refresh_keeps_edge_collections_as_edges():
    db = _DB([_collection("users"), _collection("follows", 3)])
    prior = AgenticSchemaAnalyzer().analyze_physical_schema(db, use_cache=False)
    refreshed = refresh_statistics(db, prior).metadata.statistics["collections"]
    assert {name: c["is_edge"] for name, c in refreshed.items()} == {"users": False, "follows": True}


# ── run_tool's tooling block ──────────────────────────────────────────────


class _Provider:
    """Answers with *texts* in turn, repeating the last."""

    def __init__(self, texts: list[str]) -> None:
        self._texts = texts

    def generate(self, **_: Any) -> Any:
        text = self._texts.pop(0) if len(self._texts) > 1 else self._texts[0]
        return type("Response", (), {"text": text})()


_ANSWER = {
    "conceptualSchema": {"entities": [], "relationships": [], "properties": []},
    "physicalMapping": {"entities": {}, "relationships": {}},
    "metadata": {
        "confidence": 0.9,
        "timestamp": "2026-01-01T00:00:00Z",
        "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
        "detectedPatterns": [],
    },
}


@pytest.mark.parametrize(
    ("texts", "used_baseline", "repairs"),
    [(None, True, 0), (["{}"], True, 0), (["{}", json.dumps(_ANSWER)], False, 1)],
    ids=["no-llm", "llm-fallback", "one-repair"],
)
def test_tooling_reports_the_baseline_and_repairs(monkeypatch, texts, used_baseline, repairs):
    monkeypatch.setattr(tool_mod, "_connect_db", lambda _: _DB([_collection("users")]))
    request: dict[str, Any] = {
        "contractVersion": "1",
        "operation": "analyze",
        "connection": {"url": "http://localhost:8529", "database": "app", "password": "p"},
        "analysisOptions": {"useCache": False},
    }
    if texts:
        monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: _Provider(list(texts)))
        request["llm"] = {"provider": "openai", "apiKey": "k", "model": "m"}
    response = tool_mod.run_tool(request)
    assert validate_response_v1(response) == []
    metadata = response["result"]["analysis"]["metadata"]
    assert (metadata["usedBaseline"], metadata["repairAttempts"]) == (used_baseline, repairs)
    assert (response["tooling"]["usedBaseline"], response["tooling"]["repairAttempts"]) == (used_baseline, repairs)


# ── Field-name redaction ──────────────────────────────────────────────────


def _snapshot_naming_fields_everywhere() -> dict[str, Any]:
    """Every place a snapshot can name a field, each with its own ``zz_`` name."""
    people = _collection(
        "people",
        shardKeys=["zz_shard"],
        smartJoinAttribute="zz_join",
        schema={"rule": {"properties": {"zz_schema": {"type": "string"}}}, "level": "strict", "message": "zz_msg"},
        computedValues=[{"name": "zz_computed", "expression": "RETURN @doc.zz_expr"}],
        indexes=[
            {
                "id": "people/1",
                "type": "persistent",
                "name": "zz_ix",
                "fields": ["zz_a.zz_b"],
                "storedValues": ["zz_s"],
            },
            {
                "id": "people/2",
                "type": "inverted",
                "name": "zz_inv",
                "fields": [{"name": "zz_c", "nested": [{"name": "zz_d"}]}],
                "storedValues": [{"fields": ["zz_e"]}],
                "primarySort": {"fields": [{"field": "zz_f", "direction": "asc"}]},
            },
        ],
    )
    links = _collection("links", 3)
    graph = {"name": "g", "isSmart": True, "smartGraphAttribute": "zz_smart"}
    snapshot = snapshot_physical_schema(_DB([people, links], [graph]))
    entries = {e["name"]: e for e in snapshot["collections"]}
    entries["people"]["sample_documents"] = [{"zz_g": {"zz_h": [{"zz_i": 1}]}, "_key": "1"}]
    entries["links"]["edge_endpoints"] = {"endpoint_type_fields": {"from": "zz_from", "to": "zz_to"}}
    return snapshot


def test_no_field_name_reaches_the_prompt_when_field_names_are_masked():
    snapshot = _snapshot_naming_fields_everywhere()
    named = set(re.findall(r"zz_\w+", json.dumps(snapshot)))
    assert len(named) == 21, sorted(named)  # the fixture really does name a field in each place

    prompt = _build_prompt(redact_snapshot_for_egress(snapshot, RedactionOptions(mask_field_names=True)))
    assert re.findall(r"zz_\w+", prompt) == []


def test_masking_keeps_the_index_facts_the_model_uses():
    snapshot = _snapshot_naming_fields_everywhere()
    names = build_field_name_map(snapshot["collections"])
    redacted = redact_snapshot_for_egress(snapshot, RedactionOptions(mask_field_names=True), field_name_map=names)
    people = next(e for e in redacted["collections"] if e["name"] == "people")
    assert people["type"] == "document"
    assert people["indexes"] == [
        {"type": "inverted", "fields": [names["zz_c"]]},
        {"type": "persistent", "fields": [names["zz_a.zz_b"]]},
    ]


# ── Options a cached result depends on ────────────────────────────────────


class _FixedProvider:
    """Answers every prompt with ``payload`` and counts the calls."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload, self.calls = payload, 0

    def generate(self, **_: Any) -> Any:
        self.calls += 1
        return type("Response", (), {"text": json.dumps(self.payload)})()


def _llm_answer(entities: dict[str, str], confidence: float = 0.7) -> dict[str, Any]:
    return {
        "conceptualSchema": {
            "entities": [{"name": n, "labels": [n], "properties": []} for n in entities],
            "relationships": [],
            "properties": [],
        },
        "physicalMapping": {
            "entities": {n: {"style": "COLLECTION", "collectionName": c} for n, c in entities.items()},
            "relationships": {},
        },
        "metadata": {
            "confidence": confidence,
            "timestamp": "2026-01-01T00:00:00Z",
            "analyzedCollectionCounts": {"documentCollections": len(entities), "edgeCollections": 0},
            "detectedPatterns": [],
        },
    }


def test_a_cached_answer_is_gated_by_the_callers_own_review_threshold(monkeypatch, tmp_path):
    provider = _FixedProvider(_llm_answer({"Order": "orders"}))
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda *_, **__: provider)

    def run(threshold: float) -> Any:
        analyzer = AgenticSchemaAnalyzer(
            llm_provider="openai", api_key="k", model="m", cache=FilesystemCache(tmp_path), review_threshold=threshold
        )
        return analyzer.analyze_physical_schema(_DB([_collection("orders")])).metadata

    assert run(0.6).review_required is False
    assert run(0.9).review_required is True
    assert run(0.6).review_required is False
    assert provider.calls == 1  # the threshold is no reason to ask the model again


def test_a_cached_baseline_stays_up_for_review(tmp_path):
    analyzer = AgenticSchemaAnalyzer(cache=FilesystemCache(tmp_path), review_threshold=0.0)
    runs = [analyzer.analyze_physical_schema(_DB([_collection("orders")])).metadata for _ in range(2)]
    assert [m.cache_hit for m in runs] == [False, True]
    assert [m.review_required for m in runs] == [True, True]


def test_an_analysis_that_kept_samples_is_not_served_to_one_that_did_not(tmp_path):
    analyzer = AgenticSchemaAnalyzer(cache=FilesystemCache(tmp_path))

    def run(samples: list[dict[str, Any]] | None) -> Any:
        snapshot = snapshot_physical_schema(_DB([_collection("orders")]))
        orders = next(c for c in snapshot["collections"] if c["name"] == "orders")
        orders["observed_fields"] = {"fields": ["tenantId"]}
        if samples is not None:
            orders["sample_documents"] = samples
        return analyzer.analyze_physical_schema(_DB([_collection("orders")]), _snapshot=snapshot).metadata

    kept = run([{"tenantId": "acme"}, {"tenantId": "globex"}])
    assert kept.multitenancy["tenantKeyCollections"][0]["sampleValues"] == ["acme", "globex"]
    plain = run(None)
    assert plain.cache_hit is False
    assert "sampleValues" not in plain.multitenancy["tenantKeyCollections"][0]
    assert run([{"tenantId": "acme"}, {"tenantId": "globex"}]).cache_hit is True


# ── Source tags on an LLM run ─────────────────────────────────────────────


def test_what_the_passes_after_the_model_add_is_not_tagged_llm(monkeypatch):
    provider = _FixedProvider(_llm_answer({"Order": "orders", "Customer": "customers", "Region": "regions"}))
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda *_, **__: provider)
    monkeypatch.setattr("schema_analyzer.declared_references.aql_containment", lambda _db: lambda _ref: (3, 3))
    db = _DB([_collection(n) for n in ("orders", "customers", "regions")])
    snapshot = snapshot_physical_schema(db)
    orders = next(c for c in snapshot["collections"] if c["name"] == "orders")
    orders["observed_fields"] = {"fields": ["customer_id", "area"]}
    declared = {"references": [{"fromCollection": "orders", "attribute": "area", "toCollection": "regions"}]}
    result = AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", detect_foreign_keys=True, declared_references=declared
    ).analyze_physical_schema(db, use_cache=False, _snapshot=snapshot)

    methods = {t: r["method"] for t, r in result.physical_mapping["relationships"].items()}
    assert len(methods) == 2 and "declared" in methods.values()
    assert {r["source"] for r in result.physical_mapping["relationships"].values()} == {"baseline"}
    assert {r["source"] for r in result.conceptual_schema["relationships"]} == {"baseline"}
    assert {e["source"] for e in result.physical_mapping["entities"].values()} == {"llm"}


# ── Foreign keys already carried by an edge collection ────────────────────


def _inferred(edges: list[dict[str, Any]]) -> set[tuple[str, str]]:
    snapshot = snapshot_physical_schema(_DB([_collection(n) for n in ("orders", "customers", "regions")]))
    for col in snapshot["collections"]:
        col["observed_fields"] = {
            "fields": {"orders": ["customer_id"], "customers": ["region_id"]}.get(col["name"], [])
        }
    snapshot["collections"] += edges
    data = infer_baseline_from_snapshot(snapshot)
    apply_to_analysis(data, snapshot)
    rels = data["physicalMapping"]["relationships"].values()
    return {(r["fromCollection"], r["toCollection"]) for r in rels if r["style"] == "FOREIGN_KEY"}


def test_an_attribute_repeating_an_edge_collection_is_not_a_foreign_key():
    both = {("orders", "customers"), ("customers", "regions")}
    assert _inferred([]) == both
    assert _inferred([_edge("placed_by", "orders", "customers")]) == {("customers", "regions")}


def test_an_edge_collection_linking_many_to_many_collections_hides_no_foreign_key():
    names = ["customers", "orders", "regions"]
    relations = _edge("relations", "", "")
    relations["edge_endpoints"] = {"from_collections": names, "to_collections": names}
    assert _inferred([relations]) == {("orders", "customers"), ("customers", "regions")}

    relations["edge_endpoints"]["collections_by_relation"] = {
        "PLACED_BY": {"from_collections": ["orders"], "to_collections": ["customers"]}
    }
    assert _inferred([relations]) == {("customers", "regions")}
