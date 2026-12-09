"""Issue #52: a mapping id follows its physical location across renames.

``to_csi(previous=…)`` (tool ``outputOptions.csiPrevious``) carries each id from the last
published document to the entry at the same physical location, mints the rest, and never
hands an id ``previous`` used to a different location.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.tool import run_tool

BASE = "https://pub.example/csi/crm"
METADATA = {
    "confidence": 0.9,
    "timestamp": "2026-12-09T00:00:00Z",
    "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
    "detectedPatterns": [],
    "analysisCompletedAt": "2026-12-09T00:00:00Z",
}


def _entity(collection: str, props: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"style": "COLLECTION", "collectionName": collection, "properties": props, **extra}


def _analysis(
    entities: dict[str, dict[str, Any]],
    relationships: dict[str, dict[str, Any]] | None = None,
    concept_rels: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "conceptualSchema": {
            "entities": [
                {"name": n, "properties": [{"name": p} for p in s.get("properties", {})]} for n, s in entities.items()
            ],
            "relationships": concept_rels or [],
            "properties": [],
        },
        "physicalMapping": {"entities": entities, "relationships": relationships or {}},
        "metadata": dict(METADATA),
    }


def _csi(analysis: dict[str, Any], previous: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    kw.setdefault("publisher_uri", BASE)
    return to_csi(analysis, owl_naming=False, previous=previous, **kw)


def _ents(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["arangoPhysicalMapping"]["entities"]


V1 = _csi(_analysis({"Customer": _entity("customers", {"email": {"field": "email"}})}))
CUSTOMER = f"{BASE}/mapping/entity/Customer"
EMAIL = f"{CUSTOMER}/property/email"


# ── Identity continuity ─────────────────────────────────────────────────────


def test_an_entity_renamed_at_the_same_collection_keeps_its_ids():
    doc = _csi(_analysis({"Client": _entity("customers", {"email": {"field": "email"}})}), V1)
    assert _ents(doc)["Client"]["id"] == CUSTOMER
    assert _ents(doc)["Client"]["propertyIds"] == {"email": EMAIL}
    assert validate_csi(doc, naming=False) == []


def test_a_property_renamed_on_the_same_field_keeps_its_id():
    doc = _csi(_analysis({"Customer": _entity("customers", {"emailAddress": {"field": "email"}})}), V1)
    assert _ents(doc)["Customer"]["propertyIds"] == {"emailAddress": EMAIL}


def test_an_unchanged_analysis_keeps_every_id():
    assert _csi(_analysis({"Customer": _entity("customers", {"email": {"field": "email"}})}), V1) == V1


def test_a_new_location_is_minted_and_a_removed_one_is_gone():
    doc = _csi(_analysis({"Order": _entity("orders", {"total": {}})}), V1)
    assert _ents(doc)["Order"]["id"] == f"{BASE}/mapping/entity/Order"
    assert CUSTOMER not in str(doc["arangoPhysicalMapping"])


def test_a_conceptual_and_physical_rename_together_is_a_new_mapping():
    doc = _csi(_analysis({"Client": _entity("clients", {"mail": {"field": "mail"}})}), V1)
    assert _ents(doc)["Client"]["id"] == f"{BASE}/mapping/entity/Client"


def test_a_property_moved_to_another_field_is_a_new_mapping():
    doc = _csi(_analysis({"Customer": _entity("customers", {"email": {"field": "mail"}})}), V1)
    assert _ents(doc)["Customer"]["id"] == CUSTOMER
    assert _ents(doc)["Customer"]["propertyIds"]["email"] == f"{EMAIL}/2"


def test_ids_already_on_the_analysis_agree_with_previous():
    assert _csi(from_csi(copy.deepcopy(V1)), V1) == V1  # from_csi shares its input's objects


# ── Physical keys ───────────────────────────────────────────────────────────


def _label(value: str, props: dict[str, Any]) -> dict[str, Any]:
    return {"style": "LABEL", "collectionName": "nodes", "typeField": "kind", "typeValue": value, "properties": props}


def test_entities_sharing_a_collection_are_told_apart_by_their_discriminator():
    v1 = _csi(_analysis({"Person": _label("person", {}), "Company": _label("company", {})}))
    doc = _csi(_analysis({"Human": _label("person", {}), "Firm": _label("company", {})}), v1)
    assert _ents(doc)["Human"]["id"] == f"{BASE}/mapping/entity/Person"
    assert _ents(doc)["Firm"]["id"] == f"{BASE}/mapping/entity/Company"


def test_a_key_changed_without_a_field_is_a_new_attribute():
    """With neither ``path`` nor ``field`` the key is the stored attribute (CSI 1.1), so a
    new key names another attribute and does not take the old one's id."""
    v1 = _csi(_analysis({"Customer": _entity("customers", {"email": {}})}))
    doc = _csi(_analysis({"Customer": _entity("customers", {"mail": {}})}), v1)
    assert _ents(doc)["Customer"]["id"] == CUSTOMER
    assert _ents(doc)["Customer"]["propertyIds"] == {"mail": f"{CUSTOMER}/property/mail"}


