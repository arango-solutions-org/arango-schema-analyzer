"""Issue #53: every conceptual relationship has a mapping id.

``conceptualModel.relationships[].id`` is minted by :func:`_mint_mapping_ids` beside the
other mapping ids. A relationship mapped physically shares its mapping's id (the mapping is
keyed by the type); any other relationship, a lifted foreign key included, mints its own
under ``/mapping/relationship/<type>``. ``reference.id`` stays a separate identity.
Across publications a mapped relationship's id follows its physical location (#52) and an
unmapped one follows its type, unique in a document since #53.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from schema_analyzer.baseline import infer_baseline_from_snapshot
from schema_analyzer.csi import _identity_issues, _mint_mapping_ids, from_csi, to_csi, validate_csi
from schema_analyzer.csi.id_carry import carry_mapping_ids, mapping_ids
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.tool import run_tool

BASE = "https://pub.example/csi/crm"
REL = f"{BASE}/mapping/relationship"
METADATA = {
    "confidence": 0.9,
    "timestamp": "2026-12-09T00:00:00Z",
    "analyzedCollectionCounts": {"documentCollections": 2, "edgeCollections": 1},
    "detectedPatterns": [],
    "analysisCompletedAt": "2026-12-09T00:00:00Z",
}


def _entity(collection: str) -> dict[str, Any]:
    return {"style": "COLLECTION", "collectionName": collection, "properties": {}}


def _edges(collection: str) -> dict[str, Any]:
    return {"style": "DEDICATED_COLLECTION", "edgeCollectionName": collection, "properties": {}}


def _fk(from_collection: str = "orders") -> dict[str, Any]:
    return {
        "style": "FOREIGN_KEY",
        "fromCollection": from_collection,
        "fromFields": ["customer_id"],
        "toCollection": "customers",
        "toKeyFields": ["_key"],
        "method": "declared",
    }


def _rel(rel_type: str, frm: str = "Order", to: str = "Customer", **extra: Any) -> dict[str, Any]:
    return {"type": rel_type, "fromEntity": frm, "toEntity": to, **extra}


def _analysis(
    concept_rels: list[dict[str, Any]], physical_rels: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "conceptualSchema": {
            "entities": [{"name": "Customer", "properties": []}, {"name": "Order", "properties": []}],
            "relationships": concept_rels,
            "properties": [],
        },
        "physicalMapping": {
            "entities": {"Customer": _entity("customers"), "Order": _entity("orders")},
            "relationships": physical_rels or {},
        },
        "metadata": dict(METADATA),
    }


def _csi(analysis: dict[str, Any], previous: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    kw.setdefault("publisher_uri", BASE)
    kw.setdefault("owl_naming", False)
    return to_csi(analysis, previous=previous, **kw)


def _ids(doc: dict[str, Any]) -> dict[str, str]:
    return {r["type"]: r["id"] for r in doc["conceptualModel"]["relationships"]}


# ── Minting ─────────────────────────────────────────────────────────────────


def test_a_conceptual_only_relationship_gets_an_id():
    doc = _csi(_analysis([_rel("ownedBy")]))
    assert _ids(doc) == {"ownedBy": f"{REL}/ownedBy"}
    assert validate_csi(doc, naming=False) == []


def test_different_types_get_distinct_ids_and_reordering_mints_the_same_ones():
    doc = _csi(_analysis([_rel("ownedBy"), _rel("soldBy")]))
    reordered = _csi(_analysis([_rel("soldBy"), _rel("ownedBy")]))
    assert _ids(doc) == _ids(reordered) == {"ownedBy": f"{REL}/ownedBy", "soldBy": f"{REL}/soldBy"}


def test_a_mapped_relationship_shares_its_physical_mapping_id():
    doc = _csi(_analysis([_rel("placed")], {"placed": _edges("placed")}))
    assert _ids(doc) == {"placed": f"{REL}/placed"}
    assert doc["arangoPhysicalMapping"]["relationships"]["placed"]["id"] == f"{REL}/placed"
    assert doc["physicalMapping"] == doc["arangoPhysicalMapping"]
    assert validate_csi(doc, naming=False) == []  # one id, counted once


def test_a_renamed_mapping_id_is_copied_not_minted_from_the_type():
    """The mapping key and the type agree, but the id is opaque: the row inherits it."""
    v1 = _csi(_analysis([_rel("placed")], {"placed": _edges("placed")}))
    doc = _csi(_analysis([_rel("ordered")], {"ordered": _edges("placed")}), v1)
    assert _ids(doc) == {"ordered": f"{REL}/placed"}
    assert doc["arangoPhysicalMapping"]["relationships"]["ordered"]["id"] == f"{REL}/placed"


def test_a_lifted_foreign_key_gets_a_relationship_id_and_a_separate_reference_id():
    doc = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk()}))
    (rel,) = doc["conceptualModel"]["relationships"]
    assert doc["arangoPhysicalMapping"]["relationships"] == {}
    assert rel["id"] == f"{REL}/ownedBy"
    assert rel["reference"]["id"] == f"{REL}/ownedBy/reference"
    assert validate_csi(doc, naming=False) == []


def test_without_a_publisher_no_relationship_id_is_minted():
    doc = to_csi(_analysis([_rel("ownedBy")]), owl_naming=False)
    assert "id" not in doc["conceptualModel"]["relationships"][0]
    assert validate_csi(doc, naming=False) == []


# ── Reserved caller fields ──────────────────────────────────────────────────


def test_a_caller_supplied_id_without_a_publisher_is_refused():
    with pytest.raises(SchemaAnalyzerError) as err:
        to_csi(_analysis([_rel("ownedBy", id=f"{REL}/ownedBy")]), owl_naming=False)
    assert err.value.code == "INVALID_REQUEST"
    assert "publisher.uri is missing" in str(err.value)


def test_a_valid_prefilled_id_is_kept():
    doc = _csi(_analysis([_rel("ownedBy", id=f"{REL}/custom")]))
    assert _ids(doc) == {"ownedBy": f"{REL}/custom"}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("https://other.example/csi/x", "is not under publisher"),
        ("", "has no mapping id"),
        (42, "has no mapping id"),
        (None, "has no mapping id"),
    ],
)
def test_a_foreign_or_malformed_prefilled_id_is_refused_not_overwritten(value: Any, message: str):
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(_analysis([_rel("ownedBy", id=value)]))
    assert err.value.code == "INVALID_REQUEST"
    assert message in str(err.value)


def test_a_prefilled_id_conflicting_with_its_physical_mapping_is_refused():
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(_analysis([_rel("placed", id=f"{REL}/other")], {"placed": _edges("placed")}))
    assert err.value.code == "INVALID_REQUEST"
    assert "differs from its mapping's id" in str(err.value)


# ── Completeness and collisions ─────────────────────────────────────────────


def test_a_missing_relationship_id_is_reported():
    doc = _csi(_analysis([_rel("ownedBy")]))
    del doc["conceptualModel"]["relationships"][0]["id"]
    assert "conceptualModel.relationships.ownedBy has no mapping id" in validate_csi(doc, naming=False)


def test_a_missing_id_on_a_mapped_relationship_is_reported():
    doc = _csi(_analysis([_rel("placed")], {"placed": _edges("placed")}))
    del doc["conceptualModel"]["relationships"][0]["id"]
    assert "conceptualModel.relationships.placed has no mapping id" in validate_csi(doc, naming=False)


@pytest.mark.parametrize(
    "other",
    [
        f"{BASE}/mapping/entity/Customer",
        f"{REL}/placed",
        f"{REL}/ownedBy/reference",
    ],
    ids=["entity", "physical relationship", "reference"],
)
def test_a_relationship_id_colliding_with_another_category_is_reported(other: str):
    doc = _csi(_analysis([_rel("ownedBy"), _rel("placed")], {"ownedBy": _fk(), "placed": _edges("placed")}))
    doc["conceptualModel"]["relationships"][0]["id"] = other
    assert f"duplicate mapping id {other!r}" in validate_csi(doc, naming=False)


def test_a_relationship_id_colliding_with_a_property_id_is_reported():
    analysis = _analysis([_rel("ownedBy")])
    analysis["physicalMapping"]["entities"]["Customer"]["properties"] = {"email": {}}
    doc = _csi(analysis)
    prop = doc["arangoPhysicalMapping"]["entities"]["Customer"]["propertyIds"]["email"]
    doc["conceptualModel"]["relationships"][0]["id"] = prop
    assert f"duplicate mapping id {prop!r}" in validate_csi(doc, naming=False)


def test_two_unmapped_rows_of_one_type_keep_the_plain_id_and_are_refused():
    """The duplicate is PR-B's to report; minting does not hide it behind ``/2``."""
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(_analysis([_rel("ownedBy"), _rel("ownedBy", frm="Customer", to="Order")]))
    assert "duplicate mapping id" in str(err.value)


