"""Document collections yielding one entity name keep an entity each (PRD §3.4).

``physicalMapping.entities`` is keyed by entity name, so the last collection to produce a
name used to overwrite the others. The first collection by name now keeps the plain name
and the others are qualified ``<name>_VIA_<COLLECTION>``, as relationship types are, and
everything that refers to an entity by name follows.
"""

from __future__ import annotations

import copy
import itertools

import pytest

from schema_analyzer.baseline import add_label_aliases, infer_baseline_from_snapshot
from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.exports import build_cypher_resolution_index
from schema_analyzer.mapping import PhysicalMapping
from schema_analyzer.shard_families import detect_shard_families


def _plain(name: str, entity: str, *fields: str) -> dict:
    return {
        "name": name,
        "type": "document",
        "inferred_entity_type": entity,
        "count": 5,
        "observed_fields": {"fields": list(fields or ("id",))},
    }


def _typed(name: str, values: list[str], **extra) -> dict:
    return {
        "name": name,
        "type": "document",
        "count": 3 * len(values),
        "candidate_type_fields": ["type"],
        "sample_field_value_counts": {"type": [{"value": v, "count": 3} for v in values]},
        "observed_fields": {"by_type": {v: ["id"] for v in values}},
        **extra,
    }


def _edge(name: str, endpoints: dict, values: tuple[str, ...] = ("KNOWS", "LIKES")) -> dict:
    return {
        "name": name,
        "type": "edge",
        "count": 3,
        "candidate_type_fields": ["type"],
        "sample_field_value_counts": {"type": [{"value": v, "count": 3} for v in values]},
        "edge_endpoints": endpoints,
        "observed_fields": {"by_type": {v: [] for v in values}},
    }


def _infer(*collections: dict, **kwargs) -> dict:
    return infer_baseline_from_snapshot(
        {"version": 1, "collections": copy.deepcopy(list(collections)), "graphs": []}, **kwargs
    )


def _entities(out: dict) -> dict[str, tuple]:
    """name → (collection, type value), checking the two layers agree."""
    mapped = out["physicalMapping"]["entities"]
    rows = out["conceptualSchema"]["entities"]
    assert sorted(e["name"] for e in rows) == sorted(mapped), "conceptual names and mapping keys differ"
    assert all(e["labels"][0] == e["name"] for e in rows)
    return {n: (m["collectionName"], m.get("typeValue") or m.get("labelValue")) for n, m in mapped.items()}


def _ends(out: dict) -> dict[str, tuple]:
    return {r["type"]: (r["fromEntity"], r["toEntity"]) for r in out["conceptualSchema"]["relationships"]}


def test_two_collections_inferring_one_name_keep_both():
    out = _infer(_plain("users", "User", "email"), _plain("user", "User", "login"))
    assert _entities(out) == {"User": ("user", None), "User_VIA_USERS": ("users", None)}
    # Each keeps its own properties, in the model and in the mapping.
    props = {e["name"]: [p["name"] for p in e["properties"]] for e in out["conceptualSchema"]["entities"]}
    assert props == {"User": ["login"], "User_VIA_USERS": ["email"]}
    assert list(out["physicalMapping"]["entities"]["User_VIA_USERS"]["properties"]) == ["email"]


def test_a_type_value_and_a_collection_sharing_a_name_keep_both():
    out = _infer(_typed("nodes", ["Person", "Order"]), _plain("people", "Person"))
    assert _entities(out) == {
        "Person": ("nodes", "Person"),
        "Order": ("nodes", "Order"),
        "Person_VIA_PEOPLE": ("people", None),
    }


@pytest.mark.parametrize("multi_label", [False, True])
def test_one_label_in_two_collections_keeps_both(multi_label):
    extra = {"label_cooccurrence": {"type": {"Order": {"Paid": 1}}}}
    out = _infer(_typed("n1", ["Person", "Order"], **extra), _typed("n2", ["Person", "City"]), multi_label=multi_label)
    assert _entities(out) == {
        "Person": ("n1", "Person"),
        "Order": ("n1", "Order"),
        "Person_VIA_N2": ("n2", "Person"),
        "City": ("n2", "City"),
    }


