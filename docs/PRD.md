# Product Requirements Document (PRD)

## **Project Name:** ArangoDB Schema Analyzer

**Package**: `arangodb-schema-analyzer` (PyPI)
**Import**: `schema_analyzer`
**Language**: Python ≥ 3.10
**Version**: tracked in `pyproject.toml` — see `CHANGELOG.md` for the current release

**Companion codebase:** **Arango-OntoExtract (AOE)** is developed in the **`arango-ontoextract`** repository. A typical local layout is `~/code/arango-ontoextract` alongside this repo. Cross-references in this document mean that project.

---

### **1. Executive Summary**

The **ArangoDB Schema Analyzer** is a standalone Python library that uses algorithmic heuristics and Large Language Models (LLMs) to reverse-engineer a **conceptual model** from an existing ArangoDB physical schema. It simultaneously generates a machine-readable **mapping layer** that links conceptual entities to their physical implementations. This enables language transpilers (Cypher, SPARQL, SQL) to generate correct AQL for schemas that mix Property Graph and Labeled Property Graph patterns.

The system operates as:
- A **Python library** (`AgenticSchemaAnalyzer`)
- A **non-interactive CLI tool** (`arangodb-schema-analyzer`) using stdin/stdout JSON per the v1 tool contract
- An **evaluation harness** for benchmarking analysis quality across domain packs
- An **MCP server** (`arangodb-schema-analyzer-mcp`; stdio, SSE and streamable HTTP; ships in the
  `[mcp]` extra; see §3.11) that exposes the same operations as MCP tools
  for AI agents and IDEs

**Quality and lineage (directional):** v0.1 ships **metadata confidence**, **review gating**, and **offline eval F1 scores** against domain packs. Broader **ontology-quality metrics** and **temporal provenance** for re-analysis and schema drift are specified in §3.12 and §3.13 to align with the patterns used in **Arango-OntoExtract (AOE)** (`arango-ontoextract` — multi-signal scoring, health score, extraction run records, and temporal diff).

---

### **2. Problem Statement**

ArangoDB schemas "in the wild" follow different modeling conventions:

* **Property Graph (PG):** Typed vertex/edge collections (e.g., `Users`, `Follows`) — one collection per concept.
* **Labeled Property Graph (LPG):** Generic collections with discriminator fields (e.g., a single `entities` collection with a `type` field distinguishing `User`, `Post`, etc.).
* **Hybrid:** Combinations where some concepts use dedicated collections and others share generic collections with type fields.

Without a unified map of *how* a concept is physically implemented, transpilers cannot generate correct AQL. This library produces that map.

---

### **3. Functional Requirements**

#### **3.1. Physical Schema Introspection**

The system must connect to an ArangoDB database and produce a deterministic **physical schema snapshot** containing:
- Collection metadata (name, type, count, properties, indexes)
- Named graph definitions (edge definitions, orphan collections)
- Candidate type fields detected from sample documents
- Sample field value distributions for type-field inference
- Per collection (or per type value), how many sampled documents hold each attribute (§3.4)

**Implementation**: `snapshot_physical_schema()` in `snapshot.py`.

#### **3.2. Conceptual Schema Inference**

The system must produce a **conceptual schema** with:
- **Entities**: named types with labels and properties (e.g., `User`, `Post`)
- **Relationships**: typed directed edges between entities (e.g., `FOLLOWS: User → User`)
- **Properties**: global property definitions

**Implementation**: `ConceptualSchema` dataclass in `conceptual.py`.

