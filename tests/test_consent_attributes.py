"""Consent withholds attributes inside the database queries (issue #70, C4).

Builds on the recording database of ``test_consent_collections``. Two kinds of proof:

* **Query shape.** Every query that reads documents of a collection with withheld
  attributes binds the offered document (``LET d = <projection>``) before anything else
  reads it, and never returns the raw loop variable. That is what keeps withheld values
  inside ArangoDB.
* **What came back.** When a query carries the projection, the recording database
  answers with the offered documents, computed independently from the policy's own
  ``allows_attribute`` (the matching contextual-data-fabric admission uses), not from the
  AQL. Everything downstream (statistics, the LLM prompt, the output) is then checked
  for withheld names and values. The AQL itself runs on a real server in
  ``tests/integration/test_consent_live.py``.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any

import pytest

import schema_analyzer.analyzer as analyzer_mod
import schema_analyzer.consent as consent_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.consent import (
    AMBIGUOUS,
    NOT_APPLIED,
    OUTPUT_REFUSED,
    RAW_DOC,
    REFERENCE_REFUSED,
    UNBUILDABLE,
    ConsentError,
    ConsentPolicy,
    _fold,
)
from schema_analyzer.csi import to_csi
from schema_analyzer.declared_references import DeclaredReferenceError
from schema_analyzer.fk_sampler import ArangoValueSampler
from schema_analyzer.sampling import _DRAW, _PROBE
from schema_analyzer.snapshot import snapshot_physical_schema
from schema_analyzer.utils import SYSTEM_FIELDS

from .test_consent_collections import (
    DOCUMENT,
    EDGE,
    LLM_PAYLOAD,
    MemoryCache,
    RecordingAQL,
    RecordingCollection,
    RecordingDB,
    RecordingProvider,
    answer_attribute_read,
    policy,
)

SECRET_VALUES = ("SECRET-TAX", "SECRET-STREET", "SECRET-SKU")
WITHHELD_ATTRIBUTES = ("tax_id", "street", "sku")


def account(key: str, **extra: Any) -> dict[str, Any]:
    doc = {
        "_key": key,
        "_id": f"accounts/{key}",
        "name": f"N{key}",
        "email": f"{key}@example.com",
        "tax_id": "SECRET-TAX",
        "address": {"street": "SECRET-STREET", "city": "Oslo"},
        "items": [{"sku": "SECRET-SKU", "qty": 1}],
    }
    doc.update(extra)
    return doc


def attribute_data() -> dict[str, tuple[int, list[dict[str, Any]]]]:
    return {
        "accounts": (DOCUMENT, [account("a1"), account("a2", address=None), account("a3", items="none")]),
        "products": (DOCUMENT, [{"_key": "r1", "_id": "products/r1", "title": "Lamp", "code": "P-1"}]),
        "owns": (EDGE, [{"_key": "o1", "_from": "accounts/a1", "_to": "products/r1", "since": 2020}]),
    }


ACCOUNT_META = {
    "shard_fields": ["tax_id", "_key"],
    "smart_join_attribute": "tax_id",
    "schema": {"rule": {"properties": {"tax_id": {"type": "string"}}}},
    "computed_values": [{"name": "tax_id_hash", "expression": "RETURN MD5(@doc.tax_id)"}],
}
ACCOUNT_INDEXES = [
    {"type": "persistent", "fields": ["tax_id"], "name": "by_tax_id"},
    {"type": "persistent", "fields": ["address.street"], "name": "by_street"},
    {"type": "persistent", "fields": ["items[*].sku"], "name": "by_sku"},
    {"type": "persistent", "fields": ["email"], "name": "by_email"},
    {"type": "inverted", "fields": [{"name": "name"}], "storedValues": [{"fields": ["tax_id"]}], "name": "inv"},
]


def offered_document(consent: ConsentPolicy, collection: str, doc: Any, prefix: str = "") -> Any:
    """The part of ``doc`` the policy offers, from ``allows_attribute`` alone.

    An independent statement of the projection's contract: a list under a withheld or
    partly allowed path goes whole (U5); system attributes stay; a parent of a listed
    path is entered when it is an object.
    """
    listed = consent._listed(collection)
    out: dict[str, Any] = {}
    for key, value in doc.items():
        path = f"{prefix}{key}"
        folded = _fold(path)
        below = any(p.startswith(folded + ".") for p in listed)
        if not prefix and key in SYSTEM_FIELDS:
            out[key] = value
        elif consent.mode == "exclude":
            if not consent.allows_attribute(collection, path):
                continue
            if below and isinstance(value, dict):
                out[key] = offered_document(consent, collection, value, path + ".")
            elif below and isinstance(value, list):
                continue
            else:
                out[key] = value
        elif consent.allows_attribute(collection, path):
            out[key] = value
        elif below and isinstance(value, dict):
            out[key] = offered_document(consent, collection, value, path + ".")
    return out


class ProjectingAQL(RecordingAQL):
    """Answers a projected query with offered documents; answers the yes/no checks."""

    def execute(self, query: str, bind_vars: dict[str, Any] | None = None):
        db = self._db
        bv = dict(bind_vars or {})
        name = bv.get("@c") or bv.get("@ec")
        if db.fail_on is not None and name == db.fail_on and "LET d = " in query:
            db.queries.append((query, bv))
            raise RuntimeError("AQL failure near tax_id = 'SECRET-TAX' in accounts")
        projected = db.consent is not None and (f"FOR {RAW_DOC} IN" in query or "@consentEndpoints" in query)
        if not projected:
            return super().execute(query, bind_vars)
        db.queries.append((query, bv))
        db.touched.append(("aql", name))
        docs = list(db.data[name][1])
        if "@consentEndpoints" in query:
            ok = set(bv["consentEndpoints"])
            docs = [d for d in docs if d["_from"].split("/")[0] in ok and d["_to"].split("/")[0] in ok]
        docs = [offered_document(db.consent, name, d) for d in docs]
        attribute_rows = answer_attribute_read(query, bv, docs)
        if attribute_rows is not None:
            rows: list[Any] = attribute_rows
        elif query.startswith("RETURN LENGTH(") and query.endswith("> 0"):
            rows = [any(self._holds(query, bv, d) for d in docs)]
        elif query.startswith("RETURN LENGTH(") and query.endswith("RETURN 1)"):
            rows = [len(docs)]
        elif "COLLECT val" in query:
            rows = []
        elif "ATTRIBUTES(e, true)" in query:
            rows = [list(d) for d in docs[: bv.get("n", 50)]]
        elif "COLLECT fromCol" in query:
            pairs = sorted({(d["_from"].split("/")[0], d["_to"].split("/")[0]) for d in docs})
            rows = [{"fromCollection": f, "toCollection": t} for f, t in pairs]
        elif "RETURN d" in query:
            rows = docs[: bv.get("limit", bv.get("lim", 10))]
        else:
            rows = []
        db.returned.extend(copy.deepcopy(rows))
        return iter(rows)

    @staticmethod
    def _holds(query: str, bv: dict[str, Any], doc: dict[str, Any]) -> bool:
        keys = [_fold(k) for k in doc]
        if "UNIQUE(" in query:
            return len(keys) != len(set(keys))
        if "@consentLit" in query:
            return bv["consentLit"] in keys
        value: Any = doc
        for j in range(len([k for k in bv if k.startswith("consentSeg")])):
            match = [v for k, v in value.items() if _fold(k) == bv[f"consentSeg{j}"]] if isinstance(value, dict) else []
            if not match:
                return False
            value = match[0]
        return True


class AttributeDB(RecordingDB):
    def __init__(self, consent: ConsentPolicy | None, data=None, graphs=None, fail_on: str | None = None):
        super().__init__(data if data is not None else attribute_data(), graphs if graphs is not None else {})
        self.consent = consent
        self.fail_on = fail_on
        self.aql = ProjectingAQL(self)

    def collection(self, name: str):
        self.touched.append(("collection", name))
        return MetaCollection(self, name)


class MetaCollection(RecordingCollection):
    def properties(self):
        props = super().properties()
        if self._name == "accounts":
            props.update(copy.deepcopy(ACCOUNT_META))
        return props

    def indexes(self):
        if self._name == "accounts":
            return copy.deepcopy(ACCOUNT_INDEXES)
        return super().indexes()


EXCLUDE = policy({"columns": {"accounts": ["tax_id", "address.street", "items.sku"]}})
ALLOW = policy(
    {"tables": ["products", "owns"], "columns": {"accounts": ["name", "address.city"]}},
    mode="allow",
)


def assert_nothing_withheld(*things: Any, values_only: bool = False) -> None:
    for thing in things:
        text = json.dumps(thing, default=str)
        for secret in SECRET_VALUES:
            assert secret not in text, secret
        if not values_only:
            for name in WITHHELD_ATTRIBUTES:
                assert name not in text, name


#: Queries over a collection that read no attribute: the bare count, and the random
#: sample's probe and draw, which return ``_key`` strings only (``_key`` is always offered,
#: provisional U4; :func:`test_the_random_draw_returns_keys_only` pins that).
_NO_ATTRIBUTE_READS = (_PROBE, _DRAW)


def reading_queries(db: RecordingDB, collection: str) -> list[tuple[str, dict[str, Any]]]:
    """Queries over ``collection`` that read documents."""
    return [
        (q, bv)
        for q, bv in db.queries
        if (bv.get("@c") or bv.get("@ec")) == collection
        and not q.startswith("RETURN LENGTH(@@c)")
        and q not in _NO_ATTRIBUTE_READS
    ]


def test_the_random_draw_returns_keys_only():
    # The two sampler queries exempt from projection must stay attribute-free.
    for query in _NO_ATTRIBUTE_READS:
        assert query.startswith("RETURN ") and "COLLECTION_SAMPLE(@@c, " in query and "FOR " not in query


# ── Projection inside AQL ─────────────────────────────────────────────────


@pytest.mark.parametrize("consent", [EXCLUDE, ALLOW], ids=["exclude", "allow"])
@pytest.mark.parametrize("depth", [0, 3], ids=["flat", "nested"])
def test_every_read_of_a_restricted_collection_is_projected_in_the_query(consent, depth):
    db = AttributeDB(consent)
    snap = snapshot_physical_schema(
        db, consent=consent, nested_field_depth=depth, include_samples_in_snapshot=True, sample_limit_per_collection=5
    )
    queries = reading_queries(db, "accounts")
    assert queries
    for query, _ in queries:
        assert f"FOR {RAW_DOC} IN @@c" in query and "LET d = " in query, query
        assert f"RETURN {RAW_DOC}" not in query
        # Names travel only as bind variables.
        for name in WITHHELD_ATTRIBUTES:
            assert name not in query
    assert_nothing_withheld(db.returned, snap["collections"])


def test_a_collection_with_nothing_withheld_is_read_as_before():
    db = AttributeDB(EXCLUDE)
    snapshot_physical_schema(db, consent=EXCLUDE)
    for query, _ in reading_queries(db, "products"):
        assert RAW_DOC not in query and "LET d = " not in query


def test_excluding_a_parent_withholds_everything_under_it():
    consent = policy({"columns": {"accounts": ["address", "tax_id", "items"]}})
    db = AttributeDB(consent)
    snap = snapshot_physical_schema(db, consent=consent, nested_field_depth=3)
    accounts = next(c for c in snap["collections"] if c["name"] == "accounts")
    assert "address" not in json.dumps(accounts["observed_fields"])
    assert "Oslo" not in json.dumps(db.returned)


def test_allow_mode_offers_only_the_listed_paths():
    db = AttributeDB(ALLOW)
    snapshot_physical_schema(db, consent=ALLOW, include_samples_in_snapshot=True, sample_limit_per_collection=5)
    accounts_rows = [r for r in db.returned if isinstance(r, dict) and r.get("_id", "").startswith("accounts/")]
    assert accounts_rows
    for row in accounts_rows:
        assert set(row) <= {"_key", "_id", "name", "address"}
        assert set(row.get("address") or {}) <= {"city"}
    assert_nothing_withheld(db.returned)
    assert "email" not in json.dumps(db.returned)


def test_missing_null_and_scalar_parents_are_safe():
    db = AttributeDB(EXCLUDE)
    snapshot_physical_schema(db, consent=EXCLUDE, include_samples_in_snapshot=True, sample_limit_per_collection=5)
    rows = {r["_key"]: r for r in db.returned if isinstance(r, dict) and r.get("_id", "").startswith("accounts/")}
    assert rows["a2"]["address"] is None
    assert rows["a3"]["items"] == "none"  # a scalar has nothing under it to withhold
    assert "items" not in rows["a1"]  # a list of objects under a withheld path goes whole (U5)


def test_names_never_appear_in_a_query_text():
    query, binds = EXCLUDE.projection("accounts")
    for name in WITHHELD_ATTRIBUTES:
        assert name not in query
    assert any(name in json.dumps(binds) for name in WITHHELD_ATTRIBUTES)


# ── Ambiguity (provisional U8, T2.4) and unbuildable paths (T9.2) ─────────


def dotted_allow(*docs: dict[str, Any]) -> tuple[AttributeDB, ConsentPolicy]:
    consent = policy({"tables": ["products", "owns"], "columns": {"accounts": ["name", "a.b"]}}, mode="allow")
    data = attribute_data()
    data["accounts"] = (DOCUMENT, [dict(d) for d in docs])
    return AttributeDB(consent, data), consent


def test_allow_mode_refuses_when_both_dotted_shapes_exist():
    db, consent = dotted_allow(
        {"_key": "1", "_id": "accounts/1", "a.b": "L"}, {"_key": "2", "_id": "accounts/2", "a": {"b": "N"}}
    )
    with pytest.raises(ConsentError) as info:
        snapshot_physical_schema(db, consent=consent)
    assert str(info.value) == AMBIGUOUS
    # Only the yes/no checks ran; nothing was sampled.
    assert all(q.startswith("RETURN LENGTH(") and q.endswith("> 0") for q, _ in reading_queries(db, "accounts"))
    # The three yes/no answers: no case collision; the literal shape; the nested shape.
    assert db.returned[-3:] == [False, True, True]


@pytest.mark.parametrize("shape", [{"a.b": "L"}, {"a": {"b": "N"}}], ids=["literal-only", "nested-only"])
def test_allow_mode_proceeds_when_only_one_dotted_shape_exists(shape):
    db, consent = dotted_allow({"_key": "1", "_id": "accounts/1", **shape})
    snapshot_physical_schema(db, consent=consent)


def test_allow_mode_refuses_attributes_differing_only_in_case():
    db, consent = dotted_allow({"_key": "1", "_id": "accounts/1", "Name": "x", "name": "y"})
    with pytest.raises(ConsentError) as info:
        snapshot_physical_schema(db, consent=consent)
    assert str(info.value) == AMBIGUOUS


def test_exclude_mode_withholds_both_dotted_shapes_without_refusing():
    consent = policy({"columns": {"accounts": ["a.b"]}})
    query, binds = consent.projection("accounts")
    # The literal shape is withheld at the top level.
    assert any(isinstance(v, list) and "a.b" in v for v in binds.values())
    data = attribute_data()
    data["accounts"] = (
        DOCUMENT,
        [{"_key": "1", "_id": "accounts/1", "a.b": "SECRET-TAX", "a": {"b": "SECRET-STREET"}}],
    )
    db = AttributeDB(consent, data)
    snapshot_physical_schema(db, consent=consent, include_samples_in_snapshot=True, sample_limit_per_collection=5)
    assert_nothing_withheld(db.returned, values_only=True)


def test_a_path_too_deep_to_project_is_refused_before_any_query(monkeypatch):
    monkeypatch.setattr(consent_mod, "CONSENT_MAX_PROJECTION_DEPTH", 1)
    db = AttributeDB(EXCLUDE)
    with pytest.raises(ConsentError) as info:
        snapshot_physical_schema(db, consent=EXCLUDE)
    assert str(info.value) == UNBUILDABLE
    assert reading_queries(db, "accounts") == []


def test_a_failed_projected_query_never_falls_back_to_an_unprojected_one(caplog):
    caplog.set_level(logging.DEBUG)
    db = AttributeDB(EXCLUDE, fail_on="accounts")
    snap = snapshot_physical_schema(
        db, consent=EXCLUDE, include_samples_in_snapshot=True, sample_limit_per_collection=5, nested_field_depth=2
    )
    for query, _ in reading_queries(db, "accounts"):
        assert "LET d = " in query
    # The failure's text (which repeats a withheld name and value) is in no log or output.
    assert_nothing_withheld(caplog.text, snap)


# ── Metadata ──────────────────────────────────────────────────────────────


def test_indexes_shard_keys_and_rules_withhold_attributes():
    snap = snapshot_physical_schema(AttributeDB(EXCLUDE), consent=EXCLUDE)
    accounts = next(c for c in snap["collections"] if c["name"] == "accounts")
    assert [i["name"] for i in accounts["indexes"]] == ["by_email"]
    props = accounts["properties"]
    assert props["shard_fields"] == ["_key"]
    for key in ("smart_join_attribute", "schema", "computed_values"):
        assert key not in props
    assert_nothing_withheld(accounts["indexes"], props)


def test_a_withheld_smart_graph_attribute_leaves_the_graph():
    graphs = {
        "g": {
            "name": "g",
            "edge_definitions": [
                {
                    "edge_collection": "owns",
                    "from_vertex_collections": ["accounts"],
                    "to_vertex_collections": ["products"],
                }
            ],
            "orphan_collections": [],
            "smartGraphAttribute": "tax_id",
        }
    }
    snap = snapshot_physical_schema(AttributeDB(EXCLUDE, graphs=graphs), consent=EXCLUDE)
    (g,) = snap["graphs_detailed"]
    assert "smartGraphAttribute" not in g
    assert_nothing_withheld(snap["graphs"], snap["graphs_detailed"])


def test_an_edge_collection_counts_only_edges_between_offered_collections():
    # From C3's data: "pays" has one edge into the withheld payroll and one into products.
    db = RecordingDB()
    db.aql = ProjectingAQL(db)
    db.consent = policy()  # withholds payroll and payroll_links
    db.fail_on = None
    snap = snapshot_physical_schema(db, consent=db.consent)
    counts = {c["name"]: c["count"] for c in snap["collections"]}
    assert counts["pays"] == 1 and counts["owns"] == 1
    plain = {c["name"]: c["count"] for c in snapshot_physical_schema(RecordingDB())["collections"]}
    assert plain["pays"] == 2  # unchanged without consent


# ── Downstream: FK inference, declared references, statistics, LLM, output ──


def test_the_fk_sampler_never_probes_a_withheld_attribute():
    db = AttributeDB(EXCLUDE)
    sampler = ArangoValueSampler(db, consent=EXCLUDE)
    assert sampler("accounts", "tax_id", "products", "code") is None
    assert sampler("accounts", "address.street", "products", "_key") is None
    assert db.queries == [] and sampler.probes == 0
    sampler("accounts", "email", "products", "_key")
    assert len(db.queries) == 1


def test_a_declared_reference_to_a_withheld_attribute_is_refused_without_naming_it():
    a = AgenticSchemaAnalyzer(
        llm_provider=None,
        cache=MemoryCache(),
        declared_references={
            "references": [
                {"fromCollection": "accounts", "attribute": "tax_id", "toCollection": "products", "toAttribute": "_key"}
            ]
        },
    )
    db = AttributeDB(EXCLUDE)
    with pytest.raises(DeclaredReferenceError) as info:
        a.analyze_physical_schema(db, consent=EXCLUDE)
    assert str(info.value) == REFERENCE_REFUSED
    assert not any("@from" in bv for _, bv in db.queries)  # containment never ran


@pytest.mark.parametrize("consent", [EXCLUDE, ALLOW], ids=["exclude", "allow"])
def test_a_full_analysis_carries_nothing_withheld(consent, caplog):
    caplog.set_level(logging.DEBUG)
    db = AttributeDB(consent)
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(
        db, consent=consent, nested_field_depth=3
    )
    dumped = result.model_dump()
    assert_nothing_withheld(dumped, caplog.text)
    props = dumped["physical_mapping"]["entities"]["Account"]["properties"]
    if consent is ALLOW:
        # The parent of an allowed nested path is not itself offered.
        assert set(props) <= {"name", "address.city"}


def test_the_llm_prompt_and_output_carry_nothing_withheld(monkeypatch):
    payload = copy.deepcopy(LLM_PAYLOAD)
    # A model guessing a withheld attribute must not get it through.
    payload["physicalMapping"]["entities"]["Account"]["properties"] = {
        "name": {"field": "name"},
        "tax_id": {"field": "tax_id"},
    }
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    monkeypatch.setattr(RecordingProvider, "_answer", _answering(provider, payload))
    db = AttributeDB(EXCLUDE)
    result = AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", cache=MemoryCache()
    ).analyze_physical_schema(db, consent=EXCLUDE, nested_field_depth=3)
    assert provider.prompts
    assert_nothing_withheld(provider.prompts)
    dumped = result.model_dump()
    assert "tax_id" not in json.dumps(dumped["physical_mapping"])
    assert any("does not offer" in w for w in result.metadata.warnings)
    assert_nothing_withheld(dumped["physical_mapping"], dumped["metadata"]["warnings"])


def _answering(provider: RecordingProvider, payload: dict[str, Any]):
    def answer(self, prompt):
        provider.prompts.append(prompt)

        class R:
            text = json.dumps(payload)

        return R()

    return answer


def test_the_output_check_refuses_rather_than_emit(monkeypatch):
    cache = MemoryCache()
    monkeypatch.setattr(ConsentPolicy, "withhold_from_analysis", lambda self, data: 0)

    def leak(self, data):
        data["physicalMapping"]["entities"]["Account"]["properties"]["tax_id"] = {"field": "tax_id"}

    monkeypatch.setattr(AgenticSchemaAnalyzer, "_discover_taxonomy", lambda self, data, consent=None: leak(self, data))
    with pytest.raises(ConsentError) as info:
        AgenticSchemaAnalyzer(llm_provider=None, cache=cache).analyze_physical_schema(
            AttributeDB(EXCLUDE), consent=EXCLUDE
        )
    assert str(info.value) == OUTPUT_REFUSED
    assert cache.entries == {}


def _discriminated(key: str, field: str) -> dict[str, Any]:
    """An analysis whose one entity is told apart by ``key`` (``typeField``/``labelsField``)."""
    style = "LABELS" if key == "labelsField" else "GENERIC_WITH_TYPE"
    value = "labelValue" if key == "labelsField" else "typeValue"
    entry = {"style": style, "collectionName": "nodes", key: field, value: "Person", "properties": {}}
    return {"physicalMapping": {"entities": {"Person": entry}, "relationships": {}}}


@pytest.mark.parametrize("key", ["typeField", "labelsField"])
@pytest.mark.parametrize(
    ("scope", "mode", "field"),
    [
        ({"columns": {"nodes": ["labels"]}}, "exclude", "labels"),
        ({"columns": {"nodes": ["LABELS"]}}, "exclude", "labels"),  # folded as names are
        ({"columns": {"nodes": ["meta"]}}, "exclude", "meta.labels"),  # under a withheld parent
        ({"columns": {"nodes": ["name"]}}, "allow", "labels"),  # listed by its attributes only
    ],
    ids=["exclude", "exclude-case", "exclude-parent", "allow-unlisted"],
)
def test_the_output_check_counts_a_withheld_discriminator_field(key, scope, mode, field):
    data = _discriminated(key, field)
    p = policy(scope, mode=mode)
    assert p.output_violations(data) == 1
    # The check only counts; removing a withheld mapping stays withhold_from_analysis's job.
    before = copy.deepcopy(data)
    assert p.withhold_from_analysis(data) == 0 and data == before


@pytest.mark.parametrize("key", ["typeField", "labelsField"])
@pytest.mark.parametrize(
    ("scope", "mode"),
    [
        ({"columns": {"nodes": ["name"]}}, "exclude"),
        ({"columns": {"nodes": ["labels"]}}, "allow"),
    ],
    ids=["exclude-other", "allow-listed"],
)
def test_the_output_check_passes_an_offered_discriminator_field(key, scope, mode):
    assert policy(scope, mode=mode).output_violations(_discriminated(key, "labels")) == 0


def test_an_analysis_naming_a_withheld_labels_field_is_refused(monkeypatch):
    cache = MemoryCache()

    def leak(self, data):
        data["physicalMapping"]["entities"]["Account"].update(
            {"style": "LABELS", "labelsField": "tax_id", "labelValue": "Account"}
        )

    monkeypatch.setattr(AgenticSchemaAnalyzer, "_discover_taxonomy", lambda self, data, consent=None: leak(self, data))
    with pytest.raises(ConsentError) as info:
        AgenticSchemaAnalyzer(llm_provider=None, cache=cache).analyze_physical_schema(
            AttributeDB(EXCLUDE), consent=EXCLUDE
        )
    assert str(info.value) == OUTPUT_REFUSED
    assert cache.entries == {}


def test_statistics_carry_nothing_withheld():
    db = AttributeDB(EXCLUDE)
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(db, consent=EXCLUDE)
    assert result.metadata.statistics is not None
    assert_nothing_withheld(result.metadata.statistics)


def test_an_edge_collection_whose_properties_fail_is_still_filtered_as_an_edge():
    class FailingProperties(MetaCollection):
        def properties(self):
            raise RuntimeError("properties unavailable for pays (payroll)")

    db = RecordingDB()
    db.aql = ProjectingAQL(db)
    db.consent = policy()
    db.fail_on = None
    db.collection = lambda name: (db.touched.append(("collection", name)), FailingProperties(db, name))[1]
    snap = snapshot_physical_schema(db, consent=db.consent)
    for query, bv in db.queries:
        if (bv.get("@c") or bv.get("@ec")) == "pays":
            assert "@consentEndpoints" in query
    assert "payroll" not in json.dumps(db.returned)
    assert "payroll" not in json.dumps(snap)


# ── Reading a parent versus emitting it (ADR-0008 D1 parent rule) ─────────


def _accounts_mapping(result: Any) -> dict[str, Any]:
    pm = result.physical_mapping["entities"]
    (entry,) = [e for e in pm.values() if e.get("collectionName") == "accounts"]
    return entry["properties"]


def test_a_parent_of_a_withheld_attribute_is_read_but_never_emitted():
    db = AttributeDB(EXCLUDE)
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(
        db, consent=EXCLUDE, nested_field_depth=3
    )
    props = _accounts_mapping(result)
    assert "address" not in props and "items" not in props  # they would serve street / sku
    assert "address.city" in props  # the permitted nested attribute is still mapped
    assert {"name", "email"} <= set(props)  # unrelated attributes are untouched
    # Reading is unchanged: the projected parent still reached the analysis.
    docs = [d for d in db.returned if isinstance(d, dict)]
    assert any(isinstance(d.get("address"), dict) and d["address"].get("city") == "Oslo" for d in docs)
    assert_nothing_withheld(db.returned, result.model_dump())
    csi = json.dumps(to_csi(result), default=str)
    assert '"field": "address"' not in csi and '"field": "items"' not in csi


@pytest.mark.parametrize(
    ("path", "serves"),
    [
        ("address", True),  # holds the withheld street
        ("items", True),  # a list holding the withheld sku
        ("address.street", True),
        ("tax_id", True),
        ("address.city", False),
        ("email", False),
        ("addressbook", False),  # whole segments only
    ],
)
def test_what_a_mapping_may_name_under_exclude(path, serves):
    assert EXCLUDE.serves_withheld("accounts", path) is serves
    # Reading differs only for the parents: they stay readable, projected.
    assert EXCLUDE.allows_attribute("accounts", path) is (path not in ("address.street", "tax_id"))


def test_allow_mode_emission_follows_what_is_offered():
    assert ALLOW.serves_withheld("accounts", "address") is True
    assert ALLOW.serves_withheld("accounts", "address.city") is False
    assert ALLOW.serves_withheld("products", "title") is False


def test_the_output_check_counts_a_parent_mapping_that_leaks_back():
    data = {
        "physicalMapping": {
            "entities": {
                "Account": {"style": "COLLECTION", "collectionName": "accounts", "properties": {"address": {}}}
            },
            "relationships": {},
        }
    }
    assert EXCLUDE.output_violations(data) == 1
    data["physicalMapping"]["entities"]["Account"]["properties"] = {"address.city": {"path": ["address", "city"]}}
    assert EXCLUDE.output_violations(data) == 0  # control


# ── Denormalization measurement under consent (PRD §6.2, VCI) ─────────────


class _RecordingStubDB:
    """main's VCI stub, keeping each query's text too."""

    def __init__(self, rows: list) -> None:
        self._rows = list(rows)
        self.calls: list[tuple[str, dict]] = []
        self.aql = self

    def execute(self, query: str, bind_vars: dict | None = None):
        self.calls.append((query, dict(bind_vars or {})))
        return iter([self._rows.pop(0)])


def _vci_detected() -> dict[str, Any]:
    from schema_analyzer.vci import detect_vci

    from .test_vci import SNAPSHOT, _data

    data = _data()
    detect_vci(data, SNAPSHOT)
    return data


@pytest.mark.parametrize("withheld_on", ["users", "follows"])
def test_a_field_with_a_withheld_nested_attribute_is_never_measured(withheld_on):
    from schema_analyzer.vci import measure_denormalization

    from .test_vci import SNAPSHOT

    data = _vci_detected()
    db = _RecordingStubDB([])
    consent = policy({"columns": {withheld_on: ["tier.internal"]}})
    measure_denormalization(db, data, SNAPSHOT, consent=consent)
    assert db.calls == []  # compared whole, the stored value would read tier.internal


def test_an_offered_field_is_measured_over_offered_edges_only():
    from schema_analyzer.vci import measure_denormalization

    from .test_vci import SNAPSHOT

    data = _vci_detected()
    db = _RecordingStubDB([{"sampled": 5, "matched": 5}, {"sampled": 4, "matched": 0}])
    measure_denormalization(db, data, SNAPSHOT, consent=policy({"columns": {"users": ["email"]}}))
    assert [bv["side"] for _, bv in db.calls] == ["_from", "_to"]  # control: it ran
    for query, bv in db.calls:
        assert "@consentEndpoints" in query and set(bv["consentEndpoints"]) == {"users", "follows"}


def test_without_consent_the_measurement_query_is_main_s():
    from schema_analyzer.vci import _DUPLICATION_AQL, measure_denormalization

    from .test_vci import SNAPSHOT

    data = _vci_detected()
    db = _RecordingStubDB([{"sampled": 1, "matched": 1}, {"sampled": 1, "matched": 1}])
    measure_denormalization(db, data, SNAPSHOT)
    assert {q for q, _ in db.calls} == {_DUPLICATION_AQL.replace("{head}", "FOR e IN @@edges")}


def test_the_label_list_check_reads_through_the_projection(monkeypatch):
    # A type field holding label lists triggers the whole-collection list check (PRD §3.3).
    # The fake has no type-field COLLECT, so type detection reports the field; the
    # snapshot's own call then reads through the collection's projection.
    import schema_analyzer.snapshot as snapshot_mod

    detect = snapshot_mod._detect_type_fields_via_collect

    def with_kind(db, name, **kwargs):
        found = detect(db, name, **kwargs)
        return (
            (["kind"], {"kind": [{"value": "Person", "count": 3}]}, {"kind": 1}, {}, {})
            if name == "accounts"
            else found
        )

    monkeypatch.setattr(snapshot_mod, "_detect_type_fields_via_collect", with_kind)
    data = attribute_data()
    data["accounts"] = (DOCUMENT, [account(f"a{i}", kind=["Person", "Customer"]) for i in range(3)])
    db = AttributeDB(EXCLUDE, data=data)
    snap = snapshot_physical_schema(db, consent=EXCLUDE)
    checks = [q for q, bv in db.queries if "LIMIT 1 RETURN true" in q and bv.get("@c") == "accounts"]
    assert checks  # control: the check ran
    assert all(f"FOR {RAW_DOC} IN @@c" in q and "LET d = " in q for q in checks)
    accounts = next(c for c in snap["collections"] if c["name"] == "accounts")
    assert accounts.get("list_type_fields") == ["kind"]  # control: it still finds the lists


# ── Probes compare stored values whole: parents of withheld attributes ────


@pytest.mark.parametrize("parent", ["address", "items"])  # hold address.street / items.sku
def test_the_fk_sampler_never_probes_a_parent_of_a_withheld_attribute(parent):
    db = AttributeDB(EXCLUDE)
    sampler = ArangoValueSampler(db, consent=EXCLUDE)
    assert sampler("accounts", parent, "products", "_key") is None
    assert db.queries == [] and sampler.probes == 0
    sampler("accounts", "address.city", "products", "_key")  # control: a permitted nested field
    sampler("accounts", "email", "products", "_key")  # control: an unrelated field
    assert len(db.queries) == 2


def _declared(attribute: str) -> AgenticSchemaAnalyzer:
    ref = {"fromCollection": "accounts", "attribute": attribute, "toCollection": "products", "toAttribute": "_key"}
    return AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache(), declared_references={"references": [ref]})


@pytest.mark.parametrize("parent", ["address", "items"])
def test_a_declared_reference_from_a_parent_of_a_withheld_attribute_is_refused(parent):
    db = AttributeDB(EXCLUDE)
    with pytest.raises(DeclaredReferenceError) as info:
        _declared(parent).analyze_physical_schema(db, consent=EXCLUDE)
    assert str(info.value) == REFERENCE_REFUSED
    assert not any("@from" in bv for _, bv in db.queries)  # containment never ran


@pytest.mark.parametrize("attribute", ["email", "address.city"])
def test_a_declared_reference_from_an_offered_attribute_is_verified(attribute):
    db = AttributeDB(EXCLUDE)
    try:
        _declared(attribute).analyze_physical_schema(db, consent=EXCLUDE)
    except DeclaredReferenceError as exc:
        assert str(exc) != REFERENCE_REFUSED  # it may not hold, but it is not refused
    assert any("@from" in bv for _, bv in db.queries)  # control: containment ran


# ── Errors under consent are described by their type ──────────────────────

LEAKY_ERROR = "AQL failed near tax_id SECRET-TAX in payroll"


class _FailingStubDB(_RecordingStubDB):
    def execute(self, query: str, bind_vars: dict | None = None):
        self.calls.append((query, dict(bind_vars or {})))
        raise RuntimeError(LEAKY_ERROR)


@pytest.mark.parametrize("consent", [None, policy({"columns": {"users": ["email"]}})], ids=["none", "consent"])
def test_a_failing_denormalization_probe_logs_its_error_by_type_under_consent(consent, caplog):
    from schema_analyzer.vci import measure_denormalization

    from .test_vci import SNAPSHOT

    caplog.set_level(logging.DEBUG)
    status = measure_denormalization(_FailingStubDB([]), _vci_detected(), SNAPSHOT, consent=consent)
    assert status is not None and status["status"] == "degraded"  # control: the probes ran and failed
    if consent is None:
        assert LEAKY_ERROR in caplog.text  # diagnostics without consent are unchanged
    else:
        assert "RuntimeError" in caplog.text
        assert "SECRET-TAX" not in caplog.text and "payroll" not in caplog.text and "tax_id" not in caplog.text


def _conflicting_answer() -> dict[str, Any]:
    # A model repeating one relationship type with two definitions of a property it
    # guessed: the merge refuses, and its message names the property and both definitions.
    payload = copy.deepcopy(LLM_PAYLOAD)
    rel = {"type": "OWNS", "fromEntity": "Account", "toEntity": "Account"}
    payload["conceptualSchema"]["relationships"] = [
        {**rel, "properties": [{"name": "tax_id", "type": "string", "description": "SECRET-TAX"}]},
        {**rel, "properties": [{"name": "tax_id", "type": "integer"}]},
    ]
    return payload


@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["none", "consent"])
def test_an_llm_answer_that_cannot_be_merged_falls_back_without_naming_withheld_items(consent, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    monkeypatch.setattr(RecordingProvider, "_answer", _answering(provider, _conflicting_answer()))
    result = AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", cache=MemoryCache()
    ).analyze_physical_schema(AttributeDB(consent), consent=consent)
    assert "LLM workflow failed; returning deterministic baseline inference" in result.metadata.warnings  # control
    out = caplog.text + json.dumps(result.model_dump(), default=str)
    if consent is None:
        assert "tax_id" in caplog.text  # diagnostics without consent are unchanged
    else:
        assert "SchemaAnalyzerError" in out
        assert "tax_id" not in out and "SECRET" not in out


def _invalid_answer() -> dict[str, Any]:
    # Fails the output schema on every attempt, quoting a guessed withheld name and value.
    payload = copy.deepcopy(LLM_PAYLOAD)
    payload["conceptualSchema"]["entities"].append({"name": {"tax_id": "SECRET-TAX"}})
    return payload


@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("consent", [None, EXCLUDE], ids=["none", "consent"])
def test_validation_failures_never_quote_the_model_under_consent(consent, asynchronous, monkeypatch, caplog):
    import asyncio

    caplog.set_level(logging.DEBUG)
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    monkeypatch.setattr(RecordingProvider, "_answer", _answering(provider, _invalid_answer()))
    a = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m", cache=MemoryCache())
    db = AttributeDB(consent)
    if asynchronous:
        result = asyncio.run(a.analyze_physical_schema_async(db, consent=consent))
    else:
        result = a.analyze_physical_schema(db, consent=consent)
    # Controls: validation failed, repair was attempted, and the baseline answered.
    assert len(provider.prompts) == 3  # the first answer and two repairs
    assert "initiating repair attempt" in caplog.text and "Validation failed after 2 repair attempts" in caplog.text
    assert "LLM workflow failed; returning deterministic baseline inference" in result.metadata.warnings
    if consent is None:
        assert "SECRET-TAX" in caplog.text  # diagnostics without consent are unchanged
    else:
        out = caplog.text + json.dumps(result.model_dump(), default=str)
        assert "SECRET-TAX" not in out and "tax_id" not in out


# ── Carrying a prior forward (analyze_incremental) ────────────────────────


def _consented_prior(*, forged: bool) -> dict[str, Any]:
    prior = json.loads(
        json.dumps(
            AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache())
            .analyze_physical_schema(AttributeDB(EXCLUDE), consent=EXCLUDE)
            .model_dump(by_alias=True),
            default=str,
        )
    )
    assert prior["metadata"]["consent"] == EXCLUDE.provenance()  # the record matches either way
    if forged:  # a hand-made or legacy prior: the record is three public values
        (account,) = [
            e for e in prior["physical_mapping"]["entities"].values() if e.get("collectionName") == "accounts"
        ]
        account["properties"]["tax_id"] = {"field": "tax_id"}
    return prior


def _grown(db: AttributeDB) -> AttributeDB:
    db.data["accounts"][1].append(account("a9"))
    return db


@pytest.mark.parametrize("change", ["unchanged", "stats_only"])
def test_a_prior_naming_a_withheld_item_is_never_carried_forward(change, caplog):
    caplog.set_level(logging.DEBUG)
    db = AttributeDB(EXCLUDE) if change == "unchanged" else _grown(AttributeDB(EXCLUDE))
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_incremental(
        db, prior=_consented_prior(forged=True), consent=EXCLUDE
    )
    out = json.dumps(result.model_dump(), default=str)
    assert "tax_id" not in out and "tax_id" not in caplog.text
    assert result.metadata.incremental_refresh is None  # analysed afresh, not carried
    assert result.metadata.consent == EXCLUDE.provenance()


@pytest.mark.parametrize("change", ["unchanged", "stats_only"])
def test_a_valid_consented_prior_is_still_carried_forward(change):
    db = AttributeDB(EXCLUDE) if change == "unchanged" else _grown(AttributeDB(EXCLUDE))
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_incremental(
        db, prior=_consented_prior(forged=False), consent=EXCLUDE
    )
    assert result.metadata.incremental_refresh == change  # control: the fast paths still run
    assert "tax_id" not in json.dumps(result.model_dump(), default=str)


def test_refresh_statistics_refuses_a_prior_naming_a_withheld_item():
    from schema_analyzer.incremental import refresh_statistics

    db = _grown(AttributeDB(EXCLUDE))
    with pytest.raises(ConsentError) as info:
        refresh_statistics(db, _consented_prior(forged=True), consent=EXCLUDE)
    assert str(info.value) == NOT_APPLIED
    assert db.queries == []  # refused before the database is read
    # Control: the valid prior refreshes.
    assert (
        refresh_statistics(
            AttributeDB(EXCLUDE), _consented_prior(forged=False), consent=EXCLUDE
        ).metadata.incremental_refresh
        == "stats_only"
    )


# ── Entity properties with no mapping are read by name (ADR-0008 D3) ──────


def _with_conceptual(payload: dict[str, Any], *props: Any, mapping: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = copy.deepcopy(payload)
    cs = payload.get("conceptualSchema", payload.get("conceptual_schema"))
    pm = payload.get("physicalMapping", payload.get("physical_mapping"))
    (account,) = [e for e in cs["entities"] if e["name"] == "Account"]
    account["properties"] = [*account.get("properties", []), *props]
    if mapping:
        pm["entities"]["Account"].setdefault("properties", {}).update(mapping)
    return payload


def _llm_result(payload: dict[str, Any], monkeypatch) -> Any:
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    monkeypatch.setattr(RecordingProvider, "_answer", _answering(provider, payload))
    return AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", cache=MemoryCache()
    ).analyze_physical_schema(AttributeDB(EXCLUDE), consent=EXCLUDE)


def _account_property_names(result: Any) -> set[str]:
    (account,) = [e for e in result.conceptual_schema["entities"] if e["name"] == "Account"]
    return {p["name"] if isinstance(p, dict) else p for p in account.get("properties", [])}


def _every_output(result: Any) -> str:
    from schema_analyzer.owl_export import export_conceptual_model_as_owl_turtle

    return (
        json.dumps(result.model_dump(), default=str)
        + json.dumps(to_csi(result), default=str)
        + export_conceptual_model_as_owl_turtle(result.model_dump(by_alias=True))
    )


@pytest.mark.parametrize("withheld", ["tax_id", "address"])  # withheld, and parent of a withheld one
def test_an_unmapped_entity_property_reading_a_withheld_attribute_is_withheld(withheld, monkeypatch):
    result = _llm_result(_with_conceptual(LLM_PAYLOAD, {"name": withheld, "type": "string"}), monkeypatch)
    assert withheld not in _account_property_names(result)
    out = _every_output(result)
    assert f'"field": "{withheld}"' not in out and "tax_id" not in out  # result, CSI and OWL
    assert any("does not offer" in w for w in result.metadata.warnings)  # the count-only warning


def test_permitted_and_explicitly_mapped_entity_properties_are_kept(monkeypatch):
    payload = _with_conceptual(
        LLM_PAYLOAD,
        {"name": "email", "type": "string"},  # unmapped, offered
        {"name": "address.city", "type": "string"},  # unmapped, offered nested path
        {"name": "tax_id", "type": "string"},  # named like a withheld one, but read from email
        mapping={"tax_id": {"field": "email"}},
    )
    payload["conceptualSchema"]["relationships"] = [
        {
            "type": "OWNS",
            "fromEntity": "Account",
            "toEntity": "Account",
            "properties": [{"name": "tax_id", "type": "string"}],
        }
    ]
    result = _llm_result(payload, monkeypatch)
    assert {"email", "address.city", "tax_id"} <= _account_property_names(result)
    assert result.physical_mapping["entities"]["Account"]["properties"]["tax_id"]["field"] == "email"
    # A relationship property is not read by name: outside this rule, left as it was.
    (owns,) = [r for r in result.conceptual_schema["relationships"] if r["type"] == "OWNS"]
    assert [p["name"] for p in owns["properties"]] == ["tax_id"]


@pytest.mark.parametrize("change", ["unchanged", "stats_only"])
def test_a_prior_with_an_unmapped_withheld_entity_property_is_analysed_afresh(change):
    prior = _with_conceptual(_consented_prior(forged=False), {"name": "tax_id", "type": "string"})
    db = AttributeDB(EXCLUDE) if change == "unchanged" else _grown(AttributeDB(EXCLUDE))
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_incremental(
        db, prior=prior, consent=EXCLUDE
    )
    assert result.metadata.incremental_refresh is None
    assert "tax_id" not in _every_output(result)


def test_refresh_statistics_refuses_a_prior_with_an_unmapped_withheld_entity_property():
    from schema_analyzer.incremental import refresh_statistics

    db = _grown(AttributeDB(EXCLUDE))
    prior = _with_conceptual(_consented_prior(forged=False), {"name": "tax_id", "type": "string"})
    with pytest.raises(ConsentError) as info:
        refresh_statistics(db, prior, consent=EXCLUDE)
    assert str(info.value) == NOT_APPLIED and db.queries == []
    # Control: an unmapped offered property does not block the refresh.
    ok = _with_conceptual(_consented_prior(forged=False), {"name": "email", "type": "string"})
    assert (
        refresh_statistics(_grown(AttributeDB(EXCLUDE)), ok, consent=EXCLUDE).metadata.incremental_refresh
        == "stats_only"
    )


# ── A document entity mapping must name its collection under consent ──────

GHOST = {"name": "Ghost", "labels": ["Ghost"], "properties": [{"name": "tax_id", "type": "string"}]}
GHOST_MAPPING = {"style": "COLLECTION", "properties": {"tax_id": {"field": "tax_id"}}}  # no collectionName


def _with_ghost(payload: dict[str, Any], *, mapped: bool = True) -> dict[str, Any]:
    payload = copy.deepcopy(payload)
    cs = payload.get("conceptualSchema", payload.get("conceptual_schema"))
    pm = payload.get("physicalMapping", payload.get("physical_mapping"))
    cs["entities"].append(copy.deepcopy(GHOST))
    if mapped:
        pm["entities"]["Ghost"] = copy.deepcopy(GHOST_MAPPING)
    return payload


def test_an_entity_mapping_without_a_collection_is_refused_under_consent(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    cache = MemoryCache()
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    monkeypatch.setattr(RecordingProvider, "_answer", _answering(provider, _with_ghost(LLM_PAYLOAD)))
    with pytest.raises(ConsentError) as info:
        AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m", cache=cache).analyze_physical_schema(
            AttributeDB(EXCLUDE), consent=EXCLUDE
        )
    assert str(info.value) == OUTPUT_REFUSED
    assert cache.entries == {} and cache.writes == []  # nothing unverifiable is cached
    assert "tax_id" not in caplog.text


@pytest.mark.parametrize("change", ["unchanged", "stats_only"])
def test_a_prior_with_an_entity_mapping_without_a_collection_is_analysed_afresh(change):
    db = AttributeDB(EXCLUDE) if change == "unchanged" else _grown(AttributeDB(EXCLUDE))
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_incremental(
        db, prior=_with_ghost(_consented_prior(forged=False)), consent=EXCLUDE
    )
    assert result.metadata.incremental_refresh is None
    assert "Ghost" not in json.dumps(result.physical_mapping)
    assert "tax_id" not in _every_output(result)  # result, CSI and OWL


def test_refresh_statistics_refuses_a_prior_with_an_entity_mapping_without_a_collection():
    from schema_analyzer.incremental import refresh_statistics

    db = _grown(AttributeDB(EXCLUDE))
    with pytest.raises(ConsentError) as info:
        refresh_statistics(db, _with_ghost(_consented_prior(forged=False)), consent=EXCLUDE)
    assert str(info.value) == NOT_APPLIED and db.queries == []


@pytest.mark.parametrize(
    "mapping",
    [
        {"style": "COLLECTION", "collectionName": "accounts"},
        {"style": "LABEL", "collectionName": "accounts", "typeField": "kind", "typeValue": "A"},
        {"style": "LABELS", "collectionName": "accounts", "labelsField": "labels", "labelValue": "A"},
        {"style": "GENERIC_WITH_TYPE", "collectionName": "accounts", "typeField": "kind", "typeValue": "A"},
    ],
    ids=["COLLECTION", "LABEL", "LABELS", "GENERIC_WITH_TYPE"],
)
def test_an_entity_mapping_naming_its_collection_is_unaffected(mapping):
    data = {"physicalMapping": {"entities": {"Account": mapping}, "relationships": {}}}
    assert EXCLUDE.output_violations(data) == 0


def test_without_consent_an_entity_mapping_without_a_collection_is_analysed_as_before(monkeypatch):
    provider = RecordingProvider()
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: provider)
    monkeypatch.setattr(RecordingProvider, "_answer", _answering(provider, _with_ghost(LLM_PAYLOAD)))
    result = AgenticSchemaAnalyzer(
        llm_provider="openai", api_key="k", model="m", cache=MemoryCache()
    ).analyze_physical_schema(AttributeDB(None))
    assert "Ghost" in result.physical_mapping["entities"]  # no refusal, no change


def test_a_purely_conceptual_entity_and_relationship_mappings_are_unaffected():
    # A conceptual entity with no mapping entry is Arthur's question, not this rule; nor
    # is a relationship mapping (they name their collection in their own fields).
    data = {
        "conceptualSchema": {"entities": [{"name": "Ghost", "properties": [{"name": "note", "type": "string"}]}]},
        "physicalMapping": {"entities": {}, "relationships": {"OWNS": {"style": "DEDICATED_COLLECTION"}}},
    }
    assert EXCLUDE.output_violations(data) == 0
