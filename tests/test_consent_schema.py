"""The published consent declaration schema (issue #70).

This library is the canonical publisher of ``consent_v1.schema.json``; contextual-data-fabric
and r2g-arango pin byte-identical copies, so the docs copy (shipped in the sdist) must equal
the copy bundled into the wheel. The shared vectors in ``docs/consent/v1/`` are run here and
by the downstream repositories.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from schema_analyzer.consent import load_consent_schema_v1

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "consent" / "v1"
BUNDLED = ROOT / "schema_analyzer" / "consent" / "v1"
VECTORS = json.loads((DOCS / "consent_policy_vectors.json").read_text("utf-8"))


def test_consent_schema_docs_and_bundled_byte_identical():
    assert (DOCS / "consent_v1.schema.json").read_bytes() == (BUNDLED / "consent_v1.schema.json").read_bytes()


def test_runtime_loader_matches_docs_copy():
    docs = json.loads((DOCS / "consent_v1.schema.json").read_text("utf-8"))
    assert load_consent_schema_v1() == docs


def test_consent_schema_is_a_valid_draft_2020_12_schema():
    schema = load_consent_schema_v1()
    Draft202012Validator.check_schema(schema)
    assert schema["$id"] == "https://arangodb.com/schema-analyzer/consent/v1/consent_v1.schema.json"


def test_sdist_ships_the_docs_copy():
    # The sdist is a strict allow-list; the docs copy and the vectors live under docs/consent.
    assert '"docs/consent"' in (ROOT / "pyproject.toml").read_text("utf-8")


def test_vectors_declare_their_version_and_source():
    assert VECTORS["schemaVersion"] == "1"
    assert "ADR-0008" in VECTORS["source"]
    assert any(v["valid"] for v in VECTORS["declarations"])
    assert any(not v["valid"] for v in VECTORS["declarations"])


@pytest.mark.parametrize("vector", VECTORS["declarations"], ids=lambda v: v["name"])
def test_declaration_vectors(vector):
    validator = Draft202012Validator(load_consent_schema_v1())
    assert validator.is_valid(vector["document"]) is vector["valid"]
