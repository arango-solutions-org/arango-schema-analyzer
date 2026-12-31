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


def test_to_csi_refuses_one_relationship_type_used_twice_as_a_duplicate_not_a_naming_clash():
    # The same raw type on two conceptual relationships is one name, not a naming clash;
    # it is refused because a relationship type is unique in a document (issue #53).
    analysis = _analysis(
        [{"name": "A"}, {"name": "B"}],
        {},
        relationships=[
            {"type": "LINKS", "fromEntity": "A", "toEntity": "B"},
            {"type": "LINKS", "fromEntity": "B", "toEntity": "A"},
        ],
    )
    with pytest.raises(SchemaAnalyzerError, match="duplicate relationship types.*'links' duplicates") as err:
        to_csi(analysis)
    assert err.value.code == "INVALID_REQUEST"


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


# --- The csi tool operation: the clash's way out is reachable through the contract ---

_PROPERTY_CLASH = _analysis(
    [{"name": "Account", "properties": [{"name": "account_id"}, {"name": "accountId"}]}],
    {"Account": {"style": "COLLECTION", "collectionName": "accounts"}},
)
_ENTITY_CLASH = _analysis(
    [{"name": "user"}, {"name": "users"}],
    {
        "user": {"style": "LABEL", "collectionName": "nodes", "typeField": "kind", "typeValue": "user"},
        "users": {"style": "COLLECTION", "collectionName": "users"},
    },
)


# The analysis metadata the tool contract requires (same fields as tests/test_csi.py).
_CONTRACT_METADATA = {
    "confidence": 0.9,
    "timestamp": "2026-11-18T00:00:00Z",
    "analyzedCollectionCounts": {"documentCollections": 1, "edgeCollections": 0},
    "detectedPatterns": [],
}


def _run_csi(analysis: dict, output_options: dict | None = None) -> dict:
    from schema_analyzer.tool import run_tool
    from schema_analyzer.tool_contract_v1 import validate_response_v1

    analysis = {
        **analysis,
        "conceptualSchema": {**analysis["conceptualSchema"], "properties": []},
        "metadata": _CONTRACT_METADATA,
    }
    req: dict = {
        "contractVersion": "1",
        "requestId": "csi-naming",
        "operation": "csi",
        "input": {"analysis": analysis},
        "outputOptions": output_options or {},
    }
    resp = run_tool(req)
    assert validate_response_v1(resp) == []
    return resp


def test_tool_csi_clash_error_names_the_request_fields_not_to_csi_arguments():
    for analysis, override_field in (
        (_PROPERTY_CLASH, "outputOptions.csiPropertyOverrides"),
        (_ENTITY_CLASH, "outputOptions.csiEntityOverrides"),
    ):
        resp = _run_csi(analysis)
        assert resp["ok"] is False
        assert resp["error"]["code"] == "INVALID_REQUEST"
        message = resp["error"]["message"]
        assert override_field in message and "outputOptions.csiOwlNaming=false" in message
        assert "to_csi" not in message and "owl_naming=False" not in message


def test_tool_csi_property_override_resolves_a_clash():
    resp = _run_csi(_PROPERTY_CLASH, {"csiPropertyOverrides": {"accountId": "legacyAccountId"}})
    assert resp["ok"] is True, resp
    props = resp["result"]["csi"]["arangoPhysicalMapping"]["entities"]["Account"]["properties"]
    assert sorted(props) == ["accountId", "legacyAccountId"]


def test_tool_csi_entity_override_resolves_a_clash():
    resp = _run_csi(_ENTITY_CLASH, {"csiEntityOverrides": {"user": "UserLabel"}})
    assert resp["ok"] is True, resp
    assert sorted(resp["result"]["csi"]["arangoPhysicalMapping"]["entities"]) == ["User", "UserLabel"]


def test_tool_csi_owl_naming_false_keeps_raw_names():
    resp = _run_csi(_PROPERTY_CLASH, {"csiOwlNaming": False})
    assert resp["ok"] is True, resp
    (account,) = resp["result"]["csi"]["conceptualModel"]["entities"]
    assert sorted(p["name"] for p in account["properties"]) == ["accountId", "account_id"]