# ── Reservation ─────────────────────────────────────────────────────────────


def test_mapping_ids_include_relationship_ids():
    doc = _csi(_analysis([_rel("ownedBy"), _rel("placed")], {"ownedBy": _fk(), "placed": _edges("placed")}))
    assert {f"{REL}/ownedBy", f"{REL}/ownedBy/reference", f"{REL}/placed"} <= mapping_ids(doc)


def test_a_retired_conceptual_id_is_not_reused_by_a_new_physical_relationship():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    doc = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _edges("owners")}), v1)
    assert _ids(doc) == {"ownedBy": f"{REL}/ownedBy/2"}
    assert doc["arangoPhysicalMapping"]["relationships"]["ownedBy"]["id"] == f"{REL}/ownedBy/2"


def test_a_retired_physical_id_is_not_reused_by_a_new_conceptual_relationship():
    v1 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _edges("owners")}))
    doc = _csi(_analysis([_rel("ownedBy")]), v1)
    assert _ids(doc) == {"ownedBy": f"{REL}/ownedBy/2"}


def test_a_carried_conceptual_id_stays_reserved():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    v2 = _csi(_analysis([_rel("ownedBy")]), v1)
    assert _ids(v2) == {"ownedBy": f"{REL}/ownedBy"}
    v3 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _edges("owners")}), v2)
    assert _ids(v3) == {"ownedBy": f"{REL}/ownedBy/2"}