**Property types come from the sample (#21, #86).** A property's `type` says what its
sampled values were, never a default; a consumer that sorts, compares or joins on a
property needs to tell "observed to be an integer" from "not looked at".

- **Kinds.** The §3.4 counting pass also sorts each attribute's values into kinds:
  `null`, `boolean`, `integer` (a number with no fraction), `decimal`, `string`, `date`
  (`YYYY-MM-DD`), `datetime` (`YYYY-MM-DDThh:mm`, then seconds, fraction and zone as
  given), `array` and `object`. A date or date-time must also pass ArangoDB's
  `IS_DATESTRING`, so it is one the database's date functions read. A list contributes
  its elements (its first 50), because `type` names one element of a multi-valued
  attribute (§6.2).
- **Type.** From the non-null kinds: all `integer` → `integer` (`xsd:integer`);
  `integer` and `decimal` → `number` (`xsd:double`, which is what ArangoDB stores); all
  `boolean` → `boolean` (`xsd:boolean`); all `date` → `date` (`xsd:date`); all
  `datetime` → `datetime` (`xsd:dateTime`); any other mix of text, dates included →
  `string` (`xsd:string`); all `object` → `object` (no datatype); anything else, or no
  non-null value → `unknown` (no datatype). A number is never read as a date: epoch
  milliseconds stay `integer`, since nothing in a number says it is one.
- **Written on.** Each conceptual property with evidence carries
  `typeEvidence: {"values": n, "kinds": {...}}` (non-zero kinds only), and, when the type
  has a datatype, `datatype` with `datatypeSource: "sampled"`. The entity and
  relationship property mapping carries the same `type`, and `encoding: "iso8601"` for a
  date or date-time (arango-query-core's `PropertyInfo.encoding`). The evidence is per
  type value for a `LABEL` / `LABELS` / `GENERIC_WITH_TYPE` mapping, and whole-collection
  for a `COLLECTION` / `DEDICATED_COLLECTION` one.
- **No evidence, no claim.** The baseline writes `unknown` for a property it has no
  evidence for (a snapshot made before format 4, a value inside a nested object). On the
  LLM path the model's type stands only where there is no evidence; where there is, the
  evidence replaces it, so both paths agree.
- **Declared datatypes are kept (#86).** `to_csi(previous=…)` (tool
  `outputOptions.csiPrevious`) takes the last published CSI document. A property whose
  `datatypeSource` there is `"declared"` (set by a person or a producer that knows the
  type) keeps that `datatype` and source. When this run's sample supports a different
  datatype, the document lists it in `provenance.datatypeConflicts`
  (`owner`, `property`, `declared`, `sampled`) rather than keep or drop it silently.
  With a publisher URI the same document also carries mapping ids (#52; see "CSI
  relational mappings and mapping ids").
- **Exports.** The OWL and JSON-LD exports take `rdfs:range` from `datatype` when a
  property has one, else from `type` as before. In CSI, `datatype`, `datatypeSource` and
  `typeEvidence` are additive on conceptual properties, and `type` is already allowed on
  an entity property mapping; `encoding` travels as `x-encoding` until the CSI schema
  declares it, so a strict 1.x reader still validates the document. The snapshot format
  moves to 4.

**Implementation**: `field_types.py` (kinds → type), `snapshot.py`
(`_COUNT_ATTRIBUTES` kinds), `baseline.py` (`unknown` default), `enrichment.py`
(`_apply_field_types`, both paths), `csi/__init__.py` (`previous`, conflicts),
`owl_export.py` (range from `datatype`).

**Allowed values, observed (opt-in, #93).** A text property that holds a short list of
values, such as `status` holding only `ACTIVE`, `SUSPENDED` and `CLOSED`, can report
that list, so a query writer, an LLM or a person picks a value instead of guessing its
spelling. The list holds real data values, so it is **off unless the caller asks**:
`snapshot_physical_schema(allowed_value_limit=…)`,
`analyze_physical_schema(allowed_value_limit=…)` (sync and async), and
`analysisOptions.allowedValueLimit` (1 to 1,000) in the tool contract. The number is the
most distinct values a list may have.

- **Read.** One extra pass, run only when the option is set, over the same documents
  the §3.4 counting pass reads (up to `property_sample_limit`, chosen as §3.4 "Which
  documents are read" says, per type value as there), counts each distinct text value
  of each top-level attribute. A list contributes its first 50 elements, as for `type`. System attributes are not read.
- **Reported when the evidence supports a list.** A property gets one only when its
  `type` is `string` (every non-null value is text; all dates is `date`, not a list), it has at
  most `allowedValueLimit` distinct values in the sample, and the values repeat: at
  least twice as many values were read as there are distinct ones. Without that last
  rule, five documents with five different names would look like a list of five.
- **Written on** the conceptual property, from both analysis paths:
  `allowedValues: {"values": [{"value": "ACTIVE", "count": 812}, …], "complete": b}`,
  most frequent first. `complete` is true only when the sample read every document of
  the owner: the whole collection, or every document with that type value. Otherwise
  the list is what the sample held, and other values may exist. The list is
  **observed, not enforced**: nothing rejects a value outside it, and no export turns
  it into a closed range (the OWL export emits no `owl:oneOf`). In CSI it is an
  additive key on a conceptual property, defined in the CSI schema, with no
  `csiVersion` change.
- **Kept from the LLM.** The lists are removed from every copy of the snapshot sent to
  a model, whatever the redaction settings; the model does not need them to map the
  schema. The snapshot keeps them under `observed_fields.allowed_values` /
  `allowed_values_by_type`, so they are part of the fingerprint and the cache key, and
  an analysis cached without them is not reused when they are asked for.
- **Consent.** Under a consent declaration (#70), the pass reads documents through the
  same projection as every other document read, so an attribute the declaration
  withholds is never read. Whichever of this and the consent work merges second
  carries that projection over.

**Implementation**: `allowed_values.py` (qualifying rules, writing),
`snapshot.py` (`_ALLOWED_VALUES` pass), `enrichment.py` (`_apply_allowed_values`, both
paths), `redaction.py` (removed from model egress), `tool.py`
(`allowedValueLimit`).

#### **3.3. Physical Mapping Generation**

The system must produce a **conceptual → physical mapping** describing how each conceptual entity/relationship maps to ArangoDB collections:

| Mapping Style | Entity/Relationship | Description |
|---|---|---|
| `COLLECTION` | Entity | One document collection per entity type |
| `LABEL` | Entity | Shared collection filtered by `typeField == typeValue`; by the field's first label when it holds a list of labels (below) |
| `LABELS` | Entity | Shared collection whose `labelsField` holds a list of labels; matches when `labelValue` (default: the entity key) is one of them (`labelValue IN doc[labelsField]`), so a node with several labels matches each. Opt-in via `entityStrategy: "labels"`. |
| `DEDICATED_COLLECTION` | Relationship | One edge collection per relationship type |
| `GENERIC_WITH_TYPE` | Relationship | Shared edge collection filtered by `typeField == typeValue`; by the field's first label when it holds a list (below) |
| `FOREIGN_KEY` | Relationship | Relationship carried by a scalar attribute on the source document that references a target document's key (SQL-style, never enforced by ArangoDB); compiled as a keyed document lookup, not an edge traversal. |
| `JOIN_TABLE` | Relationship | Relationship reified as a document collection linking two entities (SQL-style junction table), optionally carrying its own properties; compiled as a two-hop traversal for a conceptually one-hop relationship. |

The `FOREIGN_KEY` and `JOIN_TABLE` relationship styles are emitted by
`PhysicalMapping.aql_relationship_traversal()` in `mapping.py` (`_aql_foreign_key`,
`_aql_join_table`), preserving the injection-safe `{query, bind_vars, edge_variable}`
contract; a `FOREIGN_KEY` mapping is produced from a detected reference by
`InferredForeignKey.to_mapping()` in `fk_inference.py` (see §6.2). These names are
shared deliberately with `relational-schema-analyzer` so the two dialects converge.

`LABEL`-style entity mappings must be **label-faithful**: when the PascalCase
entity name is lossy relative to the raw discriminator value that appears in
the data (`FIN_METRIC` → `FINMETRIC`), the raw value is recorded in the
mapping's `aliases` list and copied into the transpiler-facing blocks of the
`cypher` export and `build_cypher_resolution_index`, so a query author who
writes the real data value resolves the entity without downstream
normalization heuristics (see
`docs/cypher-vocabulary-fidelity-bug-report.md` issue #1). This holds on every analysis path, whoever named the entity: an LLM-named
`LABEL` or `LABELS` mapping gets the alias too, kept alongside any aliases the model gave.
A label resolves to one entity: a raw value that is another entity's name or alias is not
added, and when several collections hold the label, the first by name gets it.

**A type field that holds a list of labels.** Some databases store a node's type as a
list (`labels: ["Device"]`, `labels: ["Device", "Managed"]`). A list never equals a
text, so `typeField == typeValue` matches none of those documents. When any document of
the collection holds a list in the type field, each `LABEL` or `GENERIC_WITH_TYPE`
mapping on that field must also carry `labelsField`, equal to its `typeField`, on every
analysis path, whoever wrote the mapping. A document then belongs to the mapping when
the first label of its list, or the text itself, equals `typeValue`. The first label is
the document's identity in every other count (§3.4), so each document belongs to one
entity. The AQL ASA generates (`aql_entity_match`, `aql_relationship_traversal`,
`aql_class_extent`) and `metadata.statistics` both match this way. The snapshot names
such fields in `list_type_fields`, checked over the whole collection rather than the
sample, and writes the key only when there is one, so a database whose type fields hold
text keeps its snapshot, fingerprint, mappings and queries. `labelsField` on a `LABEL`
entity is arango-query-core's marker and arango-cypher-py reads it; there a node matches
each label it lists, as Cypher requires. A `labelsField` that names another field (extra
labels beside a text type field) does not change the type test.

**`LABELS` style (opt-in) — _shipped_ (0.18.0).** `analysisOptions.entityStrategy:
"labels"` (Python `entity_strategy="labels"`) behaves as `auto`, except that a
collection whose type field holds label arrays, with sampled nodes carrying more than
one label, maps each primary label to `{"style": "LABELS", "collectionName",
"labelsField", "labelValue"}` instead of `LABEL`. A collection whose arrays all hold
one label stays `LABEL`. `LABELS` is an ordinary label; arango-query-core's
`MULTI_LABEL` is a parent type over the same storage, and the two share one field set
(`labelsField` + `labelValue`, #36). The conceptual output is the same as under `auto`,
and `auto` keeps emitting `LABEL`. The strategy governs baseline inference (no LLM, or
LLM fallback); unlike `collection`, it does not bypass a configured LLM. `metadata.statistics` counts each `LABELS` (and
`MULTI_LABEL`) entity by its own label, a `UNION` supertype as the sum of its members,
and a relationship endpoint that lists several labels as the sum over them; the SPARQL vocabulary export, the Cypher resolution index and the OWL
export (`phys:labelsField`, `phys:labelValue`) carry both fields. The shape is shared
with arango-query-core and arango-gql-gateway. Not yet covered: taxonomy discovery and
`aql_class_extent` key on `LABEL`. **Implementation**: `baseline.py`
(`infer_baseline_from_snapshot(multi_label=True)`), `mapping.py` (`aql_entity_match`),
`statistics.py`, `exports.py::_ENTITY_RESOLUTION_KEYS`, `owl_export.py`.

**Implementation**: `PhysicalMapping` dataclass in `mapping.py`, with `aql_entity_match()` and `aql_relationship_traversal()` helper methods that produce injection-safe AQL fragments; alias derivation in `baseline.py` (`add_label_alias`, used by `infer_baseline_from_snapshot` and by the `_apply_label_aliases` pass that every analysis path runs, `enrichment.py`), export propagation via `exports.py::_ENTITY_RESOLUTION_KEYS`.

#### **3.4. Hybrid Pattern Detection**

The system must automatically detect and classify physical schema patterns:

- **PG (Property Graph):** Distinct vertex collections, no discriminator fields → `COLLECTION` / `DEDICATED_COLLECTION` mapping. An edge collection whose type field holds one value, different from the collection name, is mapped as `GENERIC_WITH_TYPE`.
- **LPG (Labeled Property Graph):** Generic node/edge collections with discriminator fields (`type`, `_type`, `entityType`, `@type`, `entity_type`, `kind`, `category`, `label`; edges: `relation`, `relType`, `relationship`, `predicate`, `type`) → `LABEL` / `GENERIC_WITH_TYPE` mapping. The name `labels`, and names carrying a type-like token such as `rel_kind`, `etype` or `node_class`, are candidates too.

**Type-detection ownership (2026-09-14, CDF unified-architecture paper Q-5).** This analyzer is the single owner of LPG type detection for the portfolio; `arango-ontoextract` and `arango-cypher-py` consume the `LABEL` / `GENERIC_WITH_TYPE` entries in CSI rather than re-detecting. Two tiers of candidate names: **tier-1** names (`type`, `_type`, `entityType`, `@type`, `entity_type`; edges `type`, `relation`, `relationship`, `relType`, `predicate`) are unambiguous and are accepted on coverage (≥ 2 observed values, broadly present), provided every sampled value looks like a label (letters, digits, `_` and `-`, no spaces), regardless of the distinct-count acceptance bound; **tier-2** names (`label`, `category`, `kind`, …) may hold a display value and must pass the full distribution gate. Edges carrying endpoint types directly (`_fromType` / `_toType` and variants) resolve per-relation domain/range without `DOCUMENT()` lookups.

**Endpoint mirrors are not relation types** (0.14.1). On an edge collection, a candidate
field whose observed values are, by at least 90% of their mass
(`ENDPOINT_MIRROR_FRACTION`), the names of the collections its edges point between is
never the discriminator, in either tier: it repeats what `_from` / `_to` already say.
The IAM demo's `destination_sub_type` on `CAN_ACCESS` is one; read as a relation type it
would split one dedicated edge collection into one relationship per target collection.
The snapshot reads each edge collection's endpoint collections before it picks the
edge's type field, so the snapshot and the baseline apply the rule alike; the baseline
also takes a named graph's declared endpoints when none were sampled.
**Implementation**: `type_detection.py` (`_mirrors_endpoint_collections`), `snapshot.py`
(`_detect_edge_endpoint_collections`).

Detection uses candidate type field analysis from `sample_field_value_counts` in the snapshot.

The per-field distinct-value sampling behind detection is capped
(`SAMPLE_VALUE_TOP_K`, default 20) and that cap must be **configurable and
transparent** (see `docs/cypher-vocabulary-fidelity-bug-report.md` issue #2):

- The snapshot records each candidate field's true distinct total
  (`sample_field_distinct_counts`) and up to `SAMPLE_VALUE_OVERFLOW_K` (50)
  beyond-top-K values with counts (`sample_field_value_overflow`).
- Discriminator values dropped by the cap are reported in
  `metadata.entityTypeCaps` / `relationshipTypeCaps` — per collection: type
  field, distinct total, exported/dropped counts, and the dropped classes
  with counts — on both the baseline and LLM analysis paths, never silently.
- Callers can raise the cap via `analyze_physical_schema(max_entity_types=…)`
  (sync + async) / `snapshot_physical_schema(sample_value_top_k=…)`; the
  discriminator acceptance bound (`MAX_TYPE_FIELD_DISTINCT_VALUES`) scales
  with the raised cap. The bound governs **tier-2** discriminator names only; tier-1
  names are accepted on coverage (see "Type-detection ownership" above), so a rich
  graph is mapped to its sampled top-K types with the rest reported in the caps rather
  than collapsed to one class. LLM-egress redaction masks the new snapshot keys the
  same way as their top-K counterparts.

For a labeled property graph whose full label vocabulary lives in a single
discriminator field, callers can pass `min_type_value_count > 0` (**full-label-set
mode**) to `snapshot_physical_schema` / `analyze_physical_schema`. The snapshot
then retains **every** distinct discriminator value whose observed count meets the
floor — rather than only the top-K — so label-rooted queries resolve against the
complete vocabulary; the floor guards against a pathological free-text field
returning unbounded classes. **Implementation**: `snapshot.py`
(`min_type_value_count` parameter), threaded via the analyzer; floor default in
`defaults.py`. _Shipped alongside a fix to a reserved-word `COLLECT` bug
(unquoted `distinct` object key) that had silently disabled discriminator
detection against a live database._

**Several record types in one collection (#92, #46).** The sample the analyzer reads a
collection's types and fields from must not hinge on a few documents:

- **The type field is looked for across many documents.** Candidate type fields come
  from 1,000 documents (`TYPE_FIELD_PROBE_DOCS`), not one, chosen as "Which documents
  are read" below says. A field is judged by its value in the first document that
  holds it. A document without a type field no
  longer hides the field from the whole collection: before, one such document stored
  first made a Person/Company collection a single entity, with `type` listed as an
  ordinary property.
- **Fields are counted, not listed from 10 documents.** One counting pass over up to
  `property_sample_limit` documents (default 10,000, `PROPERTY_SAMPLE_LIMIT`) records,
  per type value, how many documents were read and how many hold each attribute
  (`observed_fields.field_counts_by_type` / `sampled_by_type`; `field_counts` /
  `sampled` for a collection without a type field). A type value that pass does not
  reach is read on its own, up to 100 documents. Lists of scalars (§6.2) are judged in
  the same pass.
- **Every attribute found is reported**, however few documents hold it, and each
  conceptual property the baseline writes from counts carries
  `presence: {"count": n, "sampled": m}`. A consumer decides what a rare attribute
  means; the analyzer does not drop it.
- **Documents without a type are reported.** Documents whose chosen type field is
  missing or null are in no entity; `metadata.untypedDocuments` lists them
  (`collectionName`, `typeField`, `count`), from the whole-collection count the type
  detection already makes, so they are visible rather than silently left out.
- **The sample size is a setting:** `snapshot_physical_schema(property_sample_limit=…)`,
  `analyze_physical_schema(property_sample_limit=…)` (sync and async), and
  `analysisOptions.propertySampleLimit` (1 to 1,000,000) in the tool contract. A larger
  sample costs a longer scan; the type detection's value counts already read the whole
  collection.

The new snapshot keys name fields and type values, so redaction masks them as it masks
`observed_fields` (`maskFieldNames`, `maskFieldValues`), and the snapshot format moves
to 3 so cached analyses recompute. With `nestedFieldDepth` > 0, nested paths are still
read from 10 documents per collection or type value (chosen as "Which documents are
read" below says); top-level attributes and their counts come from the counting pass. **Implementation**: `snapshot.py`
(`_probe_type_field_sample`, `_count_attributes`), `baseline.py`
(`_extract_properties`, `untyped_documents_from_snapshot`), `tool.py`
(`propertySampleLimit`).

**Which documents are read: a random sample where the server can take one — _shipped_.**
Every sampled read above takes the first documents ArangoDB returns (`FOR d IN c LIMIT
n`). That is storage order, roughly oldest first, not a sample: a collection whose
documents changed shape over time is judged by its oldest ones, and a collection loaded
one type value at a time is judged by whichever type was loaded first. Measured on a
million documents loaded `Device`, then `Port`, then `Site`, the first 10,000 were all
`Device`, and a `Device` attribute held by the newest 11% was seen 0 times. ArangoDB 4.0
adds `COLLECTION_SAMPLE(collection, n, seed)`: `n` keys drawn uniformly at random from
the whole collection, the same keys for the same documents and seed. The analyzer uses
it where the server has it:

- **Where it applies.** The reads this section and §3.2 describe: the type-field probe
  (`TYPE_FIELD_PROBE_DOCS`), the counting pass (`property_sample_limit`) and the
  allowed-values pass over the same documents, the nested-field read, the per-type-value
  reads below, and the optional snapshot samples (`sample_limit_per_collection`), on
  document and edge collections alike. Not here, and unchanged: type detection's value
  counts and the per-relationship endpoint types (§3.4, §6.2) still read every document
  or edge, because a missed type value or endpoint pair is a wrong schema, not a less
  precise count. The opt-in probes (foreign-key overlap §6.2, key containment §6.3,
  duplication fraction §6.2) keep their own bounded reads; moving them is a separate
  change.
- **One sample per collection.** The collection's keys are drawn once with the run's
  seed, and every read takes a prefix of them: the probe the first 1,000, the counting
  pass the first `property_sample_limit`, the nested read the first 10, or, in a
  collection with a type field, 10 of each type value in the seeded MD5 order below. A
  smaller draw with the same seed is a prefix of a larger one, so every read sees the same documents.
- **Type values the sample under-represents.** A random sample holds each type value in
  proportion to its size: 10,000 documents from that million held 11 `Site`s. A type
  value with fewer than `PROPERTY_SAMPLE_PER_UNREACHED_TYPE` (100) documents in the
  sample, and more in the collection than the sample holds, is read on its own: up to
  100 of its documents, in the order of `MD5(seed + "/" + _key)`, so they too are a
  repeatable random choice rather than the oldest. (A value with 50 documents of which
  the sample held 5 is read whole.) That read replaces the sample's documents of that
  value, so each value's counts come from one read. (A faster hash with the seed
  first, `FNV64(seed + key)`, returned 100 consecutive keys in testing and is not
  acceptable.) A label array is matched on its first label, as every other read
  groups it: a type value is a first label, and a document whose first label is
  another value belongs to that value's entity, so matching by membership would count
  a `Device` that also carries `Port` as a `Port`.
- **Where the server cannot.** On a server without the function (every 3.x release),
  each read is the first documents, exactly as today, so a 3.x analysis is unchanged.
  The analyzer finds out by asking: one `COLLECTION_SAMPLE` call at the start of the
  snapshot; an unknown-function error (AQL 1540) means first documents for the whole
  run. It does not read the version number, which a nightly or a backport would make
  wrong. A sample that fails for one collection falls back to first documents for that
  collection, with a warning.
- **Repeatable.** The seed is fixed (`DEFAULT_SAMPLING_SEED`), so the same database
  analyzed twice gives the same result, and a cached result stays the right answer.
  Any insert or delete changes the keys and so may change the sample; the counts
  fingerprint changes with it.
- **Recorded.** `metadata.sampling` says what was done: `{"method": "random" | "first",
  "seed": "…"}` (seed with `random` only), plus `fallbackReason` when random was asked
  for and not available, and the collections that fell back on their own.
  `metadata.serverVersion` records the ArangoDB version string, as provenance (§3.13.1);
  it does not decide the method. The method and the seed are part of the analysis cache
  key, so a random and a first-documents analysis of the same database never share a
  cached result. Per-collection and per-type-value read counts (`sampled`,
  `sampled_by_type`) are reported as today.
- **Settings.** `analysisOptions.sampling`: `"auto"` (default; random where available)
  or `"first"` (first documents, as before, on any server).
  `analysisOptions.samplingSeed`: the seed, a string of decimal digits (an unsigned
  64-bit integer, as the server requires); a different seed draws a different sample, to
  check a result does not hinge on one draw. Both are declared in both request-schema
  copies and mirrored on `snapshot_physical_schema` / `analyze_physical_schema` (sync
  and async); the two `metadata` fields in both response-schema copies.
- **Cost.** Measured on one server, one million documents: drawing 10,000 keys takes
  about 70 ms and 100,000 about 120 ms; reading the 10,000 documents they name, about
  240 ms, against 4 ms for the first 10,000. A per-type-value read takes about 4 ms with
  an index on the type field and about 360 ms without. Sampling across a sharded
  collection is not yet measured.

**Edge collections sharing a relationship type (#53) — _shipped_.** Because
`physicalMapping.relationships` is keyed by relationship type, two edge collections
(generic or dedicated) producing the same type must not overwrite each other. The first
edge collection by name keeps the plain type; each subsequent colliding one is qualified
`<type>_VIA_<COLLECTION>` (then `_<n>`), matching foreign-key qualification
(`fk_inference._qualified_name`), in both `conceptualSchema.relationships` and
`physicalMapping.relationships` while keeping the stored `typeValue` unchanged so names
do not depend on collection order. In CSI, `to_csi` refuses (`INVALID_REQUEST`) a
`FOREIGN_KEY` relationship that matches several conceptual relationships of its type
rather than guess which one receives `reference`, and `from_csi` refuses (`ValueError`)
restoring a `reference` that would overwrite an existing relationship mapping of that
type. **Implementation**: `baseline.py` (`infer_baseline_from_snapshot`),
`fk_inference.py` (`_qualified_name`), `csi/__init__.py`
(`_lift_attribute_references`, `_restore_attribute_references`).

**Document collections sharing an entity name.** `physicalMapping.entities` is keyed by
entity name, so document collections (or type values) producing the same name must not
overwrite each other: `user` and `users`, one label in two collections, or two labels of
one collection that read the same (`fin_metric`, `fin-metric`). The rule is the one for
relationship types above. The first by collection name, then by type value, keeps the
plain name; each other one is named `<name>_VIA_<COLLECTION>` (then `_<n>`) in both
`conceptualSchema.entities` and `physicalMapping.entities`, and the stored `typeValue` is
unchanged. What refers to an entity follows its name: relationship endpoints, subtype
proposals and aliases (§3.3). An edge whose endpoint type is held by several collections
points at the entity in the collection its endpoints are in, and at `Any` when that is not
one entity. Entities that share only the qualifier are not a shard family (§6.2). On the
LLM path, a collection the model left out because it used the name for another one is
backfilled under the same rule. Names do not change where there is no clash.
**Implementation**: `baseline.py` (`_unique_names`, `_entity_of_type`,
`add_label_aliases`), `reconcile.py` (`reconcile_physical_mapping`), `shard_families.py`
(`detect_shard_families`).

The automatic discriminator heuristic must be **overridable**: on a pure-PG schema
(one collection per type) whose collections carry a plausible-looking but
non-discriminating field (e.g. a high-cardinality `region` attribute), auto
detection can shatter each collection into value-classes. Callers must be able to
pass `entity_strategy="collection"` to `analyze_physical_schema` (sync and async)
to skip discriminator inference entirely and map one entity per document
collection (`COLLECTION`) and one relationship per edge collection
(`DEDICATED_COLLECTION`), deterministically and without LLM involvement. This holds
when an LLM provider is configured too: the model is not asked, the analysis takes the
baseline path, and `metadata.warnings` says why. The
default `entity_strategy="auto"` preserves the detection behavior above.

**Implementation**: Baseline heuristic inference in `baseline.py` (`infer_baseline_from_snapshot()`); `entity_strategy` override in `analyzer.py` (`analyze_physical_schema`; `_prepare_analysis` skips the LLM for `collection` and threads the strategy to `infer_baseline_from_snapshot(collection_per_entity=…)`, which skips discriminator selection in its entity and relationship branches); cap sampling/reporting in `snapshot.py` (`_detect_type_fields_via_collect`) and `baseline.py` (`type_value_caps_from_snapshot`).

#### **3.5. Agentic Semantic Enrichment (LLM)**

When an LLM provider is configured, the system uses it to:
- Infer richer semantics than heuristics alone (entity naming, relationship endpoint resolution)
- Generate a conceptual schema + mapping from the physical snapshot
- Self-repair via a generate → validate → repair loop

When no LLM is available (no provider or no API key), the system **degrades gracefully** to deterministic baseline inference.

**Human-in-the-loop:** `metadata.review_required` (with `confidence` vs `reviewThreshold`) signals that outputs are **provisional**. This library does not implement curation UIs; consumers (e.g. **AOE** in `arango-ontoextract`) own approval, edit, and promotion workflows.

**Implementation**: `AgenticSchemaAnalyzer` in `analyzer.py`, with the generate-validate-repair loop in `workflow.py`.

#### **3.6. LLM Provider Support**

The system supports multiple LLM providers via a pluggable registry:

| Provider | SDK | Default Model |
|---|---|---|
| OpenAI | `openai` (optional extra) | `gpt-4o-mini` |
| Anthropic | `anthropic` (optional extra) | `claude-3-5-sonnet-latest` |
| OpenRouter | stdlib `urllib` (no extra) | `openai/gpt-4o-mini` |

Custom providers can be registered via `register_provider()`.

**Implementation**: `providers/` package with `LLMProvider` protocol in `providers/base.py`.

#### **3.7. Output Formats**

The system produces multiple output formats:

| Format | Operation | Description |
|---|---|---|
| Analysis JSON | `analyze` | Conceptual schema + physical mapping + metadata |
| Physical Snapshot | `snapshot` | Deterministic physical schema introspection |
| Export JSON | `export` | Stable JSON for transpiler consumption (targets `cypher` and `sparql`, §3.8) |
| Markdown Docs | `docs` | Human-readable schema documentation |
| OWL (Turtle and JSON-LD) | `owl` | Conceptual schema + physical mapping as OWL 2 ontology with `phys:` annotation properties |

**OWL content.** The OWL export (Turtle and JSON-LD) carries classes, object properties
(relationships, with domains/ranges), and one `owl:DatatypeProperty` per entity property. A
property name shared by several classes takes an `owl:unionOf` domain (repeated `rdfs:domain`
would mean their intersection); `rdfs:range` is an `xsd:` type only when all those classes agree
on an inferred type; `phys:attributeName` records the stored field when it differs from the IRI
local name. A `FOREIGN_KEY` relationship also carries where it lives in the documents:
`phys:tableName` / `phys:toTableName` for the referencing and referenced collections, and
`phys:fromColumnOrder` / `phys:toColumnOrder` for the field lists as one JSON array each, in the
same names and format relational-schema-analyzer uses. Names that would collide with a class or
relationship IRI, or with each other after sanitizing, are omitted rather than punned.
Relationship (edge) properties are not yet exported.

**Implementation**: `docs.py`, `exports.py`, `owl_export.py` (`export_conceptual_model_as_owl_turtle`, `export_conceptual_model_as_jsonld`).

#### **3.8. Tool Contract (v1)**

The system exposes a **stable non-interactive JSON API** defined by JSON Schema:

- **Request schema**: `docs/tool-contract/v1/request.schema.json`
- **Response schema**: `docs/tool-contract/v1/response.schema.json`

Operations: `analyze`, `snapshot`, `export` (targets `cypher` | `sparql`), `docs`, `owl` (`outputOptions.owlFormat` `turtle` | `jsonld`), `diff` (`input.analysis` vs `input.previousAnalysis` → `diff_analyses`), `resolve` (`build_cypher_resolution_index`), and `csi` (`to_csi`; `outputOptions.csiPublisherUri` mints mapping ids, see the CSI relational mappings paragraph).

All requests and responses are validated against the JSON Schema. Failures return structured `{ "ok": false, "error": { "code": "...", "message": "..." } }` responses for both expected errors (`SchemaAnalyzerError`) and unexpected exceptions.

Requests carry an `analysisOptions` object (defined in `request.schema.json`). Among its
fields, `analysisOptions.entityStrategy` (`"auto"` | `"collection"` | `"labels"`,
default `"auto"`) exposes the §3.4 discriminator override at the tool boundary:
`"collection"` maps one entity per document collection and one relationship per edge
collection, skipping discriminator inference, and `"labels"` maps label arrays to the
`LABELS` style (§3.3). The request schema’s enum rejects any other value, so `run_tool`
returns `{ "ok": false, "error": { "code": "INVALID_REQUEST" } }` before analysis runs.

`analysisOptions.detectForeignKeys` (boolean, default `false`) turns on inference of
relationships carried by scalar reference attributes (document-modelled foreign keys),
so a database of document collections with no edge collections still yields
relationships (§6.2). `analysisOptions.sampleForeignKeyOverlap` (boolean, default
`false`) additionally confirms each candidate by sampling values against the target
collection's keys. Both must be **declared in `request.schema.json`** as well as read by
`tool.py`: `analysisOptions` is `additionalProperties: false`, so an option the schema
does not declare is rejected at validation and is unreachable through the contract even
if the code reads it (see §4.7).

`input.previousAnalysis` (the pre-existing shared contract field — a prior analysis
`{conceptualSchema, physicalMapping, metadata}`, already required by `diff`) routes `analyze`
through `analyze_incremental` (§3.13.3): a stats-only refresh or the prior annotated when the
shape fingerprint still matches and the prior was made with the same options (§3.13.3), a
full re-analysis otherwise. It is also how a contract
consumer obtains **bitemporal fingerprint-continuity valid time** (§3.13.5) — unreachable
through the contract without a prior run. Reusing the existing field (rather than minting a new
one) keeps this project, `relational-schema-analyzer`, and CDF converged. The CLI exposes it as
`analyze --prior-run FILE` (a saved `analyze` result or its bare analysis).

**Implementation**: `tool.py` (entrypoint + `analysisOptions.entityStrategy` / `detectForeignKeys` / `sampleForeignKeyOverlap` validation/threading, `input.previousAnalysis` → `analyze_incremental`), `cli.py` (`analyze --prior-run FILE` → `input.previousAnalysis`), `tool_contract_v1.py` (schema loading and validation), `tool_contract/v1/request.schema.json` (`input.previousAnalysis` already declared as an `AnalysisOutput`).

#### **3.9. CLI**

Three surfaces:

1. **Tool mode** (default): `arangodb-schema-analyzer [--request FILE] [--pretty] [--out FILE] [-v]` — stdin/stdout JSON using the v1 contract.
2. **Convenience subcommands**: `snapshot | analyze | docs | owl` with `--url --database --user --password|--password-env-var --out --pretty -v`; `analyze`/`docs`/`owl` add `--provider --model --api-key-env-var`; `analyze --prior-run FILE` (→ `input.previousAnalysis`, §3.8) and `analyze --declared-references FILE` (→ `analysisOptions.declaredReferences`, §6.2); `owl --format turtle|jsonld`. These build v1 requests and call `run_tool`.
3. **Eval mode**: `arangodb-schema-analyzer eval [--url --user --password --database] [--provider NAME] [--model NAME] [--domains LIST] [--sample-limit N] [--timeout-ms N] [--scale N] [--report FILE] [--baseline FILE] [--fail-on-regression] [--ignore-health] [--no-cleanup]` — run evaluation benchmarks.

**Implementation**: `cli.py`.

#### **3.10. Evaluation Harness**

The system includes a domain-based evaluation framework:

- **Domain packs** (in `schema_analyzer/domains/`): ground-truth conceptual models for healthcare, financial fraud detection, insurance, intelligence, and network asset management. They live inside the package so the wheel and sdist ship them: the harness and automatic domain detection (`domain_detect.py`, which supplies LLM prompt priors) both read them, and on an installed package a pack outside the package directory is invisible to both.
- **Physical schema generator**: materializes multiple physical schema variants (PG + LPG) from each domain spec with seeded sample data.
- **Scoring**: entity F1, relationship F1, domain/range F1, mapping style accuracy.
- **Report comparison**: diff two eval reports to track quality regressions/improvements.

**Implementation**: `eval/` package (`domain_loader.py`, `generator.py`, `runner.py`, `scoring.py`); packs and their location (`DOMAINS_DIR`) in `schema_analyzer/domains/`.

#### **3.11. MCP Server (optional integration surface)**

**Purpose:** Expose schema-analyzer operations through the **Model Context Protocol (MCP)** so MCP-capable clients (e.g. Cursor, custom agents) can call **analyze**, **snapshot**, **export**, **docs**, and **owl** without bespoke subprocess glue.

**Relationship to the v1 tool contract:** MCP tools are a **thin adapter** over the same inputs/outputs as `run_tool()` / CLI JSON (see §3.8). Parameter schemas should stay aligned with `docs/tool-contract/v1/request.schema.json` (subset per tool).

**Suggested MCP tools (illustrative):**

| MCP tool | Maps to operation | Notes |
|---|---|---|
| `schema_analyzer_snapshot` | `snapshot` | Connection + `analysisOptions` |
| `schema_analyzer_analyze` | `analyze` | Connection + optional `llm` + `analysisOptions` |
| `schema_analyzer_export` | `export` | `input.analysis` + `exportTarget` |
| `schema_analyzer_docs` | `docs` | `input.analysis` |
| `schema_analyzer_owl` | `owl` | `input.analysis` |

**Requirements:**

- **Secrets:** Prefer env-indirection (`passwordEnvVar`, `apiKeyEnvVar`) in tool parameters; document that inline secrets in MCP payloads inherit the same risks as inline JSON secrets (logs, transcripts).
- **Errors:** Surface contract-shaped errors (`ok: false`, typed `code`) to the client.
- **Transports:** Support at least **stdio** for local IDE use; **SSE** (or equivalent) optional for remote agents.
- **Implementation status:** **Shipped, incl. remote transports.** The MCP
  server lives in `schema_analyzer/mcp_server.py` (`arangodb-schema-analyzer-mcp`
  console script, `[mcp]` extra). It serves **stdio** (default), **sse**, and
  **streamable-http** (`--transport`, `--host`, `--port`, with
  `SCHEMA_ANALYZER_MCP_TRANSPORT/HOST/PORT` env fallbacks) and exposes both the
  generic `run`/`run_json` tools and the five typed per-operation tools above.
  Remote transports are gated by a bearer token (`SCHEMA_ANALYZER_MCP_TOKEN`;
  missing/invalid → `401 UNAUTHENTICATED`, constant-time compared) and inherit
  the `run_tool` allowlist/cache-root trust boundary uniformly. Without a token,
  a remote transport starts only on a loopback address (`127.0.0.0/8`, `::1`,
  or `localhost`), with a warning, for use on the same machine. Bound to any
  other address (`0.0.0.0`, a LAN address, a hostname) it refuses to start, with
  an error naming the variable: an open server there lets anyone who can reach
  it drive the analyzer against arbitrary databases.

**Reference:** AOE documents a full MCP surface for ontology library and extraction (`arango-ontoextract` PRD §6.10); this project scopes MCP to **schema reverse-engineering and mapping** only.

#### **3.12. Quality metrics — extraction and ontology structure**

This library produces a **conceptual schema** and **physical mapping**, optionally serialized as **OWL Turtle** (§3.7). Quality measurement spans **offline benchmarks** (today) and **production-oriented metrics** (target, aligned with AOE §6.13 where applicable).

**3.12.1. Implemented (v0.1) — eval harness**

| Metric | Description |
|---|---|
| Entity F1 | Precision/recall/F1 over normalized entity names vs domain-pack ground truth |
| Relationship F1 | Over relationship types |
| Domain/range F1 | Over relationship signatures (type + endpoints) |
| Mapping-style accuracy | Agreement with expected COLLECTION / LABEL / DEDICATED_COLLECTION / GENERIC_WITH_TYPE patterns |

**3.12.2. Per-run metadata (v0.1)**

| Signal | Use |
|---|---|
| `metadata.confidence` | Single scalar; gating with `review_required` vs `reviewThreshold` |
| `metadata.warnings` / `assumptions` | Human review queues |
| `used_baseline`, `repair_attempts` | Explains whether LLM path ran and how much self-repair occurred |

**3.12.3. Target — richer ontology / extraction quality (roadmap)**

Inspired by **AOE** (`arango-ontoextract`): multi-signal confidence, structural ontology metrics, and composite scores. Mapped to **schema-derived** artifacts (no document chunks unless optional domain context is added later):

| Category | Intended metrics | Notes |
|---|---|---|
| **Structural (schema-derived)** | Relationship connectivity (entities participating in ≥1 relationship), orphan entity ratio, property richness on conceptual entities, cycle / inconsistency flags | Analogous to AOE “connectivity” and OntoQA-style structural checks, applied to conceptual graph + mapping completeness |
| **Grounding vs physical** | Agreement of mapping with snapshot (every mapped collection exists; type fields appear in `sample_field_value_counts` when sampled) | Faithfulness-to-schema analogue of AOE faithfulness-to-chunks |
| **Gold comparison** | Optional recall/precision vs a supplied reference OWL/TTL or domain pack | Analogous to AOE gold-standard recall (`POST /quality/recall` pattern) |
| **Composite** | Normalized **health score** (0–100) combining structural + confidence + optional gold overlap | Analogous to AOE ontology health score |
| **History** | Store metric snapshots per analysis run for trend lines | Analogous to AOE `quality_history` / dashboard history |

**Requirements (acceptance for “metrics complete” milestones):**

- Eval metrics remain the **regression gate** for releases (CI compares reports to baselines).
  _Shipped:_ the Integration workflow runs the deterministic no-LLM eval and fails on any gated
  quality-metric drop vs the committed `eval/baselines/ci_no_llm_baseline.json`
  (`arangodb-schema-analyzer eval --fail-on-regression`, backed by `eval.report_regressions`;
  confidence deltas are advisory, not gated).
- Any new composite score must document **inputs, formula, and failure modes** (e.g. empty relationship set).
- Production metrics must not require sending full snapshots to third parties unless explicitly configured.

#### **3.13. Temporal provenance, runs, and schema-change lineage**

**Problem:** Consumers need to know **when** an analysis was produced, **what physical schema** it reflected, and **what changed** after a database or mapping evolves — especially for **ontology update cycles** driven by graph schema changes.

**AOE reference:** `arango-ontoextract` uses **extraction run** documents (`started_at`, `completed_at`, `model`, `prompt_version`, stats), **temporal versioning** on ontology entities (`created` / `expired` intervals), **point-in-time snapshot** APIs, and **temporal diff** between timestamps (PRD §5.3, §6.5, data model for `extraction_runs`, `quality_history`).

**3.13.1. Minimum viable (target for schema-analyzer)**

> Status: shape + counts fingerprints and snapshot fingerprint shipped in
> 0.3.0; see CHANGELOG. Run id, ISO timestamps, and provider/model lineage
> are emitted via `metadata`. The 3.13.3 change-state contract, stats-only
> refresh, and diff all shipped (change-state + refresh via
> `schema_analyzer.incremental` / `analyze_incremental`; diff via
> `diff_analyses`). Element-level provenance (3.13.2) shipped. Library +
> contract version on the result: `provenance.producer_versions()`, stamped
> by `_stamp_metadata` and the incremental `revalidated_copy`.

| Element | Requirement |
|---|---|
| **Analysis run identity** | Each `analyze` produces a stable **run id** (UUID) and records **ISO-8601 timestamps** for start/end (or single `completed_at` if synchronous). |
| **Physical schema linkage** | Persist **snapshot fingerprint** (existing SHA-256, §4.1) and **library + contract version** on the result object: `AnalysisResult.metadata.libraryVersion` / `contractVersion`, stamped on every path (fresh, LLM, cache hit, incremental refresh) with the versions of the run that returned the result, not the run that filled the cache. The tool response's `tooling` block repeats them. A result saved before the fields existed loads with both empty. |
| **LLM lineage** | When LLM is used: `provider`, `model`, optional **`promptVersion`** / **system prompt hash** (no raw prompt in logs by default). |
| **Reproducibility** | Cache hits remain keyed by fingerprint; run records distinguish “served from cache at time T” vs “fresh LLM at time T”. |

**3.13.2. Element-level provenance (target)**

| Element | Requirement |
|---|---|
| Conceptual entities / relationships | Optional fields: `firstSeenAt`, `lastValidatedAt`, `source` (`baseline` \| `llm` \| `human`) |
| Mapping entries | Same lineage fields where useful for auditing COLLECTION vs LABEL decisions |

> Status: fully shipped. ``source`` tags via ``provenance.annotate_provenance``;
> ``firstSeenAt`` / ``lastValidatedAt`` via ``provenance.stamp_temporal_provenance``
> (stamped on every fresh analysis, restamped as revalidation by the incremental
> ``unchanged`` / ``stats_only`` branches) and ``provenance.carry_forward_first_seen``
> (``analyze_incremental`` full re-analysis carries ``firstSeenAt`` forward for
> elements that survived the schema change).

**3.13.3. Change detection and diff (target)**

Schema-analyzer distinguishes between **physical shape** changes (which invalidate the conceptual schema and physical mapping) and **data-volume** changes (which invalidate only derived statistics). Consumers MUST be able to determine which, if either, has occurred **without** running a full snapshot.

| Capability | Requirement |
|---|---|
| **Shape fingerprint** | Cheap `fingerprint_physical_shape(db)` probe — hashes only the collection set, per-collection type, and per-collection sorted index digests `(type, fields, unique, sparse, vci, deduplicate, geoJson)` with auto-generated `name` and `id` excluded. Stable under ordinary writes. |
| **Counts fingerprint** | Cheap `fingerprint_physical_counts(db)` probe — shape fingerprint concatenated with per-collection `count()`. Changes whenever either the shape or any collection's row count changes. |
| **Change-state contract** | **Shipped.** `incremental.assess_change_state(db, prior_shape, prior_counts)` derives the four-valued status: `unchanged` (both match), `stats_changed` (shape matches, counts differ), `shape_changed` (shape differs), `no_cache` (no prior fingerprint recorded). Prior runs stamp `metadata.shapeFingerprint` / `countsFingerprint` for the comparison. |
| **Stats-only refresh** | **Shipped.** `incremental.refresh_statistics(db, prior)` (and the `stats_changed` branch of `analyze_incremental`) preserves the cached `conceptual_schema` and `physical_mapping` and recomputes only derived statistics from a minimal `db.collections()` snapshot. Analyzer invocation, OWL regeneration, type-discriminator detection, and sample extraction are skipped; result carries `metadata.incrementalRefresh = "stats_only"`. |
| **Trigger re-analysis** | **Shipped (library policy).** `analyze_incremental` runs a full `analyze_physical_schema` on `shape_changed` / `no_cache`; the `unchanged` branch returns the prior annotated `incrementalRefresh = "unchanged"`. A prior made with other options is also analyzed again in full: `metadata.optionsFingerprint` hashes the options that shape a result, and a prior without one is taken to have used the defaults. A change of model or prompt alone does not count. Valid time still follows the shape (§3.13.5). |
| **Diff** | Compare two `AnalysisResult` payloads (or OWL exports): added/removed/changed entities, relationships, and mapping styles — analogous to AOE `get_ontology_diff` but scoped to **schema-derived conceptual models**. A changed element is one whose properties, property types or endpoints differ, or one with a property that only one analysis marks `multiValued`. A type only one analysis knows is not a change. `mappingLocations` lists mappings that read another collection, type value or attribute. |

**Implementation notes (non-normative):**

- The existing `fingerprint_physical_schema(snapshot)` (§4.1) remains the correct key for a full-snapshot cache. The new shape and counts fingerprints are cheap probes intended for "is refreshing worth it?" decisions, not replacements.
- Auto-generated index identifiers (`name`, `id`) MUST NOT contribute to the shape fingerprint; ArangoDB may assign different values to semantically-equivalent indexes across restarts.
- `geoJson` changes the digest only when it is true (issue #45), so the fingerprint of a database without such an index is the same as before. A database that has one is analyzed in full once after the upgrade.
- Transient failures on individual collections (e.g. `indexes()` or `count()` raises) MUST degrade gracefully — the fingerprint function contributes a sentinel rather than propagating the exception.
- Both probes accept an optional `exclude_collections` iterable so callers using a database-resident cache can self-exclude their bookkeeping collection and avoid fingerprint self-perturbation.

**3.13.4. Full temporal graph (optional / long-term)**

Full **edge-interval time travel** for every conceptual entity (AOE-style `created`/`expired` on all versions) is **not** required for v0.1. If schema-analyzer outputs are **imported into AOE**, AOE’s temporal layer can own fine-grained history; this PRD still requires **run-level** and **fingerprint-level** provenance here so handoffs are auditable.

**3.13.5. Bitemporal stamping (shipped 0.13.0, 2026-09-12; commissioned 2026-09-11)**

> Commissioned by the CDF unified-architecture paper
> (`contextual-data-fabric/docs/research/unified-ontology-mapping-architecture.md`,
> Q-3 answered by AK: the downstream schema and mapping planes are **bitemporal**).
> Twin requirement for the relational side: `relational-schema-analyzer/docs/DESIGN-ADDENDUM-bitemporal.md`.
> Status: **shipped** (2026-09-12). This is a *recording* requirement; §3.13.4 stands — the
> analyzer still keeps no history and offers no time-travel queries.
> **Implementation**: `provenance.compute_valid_time` / `prior_valid_from`; stamped by
> `analyzer._stamp_metadata` (`observed`, non-incremental path) and the
> `analyze_incremental` / `incremental.refresh_statistics` change-state branches
> (`fingerprint-continuity` on `unchanged` / `stats_changed`, reset to `observed` on
> `shape_changed`). Emitted additively on result `metadata`
> (`transactionTime` / `validTime` / `validTimeSource` / `predecessorFingerprint`) and in
> CSI `provenance` via `csi.build_provenance`; the CSI schema declares the keys as optional
> (`csi/v1/csi.schema.json`). `analysisCompletedAt` / `transactionTime` are now stamped on
> every result.

**Problem:** A downstream temporal store (AOE) will keep every physical-schema version on two intervals — **valid time** (when the definition was true of the database) and **transaction time** (when the store learned it). Transaction time is already stamped here (`analysisStartedAt` / `analysisCompletedAt`, §3.13.1; CSI `provenance.generatedAt`). Valid time is not, and it can only be captured at introspection: nothing downstream can recover when a collection or index actually changed. ArangoDB exposes **no DDL timestamps** — collection and index properties carry none — so the analyzer cannot read a catalog date the way a relational introspector can. What it *can* do is bound valid time from the fingerprints it already computes.

| Element | Requirement |
|---|---|
| **Transaction time is mandatory** | `analysisCompletedAt` MUST be present on every result and on every CSI document (`provenance.generatedAt`); today it is optional. `transactionTime` is emitted as an explicit alias so consumers need not know the analyzer's field names. |
| **Valid time** | Every result and CSI document carries `validTime: {from}` and `validTimeSource`. With no prior run, `validTime.from = analysisCompletedAt` and `validTimeSource = observed`. `validTime.to` is never set by the analyzer; closing a version is the temporal store's job. |
| **Fingerprint-continuity lower bound** | When the caller supplies a prior run's metadata (as `analyze_incremental` already accepts, §3.13.3) and the prior **shape fingerprint** equals the current one, `validTime.from` MUST be carried back to the earliest run in the unbroken chain, with `validTimeSource = fingerprint-continuity`. This is the collection-level analogue of `carry_forward_first_seen` (§3.13.2) and is the analyzer's only source of valid time stronger than observation. A `stats_changed` state (counts moved, shape did not) preserves the chain; a `shape_changed` state resets it to `observed`. |
| **Predecessor linkage** | `predecessorFingerprint` = the prior run's shape fingerprint when a prior run was supplied, so a consumer can link versions without diffing. |
| **Element-level stamps unchanged** | `firstSeenAt` / `lastValidatedAt` (§3.13.2) are transaction-time stamps and remain so. No element-level valid time is required: ArangoDB offers no per-field DDL signal, so collection-level granularity is the honest ceiling. |
| **Emission** | Additive keys in the tool-contract v1 `metadata` and in CSI (`provenance.transactionTime`, `provenance.validTime`, `provenance.validTimeSource`, `provenance.predecessorFingerprint`). v1 consumers are unaffected; the CSI JSON Schema gains the keys as optional, additive fields; `csiVersion` stays "1" (CDF once called this revision "v1.1"; `csiVersion` "1.1" now means a document uses `path`, see the CSI 1.1 paragraph). `generatedAt` stays. |
| **Redaction** | The new keys are timestamps and hashes; §4.3 redaction is unaffected. |

**Acceptance:**

- Fresh analysis, no prior → `validTimeSource == observed`, `validTime.from == analysisCompletedAt`.
- `analyze_incremental` with an equal shape fingerprint dated T0 → `validTime.from == T0`, source `fingerprint-continuity`, `predecessorFingerprint` set; chained across three unchanged runs → still T0.
- `shape_changed` → source resets to `observed`, `predecessorFingerprint` = prior shape fingerprint.
- `validate_csi` passes for documents with and without the new provenance keys.

---

### **4. Non-Functional Requirements**

#### **4.1. Caching**

- Caching is off unless configured; the built-in cache is filesystem-based, keyed by physical schema fingerprint (SHA-256 of normalized snapshot).
  The key also covers the LLM segment (provider, model, prompt version, effective system
  prompt) when a model answers. It also covers every analysis option that changes the
  result, when set away from its default: entity strategy, foreign-key detection and
  sampling, declared references, taxonomy discovery and key containment, duplication
  measurement (`measureDenormalization`), kept samples, gold reference, domain context,
  and active redaction. A cached result is served only to a request that
  would have produced it, and an analysis with default options keeps its key
  (`analysis_cache_storage_key`, `AgenticSchemaAnalyzer._options_cache_segment`).
- The cache interface (`get` / `set` / `invalidate`) is storage-agnostic; deployments MAY substitute alternate backends (collection-backed, Redis, object store, etc.). Any substitute MUST be tolerant to missing entries, corrupt documents, and stale cache-document schema versions.
- When using a database-resident cache (e.g. an ArangoDB collection in the same database being analyzed), the cache collection MUST be excluded from shape-fingerprint computation (`fingerprint_physical_shape(db, exclude_collections={...})`) to prevent self-invalidation on its own writes.
- Cache documents SHOULD carry a `cache_schema_version` field so loading code can refuse-and-discard documents whose shape it no longer understands.
- Configurable TTL (default 86400s / 24h).
- `generated_at` timestamp excluded from fingerprint for stability.

**Implementation**: `cache.py` (`AnalysisCache` / `FilesystemCache` with `get` / `set` / `invalidate`; `_cache.cache_schema_version` stamped from `defaults.CACHE_SCHEMA_VERSION` on write and refuse-and-discarded on version mismatch — including legacy unversioned entries — at load). Alternate backends, if any, live alongside.

#### **4.2. Determinism**

- All outputs (snapshots, fingerprints, JSON) are deterministically ordered
- `stable_dumps()` with `sort_keys=True` ensures reproducibility
- Collection iteration is sorted alphabetically

#### **4.3. Security**

- API keys accepted via env vars (`passwordEnvVar`, `apiKeyEnvVar`) — preferred over inline secrets
- Secrets are never logged or persisted by the library
- AQL fragments use bind parameters exclusively — no string interpolation of collection names
- **Trust boundary — LLM:** When a provider is configured, **physical schema snapshots** (and optional samples) may be transmitted to the vendor API. The PRD treats this as **customer-configured data egress**; documentation and the tool contract must make that explicit. Redaction modes are **shipped** via `analysisOptions.redaction`: `stripSamples` (drop sampled docs/edges), `maskFieldValues` (opaque data-value tokens, also in label co-occurrence), and `maskFieldNames` (opaque `redacted_field_N` field-name tokens **round-tripped** back to real names in the LLM output via `redaction.unmask_field_names`; system fields preserved). A fourth mode, **`screen_field_values`** (Python only, `RedactionOptions`), takes a caller function `(collection, field, sampled values) -> bool` asked once per field that has sampled values; a nested object or list is offered under its top-level field with every value inside it. The screen is also asked about each collection’s `_key`, with every key of it the samples show (documents’ own keys, and the key part of any sampled `_id`, `_from`, `_to` or other `<collection>/<key>` string). When it picks them, each such document gets a `<redacted-key>:N` token, numbered in the order first seen, as its `_key` and in place of every sample string that is exactly its id, keeping the collection prefix so the model still sees which documents connect. A bare key in an ordinary field is left to the screen’s per-field pick. A field it picks is masked as `maskFieldValues` masks every field (same tokens, including type-value keys, edge endpoints and label co-occurrence) and its values in sample documents become `<redacted>`, while every other value still reaches the model. A function cannot be expressed in a JSON request, so the mode is not reachable through the tool contract, CLI or MCP. When both are set, `maskFieldValues` tokens mask the value counts and the screen still withholds its fields and keys in sample documents (which `maskFieldValues` leaves as they are).
- **Values stated by a collection's rules:** A collection's validation rule and its computed values can state data values even when no document is sampled, for example an enum of allowed values. With `maskFieldValues` on, none of them may reach the provider:
  - **Allowed values, constants, defaults and examples** in the rule get the same tokens as the value counts, so the model still sees which values match. A null stays, because it only says the field may be empty.
  - **Patterns, numeric limits, titles, descriptions, the rule's error message and the expressions of computed values** become `<redacted>`.
  - **Structure is kept:** field names, types, formats, sizes (such as `maxLength`), required fields and how the rule is put together. The code lists the keywords it keeps, so a keyword it does not know is withheld.
  - **`screen_field_values`:** when the screen picks a field with sampled values, the rule and computed values of that whole collection are masked, because a rule can state a field's values away from its name (`$ref`, `if`/`then`). An allowed value that was not sampled becomes a plain `<redacted>`. Other collections are sent unchanged, and picking only `_key` does not mask the rule.
  - Sampled documents keep their values under `maskFieldValues`; `stripSamples` removes them. `maskFieldNames` withholds the collection's properties, rules included. Nothing changes when values are not masked.
- **Untrusted structured output:** Conceptual and mapping payloads may originate from an LLM. Downstream use (e.g. AQL helpers) assumes **validated** mapping shapes; stricter validation (allowlists for collection names and attribute keys from the snapshot) is encouraged where security goals exceed “best effort.”
- **Filesystem cache:** Cached analysis may contain sensitive schema metadata; deployments should restrict cache directory permissions and disk encryption as appropriate.
- **Operator-side hardening for hosted MCP/RPC surfaces:** Two opt-in environment variables let operators tighten the trust boundary without modifying the contract:
  - `SCHEMA_ANALYZER_ALLOWED_HOSTS` — comma-separated `host[:port]` allowlist for `connection.url` (rejects anything else with `INVALID_ARGUMENT`).
  - `SCHEMA_ANALYZER_CACHE_ROOT` — absolute path; resolved `analysisOptions.cache.directory` values must lie under it, blocking path-traversal writes via the v1 contract.
  Both default to **off** to preserve local CLI ergonomics; turn them on whenever `run_tool` is exposed to non-local callers. See `docs/tool-contract/v1/README.md` for the full trust-model write-up.

#### **4.4. Error Handling**

- All domain errors use `SchemaAnalyzerError` with typed `code` field
- Tool entrypoint catches both `SchemaAnalyzerError` and unexpected `Exception`, returning contract-shaped error responses
- LLM workflow retries transient `PROVIDER_ERROR` failures with exponential backoff

#### **4.5. Configuration**

Tunable defaults are centralized in `defaults.py`:

| Parameter | Default | Description |
|---|---|---|
| `MAX_REPAIR_ATTEMPTS` | 2 | LLM output validation repair attempts |
| `MAX_RETRIES` | 2 | Transient provider error retries |
| `RETRY_BASE_DELAY` | 1.0s | Exponential backoff base |
| `LLM_TEMPERATURE` | 0.0 | Sampling temperature for all providers |
| `ANTHROPIC_MAX_TOKENS` | 4096 | Max tokens for Anthropic/OpenRouter |
| `DEFAULT_TIMEOUT_MS` | 60000 | Time limit for each model call; retries and repairs each get the full limit, and database work is not limited |
| `DEFAULT_REVIEW_THRESHOLD` | 0.6 | Confidence below this triggers `review_required` |
| `DEFAULT_CACHE_TTL_SECONDS` | 86400 | Cache time-to-live |
| `SAMPLE_VALUE_TOP_K` | 20 | Max distinct values per candidate type field |
| `TYPE_FIELD_PROBE_DOCS` | 1000 | Documents read to find a collection's candidate type fields |
| `PROPERTY_SAMPLE_LIMIT` | 10000 | Documents counted per collection for its attributes (§3.4) |
| `DEFAULT_SAMPLING_SEED` | a fixed unsigned 64-bit integer | Seed for `COLLECTION_SAMPLE` and the per-type-value order (§3.4, "Which documents are read") |

#### **4.6. Testing**

- Unit tests with an 80% coverage gate (`pytest --cov-fail-under=80` in CI)
- Integration tests (opt-in via `RUN_INTEGRATION=1`) against Docker ArangoDB
- Golden snapshot tests for determinism validation
- CI: lint (ruff + mypy), test matrix (Python 3.10–3.13), integration on PRs

#### **4.7. Tool contract fidelity**

Fields in `docs/tool-contract/v1/request.schema.json` **must either be implemented** in `tool.py` / `AgenticSchemaAnalyzer` **or be explicitly marked deferred** in this PRD and in schema descriptions. Implemented: **`connection.verifyTls`** (maps to python-arango `verify_override`), **`analysisOptions.maxRepairAttempts`**, **`llm.systemPrompt`**, **`llm.promptVersion`** (participates in LLM cache key with the effective system prompt), **`domainContext`** (caller-supplied domain priors → `AgenticSchemaAnalyzer.domain_context`), **`analysisOptions.entityStrategy`** (`auto` | `collection` | `labels`, validated by the request schema in `tool.py` → `analyze_physical_schema(entity_strategy=…)`; see §3.4/§3.8), **`analysisOptions.detectForeignKeys`** / **`analysisOptions.sampleForeignKeyOverlap`** (booleans → `AgenticSchemaAnalyzer.detect_foreign_keys` / `sample_fk_overlap`; see §3.8/§6.2), **`analysisOptions.discoverTaxonomy`** / **`analysisOptions.measureKeyContainment`** (booleans → `AgenticSchemaAnalyzer.discover_taxonomy` / `measure_key_containment`; see §6.3), **`analysisOptions.measureDenormalization`** (boolean → `AgenticSchemaAnalyzer.measure_denormalization`; see §6.2), **`input.previousAnalysis`** (the pre-existing shared field, also required by `diff`, → `analyze_incremental`; the contract path to §3.13.5 fingerprint-continuity valid time; `--prior-run FILE` on the CLI), redaction modes (`analysisOptions.redaction`), **`analysisOptions.graphScope`** (→ `graph_scope`), **`analysisOptions.sampling`** / **`samplingSeed`** / **`propertySampleLimit`** (§3.4), **`analysisOptions.allowedValueLimit`** (§3.2), **`analysisOptions.nestedFieldDepth`** (§6.2), **`analysisOptions.declaredReferences`** (verified and merged by `declared_references.py`), **`analysisOptions.goldReference`** (§3.12.3), the run settings (`timeoutMs`, `sampleLimitPerCollection`, `includeSamplesInSnapshot`, `useCache`, `cache`, `cacheTtlSeconds`, `reviewThreshold`), and every `outputOptions` field (`includeSnapshot`, `includeSnapshotFingerprint`, `exportTarget`, `owlFormat`, and the `csi*` options of the CSI paragraphs in §6). Deferred: **`input.snapshot`** (the schema accepts it, but no operation reads it, so a request that sends it gets the same result as one that does not). Drift between schema and code undermines agent workflows that rely on the contract — e.g. these two FK options were read by `tool.py` but absent from the schema, so with `additionalProperties: false` a request setting them was rejected at validation and the feature was unreachable through the contract until the schema declared them. The two taxonomy options had the same gap through 0.23.0.

---

### **5. Architecture**

```
┌──────────────────────────────────────────────────────────┐
│   CLI       │  Tool API (run_tool)  │     MCP server     │
│  (cli.py)   │      (tool.py)        │   (mcp_server.py)  │
├──────────────────────────────────────────────────────────┤
│                  AgenticSchemaAnalyzer                   │
│                      (analyzer.py)                       │
├──────────┬──────────────┬───────────┬────────────────────┤
│ Snapshot │   Workflow   │  Baseline │  Reconciliation    │
│(snapshot)│  (workflow)  │ inference │  + LLM-output      │
│          │              │ (baseline)│  allowlist         │
│          │              │           │  (reconcile.py)    │
├──────────┤              ├───────────┴────────────────────┤
│          │  Providers   │  Detectors:                    │
│          │  (providers/)│  • shardingProfile  (0.5.0)    │
│          │              │  • multitenancy     (0.6.0)    │
│          │              │  • shardFamilies    (0.6.0)    │
│          │              │  • tenantScope      (0.4.0)    │
│          │              │  • statistics, reconcile…      │
├──────────┴──────────────┴────────────────────────────────┤
│   ConceptualSchema │ PhysicalMapping │ Cache + Validation │
│   (conceptual.py)  │  (mapping.py)   │ (cache, validation)│
├──────────────────────────────────────────────────────────┤
│       Exports: docs / cypher / sparql / owl / csi        │
│     (docs.py / exports.py / owl_export.py / csi/)        │
└──────────────────────────────────────────────────────────┘
```

The CLI, the in-process `run_tool` API, and the MCP server are all
peers that funnel into the same `AgenticSchemaAnalyzer` and the same v1
contract. Operator-side hardening (`SCHEMA_ANALYZER_ALLOWED_HOSTS`,
`SCHEMA_ANALYZER_CACHE_ROOT`) applies uniformly to every entrypoint
because it is enforced inside `tool.py` / `cache.py`, not at the
adapter.

---

### **6. Roadmap**

> Items below were originally scoped post-0.1. Several have shipped since;
> each shipped bullet is annotated with the release that introduced it.
> Unannotated bullets remain future work.
>
> **Shipped in 0.7.0** (annotated inline below): VCI detection +
> `vci`/`vciCandidate` mapping annotation (§6.1/§6.2); RDF-topology (RPT)
> detection + `TRIPLE` mapping-style annotation (§6.1/§6.2); richer OWL —
> `rdfs:subClassOf`, functional/inverse-functional characteristics, observed
> cardinality, `owl:inverseOf`, and JSON-LD export (§6.3); SPARQL export target
> and a Cypher resolution adapter (§6.4); `diff` and `resolve` v1 tool-contract
> operations; element-level `source` provenance and `diff_analyses` (§3.13);
> structural/grounding quality metrics + `healthScore` (§3.12.3); LLM-egress
> redaction (§4.3). **Shipped in 0.8.0**: MCP SSE / streamable-http remote
> transport with bearer-token auth (§3.11); confidence calibration from eval
> feedback (§6.5); SPARQL `datatypeProperties` export (§6.4). **Shipped in
> 0.9.0**: GraphRAG template detection (§6.2, `metadata.graphRag`); gold-standard
> comparison + metric history (§3.12.3); Conceptual Schema Interchange (CSI) v1
> (`to_csi`/`from_csi` + `csi` op) for interop with a forward relational→graph
> tool; named-graph membership annotation (`metadata.graphMembership` +
> per-entry `graphs`) and optional `graphScope` analysis scoping. Still future:
> SPARQL/SQL *query generation* (§6.4) and OWL reasoner integration (§6.3).

**CSI conceptual naming (CDF CC-12) — _shipped_.** The CSI export applies OWL
naming to the **conceptual** layer by default (`to_csi(owl_naming=True)`): entity
names become singular PascalCase, and property and relationship names lowerCamel.
Physical collection/field names are never renamed; each renamed conceptual
property records its stored realization at
`arangoPhysicalMapping.entities.<E>.properties.<name>`, or
`arangoPhysicalMapping.relationships.<R>.properties.<name>` for a relationship
property (`field`, or `path` for a value inside a nested object), so a transpiler can
resolve conceptual → physical names. `validate_csi` enforces the naming contract
unless `naming=False`, and `to_csi` accepts override maps for irregular singulars.
When two different names would become one (entities `user` and `users` → `User`,
properties `account_id` and `accountId` → `accountId`, likewise relationships and
mapping-only keys), `to_csi` raises `INVALID_REQUEST` naming them and the options that
resolve it (`entity_overrides` / `property_overrides`, or `owl_naming=False`; through
the tool, `outputOptions.csiEntityOverrides` / `csiPropertyOverrides` /
`csiOwlNaming`), rather than drop one. Override values must themselves be CC-12 names,
and overrides cannot be combined with `owl_naming=False`.
**Implementation**: `csi/naming.py` (`apply_owl_naming`), `csi/__init__.py`
(`to_csi` / `validate_csi`).

**CSI 1.1: nested values and strict property mappings (issue #33) — _shipped_.** A
property mapping names where a value is stored. `field` is one literal attribute
name, dots included (`"address.city"` is a single top-level attribute). `path` is a
non-empty list, one name per level (`["address", "city"]`), for a value inside a
nested object; each segment is 1-256 characters with no control character, backtick
or backslash, and may itself contain a dot. A mapping carries at most one of the
two; with neither, the property name is the attribute. A document that uses `path`
declares `csiVersion` `"1.1"`, and only then: `to_csi` writes `"1"` otherwise, so an
analyzer upgrade never breaks a reader that accepts only `"1"`, and a `"1"` document
must not carry `path` at all. An **entity** property mapping is strict: besides
`field` / `path` it may hold only `type`, `indexed`, `unique`, `required`, `role`,
`sentinelValues`, `numericLike`, `sampleValues`, or a key starting with `x-`
(`to_csi` keeps any other key as `x-<key>` rather than drop it), because an ignored
location key is how a reader answers from the wrong field. Relationship property
mappings and the rest of the document keep the additive rule. Names the analyzer
left unresolved (see §6.2 nested-object fields) travel in
`provenance.unresolvedFieldLocations`. `from_csi` accepts both versions and
round-trips `path`. The reader side is arango-sparql-py#84; r2g vendors the schema.
**Implementation**: `csi/v1/csi.schema.json` (`$defs/PropertyMapping`, the `allOf`
version rule), `csi/__init__.py` (`_settle_property_mappings`), `csi/naming.py`.

**CSI 1.2: attributes that hold a list (contextual-data-fabric #220) — _shipped_.** An
entity property mapping may carry `multiValued: true`: its attribute holds a list, and
each element is one value of the property (one triple per element). `type` keeps naming
the type of one element. A document that uses `multiValued` declares `csiVersion`
`"1.2"`, and only then (1.2 includes 1.1's `path`): a reader of 1 or 1.1 would ignore
the key and bind the whole list as one value, so the schema refuses the key in a `"1"`
or `"1.1"` document. `to_csi` writes the lowest version a document needs. The marker
comes from the sample (§6.2, list-valued attributes); a consumer reads it per
attribute, so equality on every other attribute stays index-friendly. The reader side
is arango-sparql-py (`phys:multiValued` / `multiValued`). **Implementation**:
`csi/v1/csi.schema.json` (`multiValued`, the second `allOf` rule),
`csi/__init__.py` (`_csi_version_for`).

**CSI 1.3: stored geometries and embeddings (issue #45).** An entity property mapping may
carry two more keys. A reader needs them to answer a geospatial or vector search.
- **`geometry`** says how a geometry is stored: `encoding` (required: `geojson`, `wkt`,
  `latLonPair`, or `lonLatArray` for a bare `[longitude, latitude]`), `model` (`geography`,
  the default, or `planar`) and `srid` (an integer, default 4326). A `latLonPair` names its
  two attributes in `fields`, latitude first, each one literal name or a list with one name
  per level; its property mapping has no `field` or `path`. No other encoding has `fields`.
  A `latLonPair` or `lonLatArray` cannot also be `multiValued`.
- **`embedding`** says the attribute holds a vector, with every part optional: `of` (another
  mapped property of the same entity, the one the vectors were made from), `space` (the
  consumer's name for the model), `metric` (`cosine`, `l2` or `innerProduct`), `dimensions`
  (a positive integer) and `index` (the vector index's name).

Either object may also hold keys starting with `x-`; any other key is refused. A document
that uses either key declares `csiVersion` `"1.3"`, and only then (1.3 includes 1.1's
`path` and 1.2's `multiValued`): the schema refuses both keys in an earlier version. The
rule covers entity property mappings only, as for `multiValued`. `validate_csi` checks all
of the above, and `to_csi` refuses (`INVALID_REQUEST`) a mapping that breaks it. OWL naming
renames `of` with the property it names, and adds no `field` to a `latLonPair`. For mapping
ids, the location of a `latLonPair` is its two `fields`. `from_csi` keeps both keys.

The analyzer does not detect either key yet: `to_csi` writes the ones a mapping already
has, from `from_csi` or from a person. It never takes them from an LLM's answer, where a
wrong guess would swap the axes or search the wrong text without an error; such a key is
kept as `x-geometry` / `x-embedding`, which readers ignore. The OWL, JSON-LD and Cypher
exports do not carry the two keys. Detection from geo and vector indexes follows once
contextual-data-fabric reads 1.3. The reader is arango-sparql-py 0.18.0.
**Implementation**: `csi/v1/csi.schema.json` (`$defs/Geometry`, `$defs/Embedding`, the
third `allOf` rule), `csi/__init__.py`, `csi/naming.py`, `csi/id_carry.py`.

**CSI relational mappings and mapping ids (issue #42) — _shipped_.** Additive on every
CSI version; `csiVersion` is unchanged. **Relational source:** an entity mapping, and a
relationship mapping read from a join table, may carry `relation`
(`{kind: "table"|"view", schema?, name}`) and `columns` (`[{name, sqlType, nullable?}]`),
so a consumer can name the table and SQL types without reading R2RML. No new `style`
is added, and the two keys travel with or without a publisher. **Mapping ids:** given a
publisher URI (`to_csi(publisher_uri=...)`, tool `outputOptions.csiPublisherUri`, or
`metadata.publisherUri` kept by `from_csi`), `to_csi` records
`provenance.publisher.uri` and gives every entity and relationship mapping an `id`,
every property mapping a `propertyIds` entry (beside `properties`, which stays strict)
and every lifted foreign-key `reference` an `id`. A conceptual relationship with neither
a physical mapping nor a `reference` is not a mapping entry and gets no id. The URI is
an absolute http(s) URI without query or fragment, and is the namespace of **one**
published CSI document: the publisher gives each document its own, so no two documents
share an id. Ids are minted from conceptual names only when missing; an id already present
is never replaced. An id is stable across a `from_csi` round trip. `from_csi` also keeps
the document's source and direction, as `metadata.csiSource` when the source is not the
analyzer's own and `metadata.csiDirection` when it is `forward`; `to_csi` writes them
again unless the caller passes others. `producer` is not kept, because it names the tool
that writes the document. **Ids follow the physical location (#52):** given `previous`
(`to_csi(previous=…)`, tool
`outputOptions.csiPrevious`) published under the URI of this export, an entry at the same
physical location keeps its id there, whatever it is now called. Locations: an entity's
`relation` (`kind`, `schema`, `name`), else its `collectionName` with the `LABEL`
(`typeField`/`typeValue`) or `LABELS` (`labelsField`/`labelValue`) discriminator; a
relationship's `relation`, else its `edgeCollectionName` with `typeField`/`typeValue` for
`GENERIC_WITH_TYPE`; a property's `path`, else `field`, else the stored attribute its key
names (CSI 1.1: with neither, the key is the attribute name; OWL naming records `field`
whenever it renames, so a new key without a `field` is a different attribute), or on a
relational entry the column whose `property` names it (no such column, no match); a foreign-key
`reference`'s `fromCollection`, `fromFields`, `toCollection`, `toKeyFields`, in order. An
unmatched entry is minted, but never with an id `previous` used or another entry carries:
it gets `<id>/<n>`, the smallest free `n >= 2` (a name is percent-encoded, so no
name-built id contains that `/`; r2g's mirror must allocate the same way). Refused
(`INVALID_REQUEST`), carrying nothing: two entries on either side sharing a location the
other side has, an entry whose id differs from its location's old one, a `previous` with
invalid ids, and a `previous` whose `provenance.source` differs: a different `kind` or
`ref`, or a `kind` or `ref` stated on one side only. **Source continuity:** a publisher URI names
one document's namespace, not a database; passing `previous` with this export's URI is
the caller's attestation that it is the immediate predecessor publication. When both
documents state `source.ref`, that is checked too. When neither does (the analyzer's
default), a wrong `previous` published under the same URI cannot be detected from the
documents. `source.fingerprint` is not used: it hashes the schema snapshot and changes
with any schema change, so it names a state, not a source. A `previous` under another
URI carries and reserves nothing (a deliberate publisher move). Only the immediately
previous document is consulted: there is no id registry, so an id retired two
publications back can be minted again. A relationship with no mapping entry getting an
id is #53.
`id` and `propertyIds` on a mapping entry, and `id` on a foreign-key `reference`, are
reserved for mapping ids; `to_csi` refuses an analysis that uses them otherwise. **Alias:** with a
publisher URI, `to_csi` also writes `physicalMapping`, equal to `arangoPhysicalMapping`,
which stays required for v1 readers; without one the output is byte-identical to earlier
releases, except that an analysis using the reserved keys above is refused. **Refusals:** `validate_csi` requires, once any id is present, a publisher,
complete coverage, ids under the publisher, no duplicates, `propertyIds` keys equal to
`properties` keys and equal alias copies. `to_csi` runs the same check before it returns
and raises `SchemaAnalyzerError` (`INVALID_REQUEST`) rather than write a document that
fails it: ids carried from another publisher are refused (both URIs named), not
re-minted, and a `propertyIds` entry whose property was removed is refused, not dropped.
A malformed publisher URI is refused the same way, naming its field; an explicit URI and
`metadata.publisherUri` are both checked, and when both are given they must be equal. To move
a document to a new publisher on purpose, remove its mapping ids and `metadata.publisherUri`,
then supply the new URI. Producers (RSA,
r2g `export-csi`) emit these keys in their own repositories. **Implementation**:
`csi/v1/csi.schema.json` (`$defs/MappingId`, `PropertyIds`, `RelationalSource`,
`RelationalColumn`, `physicalMapping`), `csi/__init__.py` (`to_csi`, `_mint_mapping_ids`,
`_identity_issues`, `from_csi`), `csi/naming.py` (`propertyIds` follow renames),
`tool.py` (`csiPublisherUri`).

**CSI column-to-property reference (issue #42 follow-up) — _shipped_ (0.23.0).** Additive on
every CSI version; `csiVersion` is unchanged. A `columns[]` entry on an entity or
relationship mapping may carry `property`: the key in the sibling `properties` that the
column feeds, under its final conceptual name. `name` stays the physical SQL column, so
a reader follows a renamed column (`cust_full_name` → `fullName`) without matching names.
The reference needs no publisher; with one, the property's mapping id is
`propertyIds[property]`, so a column carries no id of its own. OWL naming renames the
reference together with the property key and its `propertyIds` entry; the column name,
`sqlType` and every id are kept. One column per property: at most one column of a
mapping may name a given property, because several columns feeding one property are a
multi-source value, which this reference does not represent. A producer sets `property` only when the column alone feeds that one
property, and omits it for a computed, multi-source or otherwise ambiguous value; it
never infers the link from `field` equal to the column name. `to_csi` passes `property`
through and never fills it in. `validate_csi` refuses, and `to_csi` raises
`INVALID_REQUEST` for, a `property` naming no key in `properties` or one another column
of the mapping already names. OWL naming that would give two properties of one entity
the same name (`full_name`, `FullName` → `fullName`) is refused by the CC-12 name-clash
rule above, before any rename reaches the mapping or its columns, so two columns are never
pointed at one surviving property. This is the shared
contract for RSA and r2g `export-csi`, which emit it in their own repositories and never
infer it from names; r2g's schema copy follows a release. Confirmed by the maintainer on
PR #81: the field is `property`, it names a key of the sibling `properties`, its identity
is `propertyIds[property]` with no second id, and one column per property. The link from
a column to an ontology-term IRI is a separate contract, not this field. **Implementation**: `csi/v1/csi.schema.json` (`RelationalColumn.property`),
`csi/__init__.py` (`_relational_reference_issues`, `to_csi`, `validate_csi`),
`csi/naming.py` (references follow renames; name collisions refused),
`tests/test_csi_column_property.py`.

**Relationship type uniqueness (issue #53).** Each published CSI document must contain
at most one conceptual relationship row for each relationship type.

During LLM analysis normalization, multiple rows sharing a relationship type are
consolidated into one conceptual relationship. If their source or target endpoints
disagree, the corresponding endpoint is represented as `Any`, following the existing
baseline convention. The analysis records a warning identifying the original endpoint
pairs and the information generalized.

The same normalization applies when the analyzer reuses an analysis produced by an
earlier release or uses it as the basis for incremental analysis. An analysis that
cannot be normalized is not reused; the analyzer falls back to a fresh full analysis.
Direct calls to `refresh_statistics` with an analysis that cannot be normalized raise
`VALIDATION_ERROR`; the full-analysis fallback applies to the analyzer's incremental
workflow.

Physical relationship mappings and their underlying edge information remain preserved.

Other relationship fields are consolidated by presence. When repeated rows supply
matching `description` or `reference` values, the value is preserved. When only one row
supplies a `description` or `reference`, that value is preserved in the merged
relationship; a row that omits the field does not compete with it. When supplied values
conflict, the merge is refused with `VALIDATION_ERROR`. Properties continue to merge by
name, and conflicting definitions of one property are refused. This is analyzer-time
normalization of an analysis; it is separate from, and does not relax, the strict CSI
relationship-type uniqueness validation below.

Direct CSI validation and export continue to reject duplicate relationship types. Older
CSI documents remain readable, and previous documents remain subject to the existing
identity carry-forward rules. **Implementation**: `conceptual.py:38`
(`_merge_repeated_relationship_types`), `csi/__init__.py:848`
(`_relationship_uniqueness_issues`), `csi/__init__.py:336` (`to_csi` refuses duplicate
types), `csi/__init__.py:883` (`validate_csi`), `tests/test_relationship_type_merge.py:136`
(agreeing description kept), `tests/test_relationship_type_merge.py:141` (conflicting
descriptions refused), `tests/test_relationship_type_merge.py:155` (description or
reference given by one row kept), `tests/test_relationship_type_merge.py:163` (properties
merge by name), `tests/test_relationship_uniqueness.py:91` (`validate_csi`),
`tests/test_relationship_uniqueness.py:101` (`to_csi`), `tests/test_relationship_uniqueness.py:142`
(older documents readable), `conceptual.py:75-79` (disagreeing endpoints become
`Any`), `conceptual.py:88-102` (warning in `metadata.warnings`),
`tests/test_relationship_type_merge.py:78` and `:93` (endpoints generalized, warning),
`analyzer.py:710-720` (cached analysis that cannot be merged is ignored),
`analyzer.py:931-936` (incremental prior that cannot be merged is re-analyzed),
`incremental.py:157` (`revalidated_copy` merges the prior), `incremental.py:204`
(`refresh_statistics` uses it), `tests/test_relationship_type_merge.py:385`, `:397`,
`:431`, `:448` and `:456` (cached reuse, incremental, `refresh_statistics` refusal).

#### **6.1. Additional Mapping Styles**
- `TRIPLE` — _Shipped in 0.7.0_ as an additive annotation
  (`physicalMapping[*].triple = {"style":"TRIPLE"}` + `tripleCandidate`) driven
  by RPT detection (`schema_analyzer/rdf_topology.py`); the native style is
  preserved alongside. For RDF-style schemas with `_triples` collections and
  `rdf:type` edges.
- `VCI` — _Shipped in 0.7.0_ as an additive annotation
  (`physicalMapping.relationships[*].vci` + `vciCandidate`,
  `schema_analyzer/vci.py`). For Vertex-Centric Index optimization patterns
  (denormalized properties on edges).

#### **6.2. Enhanced Pattern Detection**
- **Foreign-key inference (relationships carried by scalar attributes).**
  _Shipped._ ArangoDB enforces no referential constraint, so a relationship
  persisted as `Album.ArtistId → Artist._key` is invisible to edge-collection
  introspection. `schema_analyzer/fk_inference.py` (`infer_foreign_keys`) detects
  these: name-convention candidate generation (snake_case / camelCase / `_id`-shaped
  values that name their target collection), type-compatibility gating, composite-key
  folding, dedup, and a per-candidate confidence with an `evidence[]` list, governed
  by `InferenceOptions` (defaults in `defaults.py`). A reference may target any
  **single-column candidate key** of the foreign collection — its `_key` **or** a
  single-column unique-indexed field (a natural key landed from a relational source),
  the latter ranked one notch lower; uniqueness supplies the many-to-one direction, so
  a non-unique field is never a target, and composite unique constraints stay out of the
  single-column path. (Converged with `relational-schema-analyzer`, which targets PK or
  UNIQUE the same way.)
  Name matching tries the exact collection name first. Only when no collection has it
  does it accept one behind a known role or copy prefix (`dim`, `fact`, `stg`, `ref`,
  `lkp`, `old`, `new`, `legacy`, `v1`, `v2`, …; camelCase too). It prefers the source's
  own copy, then a `dim` / `ref` / `lkp` collection. A prefixed match scores 0.1 lower,
  and its evidence names the prefix. A copy of a schema (`old` / `new`, `legacy`, `vN`,
  `stg` / `raw` / `src`) refers within itself: when a collection in the source's own
  copy holds the key, the other copies' collections are dropped. A key only another copy
  holds keeps its link. (Ports of relational-schema-analyzer #79 / #81.)
  Value-containment sampling is
  **off by default**; when enabled it delegates to `ArangoValueSampler`
  (`schema_analyzer/fk_sampler.py`) — one bounded AQL containment probe per candidate,
  and a second that ignores case and surrounding spaces when the first is not conclusive,
  under a hard `FK_MAX_PROBES` budget, surfacing `metadata.foreignKeyStatus =
  "degraded"` with the count of unprobed candidates rather than truncating silently
  (the §3.4 transparency rule). Detection is deterministic, read-only, and
  LLM-independent; each confirmed reference is emitted as a `FOREIGN_KEY` mapping (§3.3).
- **Declared references.** _Shipped in 0.15.0._ A caller can declare a reference carried
  by a document attribute (`chunks.document_id` → `documents._key`) through
  `analysisOptions.declaredReferences`, `AgenticSchemaAnalyzer(declared_references=...)`
  or `analyze --declared-references FILE`. Each one is checked against the live database:
  every non-null value must resolve in the target, compared strictly, with numeric ids
  cast to match string keys. A declaration that does not hold, names a collection that is
  not mapped as a whole-collection (`COLLECTION`) entity, or has no non-null values fails
  the analysis with `INVALID_ARGUMENT`, and nothing is merged. An admitted one is written
  as a `FOREIGN_KEY` relationship with `method: "declared"`, outranks an inferred
  relationship for the same reference and keeps its name. Status is in
  `metadata.declaredReferenceStatus`. **Implementation**: `declared_references.py`
  (`apply_reference_overlay`).
- **Secondary labels.** _Shipped in 0.15.0._ When nodes carry a list of labels, the labels
  beside the first are classified. One on every node of a primary label is an alias and
  joins the entity's `labels`. One on some nodes of exactly one primary is a subtype:
  recorded in `partialLabels` and proposed as `rdfs:subClassOf`
  (`method: "secondary_label"`). One on nodes of two or more primaries is recorded in
  `facetLabels` and never proposed as a subtype. A label that is itself some node's
  primary label is not proposed as a subtype. **Implementation**: `baseline.py`
  (`_apply_secondary_labels`).
- RPT (RDF Topology) detection: `_triples` collections, `rdf:type` edges — _Shipped in
  0.7.0_ as `metadata.rdfTopology` and the additive `TRIPLE` annotation (§6.1,
  `schema_analyzer/rdf_topology.py`).
- GraphRAG template matching — _Shipped in 0.9.0_ as `metadata.graphRag`
  (`schema_analyzer/graphrag.py`): brand-agnostic detection of text chunks
  (embedding/vector fields) + extracted entities + similarity / mention edges +
  vector indexes, with a low/medium/high confidence and per-entry
  `graphRagRole`. Complements the Autograph product detector.
- **Geo index flag (issue #45).** An `indexes` entry of type `geo` carries `geoJson`, true or
  false, as the database reports it. ArangoDB uses an index made with `geoJson: false` (the
  default) for a GeoJSON attribute too and returns no rows, and for a
  `[longitude, latitude]` array it swaps the axes, so a consumer must see the flag before it
  picks the index. The value always comes from the database, also when an LLM wrote the
  mapping. An entry without the key means the flag is not known, never that it is false.
  **Implementation**: `baseline.py` (`_extract_indexes_for_mapping`,
  `mark_geo_index_flags`).
- **Vertex-Centric Index (VCI) detection.** _Shipped in 0.7.0_; the measured
  duplication fraction in 0.24.0. Identify VCI usage on edge
  collections and surface it as a first-class signal on the physical
  mapping (beyond today's per-index `vci=true` flag). Two complementary
  signals:
  - **Index-level:** edge collections carrying `persistent` indexes
    rooted at `_from` / `_to` plus one or more discriminator fields
    (e.g. `[_from, type]`, `[_to, type, validFrom]`). Report which
    fields participate, whether the index is `unique` / `sparse`, and
    classify the access pattern (`out-edge`, `in-edge`, `both`).

    An index whose trailing fields include an array expansion (`[*]`) is
    not a traversal-safe VCI: a persistent index stores one entry per
    element and a traversal scans all of them, so it returns each edge
    once per element with no error. Such an index is reported with
    `traversalSafe: false`, risk `ARRAY_EXPANSION_DUPLICATES_TRAVERSAL_ROWS`
    and its `[*]` fields under `arrayExpandedFields` (not
    `discriminatorFields`), is named in `metadata.vci.warnings`, does not
    count toward the access pattern (`accessPattern` names only directions
    covered by traversal-safe indexes, and is omitted when there are none),
    and never makes a relationship a `vciCandidate` on its own. It remains
    correct for pattern-match lookups on the edge collection. Integer
    trailing fields (e.g. bitmask label columns) are not flagged, because
    the schema cannot show they are bitmasks. **Implementation:**
    `schema_analyzer/vci.py` (`_index_level_vci`, `detect_vci`);
    `tests/test_vci.py`.
  - **Schema-level:** edge attributes that duplicate properties from
    their endpoint vertices (denormalisation for VCI lookups). Report
    the duplicated field, source vertex collection, and duplication
    fraction. Emit the candidate `VCI` mapping style alongside the
    underlying `DEDICATED_COLLECTION` / `GENERIC_WITH_TYPE` mapping
    so consumers (transpilers, planners) can choose the optimised
    traversal.

    Detection is snapshot-only: a field qualifies when the edge and an
    endpoint vertex collection both carry it. A shared name is not a
    copy (`name`, `createdAt`), so the **duplication fraction** is
    measured against the data, and only on request
    (`analysisOptions.measureDenormalization`, off by default, for the
    same cross-collection cost reason as foreign-key sampling). For each
    duplicated field, endpoint vertex collection and side (`_from` /
    `_to`), it reads up to 100 edges holding a non-null value and counts
    those whose value equals the same field on the vertex they point to.
    It reports `duplication: [{sourceCollection, endpoint, sampledEdges,
    matchingEdges, duplicationFraction}]` on the `duplicatedFields`
    entry. `duplicationFraction` is absent when no sampled edge held the
    field. At most 64 probes run per analysis.
    `metadata.vci.denormalizationStatus` carries the accounting and says
    `degraded` when the budget ran out or a probe failed.
    **Implementation:** `schema_analyzer/vci.py`
    (`_denormalized_fields`, `measure_denormalization`);
    `analyzer.py` (`_measure_denormalization`);
    `tests/test_vci_duplication.py`,
    `tests/integration/test_vci_duplication_live.py`.
- **Sharding-pattern detection.** _Shipped in 0.5.0_ — see
  `schema_analyzer/sharding_profile.py` and CHANGELOG 0.5.0. Inspects
  `db.properties()`,
  per-collection `properties()` (`numberOfShards`, `shardKeys`,
  `shardingStrategy`, `replicationFactor`,
  `distributeShardsLike`, `smartGraphAttribute`, `isSmart`,
  `isDisjoint`, `isSatellite`), and named-graph metadata to classify the
  deployment style and emit a top-level `metadata.shardingProfile`:
  - **`OneShard`** — database-level `sharding == "single"` (or every
    user collection has `numberOfShards == 1` and shares the same
    `distributeShardsLike` leader). Report the leader collection.
  - **`SmartGraph`** — named graph with `isSmart == true` and a
    non-empty `smartGraphAttribute`; vertex collections share the
    smart attribute as their shard key. Report the smart attribute,
    member vertex/edge collections, and the named graph(s) that
    define the smart family.
  - **`DisjointSmartGraph`** — SmartGraph with `isDisjoint == true`
    (tenant-sharding pattern: cross-tenant traversal is forbidden by
    construction). Report the disjoint shard key in addition to the
    smart attribute, and flag the graph as a tenancy boundary so
    multitenancy detection (below) can consume it.
  - **`SatelliteGraph`** — every user collection has
    `replicationFactor == "satellite"` (or `isSatellite == true`),
    typically used for meta-graph / ontology / reference data that
    must be co-located with every shard. Report which collections are
    satellites and which named graphs reference them.
  - **`Sharded` (default)** — none of the above; standard
    hash-sharded collections. Report `shardKeys` and
    `numberOfShards` per collection.
  Detection must be read-only and must not require admin privileges
  beyond what `snapshot_physical_schema` already needs; missing fields
  (older ArangoDB versions, restricted users) degrade to `Sharded`
  with a `metadata.shardingProfileStatus` of `"degraded"` and a
  human-readable reason.
- **Multitenancy detection.** _Shipped in 0.6.0_ as
  `metadata.multitenancy` — see `schema_analyzer/multitenancy.py`.
  Companion `physicalMapping.entities[*].tenantScope` annotator +
  `metadata.tenantScopeReport` shipped in 0.4.0
  (`schema_analyzer/tenant_scope.py`). Determines whether the physical
  schema
  encodes multitenancy and, if so, how. Emit
  `metadata.multitenancy` with:
  - `style` ∈ {`none`, `disjoint_smartgraph`, `shard_key`,
    `discriminator_field`, `collection_per_tenant`,
    `database_per_tenant`}
  - `tenantKey` — the property name(s) that identify a tenant
    (e.g. `tenantId`, `org_id`, `accountId`)
  - `tenantKeyCollections` — collections in which the tenant key
    appears, with coverage (`fraction` of documents that carry the
    key) and cardinality (distinct tenant value count, capped)
  - `physicalEnforcement` — whether tenancy is enforced by the
    physical layout (`disjoint_smartgraph`, `shard_key`,
    `collection_per_tenant`, `database_per_tenant`) or only by
    convention (`discriminator_field`)
  - `evidence` — the signals that drove the classification
    (e.g. shard-key match, smart-attribute match, naming pattern,
    high-coverage discriminator)
  Detection layers on the sharding profile above:
  - **Disjoint SmartGraph multitenancy.** When
    `shardingProfile.style == "DisjointSmartGraph"`, the smart /
    disjoint attribute is the tenant key and `physicalEnforcement` is
    `true`. This is the canonical ArangoDB tenant-sharding pattern.
  - **Shard-key multitenancy.** When non-disjoint collections share a
    `shardKeys` value such as `["tenantId"]` (or
    `distributeShardsLike` follows a leader that does), report the
    shard key as the tenant key with `physicalEnforcement = true`.
  - **Discriminator-field multitenancy.** When a property such as
    `tenantId` / `org_id` / `accountId` appears with high coverage
    (`≥ MIN_TENANT_FIELD_COVERAGE_FRACTION`) across many collections
    but is not a shard key, classify as `discriminator_field` with
    `physicalEnforcement = false` and warn that tenancy is convention
    only.
  - **Collection-per-tenant.** When collection naming follows a
    repeated `<base>__<tenant>` / `<tenant>_<base>` pattern across a
    consistent set of bases (at least `MIN_TENANT_SHARED_BASES`, default 2,
    each shared by several tenants, where a tenant is a name that has more than
    half of the shared bases), report the inferred base set, the
    extracted tenant identifiers, and `physicalEnforcement = true`.
  - **Database-per-tenant.** Out of scope for a single-database
    snapshot, but the analyzer should mark the result as
    `style: "unknown_single_db"` when the snapshot scope is a single
    database that itself looks tenant-named (e.g. matches a known
    tenant naming pattern), so a higher-level orchestrator can
    aggregate across databases.
  Tunables (e.g. `MIN_TENANT_FIELD_COVERAGE_FRACTION`,
  `MAX_TENANT_DISTINCT_VALUES`, `MIN_TENANT_SHARED_BASES`) live in `defaults.py`. Detection must
  be deterministic and must not depend on LLM output, though the LLM
  layer may enrich the human-readable description.
- **Shard-family detection.** _Shipped in 0.6.0_ as
  `physicalMapping.shardFamilies` — see
  `schema_analyzer/shard_families.py`. Some schemas encode a per-source /
  per-repository / per-stream dimension by duplicating structurally
  identical collections keyed on that dimension (e.g.
  `IBEX_Documents`, `MAROCCHINO_Documents`, `MOR1KX_Documents`,
  `OR1200_Documents` — four collections, one logical entity from a
  consumer's perspective). Emit
  `physicalMapping.shardFamilies[]` grouping these together:
  - `name` — family label derived from the common suffix (e.g.
    `"Document"`).
  - `suffix` — the common name suffix (`"Document"`,
    `"_Golden_Entities"`, …), ≥ `MIN_SHARD_FAMILY_SUFFIX_LEN`
    characters, ending on a capital-letter boundary.
  - `members[]` — one entry per member with
    `{entity, collectionName, discriminatorValue}`.
  - `sharedProperties[]` — the property set common to all members.
  - `discriminator` — `{source: "field", field: "<name>"}` when a
    matching field (default `repo`, `source`, `stream` or `upstream`, configurable via
    `SHARD_FAMILY_DISCRIMINATOR_FIELDS`) exists on the member
    collections; `{source: "collection_prefix"}` otherwise.

  Detection is deterministic: bucket conceptual entities by the hash
  of their sorted property names; within each bucket, confirm a
  common suffix of at least `MIN_SHARD_FAMILY_SUFFIX_LEN`. Buckets of
  size < `MIN_SHARD_FAMILY_SIZE` are skipped. This is explicitly
  **not** multi-tenancy (structural duplication, not per-customer
  isolation) and layers independently of `metadata.multitenancy`.
  Downstream consumers (e.g. NL→Cypher prompt builders) use the
  family grouping to emit UNION-aware guidance instead of silently
  picking one member. Tunables
  (`MIN_SHARD_FAMILY_SIZE`,
  `MIN_SHARD_FAMILY_SUFFIX_LEN`,
  `SHARD_FAMILY_DISCRIMINATOR_FIELDS`) live in `defaults.py`.
- **Nested-object fields (issue #33).** _Shipped._ Opt-in
  `analysisOptions.nestedFieldDepth` (1-5; default 0 keeps top-level-only sampling
  and unchanged output) reads a small document sample whole (§3.4) and walks object-valued
  fields to that depth. The analyzer decides once, at analysis time, whether each
  dotted name is a value inside a nested object (mapped with `path`) or one literal
  attribute (mapped with `field`); a literal dotted name takes no index information,
  because an ArangoDB index on `a.b` means the nested attribute. The same rule settles
  LLM-written mappings. **Flag, don't guess:** a dotted name one collection holds in
  two shapes (a top-level attribute and a nested value, or two nestings) gets no
  mapping and no conceptual property, and is reported under
  `metadata.nestedFields.conflicts` (and CSI `provenance.unresolvedFieldLocations`)
  for a person to settle. Lists of objects partway along a path are not walked yet
  and are reported under `arraysSkipped`. The depth is part of the snapshot
  fingerprint, and nested names are masked by `redaction.maskFieldNames`.
  **Implementation**: `nested_fields.py`, `snapshot.py`
  (`_add_nested_fields`), `baseline.py` (`_extract_properties`,
  `_build_property_mapping`), `enrichment.py` (`_apply_nested_fields`).
- **List-valued attributes (contextual-data-fabric #220).** _Shipped._ The property
  sample records, per collection, the top-level attributes some sampled document holds
  as an array of scalars, an empty array included (`observed_fields.list_fields`,
  written only when there is one). After the baseline or the LLM has written the
  mapping, each property mapping that reads such an attribute (by `field`, or by its
  name) gets `multiValued: true`, and so does the conceptual property of that name;
  `type` still names one element. A conceptual property that reads such an attribute but
  has no mapping entry gets one (`field` and `multiValued`), because a reader looks
  there. Not marked: an attribute some sampled document holds as an array containing an object or an array (no comparable elements; nested lists
  are §6.2's `arraysSkipped`), an attribute a geo or vector index covers (one point,
  one embedding), and a value inside a nested object (`path`). A scalar in one document
  and a list in another is marked: a scalar reads as a one-element list. It is a
  sample (the §3.4 counting pass, up to `PROPERTY_SAMPLE_LIMIT` documents per
  collection): an attribute that holds a list only outside the sample is not marked, and a reader then binds its arrays whole.
  The OWL and JSON-LD exports write `phys:multiValued "true"` on the datatype property
  (one entity holding a list is enough), and the SPARQL export sets
  `datatypeProperties[].multiValued`. `list_fields` is masked by
  `redaction.maskFieldNames`. **Implementation**: `list_values.py`, `snapshot.py`
  (`_COUNT_ATTRIBUTES`), `enrichment.py` (`_apply_list_values`), `owl_export.py`,
  `exports.py`.

#### **6.3. Richer OWL Support**
- Class hierarchies (`rdfs:subClassOf`):
  - **export** (Turtle + JSON-LD) — _Shipped in 0.7.0_ (`owl_export.py::_subclass_edges`, sourced from shard families and `subClassOfProposals`).
  - **discovery** — _Shipped_ via `schema_analyzer/taxonomy.py`, delegated to the
    paradigm-neutral `conceptual-taxonomy` library (optional dependency; absent → no
    abstraction discovery, not failure). The adapter supplies the two ArangoDB-specific
    inputs — discriminator enumerations from `LABEL` mappings (`build_discriminators`)
    and `_key`-containment ratios measured against the live database
    (`measure_key_containment`) — and folds returned proposals in additively
    (`merge_into_analysis`), synthesizing abstract classes that carry no
    `physicalMapping` entry by design. Shard-family members are excluded so structural
    duplication is not mistaken for subsumption. Containment measurement is opt-in for
    the same cross-collection cost reason FK probing is (`metadata.taxonomyStatus`).
    Both are off by default and reachable through the tool contract as
    `analysisOptions.discoverTaxonomy` and `analysisOptions.measureKeyContainment`
    (§4.7). `metadata.taxonomyStatus` is
    `degraded` when containment was only partly measured: the limit on collection pairs
    (`MAX_CONTAINMENT_PROBES`) ran out, or a query failed. It then counts the pairs in
    `unmeasured` and the failed queries in `failed`.
- Property characteristics (`owl:FunctionalProperty`, `owl:InverseFunctionalProperty`,
  `owl:inverseOf`) — _Shipped in 0.7.0_.
- Cardinality constraints. Observed cardinality _shipped in 0.7.0_ as the
  `phys:observedCardinality` annotation; `owl:cardinality` constraints remain future work.
- JSON-LD export format alongside Turtle — _Shipped in 0.7.0_.
- Integration with OWL reasoners for consistency checking

#### **6.4. Transpiler Integration**

**Direction (decided): adapter, not query engine.** This library produces a
stable **mapping contract** that external transpilers consume to generate AQL;
it does not host a query parser/translator. See
`docs/transpiler-integration.md` for the author-facing contract.

- Direct integration with `arango-cypher` to consume mapping output — supported
  via `build_cypher_resolution_index` (the `resolve` op) and the raw `cypher`
  export.
- **SPARQL mapping contract** — _Shipped / hardened in 0.8.0._ The `sparql`
  export emits classes, object properties (with domains/ranges), and
  **datatype properties** for entity literal attributes, each annotated with the
  physical resolution, so a SPARQL→AQL transpiler can resolve type, relationship,
  **and literal** triple patterns. SPARQL→AQL *query translation itself* remains
  out of scope for this library (lives in the consuming transpiler).
- SQL mapping for relational query translation — future; would add a `sql`
  export target (relational view) on the same adapter principle. See §6.4.1 for
  the planned design.

**6.4.1. SQL / relational-view export (planned)**

**Purpose.** Emit a relational projection of the conceptual + physical model so a
SQL-oriented consumer (BI tooling, or a **SQL→AQL** transpiler) can resolve
relational query patterns against the graph. Adapter only — like the `cypher` /
`sparql` targets it produces a *mapping contract*, not executed queries.

**Mapping rules.**

- **Entity (COLLECTION style)** → one base table/view named after the collection;
  primary key `_key`; columns are the entity's literal/datatype properties.
- **Entity (LABEL style — multiple labels sharing a collection)** → one view per
  label, filtered by the type discriminator (`typeField == value`); columns are
  that label's observed fields. The discriminator filter is carried in the
  physical resolution so the projection is reproducible.
- **Literal properties** → columns with an inferred SQL type (JSON/AQL scalar →
  SQL type; heterogeneous / unknown → `TEXT` or `JSON`).
- **Relationship (edge collection)** →
  - default **many-to-many** → a junction table with `from_key` / `to_key`
    foreign keys plus columns for any edge properties;
  - a **1:N** shape is emitted as an optional FK column on the child table *only*
    when backed by a uniqueness signal (unique index on an endpoint); otherwise
    the junction table is used. FKs are never assumed without evidence.
- **Endpoints** are resolved with the existing edge-endpoint entity-type
  resolution; FK targets reference the resolved entity tables.
- Every emitted object carries an `arangoResolution` block (collection, style,
  discriminator/filter, AQL snippet) mirroring the other exports, so downstream
  translation stays deterministic.

**Output shape (illustrative).**

```json
{
  "tables": [
    {
      "name": "users",
      "entity": "User",
      "primaryKey": "_key",
      "columns": [{ "name": "email", "sqlType": "TEXT", "conceptualProperty": "email", "nullable": true }],
      "arangoResolution": { "collectionName": "users", "style": "COLLECTION" }
    }
  ],
  "foreignKeys": [
    { "table": "orders", "columns": ["user_key"], "referencesTable": "users", "referencesColumns": ["_key"], "viaEdgeCollection": "placed_by" }
  ],
  "junctionTables": [
    {
      "name": "follows",
      "relationship": "FOLLOWS",
      "fromColumn": "from_key",
      "toColumn": "to_key",
      "properties": [{ "name": "since", "sqlType": "TIMESTAMP" }],
      "arangoResolution": { "collectionName": "follows", "style": "COLLECTION" }
    }
  ]
}
```

**Contract surface.**

- `export_mapping(analysis, target="sql")` returns the structure above.
- Tool contract: add `"sql"` to the export `format` enum and a `SqlExportResult`
  definition in `response.schema.json`.
- CLI: `export --target sql`.

**Open decisions (resolve before implementing).**

- Table/view naming when several labels share a collection (prefix with the
  collection name to avoid collisions?).
- Type-inference source (observed fields vs. sampled values) and the default for
  heterogeneous fields.
- Whether to also emit DDL (`CREATE TABLE …`) text alongside the structured JSON.
- FK-inference threshold (which uniqueness signals justify a FK vs. a junction).

**Effort / gating.** Moderate, self-contained, no new runtime dependencies.
Deliberately **gated on a concrete SQL consumer** — not built speculatively.

#### **6.5. Advanced Features**
- **Schema evolution and lineage** — See §3.13 (run records, fingerprint linkage, diff between analyses, stale detection). Optional alignment with AOE temporal imports when analyses are promoted into `arango-ontoextract`.
- **Quality metrics expansion** — See §3.12.3 (structural ontology metrics, optional gold recall, health score, metric history).
- **Confidence calibration from eval feedback loops.** _Shipped in 0.8.0._
  `schema_analyzer/eval/calibration.py` pairs
  `metadata.confidence` with realized eval quality to emit a reliability curve,
  ECE / MCE / Brier, an overconfidence gap, and a
  `recommended_review_threshold` (Youden's J on the review gate). Surfaced via
  the `eval` CLI and `compare_reports` drift section; deterministic and
  DB-free so it runs on any saved eval report.
- ~~Streaming/incremental analysis for large databases~~ _Shipped_ as the
  §3.13.3 change-state contract + stats-only refresh
  (`schema_analyzer.incremental`, `AgenticSchemaAnalyzer.analyze_incremental`).
- Custom provider SDK support beyond OpenAI/Anthropic/OpenRouter
- ~~**MCP packaging** — Standalone MCP server or module as in §3.11~~ _Shipped in 0.3.0_ as the `arangodb-schema-analyzer-mcp` server (`[mcp]` extra; stdio first, SSE and streamable HTTP since 0.8.0; see §3.11).

#### **6.6. Non-goals (decided out of scope)**

Deliberate boundary decisions, recorded here so they are **not mistaken for
pending roadmap work**. Revisit only via an explicit scope change.

- **Query generation / translation (SPARQL→AQL, Cypher→AQL, SQL→AQL).** Decided
  in §6.4: this library is an **adapter, not a query engine**. It emits stable
  mapping contracts (the `cypher` / `sparql` exports and the resolution index)
  that the consuming transpilers (`arango-cypher-py`, `arango-sparql-py`) use to
  generate AQL. A query parser/translator will not live here. (Note: this is
  distinct from the planned **`sql` mapping export** in §6.4.1, which is a
  contract, not a translator.)
- **Full temporal graph / edge-interval time-travel (§3.13.4).** The library
  provides **run-level and fingerprint-level** provenance (run IDs, ISO
  timestamps, snapshot/shape/counts fingerprints, `diff_analyses`, element
  `source` tags) and stops there. Fine-grained bitemporal history
  (`created`/`expired` on every element, "as-of" reconstruction) is owned by
  AOE's temporal layer when analyses are promoted into `arango-ontoextract`;
  duplicating it here is out of scope.

---

### **7. Dependencies**

#### Core
- `python-arango ≥ 8.1.1` — ArangoDB client
- `pydantic ≥ 2.6.0` — data validation and metadata models
- `jsonschema ≥ 4.21.0` — tool contract validation

#### Optional
- `openai ≥ 1.0.0` — OpenAI provider (`[openai]` extra)
- `anthropic ≥ 0.25.0` — Anthropic provider (`[anthropic]` extra)
- OpenRouter — uses stdlib `urllib`; no extra SDK required (the `[openrouter]`
  extra exists only for feature discoverability)
- `mcp ≥ 1.2.0, < 2` — MCP server (`[mcp]` extra; enables
  `arangodb-schema-analyzer-mcp`)
- `conceptual-taxonomy` — class-abstraction discovery (§6.3); when absent the
  taxonomy discovery pass is skipped (no failure), leaving OWL export unaffected

#### Dev
- `pytest`, `pytest-cov`, `ruff`, `mypy`, `conceptual-taxonomy` (taxonomy tests), `rdflib` (parses the OWL export in tests)
