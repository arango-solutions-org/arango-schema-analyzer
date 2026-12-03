"""Source-owner consent declarations (contextual-data-fabric ADR-0008, issue #70).

A data-source owner lists the collections and attributes that are not offered to
the fabric (or, in ``allow`` mode, the only ones that are). ADR-0008 D1 defines the
document; this package publishes its JSON Schema, ``consent/v1/consent_v1.schema.json``.
This library is the canonical publisher: contextual-data-fabric and r2g-arango keep
byte-identical copies pinned to a release, and ``docs/consent/v1/`` carries the same
schema plus the shared policy vectors they run.

For an ArangoDB source, ``tables`` lists collections (document and edge alike) and
``columns`` lists attributes under their collection, with a dotted path for a nested
attribute (``"columns": {"accounts": ["tax_id", "address.street"]}``).
"""

from __future__ import annotations

import json
from typing import Any, cast


def load_consent_schema_v1() -> dict[str, Any]:
    """Load the bundled consent declaration v1 JSON Schema."""
    from importlib.resources import files

    p = files("schema_analyzer.consent.v1").joinpath("consent_v1.schema.json")
    return cast("dict[str, Any]", json.loads(p.read_text(encoding="utf-8")))