def test_a_literal_dotted_field_is_not_a_nested_path():
    v1 = _csi(_analysis({"Customer": _entity("customers", {"city": {"field": "address.city"}})}))
    doc = _csi(_analysis({"Customer": _entity("customers", {"town": {"path": ["address", "city"]}})}), v1)
    assert _ents(doc)["Customer"]["propertyIds"]["town"] == f"{CUSTOMER}/property/town"


def _table(name: str, kind: str = "table", schema: str | None = "sales", **props: str) -> dict[str, Any]:
    relation = {"kind": kind, "name": name, **({"schema": schema} if schema else {})}
    return _entity(
        f"c_{name}",
        {p: {} for p in props},
        relation=relation,
        columns=[{"name": col, "sqlType": "text", "property": p} for p, col in props.items()],
    )


def test_a_relational_entity_matches_by_table_and_its_properties_by_column():
    v1 = _csi(_analysis({"Customer": _table("customer", email="email_addr")}))
    doc = _csi(_analysis({"Client": _table("customer", mail="email_addr")}), v1)
    assert _ents(doc)["Client"]["id"] == CUSTOMER
    assert _ents(doc)["Client"]["propertyIds"] == {"mail": EMAIL}


@pytest.mark.parametrize(
    "now",
    [
        {"kind": "view", "schema": "sales"},  # a view is not the table of the same name
        {"kind": "table", "schema": "archive"},  # another schema
        {"kind": "table", "schema": None},  # an unqualified name is not assumed to be sales.customer
    ],
)
def test_a_different_relation_is_a_different_location(now):
    v1 = _csi(_analysis({"Customer": _table("customer", email="email_addr")}))
    doc = _csi(_analysis({"Client": _table("customer", now["kind"], now["schema"], email="email_addr")}), v1)
    assert _ents(doc)["Client"]["id"] == f"{BASE}/mapping/entity/Client"


def test_a_relational_property_without_a_column_reference_is_not_carried():
    v1 = _csi(_analysis({"Customer": _table("customer", email="email_addr")}))
    now = _table("customer")
    now["properties"] = {"mail": {}}
    doc = _csi(_analysis({"Customer": now}), v1)
    assert _ents(doc)["Customer"]["id"] == CUSTOMER
    assert _ents(doc)["Customer"]["propertyIds"]["mail"] == f"{CUSTOMER}/property/mail"


def test_an_entity_without_a_location_is_minted():
    v1 = _csi(_analysis({"Customer": {"style": "COLLECTION", "properties": {}}}))
    doc = _csi(_analysis({"Client": {"style": "COLLECTION", "properties": {}}}), v1)
    assert _ents(doc)["Client"]["id"] == f"{BASE}/mapping/entity/Client"


