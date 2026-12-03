"""Consent withholds collections before analysis touches them (issue #70, C3).

A recording database logs every collection handle, every AQL query with its bind
variables, every row it returns and every ``DOCUMENT()`` lookup. The tests assert on
what was *asked of the database* and what *came back*, not only on the final output:
a withheld collection must never be named in a request, and its name must never return
in a row (``_from`` / ``_to`` carry collection names).
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import AnalysisCache, FilesystemCache
from schema_analyzer.consent import AMBIGUOUS, NOT_APPLIED, ConsentError, ConsentPolicy, load_consent
from schema_analyzer.incremental import refresh_statistics
from schema_analyzer.snapshot import _detect_edge_endpoints, _reads_for, snapshot_physical_schema
from schema_analyzer.types import AnalysisResult

DOCUMENT, EDGE = 2, 3
WITHHELD = ("payroll", "payroll_links")
SECRETS = ("payroll", "SECRET")  # "payroll" also covers "payroll_links"
OFFERED = {"accounts", "products", "owns", "pays"}


def database_data() -> dict[str, tuple[int, list[dict[str, Any]]]]:
    return {
        "accounts": (DOCUMENT, [{"_key": "a1", "_id": "accounts/a1", "name": "Ann", "email": "ann@example.com"}]),
        "products": (DOCUMENT, [{"_key": "r1", "_id": "products/r1", "title": "Lamp"}]),
        "payroll": (DOCUMENT, [{"_key": "p1", "_id": "payroll/p1", "salary": "SECRET-SALARY"}]),
        "owns": (EDGE, [{"_key": "o1", "_from": "accounts/a1", "_to": "products/r1"}]),
        # Its first edge points into a withheld collection: a LIMIT 1 probe would return it.
        "pays": (
            EDGE,
            [
                {"_key": "y1", "_from": "accounts/a1", "_to": "payroll/p1"},
                {"_key": "y2", "_from": "accounts/a1", "_to": "products/r1"},
            ],
        ),
        "payroll_links": (EDGE, [{"_key": "l1", "_from": "payroll/p1", "_to": "payroll/p1"}]),
    }


GRAPHS = {
    "crm_graph": {
        "name": "crm_graph",
        "edge_definitions": [
            {"edge_collection": "owns", "from_vertex_collections": ["accounts"], "to_vertex_collections": ["products"]},
            {
                "edge_collection": "pays",
                "from_vertex_collections": ["accounts"],
                "to_vertex_collections": ["payroll", "products"],
            },
            {
                "edge_collection": "payroll_links",
                "from_vertex_collections": ["payroll"],
                "to_vertex_collections": ["payroll"],
            },
        ],
        "orphan_collections": ["payroll"],
    },
    "hr_graph": {
        "name": "hr_graph",
        "edge_definitions": [
            {
                "edge_collection": "payroll_links",
                "from_vertex_collections": ["payroll"],
                "to_vertex_collections": ["payroll"],
            }
        ],
        "orphan_collections": [],
    },
}


class RecordingCollection:
    def __init__(self, db: RecordingDB, name: str):
        self._db, self._name = db, name

    def properties(self):
        self._db.touched.append(("properties", self._name))
        return {"name": self._name, "type": self._db.data[self._name][0]}

    def count(self):
        self._db.touched.append(("count", self._name))
        return len(self._db.data[self._name][1])

    def indexes(self):
        self._db.touched.append(("indexes", self._name))
        return [{"type": "primary", "fields": ["_key"], "unique": True}]


class RecordingGraph:
    def __init__(self, props: dict[str, Any]):
        self._props = props

    def properties(self):
        return copy.deepcopy(self._props)


class RecordingAQL:
    def __init__(self, db: RecordingDB):
        self._db = db

    def execute(self, query: str, bind_vars: dict[str, Any] | None = None):
        db = self._db
        bv = dict(bind_vars or {})
        db.queries.append((query, bv))
        if "@blocks" in query:
            return iter(db.fold_rows(query, bv["blocks"]))
        name = bv.get("@c") or bv.get("@ec")
        if name is not None:
            db.touched.append(("aql", name))
        docs = list(db.data.get(name, (DOCUMENT, []))[1]) if name else []
        if "@consentEndpoints" in query:
            ok = set(bv["consentEndpoints"])
            docs = [d for d in docs if d["_from"].split("/")[0] in ok and d["_to"].split("/")[0] in ok]
        if "DOCUMENT(" in query:
            for d in docs:
                db.touched.append(("document", d["_from"].split("/")[0]))
                db.touched.append(("document", d["_to"].split("/")[0]))
        if query.startswith("RETURN LENGTH(@@c)"):
            rows: list[Any] = [len(docs)]
        elif "COLLECT WITH COUNT INTO c" in query:
            rows = [0]
        elif "COLLECT fromCol" in query:
            pairs = sorted({(d["_from"].split("/")[0], d["_to"].split("/")[0]) for d in docs})
            rows = [{"fromCollection": f, "toCollection": t} for f, t in pairs]
        elif "LET a = ATTRIBUTES(d)" in query:
            rows = [{"fields": list(d), "lists": []} for d in docs[: bv.get("lim", 10)]]
        elif "ATTRIBUTES(e, true)" in query:
            rows = [list(d) for d in docs[: bv.get("n", 50)]]
        elif "LIMIT 1 RETURN d" in query:
            rows = docs[:1]
        elif "RETURN d" in query:
            rows = docs[: bv.get("limit", bv.get("lim", 10))]
        else:
            rows = []
        db.returned.extend(copy.deepcopy(rows))
        return iter(rows)


class RecordingDB:
    def __init__(self, data: dict[str, tuple[int, list[dict[str, Any]]]] | None = None, graphs=None):
        self.name = "crm"
        self.data = data if data is not None else database_data()
        self.graph_props = graphs if graphs is not None else copy.deepcopy(GRAPHS)
        self.touched: list[tuple[str, str]] = []
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.returned: list[Any] = []
        self.aql = RecordingAQL(self)
        # A server's LOWER where it differs from Python's (empty: a server that agrees).
        self.server_lower: dict[int, str] = {}

    def fold_rows(self, query: str, blocks: list[list[int]]) -> list[Any]:
        """Answer the name-folding parity queries as a server would (U8)."""
        import hashlib

        def lower(cp: int) -> str:
            return self.server_lower.get(cp, chr(cp).lower())

        cps = {lo: [cp for cp in range(lo, hi + 1) if not 0xD800 <= cp <= 0xDFFF] for lo, hi in blocks}
        if "MD5(" in query:
            return [[lo, hashlib.md5("|".join(lower(cp) for cp in cs).encode()).hexdigest()] for lo, cs in cps.items()]
        return [[cp, lower(cp)] for cs in cps.values() for cp in cs if lower(cp) != chr(cp)]

    def collections(self):
        listing = [{"name": n, "type": t, "system": False} for n, (t, _) in self.data.items()]
        return listing + [{"name": "_graphs", "type": DOCUMENT, "system": True}]

    def collection(self, name: str):
        self.touched.append(("collection", name))
        return RecordingCollection(self, name)

    def graphs(self):
        # python-arango's listing carries the edge definitions too.
        return [copy.deepcopy(p) for p in self.graph_props.values()]

    def graph(self, name: str):
        return RecordingGraph(self.graph_props[name])

    def properties(self):
        return {}

    def touched_names(self) -> set[str]:
        return {name for _, name in self.touched}


class MemoryCache(AnalysisCache):
    """A cache that round-trips entries through JSON, as the filesystem cache does."""

    def __init__(self):
        self.entries: dict[str, str] = {}
        self.writes: list[dict[str, Any]] = []

    def get(self, fingerprint):
        raw = self.entries.get(fingerprint)
        return json.loads(raw) if raw is not None else None

    def set(self, fingerprint, value, *, ttl_seconds):
        self.entries[fingerprint] = json.dumps(value)
        self.writes.append(json.loads(self.entries[fingerprint]))

    def invalidate(self, fingerprint):
        self.entries.pop(fingerprint, None)


def declaration(scope: dict[str, Any], *, mode: str = "exclude", revision: int = 1) -> str:
    return json.dumps(
        {
            "consentVersion": "1",
            "sourceId": "arango:crm",
            "owner": "crm data owners",
            "decidedAt": "2026-12-03",
            "revision": revision,
            "mode": mode,
            mode: scope,
        }
    )


def policy(scope: dict[str, Any] | None = None, **kwargs) -> ConsentPolicy:
    scope = scope if scope is not None else {"tables": list(WITHHELD)}
    return load_consent(declaration(scope, **kwargs), expected_source_id="arango:crm")


EXCLUDE = policy()
ALLOW = policy({"tables": sorted(OFFERED)}, mode="allow")


def assert_never_named(db: RecordingDB, *others: Any) -> None:
    """No withheld collection was asked for, and nothing withheld came back."""
    assert not db.touched_names() & set(WITHHELD), db.touched
    for query, bv in db.queries:
        assert not any(s in json.dumps(bv) for s in SECRETS), (query, bv)
    returned = json.dumps(db.returned)
    for secret in SECRETS:
        assert secret not in returned
        for other in others:
            assert secret not in json.dumps(other, default=str)


def snapshot(db: RecordingDB, consent: ConsentPolicy | None, **kwargs) -> dict[str, Any]:
    kwargs.setdefault("include_samples_in_snapshot", True)
    kwargs.setdefault("sample_limit_per_collection", 5)
    return snapshot_physical_schema(db, consent=consent, **kwargs)


# ── Snapshot: collections are withheld before they are touched ────────────


@pytest.mark.parametrize("consent", [EXCLUDE, ALLOW], ids=["exclude", "allow"])
@pytest.mark.parametrize("depth", [0, 2], ids=["flat", "nested"])
def test_withheld_collections_are_never_touched(consent, depth):
    db = RecordingDB()
    snap = snapshot(db, consent, nested_field_depth=depth)
    assert_never_named(db, snap)
    assert {c["name"] for c in snap["collections"]} == OFFERED
    assert snap["consent"] == consent.provenance()


def test_document_and_edge_collections_are_both_withheld():
    db = RecordingDB()
    snapshot(db, policy({"tables": ["payroll"]}))  # a document collection only
    assert "payroll" not in db.touched_names()
    assert "payroll_links" in db.touched_names()  # not withheld, so still read
    db = RecordingDB()
    snapshot(db, policy({"tables": ["payroll_links"]}))  # an edge collection only
    assert "payroll_links" not in db.touched_names()


def test_allowed_collections_keep_their_evidence():
    db = RecordingDB()
    snap = snapshot(db, EXCLUDE)
    by_name = {c["name"]: c for c in snap["collections"]}
    assert by_name["pays"]["edge_endpoints"]["to_collections"] == ["products"]
    assert by_name["owns"]["sample_edges"] == [{"_key": "o1", "_from": "accounts/a1", "_to": "products/r1"}]
    assert by_name["accounts"]["count"] == 1


def test_every_query_over_an_edge_collection_filters_withheld_endpoints():
    db = RecordingDB()
    snapshot(db, EXCLUDE, nested_field_depth=2)
    edge_queries = [(q, bv) for q, bv in db.queries if (bv.get("@c") or bv.get("@ec")) in ("owns", "pays")]
    assert edge_queries
    for query, bv in edge_queries:
        assert "@consentEndpoints" in query, query
        # Every offered collection, system ones included; nothing withheld.
        assert set(bv["consentEndpoints"]) == OFFERED | {"_graphs"}


def test_document_lookups_behind_edges_are_filtered():
    # Strategy 1 resolves endpoint types with DOCUMENT(); edges into a withheld
    # collection must be dropped before the lookup, not after.
    data = database_data()
    for edge in data["pays"][1]:
        edge["kind"] = "PAYS"
    db = RecordingDB(data)
    _detect_edge_endpoints(
        db,
        "pays",
        rel_type_field="kind",
        doc_type_info={"accounts": ("type", {"Account"})},
        reads=_reads_for(EXCLUDE, "pays", True, OFFERED),
    )
    assert any("DOCUMENT(" in q for q, _ in db.queries)
    assert_never_named(db)


def test_without_consent_nothing_changes():
    db = RecordingDB()
    snap = snapshot(db, None)
    assert "consent" not in snap
    assert not any("consentEndpoints" in q for q, _ in db.queries)
    assert set(WITHHELD) <= db.touched_names()


def test_a_listing_that_makes_allow_mode_ambiguous_is_refused_before_any_access():
    data = database_data()
    data["Accounts"] = (DOCUMENT, [])
    db = RecordingDB(data)
    with pytest.raises(ConsentError) as info:
        snapshot(db, ALLOW)
    assert str(info.value) == AMBIGUOUS
    assert db.touched == [] and db.queries == []


# ── graphScope and named graphs (provisional U9, U11) ─────────────────────


def test_graph_scope_is_narrowed_by_consent_never_widened():
    db = RecordingDB()
    snap = snapshot(db, EXCLUDE, graph_scope="crm_graph")
    assert {c["name"] for c in snap["collections"]} == OFFERED  # crm_graph minus withheld
    assert_never_named(db, snap)

    db = RecordingDB()
    snap = snapshot(db, EXCLUDE, graph_scope="hr_graph")  # every collection withheld
    assert snap["collections"] == []
    assert_never_named(db, snap)

    db = RecordingDB()
    narrow = policy({"tables": [*WITHHELD, "products"]})
    snap = snapshot(db, narrow, graph_scope="crm_graph")
    assert {c["name"] for c in snap["collections"]} == {"accounts", "owns", "pays"}


def test_named_graphs_lose_withheld_collections():
    snap = snapshot(RecordingDB(), EXCLUDE)
    assert snap["graphs"] == [{"name": "crm_graph"}]  # hr_graph held only withheld collections
    (crm,) = snap["graphs_detailed"]
    assert crm["edge_definitions"] == [
        {"collection": "owns", "from": ["accounts"], "to": ["products"]},
        {"collection": "pays", "from": ["accounts"], "to": ["products"]},
    ]
    assert crm["orphan_collections"] == []


# ── Full analysis, statistics and incremental analysis ────────────────────


def analyzer(cache: AnalysisCache | None = None) -> AgenticSchemaAnalyzer:
    return AgenticSchemaAnalyzer(llm_provider=None, cache=cache if cache is not None else MemoryCache())


def test_a_full_analysis_never_touches_withheld_collections():
    db = RecordingDB()
    result = analyzer().analyze_physical_schema(db, consent=EXCLUDE)
    assert_never_named(db, result.model_dump())
    assert result.metadata.consent == EXCLUDE.provenance()
    stats = result.metadata.statistics
    assert stats is not None and "payroll" not in json.dumps(stats)


@pytest.mark.parametrize("exclusion", ["consent", "exclude_collections"])
def test_statistics_refresh_does_not_count_withheld_collections(exclusion):
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE)
    db = RecordingDB()
    kwargs = {"consent": EXCLUDE} if exclusion == "consent" else {"exclude_collections": WITHHELD}
    result = refresh_statistics(db, prior, **kwargs)
    assert result.metadata.incremental_refresh == "stats_only"
    assert_never_named(db, result.model_dump())


def grow(db: RecordingDB) -> None:
    db.data["accounts"][1].append({"_key": "a2", "_id": "accounts/a2", "name": "Bo"})


def test_full_and_incremental_analysis_withhold_the_same_collections():
    a = analyzer()
    first_db = RecordingDB()
    full = a.analyze_incremental(first_db, consent=EXCLUDE)
    assert full.metadata.incremental_refresh is None
    assert_never_named(first_db, full.model_dump())

    unchanged_db = RecordingDB()
    unchanged = a.analyze_incremental(unchanged_db, prior=full, consent=EXCLUDE)
    assert unchanged.metadata.incremental_refresh == "unchanged"
    assert_never_named(unchanged_db, unchanged.model_dump())

    stats_db = RecordingDB()
    grow(stats_db)
    refreshed = a.analyze_incremental(stats_db, prior=full, consent=EXCLUDE)
    assert refreshed.metadata.incremental_refresh == "stats_only"
    assert_never_named(stats_db, refreshed.model_dump())

    shape_db = RecordingDB()
    shape_db.data["orders"] = (DOCUMENT, [{"_key": "x1", "_id": "orders/x1"}])
    reanalysed = a.analyze_incremental(shape_db, prior=full, consent=EXCLUDE)
    assert reanalysed.metadata.incremental_refresh is None
    assert_never_named(shape_db, reanalysed.model_dump())
    for result in (full, unchanged, refreshed, reanalysed):
        assert result.metadata.consent == EXCLUDE.provenance()


def test_an_unrestricted_prior_is_never_reused():
    a = analyzer()
    legacy = a.analyze_physical_schema(RecordingDB())  # no consent: names payroll
    assert "payroll" in json.dumps(legacy.model_dump())
    db = RecordingDB()
    result = a.analyze_incremental(db, prior=legacy, consent=EXCLUDE)
    assert result.metadata.incremental_refresh is None  # a full run, not "unchanged"
    assert result.metadata.consent == EXCLUDE.provenance()
    assert_never_named(db, result.model_dump())


def test_a_prior_under_another_declaration_is_never_reused():
    a = analyzer()
    prior = a.analyze_physical_schema(RecordingDB(), consent=policy({"tables": ["payroll_links"]}))
    db = RecordingDB()
    result = a.analyze_incremental(db, prior=prior, consent=EXCLUDE)
    assert result.metadata.incremental_refresh is None
    assert_never_named(db, result.model_dump())


@pytest.mark.parametrize(
    "recorded",
    [None, "malformed", ["x"], {"sha256": "0" * 64}, {"sha256": "0" * 64, "revision": 1, "mode": "exclude"}],
    ids=["missing", "string", "list", "partial", "other-sha"],
)
def test_a_prior_with_missing_or_malformed_consent_forces_a_full_run(recorded):
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE).model_dump(by_alias=True)
    prior["metadata"]["consent"] = recorded
    db = RecordingDB()
    result = analyzer().analyze_incremental(db, prior=prior, consent=EXCLUDE)
    assert result.metadata.incremental_refresh is None
    assert result.metadata.consent == EXCLUDE.provenance()
    assert_never_named(db, result.model_dump())


# ── Cache safety ──────────────────────────────────────────────────────────


def test_a_changed_declaration_misses_the_cache():
    cache = MemoryCache()
    a = analyzer(cache)
    assert not a.analyze_physical_schema(RecordingDB(), consent=EXCLUDE).metadata.cache_hit
    assert a.analyze_physical_schema(RecordingDB(), consent=EXCLUDE).metadata.cache_hit
    revised = policy(revision=2)  # same scope, new bytes, new fingerprint
    result = a.analyze_physical_schema(RecordingDB(), consent=revised)
    assert not result.metadata.cache_hit
    assert result.metadata.consent == revised.provenance()
    assert len(cache.entries) == 2


def test_an_unrestricted_cached_result_is_never_served_under_consent():
    cache = MemoryCache()
    a = analyzer(cache)
    a.analyze_physical_schema(RecordingDB())  # cached without consent
    db = RecordingDB()
    result = a.analyze_physical_schema(db, consent=EXCLUDE)
    assert not result.metadata.cache_hit
    assert_never_named(db, result.model_dump())


@pytest.mark.parametrize(
    "tamper",
    [
        lambda e: e["metadata"].pop("consent"),
        lambda e: e["metadata"].update(consent=None),
        lambda e: e["metadata"].update(consent="malformed"),
        lambda e: e["metadata"].update(consent={"sha256": "0" * 64, "revision": 1, "mode": "exclude"}),
        lambda e: e.update(metadata=["not", "a", "mapping"]),
    ],
    ids=["missing", "null", "string", "other-sha", "metadata-not-a-mapping"],
)
def test_a_cached_entry_without_the_same_consent_is_a_miss(tamper):
    cache = MemoryCache()
    a = analyzer(cache)
    a.analyze_physical_schema(RecordingDB(), consent=EXCLUDE)
    ((key, raw),) = cache.entries.items()
    entry = json.loads(raw)
    tamper(entry)
    # Smuggle unrestricted content in: if the entry were trusted, it would be served.
    entry["conceptual_schema"]["entities"].append({"name": "Payroll", "labels": ["Payroll"], "properties": []})
    cache.entries[key] = json.dumps(entry)
    db = RecordingDB()
    result = a.analyze_physical_schema(db, consent=EXCLUDE)
    assert not result.metadata.cache_hit
    assert_never_named(db, result.model_dump())


def test_consent_survives_the_filesystem_cache(tmp_path):
    cache = FilesystemCache(directory=tmp_path)
    a = analyzer(cache)
    a.analyze_physical_schema(RecordingDB(), consent=EXCLUDE)
    (stored,) = tmp_path.glob("*.json")
    assert json.loads(stored.read_text("utf-8"))["metadata"]["consent"] == EXCLUDE.provenance()
    hit = a.analyze_physical_schema(RecordingDB(), consent=EXCLUDE)
    assert hit.metadata.cache_hit
    assert hit.metadata.consent == EXCLUDE.provenance()
    restored = AnalysisResult.model_validate(json.loads(stored.read_text("utf-8")))
    assert restored.metadata.consent == EXCLUDE.provenance()


def test_a_snapshot_taken_without_the_policy_is_refused():
    unrestricted = snapshot_physical_schema(RecordingDB())
    with pytest.raises(ConsentError) as info:
        analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE, _snapshot=unrestricted)
    assert str(info.value) == NOT_APPLIED


# ── Every cache write, sync and async, baseline and LLM ───────────────────


LLM_PAYLOAD = {
    "conceptualSchema": {
        "entities": [
            {"name": "Account", "labels": ["Account"], "properties": []},
            # A model guessing a collection it was never shown must not get it through.
            {"name": "Payroll", "labels": ["Payroll"], "properties": []},
        ],
        "relationships": [],
        "properties": [],
    },
    "physicalMapping": {
        "entities": {
            "Account": {"style": "COLLECTION", "collectionName": "accounts"},
            "Payroll": {"style": "COLLECTION", "collectionName": "payroll"},
        },
        "relationships": {},
    },
    "metadata": {
        "confidence": 0.8,
        "timestamp": "2026-12-03T00:00:00Z",
        "analyzedCollectionCounts": {"documentCollections": 2, "edgeCollections": 2},
        "detectedPatterns": [],
    },
}


class RecordingProvider:
    def __init__(self):
        self.prompts: list[str] = []

    def _answer(self, prompt: str):
        self.prompts.append(prompt)

        class R:
            text = json.dumps(LLM_PAYLOAD)

        return R()

    def generate(self, *, model, system, prompt, timeout_ms):
        return self._answer(prompt)

    async def agenerate(self, *, model, system, prompt, timeout_ms):
        await asyncio.sleep(0)  # let concurrent runs interleave
        return self._answer(prompt)


def llm_analyzer(monkeypatch, cache: AnalysisCache) -> tuple[AgenticSchemaAnalyzer, RecordingProvider]:
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    return AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m", cache=cache), provider


@pytest.mark.parametrize("path", ["baseline-sync", "baseline-async", "llm-sync", "llm-async"])
def test_every_cache_write_records_the_runs_consent(path, monkeypatch):
    cache = MemoryCache()
    if path.startswith("llm"):
        a, provider = llm_analyzer(monkeypatch, cache)
    else:
        a, provider = analyzer(cache), None
    db = RecordingDB()
    if path.endswith("async"):
        result = asyncio.run(a.analyze_physical_schema_async(db, consent=EXCLUDE))
    else:
        result = a.analyze_physical_schema(db, consent=EXCLUDE)
    assert len(cache.writes) == 1
    assert cache.writes[0]["metadata"]["consent"] == EXCLUDE.provenance()
    assert result.metadata.consent == EXCLUDE.provenance()
    assert_never_named(db, result.model_dump(), cache.writes)
    if provider is not None:
        assert provider.prompts and not any("payroll" in p for p in provider.prompts)


@pytest.mark.parametrize("path", ["baseline", "llm"])
def test_a_failed_run_writes_nothing_to_the_cache(path, monkeypatch):
    cache = MemoryCache()
    a = llm_analyzer(monkeypatch, cache)[0] if path == "llm" else analyzer(cache)

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(analyzer_mod, "build_quality_block", fail)
    with pytest.raises(RuntimeError):
        a.analyze_physical_schema(RecordingDB(), consent=EXCLUDE)
    assert cache.entries == {}


# ── Isolation between runs ────────────────────────────────────────────────


def test_concurrent_runs_keep_their_own_policies(monkeypatch):
    a, _ = llm_analyzer(monkeypatch, MemoryCache())
    hide_products = policy({"tables": ["products"]})
    db_payroll, db_products = RecordingDB(), RecordingDB()

    async def both():
        return await asyncio.gather(
            a.analyze_physical_schema_async(db_payroll, consent=EXCLUDE, use_cache=False),
            a.analyze_physical_schema_async(db_products, consent=hide_products, use_cache=False),
        )

    r_payroll, r_products = asyncio.run(both())
    assert r_payroll.metadata.consent == EXCLUDE.provenance()
    assert r_products.metadata.consent == hide_products.provenance()
    assert_never_named(db_payroll, r_payroll.model_dump())
    assert "products" not in db_products.touched_names()
    assert "products" not in json.dumps(r_products.model_dump()["physical_mapping"])
    # The policy is never kept on the analyzer between or during runs.
    assert not any(isinstance(v, ConsentPolicy) for v in vars(a).values())


def test_the_analyzer_never_stores_a_policy():
    source = inspect.getsource(analyzer_mod)
    assert "self.consent" not in source and "self._consent" not in source
