"""A type field that holds a list of labels is matched by its first label (PRD §3.3).

``typeField == typeValue`` never holds for a list, so such an entity or relationship
used to match nothing and be counted as 0 while ``statistics.status`` said ``ok``.
"""

import copy

import pytest

import schema_analyzer.analyzer as analyzer_mod
import schema_analyzer.snapshot as snapshot_mod
from schema_analyzer.analyzer import AgenticSchemaAnalyzer
from schema_analyzer.baseline import infer_baseline_from_snapshot, mark_list_type_fields
from schema_analyzer.exports import build_cypher_resolution_index
from schema_analyzer.mapping import PhysicalMapping, holds_label_list
from schema_analyzer.owl_export import export_conceptual_model_as_owl_turtle
from schema_analyzer.redaction import RedactionOptions, build_field_name_map, redact_snapshot_for_egress
from schema_analyzer.snapshot import _holds_lists, snapshot_physical_schema
from schema_analyzer.statistics import compute_statistics

from .test_label_aliases_llm import _Provider
from .test_nested_fields import NestedFakeDB


def _snapshot(**nodes_extra):
    def entry(name, kind, field, values):
        return {
            "name": name,
            "type": kind,
            "count": 50,
            "indexes": [],
            "candidate_type_fields": [field],
            "sample_field_value_counts": {field: [{"value": v, "count": 25} for v in values]},
            "sample_field_distinct_counts": {field: len(values)},
            "observed_fields": {"fields": ["name"]},
        }

    nodes = {**entry("nodes", "document", "labels", ["Device", "Port"]), **nodes_extra}
    return {"collections": [nodes, entry("edges", "edge", "type", ["HAS_PORT", "LINKS_TO"])], "graphs": []}


def _entities(snapshot, **kw):
    return infer_baseline_from_snapshot(snapshot, **kw)["physicalMapping"]["entities"]


def test_a_scalar_type_field_is_mapped_and_matched_as_before():
    pm = infer_baseline_from_snapshot(_snapshot())["physicalMapping"]
    assert not any("labelsField" in m for m in [*pm["entities"].values(), *pm["relationships"].values()])
    mapping = PhysicalMapping.from_json(pm)
    # Plain equality, so an index on the type field can serve it.
    assert mapping.aql_entity_match(variable="d", entity_type="Device")["query"] == (
        "FOR d IN @@collection FILTER d[@typeField] == @typeValue"
    )
    edge = mapping.aql_relationship_traversal(from_variable="a", rel_type="HAS_PORT", to_variable="b")
    assert "  FILTER e[@typeField] == @typeValue\n" in edge["query"]


def test_a_list_type_field_marks_every_entity_of_its_collection_only():
    snap = _snapshot(list_type_fields=["labels"])
    pm = infer_baseline_from_snapshot(snap)["physicalMapping"]
    assert {n: (m["style"], m["labelsField"]) for n, m in pm["entities"].items()} == {
        "Device": ("LABEL", "labels"),
        "Port": ("LABEL", "labels"),
    }
    assert not any("labelsField" in m for m in pm["relationships"].values())
    q = PhysicalMapping.from_json(pm).aql_entity_match(variable="d", entity_type="Device")
    assert q["query"] == (
        "FOR d IN @@collection FILTER (IS_ARRAY(d[@typeField]) ? FIRST(d[@typeField]) : d[@typeField]) == @typeValue"
    )
    assert q["bind_vars"] == {"@collection": "nodes", "typeField": "labels", "typeValue": "Device"}


def test_a_list_on_edges_marks_the_relationships():
    snap = _snapshot()
    snap["collections"][1]["list_type_fields"] = ["type"]
    pm = infer_baseline_from_snapshot(snap)["physicalMapping"]
    assert {m["labelsField"] for m in pm["relationships"].values()} == {"type"}
    assert not any("labelsField" in m for m in pm["entities"].values())
    q = PhysicalMapping.from_json(pm).aql_relationship_traversal(
        from_variable="a", rel_type="HAS_PORT", to_variable="b"
    )
    assert "FILTER (IS_ARRAY(e[@typeField]) ? FIRST(e[@typeField]) : e[@typeField]) == @typeValue" in q["query"]


def test_a_snapshot_made_before_the_key_still_shows_lists_by_cooccurrence():
    snap = _snapshot(label_cooccurrence={"labels": {"Device": {"Managed": 3}}})
    assert {m["labelsField"] for m in _entities(snap).values()} == {"labels"}