def test_two_labels_of_one_collection_that_read_the_same_keep_both():
    out = _infer(_typed("nodes", ["fin_metric", "fin-metric"]))
    assert _entities(out) == {"FinMetric": ("nodes", "fin-metric"), "FinMetric_VIA_NODES": ("nodes", "fin_metric")}
    aliases = {n: m["aliases"] for n, m in out["physicalMapping"]["entities"].items()}
    assert aliases == {"FinMetric": ["fin-metric"], "FinMetric_VIA_NODES": ["fin_metric"]}


def test_three_labels_of_one_collection_that_read_the_same_keep_all():
    out = _infer(_typed("nodes", ["fin_metric", "fin-metric", "fin__metric"]))
    assert _entities(out) == {
        "FinMetric": ("nodes", "fin-metric"),
        "FinMetric_VIA_NODES": ("nodes", "fin__metric"),
        "FinMetric_VIA_NODES_2": ("nodes", "fin_metric"),
    }


def test_a_qualified_name_never_takes_a_name_the_data_already_uses():
    out = _infer(_plain("user", "User"), _plain("users", "User"), _plain("zz", "User_VIA_USERS"))
    assert _entities(out) == {
        "User": ("user", None),
        "User_VIA_USERS_2": ("users", None),
        "User_VIA_USERS": ("zz", None),
    }


def test_names_do_not_depend_on_the_order_collections_are_listed_in():
    collections = [_plain("users", "User"), _plain("user", "User"), _typed("nodes", ["User", "Order"])]
    results = {tuple(sorted(_entities(_infer(*p)).items())) for p in itertools.permutations(collections)}
    assert results == {
        (
            ("Order", ("nodes", "Order")),
            ("User", ("nodes", "User")),
            ("User_VIA_USER", ("user", None)),
            ("User_VIA_USERS", ("users", None)),
        )
    }


def test_the_collection_strategy_follows_the_rule():
    out = _infer(
        _typed("user", ["A", "B"], inferred_entity_type="User"), _plain("users", "User"), collection_per_entity=True
    )
    assert _entities(out) == {"User": ("user", None), "User_VIA_USERS": ("users", None)}


# ── What refers to an entity by name ────────────────────────────────


def test_an_edge_between_collections_points_at_their_own_entities():
    ends = {"from_collections": ["users"], "to_collections": ["user"]}
    dedicated = {**_edge("follows", ends, ()), "candidate_type_fields": [], "inferred_relationship_type": "FOLLOWS"}
    by_relation = {"KNOWS": ends, "LIKES": {"from_collections": ["user"], "to_collections": ["users"]}}
    generic = _edge("e", {"collections_by_relation": by_relation})
    out = _infer(_plain("users", "User"), _plain("user", "User"), dedicated, generic)
    assert _ends(out) == {
        "FOLLOWS": ("User_VIA_USERS", "User"),
        "KNOWS": ("User_VIA_USERS", "User"),
        "LIKES": ("User", "User_VIA_USERS"),
    }


def _typed_ends(frm: list[str], to: list[str], from_type: str = "Person", to_type: str = "Person") -> dict:
    types = {"from_entity_types": [from_type], "to_entity_types": [to_type]}
    return {
        "from_collections": frm,
        "to_collections": to,
        "entity_types_by_relation": {"KNOWS": types, "LIKES": types},
    }


@pytest.mark.parametrize(
    ("frm", "to", "expected"),
    [
        (["n2"], ["n1"], ("Person_VIA_N2", "Person")),
        # Edges from both collections: the type alone does not say which Person is meant.
        (["n1", "n2"], ["n2"], ("Any", "Person_VIA_N2")),
        # Neither collection is where the edge points.
        (["elsewhere"], ["n1"], ("Any", "Person")),
        ([], ["n1"], ("Any", "Person")),
    ],
)
def test_an_edge_between_types_points_at_the_entity_in_its_collections(frm, to, expected):
    out = _infer(_typed("n1", ["Person", "Order"]), _typed("n2", ["Person", "City"]), _edge("e", _typed_ends(frm, to)))
    assert _ends(out) == {"KNOWS": expected, "LIKES": expected}


def test_an_endpoint_type_names_the_exact_label_of_its_collection():
    edge = _edge("e", _typed_ends(["nodes"], ["nodes"], "fin_metric", "fin-metric"))
    out = _infer(_typed("nodes", ["fin_metric", "fin-metric"]), edge)
    assert set(_ends(out).values()) == {("FinMetric_VIA_NODES", "FinMetric")}


