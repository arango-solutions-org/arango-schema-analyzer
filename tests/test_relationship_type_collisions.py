"""Edge collections yielding one relationship type keep a relationship each (issue #53).

The physical mapping is keyed by relationship type, so the second edge collection to
produce a type used to overwrite the first: its mapping was lost, the conceptual model kept
both rows, and the document still validated. The first edge collection by name now keeps
the plain type and the others are qualified ``<type>_VIA_<COLLECTION>``, as foreign keys
are, in the conceptual model and the mapping alike.
"""

from __future__ import annotations

import copy
import itertools

import pytest

from schema_analyzer.baseline import infer_baseline_from_snapshot
from schema_analyzer.csi import from_csi, to_csi, validate_csi
from schema_analyzer.errors import SchemaAnalyzerError
from schema_analyzer.fk_inference import _relationship_type
from schema_analyzer.mapping import PhysicalMapping
from schema_analyzer.statistics import compute_statistics


def _doc(name: str, entity: str) -> dict:
    return {
        "name": name,
        "type": "document",
        "inferred_entity_type": entity,
        "count": 5,
        "observed_fields": {"fields": ["id"]},
    }


def _generic(name: str, values: list[str], frm: str, to: str) -> dict:
    return {
        "name": name,
        "type": "edge",
        "count": 3,
        "candidate_type_fields": ["type"],
        "sample_field_value_counts": {"type": [{"value": v, "count": 3} for v in values]},
        "edge_endpoints": {"from_collections": [frm], "to_collections": [to]},
        "observed_fields": {"by_type": {v: [] for v in values}},
    }


def _dedicated(name: str, rel_type: str, frm: str, to: str) -> dict:
    return {
        "name": name,
        "type": "edge",
        "count": 3,
        "inferred_relationship_type": rel_type,
        "edge_endpoints": {"from_collections": [frm], "to_collections": [to]},
        "observed_fields": {"fields": []},
    }


_NODES = [_doc("a", "A"), _doc("b", "B"), _doc("c", "C")]


def _infer(edges: list[dict], **kwargs) -> dict:
    return infer_baseline_from_snapshot(
        {"version": 1, "collections": copy.deepcopy(_NODES + edges), "graphs": []}, **kwargs
    )


def _relationships(out: dict) -> dict[str, tuple]:
    """type → (from, to, style, edge collection, type value), checking the two layers agree."""
    rels = out["conceptualSchema"]["relationships"]
    mapped = out["physicalMapping"]["relationships"]
    assert sorted(r["type"] for r in rels) == sorted(mapped), "conceptual types and mapping keys differ"
    return {
        r["type"]: (
            r["fromEntity"],
            r["toEntity"],
            mapped[r["type"]]["style"],
            mapped[r["type"]]["edgeCollectionName"],
            mapped[r["type"]].get("typeValue"),
        )
        for r in rels
    }


def test_two_generic_edge_collections_sharing_a_type_keep_both():
    out = _infer([_generic("e1", ["linksTo", "x"], "a", "b"), _generic("e2", ["linksTo", "y"], "a", "c")])
    assert _relationships(out) == {
        "linksTo": ("A", "B", "GENERIC_WITH_TYPE", "e1", "linksTo"),
        "linksTo_VIA_E2": ("A", "C", "GENERIC_WITH_TYPE", "e2", "linksTo"),
        "x": ("A", "B", "GENERIC_WITH_TYPE", "e1", "x"),
        "y": ("A", "C", "GENERIC_WITH_TYPE", "e2", "y"),
    }


def test_a_dedicated_and_a_generic_edge_collection_sharing_a_type_keep_both():
    out = _infer([_dedicated("links", "linksTo", "a", "b"), _generic("e1", ["linksTo"], "a", "c")])
    assert _relationships(out) == {
        "linksTo": ("A", "C", "GENERIC_WITH_TYPE", "e1", "linksTo"),  # "e1" < "links"
        "linksTo_VIA_LINKS": ("A", "B", "DEDICATED_COLLECTION", "links", None),
    }


def test_two_dedicated_edge_collections_inferring_one_type_keep_both():
    out = _infer([_dedicated("knows_b", "KNOWS", "a", "b"), _dedicated("knows_c", "KNOWS", "a", "c")])
    assert _relationships(out) == {
        "KNOWS": ("A", "B", "DEDICATED_COLLECTION", "knows_b", None),
        "KNOWS_VIA_KNOWS_C": ("A", "C", "DEDICATED_COLLECTION", "knows_c", None),
    }