def test_tool_csi_rejects_a_non_string_override():
    resp = _run_csi(_PROPERTY_CLASH, {"csiPropertyOverrides": {"accountId": 7}})
    assert resp["ok"] is False
    assert resp["error"]["code"] == "INVALID_REQUEST"
    assert "7 is not of type 'string'" in resp["error"]["message"]


# --- A rename onto a key only the physical mapping has would drop that mapping ---


def test_to_csi_refuses_an_entity_rename_onto_a_mapping_only_entity_key():
    analysis = _analysis(
        [{"name": "members"}],
        {
            "members": {"style": "COLLECTION", "collectionName": "m1"},
            "Member": {"style": "COLLECTION", "collectionName": "m2"},
        },
    )
    with pytest.raises(SchemaAnalyzerError, match=r"mapped entity names: 'Member', 'members' all become 'Member'"):
        to_csi(analysis)


def test_to_csi_refuses_an_entity_override_onto_a_mapping_only_entity_key():
    analysis = _analysis(
        [{"name": "users"}],
        {
            "users": {"style": "COLLECTION", "collectionName": "users"},
            "Member": {"style": "COLLECTION", "collectionName": "members"},
        },
    )
    with pytest.raises(SchemaAnalyzerError, match=r"mapped entity names: 'Member', 'users' all become 'Member'"):
        to_csi(analysis, entity_overrides={"users": "Member"})
    doc = to_csi(analysis, entity_overrides={"users": "Person"})
    assert sorted(doc["arangoPhysicalMapping"]["entities"]) == ["Member", "Person"]


def test_to_csi_refuses_a_property_rename_onto_a_mapping_only_property_key():
    mapping = {
        "Account": {
            "style": "COLLECTION",
            "collectionName": "accounts",
            "properties": {"account_id": {"field": "account_id"}, "accountId": {"field": "acct"}},
        }
    }
    analysis = _analysis([{"name": "Account", "properties": [{"name": "account_id"}]}], mapping)
    with pytest.raises(SchemaAnalyzerError, match=r"mapped property names on 'Account': 'accountId', 'account_id'"):
        to_csi(analysis)
    with pytest.raises(SchemaAnalyzerError, match=r"mapped property names on 'Account'"):
        to_csi(analysis, property_overrides={"account_id": "accountId"})
    doc = to_csi(analysis, property_overrides={"account_id": "legacyAccountId"})
    props = doc["arangoPhysicalMapping"]["entities"]["Account"]["properties"]
    assert props == {"legacyAccountId": {"field": "account_id"}, "accountId": {"field": "acct"}}


def test_to_csi_keeps_a_property_already_mapped_under_its_new_name():
    # The physical map already uses the OWL name: that is this property's own entry, not a clash.
    mapping = {"Account": {"style": "COLLECTION", "collectionName": "accounts", "properties": {"accountId": {}}}}
    analysis = _analysis([{"name": "Account", "properties": [{"name": "account_id"}]}], mapping)
    doc = to_csi(analysis)
    assert doc["arangoPhysicalMapping"]["entities"]["Account"]["properties"] == {"accountId": {"field": "account_id"}}


def test_to_csi_refuses_a_relationship_rename_onto_a_mapping_only_relationship_key():
    analysis = _analysis(
        [{"name": "A"}, {"name": "B"}],
        {},
        relationships=[{"type": "HAS_B", "fromEntity": "A", "toEntity": "B"}],
        rel_mapping={
            "HAS_B": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "has_b"},
            "hasB": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "b_links"},
        },
    )
    with pytest.raises(SchemaAnalyzerError, match=r"mapped relationship names: 'HAS_B', 'hasB' all become 'hasB'"):
        to_csi(analysis)


# --- Override values must themselves be CC-12 names; overrides need OWL naming on ---


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"entity_overrides": {"user": "bad name"}}, r"entity_overrides maps 'user' to 'bad name'.*PascalCase"),
        ({"entity_overrides": {"user": "user_label"}}, r"entity_overrides maps 'user' to 'user_label'"),
        (
            {"property_overrides": {"accountId": "LegacyId"}},
            r"property_overrides maps 'accountId' to 'LegacyId'.*lowerCamel",
        ),
        ({"property_overrides": {"accountId": ""}}, r"property_overrides maps 'accountId' to ''"),
    ],
)
def test_to_csi_refuses_an_override_that_is_not_a_cc12_name(kwargs, message):
    with pytest.raises(SchemaAnalyzerError, match=message) as err:
        to_csi(_ENTITY_CLASH, **kwargs)
    assert err.value.code == "INVALID_REQUEST"


