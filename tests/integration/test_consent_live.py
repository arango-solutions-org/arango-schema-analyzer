"""Consent projections on a real ArangoDB (issue #70).

The unit tests prove every query carries the projection; this proves the projection's
AQL does what it promises on a real server: the offered document equals the one
``allows_attribute`` describes, nothing withheld comes back from any query of a full
analysis, and the cost of projecting is measured (reported, not compared; each timed
query has a budget).
"""

from __future__ import annotations

import contextlib
import json
import statistics
import sys
import time

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.consent import RAW_DOC, load_consent
from schema_analyzer.snapshot import snapshot_physical_schema
from schema_analyzer.type_detection import _pick_best_type_field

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
    queries, returned = _record(db, monkeypatch)
    result = AgenticSchemaAnalyzer(llm_provider=None).analyze_physical_schema(
        db,
        consent=policy,
        use_cache=False,
        nested_field_depth=3,
        include_samples_in_snapshot=True,
        sample_limit_per_collection=10,
    )
    assert queries and returned  # the recorder saw the analysis; absence below means something
    assert any(RAW_DOC in q for q, _ in queries)  # and a projected read of accounts ran
    text = json.dumps(returned, default=str) + json.dumps(result.model_dump(), default=str)
    for secret in (*SECRETS, "payroll", "tax_id", "Tax_ID"):
        assert secret not in text, secret


#: Seconds the server may spend on one timed query before it kills it: well under the
#: client's read timeout, so a slow projection fails here as itself. The projection runs
#: in about a second on ArangoDB 3.12; folding every name through the table took minutes.
PROJECTION_BUDGET = 20
RUNS = 3


def median_seconds(run) -> float:
    run()  # warm-up: plan caches, collection pages
    times = []
    for _ in range(RUNS):
        started = time.perf_counter()
        run()
        times.append(time.perf_counter() - started)
    return statistics.median(times)


def test_projection_cost_is_measured(seeded, capsys):
    """Reported, not compared: the plain and projected reads of 5,004 documents, and the
    server folding check an analysis runs once, apart. Each read has a budget."""
    from schema_analyzer.snapshot import _unsafe_fold_characters

    db_name, db = seeded
    db.collection("accounts").insert_many(
        [{"name": f"n{i}", "tax_id": "SECRET-TAX", "address": {"street": "s", "city": "c"}} for i in range(5000)]
    )
    policy = load_consent(
        declaration(db_name, "exclude", {"columns": {"accounts": ["tax_id", "address.street"]}}),
        expected_source_id=f"arango:{db_name}",
    )
    expr, binds = policy.projection("accounts")

    def read(query: str, bind_vars: dict) -> None:
        rows = list(db.aql.execute(query, bind_vars=bind_vars, max_runtime=PROJECTION_BUDGET))
        assert len(rows) == len(DOCS) + 5000

    plain = median_seconds(lambda: read("FOR d IN accounts RETURN d", {}))
    projected = median_seconds(lambda: read(f"FOR {RAW_DOC} IN accounts RETURN {expr}", binds))
    check = median_seconds(lambda: _unsafe_fold_characters(db))
    with capsys.disabled():
        print(
            f"\nconsent over {len(DOCS) + 5000} documents, median of {RUNS}: plain read {plain:.3f}s, "
            f"projected read {projected:.3f}s; server folding check {check:.3f}s (once per analysis)"
        )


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


#: Type labels for the endpoint-type case. Twenty, each on three vertices: the type-field
#: pass keeps the top ``SAMPLE_VALUE_TOP_K`` (20) values by count, so the one object value
#: (count 1) ranks 21st, outside them, and ``kind`` is still picked as a type field.
LPG_LABELS = [f"Kind{chr(65 + i)}" for i in range(20)]


