"""The consent policy: loading, validating and matching a declaration (issue #70).

No database here: these tests pin what :func:`load_consent` refuses, the fingerprint it
records, and what a :class:`ConsentPolicy` offers. The shared vectors in
``docs/consent/v1/consent_policy_vectors.json`` are the cases contextual-data-fabric and
r2g-arango run against their own matching.
"""

from __future__ import annotations

import builtins
import dataclasses
import hashlib
import json
from pathlib import Path

import pytest

from schema_analyzer import consent
from schema_analyzer.consent import (
    AMBIGUOUS,
    INVALID,
    SOURCE_MISMATCH,
    TOO_LARGE,
    UNREADABLE,
    ConsentError,
    ConsentPolicy,
    default_source_id,
    load_consent,
)
from schema_analyzer.errors import SchemaAnalyzerError

ROOT = Path(__file__).resolve().parents[1]
VECTORS = json.loads((ROOT / "docs" / "consent" / "v1" / "consent_policy_vectors.json").read_text("utf-8"))
SOURCE = "arango:crm"
REFUSALS = {INVALID, TOO_LARGE, UNREADABLE, SOURCE_MISMATCH, AMBIGUOUS}


def declaration(scope=None, *, mode=None, **overrides):
    doc = {
        "consentVersion": "1",
        "sourceId": SOURCE,
        "owner": "crm data owners",
        "decidedAt": "2026-11-23",
        "revision": 3,
    }
    if mode is not None:
        doc["mode"] = mode
    doc[mode or "exclude"] = scope if scope is not None else {"tables": ["secret_payroll"]}
    doc.update(overrides)
    return doc


def text(doc) -> str:
    return json.dumps(doc)


def load(doc, **kwargs) -> ConsentPolicy:
    return load_consent(text(doc), expected_source_id=kwargs.pop("source", SOURCE), **kwargs)


def refused(raw, expected: str = INVALID, source: str = SOURCE) -> ConsentError:
    with pytest.raises(ConsentError) as info:
        load_consent(raw, expected_source_id=source)
    assert str(info.value) == expected
    return info.value


# ── Fingerprint and identity ──────────────────────────────────────────────


def test_fingerprint_is_the_sha256_of_the_original_bytes():
    raw = text(declaration()).encode("utf-8")
    policy = load_consent(raw, expected_source_id=SOURCE)
    assert policy.sha256 == hashlib.sha256(raw).hexdigest()
    assert policy.provenance() == {"sha256": policy.sha256, "revision": 3, "mode": "exclude"}


def test_bytes_text_and_path_give_the_same_fingerprint(tmp_path):
    raw = text(declaration())
    path = tmp_path / "consent.json"
    path.write_bytes(raw.encode("utf-8"))
    digests = {
        load_consent(raw.encode("utf-8"), expected_source_id=SOURCE).sha256,
        load_consent(raw, expected_source_id=SOURCE).sha256,
        load_consent(path, expected_source_id=SOURCE).sha256,
    }
    assert len(digests) == 1


def test_reformatting_changes_the_fingerprint():
    # The fingerprint is the file's, not the content's: no canonical form (provisional U1).
    doc = declaration()
    assert (
        load_consent(json.dumps(doc), expected_source_id=SOURCE).sha256
        != load_consent(json.dumps(doc, indent=2), expected_source_id=SOURCE).sha256
    )


def test_a_path_is_opened_and_read_once(tmp_path, monkeypatch):
    path = tmp_path / "consent.json"
    path.write_text(text(declaration()), "utf-8")
    opened = []
    real_open = builtins.open

    def counting_open(file, *args, **kwargs):
        opened.append(file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    load_consent(path, expected_source_id=SOURCE)
    assert opened == [path]


def test_a_str_is_the_document_never_a_file_name(tmp_path):
    path = tmp_path / "consent.json"
    path.write_text(text(declaration()), "utf-8")
    refused(str(path))


def test_the_policy_is_frozen_and_its_repr_names_nothing():
    policy = load(declaration({"tables": ["secret_payroll"], "columns": {"secret_accounts": ["tax_id"]}}))
    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.mode = "allow"  # type: ignore[misc]
    shown = repr(policy)
    assert "secret" not in shown and SOURCE not in shown
    assert policy.sha256 in shown


def test_mode_defaults_to_exclude():
    assert load(declaration()).mode == "exclude"
    assert load(declaration({"tables": ["products"]}, mode="allow")).mode == "allow"


# ── Source identity (provisional U2) ──────────────────────────────────────


def test_default_source_id():
    assert default_source_id("crm") == "arango:crm"


def test_a_declaration_for_another_source_is_refused():
    error = refused(text(declaration(sourceId="arango:secret_hr")), SOURCE_MISMATCH)
    assert "secret_hr" not in str(error) and "crm" not in str(error)


def test_source_ids_compare_exactly():
    refused(text(declaration()), SOURCE_MISMATCH, source="arango:CRM")


# ── Malformed input ───────────────────────────────────────────────────────


@pytest.mark.parametrize("vector", [v for v in VECTORS["declarations"] if not v["valid"]], ids=lambda v: v["name"])
def test_schema_invalid_vectors_are_refused(vector):
    doc = dict(vector["document"], sourceId=SOURCE) if vector["document"].get("sourceId") else vector["document"]
    refused(text(doc))


@pytest.mark.parametrize("vector", [v for v in VECTORS["declarations"] if v["valid"]], ids=lambda v: v["name"])
def test_schema_valid_vectors_load(vector):
    load_consent(text(vector["document"]), expected_source_id=vector["document"]["sourceId"])


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff\xfe not utf-8",
        "not json",
        "[]",
        "null",
        "﻿" + json.dumps(declaration()),
        '{"consentVersion": "1", "consentVersion": "1"}',
        "[" * 100_000 + "]" * 100_000,
        json.dumps(declaration()).replace('"revision": 3', '"revision": NaN'),
    ],
    ids=["not-utf8", "not-json", "array", "null", "bom", "duplicate-key", "deep-nesting", "nan"],
)
def test_malformed_input_is_refused(raw):
    refused(raw)


