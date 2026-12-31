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
import logging
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import AnalysisCache, FilesystemCache
from schema_analyzer.consent import AMBIGUOUS, NOT_APPLIED, ConsentError, ConsentPolicy, load_consent
from schema_analyzer.incremental import refresh_statistics
from schema_analyzer.sampling import _DRAW, _PROBE
from schema_analyzer.snapshot import _detect_edge_endpoints, _reads_for, snapshot_physical_schema
from schema_analyzer.types import AnalysisResult

from .test_snapshot_golden import _allowed_values_like_aql, _count_attributes_like_aql, _primary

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


def answer_attribute_read(query: str, bv: dict[str, Any], docs: list[dict[str, Any]]) -> list[Any] | None:
    """Rows for the snapshot's attribute reads over *docs*, as the server computes them
    (the counting pass, the type-field probe, allowed values, the label-list check);
    ``None`` for any other query. A fake that answers none of them would let every
    attribute-level assertion pass on an empty snapshot."""
    if "keys" in bv:
        docs = [d for d in docs if d.get("_key") in set(bv["keys"])]
    field = bv.get("field")
    if "val" in bv:
        docs = [d for d in docs if _primary(d.get(field)) == bv["val"]]
    if "FOR k IN ATTRIBUTES(d) RETURN [k," in query:
        n = bv.get("maxLen", 64)
        return [
            [[k, v if isinstance(v, str) and len(v) <= n else None] for k, v in d.items()] for d in docs[: bv.get("n")]
        ]
    if "PUSH(ATTRIBUTES(d), null)" in query:
        return _count_attributes_like_aql(docs[: bv.get("lim")], field, bv.get("elems", 50))
    if "INTO g = {v: val, n}" in query:
        return _allowed_values_like_aql(docs[: bv.get("lim")], field, bv["skip"], bv.get("elems", 50), bv["maxValues"])
    if "FILTER IS_ARRAY(d[@field]) LIMIT 1 RETURN true" in query:
        return [True] if any(isinstance(d.get(field), list) for d in docs) else []
    return None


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
        attribute_rows = answer_attribute_read(query, bv, docs)
        if query == _PROBE:  # COLLECTION_SAMPLE exists only where a test says so
            rows: list[Any] = [True] if db.random_sampling else []
        elif query == _DRAW:
            rows = [[d["_key"] for d in docs[: bv["n"]]]]
        elif attribute_rows is not None:
            rows = attribute_rows
        elif query.startswith("RETURN LENGTH(@@c)"):
            rows = [len(docs)]
        elif "COLLECT WITH COUNT INTO c" in query:
            rows = [0]
        elif "COLLECT fromCol" in query:
            pairs = sorted({(d["_from"].split("/")[0], d["_to"].split("/")[0]) for d in docs})
            rows = [{"fromCollection": f, "toCollection": t} for f, t in pairs]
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
        # Whether the server has COLLECTION_SAMPLE (ArangoDB 4.0): random sampling.
        self.random_sampling = False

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
    # A refresh takes the prior's own consent; ``exclude_collections`` alone has none.
    consent = EXCLUDE if exclusion == "consent" else None
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=consent)
    db = RecordingDB()
    kwargs: dict[str, Any] = {"consent": EXCLUDE} if consent else {"exclude_collections": WITHHELD}
    result = refresh_statistics(db, prior, **kwargs)
    assert result.metadata.incremental_refresh == "stats_only"
    if consent:
        assert_never_named(db, result.model_dump())
    else:  # the unrestricted prior's own mapping names them; the refresh must not read them
        assert_never_named(db)


def _refused_before_any_access(prior: Any, consent: ConsentPolicy | None) -> None:
    db = RecordingDB()
    with pytest.raises(ConsentError) as err:
        refresh_statistics(db, prior, consent=consent)
    assert str(err.value) == NOT_APPLIED
    assert db.touched == [] and db.queries == []


def test_statistics_refresh_refuses_a_prior_under_another_declaration():
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=policy({"tables": ["payroll_links"]}))
    _refused_before_any_access(prior, EXCLUDE)


def test_statistics_refresh_refuses_an_unrestricted_prior_under_consent():
    prior = analyzer().analyze_physical_schema(RecordingDB())  # names payroll
    _refused_before_any_access(prior, EXCLUDE)


def test_statistics_refresh_refuses_a_consented_prior_without_consent():
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE)
    _refused_before_any_access(prior, None)