def test_allocation_is_deterministic_across_categories():
    v1 = _csi(_analysis([_rel("ownedBy"), _rel("soldBy")], {"soldBy": _edges("sellers")}))
    new = _analysis([_rel("soldBy"), _rel("ownedBy")], {"ownedBy": _edges("owners")})
    first, second = _csi(new, v1), _csi(copy.deepcopy(new), v1)
    assert _ids(first) == _ids(second) == {"ownedBy": f"{REL}/ownedBy/2", "soldBy": f"{REL}/soldBy/2"}
    assert validate_csi(first, naming=False) == []


# ── Carry-forward of unmapped relationships ─────────────────────────────────


def test_same_type_keeps_its_id_and_republishing_does_not_churn():
    v1 = _csi(_analysis([_rel("ownedBy"), _rel("soldBy")]))
    v2 = _csi(_analysis([_rel("soldBy"), _rel("ownedBy")]), v1)
    v3 = _csi(_analysis([_rel("soldBy"), _rel("ownedBy")]), v2)
    assert _ids(v1) == _ids(v2) == _ids(v3)


def test_same_type_with_changed_endpoints_keeps_its_slot_id():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    doc = _csi(_analysis([_rel("ownedBy", frm="Customer", to="Order")]), v1)
    assert _ids(doc) == {"ownedBy": f"{REL}/ownedBy"}


def test_a_new_type_mints_a_new_id():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    doc = _csi(_analysis([_rel("heldBy", frm="Customer", to="Order")]), v1)
    assert _ids(doc) == {"heldBy": f"{REL}/heldBy"}


