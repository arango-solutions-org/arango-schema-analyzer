"""Consent through every public surface, CSI provenance, and Unicode name matching (#70, C5).

The Python API, the tool contract, the CLI and MCP all take the same declaration and
reach the same enforcement. These tests pin what each surface accepts, that the CSI
records ``provenance.consent`` exactly as the declaration's bytes and fields give it,
that nothing withheld or declared is repeated in an error or a log, and that names are
folded inside the database the way Python (and contextual-data-fabric) folds them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sys

import pytest

import schema_analyzer.tool as tool_mod
from schema_analyzer import load_consent
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.cache import FilesystemCache
from schema_analyzer.cli import main as cli_main
from schema_analyzer.consent import (
    FOLD_UNVERIFIED,
    INVALID,
    SOURCE_MISMATCH,
    ConsentError,
    fold_table,
    unsafe_characters,
)
from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.mcp_server import _typed_request
from schema_analyzer.snapshot import snapshot_physical_schema
from schema_analyzer.taxonomy import measure_key_containment
from schema_analyzer.tool import run_tool
from schema_analyzer.tool_contract_v1 import validate_response_v1

from .test_consent_attributes import SECRET_VALUES, AttributeDB, assert_nothing_withheld
from .test_consent_collections import MemoryCache, RecordingDB

SCOPE = {"columns": {"accounts": ["tax_id", "address.street", "items.sku"]}}


def document(scope=SCOPE, *, source="arango:crm", mode="exclude", revision=4) -> str:
    return json.dumps(
        {
            "consentVersion": "1",
            "sourceId": source,
            "owner": "crm data owners",
            "decidedAt": "2026-12-03",
            "revision": revision,
            "mode": mode,
            mode: scope,
        },
        indent=2,
    )


DOC = document()
POLICY = load_consent(DOC, expected_source_id="arango:crm")
EXPECTED = {"sha256": hashlib.sha256(DOC.encode("utf-8")).hexdigest(), "revision": 4, "mode": "exclude"}
CONNECTION = {"url": "http://localhost:8529", "database": "crm", "username": "root", "password": "x"}


@pytest.fixture
def database(monkeypatch):
    db = AttributeDB(POLICY)
    connected = []
    monkeypatch.setattr(tool_mod, "_connect_db", lambda conn: connected.append(conn) or db)
    db.connected = connected
    return db


def analyze_request(**options) -> dict:
    return {
        "contractVersion": "1",
        "operation": "analyze",
        "connection": CONNECTION,
        "analysisOptions": {"useCache": False, "consent": {"document": DOC}, **options},
    }


# ── Provenance ────────────────────────────────────────────────────────────


def test_the_csi_records_the_declarations_exact_fingerprint():
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(
        AttributeDB(POLICY), consent=POLICY
    )
    assert POLICY.provenance() == EXPECTED
    csi = to_csi(result)
    assert csi["provenance"]["consent"] == EXPECTED
    assert validate_csi(csi, naming=False) == []
    assert from_csi(csi)["metadata"]["consent"] == EXPECTED  # a round trip keeps it
    assert_nothing_withheld(csi)


def test_without_consent_the_csi_carries_no_consent():
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(RecordingDB())
    assert result.metadata.consent is None
    assert "consent" not in to_csi(result)["provenance"]


@pytest.mark.parametrize(
    "consent",
    [{"sha256": "x" * 64, "revision": 1, "mode": "exclude"}, {"sha256": "a" * 64, "revision": 0, "mode": "exclude"}],
)
def test_the_csi_schema_refuses_a_malformed_consent_record(consent):
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(
        AttributeDB(POLICY), consent=POLICY
    )
    csi = to_csi(result)
    csi["provenance"]["consent"] = consent
    assert validate_csi(csi, naming=False)


def test_provenance_survives_the_filesystem_cache(tmp_path):
    a = AgenticSchemaAnalyzer(llm_provider=None, cache=FilesystemCache(directory=tmp_path))
    a.analyze_physical_schema(AttributeDB(POLICY), consent=POLICY)
    hit = a.analyze_physical_schema(AttributeDB(POLICY), consent=POLICY)
    assert hit.metadata.cache_hit
    assert to_csi(hit)["provenance"]["consent"] == EXPECTED


# ── Tool contract ─────────────────────────────────────────────────────────


def test_the_tool_applies_the_declaration(database):
    resp = run_tool(analyze_request())
    assert resp["ok"] is True, resp
    assert validate_response_v1(resp) == []
    assert resp["result"]["analysis"]["metadata"]["consent"] == EXPECTED
    assert_nothing_withheld(resp)
    csi = run_tool({"contractVersion": "1", "operation": "csi", "input": {"analysis": resp["result"]["analysis"]}})
    assert csi["ok"] is True, csi
    assert csi["result"]["csi"]["provenance"]["consent"] == EXPECTED


def test_the_tool_snapshot_applies_the_declaration(database):
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "snapshot",
            "connection": CONNECTION,
            "analysisOptions": {"consent": {"document": DOC}},
        }
    )
    assert resp["ok"] is True, resp
    assert resp["result"]["snapshot"]["consent"] == EXPECTED
    assert_nothing_withheld(resp)


@pytest.mark.parametrize(
    "consent, message",
    [
        ({"document": "{secret_payroll"}, INVALID),
        ({"document": document(source="arango:secret_hr")}, SOURCE_MISMATCH),
        ({"document": DOC, "sourceId": "arango:secret_other"}, SOURCE_MISMATCH),
    ],
    ids=["malformed", "other-source", "explicit-source-mismatch"],
)
def test_a_refused_declaration_never_reaches_the_database(database, consent, message):
    resp = run_tool({**analyze_request(), "analysisOptions": {"consent": consent}})
    assert resp["ok"] is False
    assert resp["error"] == {"code": "INVALID_ARGUMENT", "message": message}
    assert database.connected == []  # validated before connecting
    assert "secret" not in json.dumps(resp)


def test_an_explicit_source_id_is_honoured(database):
    doc = document(source="arango:registry-name")
    resp = run_tool(
        {**analyze_request(), "analysisOptions": {"consent": {"document": doc, "sourceId": "arango:registry-name"}}}
    )
    assert resp["ok"] is True, resp


def test_request_validation_never_echoes_a_declaration(database):
    # A declaration passed as an object instead of its text: the schema refuses it, and
    # the message says where, not what.
    resp = run_tool({**analyze_request(), "analysisOptions": {"consent": {"document": {"secret_tax_id": 1}}}})
    assert resp["ok"] is False and resp["error"]["code"] == "INVALID_REQUEST"
    assert "secret" not in json.dumps(resp)
    assert "analysisOptions/consent/document" in resp["error"]["message"]


def test_errors_under_consent_name_nothing(database, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def boom(*args, **kwargs):
        raise RuntimeError("failure reading tax_id SECRET-TAX from accounts")

    monkeypatch.setattr(tool_mod, "snapshot_physical_schema", boom)
    resp = run_tool(analyze_request())
    assert resp["ok"] is False and resp["error"]["code"] == "INTERNAL_ERROR"
    assert_nothing_withheld(resp, caplog.text)
    assert "Traceback" not in caplog.text


def test_library_errors_under_consent_keep_their_category_only(database, monkeypatch, caplog):
    from schema_analyzer.errors import SchemaAnalyzerError

    caplog.set_level(logging.DEBUG)

    def named(*args, **kwargs):
        raise SchemaAnalyzerError("Named graph not found or unreadable: secret_graph", code="INVALID_ARGUMENT")

    monkeypatch.setattr(tool_mod, "snapshot_physical_schema", named)
    resp = run_tool(analyze_request())
    assert resp["error"]["code"] == "INVALID_ARGUMENT"
    assert "secret" not in json.dumps(resp) and "secret" not in caplog.text


def test_errors_without_consent_are_unchanged(monkeypatch):
    from schema_analyzer.errors import SchemaAnalyzerError

    def named(*args, **kwargs):
        raise SchemaAnalyzerError("Named graph not found or unreadable: g", code="INVALID_ARGUMENT")

    monkeypatch.setattr(tool_mod, "_connect_db", lambda conn: RecordingDB())
    monkeypatch.setattr(tool_mod, "snapshot_physical_schema", named)
    resp = run_tool({**analyze_request(), "analysisOptions": {}})
    assert resp["error"]["message"] == "Named graph not found or unreadable: g"


def test_incremental_analysis_through_the_tool_keeps_the_declaration(database):
    first = run_tool(analyze_request())["result"]["analysis"]
    again = run_tool({**analyze_request(), "input": {"previousAnalysis": first}})
    assert again["ok"] is True, again
    assert again["result"]["analysis"]["metadata"]["consent"] == EXPECTED
    assert again["result"]["analysis"]["metadata"]["incrementalRefresh"] == "unchanged"
    other = run_tool(
        {
            **analyze_request(),
            "analysisOptions": {"useCache": False, "consent": {"document": document(revision=5)}},
            "input": {"previousAnalysis": first},
        }
    )
    assert other["result"]["analysis"]["metadata"]["incrementalRefresh"] is None  # full run
    assert_nothing_withheld(again, other)


# ── CLI and MCP ───────────────────────────────────────────────────────────


def test_the_cli_takes_a_declaration_file(database, tmp_path, monkeypatch):
    path = tmp_path / "consent.json"
    path.write_bytes(DOC.encode("utf-8"))
    out = tmp_path / "analysis.json"
    code = cli_main(["analyze", "--database", "crm", "--password", "x", "--consent", str(path), "--out", str(out)])
    assert code == 0
    analysis = json.loads(out.read_text("utf-8"))
    assert analysis["metadata"]["consent"]["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert_nothing_withheld(analysis)


def test_the_cli_refuses_an_unreadable_declaration_without_naming_it(database, tmp_path):
    with pytest.raises(SystemExit) as info:
        cli_main(["analyze", "--database", "crm", "--consent", str(tmp_path / "secret_consent.json")])
    assert "secret" not in str(info.value)
    assert database.connected == []


def test_the_mcp_tools_reach_the_same_enforcement(database):
    # What schema_analyzer_analyze does: a typed request through run_tool.
    resp = run_tool(
        _typed_request("analyze", connection=CONNECTION, analysisOptions=analyze_request()["analysisOptions"])
    )
    assert resp["ok"] is True, resp
    assert resp["result"]["analysis"]["metadata"]["consent"] == EXPECTED
    assert_nothing_withheld(resp)


def test_the_mcp_app_applies_the_declaration(database):
    pytest.importorskip("mcp")
    from schema_analyzer.mcp_server import build_app

    app = build_app()
    result = asyncio.run(
        app.call_tool(
            "schema_analyzer_analyze",
            {"connection": CONNECTION, "analysisOptions": analyze_request()["analysisOptions"]},
        )
    )
    text = json.dumps(result, default=str)
    assert EXPECTED["sha256"] in text
    for secret in SECRET_VALUES:
        assert secret not in text


# ── Unicode name matching (provisional U8) ────────────────────────────────


def test_the_fold_table_reproduces_case_folding_for_every_code_point():
    table = fold_table()
    for cp in range(sys.maxunicode + 1):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        c = chr(cp)
        assert c.casefold() == "".join(table.get(x, x) for x in c.lower()), hex(cp)
    for s in ("Straße", "STRASSE", "ΟΔΟΣ", "ﬁle", "İstanbul", "ǅ"):
        assert s.casefold() == "".join(table.get(x, x) for x in s.lower())


def test_no_fold_table_entry_is_ascii():
    # The AQL fold skips the table for a name LOWER leaves all ASCII; that is exact only
    # while nothing ASCII is in it.
    assert all(not c.isascii() for c in fold_table())


def test_a_server_that_agrees_records_no_unsafe_characters_and_warns_of_none():
    db = AttributeDB(POLICY)  # every block's LOWER matches the running Python's
    snap = snapshot_physical_schema(db, consent=POLICY)
    assert "consent_unsafe_characters" not in snap
    assert not any("consentUnsafe" in bv for _, bv in db.queries)
    assert any("@blocks" in q for q, _ in db.queries)  # the check did run
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(
        db, consent=POLICY, use_cache=False
    )
    assert not any("character(s) differently" in w for w in result.metadata.warnings)


def test_a_server_that_lowercases_differently_marks_those_characters_unsafe():
    # A server that leaves U+2C00 (Glagolitic capital) unchanged. Every supported Python
    # lower-cases it (Unicode 4.1); U+2C2F only from Unicode 14 (Python 3.11).
    block = (0x2C00, 0x2CFF)
    lowered = {cp: chr(cp).lower() for cp in range(*block) if chr(cp).lower() != chr(cp) and cp != 0x2C00}
    assert unsafe_characters(lowered, [block]) == ("Ⰰ",)
    agreeing = {cp: chr(cp).lower() for cp in range(*block) if chr(cp).lower() != chr(cp)}
    assert unsafe_characters(agreeing, [block]) == ()


def test_unsafe_characters_withhold_names_and_warn():
    db = AttributeDB(POLICY)
    db.server_lower = {0x2C00: "Ⰰ"}  # the server leaves it upper case
    snap = snapshot_physical_schema(db, consent=POLICY)
    assert snap["consent_unsafe_characters"] == 1
    projected = [bv for _, bv in db.queries if "consentUnsafe" in bv]
    assert projected and all(bv["consentUnsafe"] == ["Ⰰ"] for bv in projected)
    result = AgenticSchemaAnalyzer(llm_provider=None, cache=MemoryCache()).analyze_physical_schema(
        db, consent=POLICY, use_cache=False
    )
    assert any("folds 1 character" in w for w in result.metadata.warnings)


def test_a_server_whose_folding_cannot_be_checked_is_refused_before_any_document_is_read():
    db = AttributeDB(POLICY)

    def unavailable(query, blocks):
        raise RuntimeError("query failed")

    db.fold_rows = unavailable
    with pytest.raises(ConsentError) as info:
        snapshot_physical_schema(db, consent=POLICY)
    assert str(info.value) == FOLD_UNVERIFIED
    assert not any("@@c" in q and "consentDoc" in q for q, _ in db.queries)


def test_names_are_folded_in_the_query_with_the_table():
    expr, binds = load_consent(
        document({"columns": {"accounts": ["straße"]}}), expected_source_id="arango:crm"
    ).projection("accounts")
    assert "@consentFold" in expr and binds["consentFold"]["ß"] == "ss"
    assert "strasse" in json.dumps(binds)


def test_a_policy_without_attribute_rules_skips_the_parity_check():
    tables_only = load_consent(document({"tables": ["payroll"]}), expected_source_id="arango:crm")
    db = RecordingDB()
    snapshot_physical_schema(db, consent=tables_only)
    assert not any("@blocks" in json.dumps(bv) or "blocks" in bv for _, bv in db.queries)


# ── Taxonomy ──────────────────────────────────────────────────────────────


def test_taxonomy_never_probes_a_withheld_collection(monkeypatch, caplog):
    import schema_analyzer.taxonomy as taxonomy

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(taxonomy, "TAXONOMY_AVAILABLE", True)
    monkeypatch.setattr(taxonomy, "KeyContainment", lambda **kw: kw, raising=False)
    monkeypatch.setattr(taxonomy, "SpecializationMeasurement", lambda **kw: kw, raising=False)
    withholding = load_consent(document({"tables": ["payroll"]}), expected_source_id="arango:crm")
    db = RecordingDB()

    def failing(query, bind_vars=None):
        db.queries.append((query, dict(bind_vars or {})))
        raise RuntimeError("probe failed near payroll SECRET")

    db.aql.execute = failing
    mapping = {
        "entities": {
            "Account": {"style": "COLLECTION", "collectionName": "accounts"},
            "Product": {"style": "COLLECTION", "collectionName": "products"},
            "Payroll": {"style": "COLLECTION", "collectionName": "payroll"},
        }
    }
    measure_key_containment(db, mapping, consent=withholding)
    probed = {v for _, bv in db.queries for k, v in bv.items() if k in ("@child", "parent", "@parent")}
    assert probed and "payroll" not in probed
    assert "SECRET" not in caplog.text and "payroll" not in caplog.text


def test_unchanged_without_consent():
    # The policy is optional everywhere: no consent, no parity check, no new query shapes.
    db = RecordingDB()
    snapshot_physical_schema(db)
    assert not any("consent" in q for q, _ in db.queries)
    assert not any("blocks" in bv for _, bv in db.queries)