@pytest.mark.parametrize(
    "recorded",
    ["malformed", ["x"], {"sha256": "0" * 64}, {"sha256": "0" * 64, "revision": 1, "mode": "exclude"}],
    ids=["string", "list", "partial", "other-sha"],
)
def test_statistics_refresh_refuses_a_malformed_prior_consent(recorded):
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE).model_dump(by_alias=True)
    prior["metadata"]["consent"] = recorded
    _refused_before_any_access(prior, EXCLUDE)


@pytest.mark.parametrize("dropped", ["timestamp", "confidence"])
def test_statistics_refresh_refuses_a_prior_whose_metadata_loses_its_consent(dropped):
    # The record matches, but the rest of the metadata is incomplete, so coerce_prior
    # rebuilds it without consent: a refresh would emit an unconsented result, which a
    # later unrestricted refresh would then accept.
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE).model_dump(by_alias=True)
    del prior["metadata"][dropped]
    assert prior["metadata"]["consent"] == EXCLUDE.provenance()
    _refused_before_any_access(prior, EXCLUDE)


@pytest.mark.parametrize("by_alias", [True, False], ids=["camel", "snake"])
def test_statistics_refresh_keeps_a_well_formed_prior_s_consent(by_alias):
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=EXCLUDE).model_dump(by_alias=by_alias)
    db = RecordingDB()
    result = refresh_statistics(db, prior, consent=EXCLUDE)
    assert result.metadata.incremental_refresh == "stats_only"
    assert result.metadata.consent == EXCLUDE.provenance()
    assert_never_named(db, result.model_dump())


@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["unrestricted", "same-declaration"])
def test_statistics_refresh_runs_under_the_prior_s_own_consent(consent):
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=consent)
    db = RecordingDB()
    result = refresh_statistics(db, prior, consent=consent)
    assert result.metadata.incremental_refresh == "stats_only"
    assert result.metadata.consent == (consent.provenance() if consent is not None else None)
    assert db.queries  # the control: a matching prior is refreshed, not refused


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


# ── Qualified collection names (ADR-0008 D1, amended 2026-12-04) ──────────


@pytest.mark.parametrize(
    ("declared", "collection", "offered"),
    [
        ("public.payroll", "payroll", False),  # the collection ends the declared name
        ("public.payroll", "public.payroll", False),
        ("public.payroll", "db.public.payroll", False),  # the declared name ends the collection
        ("db.public.payroll", "public.payroll", False),  # qualified more than once
        ("payroll", "crm.payroll", False),
        ("PUBLIC.Payroll", "payroll", False),  # folded as every name is
        ("sales.payroll", "crm.payroll", True),  # only the last part is shared
        ("payroll", "xpayroll", True),  # whole segments, never part of one
        ("payroll", "payroll_links", True),
        ("public.payroll", "accounts", True),
    ],
)
def test_exclude_mode_matches_whole_segment_suffixes(declared, collection, offered):
    p = policy({"tables": [declared]})
    assert p.allows_collection(collection) is offered


@pytest.mark.parametrize(
    ("declared", "collection", "offered"),
    [
        ("public.payroll", "payroll", False),  # allow mode is unchanged: no widening
        ("public.payroll", "db.public.payroll", False),
        ("public.payroll", "crm.payroll", False),
        ("public.payroll", "public.payroll", True),
        ("payroll", "crm.payroll", True),  # a declared name may be the last part
        ("payroll", "payroll", True),
    ],
)
def test_allow_mode_keeps_its_matching(declared, collection, offered):
    p = policy({"tables": [declared]}, mode="allow")
    assert p.allows_collection(collection) is offered


def test_exclude_mode_matches_columns_keys_the_same_way():
    p = policy({"columns": {"public.accounts": ["tax_id"]}})
    assert p.allows_attribute("accounts", "tax_id") is False
    assert p.allows_attribute("accounts", "email") is True  # control
    assert p.allows_attribute("crm.accounts", "tax_id") is True  # another stated qualifier


def test_allow_mode_columns_keys_do_not_widen():
    p = policy({"columns": {"public.accounts": ["email"]}}, mode="allow")
    assert p.allows_attribute("accounts", "email") is False
    assert p.allows_attribute("public.accounts", "email") is True  # control