def test_a_type_replaced_between_the_same_entities_is_refused_not_reminted():
    """``ownedBy`` gone and ``heldBy`` new, both Order → Customer: a rename or a replacement?"""
    v1 = _csi(_analysis([_rel("ownedBy")]))
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(_analysis([_rel("heldBy")]), v1)
    assert err.value.code == "INVALID_REQUEST"
    assert "heldBy is new" in str(err.value) and "['ownedBy']" in str(err.value)


def test_the_caller_resolves_a_possible_rename_by_setting_the_id():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    kept = _csi(_analysis([_rel("heldBy", id=f"{REL}/ownedBy")]), v1)
    assert _ids(kept) == {"heldBy": f"{REL}/ownedBy"}
    replaced = _csi(_analysis([_rel("heldBy", id=f"{REL}/heldBy")]), v1)
    assert _ids(replaced) == {"heldBy": f"{REL}/heldBy"}
    assert validate_csi(kept, naming=False) == validate_csi(replaced, naming=False) == []


def test_an_entity_rename_does_not_hide_a_possible_rename():
    """Endpoints are compared by entity mapping id, carried by collection."""
    v1 = _csi(_analysis([_rel("ownedBy")]))
    analysis = _analysis([_rel("heldBy", frm="Purchase")])
    concept = analysis["conceptualSchema"]["entities"]
    concept[1]["name"] = "Purchase"
    analysis["physicalMapping"]["entities"]["Purchase"] = analysis["physicalMapping"]["entities"].pop("Order")
    with pytest.raises(SchemaAnalyzerError, match="heldBy is new"):
        _csi(analysis, v1)


@pytest.mark.parametrize("side", ["previous", "current"])
def test_a_duplicate_type_on_either_side_is_ambiguous(side: str):
    """``previous`` is not put through #53's uniqueness check, but a duplicate it holds
    cannot name one slot; neither can the analysis (refused before PR-B's check)."""
    v1 = _csi(_analysis([_rel("ownedBy")]))
    dup = copy.deepcopy(v1["conceptualModel"]["relationships"][0])
    dup["fromEntity"] = "Customer"
    if side == "previous":
        dup["id"] = f"{REL}/ownedBy/legacy"
        v1["conceptualModel"]["relationships"].append(dup)
        current = _analysis([_rel("ownedBy")])
    else:
        current = _analysis([_rel("ownedBy"), _rel("ownedBy", frm="Customer")])
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(current, v1)
    assert err.value.code == "INVALID_REQUEST"
    assert "relationships without a physical mapping" in str(err.value)
    assert "['type', 'ownedBy']" in str(err.value)


def test_a_previous_with_a_duplicate_type_is_usable_when_the_type_is_gone():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    dup = copy.deepcopy(v1["conceptualModel"]["relationships"][0])
    dup["id"], dup["fromEntity"] = f"{REL}/ownedBy/legacy", "Customer"
    v1["conceptualModel"]["relationships"].append(dup)
    doc = _csi(_analysis([_rel("heldBy", frm="Order", to="Order")]), v1)
    assert _ids(doc) == {"heldBy": f"{REL}/heldBy"}


def test_a_previous_without_relationship_ids_is_upgraded():
    """Documents published before #53 have no conceptual ids; they are still a ``previous``."""
    v1 = _csi(_analysis([_rel("ownedBy"), _rel("placed")], {"ownedBy": _fk(), "placed": _edges("placed")}))
    for rel in v1["conceptualModel"]["relationships"]:
        del rel["id"]
    before = copy.deepcopy(v1)
    assert _identity_issues(v1, require_relationship_ids=False) == []
    doc = _csi(_analysis([_rel("ownedBy"), _rel("placed")], {"ownedBy": _fk(), "placed": _edges("placed")}), v1)
    assert _ids(doc) == {"ownedBy": f"{REL}/ownedBy", "placed": f"{REL}/placed"}
    assert doc["conceptualModel"]["relationships"][0]["reference"]["id"] == f"{REL}/ownedBy/reference"
    assert v1 == before
    assert validate_csi(doc, naming=False) == []


