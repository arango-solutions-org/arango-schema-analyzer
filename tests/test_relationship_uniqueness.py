"""Each conceptual relationship type is unique within one CSI document (issue #53).

``validate_csi`` reports, and ``to_csi`` refuses with ``INVALID_REQUEST``, two
``conceptualModel.relationships[]`` entries sharing a ``type``, whatever their endpoints.
``from_csi`` and the ``previous`` document stay permissive, so older documents still read.
"""

from __future__ import annotations

import copy

import pytest

from schema_analyzer.csi import _relationship_uniqueness_issues, from_csi, to_csi, validate_csi
from schema_analyzer.errors import SchemaAnalyzerError


def _analysis(rels: list[dict]) -> dict:
    return {
        "conceptualSchema": {
            "entities": [{"name": "A"}, {"name": "B"}, {"name": "C"}],
            "relationships": rels,
        },
        "physicalMapping": {
            "entities": {n: {"style": "COLLECTION", "collectionName": n.lower()} for n in "ABC"},
            "relationships": {
                r["type"]: {"style": "DEDICATED_COLLECTION", "edgeCollectionName": r["type"].lower()}
                for r in rels
                if isinstance(r, dict) and isinstance(r.get("type"), str)
            },
        },
        "metadata": {},
    }


def _rel(rel_type: str, frm: str = "A", to: str = "B") -> dict:
    return {"type": rel_type, "fromEntity": frm, "toEntity": to}


def _doc(rels: list) -> dict:
    return {"conceptualModel": {"entities": [], "relationships": rels}}


_DUPLICATE = "conceptualModel.relationships[1].type 'linksTo' duplicates relationships[0]"


# ── the shared helper ───────────────────────────────────────────────


def test_unique_types_are_accepted():
    assert _relationship_uniqueness_issues(_doc([_rel("linksTo"), _rel("owns", "B", "C")])) == []


def test_the_same_type_with_different_endpoints_is_rejected():
    issues = _relationship_uniqueness_issues(_doc([_rel("linksTo"), _rel("linksTo", "A", "C")]))
    assert len(issues) == 1 and issues[0].startswith(_DUPLICATE)


def test_an_exact_duplicate_is_rejected():
    issues = _relationship_uniqueness_issues(_doc([_rel("linksTo"), _rel("linksTo")]))
    assert len(issues) == 1 and issues[0].startswith(_DUPLICATE)


def test_each_repeat_is_reported_against_the_first():
    issues = _relationship_uniqueness_issues(_doc([_rel("linksTo"), _rel("owns"), _rel("linksTo"), _rel("linksTo")]))
    assert [i.split(" duplicates ")[0] for i in issues] == [
        "conceptualModel.relationships[2].type 'linksTo'",
        "conceptualModel.relationships[3].type 'linksTo'",
    ]


@pytest.mark.parametrize("entry", ["linksTo", None, 3, ["linksTo"]])
def test_non_object_entries_are_not_relationships(entry):
    assert _relationship_uniqueness_issues(_doc([_rel("linksTo"), entry])) == []


@pytest.mark.parametrize("rel_type", [None, "", 3, ["linksTo"], {"x": 1}])
def test_non_string_or_empty_types_are_not_uniqueness_keys(rel_type):
    rels = [{"type": rel_type, "fromEntity": "A", "toEntity": "B"} for _ in range(2)]
    assert _relationship_uniqueness_issues(_doc(rels)) == []


@pytest.mark.parametrize("document", [None, [], {}, {"conceptualModel": []}, _doc({"linksTo": {}})])
def test_malformed_documents_yield_no_uniqueness_issues(document):
    assert _relationship_uniqueness_issues(document) == []


# ── validate_csi and to_csi share it ────────────────────────────────


def test_validate_csi_reports_duplicate_types_and_nothing_else_changes():
    csi = to_csi(_analysis([_rel("linksTo"), _rel("owns", "B", "C")]), owl_naming=False)
    baseline = validate_csi(csi, naming=False)
    assert baseline == []
    csi["conceptualModel"]["relationships"].append(_rel("linksTo", "A", "C"))
    issues = validate_csi(csi, naming=False)
    assert issues == _relationship_uniqueness_issues(csi)
    assert "duplicates relationships[0]" in issues[0]


def test_to_csi_refuses_duplicate_types_with_the_validate_csi_message():
    data = _analysis([_rel("linksTo"), _rel("linksTo", "A", "C")])
    before = copy.deepcopy(data)
    with pytest.raises(SchemaAnalyzerError) as err:
        to_csi(data, owl_naming=False)
    assert err.value.code == "INVALID_REQUEST"
    assert data == before

    # The same input through validate_csi yields the same underlying issue.
    doc = {
        "csiVersion": "1",
        "conceptualModel": copy.deepcopy(data["conceptualSchema"]),
        "arangoPhysicalMapping": copy.deepcopy(data["physicalMapping"]),
        "provenance": {"direction": "reverse"},
    }
    issues = _relationship_uniqueness_issues(doc)
    assert len(issues) == 1 and issues[0] in validate_csi(doc, naming=False)
    assert issues[0] in str(err.value)


def test_to_csi_checks_types_after_owl_naming():
    # Distinct raw types that OWL naming leaves distinct still export.
    csi = to_csi(_analysis([_rel("LINKS_TO"), _rel("OWNS", "B", "C")]))
    assert sorted(r["type"] for r in csi["conceptualModel"]["relationships"]) == ["linksTo", "owns"]
    assert validate_csi(csi) == []


def test_valid_analysis_still_exports():
    csi = to_csi(_analysis([_rel("linksTo"), _rel("owns", "B", "C")]), publisher_uri="https://example.org/pub")
    assert validate_csi(csi) == []


# ── older documents still read ──────────────────────────────────────


def _older_duplicate_document() -> dict:
    csi = to_csi(_analysis([_rel("linksTo"), _rel("owns", "B", "C")]), owl_naming=False)
    csi["conceptualModel"]["relationships"].append(_rel("linksTo", "A", "C"))
    return csi


def test_from_csi_reads_an_older_document_with_duplicate_types():
    out = from_csi(_older_duplicate_document())
    assert [r["type"] for r in out["conceptualSchema"]["relationships"]] == ["linksTo", "owns", "linksTo"]


def test_an_older_previous_document_with_duplicate_types_is_still_usable():
    previous = _older_duplicate_document()
    previous["conceptualModel"]["relationships"][1]["properties"] = [
        {"name": "since", "datatype": "xsd:date", "datatypeSource": "declared"}
    ]
    analysis = _analysis([_rel("linksTo"), _rel("owns", "B", "C")])
    analysis["conceptualSchema"]["relationships"][1]["properties"] = [{"name": "since", "type": "string"}]
    csi = to_csi(analysis, owl_naming=False, previous=previous)
    owns = next(r for r in csi["conceptualModel"]["relationships"] if r["type"] == "owns")
    assert owns["properties"][0]["datatype"] == "xsd:date"
    assert validate_csi(csi, naming=False) == []