def test_a_qualified_exclusion_withholds_a_dotted_collection_before_it_is_touched():
    # Collection names may hold dots where the server allows extended names.
    data = database_data()
    data["crm.payroll"] = (DOCUMENT, [{"_key": "q1", "_id": "crm.payroll/q1", "salary": "SECRET-SALARY"}])
    db = RecordingDB(data)
    snap = snapshot(db, policy({"tables": ["payroll", "payroll_links"]}))
    assert "crm.payroll" not in db.touched_names()
    assert "SECRET" not in json.dumps(db.returned) and "crm.payroll" not in json.dumps(snap)
    assert {c["name"] for c in snap["collections"]} == OFFERED  # control: the rest is read


# ── Random sampling starts only on offered collections ────────────────────


def test_random_sampling_never_probes_or_draws_a_withheld_collection():
    data = database_data()
    # Sorted first, so a sampler started before the consent filter would probe it.
    data["aaa_payroll"] = (DOCUMENT, [{"_key": "z1", "_id": "aaa_payroll/z1", "salary": "SECRET-SALARY"}])
    db = RecordingDB(data)
    db.random_sampling = True
    consent = policy({"tables": ["payroll", "payroll_links", "aaa_payroll"]})
    snap = snapshot(db, consent)
    sampler_reads = [bv["@c"] for q, bv in db.queries if q in (_PROBE, _DRAW)]
    assert sampler_reads and set(sampler_reads) <= OFFERED  # it ran, on offered collections only
    assert next(bv["@c"] for q, bv in db.queries if q == _PROBE) == "accounts"
    assert snap["sampling"]["method"] == "random"
    assert_never_named(db, snap)
    assert "aaa_payroll" not in db.touched_names()


SAMPLER_ERROR = "COLLECTION_SAMPLE failed near payroll SECRET-SALARY"


class _FailingSampleAQL(RecordingAQL):
    """Fails the random sample's probe or its draws with a message naming withheld data."""

    def __init__(self, db: RecordingDB, fail: str):
        super().__init__(db)
        self._fail = fail

    def execute(self, query: str, bind_vars: dict[str, Any] | None = None):
        if query == self._fail:
            self._db.queries.append((query, dict(bind_vars or {})))
            raise RuntimeError(SAMPLER_ERROR)
        return super().execute(query, bind_vars)


@pytest.mark.parametrize("fail", ["probe", "draw"])
@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["none", "consent"])
def test_a_failing_random_sample_is_described_by_its_type_under_consent(fail, consent, caplog):
    caplog.set_level(logging.DEBUG)
    db = RecordingDB()
    db.random_sampling = True
    db.aql = _FailingSampleAQL(db, _PROBE if fail == "probe" else _DRAW)
    snap = snapshot(db, consent)
    assert any(q == (_PROBE if fail == "probe" else _DRAW) for q, _ in db.queries)  # control: it failed
    out = caplog.text + json.dumps(snap, default=str)
    if consent is None:
        assert SAMPLER_ERROR in caplog.text  # diagnostics without consent are unchanged
    else:
        assert "RuntimeError" in caplog.text
        assert "SECRET" not in out and "payroll" not in out
        assert_never_named(db, snap)


PROBE_ERROR = "AQL failed near payroll SECRET-SALARY"


def _raise_probe_error(*args, **kwargs):
    raise RuntimeError(PROBE_ERROR)


@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["none", "consent"])
def test_a_failing_fingerprint_probe_is_logged_by_its_type_under_consent(consent, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(analyzer_mod, "fingerprint_physical_shape", _raise_probe_error)
    analyzer().analyze_physical_schema(RecordingDB(), consent=consent)
    assert "shape/counts fingerprint probe failed" in caplog.text  # control: the probe failed
    if consent is None:
        assert PROBE_ERROR in caplog.text
    else:
        assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text and "payroll" not in caplog.text


@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["none", "consent"])
def test_a_failing_stats_only_refresh_is_logged_by_its_type_under_consent(consent, monkeypatch, caplog):
    import schema_analyzer.incremental as incremental_mod

    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=consent)
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(incremental_mod, "compute_statistics", _raise_probe_error)
    result = refresh_statistics(RecordingDB(), prior, consent=consent)
    assert result.metadata.incremental_refresh == "stats_only"  # control: it degraded, not failed
    assert "stats-only refresh failed to compute statistics" in caplog.text
    if consent is None:
        assert PROBE_ERROR in caplog.text
    else:
        assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text and "payroll" not in caplog.text