def test_a_repeated_key_anywhere_is_refused():
    raw = text(declaration()).replace('"owner"', '"sourceId": "arango:other", "owner"', 1)
    refused(raw)


@pytest.mark.parametrize(
    "scope",
    [
        # The same collection twice under columns: a reader keeping the last would drop secret_tax_id.
        '{"columns": {"secret_accounts": ["secret_tax_id"], "secret_accounts": ["email"]}}',
        '{"tables": ["secret_payroll"], "tables": []}',
        '{"columns": {"secret_accounts": ["secret_tax_id"]}, "columns": {}}',
    ],
    ids=["collection-in-columns", "tables", "columns"],
)
def test_a_repeated_key_inside_a_scope_is_refused_before_a_policy_exists(scope, monkeypatch):
    # Repeated keys are refused (deliberately stricter than CDF's json.loads; see the module
    # docstring), at any depth, before any policy is built, naming nothing.
    built = []
    monkeypatch.setattr(consent, "ConsentPolicy", lambda **kw: built.append(kw))
    raw = text(declaration()).replace('{"tables": ["secret_payroll"]}', scope)
    assert scope in raw
    error = refused(raw)
    assert built == []
    assert "secret" not in str(error)


def test_an_unsupported_input_type_is_refused():
    refused(42)  # type: ignore[arg-type]


def test_a_missing_file_is_refused_without_its_path(tmp_path):
    error = refused(tmp_path / "secret_consent.json", UNREADABLE)
    assert "secret" not in str(error)


@pytest.mark.parametrize(
    "overrides",
    [
        {"sourceId": "   "},
        {"owner": "  "},
        {"exclude": {"tables": ["  "]}},
        {"exclude": {"columns": {" ": ["tax_id"]}}},
    ],
    ids=["blank-source", "blank-owner", "blank-collection", "blank-collection-key"],
)
def test_blank_names_are_refused(overrides):
    refused(text(declaration(**overrides)), INVALID, source=overrides.get("sourceId", SOURCE))


@pytest.mark.parametrize("path", ["a..b", ".a", "a.", " . ", "address. "])
def test_malformed_attribute_paths_are_refused(path):
    refused(text(declaration({"columns": {"accounts": [path]}})))


@pytest.mark.parametrize("path", ["_key", "_from", "_to.x", "_ID", "_rev"])
def test_system_attributes_are_refused(path):
    # Provisional (U4): the analyzer always keeps them, so naming one cannot be honoured.
    refused(text(declaration({"columns": {"accounts": [path]}})))


def test_a_system_like_attribute_that_is_not_one_loads():
    load(declaration({"columns": {"accounts": ["_keyword", "key"]}}))


# ── Operational limits ────────────────────────────────────────────────────


def test_an_oversized_declaration_is_refused(monkeypatch):
    raw = text(declaration())
    monkeypatch.setattr(consent, "CONSENT_MAX_BYTES", len(raw.encode("utf-8")) - 1)
    refused(raw, TOO_LARGE)


def test_an_oversized_file_is_refused_reading_at_most_one_byte_past_the_limit(tmp_path, monkeypatch):
    path = tmp_path / "consent.json"
    path.write_text(text(declaration()) + " " * 10_000, "utf-8")
    monkeypatch.setattr(consent, "CONSENT_MAX_BYTES", 64)
    reads = []
    real_open = builtins.open

    class Recording:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()

        def read(self, size=-1):
            reads.append(size)
            return self._f.read(size)

    monkeypatch.setattr(builtins, "open", lambda *a, **k: Recording(real_open(*a, **k)))
    refused(path, TOO_LARGE)
    assert reads == [65]