def _edges(collection: str, **extra: Any) -> dict[str, Any]:
    return {
        "style": "DEDICATED_COLLECTION",
        "edgeCollectionName": collection,
        "properties": {"at": {"field": "ts"}},
        **extra,
    }


def test_a_relationship_renamed_on_the_same_edge_collection_keeps_its_ids():
    ents = {"Customer": _entity("customers", {})}
    v1 = _csi(_analysis(ents, {"placed": _edges("placed")}))
    doc = _csi(_analysis(ents, {"ordered": _edges("placed")}), v1)
    rel = doc["arangoPhysicalMapping"]["relationships"]["ordered"]
    assert rel["id"] == f"{BASE}/mapping/relationship/placed"
    assert rel["propertyIds"] == {"at": f"{BASE}/mapping/relationship/placed/property/at"}


def _fk(from_fields: list[str]) -> dict[str, Any]:
    return {
        "style": "FOREIGN_KEY",
        "fromCollection": "orders",
        "fromFields": from_fields,
        "toCollection": "customers",
        "toKeyFields": ["_key", "region"],
        "method": "declared",
    }


def _with_fk(rel_type: str, from_fields: list[str]) -> dict[str, Any]:
    return _analysis(
        {"Customer": _entity("customers", {}), "Order": _entity("orders", {})},
        {rel_type: _fk(from_fields)},
        [{"type": rel_type, "fromEntity": "Order", "toEntity": "Customer"}],
    )


def test_a_composite_reference_keeps_its_id_and_field_order_matters():
    v1 = _csi(_with_fk("ownedBy", ["customer_id", "region"]))
    renamed = _csi(_with_fk("belongsTo", ["customer_id", "region"]), v1)
    assert (
        renamed["conceptualModel"]["relationships"][0]["reference"]["id"]
        == f"{BASE}/mapping/relationship/ownedBy/reference"
    )
    reordered = _csi(_with_fk("belongsTo", ["region", "customer_id"]), v1)
    assert reordered["conceptualModel"]["relationships"][0]["reference"]["id"].endswith("/belongsTo/reference")


def test_a_label_set_entity_matches_by_its_label_value():
    def labels(value: str) -> dict[str, Any]:
        return {"style": "LABELS", "collectionName": "nodes", "labelsField": "labels", "labelValue": value}

    v1 = _csi(_analysis({"Person": labels("person"), "Company": labels("company")}))
    doc = _csi(_analysis({"Human": labels("person"), "Firm": labels("company"), "Org": labels("org")}), v1)
    assert _ents(doc)["Human"]["id"] == f"{BASE}/mapping/entity/Person"
    assert _ents(doc)["Firm"]["id"] == f"{BASE}/mapping/entity/Company"
    assert _ents(doc)["Org"]["id"] == f"{BASE}/mapping/entity/Org"
    assert validate_csi(doc, naming=False) == []


def _typed_edges(value: str) -> dict[str, Any]:
    return _edges("links", style="GENERIC_WITH_TYPE", typeField="kind", typeValue=value)


def test_typed_edges_sharing_a_collection_are_told_apart_by_their_discriminator():
    ents = {"Customer": _entity("customers", {})}
    v1 = _csi(_analysis(ents, {"placed": _typed_edges("placed"), "paid": _typed_edges("paid")}))
    doc = _csi(_analysis(ents, {"ordered": _typed_edges("placed"), "settled": _typed_edges("paid")}), v1)
    rels = doc["arangoPhysicalMapping"]["relationships"]
    assert rels["ordered"]["id"] == f"{BASE}/mapping/relationship/placed"
    assert rels["ordered"]["propertyIds"] == {"at": f"{BASE}/mapping/relationship/placed/property/at"}
    assert rels["settled"]["id"] == f"{BASE}/mapping/relationship/paid"
    assert validate_csi(doc, naming=False) == []