def test_to_csi_refuses_overrides_with_owl_naming_off():
    with pytest.raises(SchemaAnalyzerError, match=r"is off \(owl_naming=False\), so property_overrides would"):
        to_csi(_PROPERTY_CLASH, owl_naming=False, property_overrides={"accountId": "legacyAccountId"})
    with pytest.raises(SchemaAnalyzerError, match=r"so entity_overrides and property_overrides would be ignored"):
        to_csi(_PROPERTY_CLASH, owl_naming=False, entity_overrides={"x": "X"}, property_overrides={"a": "b"})
    assert to_csi(_PROPERTY_CLASH, owl_naming=False, property_overrides={})  # an empty map is no override


def test_tool_csi_bad_override_and_owl_off_errors_name_the_request_fields():
    resp = _run_csi(_PROPERTY_CLASH, {"csiPropertyOverrides": {"accountId": "legacy id"}})
    assert resp["ok"] is False and resp["error"]["code"] == "INVALID_REQUEST"
    assert "outputOptions.csiPropertyOverrides maps 'accountId' to 'legacy id'" in resp["error"]["message"]
    resp = _run_csi(_PROPERTY_CLASH, {"csiOwlNaming": False, "csiPropertyOverrides": {"accountId": "x"}})
    assert resp["ok"] is False and resp["error"]["code"] == "INVALID_REQUEST"
    message = resp["error"]["message"]
    assert "outputOptions.csiPropertyOverrides" in message and "outputOptions.csiOwlNaming=false" in message


@pytest.mark.parametrize(
    "kwargs",
    [{"entity_overrides": {"user": "UserLabel\n"}}, {"property_overrides": {"accountId": "legacyId\n"}}],
)
def test_to_csi_refuses_an_override_with_a_trailing_newline(kwargs):
    # `$` matches before a final newline; the whole value must be the name.
    with pytest.raises(SchemaAnalyzerError, match=r"maps .* which is not a"):
        to_csi(_ENTITY_CLASH, **kwargs)


def test_validate_csi_flags_a_name_with_a_trailing_newline():
    doc = to_csi(_ENTITY_CLASH, entity_overrides={"user": "UserLabel"})
    doc["conceptualModel"]["entities"][0]["name"] = "UserLabel\n"
    assert any("UserLabel\\n" in issue for issue in validate_csi(doc))


def test_to_csi_accepts_a_property_override_that_keeps_a_system_field_underscore():
    analysis = _analysis(
        [{"name": "Account", "properties": [{"name": "_account_id"}, {"name": "_accountId"}]}],
        {"Account": {"style": "COLLECTION", "collectionName": "accounts"}},
    )
    with pytest.raises(SchemaAnalyzerError, match=r"'_accountId', '_account_id' all become '_accountId'"):
        to_csi(analysis)
    doc = to_csi(analysis, property_overrides={"_account_id": "_legacyAccountId"})
    assert validate_csi(doc) == []
    assert sorted(doc["arangoPhysicalMapping"]["entities"]["Account"]["properties"]) == [
        "_accountId",
        "_legacyAccountId",
    ]


def test_to_csi_refuses_an_override_map_that_is_not_a_dict():
    with pytest.raises(SchemaAnalyzerError, match=r"entity_overrides must be a dict of raw name to name, not list"):
        to_csi(_ENTITY_CLASH, entity_overrides=[("user", "UserLabel")])  # type: ignore[arg-type]


def test_apply_owl_naming_partial_option_names_fall_back_to_python_names():
    doc = to_csi(_ENTITY_CLASH, owl_naming=False)
    with pytest.raises(SchemaAnalyzerError, match=r"or set X or owl_naming=False"):
        apply_owl_naming(doc, option_names={"how": "set", "entity_overrides": "X"})