# ── LPG endpoint types: DOCUMENT() reads the stored vertex ────────────────


class _EndpointTypesAQL(RecordingAQL):
    """Answers the LPG endpoint query as the server does: DOCUMENT() returns the stored
    endpoint vertex, unprojected, and the query groups by its raw type value."""

    def execute(self, query: str, bind_vars: dict[str, Any] | None = None):
        db, bv = self._db, dict(bind_vars or {})
        if "COLLECT relType" in query and "fromCol = PARSE_IDENTIFIER(e._from)" in query:  # name fallback
            db.queries.append((query, bv))
            edges = db.data[bv["@ec"]][1]
            rows = [
                {"relType": e.get(bv["relField"]), "fromCol": e["_from"].split("/")[0], "toCol": e["_to"].split("/")[0]}
                for e in edges
            ]
            db.returned.extend(copy.deepcopy(rows))
            return iter(rows)
        if "LET fromDoc = DOCUMENT(e._from)" not in query:
            return super().execute(query, bind_vars)
        db.queries.append((query, bv))
        by_id = {d["_id"]: d for _, docs in db.data.values() for d in docs if "_id" in d}
        f, rel = bv["nodeTypeField"], bv["relField"]
        rows = [
            {
                "relType": e.get(rel),
                "fromType": by_id.get(e["_from"], {}).get(f),
                "toType": by_id.get(e["_to"], {}).get(f),
            }
            for e in db.data[bv["@ec"]][1]
        ]
        db.returned.extend(copy.deepcopy(rows))
        return iter(rows)


def _people_db() -> RecordingDB:
    # ``kind`` holds short strings, except in one vertex, where it is an object holding a
    # value the owner withholds (``kind.secret``).
    data: dict[str, tuple[int, list[dict[str, Any]]]] = {
        "people": (
            DOCUMENT,
            [
                {"_key": "p1", "_id": "people/p1", "kind": "Person"},
                {"_key": "p2", "_id": "people/p2", "kind": {"label": "Person", "secret": "SECRET-KIND"}},
            ],
        ),
        "knows": (EDGE, [{"_key": "k1", "_id": "knows/k1", "_from": "people/p1", "_to": "people/p2", "rel": "KNOWS"}]),
    }
    db = RecordingDB(data, graphs={})
    db.aql = _EndpointTypesAQL(db)
    return db


def _endpoint_types(db: RecordingDB, consent: ConsentPolicy | None) -> dict[str, Any]:
    reads = (
        _reads_for(consent, "knows", True, {"people", "knows"})
        if consent is not None
        else _reads_for(None, "", True, ())
    )
    return _detect_edge_endpoints(
        db, "knows", rel_type_field="rel", doc_type_info={"people": ("kind", {"Person"})}, reads=reads
    )


def test_endpoint_types_never_read_a_type_field_holding_a_withheld_attribute():
    db = _people_db()
    result = _endpoint_types(db, policy({"columns": {"people": ["kind.secret"]}}))
    assert not any("DOCUMENT(" in q for q, _ in db.queries)  # refused before the stored vertex is read
    assert "SECRET" not in json.dumps(db.returned) and "SECRET" not in json.dumps(result)
    # The collection-name fallback still resolves the relationship's endpoints.
    assert result["collections_by_relation"] == {
        "KNOWS": {"from_collections": ["people"], "to_collections": ["people"]}
    }


def test_endpoint_types_still_read_a_type_field_with_nothing_withheld_under_it():
    db = _people_db()
    db.data["people"][1][1]["kind"] = "Person"  # control: scalar everywhere, nothing withheld beneath
    result = _endpoint_types(db, policy({"columns": {"people": ["email"]}}))
    assert any("DOCUMENT(" in q for q, _ in db.queries)
    assert result["entity_types_by_relation"]