def test_a_qualified_name_never_takes_a_type_the_data_already_uses():
    # e2's linksTo would be qualified to linksTo_VIA_E2, which e3 already uses as a plain type.
    out = _infer(
        [
            _generic("e1", ["linksTo"], "a", "b"),
            _generic("e2", ["linksTo"], "a", "c"),
            _generic("e3", ["linksTo_VIA_E2"], "b", "c"),
        ]
    )
    assert _relationships(out) == {
        "linksTo": ("A", "B", "GENERIC_WITH_TYPE", "e1", "linksTo"),
        "linksTo_VIA_E2_2": ("A", "C", "GENERIC_WITH_TYPE", "e2", "linksTo"),
        "linksTo_VIA_E2": ("B", "C", "GENERIC_WITH_TYPE", "e3", "linksTo_VIA_E2"),
    }


def test_names_do_not_depend_on_the_order_collections_are_listed_in():
    edges = [
        _generic("e1", ["linksTo", "x"], "a", "b"),
        _generic("e2", ["linksTo", "y"], "a", "c"),
        _dedicated("links", "linksTo", "b", "c"),
    ]
    results = {tuple(sorted(_relationships(_infer(list(p))).items())) for p in itertools.permutations(edges)}
    assert len(results) == 1


def test_without_a_collision_the_output_is_unchanged():
    out = _infer([_generic("e1", ["linksTo", "x"], "a", "b"), _dedicated("knows", "KNOWS", "a", "c")])
    assert [r["type"] for r in out["conceptualSchema"]["relationships"]] == ["linksTo", "x", "KNOWS"]
    assert list(out["physicalMapping"]["relationships"]) == ["linksTo", "x", "KNOWS"]


def test_foreign_key_relationship_names_are_unchanged():
    assert _relationship_type("Artist", ["artist_id"], set()) == "HAS_ARTIST"
    assert _relationship_type("Artist", ["artist_id"], {"HAS_ARTIST"}) == "HAS_ARTIST_VIA_ARTIST_ID"
    taken = {"HAS_ARTIST", "HAS_ARTIST_VIA_ARTIST_ID", "HAS_ARTIST_VIA_ARTIST_ID_2"}
    assert _relationship_type("Artist", ["artist_id"], taken) == "HAS_ARTIST_VIA_ARTIST_ID_3"


def _colliding() -> dict:
    return _infer([_generic("e1", ["linksTo"], "a", "b"), _generic("e2", ["linksTo"], "a", "c")])


def test_each_qualified_relationship_traverses_its_own_edges():
    pm = PhysicalMapping(relationships=_colliding()["physicalMapping"]["relationships"])
    plain = pm.aql_relationship_traversal(from_variable="a", rel_type="linksTo", to_variable="b")
    qualified = pm.aql_relationship_traversal(from_variable="a", rel_type="linksTo_VIA_E2", to_variable="b")
    assert plain["bind_vars"] == {"@edgeCollection": "e1", "typeField": "type", "typeValue": "linksTo"}
    # The qualified name is a mapping key; the stored type value stays the data's own.
    assert qualified["bind_vars"] == {"@edgeCollection": "e2", "typeField": "type", "typeValue": "linksTo"}


class _CountingDB:
    """Answers the edge and collection counts :func:`compute_statistics` asks for."""

    def __init__(self, totals: dict[str, int], filtered: dict[tuple[str, str, str], int]):
        outer = self

        class _AQL:
            def execute(self, query, bind_vars=None):
                bv = bind_vars or {}
                if "LENGTH(@@c)" in query:
                    return iter([outer.totals[bv["@c"]]])
                return iter([outer.filtered[(bv["@c"], bv["field"], bv["val"])]])

        self.totals, self.filtered, self.aql = totals, filtered, _AQL()


def test_statistics_count_each_qualified_relationship_on_its_own_edges():
    out = _colliding()
    db = _CountingDB(
        {"a": 10, "b": 5, "c": 2, "e1": 7, "e2": 9}, {("e1", "type", "linksTo"): 7, ("e2", "type", "linksTo"): 9}
    )
    snapshot = {"collections": [{"name": n, "type": "document"} for n in "abc"]}
    stats = compute_statistics(db, snapshot, out["physicalMapping"], out["conceptualSchema"])  # type: ignore[arg-type]
    assert stats is not None
    assert stats["relationships"]["linksTo"]["edge_count"] == 7
    assert stats["relationships"]["linksTo"]["target_count"] == 5  # B
    assert stats["relationships"]["linksTo_VIA_E2"]["edge_count"] == 9
    assert stats["relationships"]["linksTo_VIA_E2"]["target_count"] == 2  # C