def _join_table(name: str, schema: str = "sales") -> dict[str, Any]:
    return {
        "style": "DEDICATED_COLLECTION",
        "edgeCollectionName": f"e_{name}",
        "relation": {"kind": "table", "schema": schema, "name": name},
        "properties": {"since": {}},
        "columns": [{"name": "since_ts", "sqlType": "text", "property": "since"}],
    }


def test_a_join_table_relationship_matches_by_its_relation():
    ents = {"Customer": _entity("customers", {})}
    v1 = _csi(_analysis(ents, {"follows": _join_table("customer_follows")}))
    doc = _csi(_analysis(ents, {"subscribes": _join_table("customer_follows")}), v1)
    rel = doc["arangoPhysicalMapping"]["relationships"]["subscribes"]
    assert rel["id"] == f"{BASE}/mapping/relationship/follows"
    assert rel["propertyIds"] == {"since": f"{BASE}/mapping/relationship/follows/property/since"}
    assert validate_csi(doc, naming=False) == []


def test_a_join_table_in_another_schema_is_a_different_location():
    ents = {"Customer": _entity("customers", {})}
    v1 = _csi(_analysis(ents, {"follows": _join_table("customer_follows")}))
    doc = _csi(_analysis(ents, {"subscribes": _join_table("customer_follows", "archive")}), v1)
    assert (
        doc["arangoPhysicalMapping"]["relationships"]["subscribes"]["id"] == f"{BASE}/mapping/relationship/subscribes"
    )


def _two_fks() -> dict[str, Any]:
    v1 = _csi(_with_fk("ownedBy", ["customer_id", "region"]))
    second = copy.deepcopy(v1["conceptualModel"]["relationships"][0])
    second["type"] = "belongsTo"
    second["reference"]["fromCollection"] = "invoices"
    second["reference"]["id"] = f"{BASE}/mapping/relationship/belongsTo/reference"
    second["id"] = f"{BASE}/mapping/relationship/belongsTo"
    v1["conceptualModel"]["relationships"].append(second)
    assert validate_csi(v1, naming=False) == []
    return v1


def test_a_new_reference_sharing_a_type_with_a_carried_one_does_not_reuse_a_retired_id():
    """Arthur's #52 review: ``orders → customers`` (ownedBy) retires, ``invoices → customers``
    is renamed to ownedBy keeping its id, and a new ownedBy ``shipments → customers`` must
    not take the retired ownedBy id.

    Validation refuses the two ownedBy rows (#53), but minting runs before it, so the
    reservation must still hold: the id is never reused, whatever validation then says."""
    from schema_analyzer.csi import _mint_mapping_ids, _relationship_uniqueness_issues
    from schema_analyzer.csi.id_carry import mapping_ids

    v1 = _two_fks()
    v2 = copy.deepcopy(v1)
    invoices = v2["conceptualModel"]["relationships"][1]
    invoices["type"] = "ownedBy"
    shipments = copy.deepcopy(invoices)
    shipments["reference"]["fromCollection"] = "shipments"
    del shipments["reference"]["id"]
    v2["conceptualModel"]["relationships"] = [invoices, shipments]

    out = _mint_mapping_ids(v2, BASE, mapping_ids(v1))
    owned_by = f"{BASE}/mapping/relationship/ownedBy/reference"
    refs = [r["reference"]["id"] for r in out["conceptualModel"]["relationships"]]
    assert refs == [f"{BASE}/mapping/relationship/belongsTo/reference", f"{owned_by}/2"]
    duplicate = "conceptualModel.relationships[1].type 'ownedBy' duplicates relationships[0]"
    assert [issue for issue in _relationship_uniqueness_issues(out) if duplicate in issue]
    assert [issue for issue in validate_csi(out, naming=False) if duplicate in issue]