@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["none", "consent"])
def test_a_prior_that_cannot_be_carried_forward_is_logged_by_its_type_under_consent(consent, caplog):
    # A prior's consent record is three public values; a caller can attach it to rows
    # that name anything. Rows that cannot be merged are quoted by the merge's error.
    prior = analyzer().analyze_physical_schema(RecordingDB(), consent=consent).model_dump(by_alias=True)
    rel = {"type": "OWNS", "fromEntity": "Account", "toEntity": "Account"}
    prior["conceptual_schema"]["relationships"] = [
        {**rel, "properties": [{"name": "salary", "type": "string", "description": "SECRET-SALARY"}]},
        {**rel, "properties": [{"name": "salary", "type": "integer"}]},
    ]
    caplog.set_level(logging.DEBUG)
    result = analyzer().analyze_incremental(RecordingDB(), prior=prior, consent=consent)
    assert result.metadata.incremental_refresh is None  # control: it fell back to a full analysis
    assert "Prior analysis cannot be carried forward" in caplog.text
    if consent is None:
        assert "SECRET-SALARY" in caplog.text  # diagnostics without consent are unchanged
    else:
        assert "SchemaAnalyzerError" in caplog.text and "SECRET" not in caplog.text and "salary" not in caplog.text


def _server_type_stats(docs: list[dict[str, Any]], field: str, consent: ConsentPolicy | None, name: str):
    """What the default type-field query returns for *docs*: the projected values grouped,
    ``SORT cnt DESC``, the top ``SAMPLE_VALUE_TOP_K``. Equal counts may come in any order,
    so each order of the tied groups is returned."""
    from schema_analyzer.defaults import SAMPLE_VALUE_TOP_K

    from .test_consent_attributes import offered_document

    offered = [offered_document(consent, name, d) if consent is not None else d for d in docs]
    groups: dict[str, dict[str, Any]] = {}
    for d in offered:
        v = d.get(field)
        if v is not None:
            groups.setdefault(json.dumps(v, sort_keys=True), {"value": v, "count": 0})["count"] += 1
    ranked = sorted(groups.values(), key=lambda g: -g["count"])
    orders = [ranked, [*sorted(ranked[:-1], key=lambda g: str(g["value"]), reverse=True), ranked[-1]]]
    return [(order[:SAMPLE_VALUE_TOP_K], len(groups)) for order in orders]


@pytest.mark.parametrize("name", ["people", "staff"])
def test_the_live_endpoint_seed_selects_kind_as_the_type_field(name):
    # Offline evidence that the live case reaches the DOCUMENT() path: the production
    # rules pick ``kind`` from what the server computes for this seed.
    from schema_analyzer.type_detection import _detect_candidate_type_fields, _pick_best_type_field

    from .integration.test_consent_live import lpg_seed

    docs = lpg_seed()[name]
    consent = policy({"columns": {"people": ["kind.secret"]}})
    probe = {k: v for d in docs[:1000] for k, v in d.items() if isinstance(v, str)}
    assert "kind" in _detect_candidate_type_fields(probe)
    for top, distinct in _server_type_stats(docs, "kind", consent, name):
        entry = {
            "candidate_type_fields": ["kind"],
            "sample_field_value_counts": {"kind": top},
            "sample_field_distinct_counts": {"kind": distinct},
            "count": len(docs),
        }
        assert all(isinstance(g["value"], str) for g in top)  # the object ranks outside the top-K
        assert _pick_best_type_field(entry) == "kind"


# ── The live tests' query recorder ───────────────────────────────────────


class _WrapperDB:
    """python-arango's shape: ``aql`` builds a new ``AQL`` object on every access."""

    @property
    def aql(self):
        from arango.aql import AQL

        return AQL.__new__(AQL)


def test_patching_one_aql_wrapper_records_nothing(monkeypatch):
    from arango.aql import AQL

    monkeypatch.setattr(AQL, "execute", lambda self, query, bind_vars=None, **kw: iter([query]))
    db, seen = _WrapperDB(), []
    monkeypatch.setattr(db.aql, "execute", lambda query, bind_vars=None, **kw: seen.append(query) or iter([]))
    list(db.aql.execute("Q1"))  # a fresh wrapper: the old live pattern never sees it
    assert seen == []


def test_the_live_recorder_records_every_aql_wrapper_without_reentering(monkeypatch):
    from arango.aql import AQL

    from .integration.test_consent_live import _record

    monkeypatch.setattr(AQL, "execute", lambda self, query, bind_vars=None, **kw: iter([f"row of {query}"]))
    db = _WrapperDB()
    queries, returned = _record(db, monkeypatch)
    assert list(db.aql.execute("Q2", bind_vars={"@c": "a"})) == ["row of Q2"]  # forwarded, no recursion
    assert list(db.aql.execute("Q3")) == ["row of Q3"]
    assert [q for q, _ in queries] == ["Q2", "Q3"] and returned == ["row of Q2", "row of Q3"]
    assert queries[0][1] == {"@c": "a"}
