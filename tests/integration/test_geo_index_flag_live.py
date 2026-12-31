"""A geo index's ``geoJson`` flag, from a real ArangoDB to the mapping (issue #45).

The flag decides what the index finds: made without it (the default), the index is still
used for a GeoJSON attribute and returns nothing. So the mapping must say which one it is,
and the shape fingerprint must notice when only the flag changes.
"""

from __future__ import annotations

import pytest

from schema_analyzer import AgenticSchemaAnalyzer
from schema_analyzer.snapshot import fingerprint_physical_shape

from ..conftest import env

pytestmark = pytest.mark.integration

NEAR = "FOR d IN places FILTER GEO_DISTANCE([10, 50], d.loc) <= 2000 RETURN d._key"


def test_the_flag_is_reported_and_changes_the_shape_fingerprint(fresh_database):
    db = fresh_database(f"{env('ARANGO_DB', 'schema_analyzer_it')}_geo_flag")
    places = db.create_collection("places")
    places.insert_many([{"loc": {"type": "Point", "coordinates": [10 + i / 100, 50]}} for i in range(20)])
    assert len(list(db.aql.execute(NEAR))) == 3

    found, reported, shapes = [], [], []
    for flag in (False, True):
        index = places.add_index({"type": "geo", "fields": ["loc"], "geoJson": flag, "name": "g"})
        found.append(len(list(db.aql.execute(NEAR))))
        shapes.append(fingerprint_physical_shape(db))
        mapping = AgenticSchemaAnalyzer().analyze_physical_schema(db, use_cache=False).physical_mapping
        (entry,) = next(iter(mapping["entities"].values()))["indexes"]
        reported.append(entry["geoJson"])
        places.delete_index(index["id"])

    assert found == [0, 3], "why a consumer needs the flag"
    assert reported == [False, True]
    assert shapes[0] != shapes[1]