def test_labels_strategy_keeps_its_own_shape_and_marks_what_stays_label():
    both = _snapshot(list_type_fields=["labels"], label_cooccurrence={"labels": {"Device": {"Managed": 3}}})
    assert {m["style"] for m in _entities(both, multi_label=True).values()} == {"LABELS"}
    single = _entities(_snapshot(list_type_fields=["labels"]), multi_label=True)
    assert {(m["style"], m["labelsField"]) for m in single.values()} == {("LABEL", "labels")}


def test_a_models_mapping_is_marked_by_the_field_it_chose():
    snap = _snapshot(list_type_fields=["labels"])
    pm = {
        "entities": {
            "Gear": {"style": "LABEL", "collectionName": "nodes", "typeField": "labels", "typeValue": "Device"},
            "Kind": {"style": "LABEL", "collectionName": "nodes", "typeField": "kind", "typeValue": "x"},
            "Other": {"style": "LABEL", "collectionName": "other", "typeField": "labels", "typeValue": "y"},
            "Whole": {"style": "COLLECTION", "collectionName": "nodes"},
        },
        "relationships": {},
    }
    mark_list_type_fields(pm, snap)
    assert {n for n, m in pm["entities"].items() if "labelsField" in m} == {"Gear"}
    before = copy.deepcopy(pm)
    mark_list_type_fields(pm, snap)  # the baseline marks, then the shared pass does
    assert pm == before


@pytest.mark.parametrize("pm", [None, [], {}, {"entities": None}])
def test_marking_tolerates_a_missing_mapping(pm):
    mark_list_type_fields(pm, _snapshot(list_type_fields=["labels"]))


def test_a_separate_labels_field_leaves_the_type_test_alone():
    # arango-query-core's other use: a scalar type field with the extra labels beside it.
    spec = {"style": "LABEL", "collectionName": "v", "typeField": "type", "typeValue": "A", "labelsField": "labels"}
    assert not holds_label_list(spec)
    assert not holds_label_list({"style": "LABELS", "labelsField": "labels"})
    pm = PhysicalMapping.from_json({"entities": {"A": spec}, "relationships": {}})
    assert "IS_ARRAY" not in pm.aql_entity_match(variable="d", entity_type="A")["query"]


def test_class_extent_reads_a_marked_collection_by_first_label():
    def realization(value, **extra):
        return {"style": "LABEL", "collectionName": "nodes", "typeField": "labels", "typeValue": value, **extra}

    pm = PhysicalMapping.from_json({"entities": {}, "relationships": {}})
    marked = [realization("Device", labelsField="labels"), realization("Port", labelsField="labels")]
    q = pm.aql_class_extent(variable="x", realizations=marked)["query"]
    assert "FILTER (IS_ARRAY(d[@typeField0]) ? FIRST(d[@typeField0]) : d[@typeField0]) IN @typeValues0" in q
    plain = pm.aql_class_extent(variable="x", realizations=[realization("Device")])["query"]
    assert "FILTER d[@typeField0] IN @typeValues0" in plain


def test_the_marker_reaches_the_cypher_and_owl_exports():
    snap = _snapshot(list_type_fields=["labels"])
    snap["collections"][1]["list_type_fields"] = ["type"]
    analysis = {**infer_baseline_from_snapshot(snap), "metadata": {}}
    index = build_cypher_resolution_index(analysis)
    assert index["entities"]["Device"]["labelsField"] == "labels"
    assert index["relationships"]["HAS_PORT"]["labelsField"] == "type"
    ttl = export_conceptual_model_as_owl_turtle(analysis)
    assert 'phys:labelsField "labels"' in ttl and 'phys:labelsField "type"' in ttl


def test_field_name_masking_covers_the_new_snapshot_key():
    snap = _snapshot(list_type_fields=["secret_labels"])
    names = build_field_name_map(snap["collections"])
    out = redact_snapshot_for_egress(snap, RedactionOptions(mask_field_names=True), field_name_map=names)
    assert out["collections"][0]["list_type_fields"] == [names["secret_labels"]]
    assert "secret_labels" not in str(out)


class _DB:
    def __init__(self, answer):
        self.answer, self.queries, self.aql = answer, [], self

    def execute(self, query, bind_vars=None, **_):
        self.queries.append(query)
        if isinstance(self.answer, Exception):
            raise self.answer
        return iter(self.answer)


