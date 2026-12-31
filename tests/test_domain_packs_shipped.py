"""Domain packs ship with the package (PRD §3.10, REQ-032).

They used to sit at the repository root, outside ``packages = ["schema_analyzer"]`` and
the sdist allow-list, so a PyPI install had none: ``eval`` found no domains and domain
detection lost its specs, silently, because both readers treat a missing directory as
"no packs". These tests pin the packs inside the package and both readers to them.
"""

from __future__ import annotations

from pathlib import Path

import schema_analyzer
from schema_analyzer import domain_detect
from schema_analyzer.domains import DOMAINS_DIR
from schema_analyzer.eval import list_domains, load_domain_spec

PACKS = {
    "financial_fraud_detection",
    "healthcare",
    "insurance",
    "intelligence",
    "network_asset_management",
}
PACKAGE_DIR = Path(schema_analyzer.__file__).resolve().parent


def test_the_packs_live_inside_the_package():
    assert DOMAINS_DIR.is_relative_to(PACKAGE_DIR)
    assert {p.parent.name for p in DOMAINS_DIR.glob("*/domain.json")} == PACKS


def test_no_second_copy_at_the_repository_root():
    # A root-level copy would be read by nothing and drift from the shipped one.
    assert not (PACKAGE_DIR.parent / "domains").exists()


def test_the_eval_harness_finds_every_pack():
    assert set(list_domains()) == PACKS
    for name in PACKS:
        spec = load_domain_spec(name)
        assert spec.get("entities"), name


def test_domain_detection_reads_the_same_packs():
    specs = domain_detect._load_domain_specs()
    assert len(specs) == len(PACKS)
