"""CC-12 OWL naming for CSI conceptual models (contextual-data-fabric CC-12)."""

import pytest

from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.csi.naming import (
    apply_owl_naming,
    lower_camel,
    naming_issues,
    pascal_singular,
)
from schema_analyzer.errors import SchemaAnalyzerError

RAW = {
    "csiVersion": "1",
    "conceptualModel": {
        "entities": [
            {
                "name": "documents",
                "labels": ["documents"],
                "properties": [{"name": "account_id"}, {"name": "citable_url"}, {"name": "_uri"}],
            }
        ],
        "relationships": [{"type": "HAS_CHUNK", "fromEntity": "documents", "toEntity": "chunks"}],
    },
    "arangoPhysicalMapping": {
        "entities": {
            "documents": {
                "style": "COLLECTION",
                "collectionName": "documents",
                "properties": {"account_id": {"field": "account_id", "indexed": True}},
            }
        },
        "relationships": {"HAS_CHUNK": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "has_chunk"}},
    },
    "provenance": {"producer": "t", "direction": "reverse", "source": {"kind": "arango", "ref": "x"}},
}


def test_pascal_singular_cases():
    assert pascal_singular("usage_metrics") == "UsageMetric"
    assert pascal_singular("nps_surveys") == "NpsSurvey"
    assert pascal_singular("accounts") == "Account"
    assert pascal_singular("Ticket") == "Ticket"
    assert pascal_singular("FIN_METRICS") == "FinMetric"
    assert pascal_singular("people", {"people": "Person"}) == "Person"  # override map


def test_lower_camel_cases():
    assert lower_camel("account_id") == "accountId"
    assert lower_camel("HAS_NAME") == "hasName"
    assert lower_camel("HTTPServer") == "httpServer"
    assert lower_camel("source") == "source"
    assert lower_camel("_uri") == "_uri"  # system fields keep their underscore


def test_apply_owl_naming_renames_conceptual_keeps_physical():
    out = apply_owl_naming(RAW)
    ent = out["conceptualModel"]["entities"][0]
    assert ent["name"] == "Document"
    assert [p["name"] for p in ent["properties"]] == ["accountId", "citableUrl", "_uri"]

    spec = out["arangoPhysicalMapping"]["entities"]["Document"]
    assert spec["collectionName"] == "documents"  # physical untouched
    assert spec["properties"]["accountId"] == {"field": "account_id", "indexed": True}
    assert spec["properties"]["citableUrl"]["field"] == "citable_url"

    rel = out["conceptualModel"]["relationships"][0]
    assert rel["type"] == "hasChunk" and rel["fromEntity"] == "Document"
    assert out["arangoPhysicalMapping"]["relationships"]["hasChunk"]["edgeCollectionName"] == "has_chunk"


def test_apply_owl_naming_is_idempotent():
    once = apply_owl_naming(RAW)
    assert apply_owl_naming(once) == once


def test_naming_issues_flag_raw_and_pass_conforming():
    assert naming_issues(RAW)
    assert naming_issues(apply_owl_naming(RAW)) == []


def test_validate_csi_enforces_naming_by_default():
    conforming = apply_owl_naming(RAW)
    assert validate_csi(conforming) == []
    assert any("CC-12" in e for e in validate_csi(RAW))
    assert validate_csi(RAW, naming=False) == []  # escape hatch


def test_to_csi_applies_owl_naming_by_default():
    analysis = {
        "conceptualSchema": RAW["conceptualModel"],
        "physicalMapping": RAW["arangoPhysicalMapping"],
        "metadata": {"confidence": 0.9},
    }
    doc = to_csi(analysis, source={"kind": "arango", "ref": "x"})
    assert doc["conceptualModel"]["entities"][0]["name"] == "Document"
    assert validate_csi(doc) == []
    raw_doc = to_csi(analysis, source={"kind": "arango", "ref": "x"}, owl_naming=False)
    assert raw_doc["conceptualModel"]["entities"][0]["name"] == "documents"


def _analysis(entities, mapping, relationships=(), rel_mapping=None, **physical):
    return {
        "conceptualSchema": {"entities": entities, "relationships": list(relationships)},
        "physicalMapping": {"entities": mapping, "relationships": rel_mapping or {}, **physical},
        "metadata": {},
    }