def test_csi_keeps_both_relationships_and_owl_naming_renames_them_together():
    csi = to_csi(_colliding(), publisher_uri="https://example.org/pub")
    assert validate_csi(csi) == []
    types = sorted(r["type"] for r in csi["conceptualModel"]["relationships"])
    assert types == ["linksTo", "linksToViaE2"]
    assert sorted(csi["arangoPhysicalMapping"]["relationships"]) == types
    ids = {k: v["id"] for k, v in csi["arangoPhysicalMapping"]["relationships"].items()}
    assert ids == {
        "linksTo": "https://example.org/pub/mapping/relationship/linksTo",
        "linksToViaE2": "https://example.org/pub/mapping/relationship/linksToViaE2",
    }
    back = from_csi(csi)["physicalMapping"]["relationships"]
    assert {k: v["edgeCollectionName"] for k, v in back.items()} == {"linksTo": "e1", "linksToViaE2": "e2"}


# ── CSI lift and restore: one type, one relationship ────────────────


def _with_foreign_key(rels: list[dict]) -> dict:
    return {
        "conceptualSchema": {"entities": [{"name": "Chunk"}, {"name": "Document"}], "relationships": rels},
        "physicalMapping": {
            "entities": {
                "Chunk": {"style": "COLLECTION", "collectionName": "chunks"},
                "Document": {"style": "COLLECTION", "collectionName": "documents"},
            },
            "relationships": {
                "HAS_DOCUMENT": {
                    "style": "FOREIGN_KEY",
                    "fromCollection": "chunks",
                    "fromFields": ["document_id"],
                    "toCollection": "documents",
                    "toKeyFields": ["_key"],
                }
            },
        },
        "metadata": {},
    }


def test_a_reference_is_never_lifted_onto_one_of_several_same_type_relationships():
    rel = {"type": "HAS_DOCUMENT", "fromEntity": "Chunk", "toEntity": "Document"}
    data = _with_foreign_key([rel, dict(rel, toEntity="Chunk")])
    before = copy.deepcopy(data)
    with pytest.raises(SchemaAnalyzerError) as err:
        to_csi(data, owl_naming=False)
    assert err.value.code == "INVALID_REQUEST"
    assert "HAS_DOCUMENT" in str(err.value)
    assert data == before


def test_a_single_same_type_relationship_still_carries_its_reference():
    data = _with_foreign_key([{"type": "HAS_DOCUMENT", "fromEntity": "Chunk", "toEntity": "Document"}])
    csi = to_csi(data, owl_naming=False)
    assert csi["conceptualModel"]["relationships"][0]["reference"]["fromFields"] == ["document_id"]


def test_restoring_a_reference_never_overwrites_a_mapping_of_the_same_type():
    csi = to_csi(
        _with_foreign_key([{"type": "HAS_DOCUMENT", "fromEntity": "Chunk", "toEntity": "Document"}]), owl_naming=False
    )
    csi["arangoPhysicalMapping"]["relationships"]["HAS_DOCUMENT"] = {
        "style": "DEDICATED_COLLECTION",
        "edgeCollectionName": "has_doc",
    }
    before = copy.deepcopy(csi)
    with pytest.raises(ValueError, match="HAS_DOCUMENT"):
        from_csi(csi)
    assert csi == before


def test_restoring_two_same_type_references_is_refused_not_collapsed():
    reference = {
        "fromCollection": "chunks",
        "fromFields": ["document_id"],
        "toCollection": "documents",
        "toKeyFields": ["_key"],
    }
    csi = to_csi(
        _with_foreign_key([{"type": "HAS_DOCUMENT", "fromEntity": "Chunk", "toEntity": "Document"}]), owl_naming=False
    )
    csi["conceptualModel"]["relationships"].append(
        {
            "type": "HAS_DOCUMENT",
            "fromEntity": "Chunk",
            "toEntity": "Chunk",
            "reference": dict(reference, fromFields=["parent_id"]),
        }
    )
    with pytest.raises(ValueError, match="HAS_DOCUMENT"):
        from_csi(csi)