def test_two_new_references_sharing_a_type_are_still_refused():
    from schema_analyzer.csi import _mint_mapping_ids
    from schema_analyzer.csi.id_carry import mapping_ids

    v1 = _two_fks()
    v2 = copy.deepcopy(v1)
    for rel in v2["conceptualModel"]["relationships"]:
        rel["type"] = "shippedTo"
        del rel["reference"]["id"]
    out = _mint_mapping_ids(v2, BASE, mapping_ids(v1))
    issues = validate_csi(out, naming=False)
    assert any("duplicate" in issue for issue in issues)
    assert "conceptualModel.relationships[1].type 'shippedTo' duplicates relationships[0]" in " ".join(issues)


# ── Source boundary ─────────────────────────────────────────────────────────


def test_a_previous_under_another_publisher_carries_and_reserves_nothing():
    doc = _csi(_analysis({"Client": _entity("customers", {})}), V1, publisher_uri="https://pub.example/csi/other")
    assert _ents(doc)["Client"]["id"] == "https://pub.example/csi/other/mapping/entity/Client"


def test_a_previous_without_ids_carries_nothing():
    unpublished = to_csi(_analysis({"Customer": _entity("customers", {})}), owl_naming=False)
    doc = _csi(_analysis({"Client": _entity("customers", {})}), unpublished)
    assert _ents(doc)["Client"]["id"] == f"{BASE}/mapping/entity/Client"


@pytest.mark.parametrize("key", ["kind", "ref"])
def test_a_previous_describing_another_source_is_refused(key):
    source = {"kind": "postgres", "ref": "crm"}
    v1 = _csi(_analysis({"Customer": _entity("customers", {})}), source=source)
    with pytest.raises(SchemaAnalyzerError, match=f"source {key}") as e:
        _csi(_analysis({"Customer": _entity("customers", {})}), v1, source={**source, key: "other"})
    assert e.value.code == "INVALID_REQUEST"


def test_without_source_refs_previous_and_the_same_publisher_carry():
    """Ordinary analyzer output states no ``source.ref``: passing *previous* with the same
    publisher URI is the caller's attestation that it is the predecessor publication.
    A wrong *previous* under that URI cannot be told apart from the documents, so there
    is deliberately no test claiming it can."""
    assert "ref" not in V1["provenance"]["source"]
    doc = _csi(_analysis({"Client": _entity("customers", {})}), V1)
    assert "ref" not in doc["provenance"]["source"]
    assert _ents(doc)["Client"]["id"] == CUSTOMER


def test_matching_source_kind_and_ref_carry():
    source = {"kind": "postgres", "ref": "crm"}
    v1 = _csi(_analysis({"Customer": _entity("customers", {})}), source=source)
    doc = _csi(_analysis({"Client": _entity("customers", {})}), v1, source=dict(source))
    assert _ents(doc)["Client"]["id"] == CUSTOMER


def test_a_different_source_kind_without_refs_is_refused():
    with pytest.raises(SchemaAnalyzerError, match="source kind") as e:
        _csi(_analysis({"Client": _entity("customers", {})}), V1, source={"kind": "postgres"})
    assert e.value.code == "INVALID_REQUEST"


@pytest.mark.parametrize("ref_side", ["previous", "current"])
def test_a_source_ref_on_one_side_only_is_refused(ref_side):
    with_ref = {"kind": "arangodb", "ref": "crm"}
    v1 = _csi(_analysis({"Customer": _entity("customers", {})}), source=with_ref if ref_side == "previous" else None)
    with pytest.raises(SchemaAnalyzerError, match="names none") as e:
        _csi(_analysis({"Client": _entity("customers", {})}), v1, source=with_ref if ref_side == "current" else None)
    assert e.value.code == "INVALID_REQUEST"
    assert "'crm'" in str(e.value)