def test_to_csi_refuses_two_entities_that_rename_to_one_name():
    # `user` and `users` both become `User`; the mapping kept only one of them.
    analysis = _analysis(
        [{"name": "user"}, {"name": "users"}],
        {
            "user": {"style": "LABEL", "collectionName": "nodes", "typeField": "kind", "typeValue": "user"},
            "users": {"style": "COLLECTION", "collectionName": "users"},
        },
    )
    with pytest.raises(SchemaAnalyzerError, match=r"entity names: 'user', 'users' all become 'User'") as err:
        to_csi(analysis)
    assert err.value.code == "INVALID_REQUEST"
    assert "entity_overrides" in str(err.value)
    # The documented way out: an override keeps both mappings.
    doc = to_csi(analysis, entity_overrides={"user": "UserLabel"})
    assert sorted(doc["arangoPhysicalMapping"]["entities"]) == ["User", "UserLabel"]


def test_to_csi_refuses_two_properties_that_rename_to_one_name():
    analysis = _analysis(
        [{"name": "Account", "properties": [{"name": "account_id"}, {"name": "accountId"}]}],
        {"Account": {"style": "COLLECTION", "collectionName": "accounts"}},
    )
    with pytest.raises(SchemaAnalyzerError, match=r"property names on 'Account': 'accountId', 'account_id'"):
        to_csi(analysis)
    doc = to_csi(analysis, property_overrides={"accountId": "legacyAccountId"})
    assert sorted(doc["arangoPhysicalMapping"]["entities"]["Account"]["properties"]) == ["accountId", "legacyAccountId"]


def test_to_csi_refuses_two_relationships_that_rename_to_one_name():
    analysis = _analysis(
        [{"name": "A"}, {"name": "B"}],
        {},
        relationships=[
            {"type": "HAS_B", "fromEntity": "A", "toEntity": "B"},
            {"type": "hasB", "fromEntity": "B", "toEntity": "A"},
        ],
        rel_mapping={
            "HAS_B": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "has_b"},
            "hasB": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "b_links"},
        },
    )
    with pytest.raises(SchemaAnalyzerError, match=r"relationship names: 'HAS_B', 'hasB' all become 'hasB'"):
        to_csi(analysis)


def test_to_csi_allows_one_relationship_type_used_twice():
    # The same raw type on two conceptual relationships is one name, not a clash.
    analysis = _analysis(
        [{"name": "A"}, {"name": "B"}],
        {},
        relationships=[
            {"type": "LINKS", "fromEntity": "A", "toEntity": "B"},
            {"type": "LINKS", "fromEntity": "B", "toEntity": "A"},
        ],
    )
    assert [r["type"] for r in to_csi(analysis)["conceptualModel"]["relationships"]] == ["links", "links"]


def test_to_csi_renames_shard_family_members_and_subclass_proposals():
    analysis = _analysis(
        [{"name": "IBEXDocument"}, {"name": "OR1200Document"}],
        {
            "IBEXDocument": {"style": "COLLECTION", "collectionName": "IBEX_Documents"},
            "OR1200Document": {"style": "COLLECTION", "collectionName": "OR1200_Documents"},
        },
        shardFamilies=[{"name": "Document", "members": [{"entity": "IBEXDocument"}, {"entity": "OR1200Document"}]}],
    )
    analysis["conceptualSchema"]["subClassOfProposals"] = [{"subClass": "IBEXDocument", "superClass": "Document"}]
    back = from_csi(to_csi(analysis))
    names = {e["name"] for e in back["conceptualSchema"]["entities"]}
    members = {m["entity"] for m in back["physicalMapping"]["shardFamilies"][0]["members"]}
    proposal = back["conceptualSchema"]["subClassOfProposals"][0]
    assert members == names == {"IbexDocument", "Or1200Document"}
    assert proposal == {"subClass": "IbexDocument", "superClass": "Document"}


def test_to_csi_renames_abstract_classes_with_their_entities():
    analysis = _analysis(
        [{"name": "orders"}, {"name": "online_orders"}, {"name": "Order_Base", "abstract": True}],
        {
            "orders": {"style": "COLLECTION", "collectionName": "orders"},
            "online_orders": {"style": "COLLECTION", "collectionName": "online_orders"},
        },
    )
    analysis["conceptualSchema"]["abstractClasses"] = [
        {"conceptualClass": "Order_Base", "subClasses": ["orders", "online_orders"], "members": ["orders"]}
    ]
    back = from_csi(to_csi(analysis))
    abstract = back["conceptualSchema"]["abstractClasses"][0]
    names = {e["name"] for e in back["conceptualSchema"]["entities"]}
    assert abstract["conceptualClass"] in names
    assert set(abstract["subClasses"]) <= names
    assert set(abstract["members"]) <= names
