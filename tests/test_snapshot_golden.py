import json
import re
from datetime import datetime
from pathlib import Path

from schema_analyzer.field_types import DATE_PATTERN, DATETIME_PATTERN, KINDS
from schema_analyzer.list_values import classify_list
from schema_analyzer.snapshot import snapshot_physical_schema


class FakeCollection:
    def __init__(self, *, col_type: int, count: int, indexes: list[dict], properties: dict):
        self._type = col_type
        self._count = count
        self._indexes = indexes
        self._props = properties

    def properties(self):
        return dict(self._props)

    def count(self):
        return self._count

    def indexes(self):
        return list(self._indexes)


class FakeGraph:
    def __init__(self, name: str, props: dict):
        self._name = name
        self._props = props

    def properties(self):
        return dict(self._props)


def _primary(value):
    """``_PRIMARY``: a label array groups by its first label (issue #28)."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _kind_of(x) -> str:
    """``snapshot._KIND_OF`` in Python (``IS_DATESTRING`` approximated by ``fromisoformat``)."""
    if x is None:
        return "null"
    if isinstance(x, bool):
        return "boolean"
    if isinstance(x, (int, float)):
        return "integer" if float(x).is_integer() else "decimal"
    if isinstance(x, str):
        for kind, pattern in (("date", DATE_PATTERN), ("datetime", DATETIME_PATTERN)):
            if re.match(pattern, x):
                try:
                    datetime.fromisoformat(x.replace("Z", "+00:00"))
                except ValueError:
                    return "string"
                return kind
        return "string"
    return "array" if isinstance(x, list) else "object"


def _count_attributes_like_aql(docs: list[dict], field: str | None, elems: int = 50) -> list[dict]:
    """What ``snapshot._COUNT_ATTRIBUTES`` returns for *docs* (rows sorted as COLLECT sorts)."""
    agg: dict[tuple, dict] = {}
    for d in docs:
        t = _primary(d.get(field)) if field else None
        for k in [*d.keys(), None]:
            v = None if k is None else d[k]
            row = agg.setdefault(
                (t, k), {"tv": t, "name": k, "n": 0, "lists": 0, "nested": 0, "kinds": dict.fromkeys(KINDS)}
            )
            row["n"] += 1
            if isinstance(v, list):
                row["lists"] += 1
                if any(isinstance(x, (dict, list)) for x in v):
                    row["nested"] += 1
            values = [] if k is None else (v[:elems] if isinstance(v, list) else [v])
            for x in values:
                kind = _kind_of(x)
                row["kinds"][kind] = (row["kinds"][kind] or 0) + 1
    return sorted(agg.values(), key=lambda r: (str(r["tv"]), r["name"] is not None, str(r["name"])))


def _allowed_values_like_aql(
    docs: list[dict], field: str | None, skip: list[str], elems: int = 50, max_values: int = 20
) -> list[dict]:
    """What ``snapshot._ALLOWED_VALUES`` returns for *docs*."""
    agg: dict[tuple, dict[str, int]] = {}
    for d in docs:
        t = _primary(d.get(field)) if field else None
        for k, v in d.items():
            if k in skip:
                continue
            for x in v[:elems] if isinstance(v, list) else [v]:
                if isinstance(x, str):
                    values = agg.setdefault((t, k), {})
                    values[x] = values.get(x, 0) + 1
    return [
        {"tv": t, "name": k, "values": [{"v": v, "n": n} for v, n in sorted(values.items())]}
        for (t, k), values in sorted(agg.items(), key=lambda kv: (str(kv[0][0]), kv[0][1]))
        if len(values) <= max_values
    ]


class FakeDB:
    def __init__(
        self, *, collections: dict, graphs: list[dict], graph_props: dict[str, dict], samples: dict[str, list[dict]]
    ):
        self._collections = collections
        self._graphs = graphs
        self._graph_props = graph_props
        self._samples = samples

        class AQL:
            def __init__(self, outer):
                self._outer = outer

            def execute(self, query, bind_vars=None):
                bind_vars = bind_vars or {}
                name = bind_vars.get("@c") or bind_vars.get("@ec")
                samples = self._outer._samples.get(name) or []

                if "FOR k IN ATTRIBUTES(d) RETURN [k," in query:
                    # Type-field probe: each document's names, short strings kept.
                    max_len = bind_vars.get("maxLen", 64)
                    return iter(
                        [
                            [[k, v if isinstance(v, str) and len(v) <= max_len else None] for k, v in s.items()]
                            for s in samples[: bind_vars.get("n", 1000)]
                        ]
                    )

                if "PUSH(ATTRIBUTES(d), null)" in query:
                    field = bind_vars.get("field")
                    docs = samples
                    if "val" in bind_vars:  # one type value read on its own
                        docs = [d for d in docs if _primary(d.get(field)) == bind_vars["val"]]
                    docs = docs[: bind_vars.get("lim", 10000)]
                    return iter(_count_attributes_like_aql(docs, field, bind_vars.get("elems", 50)))

                if "INTO g = {v: val, n}" in query:
                    field = bind_vars.get("field")
                    docs = samples
                    if "val" in bind_vars:
                        docs = [d for d in docs if _primary(d.get(field)) == bind_vars["val"]]
                    docs = docs[: bind_vars.get("lim", 10000)]
                    return iter(
                        _allowed_values_like_aql(
                            docs, field, bind_vars["skip"], bind_vars.get("elems", 50), bind_vars["maxValues"]
                        )
                    )

                if "COLLECT val = " in query and "WITH COUNT INTO cnt" in query:
                    field = bind_vars.get("field", "")
                    agg: dict[str, dict] = {}
                    for s in samples:
                        val = s.get(field)
                        if isinstance(val, list):  # primary label of a label array (issue #28)
                            val = val[0] if val else None
                        if val is None:
                            continue
                        k = str(val)
                        if k not in agg:
                            agg[k] = {"value": val, "count": 0}
                        agg[k]["count"] += 1
                    items = sorted(agg.values(), key=lambda x: (-x["count"], str(x["value"])))
                    top = bind_vars.get("top", 20)
                    overflow_len = bind_vars.get("overflowLen", 50)
                    return iter(
                        [
                            {
                                "distinct": len(items),
                                "present": sum(i["count"] for i in items),
                                "top": items[:top],
                                "overflow": items[top : top + overflow_len],
                            }
                        ]
                    )

                if "LET a = ATTRIBUTES(d)" in query:
                    # One row per sampled document: its attribute names, and which
                    # of them hold a list (of scalars only, or not).
                    field = bind_vars.get("field")
                    val = bind_vars.get("val")
                    result = []
                    for s in samples:
                        if field and val is not None and s.get(field) != val:
                            continue
                        lists = [
                            {"name": k, "scalars": classify_list(v) == "scalars"}
                            for k, v in s.items()
                            if isinstance(v, list)
                        ]
                        result.append({"fields": list(s.keys()), "lists": lists})
                    return iter(result[: bind_vars.get("lim", 10)])

                if "PARSE_IDENTIFIER" in query:
                    seen: set[tuple[str, str]] = set()
                    result = []
                    for s in samples:
                        fr = str(s.get("_from", ""))
                        to = str(s.get("_to", ""))
                        if "/" in fr and "/" in to:
                            pair = (fr.split("/")[0], to.split("/")[0])
                            if pair not in seen:
                                seen.add(pair)
                                result.append({"fromCollection": pair[0], "toCollection": pair[1]})
                    return iter(result)

                if "DOCUMENT(e._from)" in query:
                    return iter([])

                limit = bind_vars.get("limit", 0)
                return iter(samples[:limit])

        self.aql = AQL(self)

    def collections(self):
        return dict(self._collections)

    def graphs(self):
        return list(self._graphs)

    def graph(self, name: str):
        return FakeGraph(name, self._graph_props[name])


def _load_fixture(name: str) -> dict:
    p = Path(__file__).parent / "fixtures" / name
    return json.loads(p.read_text("utf-8"))


def test_snapshot_matches_graphrag_fixture():
    fx = _load_fixture("graphrag_snapshot.json")

    collections = {
        # Intentionally out-of-order insertion to validate deterministic sorting.
        "mentions": FakeCollection(
            col_type=3, count=3_000_000, indexes=fx["collections"][3]["indexes"], properties={"type": 3}
        ),
        "entities": FakeCollection(
            col_type=2, count=500_000, indexes=fx["collections"][2]["indexes"], properties={"type": 2}
        ),
        "documents": FakeCollection(
            col_type=2, count=10_000, indexes=fx["collections"][1]["indexes"], properties={"type": 2}
        ),
        "chunks": FakeCollection(
            col_type=2, count=120_000, indexes=fx["collections"][0]["indexes"], properties={"type": 2}
        ),
        "_system": FakeCollection(col_type=2, count=0, indexes=[], properties={"type": 2}),
    }

    graph_props = {
        "graphrag": {
            "name": "graphrag",
            "edgeDefinitions": [{"collection": "mentions", "from": ["chunks"], "to": ["entities"]}],
            "orphanCollections": ["documents"],
        }
    }

    samples = {
        "entities": [{"type": "Person", "labels": ["Entity"], "kind": "person"}],
        "chunks": [{"type": "chunk"}],
        "mentions": [{"relation": "mentions", "relType": "MENTIONS"}],
    }

    db = FakeDB(collections=collections, graphs=fx["graphs"], graph_props=graph_props, samples=samples)
    snap = snapshot_physical_schema(db, sample_limit_per_collection=1, include_samples_in_snapshot=False)
    assert snap == fx


def test_snapshot_matches_high_cardinality_fixture():
    fx = _load_fixture("high_cardinality_snapshot.json")

    collections = {
        "relationships": FakeCollection(
            col_type=3, count=250_000_000, indexes=fx["collections"][1]["indexes"], properties={"type": 3}
        ),
        "entities": FakeCollection(
            col_type=2, count=20_000_000, indexes=fx["collections"][0]["indexes"], properties={"type": 2}
        ),
    }

    graph_props = {
        "hybrid": {
            "name": "hybrid",
            "edgeDefinitions": [{"collection": "relationships", "from": ["entities"], "to": ["entities"]}],
            "orphanCollections": [],
        }
    }

    samples = {
        "entities": [{"type": "Account", "entityType": "account", "kind": "account"}],
        "relationships": [{"relation": "owns", "relType": "OWNS", "type": "edge"}],
    }

    db = FakeDB(collections=collections, graphs=fx["graphs"], graph_props=graph_props, samples=samples)
    snap = snapshot_physical_schema(db, sample_limit_per_collection=1, include_samples_in_snapshot=False)
    assert snap == fx


def _counting_db() -> tuple[FakeDB, list[str]]:
    """A two-collection :class:`FakeDB` whose AQL queries are recorded."""
    db = FakeDB(
        collections={
            "people": FakeCollection(col_type=2, count=2, indexes=[], properties={"type": 2}),
            "knows": FakeCollection(col_type=3, count=1, indexes=[], properties={"type": 3}),
        },
        graphs=[],
        graph_props={},
        samples={
            "people": [{"_key": "a", "name": "Ann"}, {"_key": "b", "name": "Bo"}],
            "knows": [{"_key": "1", "_from": "people/a", "_to": "people/b"}],
        },
    )
    queries: list[str] = []
    execute = db.aql.execute

    def recording_execute(query, bind_vars=None):
        queries.append(query)
        return execute(query, bind_vars)

    db.aql.execute = recording_execute
    return db, queries


def test_full_sampling_skipped_when_samples_are_not_kept():
    # The phase-5 sample is read only to be stored on the snapshot; without
    # include_samples_in_snapshot it was queried per collection and thrown away.
    db, queries = _counting_db()
    snap = snapshot_physical_schema(db, sample_limit_per_collection=5, include_samples_in_snapshot=False)
    assert not [q for q in queries if "LIMIT @limit RETURN d" in q]
    for col in snap["collections"]:
        assert not {"sample_documents", "sample_edges", "sample_error"} & col.keys()


def test_full_sampling_runs_once_per_collection_when_samples_are_kept():
    db, queries = _counting_db()
    snap = snapshot_physical_schema(db, sample_limit_per_collection=5, include_samples_in_snapshot=True)
    assert len([q for q in queries if "LIMIT @limit RETURN d" in q]) == 2
    by_name = {c["name"]: c for c in snap["collections"]}
    assert [d["_key"] for d in by_name["people"]["sample_documents"]] == ["a", "b"]
    assert [d["_key"] for d in by_name["knows"]["sample_edges"]] == ["1"]
