"""Several record types in one collection: the sample behind types and fields (PRD §3.4, #92, #46).

Before: the type field was looked for in one document, and each type's fields were
listed from its first 10 documents. One untyped document stored first merged a whole
Person/Company collection into one entity, and a field held only by later documents
was never reported.
"""

from __future__ import annotations

from typing import Any

from schema_analyzer.baseline import infer_baseline_from_snapshot, untyped_documents_from_snapshot
from schema_analyzer.redaction import RedactionOptions, build_field_name_map, redact_snapshot_for_egress
from schema_analyzer.snapshot import snapshot_physical_schema
from schema_analyzer.tool import run_tool

from .test_nested_fields import NestedFakeDB


def _people_and_companies(*, untyped_first: bool) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = [{"_key": "000", "note": "untyped"}] if untyped_first else []
    for i in range(30):
        person = {"_key": f"p{i:02}", "type": "Person", "name": f"n{i}", "age": 20 + i}
        if i == 25:
            person["nickname"] = "rare"  # one Person in 30, past the first 10
        docs.append(person)
    docs += [{"_key": f"c{i:02}", "type": "Company", "name": f"co{i}", "revenue": i} for i in range(30)]
    return docs


def _col(snapshot: dict[str, Any], name: str = "things") -> dict[str, Any]:
    return next(c for c in snapshot["collections"] if c["name"] == name)


def test_an_untyped_first_document_no_longer_hides_the_type_field():
    snapshot = snapshot_physical_schema(NestedFakeDB({"things": _people_and_companies(untyped_first=True)}))
    assert _col(snapshot)["candidate_type_fields"] == ["type"]

    out = infer_baseline_from_snapshot(snapshot)
    entities = out["physicalMapping"]["entities"]
    assert sorted(entities) == ["Company", "Person"]
    assert {e["style"] for e in entities.values()} == {"LABEL"}


def test_every_field_found_is_reported_with_its_presence():
    snapshot = snapshot_physical_schema(NestedFakeDB({"things": _people_and_companies(untyped_first=False)}))
    observed = _col(snapshot)["observed_fields"]
    assert observed["by_type"]["Person"] == ["age", "name", "nickname"]
    assert observed["field_counts_by_type"]["Person"] == {"age": 30, "name": 30, "nickname": 1}
    assert observed["sampled_by_type"] == {"Company": 30, "Person": 30}

    out = infer_baseline_from_snapshot(snapshot)
    person = next(e for e in out["conceptualSchema"]["entities"] if e["name"] == "Person")
    by_name = {p["name"]: p for p in person["properties"]}
    assert by_name["nickname"]["presence"] == {"count": 1, "sampled": 30}
    assert by_name["name"]["presence"] == {"count": 30, "sampled": 30}


def test_a_collection_without_a_type_field_counts_past_ten_documents():
    docs = [{"_key": f"{i:02}", "name": f"n{i}"} for i in range(20)]
    docs[15]["late"] = True
    snapshot = snapshot_physical_schema(NestedFakeDB({"people": docs}))
    observed = _col(snapshot, "people")["observed_fields"]
    assert observed["fields"] == ["late", "name"]
    assert observed["field_counts"] == {"late": 1, "name": 20}
    assert observed["sampled"] == 20


def test_a_type_value_past_the_limit_is_read_on_its_own():
    # 30 Persons first, then the Companies: a limit of 10 reaches no Company.
    db = NestedFakeDB({"things": _people_and_companies(untyped_first=False)})
    snapshot = snapshot_physical_schema(db, property_sample_limit=10)
    assert snapshot["property_sample_limit"] == 10
    observed = _col(snapshot)["observed_fields"]
    assert observed["sampled_by_type"] == {"Company": 30, "Person": 10}
    assert observed["by_type"]["Company"] == ["name", "revenue"]
    # Within the first 10 Persons, the 26th Person's field is not reached.
    assert "nickname" not in observed["by_type"]["Person"]


def test_documents_without_a_type_are_reported():
    snapshot = snapshot_physical_schema(NestedFakeDB({"things": _people_and_companies(untyped_first=True)}))
    expected = [{"collectionName": "things", "typeField": "type", "count": 1}]
    assert untyped_documents_from_snapshot(snapshot) == expected
    assert infer_baseline_from_snapshot(snapshot)["untypedDocuments"] == expected
    # Mapped whole, every document is in the one entity: nothing to report.
    assert infer_baseline_from_snapshot(snapshot, collection_per_entity=True)["untypedDocuments"] == []


def test_a_fully_typed_collection_reports_nothing():
    snapshot = snapshot_physical_schema(NestedFakeDB({"things": _people_and_companies(untyped_first=False)}))
    assert untyped_documents_from_snapshot(snapshot) == []


def test_an_older_snapshot_without_counts_still_reads():
    col = {
        "name": "people",
        "type": "document",
        "count": 2,
        "observed_fields": {"fields": ["name"]},
        "candidate_type_fields": [],
    }
    out = infer_baseline_from_snapshot({"collections": [col]})
    (entity,) = out["conceptualSchema"]["entities"]
    # No kind counts in an older snapshot, so no type is claimed (PRD §3.2).
    assert entity["properties"] == [{"name": "name", "type": "unknown"}]
    assert out["untypedDocuments"] == []


def test_redaction_masks_the_new_keys():
    snapshot = snapshot_physical_schema(NestedFakeDB({"things": _people_and_companies(untyped_first=True)}))
    name_map = build_field_name_map(snapshot["collections"])
    out = redact_snapshot_for_egress(
        snapshot, RedactionOptions(mask_field_names=True, mask_field_values=True), field_name_map=name_map
    )
    observed = _col(out)["observed_fields"]
    text = repr(observed) + repr(_col(out)["sample_field_present_counts"])
    for secret in ("Person", "Company", "nickname", "revenue", "'type'"):
        assert secret not in text, secret
    (person_counts,) = [c for c in observed["field_counts_by_type"].values() if name_map["nickname"] in c]
    assert person_counts[name_map["nickname"]] == 1


def _run(monkeypatch, operation: str, samples: dict[str, list[dict[str, Any]]], **options: Any) -> dict[str, Any]:
    import schema_analyzer.tool as tool_mod

    monkeypatch.setattr(tool_mod, "_connect_db", lambda conn: NestedFakeDB(samples))
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": operation,
            "connection": {"url": "http://localhost:8529", "database": "x", "username": "u", "password": "p"},
            "analysisOptions": {"useCache": False, **options},
        }
    )
    assert resp["ok"] is True, resp
    return resp["result"]


def test_property_sample_limit_is_reachable_through_the_contract(monkeypatch):
    samples = {"things": _people_and_companies(untyped_first=False)}
    result = _run(monkeypatch, "snapshot", samples, propertySampleLimit=10)
    assert result["snapshot"]["property_sample_limit"] == 10


def test_analyze_reports_untyped_documents_through_the_contract(monkeypatch):
    analysis = _run(monkeypatch, "analyze", {"things": _people_and_companies(untyped_first=True)})["analysis"]
    assert analysis["metadata"]["untypedDocuments"] == [{"collectionName": "things", "typeField": "type", "count": 1}]


def test_the_default_analysis_validates_without_untyped_documents(monkeypatch):
    # The metadata key is null when there is nothing to report; the response must
    # still validate (the CSI 1.1 lesson: a None-dumping optional field).
    analysis = _run(monkeypatch, "analyze", {"things": _people_and_companies(untyped_first=False)})["analysis"]
    assert analysis["metadata"]["untypedDocuments"] is None