def test_a_previous_with_a_foreign_relationship_id_is_refused():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    v1["conceptualModel"]["relationships"][0]["id"] = "https://other.example/x"
    with pytest.raises(SchemaAnalyzerError, match="has invalid mapping ids"):
        _csi(_analysis([_rel("ownedBy")]), v1)


def test_a_conflicting_prefilled_id_is_refused_by_the_carry():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    with pytest.raises(SchemaAnalyzerError, match="carries id"):
        _csi(_analysis([_rel("ownedBy", id=f"{REL}/other")]), v1)


def test_a_slot_that_gained_a_physical_mapping_transitions_to_the_mapping_id():
    """An identity transition, not preservation: the mapping is canonical, the row adopts
    its id, and the retired unmapped id is reserved against every new entry."""
    v1 = _csi(_analysis([_rel("ownedBy")]))
    assert _ids(v1) == {"ownedBy": f"{REL}/ownedBy"}
    doc = _csi(_analysis([_rel("ownedBy"), _rel("soldBy")], {"ownedBy": _edges("owners")}), v1)
    mapping = doc["arangoPhysicalMapping"]["relationships"]["ownedBy"]["id"]
    assert _ids(doc) == {"ownedBy": mapping, "soldBy": f"{REL}/soldBy"}
    assert mapping == f"{REL}/ownedBy/2"
    assert f"{REL}/ownedBy" not in mapping_ids(doc)
    assert validate_csi(doc, naming=False) == []


def test_caller_inputs_are_not_mutated():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    analysis = _analysis([_rel("ownedBy"), _rel("placed")], {"placed": _edges("placed")})
    snapshot_v1, snapshot_analysis = copy.deepcopy(v1), copy.deepcopy(analysis)
    carry_mapping_ids(to_csi(analysis, owl_naming=False), v1, BASE)
    _csi(analysis, v1)
    assert v1 == snapshot_v1 and analysis == snapshot_analysis


# ── Foreign keys across publications ────────────────────────────────────────


def test_a_foreign_key_keeps_both_ids_across_publications():
    analysis = _analysis([_rel("ownedBy")], {"ownedBy": _fk()})
    v1 = _csi(analysis)
    v2 = _csi(copy.deepcopy(analysis), v1)
    v3 = _csi(copy.deepcopy(analysis), v2)
    for doc in (v2, v3):
        (rel,) = doc["conceptualModel"]["relationships"]
        assert rel["id"] == f"{REL}/ownedBy"
        assert rel["reference"]["id"] == f"{REL}/ownedBy/reference"
    assert v3 == v1


def test_a_foreign_key_renamed_over_the_same_join_keeps_both_ids():
    """Type first, then the join: exactly one previous foreign key had it, so the
    relationship keeps its id. ``reference.id`` follows the join as before; separate ids."""
    v1 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk()}))
    doc = _csi(_analysis([_rel("belongsTo")], {"belongsTo": _fk()}), v1)
    (rel,) = doc["conceptualModel"]["relationships"]
    assert rel["id"] == f"{REL}/ownedBy"
    assert rel["reference"]["id"] == f"{REL}/ownedBy/reference"
    assert validate_csi(doc, naming=False) == []
    assert _csi(_analysis([_rel("belongsTo")], {"belongsTo": _fk()}), doc) == doc


def test_a_foreign_key_renamed_over_a_new_join_is_a_new_relationship():
    v1 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk()}))
    doc = _csi(_analysis([_rel("belongsTo")], {"belongsTo": _fk("invoices")}), v1)
    (rel,) = doc["conceptualModel"]["relationships"]
    assert rel["id"] == f"{REL}/belongsTo"
    assert rel["reference"]["id"] == f"{REL}/belongsTo/reference"
    assert f"{REL}/ownedBy" not in mapping_ids(doc)


def test_a_foreign_key_keeping_its_type_over_a_new_join_keeps_its_relationship_id():
    v1 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk()}))
    doc = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk("invoices")}), v1)
    (rel,) = doc["conceptualModel"]["relationships"]
    assert rel["id"] == f"{REL}/ownedBy"
    assert rel["reference"]["id"] == f"{REL}/ownedBy/reference/2"