@pytest.mark.parametrize("kind_side", ["previous", "current"])
def test_a_source_kind_on_one_side_only_is_refused(kind_side):
    with_kind, without = {"kind": "postgres", "ref": "crm"}, {"ref": "crm"}
    v1 = _csi(
        _analysis({"Customer": _entity("customers", {})}), source=with_kind if kind_side == "previous" else without
    )
    with pytest.raises(SchemaAnalyzerError, match="source.kind 'postgres' .* names none") as e:
        _csi(
            _analysis({"Client": _entity("customers", {})}),
            v1,
            source=with_kind if kind_side == "current" else without,
        )
    assert e.value.code == "INVALID_REQUEST"


def test_neither_source_kind_nor_ref_stated_still_carries():
    v1 = _csi(_analysis({"Customer": _entity("customers", {})}), source={"fingerprint": "a"})
    doc = _csi(_analysis({"Client": _entity("customers", {})}), v1, source={"fingerprint": "b"})
    assert _ents(doc)["Client"]["id"] == CUSTOMER


def test_matching_source_refs_and_a_changed_fingerprint_still_carry():
    v1 = _csi(
        _analysis({"Customer": _entity("customers", {})}), source={"kind": "postgres", "ref": "crm", "fingerprint": "a"}
    )
    doc = _csi(
        _analysis({"Client": _entity("customers", {})}),
        v1,
        source={"kind": "postgres", "ref": "crm", "fingerprint": "b"},
    )
    assert _ents(doc)["Client"]["id"] == CUSTOMER


def test_carried_ids_from_another_publisher_are_still_refused():
    analysis = from_csi(copy.deepcopy(V1))
    with pytest.raises(SchemaAnalyzerError, match="differs from metadata.publisherUri"):
        _csi(analysis, V1, publisher_uri="https://pub.example/csi/other")


# ── Ambiguity, conflicts and reservation ────────────────────────────────────


def test_two_entries_on_one_previous_location_are_refused():
    doc = _analysis({"A": _entity("customers", {}), "B": _entity("customers", {})})
    with pytest.raises(SchemaAnalyzerError, match="share the physical location") as e:
        _csi(doc, V1)
    assert e.value.code == "INVALID_REQUEST"


def test_one_entry_matching_two_previous_entries_is_refused():
    v1 = _csi(_analysis({"A": _entity("customers", {}), "B": _entity("customers", {})}))
    with pytest.raises(SchemaAnalyzerError, match="share the physical location"):
        _csi(_analysis({"C": _entity("customers", {})}), v1)


def test_two_properties_on_one_previous_field_are_refused():
    now = _analysis({"Customer": _entity("customers", {"email": {"field": "email"}, "mail": {"field": "email"}})})
    with pytest.raises(SchemaAnalyzerError, match="properties"):
        _csi(now, V1)


def test_a_carried_id_that_contradicts_its_location_is_refused():
    analysis = from_csi(copy.deepcopy(V1))
    analysis["physicalMapping"]["entities"]["Customer"]["id"] = f"{BASE}/mapping/entity/Other"
    with pytest.raises(SchemaAnalyzerError, match="its physical location had"):
        _csi(analysis, V1)


def test_a_previous_with_invalid_ids_is_refused():
    bad = copy.deepcopy(V1)
    for mapping in ("arangoPhysicalMapping", "physicalMapping"):
        bad[mapping]["entities"]["Customer"]["propertyIds"]["email"] = CUSTOMER
    with pytest.raises(SchemaAnalyzerError, match="previous has invalid mapping ids"):
        _csi(_analysis({"Customer": _entity("customers", {})}), bad)


def test_a_retired_id_is_not_reused_by_another_location():
    """Without #52 the new ``Customer`` silently took the id of the one that left."""
    doc = _csi(_analysis({"Customer": _entity("other_customers", {"email": {"field": "x"}})}), V1)
    assert _ents(doc)["Customer"]["id"] == f"{CUSTOMER}/2"
    assert _ents(doc)["Customer"]["propertyIds"]["email"] == f"{EMAIL}/2"