def test_a_type_only_one_entity_has_needs_no_collections():
    out = _infer(_typed("n1", ["Person", "Order"]), _edge("e", _typed_ends(["elsewhere"], [], "Person", "Order")))
    assert set(_ends(out).values()) == {("Person", "Order")}


def test_a_subtype_proposal_names_the_qualified_parent():
    extra = {"label_cooccurrence": {"type": {"Person": {"Premium": 1}}}}
    out = _infer(_typed("n1", ["Person", "Order"]), _typed("n2", ["Person", "City"], **extra))
    (proposal,) = out["conceptualSchema"]["subClassOfProposals"]
    assert (proposal["subClass"], proposal["superClass"]) == ("Premium", "Person_VIA_N2")


def test_a_label_resolves_to_one_entity():
    """``Person_VIA_N2`` must not answer to ``Person``, nor two entities to ``FIN_METRIC``."""
    out = _infer(_typed("n2", ["Person", "FIN_METRIC"]), _typed("n1", ["Person", "FIN_METRIC"]))
    entities = out["physicalMapping"]["entities"]
    expected = {"Person": None, "Person_VIA_N2": None, "FINMETRIC": ["FIN_METRIC"], "FINMETRIC_VIA_N2": None}
    assert {n: m.get("aliases") for n, m in entities.items()} == expected
    # The pass every analysis runs afterwards adds nothing back.
    assert add_label_aliases(entities) == 0
    assert {n: m.get("aliases") for n, m in entities.items()} == expected


def test_a_label_the_model_gave_as_an_alias_is_not_added_to_another_entity():
    label = {"style": "LABEL", "typeField": "type", "typeValue": "person"}
    entities = {
        "Human": {**label, "collectionName": "n1"},
        "Contact": {**label, "collectionName": "n2", "aliases": ["person"]},
    }
    assert add_label_aliases(entities) == 0
    assert "aliases" not in entities["Human"]


def test_each_entity_matches_its_own_documents():
    out = _infer(_typed("n1", ["Person", "Order"]), _typed("n2", ["Person", "City"]))
    pm = PhysicalMapping.from_json(out["physicalMapping"])
    match = pm.aql_entity_match(variable="n", entity_type="Person_VIA_N2")
    # The name is a mapping key; the stored type value stays the data's own.
    assert match["bind_vars"] == {"@collection": "n2", "typeField": "type", "typeValue": "Person"}
    index = build_cypher_resolution_index(out)["entities"]
    assert index["Person"]["aql"]["bindVars"]["@collection"] == "n1"


def test_entities_sharing_only_the_qualifier_are_not_a_shard_family():
    def entity(collection: str, *props: str) -> dict:
        return {"collectionName": collection, "properties": {p: {"field": p} for p in props}}

    entities = {
        "Person": entity("n1", "a"),
        "Order": entity("n1", "b"),
        "Person_VIA_N2_NODES": entity("n2_nodes", "x", "y"),
        "Order_VIA_N2_NODES": entity("n2_nodes", "x", "y"),
    }
    assert detect_shard_families({"physicalMapping": {"entities": entities}}) == []


def test_csi_keeps_both_entities_and_owl_naming_renames_them_together():
    out = _infer(
        _typed("n1", ["Person", "Order"]), _typed("n2", ["Person", "City"]), _edge("e", _typed_ends(["n2"], ["n1"]))
    )
    csi = to_csi(out, publisher_uri="https://example.org/pub")
    assert validate_csi(csi) == []
    names = sorted(e["name"] for e in csi["conceptualModel"]["entities"])
    assert names == ["City", "Order", "Person", "PersonViaN2"]
    assert sorted(csi["arangoPhysicalMapping"]["entities"]) == names
    assert {(r["fromEntity"], r["toEntity"]) for r in csi["conceptualModel"]["relationships"]} == {
        ("PersonViaN2", "Person")
    }
    back = from_csi(csi)["physicalMapping"]["entities"]
    assert back["PersonViaN2"]["collectionName"] == "n2"


def test_without_a_clash_the_output_is_unchanged():
    out = _infer(_typed("nodes", ["Person", "FIN_METRIC"]), _plain("cities", "City"))
    assert list(_entities(out)) == ["FINMETRIC", "Person", "City"]
    assert out["physicalMapping"]["entities"]["FINMETRIC"]["aliases"] == ["FIN_METRIC"]