def test_a_join_two_previous_foreign_keys_shared_is_refused():
    v1 = _csi(_analysis([_rel("ownedBy"), _rel("soldTo")], {"ownedBy": _fk(), "soldTo": _fk("invoices")}))
    v1["conceptualModel"]["relationships"][1]["reference"]["fromCollection"] = "orders"
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(_analysis([_rel("belongsTo")], {"belongsTo": _fk()}), v1)
    assert err.value.code == "INVALID_REQUEST"
    assert "renamed foreign-key relationships" in str(err.value)


def test_a_join_whose_previous_relationship_kept_its_type_is_not_reused():
    """The previous foreign key's id went to the row that kept its type; a second row
    over the same join cannot take it too (the reference carry refuses the shared join)."""
    v1 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk()}))
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(_analysis([_rel("ownedBy"), _rel("belongsTo")], {"ownedBy": _fk(), "belongsTo": _fk()}), v1)
    assert err.value.code == "INVALID_REQUEST"


def test_the_join_fallback_does_not_apply_to_relationships_without_a_reference():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    with pytest.raises(SchemaAnalyzerError, match="belongsTo is new"):
        _csi(_analysis([_rel("belongsTo")]), v1)


# ── OWL naming ──────────────────────────────────────────────────────────────


def test_owl_naming_keeps_unmapped_and_mapped_ids_across_publications():
    """Naming is a function of the raw type, so the named type names the same slot each time."""
    analysis = _analysis(
        [_rel("OWNED_BY"), _rel("PLACED"), _rel("HAS_CUSTOMER")], {"PLACED": _edges("placed"), "HAS_CUSTOMER": _fk()}
    )
    v1 = _csi(analysis, owl_naming=True)
    assert _ids(v1) == {"ownedBy": f"{REL}/ownedBy", "placed": f"{REL}/placed", "hasCustomer": f"{REL}/hasCustomer"}
    v2 = _csi(copy.deepcopy(analysis), v1, owl_naming=True)
    assert v2 == v1


def test_a_naming_override_keeps_a_mapped_id_and_refuses_to_guess_an_unmapped_one():
    """A mapped relationship is matched by its edge collection, so an override renames it
    keeping its id. An unmapped one has only its type, and ``previous`` holds only the
    named type: the override's new name is refused as a possible rename, not reminted."""
    analysis = _analysis([_rel("OWNED_BY"), _rel("PLACED", frm="Customer", to="Order")], {"PLACED": _edges("placed")})
    v1 = _csi(analysis, owl_naming=True)
    overrides = {"PLACED": "ordered", "OWNED_BY": "heldBy"}
    with pytest.raises(SchemaAnalyzerError, match="heldBy is new"):
        _csi(copy.deepcopy(analysis), v1, owl_naming=True, property_overrides=overrides)
    analysis["conceptualSchema"]["relationships"][0]["id"] = f"{REL}/ownedBy"
    doc = _csi(analysis, v1, owl_naming=True, property_overrides=overrides)
    assert _ids(doc) == {"ordered": f"{REL}/placed", "heldBy": f"{REL}/ownedBy"}


def _snapshot_analysis(edges: list[str]) -> dict[str, Any]:
    nodes = [
        {"name": n, "type": "document", "inferred_entity_type": e, "count": 5, "observed_fields": {"fields": ["id"]}}
        for n, e in (("a", "A"), ("b", "B"))
    ]
    edge_cols = [
        {
            "name": name,
            "type": "edge",
            "count": 3,
            "inferred_relationship_type": "LINKS",
            "edge_endpoints": {"from_collections": ["a"], "to_collections": ["b"]},
            "observed_fields": {"fields": []},
        }
        for name in edges
    ]
    out = infer_baseline_from_snapshot({"version": 1, "collections": nodes + edge_cols, "graphs": []})
    return {
        "conceptualSchema": out["conceptualSchema"],
        "physicalMapping": out["physicalMapping"],
        "metadata": dict(METADATA),
    }