def test_too_many_names_are_refused(monkeypatch):
    monkeypatch.setattr(consent, "CONSENT_MAX_NAMES", 2)
    refused(text(declaration({"tables": ["a", "b"], "columns": {"c": ["d"]}})))
    load(declaration({"tables": ["a"], "columns": {"c": ["d"]}}))


def test_too_deep_or_too_long_paths_are_refused(monkeypatch):
    monkeypatch.setattr(consent, "CONSENT_MAX_PATH_SEGMENTS", 3)
    monkeypatch.setattr(consent, "CONSENT_MAX_PATH_LENGTH", 10)
    load(declaration({"columns": {"accounts": ["a.b.c"]}}))
    refused(text(declaration({"columns": {"accounts": ["a.b.c.d"]}})))
    refused(text(declaration({"columns": {"accounts": ["abcdefghijk"]}})))


# ── Name-safe refusals ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, source",
    [
        (text(declaration({"tables": ["secret_payroll"]}, consentVersion="2")), SOURCE),
        (text(declaration({"columns": {"secret_accounts": ["secret_tax_id", "a..b"]}})), SOURCE),
        (text(declaration({"tables": ["secret_payroll"]}, sourceId="arango:secret_hr")), SOURCE),
        (text(declaration({"tables": ["secret_payroll"]}, unexpected_secret_key=1)), SOURCE),
        ('{"secret_payroll": ', SOURCE),
    ],
    ids=["schema", "semantic", "source", "unknown-key", "syntax"],
)
def test_refusals_repeat_nothing_from_the_declaration(raw, source):
    with pytest.raises(ConsentError) as info:
        load_consent(raw, expected_source_id=source)
    error = info.value
    assert str(error) in REFUSALS
    assert "secret" not in str(error) and "crm" not in str(error)
    assert error.__cause__ is None and error.__suppress_context__
    assert isinstance(error, SchemaAnalyzerError) and error.code == "INVALID_ARGUMENT"


# ── Matching: the shared vectors ──────────────────────────────────────────


def policy_for(mode: str, scope: dict) -> ConsentPolicy:
    return load(declaration(scope, mode=None if mode == "exclude" else mode))


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_policy_vectors(case):
    policy = policy_for(case["mode"], case["scope"])
    if case["column"] is None:
        assert policy.allows_collection(case["table"]) is case["offered"]
    else:
        assert policy.allows_attribute(case["table"], case["column"]) is case["offered"]


@pytest.mark.parametrize("case", VECTORS["collisions"], ids=lambda c: c["name"])
def test_collision_vectors(case):
    # Provisional (U8): pending Arthur, marked "pending" in the vectors.
    assert case["pending"] == "U8"
    policy = policy_for(case["mode"], case["scope"])

    def run():
        if "collection" in case:
            return policy.allowed_attributes(case["collection"], case["names"])
        return policy.allowed_collections(case["names"])

    if case["expect"] == "refused":
        with pytest.raises(ConsentError) as info:
            run()
        assert str(info.value) == AMBIGUOUS
    else:
        assert run() == case["expect"]["offered"]


def test_vectors_cover_both_modes_nesting_case_and_qualified_names():
    names = " ".join(c["name"] for c in VECTORS["cases"])
    assert {c["mode"] for c in VECTORS["cases"]} == {"exclude", "allow"}
    for needle in ("nested", "parent", "case-insensitively", "qualified", "quotes"):
        assert needle in names


# ── Normalisation ─────────────────────────────────────────────────────────


def test_duplicates_and_children_of_listed_parents_add_nothing():
    plain = load(declaration({"tables": ["payroll"], "columns": {"accounts": ["address"]}}))
    noisy = load(
        declaration(
            {
                "tables": ["payroll", "Payroll", "payroll"],
                "columns": {"accounts": ["address", "address.street", "Address"], "Accounts": ["address.city"]},
            }
        )
    )
    assert (noisy.tables, noisy.columns) == (plain.tables, plain.columns)


def test_an_unknown_name_in_a_declaration_loads(monkeypatch):
    # Provisional (U10): a declaration naming a collection or attribute the source does not
    # have is not refused; reporting the name would itself be a trace. Loading touches no
    # database, so the name is never queried either.
    policy = load(declaration({"tables": ["no_such_collection"], "columns": {"no_such": ["no.such"]}}))
    assert policy.allows_collection("accounts")
    assert policy.allowed_collections(["accounts", "orders"]) == ["accounts", "orders"]
    assert "no_such" not in repr(policy)


def test_an_empty_scope_offers_everything():
    policy = load(declaration({}))
    assert policy.allows_collection("payroll") and policy.allows_attribute("payroll", "salary")


def test_allowed_collections_keeps_order():
    policy = load(declaration({"tables": ["b"]}))
    assert policy.allowed_collections(["c", "b", "a"]) == ["c", "a"]