def test_a_name_reused_beside_a_carried_id_gets_a_new_one():
    """Without #52 this was a duplicate mapping id and the export was refused."""
    doc = _csi(
        _analysis(
            {
                "Client": _entity("customers", {"emailAddress": {"field": "email"}}),
                "Customer": _entity("legacy_customers", {"email": {"field": "email2"}}),
            }
        ),
        V1,
    )
    assert _ents(doc)["Client"]["id"] == CUSTOMER
    assert _ents(doc)["Customer"]["id"] == f"{CUSTOMER}/2"
    assert _ents(doc)["Customer"]["propertyIds"]["email"] == f"{EMAIL}/2"
    assert validate_csi(doc, naming=False) == []


def test_the_suffix_skips_ids_already_taken_and_survives_the_next_export():
    v2 = _csi(_analysis({"Customer": _entity("second", {}), "Old": _entity("customers", {})}), V1)
    assert _ents(v2)["Old"]["id"] == CUSTOMER
    assert _ents(v2)["Customer"]["id"] == f"{CUSTOMER}/2"
    v3 = _csi(
        _analysis({"Customer": _entity("third", {}), "Keep": _entity("second", {}), "Old": _entity("customers", {})}),
        v2,
    )
    assert _ents(v3)["Keep"]["id"] == f"{CUSTOMER}/2"
    assert _ents(v3)["Customer"]["id"] == f"{CUSTOMER}/3"
    assert (
        _csi(
            _analysis(
                {"Customer": _entity("third", {}), "Keep": _entity("second", {}), "Old": _entity("customers", {})}
            ),
            v3,
        )
        == v3
    )


def test_reservation_covers_the_previous_document_only():
    """An id retired two publications back is not remembered: there is no id registry."""
    v2 = _csi(_analysis({"Order": _entity("orders", {})}), V1)
    v3 = _csi(_analysis({"Customer": _entity("elsewhere", {})}), v2)
    assert _ents(v3)["Customer"]["id"] == CUSTOMER


def test_minting_does_not_depend_on_entry_order():
    ents = {
        "Customer": _entity("legacy", {}),
        "Customer%2F2": _entity("odd", {}),  # a name that looks like a suffix stays a name
    }
    forward = _csi(_analysis(ents), V1)
    backward = _csi(_analysis(dict(reversed(ents.items()))), V1)
    assert {n: s["id"] for n, s in _ents(forward).items()} == {n: s["id"] for n, s in _ents(backward).items()}
    assert _ents(forward)["Customer"]["id"] == f"{CUSTOMER}/2"


def test_without_a_collision_ids_are_the_plain_ones():
    doc = _csi(_analysis({"Order": _entity("orders", {"total": {}})}), V1)
    assert _ents(doc)["Order"]["propertyIds"] == {"total": f"{BASE}/mapping/entity/Order/property/total"}


# ── Inputs are never changed ────────────────────────────────────────────────


def test_previous_and_the_analysis_are_not_changed():
    previous = copy.deepcopy(V1)
    analysis = _analysis({"Client": _entity("customers", {"emailAddress": {"field": "email"}})})
    before_previous, before_analysis = copy.deepcopy(previous), copy.deepcopy(analysis)
    _csi(analysis, previous)
    assert previous == before_previous
    assert analysis == before_analysis


def test_an_import_sharing_objects_with_previous_changes_neither():
    previous = copy.deepcopy(V1)
    analysis = from_csi(previous)
    assert analysis["physicalMapping"] is previous["arangoPhysicalMapping"]  # the shape #52 must survive
    analysis["conceptualSchema"]["entities"][0]["name"] = "Client"
    analysis["physicalMapping"] = {"entities": {"Client": analysis["physicalMapping"]["entities"]["Customer"]}}
    analysis["physicalMapping"]["relationships"] = {}
    before_previous, before_analysis = copy.deepcopy(previous), copy.deepcopy(analysis)
    doc = _csi(analysis, previous)
    assert _ents(doc)["Client"]["id"] == CUSTOMER
    assert previous == before_previous
    assert analysis == before_analysis