def test_qualified_relationship_keys_keep_their_ids_across_publications():
    """PR-A qualifies the second edge collection's type; each row shares its mapping's id."""
    v1 = _csi(_snapshot_analysis(["links_x", "links_y"]))
    mapped = v1["arangoPhysicalMapping"]["relationships"]
    assert sorted(mapped) == ["LINKS", "LINKS_VIA_LINKS_Y"]
    assert _ids(v1) == {k: spec["id"] for k, spec in mapped.items()}
    v2 = _csi(_snapshot_analysis(["links_y", "links_x"]), v1)
    assert _ids(v2) == _ids(v1)
    assert v2["arangoPhysicalMapping"] == v1["arangoPhysicalMapping"]
    assert validate_csi(v2, naming=False) == []


def test_from_csi_round_trip_keeps_relationship_ids():
    v1 = _csi(_analysis([_rel("ownedBy"), _rel("placed")], {"ownedBy": _fk(), "placed": _edges("placed")}))
    assert _csi(from_csi(copy.deepcopy(v1)), v1) == v1


def test_mint_is_idempotent_on_a_complete_document():
    v1 = _csi(_analysis([_rel("ownedBy"), _rel("placed")], {"ownedBy": _fk(), "placed": _edges("placed")}))
    assert _mint_mapping_ids(v1, BASE, frozenset(mapping_ids(v1))) == v1


def test_the_tool_carries_relationship_ids_through_csi_previous():
    v1 = _csi(_analysis([_rel("ownedBy")]))
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "csi",
            "input": {"analysis": _analysis([_rel("ownedBy", frm="Customer", to="Order")])},
            "outputOptions": {"csiPublisherUri": BASE, "csiPrevious": v1, "csiOwlNaming": False},
        }
    )
    assert resp["ok"], resp
    assert resp["result"]["csi"]["conceptualModel"]["relationships"][0]["id"] == f"{REL}/ownedBy"


def test_the_schema_checks_a_relationship_id_is_a_mapping_id():
    doc = _csi(_analysis([_rel("ownedBy")]))
    doc["conceptualModel"]["relationships"][0]["id"] = "not a uri"
    assert any("not a uri" in issue for issue in validate_csi(doc, naming=False))


def test_a_document_published_before_relationship_ids_is_republished_complete():
    """The fixture is what ``to_csi`` wrote before #53 relationship ids (generated at the
    integration foundation): entity, property, physical and reference ids, no
    ``conceptualModel.relationships[].id``. It stays a usable ``previous``."""
    import json
    from pathlib import Path

    fixture = json.loads((Path(__file__).parent / "fixtures" / "csi_pre_53_previous.json").read_text())
    previous, analysis = fixture["previous"], fixture["analysis"]
    assert not any("id" in r for r in previous["conceptualModel"]["relationships"])
    assert any("has no mapping id" in issue for issue in validate_csi(previous, naming=False))
    before = copy.deepcopy(previous)

    doc = _csi(analysis, previous)

    assert previous == before
    assert validate_csi(doc, naming=False) == []
    assert doc["arangoPhysicalMapping"] == previous["arangoPhysicalMapping"]
    assert _ids(doc) == {
        "placed": previous["arangoPhysicalMapping"]["relationships"]["placed"]["id"],
        "ownedBy": f"{REL}/ownedBy",
        "recommends": f"{REL}/recommends",
    }
    refs = {r["type"]: r["reference"]["id"] for r in doc["conceptualModel"]["relationships"] if "reference" in r}
    assert refs == {
        r["type"]: r["reference"]["id"] for r in previous["conceptualModel"]["relationships"] if "reference" in r
    }
    assert _csi(copy.deepcopy(analysis), doc) == doc  # and is stable from then on


def test_a_gone_foreign_key_is_not_matched_to_a_new_unmapped_relationship_by_endpoints():
    v1 = _csi(_analysis([_rel("ownedBy")], {"ownedBy": _fk()}))
    with pytest.raises(SchemaAnalyzerError, match="belongsTo is new"):
        _csi(_analysis([_rel("belongsTo")]), v1)