def lpg_seed() -> dict[str, list[dict]]:
    """``people``/``knows``: ``kind`` is a label everywhere but one vertex, where it is an
    object holding a withheld value. ``staff``/``manages``: the same shape with nothing
    withheld (the positive control). Edges carry a two-valued ``type``."""

    def vertices(prefix: str) -> list[dict]:
        return [{"_key": f"{prefix}{i}", "kind": LPG_LABELS[i // 3]} for i in range(3 * len(LPG_LABELS))]

    def edges(collection: str, prefix: str) -> list[dict]:
        return [
            {
                "_from": f"{collection}/{prefix}{i}",
                "_to": f"{collection}/{prefix}{i + 1}",
                "type": ("KNOWS", "LIKES")[i % 2],
            }
            for i in range(40)
        ]

    people = [*vertices("p"), {"_key": "px", "kind": {"label": "KindA", "secret": "SECRET-KIND"}}]
    knows = [*edges("people", "p"), {"_from": "people/p0", "_to": "people/px", "type": "KNOWS"}]
    return {"people": people, "staff": vertices("s"), "knows": knows, "manages": edges("staff", "s")}


def test_endpoint_types_never_return_a_type_field_holding_a_withheld_attribute(fresh_database, monkeypatch):
    # The main seed has no labelled-property-graph type field, so endpoint types are
    # resolved through DOCUMENT() only here.
    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_consent_lpg"
    db = fresh_database(db_name)
    for name, docs in lpg_seed().items():
        db.create_collection(name, edge=name in ("knows", "manages")).insert_many(docs)
    policy = load_consent(
        declaration(db_name, "exclude", {"columns": {"people": ["kind.secret"]}}),
        expected_source_id=f"arango:{db_name}",
    )
    queries, returned = _record(db, monkeypatch)
    snap = snapshot_physical_schema(db, consent=policy)
    assert queries and returned  # the recorder saw the snapshot
    entries = {c["name"]: c for c in snap["collections"]}
    lookups = {bv.get("@ec") for q, bv in queries if "DOCUMENT(e._from)" in q}

    # The fixture reaches the path: kind is the picked type field of both vertex
    # collections, and the edges have theirs.
    assert _pick_best_type_field(entries["people"]) == "kind"
    assert _pick_best_type_field(entries["staff"]) == "kind"
    assert _pick_best_type_field(entries["knows"], is_edge=True) == "type"
    # The object value ranks outside the kept labels, in overflow, projected (no secret).
    assert all(isinstance(g["value"], str) for g in entries["people"]["sample_field_value_counts"]["kind"])
    assert {"value": {"label": "KindA"}, "count": 1} in entries["people"]["sample_field_value_overflow"]["kind"]
    # Negative: the DOCUMENT() lookup over people is never issued, and nothing withheld
    # comes back from any query or reaches the snapshot.
    assert "knows" not in lookups
    assert "SECRET-KIND" not in json.dumps(returned, default=str) + json.dumps(snap, default=str)
    # The collection-name fallback still resolves knows.
    assert entries["knows"]["edge_endpoints"]["collections_by_relation"]
    # Positive control: staff's kind holds nothing withheld, so DOCUMENT() runs and
    # resolves its entity types.
    assert "manages" in lookups
    assert entries["manages"]["edge_endpoints"]["entity_types_by_relation"]


# ── Live cases for the remaining consent paths ────────────────────────────


def _record(db, monkeypatch) -> tuple[list, list]:
    """Every query sent through python-arango's AQL wrapper and every row returned.

    ``db.aql`` builds a new ``AQL`` object on each access, so patching one instance
    records nothing; the class method is patched instead, forwarding to the original
    unbound ``AQL.execute`` (through ``db.aql.execute`` it would re-enter itself). Every
    caller asserts the recording is non-empty, so a recorder that misses goes red.
    """
    from arango.aql import AQL

    queries: list = []
    returned: list = []
    original = AQL.execute

    def recording(self, query, bind_vars=None, **kwargs):
        rows = list(original(self, query, bind_vars=bind_vars, **kwargs))
        queries.append((query, dict(bind_vars or {})))
        returned.extend(rows)
        return iter(rows)

    monkeypatch.setattr(AQL, "execute", recording)
    return queries, returned


def _policy(db_name: str, scope: dict):
    return load_consent(declaration(db_name, "exclude", scope), expected_source_id=f"arango:{db_name}")


def _bound_collections(queries: list) -> set:
    return {bv.get(k) for _, bv in queries for k in ("@c", "@ec", "@edges", "@from", "@localCollection") if bv.get(k)}


@pytest.mark.parametrize(
    "declared, withheld, offered",
    [
        (["payroll"], {"payroll", "crm.payroll", "sales.payroll"}, {"crm.accounts"}),
        # Whole segments, either name a suffix of the other; another stated qualifier is not matched.
        (["crm.payroll"], {"payroll", "crm.payroll"}, {"sales.payroll", "crm.accounts"}),
    ],
)
def test_qualified_exclusions_withhold_dotted_collections(fresh_database, monkeypatch, declared, withheld, offered):
    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_consent_dots"
    db = fresh_database(db_name)
    try:
        db.create_collection("crm.payroll")
    except Exception as exc:  # noqa: BLE001 - the server's naming mode decides
        pytest.skip(f"server refuses a dot in a collection name (extended names off): {type(exc).__name__}")
    # One marker per collection: a withheld collection's must never come back, and an
    # offered collection's must, which proves its rows were read.
    markers = {"crm.payroll": "ROW-CRM-PAYROLL", "payroll": "ROW-PAYROLL", "sales.payroll": "ROW-SALES-PAYROLL"}
    markers["crm.accounts"] = "ROW-CRM-ACCOUNTS"
    db.collection("crm.payroll").insert({"_key": "x", "note": markers["crm.payroll"]})
    for name in ("payroll", "sales.payroll", "crm.accounts"):
        db.create_collection(name).insert({"_key": "k", "note": markers[name]})
    # Reachable: without a declaration every one of them is read.
    unrestricted = {c["name"] for c in snapshot_physical_schema(db)["collections"]}
    assert withheld | offered <= unrestricted
    queries, returned = _record(db, monkeypatch)
    snap = snapshot_physical_schema(db, consent=_policy(db_name, {"tables": declared}))
    assert {c["name"] for c in snap["collections"]} == offered
    assert queries and returned  # the recorder saw the snapshot
    assert not _bound_collections(queries) & withheld
    rows, out = json.dumps(returned, default=str), json.dumps(snap, default=str)
    for name in withheld:
        assert markers[name] not in rows + out, name
    for name in offered:
        assert markers[name] in rows, name  # control: the offered rows were read


def test_denormalization_is_never_measured_over_a_withheld_nested_attribute(fresh_database, monkeypatch):
    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_consent_vci"
    db = fresh_database(db_name)
    users = [{"_key": f"u{i}", "region": "EU", "tier": {"level": "gold", "secret": "SECRET-TIER"}} for i in range(5)]
    db.create_collection("users").insert_many(users)
    db.create_collection("follows", edge=True).insert_many(
        [
            {"_from": f"users/u{i}", "_to": f"users/u{i + 1}", "region": "EU", "tier": users[i + 1]["tier"]}
            for i in range(4)
        ]
    )

    def probed(consent) -> tuple[set, str]:
        queries, returned = _record(db, monkeypatch)
        result = AgenticSchemaAnalyzer(llm_provider=None, measure_denormalization=True).analyze_physical_schema(
            db, consent=consent, use_cache=False
        )
        fields = {bv["field"] for q, bv in queries if "DOCUMENT(e[@side])" in q}
        monkeypatch.undo()
        return fields, json.dumps(returned, default=str) + json.dumps(result.model_dump(), default=str)

    fields, _ = probed(None)
    assert {"region", "tier"} <= fields  # reachable: both are measured without a declaration
    fields, text = probed(_policy(db_name, {"columns": {"users": ["tier.secret"]}}))
    assert "region" in fields  # control: an offered field is still measured
    assert "tier" not in fields  # the stored object holds the withheld secret
    assert "SECRET-TIER" not in text


def test_fk_and_declared_reference_probes_never_compare_a_parent_of_a_withheld_attribute(fresh_database, monkeypatch):
    from schema_analyzer.consent import REFERENCE_REFUSED
    from schema_analyzer.declared_references import DeclaredReferenceError
    from schema_analyzer.fk_sampler import ArangoValueSampler

    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_consent_fk"
    db = fresh_database(db_name)
    db.create_collection("products").insert_many([{"_key": "p1"}, {"_key": "p2"}])
    db.create_collection("orders").insert_many(
        [{"_key": f"o{i}", "product_id": "p1", "address": {"street": "SECRET-ORDER", "city": "Oslo"}} for i in range(3)]
    )
    policy = _policy(db_name, {"columns": {"orders": ["address.street"]}})

    # FK sampler. Reachable: without a declaration the parent is probed.
    queries, _ = _record(db, monkeypatch)
    ArangoValueSampler(db)("orders", "address", "products", "_key")
    assert queries
    monkeypatch.undo()
    queries, returned = _record(db, monkeypatch)
    sampler = ArangoValueSampler(db, consent=policy)
    assert sampler("orders", "address", "products", "_key") is None and queries == []
    assert sampler("orders", "product_id", "products", "_key") == pytest.approx(1.0)  # control
    assert "SECRET-ORDER" not in json.dumps(returned, default=str)
    monkeypatch.undo()

    def declared(attribute: str) -> AgenticSchemaAnalyzer:
        ref = {"fromCollection": "orders", "attribute": attribute, "toCollection": "products", "toAttribute": "_key"}
        return AgenticSchemaAnalyzer(llm_provider=None, declared_references={"references": [ref]})

    # Declared references. Reachable: without a declaration the parent is verified.
    queries, _ = _record(db, monkeypatch)
    with contextlib.suppress(DeclaredReferenceError):  # it does not hold; it was queried
        declared("address").analyze_physical_schema(db, use_cache=False)
    assert any("@from" in bv for _, bv in queries)
    monkeypatch.undo()
    queries, _ = _record(db, monkeypatch)
    with pytest.raises(DeclaredReferenceError) as info:
        declared("address").analyze_physical_schema(db, consent=policy, use_cache=False)
    assert str(info.value) == REFERENCE_REFUSED and not any("@from" in bv for _, bv in queries)
    monkeypatch.undo()
    queries, _ = _record(db, monkeypatch)
    declared("product_id").analyze_physical_schema(db, consent=policy, use_cache=False)  # control: it holds
    assert any("@from" in bv for _, bv in queries)


def _server_rows(db, aql: str, binds: dict) -> list:
    return list(db.aql.execute(aql, bind_vars=binds, max_runtime=300))


#: The outside-blocks scan, in batches of this many 256-code-point blocks, each bounded.
LOWER_SCAN_BATCH_BLOCKS = 256
LOWER_SCAN_BATCH_SECONDS = 50  # under the client's 60s read timeout


def test_the_server_lower_cases_nothing_outside_the_checked_blocks(seeded):
    # The parity check reads the server's LOWER only over the blocks the table folds in; a
    # server that lower-cases a character elsewhere would fold a name the table does not,
    # and no fail-closed check covers it: any such character is a finding.
    from schema_analyzer.consent import fold_parity_blocks
    from schema_analyzer.snapshot import _FOLD_DETAIL_AQL

    _, db = seeded
    checked = {lo for lo, _ in fold_parity_blocks()}
    outside = [
        [b * 256, b * 256 + 255] for b in range(0x110000 // 256) if b * 256 not in checked and not 0xD8 <= b <= 0xDF
    ]
    batches = [outside[k : k + LOWER_SCAN_BATCH_BLOCKS] for k in range(0, len(outside), LOWER_SCAN_BATCH_BLOCKS)]
    lowered: list = []
    elapsed: list[float] = []
    for batch in batches:
        start = time.perf_counter()
        # A failed or timed-out batch raises: the scan is then incomplete, never a pass.
        rows = list(db.aql.execute(_FOLD_DETAIL_AQL, bind_vars={"blocks": batch}, max_runtime=LOWER_SCAN_BATCH_SECONDS))
        elapsed.append(time.perf_counter() - start)
        lowered.extend(rows)
    assert len(elapsed) == len(batches)  # every batch answered
    print(
        f"\nLOWER scan: {len(outside)} blocks in {len(batches)} batches, "
        f"{sum(elapsed):.1f}s total, slowest batch {max(elapsed):.1f}s"
    )
    assert lowered == [], [f"U+{int(cp):04X} -> {''.join(f'U+{ord(x):04X}' for x in lc)}" for cp, lc in lowered]


#: The in-query fold check, in batches of this many 256-code-point blocks, each bounded.
FOLD_SCAN_BATCH_BLOCKS = 1
FOLD_SCAN_BATCH_SECONDS = 50  # under the client's 60s read timeout


def test_the_in_query_fold_folds_as_the_declaration_or_the_character_is_withheld(seeded):
    # The projection's own fold (_AQL_FOLD_LETS: quote removal, LOWER, the code-point table
    # lookup) on every character of the checked blocks, against the declaration's fold
    # (_fold). Any character where they differ must be one the parity check withholds;
    # one it does not is a finding, listed in full.
    from schema_analyzer.consent import _AQL_FOLD_LETS, _fold, fold_parity_blocks, fold_table, unsafe_characters
    from schema_analyzer.snapshot import _EACH_CHARACTER, _FOLD_DETAIL_AQL

    _, db = seeded
    spans = [list(s) for s in fold_parity_blocks()]
    folded_aql = (
        'LET hx = "0123456789ABCDEF" FOR blk IN @blocks '
        + _EACH_CHARACTER
        + " "
        + _AQL_FOLD_LETS.format(k="c")
        + "FILTER cFolded != c RETURN [cp, cFolded]"
    )
    # One block a query, each under its own server budget; a failed or timed-out batch
    # raises, so the check is then incomplete, never a pass.
    batches = [spans[k : k + FOLD_SCAN_BATCH_BLOCKS] for k in range(0, len(spans), FOLD_SCAN_BATCH_BLOCKS)]
    server_fold: dict[int, str] = {}
    elapsed: list[float] = []
    fold = fold_table()
    for batch in batches:
        start = time.perf_counter()
        rows = db.aql.execute(
            folded_aql, bind_vars={"blocks": batch, "consentFold": fold}, max_runtime=FOLD_SCAN_BATCH_SECONDS
        )
        server_fold.update({int(cp): f for cp, f in rows})
        elapsed.append(time.perf_counter() - start)
    assert len(elapsed) == len(batches)  # every batch answered
    lowered = {int(cp): str(lc) for cp, lc in _server_rows(db, _FOLD_DETAIL_AQL, {"blocks": spans})}
    unsafe = set(unsafe_characters(lowered, [tuple(s) for s in spans]))
    disagree = {
        chr(cp)
        for lo, hi in spans
        for cp in range(lo, hi + 1)
        if not 0xD800 <= cp <= 0xDFFF and server_fold.get(cp, chr(cp)) != _fold(chr(cp))
    }
    uncovered = sorted(disagree - unsafe)
    assert uncovered == [], [
        f"U+{ord(c):04X} server {server_fold.get(ord(c), c)!r} declaration {_fold(c)!r}" for c in uncovered
    ]
    print(
        f"\nin-query fold differs from the declaration on {len(disagree)} character(s); {len(unsafe)} withheld "
        f"as unsafe; {len(batches)} batches, {sum(elapsed):.1f}s total, slowest {max(elapsed):.1f}s"
    )


def test_random_sampling_under_consent_probes_and_draws_only_offered_collections(fresh_database, monkeypatch):
    from schema_analyzer.sampling import _DRAW, _PROBE

    db_name = f"{env('ARANGO_DB', 'schema_analyzer_it')}_consent_sample"
    db = fresh_database(db_name)
    db.create_collection("aaa_payroll").insert({"_key": "z", "salary": "SECRET-SAMPLE"})  # sorted first
    db.create_collection("accounts").insert_many([{"_key": f"a{i}", "name": f"N{i}"} for i in range(5)])
    queries, returned = _record(db, monkeypatch)
    snap = snapshot_physical_schema(db, consent=_policy(db_name, {"tables": ["aaa_payroll"]}), sampling="auto")
    if (snap.get("sampling") or {}).get("method") != "random":
        pytest.skip("server has no COLLECTION_SAMPLE (ArangoDB 4.x); random sampling not exercised")
    sampler_reads = {bv["@c"] for q, bv in queries if q in (_PROBE, _DRAW)}
    assert sampler_reads == {"accounts"}
    assert "aaa_payroll" not in _bound_collections(queries)
    assert "SECRET-SAMPLE" not in json.dumps(returned, default=str) + json.dumps(snap, default=str)