# ── Existing behavior ───────────────────────────────────────────────────────


def test_without_previous_the_output_is_unchanged():
    analysis = _analysis({"Client": _entity("customers", {})})
    assert _ents(_csi(analysis))["Client"]["id"] == f"{BASE}/mapping/entity/Client"


def test_without_a_publisher_previous_adds_no_ids():
    doc = to_csi(_analysis({"Client": _entity("customers", {})}), owl_naming=False, previous=V1)
    assert "id" not in _ents(doc)["Client"]
    assert "physicalMapping" not in doc


@pytest.mark.parametrize("bad", ["not-a-dict", None])
@pytest.mark.parametrize("with_previous", [True, False])
def test_a_non_object_property_ids_is_invalid_request(bad, with_previous):
    analysis = _analysis({"Customer": _entity("customers", {"email": {"field": "email"}}, propertyIds=bad)})
    before = copy.deepcopy(analysis), copy.deepcopy(V1)
    with pytest.raises(SchemaAnalyzerError) as err:
        _csi(analysis, V1 if with_previous else None)
    assert err.value.code == "INVALID_REQUEST"
    assert (analysis, V1) == before


def test_a_previous_that_is_not_csi_is_still_refused():
    with pytest.raises(SchemaAnalyzerError, match="must be a CSI document"):
        _csi(_analysis({"Customer": _entity("customers", {})}), {"nope": 1})


def test_declared_datatypes_still_carry_beside_ids():
    v1 = copy.deepcopy(V1)
    v1["conceptualModel"]["entities"][0]["properties"][0].update(datatype="xsd:string", datatypeSource="declared")
    doc = _csi(_analysis({"Customer": _entity("customers", {"email": {"field": "email"}})}), v1)
    prop = doc["conceptualModel"]["entities"][0]["properties"][0]
    assert (prop["datatype"], prop["datatypeSource"]) == ("xsd:string", "declared")
    assert _ents(doc)["Customer"]["propertyIds"] == {"email": EMAIL}


def test_owl_naming_renames_and_still_carries():
    v1 = to_csi(_analysis({"customers": _entity("customers", {"email_addr": {}})}), publisher_uri=BASE)
    doc = to_csi(_analysis({"clients": _entity("customers", {"email_addr": {}})}), publisher_uri=BASE, previous=v1)
    ((name, spec),) = _ents(doc).items()
    assert name == "Client"
    assert spec["id"] == f"{BASE}/mapping/entity/Customer"
    assert spec["propertyIds"] == {"emailAddr": f"{BASE}/mapping/entity/Customer/property/emailAddr"}


def test_the_tool_carries_ids_through_csi_previous():
    analysis = _analysis({"Client": _entity("customers", {"email": {"field": "email"}})})
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "csi",
            "input": {"analysis": analysis},
            "outputOptions": {"csiPublisherUri": BASE, "csiPrevious": V1, "csiOwlNaming": False},
        }
    )
    assert resp["ok"], resp
    assert resp["result"]["csi"]["arangoPhysicalMapping"]["entities"]["Client"]["id"] == CUSTOMER


def test_the_tool_reports_an_ambiguous_previous_as_invalid_request():
    analysis = _analysis({"A": _entity("customers", {}), "B": _entity("customers", {})})
    resp = run_tool(
        {
            "contractVersion": "1",
            "operation": "csi",
            "input": {"analysis": analysis},
            "outputOptions": {"csiPublisherUri": BASE, "csiPrevious": V1, "csiOwlNaming": False},
        }
    )
    assert not resp["ok"]
    assert resp["error"]["code"] == "INVALID_REQUEST"
    assert "share the physical location" in resp["error"]["message"]