@pytest.mark.parametrize(("answer", "expected"), [([True], True), ([], False), (RuntimeError("boom"), False)])
def test_holds_lists_reads_the_whole_collection(answer, expected):
    db = _DB(answer)
    assert _holds_lists(db, "nodes", "labels") is expected
    assert db.queries == ["FOR d IN @@c FILTER IS_ARRAY(d[@field]) LIMIT 1 RETURN true"]


@pytest.mark.parametrize("marked", [True, False])
def test_statistics_count_edges_the_way_they_are_matched(marked):
    rel = {"style": "GENERIC_WITH_TYPE", "edgeCollectionName": "edges", "typeField": "type", "typeValue": "HAS_PORT"}
    if marked:
        rel["labelsField"] = "type"
    db = _DB([7])
    snap = {"collections": [{"name": "edges", "type": "edge"}]}
    compute_statistics(db, snap, {"entities": {}, "relationships": {"HAS_PORT": rel}})
    assert any("IS_ARRAY(d[@field])" in q for q in db.queries) is marked


class _ListDB(NestedFakeDB):
    """Answers the whole-collection list check from its documents."""

    def __init__(self, samples):
        super().__init__(samples)
        inner = self.aql

        class AQL:
            def execute(_self, query, bind_vars=None):
                if "FILTER IS_ARRAY(d[@field]) LIMIT 1" in query:
                    docs = samples.get(bind_vars["@c"], [])
                    return iter([True] if any(isinstance(d.get(bind_vars["field"]), list) for d in docs) else [])
                return inner.execute(query, bind_vars)

        self.aql = AQL()


def _nodes(wrap):
    return [{"_key": str(i), "labels": wrap("Device" if i < 6 else "Port"), "name": f"n{i}"} for i in range(10)]


def test_the_snapshot_names_list_type_fields_only_when_there_are_some():
    (lists,) = snapshot_physical_schema(_ListDB({"nodes": _nodes(lambda v: [v])}))["collections"]
    assert lists["list_type_fields"] == ["labels"]
    (text,) = snapshot_physical_schema(_ListDB({"nodes": _nodes(lambda v: v)}))["collections"]
    assert "list_type_fields" not in text  # so its fingerprint does not move


def test_a_model_written_mapping_is_marked_through_the_analyzer(monkeypatch):
    spec = {"style": "LABEL", "collectionName": "nodes", "typeField": "labels"}
    entities = {"Gear": {**spec, "typeValue": "Device"}, "Port": {**spec, "typeValue": "Port"}}
    monkeypatch.setattr(analyzer_mod, "create_provider", lambda name, *, api_key: _Provider(entities))
    result = AgenticSchemaAnalyzer(llm_provider="openai", api_key="k", model="m").analyze_physical_schema(
        _ListDB({"nodes": _nodes(lambda v: [v])}), use_cache=False
    )
    assert result.metadata.used_baseline is False
    assert {n: m.get("labelsField") for n, m in result.physical_mapping["entities"].items()} == {
        "Gear": "labels",
        "Port": "labels",
    }


@pytest.mark.parametrize(
    ("attributes", "doc_types"),
    [
        (["_from", "_to", "type", "_fromType", "_toType"], {}),
        (["_from", "_to", "type"], {"nodes": ("labels", {"Device"})}),
        (["_from", "_to", "type"], {}),
    ],
    ids=["endpoint-fields", "document-lookup", "collections"],
)
def test_endpoints_are_grouped_by_the_first_label_of_an_edge(monkeypatch, attributes, doc_types):
    grouped = []

    def fake(db, query, bind_vars=None, **_):
        if "COLLECT relType" in query:
            grouped.append(query)
            return iter([{"relType": "HAS_PORT", "fromType": "A", "toType": "B", "fromCol": "a", "toCol": "b"}])
        return iter([attributes])

    monkeypatch.setattr(snapshot_mod, "aql_execute", fake)
    both = {"from_collections": ["nodes"], "to_collections": ["nodes"]}
    snapshot_mod._detect_edge_endpoints(
        object(), "edges", rel_type_field="type", doc_type_info=doc_types, collections=both
    )
    (query,) = grouped
    assert "COLLECT relType = (IS_ARRAY(e[@relField]) ? FIRST(e[@relField]) : e[@relField])" in query
