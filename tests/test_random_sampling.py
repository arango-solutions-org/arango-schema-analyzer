"""Random document sampling where the server can take one (PRD §3.4, "Which documents are read").

A stand-in for ArangoDB 4.0's ``COLLECTION_SAMPLE`` wraps the golden-snapshot FakeDB: a
seeded draw that, like the real one, gives a prefix for a smaller ``n``. Every other
query runs against the documents the read names, so the counts below are what the
analyzer would compute from those documents.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.defaults import DEFAULT_SAMPLING_SEED, PROPERTY_SAMPLE_PER_UNREACHED_TYPE
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.sampling import Sampler, normalize_seed, report_from_snapshot
from schema_analyzer.snapshot import _Bucket, _needs_own_read, snapshot_physical_schema
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import validate_request_v1, validate_response_v1

from .test_snapshot_golden import FakeCollection, FakeDB


class _UnknownFunction(Exception):
    """What python-arango raises for AQL 1540 on a server without the function."""

    error_code = 1540


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class SamplingDB(FakeDB):
    """The golden FakeDB plus ``COLLECTION_SAMPLE`` (or, ``has_sample=False``, a 3.x server)."""

    def __init__(
        self,
        samples: dict[str, list[dict[str, Any]]],
        *,
        has_sample: bool = True,
        version: str | None = "4.0.1-nightly",
        fail_draw: tuple[str, ...] = (),
        fail_own_allowed_read: bool = False,
    ) -> None:
        collections = {
            name: FakeCollection(
                col_type=3 if docs and "_from" in docs[0] else 2,
                count=len(docs),
                indexes=[],
                properties={"type": 3 if docs and "_from" in docs[0] else 2},
            )
            for name, docs in samples.items()
        }
        super().__init__(collections=collections, graphs=[], graph_props={}, samples=samples)
        self._version = version
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.draws: list[tuple[str, int, str]] = []
        inner = self.aql.execute

        def execute(query: str, bind_vars: dict[str, Any] | None = None):
            bind = dict(bind_vars or {})
            self.queries.append((query, bind))
            if "COLLECTION_SAMPLE(@@c, 0," in query:
                if not has_sample:
                    raise _UnknownFunction("AQL: usage of unknown function 'COLLECTION_SAMPLE()'")
                return iter([True])
            if "COLLECTION_SAMPLE(@@c, @n," in query:
                if not has_sample:
                    raise _UnknownFunction("unknown function")
                name, n, seed = bind["@c"], bind["n"], bind["seed"]
                if name in fail_draw:
                    raise RuntimeError("shard unavailable")
                self.draws.append((name, n, seed))
                keys = sorted((d["_key"] for d in self._samples[name]), key=lambda k: _sha(f"{seed}:{k}"))
                return iter([keys[:n]])
            if fail_own_allowed_read and "MD5(CONCAT(@seed" in query and "INTO g = {v: val, n}" in query:
                raise RuntimeError("query killed")
            name = bind.get("@c")
            docs = self._samples.get(name)
            if docs is not None and ("keys" in bind or "MD5(CONCAT(@seed" in query):
                if "keys" in bind:
                    wanted = set(bind["keys"])
                    view = [d for d in docs if d["_key"] in wanted]
                else:
                    seed = bind["seed"]
                    view = sorted(docs, key=lambda d: hashlib.md5(f"{seed}/{d['_key']}".encode()).hexdigest())
                self._samples[name] = view
                try:
                    return iter(list(inner(query, bind)))
                finally:
                    self._samples[name] = docs
            return inner(query, bind)

        self.aql.execute = execute

    def version(self) -> str | None:
        if self._version is None:
            raise RuntimeError("no version endpoint")
        return self._version


def _assets() -> list[dict[str, Any]]:
    """10,000 documents loaded one type at a time: Device, then Port, then Site.

    Only the newest 11% of Devices carry ``firmware``: the first documents never see it.
    """
    docs: list[dict[str, Any]] = []
    for i in range(9000):
        doc: dict[str, Any] = {"_key": f"d{i:05d}", "type": "Device", "name": f"dev{i}"}
        if i >= 8010:
            doc["firmware"] = "v2"
        docs.append(doc)
    docs += [{"_key": f"p{i:05d}", "type": "Port", "speed": 10} for i in range(850)]
    docs += [{"_key": f"s{i:05d}", "type": "Site", "city": "Oslo"} for i in range(150)]
    return docs


def _snapshot(db: SamplingDB, **kwargs: Any) -> dict[str, Any]:
    return snapshot_physical_schema(db, property_sample_limit=1000, **kwargs)


def _observed(snap: dict[str, Any], name: str = "assets") -> dict[str, Any]:
    return next(c for c in snap["collections"] if c["name"] == name)["observed_fields"]


# ── Which documents are read ────────────────────────────────────────────────


def test_first_documents_miss_what_a_random_sample_finds() -> None:
    first = _observed(_snapshot(SamplingDB({"assets": _assets()}), sampling="first"))
    assert first["sampled_by_type"]["Device"] == 1000
    assert "firmware" not in first["field_counts_by_type"]["Device"]

    snap = _snapshot(SamplingDB({"assets": _assets()}))
    assert snap["sampling"] == {"method": "random", "seed": DEFAULT_SAMPLING_SEED}
    obs = _observed(snap)
    devices = obs["sampled_by_type"]["Device"]
    assert 850 <= devices <= 950  # about 90% of the sample
    firmware = obs["field_counts_by_type"]["Device"]["firmware"]
    assert 0.06 < firmware / devices < 0.16  # the newest 11%, seen


def test_without_the_function_a_snapshot_is_unchanged() -> None:
    plain = _snapshot(SamplingDB({"assets": _assets()}), sampling="first")
    sampler = Sampler()
    on_3x = _snapshot(SamplingDB({"assets": _assets()}, has_sample=False), _sampler=sampler)
    assert on_3x == plain
    assert "sampling" not in on_3x
    assert sampler.report() == {
        "method": "first",
        "fallbackReason": "COLLECTION_SAMPLE is not available on this server",
    }


def test_first_never_probes() -> None:
    db = SamplingDB({"assets": _assets()})
    sampler = Sampler("first")
    _snapshot(db, _sampler=sampler)
    assert not [q for q, _ in db.queries if "COLLECTION_SAMPLE" in q]
    assert sampler.report() == {"method": "first"}
    assert sampler.server_version == "4.0.1-nightly"


def test_a_probe_answer_that_is_not_true_means_first_documents() -> None:
    # The golden FakeDB answers every unknown query with nothing: not a real server.
    sampler = Sampler()
    sampler.start(FakeDB(collections={}, graphs=[], graph_props={}, samples={}), "c", draw_size=10)
    assert not sampler.random
    assert sampler.report()["fallbackReason"] == "COLLECTION_SAMPLE probe gave an unexpected answer"


def test_each_collection_is_drawn_once_and_every_read_takes_a_prefix() -> None:
    links = [{"_key": f"e{i}", "_from": f"assets/d{i:05d}", "_to": "assets/s00000", "w": i} for i in range(40)]
    db = SamplingDB({"assets": _assets(), "links": links})
    _snapshot(db, nested_field_depth=1)
    assert sorted(name for name, _, _ in db.draws) == ["assets", "links"]
    assert {n for _, n, _ in db.draws} == {1000}  # the largest read: probe and counting pass
    drawn = sorted((d["_key"] for d in _assets()), key=lambda k: _sha(f"{DEFAULT_SAMPLING_SEED}:{k}"))
    key_reads = [b["keys"] for q, b in db.queries if b.get("@c") == "assets" and "keys" in b]
    assert {len(k) for k in key_reads} == {1000}  # the type-field probe and the counting pass
    probe = [b for q, b in db.queries if b.get("@c") == "assets" and "FOR k IN ATTRIBUTES(d) RETURN [k," in q]
    assert [b["keys"] for b in probe] == [drawn[:1000]]
    assert all(k == drawn[: len(k)] for k in key_reads)
    # The nested walk reads each type value's first 10 in seeded order ...
    nested = [b for q, b in db.queries if b.get("@c") == "assets" and q.endswith("RETURN d")]
    assert sorted(b["val"] for b in nested) == ["Device", "Port", "Site"]
    assert all(b["seed"] == DEFAULT_SAMPLING_SEED and b["lim"] == 10 for b in nested)
    # ... and an untyped collection the first 10 keys of its draw. Edges are sampled too.
    links_keys = [b["keys"] for q, b in db.queries if b.get("@c") == "links" and "keys" in b]
    assert {len(k) for k in links_keys} == {40, 10}  # all 40 edges fit the draw
    assert any("keys" in b for q, b in db.queries if b.get("@c") == "links" and "PUSH(ATTRIBUTES(d), null)" in q)


def test_type_detection_still_reads_every_document() -> None:
    db = SamplingDB({"assets": _assets()})
    snap = _snapshot(db)
    counts = {i["value"]: i["count"] for i in snap["collections"][0]["sample_field_value_counts"]["type"]}
    assert counts == {"Device": 9000, "Port": 850, "Site": 150}
    collect = [b for q, b in db.queries if "COLLECT val = " in q]
    assert collect and not any("keys" in b for b in collect)


# ── Type values the sample under-represents ─────────────────────────────────


def test_rare_type_values_are_read_on_their_own_in_seeded_order() -> None:
    db = SamplingDB({"assets": _assets()})
    obs = _observed(_snapshot(db))
    # Port (~85 sampled) and Site (~15) each rest on 100 documents, not a handful.
    assert obs["sampled_by_type"]["Port"] == PROPERTY_SAMPLE_PER_UNREACHED_TYPE
    assert obs["sampled_by_type"]["Site"] == PROPERTY_SAMPLE_PER_UNREACHED_TYPE
    assert obs["field_counts_by_type"]["Site"] == {"city": 100}
    own = [b for q, b in db.queries if "MD5(CONCAT(@seed" in q and "PUSH(ATTRIBUTES(d), null)" in q]
    assert sorted(b["val"] for b in own) == ["Port", "Site"]  # Device has ~900: not re-read
    assert all(b["seed"] == DEFAULT_SAMPLING_SEED and b["lim"] == 100 for b in own)


def test_a_rare_value_read_on_its_own_replaces_its_allowed_values() -> None:
    docs = _assets()
    for i, d in enumerate(d for d in docs if d["type"] == "Site"):
        d["region"] = "north" if i % 2 else "south"
    obs = _observed(_snapshot(SamplingDB({"assets": docs}), allowed_value_limit=10))
    region = obs["allowed_values_by_type"]["Site"]["region"]
    assert sum(v["count"] for v in region["values"]) == PROPERTY_SAMPLE_PER_UNREACHED_TYPE


def test_a_failed_own_read_of_allowed_values_leaves_no_list_from_the_sample() -> None:
    # Site's counts come from its own read, which replaces the sample's Sites. When
    # that read's allowed values fail, no list is the safe outcome: the sample's list
    # describes documents the counts no longer include.
    docs = _assets()
    for d in docs:
        if d["type"] == "Site":
            d["region"] = "north"
    kept = _observed(_snapshot(SamplingDB({"assets": docs}), allowed_value_limit=10))
    assert kept["allowed_values_by_type"]["Site"]["region"]["values"] == [{"value": "north", "count": 100}]

    db = SamplingDB({"assets": docs}, fail_own_allowed_read=True)
    obs = _observed(_snapshot(db, allowed_value_limit=10))
    assert obs["sampled_by_type"]["Site"] == PROPERTY_SAMPLE_PER_UNREACHED_TYPE
    assert "Site" not in obs.get("allowed_values_by_type", {})


def test_when_a_value_gets_its_own_read() -> None:
    def bucket(n: int) -> _Bucket:
        b = _Bucket()
        b.sampled = n
        return b

    assert _needs_own_read(None, 500, random=False)  # unreached: always
    assert not _needs_own_read(bucket(5), 500, random=False)  # first documents: as before
    assert _needs_own_read(bucket(5), 500, random=True)
    assert not _needs_own_read(bucket(5), 5, random=True)  # the sample already holds all of it
    assert _needs_own_read(bucket(5), None, random=True)  # unknown total: read
    assert not _needs_own_read(bucket(PROPERTY_SAMPLE_PER_UNREACHED_TYPE), 10**6, random=True)


# ── Repeatable, and where a draw fails ──────────────────────────────────────


def test_same_seed_same_snapshot_and_another_seed_another_sample() -> None:
    once = _snapshot(SamplingDB({"assets": _assets()}))
    again = _snapshot(SamplingDB({"assets": _assets()}))
    assert once == again
    other_db = SamplingDB({"assets": _assets()})
    other = _snapshot(other_db, sampling_seed="42")
    assert other["sampling"]["seed"] == "42"
    assert {s for _, _, s in other_db.draws} == {"42"}
    assert _observed(other)["field_counts_by_type"] != _observed(once)["field_counts_by_type"]


def test_a_collection_whose_draw_fails_reads_its_first_documents() -> None:
    db = SamplingDB({"assets": _assets(), "other": [{"_key": "1", "x": 1}]}, fail_draw=("assets",))
    sampler = Sampler()
    snap = _snapshot(db, _sampler=sampler)
    assert snap["sampling"] == {"method": "random", "seed": DEFAULT_SAMPLING_SEED, "fallback_collections": ["assets"]}
    assert sampler.report()["fallbackCollections"] == ["assets"]
    assets_reads = [b for q, b in db.queries if b.get("@c") == "assets" and "PUSH(ATTRIBUTES(d), null)" in q]
    assert not any("keys" in b or "seed" in b for b in assets_reads)
    assert _observed(snap)["sampled_by_type"]["Device"] == 1000  # first documents, as on 3.x


def test_seed_and_mode_are_checked() -> None:
    assert normalize_seed(None) == DEFAULT_SAMPLING_SEED
    assert normalize_seed("007") == "7"
    assert normalize_seed(str(2**64 - 1)) == str(2**64 - 1)
    for bad in ("abc", "", "-1", "1.5", 12345, str(2**64)):
        with pytest.raises(SchemaAnalyzerError) as exc:
            normalize_seed(bad)
        assert exc.value.code == "INVALID_ARGUMENT"
    with pytest.raises(SchemaAnalyzerError):
        Sampler("random")
    with pytest.raises(SchemaAnalyzerError):
        snapshot_physical_schema(SamplingDB({"assets": _assets()}), sampling_seed="x")


def test_report_from_a_snapshot_taken_elsewhere() -> None:
    assert report_from_snapshot({"sampling": {"method": "random", "seed": "9"}}) == {"method": "random", "seed": "9"}
    assert report_from_snapshot({}) == {"method": "first"}


# ── Recorded on the analysis ────────────────────────────────────────────────


def test_analysis_records_sampling_and_server_version() -> None:
    random_meta = AgenticSchemaAnalyzer().analyze_physical_schema(SamplingDB({"assets": _assets()}), use_cache=False)
    assert random_meta.metadata.sampling == {"method": "random", "seed": DEFAULT_SAMPLING_SEED}
    assert random_meta.metadata.server_version == "4.0.1-nightly"

    on_3x = AgenticSchemaAnalyzer().analyze_physical_schema(
        SamplingDB({"assets": _assets()}, has_sample=False, version="3.12.4"), use_cache=False
    )
    assert on_3x.metadata.sampling == {
        "method": "first",
        "fallbackReason": "COLLECTION_SAMPLE is not available on this server",
    }
    assert on_3x.metadata.server_version == "3.12.4"

    seeded = AgenticSchemaAnalyzer().analyze_physical_schema(
        SamplingDB({"assets": _assets()}, version=None), sampling_seed="5", use_cache=False
    )
    assert seeded.metadata.sampling == {"method": "random", "seed": "5"}
    assert seeded.metadata.server_version is None


def test_random_and_first_never_share_a_cached_result(tmp_path: Path) -> None:
    cache = FilesystemCache(tmp_path)
    first = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(
        SamplingDB({"assets": _assets()}), sampling="first"
    )
    rand = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(SamplingDB({"assets": _assets()}))
    assert rand.metadata.cache_hit is False
    assert rand.metadata.physical_schema_fingerprint != first.metadata.physical_schema_fingerprint
    other_seed = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(
        SamplingDB({"assets": _assets()}), sampling_seed="42"
    )
    assert other_seed.metadata.cache_hit is False

    # A cache hit names this run's sampling and server, which are not frozen into the entry.
    for entry in tmp_path.glob("*.json"):
        assert not {"sampling", "server_version"} & set(json.loads(entry.read_text())["metadata"])
    hit = AgenticSchemaAnalyzer(cache=cache).analyze_physical_schema(SamplingDB({"assets": _assets()}, version="4.0.2"))
    assert hit.metadata.cache_hit is True
    assert hit.metadata.sampling == {"method": "random", "seed": DEFAULT_SAMPLING_SEED}
    assert hit.metadata.server_version == "4.0.2"


# ── Through the tool contract ───────────────────────────────────────────────


def _request(**options: Any) -> dict[str, Any]:
    return {
        "contractVersion": "1",
        "operation": "analyze",
        "connection": {"url": "http://localhost:8529", "database": "db", "password": "x"},
        "analysisOptions": {"useCache": False, **options},
    }


def test_contract_declares_the_settings() -> None:
    assert validate_request_v1(_request(sampling="first", samplingSeed="18446744073709551615")) == []
    assert validate_request_v1(_request(sampling="random"))
    assert validate_request_v1(_request(samplingSeed="12a"))
    assert validate_request_v1(_request(samplingSeed=42))


def test_settings_reach_the_analysis_through_run_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    db = SamplingDB({"assets": _assets()})
    monkeypatch.setattr("schema_analyzer.tool._connect_db", lambda conn: db)
    resp = run_tool(_request(samplingSeed="77", propertySampleLimit=1000))
    assert resp["ok"] is True, resp.get("error")
    assert validate_response_v1(resp) == []
    meta = resp["result"]["analysis"]["metadata"]
    assert meta["sampling"] == {"method": "random", "seed": "77"}
    assert meta["serverVersion"] == "4.0.1-nightly"
    assert {s for _, _, s in db.draws} == {"77"}

    on_3x = SamplingDB({"assets": _assets()}, has_sample=False)
    monkeypatch.setattr("schema_analyzer.tool._connect_db", lambda conn: on_3x)
    meta = run_tool(_request())["result"]["analysis"]["metadata"]
    assert meta["sampling"]["method"] == "first"
    assert meta["sampling"]["fallbackReason"]

    first = SamplingDB({"assets": _assets()})
    monkeypatch.setattr("schema_analyzer.tool._connect_db", lambda conn: first)
    meta = run_tool(_request(sampling="first"))["result"]["analysis"]["metadata"]
    assert meta["sampling"] == {"method": "first"}
    assert not first.draws


def test_snapshot_operation_takes_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    db = SamplingDB({"assets": _assets()})
    monkeypatch.setattr("schema_analyzer.tool._connect_db", lambda conn: db)
    resp = run_tool({**_request(samplingSeed="3"), "operation": "snapshot"})
    assert resp["ok"] is True, resp.get("error")
    assert {s for _, _, s in db.draws} == {"3"}
