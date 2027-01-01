# Changelog

## Unreleased

## 0.27.0 — 2027-01-01

CSI can now say how a geometry or an embedding is stored, and entities with the same name no
longer overwrite each other. Three deprecated methods are removed.

**Before you upgrade:**
- Do not call `get_entity_by_label`, `has_relationship_type` or `validate_pattern` of
  `ConceptualSchema`; they are gone.
- If two collections give one entity name, one entity is now called `<name>_VIA_<COLLECTION>`,
  and the plain name can move to the other collection.
- Pass the same options on every incremental run. Other options start a full analysis.
- A database with a `geoJson: true` index is analyzed in full once.

### Added
- **CSI 1.3: how a geometry or an embedding is stored (#45).** An entity property mapping may
  carry `geometry` (`encoding`, `fields`, `model`, `srid`) and `embedding` (`of`, `space`,
  `metric`, `dimensions`, `index`). A document that uses either declares `csiVersion`
  `"1.3"`; every other document is written as before. `validate_csi` checks both keys, and
  `to_csi` refuses a malformed one. The analyzer does not detect them yet: they come from
  `from_csi` or from a person. A `geometry` or `embedding` an LLM writes is kept as
  `x-geometry` / `x-embedding`, which readers ignore, also in a model's answer that an
  earlier release cached or that is passed as the prior analysis; the second case adds a
  warning naming the properties. The `cypher` export leaves both keys out, and with them the
  mapping entry of a point stored in two attributes. arango-sparql-py reads 1.3 from 0.18.0
  on; contextual-data-fabric refuses it for now.
- **Geo indexes say `geoJson` (#45).** An `indexes` entry of type `geo` carries the flag as
  the database reports it, also when an LLM wrote the mapping. An index made without it, the
  default, finds no GeoJSON value and swaps the axes of a `[longitude, latitude]` array.

### Changed
- **The shape fingerprint notices a geo index's `geoJson` (#45).** Replacing an index with one
  that differs only in the flag left a cached analysis in use. A database with a
  `geoJson: true` index is therefore analyzed in full once after the upgrade; every other
  fingerprint is the same as before.
- **Statistics read a shared collection once.** Entities or relationships that share a type
  field are counted in one query instead of one query each. The counts are the same.

### Fixed
- **Entities with the same name no longer overwrite each other.** When two document
  collections gave one entity name (`user` and `users`, or a `Person` label in two
  collections), only the last one was in the mapping, and the other collection's documents
  could not be queried. The first collection by name now keeps the plain name and the others
  are named `<name>_VIA_<COLLECTION>`, as relationship types already are. Relationship
  endpoints and subtype proposals use the new names; an endpoint that could be either
  entity is `Any`. Nothing changes for a database without such a clash.
  - **Which collection has the plain name can change**, because it used to be the last one
    listed.
  - On the LLM path, a collection left out because of such a clash is now added the same way.
    `reconciliation.unmapped_collections`, which listed it, is no longer written.
  - A label is an alias of one entity only.
  - A cached or prior analysis is reused until the database changes. Run once with
    `useCache: false`, and without a prior analysis, to get the missing entities.
- **JSON-LD keeps every superclass.** A class with several parents kept only the last one,
  while Turtle listed them all. `rdfs:subClassOf` is now a list when there are several, and
  still a single object when there is one.
- **A line break in a name no longer breaks the Turtle export.** The file did not parse.
- **The `sparql` export and `resolve` say where a foreign key is.** `physical` for a
  `FOREIGN_KEY` relationship held only its style; it now also has `fromCollection`,
  `fromFields`, `toCollection` and `toKeyFields`. `JOIN_TABLE` gets its join collection and
  fields too.
- **`from_csi` keeps where and when a schema was read.** Transaction time, valid time and
  its source, the predecessor fingerprint, `source` and `direction` were lost, so writing
  the document again claimed an ArangoDB source observed at export time, and it could not be
  used with `previous`. A source other than the analyzer's own is kept as
  `metadata.csiSource`, and `forward` as `metadata.csiDirection`; arguments to `to_csi` still
  win. `producer` is not kept, because it names the tool that writes the document. The
  default of `to_csi(direction=...)` is now `None`, which means the kept value, else
  `"reverse"`.
- **A foreign key keeps its whole mapping through CSI.** `source`, `graphs`, `firstSeenAt`,
  `lastValidatedAt` and any other key now travel in `reference`.
- **CSI renames reach every reference.** `tenantScope.tenantEntity`, a relationship's
  `inverseOf`, and the member mappings and properties listed under `abstractClasses` kept
  the old names.
- **Renaming a `LABELS` entity no longer changes which documents it matches.** Without a
  `labelValue`, the entity's name is the label; the CSI export now records the old name as
  `labelValue`. The analyzer always writes `labelValue`, so this affects only mappings from
  elsewhere.
- **An incremental analysis no longer ignores new options.** With an unchanged database,
  `analyze_incremental`, `input.previousAnalysis` and `--prior-run` returned the prior
  result even when the run asked for something else, such as `allowedValueLimit`,
  `entityStrategy` or `detectForeignKeys`. A prior made with other options is now analyzed
  again in full, and its valid time is kept. Results record their options as a hash in the
  new `metadata.optionsFingerprint`.
  - **Pass the same options on every run.** Leaving out an option the prior had also starts
    a full analysis, which calls the model when one is configured.
  - A prior from an earlier release records no options and is taken to have used the
    defaults. Another model, provider or prompt alone does not start a new analysis.
- **`diff` reports more changes.** It answered `changed: false` when a relationship gained
  or lost a property, when the type of a property changed, or when a collection was
  renamed. The first two are now in `relationships.changed` and `entities.changed`. A
  mapping that reads another collection, type value or attribute is listed in the new
  `mappingLocations`, with the old and the new value. A type that only one of the analyses
  knows is not a change.
- **Two collections with a common name are not tenants.** `old_Orders` and `new_Orders`, or a
  family such as `IBEX_Documents` and `MOR1KX_Documents`, were reported as
  `collection_per_tenant` with `physicalEnforcement: true`. It now takes at least two
  collections that several tenants each have (`acme_Orders`, `acme_Users`, `globex_Orders`,
  `globex_Users`). A database whose tenants have one collection each is no longer
  detected, because its names look the same as a rename. `evidence` lists only the tenants
  and collections that match, and `namingPatternIndex` is the pattern that did; it was
  always 0.
- **A request that is not a JSON object gets an error response.** `run_tool` and the command
  line crashed on a list, a number or `null`; the command line also crashed on invalid JSON.
  Both now answer `INVALID_REQUEST`. An unreadable `--request`, `--prior-run` or
  `--declared-references` file is reported by option and path instead of a traceback.
- **`--out`, `--pretty` and `-v` work before a subcommand too.** They were ignored there.
- **`taxonomyStatus` says when key containment was only partly measured.** It read `ok` when
  the limit of 64 collection pairs ran out or a query failed; it is now `degraded`. With
  `measureKeyContainment` it also reports `probes` and `maxProbes`, and `unmeasured` and
  `failed` when there are any.
- **Domain detection recognizes plural names.** Collections named `claims` and `policies`
  did not match the `insurance` domain's `Claim` and `Policy`.
- **A list attribute that a model left out of the mapping is marked.** A conceptual property
  without a mapping entry got no `multiValued`, so its arrays were read whole; it now gets an
  entry. A property that only the mapping has now gets its sampled `type`.

### Removed
- **`ConceptualSchema.get_entity_by_label`, `has_relationship_type` and `validate_pattern`**,
  deprecated since 0.26.0.
- `schema_analyzer.csi.CSI_VERSIONS`, which nothing used, and the internal helpers
  `list_values.classify_list` and `list_values.list_fields_of`.

### Documentation
- **Project links point to `arango-solutions-org/arango-schema-analyzer`.** The private
  report link in `SECURITY.md` went to a repository where private reporting is off, so
  nobody could file one. The homepage, repository, issues and changelog links on PyPI
  change too.

## 0.26.2 — 2026-12-28

Security and correctness fixes. Upgrade if you set `SCHEMA_ANALYZER_ALLOWED_HOSTS`, use
`maskFieldValues` or `screen_field_values`, or log error responses: the allowlist could be
bypassed, some type names still reached the LLM provider, and a refused request could
repeat its password or API key.

Three fixes change output you may read. The CSI export writes relationship property names
in lowerCamel (`account_id` becomes `accountId`). `detectForeignKeys` can return fewer
`FOREIGN_KEY` relationships, because an attribute that repeats an edge collection is now
skipped. On an LLM run, inferred and declared foreign keys and abstract classes have
`source: "baseline"` instead of `"llm"`.

### Security
- **`SCHEMA_ANALYZER_ALLOWED_HOSTS` could be bypassed.** Two kinds of `connection.url`
  passed the check and could connect to a host that is not on the list: several hosts
  separated by commas, of which only the first was checked, and a URL such as
  `http://other\@allowed`, which the check and the HTTP client read differently. Every host
  is now checked, and with the variable set a URL must be written plainly:
  `http(s)://host[:port]`, optionally with a user, a password and a simple path. The `eval`
  command, which did not check the list at all, now does. Nothing changes when the variable
  is not set.
- **`maskFieldValues` let relationship and entity type names through.** The names under
  `edge_endpoints.collections_by_relation` were never masked, and in
  `entity_types_by_relation` a name that no sampled count listed was sent as it is. All of
  them now get tokens, also with `screen_field_values` when it picks the field they come
  from. The masked prompt changes, so a model may answer slightly differently.
- **A refused request could repeat its password or API key.** The `INVALID_REQUEST` message
  quoted the value it refused, or the whole `connection` or `llm` object. It now names the
  field and the rule only. The wording of these messages changes; the code does not.

### Fixed
- **Collections the model leaves out are filled in correctly.** A collection was reported
  in `backfilled_collections` even when nothing was added, because the model had used its
  entity name for another collection. It is now listed in the new
  `reconciliation.unmapped_collections`, with a warning. An entity whose invented
  collection name was removed gets the real one, a repeated relationship type is added as
  `<type>_VIA_<COLLECTION>`, and an added relationship points at the model's entity names
  instead of names that do not exist. `entityStrategy: "labels"` applies here too.
- **Tenancy detection by field counts document collections only.** Edge collections could
  never match, so enough of them hid a tenant field every document collection has. When
  several entities share a collection, at least half must declare the field; before, the
  last one listed decided. `evidence.documentCollectionCount` is new.
- **A cached analysis respects `reviewThreshold` and kept samples.** `reviewRequired` came
  from the threshold of the run that filled the cache; it now uses the caller's, without
  another model call. An analysis that kept samples (`includeSamplesInSnapshot`) is no
  longer served to a request that did not, or the reverse.
- **`source` no longer says `llm` for what the model did not write.** Inferred foreign keys,
  declared references and abstract classes are now `baseline` on an LLM run, as they
  already were without one.
- **Foreign-key detection skips attributes that repeat an edge collection**, as documented.
  The check never matched, so with `detectForeignKeys` a relationship stored as an edge
  could appear twice; expect fewer `FOREIGN_KEY` relationships. An edge collection linking
  several collections to several others is used only where its relation types make the
  pair certain.
- **The CSI export puts relationship property names in lowerCamel too.** `account_id`
  became `accountId` on an entity but stayed `account_id` on a relationship, and
  `validate_csi` did not notice. Both are now renamed and checked the same way: the stored
  field is recorded in the relationship's mapping (`properties.<name>.field`), mapping ids
  and column references follow the new name, and two properties that would share a name are
  refused.
  - **Output change:** a reader that looks up a relationship property by its raw name must
    use the lowerCamel name, and read the stored field from the mapping. Names that were
    already lowerCamel are unchanged. To keep a name, map it with `property_overrides`, or
    turn naming off with `owl_naming=False` (`csiPropertyOverrides`, `csiOwlNaming`).
  - `validate_csi` now reports relationship property names that are not lowerCamel, so a
    document exported by an earlier release, or by another tool, may get new messages.
  - With `previous` set to a document from an earlier release, ids and declared datatypes
    still carry over to the renamed properties.
- **A publisher URI ending in a line break is refused.** `to_csi` accepted it and wrote a
  document that `validate_csi` rejects.
- **CSI `path` checks:** a version `"1"` document with a `path` on a relationship property
  no longer passes validation (`to_csi` already wrote `"1.1"` for these), and a path name
  containing any control character is refused, including a line break at its end.

## 0.26.1 — 2026-12-28

Fixes only. Upgrade if you use `maskFieldValues`, `maskFieldNames` or
`screen_field_values`: each could still send the LLM provider something it is meant to
withhold, and the entries below say what may already have been sent. The SPARQL export now
names the stored field of a renamed property, so check any code that reads `attribute`.
On a cluster, the next run analyzes again instead of using the cache.

### Fixed
- **`maskFieldNames` no longer sends real field names to the model.** Names still
  reached the prompt through an index's `name`, `storedValues`, sort and (inverted)
  `fields`, through a collection's shard keys, validation schema and computed values,
  through a smart graph's attribute, through `endpoint_type_fields`, and through nested
  keys in sample documents. Index fields, endpoint type fields and nested sample keys are
  now masked like every other name. The rest is withheld: with field names masked, the
  model gets no collection `properties` and only an index's type, fields and flags
  (PRD §4.3). If you relied on this option, assume those names were sent to your provider.
- **Tenant scope follows relationships again.** The annotator read `from` / `to`, but
  analyses use `fromEntity` / `toEntity`, so an entity linked to the tenant only through
  relationships was marked `global`, the role that means "do not filter by tenant". It is
  now `tenant_scoped`. An unresolved endpoint (`Any`) connects nothing.
- **Sharding and tenancy detection read what python-arango returns.** It renames the
  server's properties (`shard_fields` for `shardKeys`), so on a real cluster shard-key
  tenancy was never found, satellite and smart collections were counted as regular, and a
  disjoint smart graph had no tenant key.
- **A statistics-only refresh keeps edge collections marked `is_edge`.** It marked all of
  them as document collections.
- **`run_tool` reports `tooling.usedBaseline` and `tooling.repairAttempts`.** They were
  always `false` and `0`, even when the LLM failed and the baseline was returned.
- **Cached analyses:** on a cluster the snapshot now carries the database's replication
  settings and a smart graph's attribute, so the fingerprint changes and the next run
  analyzes again. On a single server it does not change, so a cached analysis keeps its old
  `tenantScope` until the schema changes; clear the cache or pass `useCache: false`.
- **The SPARQL export named the wrong field for a renamed property.**
  `datatypeProperties[].attribute` held the property's conceptual name instead of the
  document field it is stored in. For a field `full_name` that an LLM named `fullName`,
  a transpiler reading `attribute` queried `fullName`, which no document has, and got no
  values. It now holds `full_name`, the same field the OWL export writes as
  `phys:attributeName`.
  - **Who this affects:** readers of the `sparql` export whose analysis has renamed
    properties. When names were not changed, the output is the same. The conceptual name
    is still in `label`; code that used `attribute` as a key into
    `physicalMapping.entities[…].properties` should use `label`.
- **`maskFieldValues` sent the values in a collection's validation rule to the model.** An
  enum such as `["active", "banned"]` reached the prompt unmasked, as did the rule's
  constants, defaults, examples, patterns, numeric limits, descriptions and error message,
  and the expressions of computed values. They are now masked. Enum, constant, default and
  example values get the same tokens as the value counts, so the model still sees that the
  two match. Field names, types and required fields are kept, and a keyword the analyzer
  does not know is withheld. `screen_field_values` had the same leak: when it picks a
  field, that collection's rule and computed values are now masked too.
  - **Past use of `maskFieldValues`:** if a collection has a validation rule or computed
    values, assume what they state was sent to your provider.
  - Sampled documents keep their values, as before; use `stripSamples` to remove them.
- **The request schema says `input.snapshot` is deferred.** The field was accepted with no
  hint that no operation reads it. Its description, the contract README and PRD §4.7 now
  say so. Documentation only; the same requests are accepted.
- **`scripts/publish.sh` could upload code to PyPI that is in no public repository.** It
  never looked at Git. It now refuses a PyPI upload unless the commit is on the default
  branch of the repository the PyPI page links to, that repository can be read without
  signing in, and nothing is uncommitted. `--check` and `--test` are unchanged.

## 0.26.0 — 2026-12-26

A minor release because one change can stop a running setup: the MCP server no longer
serves over SSE or HTTP on a non-loopback address without `SCHEMA_ANALYZER_MCP_TOKEN`.
A server in a container, which binds `0.0.0.0`, needs the token set before it upgrades.
Two fixes come with it. Type fields that hold a list of labels (`labels: ["Device"]`) are
now matched by their first label, where every such entity used to count 0. The `mcp`
extra stays below mcp 2, which the server cannot run on. The `taxonomy` extra now needs
`conceptual-taxonomy` 0.1.2, because 0.1.1 was removed from PyPI.

### Changed
- **The `taxonomy` extra and the dev dependencies need `conceptual-taxonomy` 0.1.2.**
  0.1.1 was removed from PyPI, so `>=0.1.1` could only be met by a copy already
  installed; a fresh install failed. 0.1.2 has the same code as 0.1.1.
- **The remote MCP server needs a token to serve beyond this machine.** With
  `SCHEMA_ANALYZER_MCP_TOKEN` unset, `--transport sse` or `streamable-http` used to
  start with no authentication on any address, logging only a warning, so anyone who
  could reach it could drive the analyzer against arbitrary databases. It now starts
  without a token only on a loopback address (`127.0.0.1`, the default, `::1`, or
  `localhost`), still with the warning. On any other address (`0.0.0.0`, a LAN
  address, a hostname) it refuses to start and says which variable to set (PRD
  §3.11). `serve()` raises `SchemaAnalyzerError` (`INVALID_ARGUMENT`); the
  `arangodb-schema-analyzer-mcp` command exits with the message.
  - **Who this affects:** anyone serving over SSE or HTTP on a non-loopback address
    without a token, including inside a container, which has to bind `0.0.0.0`. Set
    the token. stdio and loopback use are unchanged.

### Fixed
- **The MCP server exited at startup when installed with the `mcp` extra.** The extra
  allowed `mcp>=1.2.0`, so a fresh install got mcp 2.x, which renamed `FastMCP` and moved
  it out of `mcp.server.fastmcp`. `arangodb-schema-analyzer-mcp` printed "requires the
  'mcp' package" and exited, although the package was installed. The extra is now
  `mcp>=1.2.0,<2`.
- **Entities and relationships whose type field holds a list of labels were counted as
  0 and matched nothing.** For nodes stored as `labels: ["Device"]`, the default
  mapping compared the whole list with `"Device"`, which is never true. Every entity
  of such a collection got `estimated_count: 0`, its generated AQL returned no
  documents, and relationship cardinality was computed from those zeros, while
  `metadata.statistics.status` said `ok`. `entityStrategy: "labels"` had the same
  problem when each list held one label, and so did edges with a list as their type.
  - **Now** such a `LABEL` or `GENERIC_WITH_TYPE` mapping also carries `labelsField`,
    equal to its `typeField`, and is matched and counted by its first label (PRD
    §3.3). It is set on every analysis path, model-written mappings included, and
    carried by the Cypher and OWL exports.
  - **Transpilers:** arango-cypher-py already reads `labelsField` on `LABEL`
    entities, so Cypher queries over them return rows without a change there. It does
    not read it on relationships yet.
  - The check reads the whole collection, so lists held only by newer documents are
    found. Relationship endpoints are resolved for list-typed edges too.
  - Databases whose type fields hold text are unaffected: same snapshot, fingerprint,
    mappings and queries. For the others the fingerprint changes, so a cached
    analysis with the wrong counts is not reused.
- **The transpiler guide matches what the exports write.** `docs/transpiler-integration.md`
  showed AQL fragments, bind keys and an error code the library does not produce, and said
  bind keys carry the variable name so fragments can be combined as they are. They do not:
  the keys are fixed (`@collection`, `typeField`, …), so a transpiler has to rename them
  before combining two fragments. The guide also now covers `aliases`, `FOREIGN_KEY` and
  `JOIN_TABLE`, property types, and where a renamed property's stored field is
  (`physicalMapping`, not the SPARQL export's `attribute`). Documentation only; no output
  changes.

## 0.25.0 — 2026-12-25

A minor release with one feature. On ArangoDB 4.0, which has `COLLECTION_SAMPLE`, the
analyzer now reads a seeded random sample of each collection instead of the first
documents the server returns. A collection whose documents changed shape over time, or
that was loaded one type at a time, is no longer judged by its oldest documents. On 3.x
nothing changes: the same reads, the same snapshot and fingerprint. Two new metadata
fields, `metadata.sampling` and `metadata.serverVersion`, say what was done. To keep the
old behaviour on 4.0, pass `analysisOptions.sampling: "first"`.

### Added
- **Random document sampling where the server can take one (ArangoDB 4.0).** Every
  sampled read used to take the first documents ArangoDB returns, which is storage
  order, roughly oldest first. A collection loaded one type at a time was judged by the
  first type loaded. An attribute only newer documents carry could be missed entirely.
  On a server with `COLLECTION_SAMPLE`, these reads now take a seeded random sample of
  the whole collection: the type-field probe, the attribute and allowed-value counts,
  the nested-field read, the per-type-value reads and the optional snapshot samples
  (PRD §3.4, "Which documents are read").
  - **3.x is unchanged.** The analyzer asks the server once per snapshot instead of
    reading its version. Without the function, every read is the first documents, and
    the snapshot and its fingerprint are exactly what they were.
  - **Still exact:** type detection's value counts and relationship endpoint types read
    every document, as before. The opt-in foreign-key, key-containment and
    duplication probes keep their own reads.
  - **One draw per collection,** and every read takes a prefix of it, so all reads see
    the same documents. Draw failures fall back per collection, with a warning.
  - **Rare type values are topped up.** A type value with fewer than 100 documents in
    the sample (and more in the collection) is read on its own, up to 100 documents, in
    a repeatable random order (`MD5(seed + "/" + _key)`).
  - **Settings:** `analysisOptions.sampling` (`"auto"`, the default, or `"first"`) and
    `analysisOptions.samplingSeed` (decimal digits; default `DEFAULT_SAMPLING_SEED`).
    The Python API takes `sampling` / `sampling_seed` on `snapshot_physical_schema`
    and `analyze_physical_schema` (sync and async).
  - **Recorded:** `metadata.sampling` (`method`, `seed`, `fallbackReason`,
    `fallbackCollections`) and `metadata.serverVersion`, both re-stamped on cache hits.
    A random snapshot records its method and seed, so random and first-documents
    analyses never share a cached result.
  - The settings are declared in both request-schema copies and the metadata fields in
    both response-schema copies.

## 0.24.0 — 2026-12-19

A minor release: two opt-in or additive features and one fix. Every analysis result now
records the library and contract versions that produced it (`metadata.libraryVersion`,
`metadata.contractVersion`), including Python API, cached and incrementally refreshed
results. VCI detection can measure how much a denormalized edge field is really copied
when you ask (`measureDenormalization`); it is off by default. And a label an LLM renamed
keeps its raw value as an alias, so Cypher exports resolve it. Nothing changes for an
existing caller except the two new metadata fields.

### Added
- **VCI detection can measure how much a denormalized edge field is really copied,
  opt-in.** Detection names edge fields that share a name with an endpoint vertex's field,
  from the snapshot alone. A shared name is not a copy (`name`, `createdAt`), and PRD §6.2
  asks for the duplication fraction too.
  - **Turn it on** with `analysisOptions.measureDenormalization` (or
    `AgenticSchemaAnalyzer.measure_denormalization`). Off by default: it reads edges and
    their vertices, at most 64 probes of 100 edges each.
  - **Result:** each `duplicatedFields` entry gains `duplication`, one row per endpoint
    collection and side: `{sourceCollection, endpoint, sampledEdges, matchingEdges,
    duplicationFraction}`. `metadata.vci.denormalizationStatus` reports the probe
    accounting, and says `degraded` when the budget ran out or a probe failed.
  - The option is declared in both request-schema copies, the new fields in both
    response-schema copies, and it is part of the analysis cache key.
- **Every analysis result records the library and contract versions that produced it.**
  `metadata.libraryVersion` and `metadata.contractVersion` are set on every path: a fresh
  run, an LLM run, a cache hit and an incremental refresh (PRD §3.13.1). Until now only
  the tool response's `tooling` block carried them, so a result from the Python API, or
  one saved to disk, could not say what made it. A cache hit or incremental refresh is
  stamped with the version that returned it, not the one that filled the cache. Both
  fields are declared in both response-schema copies; a result saved by an earlier
  version still loads, with both fields empty.

### Fixed
- **A label an LLM renamed keeps its raw value as an alias.** When a `LABEL` (or `LABELS`)
  entity's name differs from the discriminator value in the data (`FIN_METRIC` named
  `FinMetric`), the raw value goes in the mapping's `aliases`, so the Cypher export and
  `build_cypher_resolution_index` resolve the label a query author actually writes (PRD
  §3.3). Only the deterministic baseline added it. An LLM names entities too, and its
  mappings came back with no alias. It is now added on every analysis path, kept
  alongside any aliases the model gave.

## 0.23.1 — 2026-12-13

A patch release: four fixes, no new features. A PyPI install now ships the domain packs,
so `eval` and automatic domain detection find them. `entityStrategy: "collection"` no
longer asks a configured LLM, as PRD §3.4 promised. A cached analysis is served only to a
request with the same options. And `discoverTaxonomy` / `measureKeyContainment` are
accepted through the tool contract. If you use `collection` with an LLM configured, you
now get the deterministic mapping instead of the model's.

### Fixed
- **The domain packs ship with the package.** The five domain packs sat at the repository
  root, outside the wheel and the sdist. So a PyPI install had none: `eval` found no
  domains to run, and automatic domain detection, which supplies domain priors to the
  LLM prompt, lost its specs and fell back to its built-in keywords. Neither said so,
  because both treat a missing directory as "no packs". The packs now live in
  `schema_analyzer/domains/`, and both read them from there. Contributors add a pack at
  `schema_analyzer/domains/<name>/domain.json`.
- **`entityStrategy: "collection"` holds when an LLM is configured.** PRD §3.4 promises one
  entity per document collection and one relationship per edge collection, decided without
  the model. With a provider configured, the model wrote the mapping anyway and could still
  split a shared collection into one entity per type value. `collection` now takes the
  deterministic baseline path whatever is configured, and says so in `metadata.warnings`.
  `auto` and `labels` still use the model.
- **A cached analysis is no longer served for a request with different options.** The
  cache key held only the schema fingerprint (and, with an LLM, the model and prompt).
  So a cached `auto` analysis came back for a `collection` request, and a cached plain one
  for a request asking for foreign keys or a taxonomy. The key now also covers the entity
  strategy, foreign-key detection and sampling, declared references, taxonomy discovery
  and key containment, the gold reference, the domain context and active redaction. Each
  is added only when set away from its default, so caches written with default options
  are still hit.
- **`discoverTaxonomy` and `measureKeyContainment` work through the tool contract.**
  `run_tool` read both options, but the request schema did not declare them, so any
  request that set either was rejected as having an unexpected property. Class-hierarchy
  discovery (PRD §6.3) was reachable only from Python. Both are now declared in both
  schema copies, as booleans that default to `false`.

## 0.23.0 — 2026-12-11

A minor version because analysis output and the CSI contract change. Properties are now
typed from their sampled values instead of always `string` (the snapshot format moves to 4,
so cached analyses recompute), `validate_csi` and `to_csi` refuse a relationship type that
two relationships share, and foreign-key inference finds target collections behind a
prefix. The rest is additive: mapping ids that follow their physical location, a relational
column that names its property, foreign-key locations in the OWL export, and opt-in allowed
values.

### Added
- **A text property can report its observed allowed values, opt-in (issue #93).** Before,
  nothing told a consumer that `status` holds only `ACTIVE`, `SUSPENDED` and `CLOSED`.
  - **Turn it on** with `allowed_value_limit=N` (`snapshot_physical_schema`,
    `analyze_physical_schema`, sync and async) or `analysisOptions.allowedValueLimit`
    (1 to 1,000). Off by default: the lists hold real data values.
  - **Written on the conceptual property:** `allowedValues: {values: [{value, count}],
    complete}`, most frequent first. It is written only for a `string` property with at
    most N distinct values in the sample whose values repeat (twice as many values read
    as distinct ones). A list's elements count as its values, and lists are per record
    type in a shared collection.
  - **`complete`** is true only when the sample read every document of the entity.
    The list is observed, not enforced; no export turns it into a closed range.
  - **Never sent to an LLM**, whatever the redaction settings. The limit is part of
    the snapshot fingerprint, so a cached analysis made without lists is not reused.
  - **CSI:** the schema defines `allowedValues` on a conceptual property, additive on
    every `csiVersion`.
- **Mapping ids follow their physical location (issue #52).** With a publisher URI,
  `to_csi(previous=…)` / `outputOptions.csiPrevious` published under the same URI now
  also carries mapping ids: an entity, relationship, property or foreign-key reference at
  the same physical location (collection or relation, edge collection, field, path or
  column, join keys) keeps its id whatever it is now called. A property with neither
  `path` nor `field` is stored under its key (CSI 1.1), so a new key is a new attribute.
  - **Never reused:** an id the previous document used, or another entry carries, is not
    minted for a different location; that entry gets `<id>/<n>`, the smallest free
    `n >= 2`. Only the immediately previous document is consulted.
  - **Refused (`INVALID_REQUEST`), nothing carried:** two entries sharing a location the
    other document also has, an id that contradicts its location's old one, a previous
    document with invalid ids, or a different `provenance.source` (`kind`, `ref`, or a
    `kind` or `ref` on one side only). Without a `ref` on either side, supplying `previous` with
    the same URI is the caller's attestation that it is the predecessor publication;
    a wrong one cannot be detected. `source.fingerprint` is not used.
  - **Output change:** only when `previous` and a publisher URI are both given. A
    collision that was refused now gets `<id>/<n>`, and an id that left its location is
    no longer reused by another one. r2g's mirrored minting must adopt the same rule.
- **Property types come from the stored values (issues #21, #86).** Every property used to
  be typed `string`, whatever it held, so CDF refused ORDER BY / DISTINCT on ArangoDB
  properties, arango-sparql-py refused joins, and a translator could not trust a type.
  - **Now:** the sample's values decide the type: `integer`, `number`, `boolean`, `date`,
    `datetime` (ISO-8601 text the database's date functions read), `string`, `object`, or
    `unknown` when the values are mixed or all null. Epoch-millisecond numbers stay
    `integer`. A list is typed by its elements.
  - **On each conceptual property:** `type`, `typeEvidence` (`values` and the count of each
    kind), and `datatype` (`xsd:integer`, `xsd:double`, `xsd:boolean`, `xsd:date`,
    `xsd:dateTime`, `xsd:string`) with `datatypeSource: "sampled"`. **On each property
    mapping:** `type`, and `encoding: "iso8601"` for a date or date-time
    (arango-query-core's `PropertyInfo.encoding`).
  - **Declared datatypes are kept:** `to_csi(previous=…)` / `outputOptions.csiPrevious`
    takes the last published CSI. A property declared there (`datatypeSource:
    "declared"`) keeps its datatype; a sample that disagrees is listed in
    `provenance.datatypeConflicts`. The CSI schema now defines `datatype` (an XSD enum)
    and `datatypeSource`, additive on every `csiVersion`.
  - **OWL / JSON-LD:** `rdfs:range` comes from `datatype` when there is one.
  - **Output change:** properties typed `string` by default are now typed from their
    values, or `unknown` when nothing was observed (a value inside a nested object, a
    snapshot from before format 4). An LLM's guessed type gives way to the sample's
    evidence. In CSI, the mapping's `encoding` is written `x-encoding`. The snapshot
    format is now 4 (`observed_fields.field_kinds` / `field_kinds_by_type`), so cached
    analyses recompute.
- **The OWL export says where a foreign-key relationship lives (issue #88).** A
  `FOREIGN_KEY` relationship (inferred by `detectForeignKeys` or declared in
  `declaredReferences`) used to export only `phys:mappingStyle "FOREIGN_KEY"`, so a reader
  of the OWL knew it existed but not which attribute to follow.
  - **Now:** Turtle and JSON-LD also write `phys:tableName` (the referencing collection),
    `phys:toTableName` (the referenced collection), and `phys:fromColumnOrder` /
    `phys:toColumnOrder` (each side's fields, one JSON array in order, so a multi-field
    reference keeps its order). The names and the compact JSON format are
    relational-schema-analyzer's (0.17.0), so one reader handles both exports.
  - **Output change:** OWL exports of analyses with foreign-key relationships gain these
    triples. Nothing is removed, and the analysis JSON is unchanged.
- **A relational column can name the property it feeds** (issue #42 follow-up). A
  `columns[]` entry may carry an optional `property`: the key in the sibling `properties`
  under its final conceptual name. `name` stays the physical SQL column, so a renamed
  column can be followed to its property without matching names.
  - **Ids:** with a publisher, the property's mapping id is `propertyIds[property]`;
    there is no separate column id. Without a publisher the reference works the same.
  - **Naming:** OWL naming renames `property` together with the property key and its
    `propertyIds` entry. Column names, SQL types and ids are kept. Two properties that
    would rename to one name are refused with `INVALID_REQUEST` before any rename
    reaches the mapping or its columns (see the Fixed entry on names that merge).
  - **Refused:** `validate_csi` reports, and `to_csi` raises `INVALID_REQUEST` for, a
    `property` that names no key in `properties`, or one another column of the same
    mapping already names, on entity and relationship mappings.
  - **One column per property.** A value several columns feed is multi-source: producers
    omit `property` for it, as for computed or ambiguous values, and never infer it from
    `field` equal to the column name.
  - **Compatibility:** optional and additive on `csiVersion` `"1"`. Documents without it
    are unchanged, and output carrying it is valid for 0.20.0, 0.21.0 and 0.22.0 readers.
- **Foreign-key inference finds a target collection whose name has a prefix (issue #82).**
  `customer_id` used to find only a `customer` or `customers` collection, so collections
  named `dim_customer`, `old_hotels`/`new_hotels` or `v2_rooms` got no inferred references.
  - **Now:** the exact name is tried first, and that answer is unchanged. Only when no
    collection has the exact name does inference accept one behind a known prefix (`dim`,
    `fact`, `fct`, `stg`, `tbl`, `raw`, `src`, `ref`, `lkp`, `old`, `new`, `legacy`, `v1`,
    `v2`…). A collection with the source collection's own prefix wins, so `old_rooms.hotel_id`
    points at `old_hotels`, never `new_hotels`. Otherwise a `dim`, `ref` or `lkp` collection
    wins, so `fact_sales.customer_id` points at `dim_customer`, not `stg_customer`. A
    prefixed match scores 0.1 lower than an exact one, and its evidence names the prefix.
  - **ArangoDB only:** camelCase prefixes count too (`dimCustomer`, `tblOrders`,
    `V2Rooms`). An all-capitals word prefix is never split (`NEWSLETTERS`, `OLDHotels`).
  - **Output change:** only schemas with prefixed collection names gain references. None of
    the bundled eval domains has one.
  - Port of relational-schema-analyzer#79 (PR relational-schema-analyzer#82), so the two
    engines propose the same targets.

### Changed
- **A relationship type names one conceptual relationship in a CSI document (issue #53).**
  `conceptualModel.relationships[].type` keys the relationship's
  `arangoPhysicalMapping.relationships` entry, so two relationships sharing a type cannot
  both be mapped.
  - **Now:** `validate_csi` reports, and `to_csi` raises `INVALID_REQUEST` for, a type used
    by more than one relationship, whatever the endpoints (`linksTo` A → B beside `linksTo`
    A → C, or the same relationship twice). Both use one message, naming the repeat's index
    and the first one's. Types are compared after OWL naming, as the document carries them.
    Only string types on object entries are compared; JSON Schema reports the rest.
  - **The analyzer merges a repeated type:** an LLM may write one row per endpoint pair of
    a generic edge type (`cites` Paper → Paper and Paper → Dataset). Those rows share one
    physical mapping, so they are merged into one row before the analysis is returned: an
    endpoint the rows disagree on becomes `Any`, as the baseline writes a type spanning
    several entity types (`cites` Paper → Any), and `metadata.warnings` lists the original
    pairs. Edges, `typeValue` and the mapping are unchanged, and no name is invented.
    Properties are combined by name. Rows that disagree on a property's definition or on
    another key cannot be merged without choosing one: the LLM answer is refused
    (`VALIDATION_ERROR`) and the analysis falls back to the baseline, as for any unusable
    answer. Analyses with one row per type are unchanged. Only well-formed rows are merged
    (string endpoints; `properties` a list of named objects); others are left for
    validation.
  - **Not changed:** `from_csi` still reads older documents with a repeated type, refusing
    only what it already refused (a reference that would overwrite a mapping), and a
    `previous` document passed to `to_csi` is not checked. Analyses from the baseline never
    repeat a type: edge collections sharing one are qualified (see the Fixed entry). An
    analysis passed to `to_csi` or the tool's `csi` operation without going through the
    analyzer is not merged, and a repeated type there is refused.
  - **Analyses from an earlier release are merged when reused:** a cache hit, and a prior
    that `analyze_incremental` / `refresh_statistics` carries forward, are merged the same
    way (the prior is copied, never changed), with the same warning. A cached entry that
    cannot be merged is ignored and the analysis re-runs; a prior that cannot be merged
    makes `analyze_incremental` run a full analysis, and `refresh_statistics` raise
    `VALIDATION_ERROR`. Merging twice adds no second warning.
  - **Contract change:** a document `validate_csi` accepted before may now be refused, and
    a hand-built analysis that repeats a type no longer exports. JSON Schema cannot say
    this (`uniqueItems` compares whole entries), so the schema files are unchanged.

### Deprecated
- `ConceptualSchema.get_entity_by_label`, `has_relationship_type` and `validate_pattern`
  emit a `DeprecationWarning`. Only the library's own tests call them; they will be
  removed in the next minor release. Results are unchanged.

### Removed
- The type aliases `multitenancy.MultitenancyStyle`, `sharding_profile.ShardingStatus` and
  `tenant_scope.TenantScopeSource`. Nothing in the library annotates with them, and no
  consumer imports them. They were `typing.Literal` aliases, so no runtime value changes.

### Fixed
- **Edge collections sharing a relationship type no longer overwrite each other (issue #53).**
  The physical mapping is keyed by relationship type, so when two edge collections (generic
  or dedicated) produced one type, the last one listed replaced the others: their mappings
  were lost, the conceptual model kept every row (exact duplicates included), and the
  document still validated.
  - **Now:** the first edge collection by name keeps the plain type; each other one is
    named `<type>_VIA_<COLLECTION>` (then `_<n>`), the rule foreign-key relationships
    already follow, in the conceptual model and the mapping alike. OWL naming then
    lowerCamels it (`linksToViaE2`). The stored `typeValue` is unchanged, so traversal
    and statistics read the right edges. Names no longer depend on collection order.
  - **Output change:** only for input that used to lose a mapping. Which collection keeps
    the plain type is now chosen by name, so a database that silently kept the last one
    listed may now name a different collection's relationship plainly. With a publisher
    URI, the qualified relationship gets a new mapping id.
  - **Refused instead of guessed:** `to_csi` raises `INVALID_REQUEST` when a foreign-key
    relationship matches several conceptual relationships of its type (it was attached to
    the last one), and `from_csi` raises `ValueError` when restoring a reference would
    overwrite a relationship mapping of the same type (one was dropped).
- **A CSI with a list attribute no longer fails through the tool (issue #51).** The tool
  response schema allowed `csiVersion` "1" and "1.1" only, so `run_tool`'s `csi` operation
  answered `INTERNAL_ERROR` for any document that used `multiValued` (1.2). Both copies now
  allow "1.2".
- **Collections that hold several record types are read from more than a handful of
  documents (issues #92, #46).**
  - **Before:** the type field was looked for in one document, and fields were listed
    from the first 10 documents (per type). One document without `type` stored first made
    a Person/Company collection a single entity, with `type` as an ordinary property. A
    field held only by later documents (LDBC's `IS_LOCATED_IN.creationDate`) was never
    reported.
  - **Now:** the type field is looked for across the first 1,000 documents. Fields are
    counted in one pass over up to 10,000 documents, per type value. A type value that
    pass does not reach is read on its own.
  - **New output:** each conceptual property carries `presence: {"count", "sampled"}`.
    `metadata.untypedDocuments` lists, per collection, how many documents have no value in
    the chosen type field (they are in no entity). The snapshot gains
    `observed_fields.field_counts` / `field_counts_by_type`, `sampled` / `sampled_by_type`,
    `sample_field_present_counts` and `property_sample_limit`. Redaction masks the new
    keys.
  - **New option:** `analysisOptions.propertySampleLimit` (1 to 1,000,000; default
    10,000), or `property_sample_limit=` on `snapshot_physical_schema` and
    `analyze_physical_schema`.
  - **Output change:** the snapshot format is now 3, so cached analyses recompute. Field
    lists can grow, and a collection with an untyped first document now splits into its
    types.
- **A copy of a schema no longer links to its twin in another copy (issue #84).** With
  `old_` and `new_` copies of the same collections, the key-name pass matched
  `old_payment.rental_id` to the key of both `old_rental` and `new_rental`.
  - **Now:** when a collection in the source's own copy holds the key, other copies'
    collections holding it are dropped. A key only the other copy holds keeps its link, so
    a migration mapping such as `new_hotel_xref.old_hotel_code → old_hotels` still works.
    Collections outside every copy are never dropped.
  - Copies are `old`, `new`, `legacy`, `v1`, `v2`… and the layers `stg`, `raw`, `src`.
    Role prefixes (`dim`, `fact`, `fct`, `ref`, `lkp`, `tbl`) are not copies:
    `fact_order → dim_order` is unaffected. camelCase copies (`oldRental`) count.
  - An `_id`-shaped value naming the other copy (`new_rental/1`) is still followed.
  - **Output change:** only schemas holding copies lose suggestions. None of the bundled
    eval domains has one.
  - Port of relational-schema-analyzer#81 (PR relational-schema-analyzer#84).
- **The LLM path keeps the class-hierarchy proposals.** `conceptualSchema.abstractClasses`
  and `subClassOfProposals` were carried across only on the no-LLM path. With an LLM
  provider, `discover_taxonomy=True` reported `taxonomyStatus.abstractClasses: N` and
  returned none, and a failed model call that fell back to the baseline dropped the
  subtype proposals the baseline makes from secondary node labels (issue #28).
  - **Now:** all three paths (no LLM, LLM, LLM failed → baseline) build the conceptual
    schema, physical mapping and the snapshot-pass metadata through the same helpers in
    `analyzer.py`, so a block added for one path reaches the others.
  - **Output change:** on the LLM path and its baseline fallback only, those two blocks
    now appear when there are proposals. Nothing else in any result changes.
- **Quality grounding reads a mapping's collection names the way reconciliation does.**
  `compute_grounding_metrics` looked only at a relationship's `edgeCollectionName`, so a
  relationship mapped by the pre-#6 `collectionName` was never checked against the
  snapshot, while `reconcile` counted it as covered.
  - **Now:** both read names through one helper, `utils.mapping_collection_names`.
    `collections_referenced_by_mapping` returns the same set as before.
  - **Output change** (`metadata.qualityMetrics.grounding`): a relationship mapped by
    `collectionName` is now counted, and an empty `collectionName` or
    `edgeCollectionName` is no longer counted as a mapped, ungrounded collection named
    `""`. A collection shared by several mapping entries still counts once per entry.
  - `quality` and `reconcile` read snapshot collection names through
    `utils.collections_by_name`, and entity names through `utils.conceptual_entities`.
- **`to_csi` no longer drops a mapping when two names rename to one.** OWL naming turns
  `user` and `users` into `User`, and `account_id` and `accountId` into `accountId`. The
  physical mapping is keyed by name, so one of the two entries was lost, and
  `validate_csi` passed the result.
  - **Now:** `apply_owl_naming` (and so `to_csi` with the default `owl_naming=True`)
    raises `INVALID_REQUEST` naming the raw names that clash, for entities, properties of
    one entity, and relationships. A rename onto a name that only the physical mapping
    has (a mapped entity, property or relationship with no conceptual counterpart) is
    refused the same way. `entity_overrides` / `property_overrides` resolve it.
  - An override value that is not itself a CC-12 name (`"bad name"`, `user_label` for an
    entity, a trailing newline) is refused; a property override may keep a system field's
    leading underscores. An override map that is not a dict, and overrides together with
    `owl_naming=False`, are refused instead of silently ignored. `validate_csi` now also
    flags a name with a trailing newline.
  - **Tool contract:** the `csi` operation takes the same choices as the request fields
    `outputOptions.csiOwlNaming`, `csiEntityOverrides` and `csiPropertyOverrides`, and its
    clash error names those fields, so a contract or MCP caller can resolve a clash
    without renaming fields in the database.
  - Shard-family members (`physicalMapping.shardFamilies[].members[].entity`),
    `subClassOfProposals` and `conceptualModel.abstractClasses` now follow the entity
    renames, so the OWL export of a CSI round trip no longer names classes no entity
    defines.
  - **Output change:** an analysis with such a clash gets an error instead of a document
    missing an entry. A Python caller passing a non-CC-12 override value, a non-dict
    override map, or overrides with `owl_naming=False` now gets `INVALID_REQUEST`. A document whose shard families, subclass proposals or abstract
    classes name entities that OWL naming renames now carries the renamed names there too.

## 0.22.0 — 2026-11-23

A minor version because every JSON-LD `@id` changes: the OWL JSON-LD export now names the
same resources as the Turtle export. Turtle and everything else are unchanged.

### Fixed
- **JSON-LD ids are full IRIs, so the JSON-LD and Turtle exports name the same
  resources.** `export_conceptual_model_as_jsonld` wrote every `@id` as a bare local name
  (`"@id": "Author"`), including the ids inside `rdfs:domain`, `rdfs:range`,
  `rdfs:subClassOf`, `owl:inverseOf` and `owl:unionOf`. A bare name is a relative IRI.
  `@vocab` covers only property and type names, so a JSON-LD processor resolved the id
  against the document's own location (rdflib: `file:///…/Author`), and none of its
  resources matched Turtle's `http://arangodb.com/schema/hybrid#Author`. `@base`
  couldn't fix it, because resolving against an IRI ending in `#` drops the fragment.
  - **Now:** ids are `base_iri` + the local name. Prefixed names such as `xsd:string`
    are unchanged.
  - **Output change:** every JSON-LD `@id` changes, and nothing else in the JSON-LD
    does. Turtle is unchanged.
  - A new test checks that the two exports parse to the same RDF graph, with the
    JSON-LD read against an unrelated base.
  - Same fix as relational-schema-analyzer#63, so the two exporters stay aligned.

## 0.21.0 — 2026-11-23

A minor version. What's new:
- CSI version `"1"` gains relational details, the generalized `physicalMapping` key and
  publisher-minted mapping ids (issue #42; CDF `unified-ontology-mapping-architecture.md`
  §8.1).
- `screen_field_values` can withhold document keys.
- A sampler passed on its own to `infer_foreign_keys` now probes.

Without a publisher URI, `to_csi` writes the same document as before, unless the analysis
already uses a key now reserved for mapping ids (see below).

Some default-path output changes, each a fix listed under Fixed:
- the no-LLM path now annotates tenant scope;
- the two OWL exports carry the same `phys:` annotations;
- the snapshot no longer splits an edge collection by a field that only repeats its
  endpoints.

Analyses with default options probe no more than before.

### Added
- **`physicalMapping`, the generalized name of `arangoPhysicalMapping`.** The same object
  under a second key; `arangoPhysicalMapping` stays required, so v1 readers keep working.
  `from_csi` reads the old key, else the new one, and refuses a document whose two keys
  differ; `validate_csi` reports it.
- **Relational sources.** An entity mapping, or a relationship mapping read from a join
  table, may carry `relation`
  (`{kind: "table"|"view", schema, name}`) and `columns` (`[{name, sqlType, nullable}]`).
  They travel whether or not a publisher URI is given. `style` is unchanged.
- **Publisher-minted mapping ids.** `to_csi(..., publisher_uri=...)` (tool:
  `outputOptions.csiPublisherUri`) records `provenance.publisher.uri` and gives every
  entity and relationship mapping an `id`, every entity and relationship property a
  `propertyIds` entry (beside `properties`; the property mapping stays strict) and every
  lifted foreign-key `reference` an `id`, then writes `physicalMapping`. The URI is the
  namespace of one published document: use a distinct one per document. Ids are built
  from names, so exporting again or reordering gives the same ids; an id already present
  is never replaced, so an id is stable across a `from_csi` round trip; a fresh analysis
  that renames an entity or property gets a new id (carrying ids across a rename is #52).
  `from_csi` keeps
  ids, relational details and the publisher (`metadata.publisherUri`), so
  `to_csi(from_csi(doc))` writes them again. Once any id is present, `validate_csi`
  requires the publisher, full coverage, ids under it, and no duplicates. A conceptual
  relationship with no physical mapping and no `reference` gets no id.
- **`to_csi` never returns a document `validate_csi` refuses.** It runs the identity
  check before returning and raises `SchemaAnalyzerError` (`INVALID_REQUEST`; the `csi`
  tool operation answers `ok: false`) when ids carried from one publisher are exported
  under another (both URIs named; ids are never re-minted) or a `propertyIds` entry names
  a property that was removed (never dropped silently). A malformed publisher URI, from
  the argument or from `metadata.publisherUri`, is refused the same way and names its
  field; before, the latter reached the tool as `INTERNAL_ERROR`. Both sources are
  checked, and an explicit URI that differs from `metadata.publisherUri` is refused with
  both values named; the `csi` tool operation names the field as
  `outputOptions.csiPublisherUri`. To move a document to a new publisher on purpose,
  remove its mapping ids and `metadata.publisherUri`, then supply the new URI.
- **Reserved keys.** `id` and `propertyIds` on a mapping entry, and `id` on a foreign-key
  `reference`, are reserved for mapping ids; `to_csi` refuses an analysis that uses them
  otherwise, even without a publisher URI. No known producer writes them.
- The CSI documentation lists the `csi` tool operation and `csiPublisherUri`
  (`docs/tool-contract/v1/README.md`, `docs/PRD.md`).
- The 0.20.0 CSI schema is a test fixture, so the old-reader compatibility test runs in
  CI, which checks out without tags.
- **`screen_field_values` can withhold document keys.** The screen is now also asked
  about each collection's `_key`, with every key of it the samples show: its documents'
  own keys and the key part of any sampled `_id`, `_from` or `_to`, or of any other
  sampled `<collection>/<key>` string naming a collection in the snapshot, pointing into
  it, so a collection seen only on edges or in reference fields is asked about too. When it picks a collection's keys,
  each of those documents gets a `<redacted-key>:N` token (numbered in the order first
  seen, so it says nothing about the key) as its `_key`, and in place of every string in
  a sample document that is exactly its id: `_id`, an edge's `_from` / `_to`, or an
  ordinary reference field such as `personId`, also inside lists and nested objects. The
  `collection/` prefix stays, and one document keeps one token, so the model still sees
  what connects to what. A key built from personal data (`persons/ann.lee@example.com`)
  no longer reaches the model when the screen picks it. A bare key in an ordinary field
  (`customerKey: "ann.lee@example.com"`) can't be told from an ordinary value, so it is
  left to the screen, which is asked about that field with those values. A screen that
  picks every field it does not recognise will now pick `_key` too.

### Changed
- **Passing a sampler to `infer_foreign_keys` turns containment probing on.**
  `InferenceOptions.sample_overlap` now defaults to `None`, meaning "probe when a sampler
  is passed". Before, the default was `False`, so a sampler passed on its own was
  silently ignored. `False` still turns probing off with a sampler present.
  - **Analyses are unchanged.** The analyzer builds a sampler only when
    `sample_fk_overlap` (`analysisOptions.sampleForeignKeyOverlap`) is set, so probing
    stays off by default (PRD §6.2), and a new test holds it there.
  - **Who sees a difference:** only direct callers of `infer_foreign_keys` or
    `apply_to_analysis` who pass a sampler without setting the flag.
  - Ported from relational-schema-analyzer 0.13.0 (its #60) so the two engines keep
    the same default (#75).

### Fixed
- **The default no-LLM path now annotates tenant scope.** `analyze_physical_schema(db)`
  without an LLM provider kept its own copy of the enrichment-pass list, which lacked
  tenant scope, so it returned no `physicalMapping.entities[*].tenantScope` and no
  `metadata.tenantScopeReport`; the LLM path and its baseline fallback did. All three
  paths now run one shared list (`analyzer._apply_snapshot_passes`). The no-LLM result
  also reports `provider` in lower case, like the other paths.
- **Setting `mask_field_values` and `screen_field_values` together no longer skips the
  screen.** `mask_field_values` masks value counts but leaves sample documents as they
  are, and with both set the screen was not run, so a field it would have picked went out
  in the sample documents unmasked. The screen now runs either way. The value counts keep
  `mask_field_values`' tokens, and the screen withholds its fields and keys in the
  sample documents.
- **`diff_analyses`, `to_csi` and the exports read an `AnalysisResult` the same as its
  JSON.** `normalize_analysis_dict` dumped a model with snake_case metadata keys
  (`health_score`), while readers looked up the contract's camelCase names, so
  `diff_analyses` on two results from `analyze_physical_schema` reported no health-score
  change, `to_csi` dropped `provenance.unresolvedFieldLocations`, and the cypher export's
  `metadata` keys depended on the input type. A model now normalizes to the contract's
  camelCase keys; `diff` and `csi` also read the snake_case name of a hand-built dict
  (one shared `utils.meta_get` replaces two private copies). The JSON tool contract was
  not affected.
- **`analyze_incremental(exclude_collections=...)` no longer re-analyzes every run.**
  The change state was compared with the exclusion, but the result stored fingerprints
  without it: a full re-analysis kept whole-database fingerprints, and
  `refresh_statistics` recomputed the counts fingerprint without the exclusion. So the
  next run always saw a change, often only in the excluded collection. A full
  re-analysis now keeps the fingerprints it was compared with, and `refresh_statistics`
  takes `exclude_collections`.
- **`metadata.statistics` survives polymorphic relationships.** A relationship whose
  endpoint is a list of labels (`fromEntity: ["Post", "Comment"]`, or the physical
  mapping's `domain`/`range`) was looked up as a dict key: `TypeError`, the whole
  statistics block was lost, and `statistics_status` read `skipped_no_db`. An endpoint's
  count is now the sum over its labels, and the physical mapping's `domain`/`range` are
  read when the conceptual schema gives none. arango-query-core's supertypes are counted
  too: `MULTI_LABEL` by its label, like `LABELS`, and `UNION` as the sum of its members
  (`members`, else the conceptual `subtypes`), not as a whole collection.
- **`run_tool` keeps a `reviewThreshold` or `cacheTtlSeconds` of 0.** Both were read as
  `value or DEFAULT`, so 0, which the request schema allows, became 0.6 and 86400. A
  threshold of 0 now flags review only on errors, and a TTL of 0 makes a cached result
  expire at once.
- **The OWL exports carry the same `phys:` annotations, and Turtle declares all of them.**
  The annotations were listed by hand three times and had drifted: JSON-LD left out a
  relationship's `phys:typeField` / `phys:typeValue`, which Turtle wrote, and Turtle
  wrote `phys:observedCardinality` without declaring it as an annotation property. Both
  formats now read one table per kind. `diff_analyses` also sees property changes when
  an entity lists its properties as bare names or as a dict keyed by name; it compared
  them as empty before.
- **`PhysicalMapping.aql_entity_match` reads arango-query-core's `MULTI_LABEL` style**,
  matched like `LABELS` (`labelValue IN doc[labelsField]`); it raised before.
  `metadata.statistics` now counts every `LABEL` / `LABELS` / `MULTI_LABEL` entity over
  the same filter, so the two can no longer disagree. A `LABEL` entity with an empty
  `typeValue` is now left uncounted (status `partial`) instead of counted.
- **Named-graph collections are read one way everywhere.** When one edge collection is
  declared in two named graphs with different endpoints, baseline inference now takes
  the endpoints from the first graph by name, as the sharding profile already did (it
  took the last). An empty collection name in a graph definition is ignored by graph
  membership and graph scoping, as the sharding profile already ignored it.
- **The snapshot no longer samples documents it then discards.** With
  `sampleLimitPerCollection` above 0 and `includeSamplesInSnapshot` false, it ran a
  `LIMIT` query of up to that many documents on every collection and threw the rows
  away; the eval runner paid for it on every run. The query now runs only when the
  samples are kept, and a failure of it can no longer add `sample_error` when they are not.
- **The snapshot no longer reads an endpoint mirror as an edge's relation field.** An
  edge field that only repeats the collection each edge points into (the IAM demo's
  `destination_sub_type`) is not a relation type (0.14.1), but the snapshot picked each
  edge's type field before it had read the endpoint collections, so the rule never
  applied there: it split the edge's endpoints and fields by that field's values, and
  the LLM was shown `CAN_ACCESS` divided into `aws_ec2_instance`, `aws_s3_bucket`, ….
  The baseline, which picks after, rejected the field, so the two disagreed. The
  snapshot now reads the endpoint collections first and picks as the baseline does.

## 0.20.0 — 2026-11-16

A minor version: an attribute that holds a list is marked, and CSI gains version
`"1.2"` to carry the marker. A database without list-valued attributes analyzes exactly
as before and `to_csi` writes the same version as before.

### Added
- **List-valued attributes are marked `multiValued` (contextual-data-fabric #220).** The
  property sample now records which top-level attributes hold an array of scalars
  (`observed_fields.list_fields`), and each property mapping reading one, with its
  conceptual property, gets `multiValued: true`; `type` still names one element. An
  array of objects or of arrays, a geo- or vector-indexed field and a nested value are
  never marked. A reader such as arango-sparql-py binds each element as its own value,
  so `?d :questionsServed "Q2"` finds the documents whose list holds `Q2` and
  `COUNT(?q)` counts values, while equality on every other attribute stays
  index-friendly. The OWL and JSON-LD exports write `phys:multiValued "true"` and the
  SPARQL export `multiValued`.
- **CSI `"1.2"`.** An entity property mapping may carry `multiValued` (boolean); a
  document declares `"1.2"` only when one does, and the schema refuses the key in a
  `"1"` or `"1.1"` document, since an older reader would read the whole list as one
  value. `from_csi` round-trips it.

### Changed
- The depth-0 property sample asks ArangoDB which attributes hold arrays in the same
  query (`_ATTRIBUTES_AND_LISTS`), so a collection with list-valued attributes has a new
  snapshot fingerprint and is analyzed again rather than served from an older cache
  entry.

## 0.19.0 — 2026-10-30

A minor version: LLM-egress redaction gains a per-field mode. With default options the
prompt and the analysis output are unchanged.

### Added
- **`RedactionOptions.screen_field_values` masks only the fields a caller picks.** The
  caller passes a function `(collection, field, sampled values) -> bool`. It is asked once
  per field that has sampled values; a field it picks has its values masked exactly as
  `mask_field_values` masks every field (the same `<redacted>:N` tokens, also in
  `observed_fields.by_type` keys and edge endpoints), and its values in sample documents
  replaced by `<redacted>`. A nested object or a list is offered under its top-level
  field, with every string and number inside it, and picking it withholds the whole
  value. Every other value still reaches the model, so a caller can
  withhold personal data without hiding the type values the model needs to name entities.
  Python only: a function cannot come from a request, so `from_dict` never sets it.
  `mask_field_values` still masks everything when both are set. Written for
  arango-ontoextract, which passes its personal-data screen.

### Fixed
- **Redaction now covers label co-occurrence.** A label-array collection's
  `label_cooccurrence` block reached the model unmasked under every mode. `mask_field_values`
  and `screen_field_values` now mask its labels with the same tokens as everywhere else, and
  `mask_field_names` masks its field name.

## 0.18.0 — 2026-10-27

A minor version: CSI gains version `"1.1"` (`path` for a value inside a nested object)
and CSI property mappings become strict, and the opt-in `LABELS` entity style is new.
With default options (`nestedFieldDepth` 0, `entityStrategy` `auto`) analysis output is
unchanged, and `to_csi` still writes `"1"`. The one default-path change: `to_csi`
renames a property-mapping key outside the strict list to `x-<key>` instead of passing
it through. arango-sparql-py's `[analyzer]` extra still admits ASA only below 0.16.0.

### Added
- **`entityStrategy: "labels"` maps label arrays to a `LABELS` entity style.** Opt-in
  (`analysisOptions.entityStrategy` / Python `entity_strategy="labels"`); behaves as `auto`
  except that a collection whose type field holds label arrays, with sampled nodes carrying
  more than one label, maps each primary label to
  `{"style": "LABELS", "collectionName", "labelsField", "labelValue"}`, matched as
  `labelValue IN doc[labelsField]`, so a node with several labels matches each of them.
  Conceptual output is unchanged, and `auto` keeps emitting `LABEL`. `PhysicalMapping.aql_entity_match`
  compiles the style; the response, request and CSI schemas (both copies) admit it. The
  shape is shared with arango-query-core and arango-gql-gateway. `metadata.statistics`
  counts each `LABELS` entity by its own label, not the whole shared collection. The
  SPARQL vocabulary export, the Cypher resolution index and the OWL export (Turtle and
  JSON-LD, as `phys:labelsField` and `phys:labelValue`) carry `labelsField` and
  `labelValue`. The label sits in `labelValue`, not `typeValue`, so `LABELS` and
  arango-query-core's `MULTI_LABEL` share one field set (#36); `labelValue` defaults
  to the entity key.
- **CSI 1.1: `path` for values inside nested objects (#33).** A property mapping's
  `field` stays one literal attribute name (`"address.city"` is a single top-level
  attribute). The new `path` (one name per level, `["address", "city"]`) names a value
  inside a nested object. A mapping carries at most one of the two. This matches the
  reader side settled in arango-sparql-py#84.
  - **Version.** The canonical CSI schema (`csi/v1/csi.schema.json` and its `docs/`
    twin) admits `csiVersion` `"1"` and `"1.1"`, and refuses `path` in a `"1"`
    document. `to_csi` writes `"1.1"` only when some mapping uses `path`, so readers
    that accept only `"1"` keep working after an upgrade. `from_csi` accepts both and
    round-trips `path`.
  - **Strict entity property mappings.** Besides `field` / `path`, an entity property
    mapping may hold only `type`, `indexed`, `unique`, `required`, `role`,
    `sentinelValues`, `numericLike`, `sampleValues`, or an `x-` key. `to_csi` keeps any
    other key (an LLM-written `description`, say) as `x-<key>` rather than drop it.
    The rest of a CSI document keeps the additive rule.
- **The analyzer can look inside nested objects (#33).** `analysisOptions.nestedFieldDepth`
  (1-5, default 0 = off) walks the sampled documents into object-valued fields and
  writes `path` for nested values. A dotted name the sample holds only as a top-level
  attribute stays `field`, and takes no index information, because an ArangoDB index
  on `a.b` means the nested attribute. The same rule also settles LLM-written
  mappings.
  - **Flagged, not guessed.** A collection that holds both shapes under one dotted
    name leaves that name unmapped. The conceptual property is removed too, since a
    reader would otherwise read it by its own name. The name is listed under
    `metadata.nestedFields.conflicts`, and in CSI under
    `provenance.unresolvedFieldLocations`.
  - **Lists of objects** partway along a path are not walked yet; each one is listed
    under `arraysSkipped`.
  - **The depth is recorded on the snapshot**, so it is part of the fingerprint and
    no cached analysis crosses the setting.
  - **Masked for LLM egress.** Nested names are covered by `redaction.maskFieldNames`,
    and per-type keys by `maskFieldValues`.
  - **With depth 0, output is unchanged.**

### Changed
- **The tool contract accepts `path` in property mappings.** In both response-schema
  copies and the LLM-output validator, `field` becomes "`field` or `path`, not both",
  and `metadata.nestedFields` is declared.
- **Exports carry `path`.**
  - **OWL** (Turtle and JSON-LD) writes `phys:attributePath`, a JSON array such as
    `["address", "city"]`, for a nested value, in place of `phys:attributeName`.
    This is the annotation arango-sparql-py#84 reads; without either one, a reader
    would fall back to the property's local name and find nothing. A one-level
    `path` is written as `phys:attributeName`.
  - **The SPARQL vocabulary export** (`export_mapping(target="sparql")`) adds `path`
    to a datatype property that has one.
- **`to_csi` never overwrites an `x-` key.** When a mapping already holds
  `x-description`, an unknown `description` is kept as `x-x-description`.

## 0.17.0 — 2026-10-26

A minor version: the singularizer change below alters output, so consumers adopt it
deliberately. arango-sparql-py's `[analyzer]` extra still admits ASA only below 0.16.0.

### Changed
- **The singularizer consults a dictionary.** The 0.16.0 rules failed wherever nobody had
  listed the word: `cactus` -> `cactu`, `knives` -> `knive`, `analytics` -> `analytic`, and
  `cacti`, `criteria`, `mice` unchanged. `csi.naming.singularize` (and `utils.singularize`,
  which delegates to it) now checks the named lists, then a noun dictionary, then the
  rules for words the dictionary does not know. The dictionary is
  `schema_analyzer/csi/data/noun_lexicon.json.gz`, vendored byte for byte from
  relational-schema-analyzer (generated from LemmInflect 0.2.3's noun lexicon; MIT notice in
  `data/NOTICE-noun-lexicon.md`), so ASA gains no runtime dependency.
  `naming.noun_lexicon()` exposes its SHA-256; r2g's tests check it equals RSA's. A word the
  dictionary lists as its own noun stays as it is (`logistics`, `cactus`), and
  `demographics` -> `demographic` is a named data-modelling decision. **Output change**:
  CSI class names and FK/type-detection matching for collections named with `-ves`,
  classical (`cacti`, `criteria`) or irregular plurals and such nouns. The vendored known
  answers (now 142 pairs plus a `SINGULARS` group) are identical to RSA's.
  (arango-solutions-org/r2g-arango#30)

## 0.16.0 — 2026-10-21

A minor version: the singularizer change below alters output, and arango-sparql-py's
`[analyzer]` extra admits ASA only below 0.16.0, so consumers adopt it deliberately.

### Changed
- **One singularizer, which keeps a `-se` plural's `e` and leaves `-s` singulars alone.**
  ASA had two that disagreed with each other and with relational-schema-analyzer's and
  r2g's: `csi.naming.singularize` (CSI class names) turned `warehouses` into `warehous` and
  `movies` into `movy`; `utils.singularize` (FK inference, type detection, quality checks,
  eval scoring) turned `buses` into `buse` and `statuses` into `statuse`; both turned
  `status` into `statu`, `analysis` into `analysi`, `news` into `new` and `series` into
  `sery`. `csi.naming.singularize` now carries the rules shared with RSA and r2g
  (arango-solutions-org/r2g-arango#30): `-es` is dropped only after a sibilant
  (`addresses`, `boxes`, `batches`) or a singular that already ends in `s` (`statuses` ->
  `status`), otherwise only the `s` goes (`warehouses` -> `warehouse`); `-ses` -> `-sis`
  for `-is` words; `-ies` -> `-y` except `-ie` words; named sets cover invariant words,
  singulars ending in `s` and a short irregular table (`people` -> `person`); only the last
  word of a compound inflects. `utils.singularize` delegates to it. **Output change**: CSI
  class names change for collections named with a `-se` plural (`warehouses` ->
  `Warehouse`, was `Warehous`), an `-s` singular (`status` -> `Status`, was `Statu`) or an
  `-ie` plural (`movies` -> `Movie`); FK inference, type detection, quality checks and eval
  scoring change only for `-s` singulars and their plurals (`statuses`, `buses`, `status`,
  `news`), which `utils.singularize` mangled and `<singular>_id` references to them were
  missed. `apply_owl_naming(overrides=...)` remains the escape hatch.
  `schema_analyzer/csi/naming_known_answers.py` is vendored from RSA (identical data);
  `tests/test_naming_known_answers.py` checks both entry points against it.

### Fixed
- **The eval no longer scores a failed model run as the model's.** When the LLM call failed
  (or the provider had no API key), the analyzer answered with the deterministic baseline and
  `run_eval` scored that output as if the model had produced it; the report dropped
  `metadata.used_baseline` and the error, so nothing showed it. An exception in one run also
  aborted the whole eval. Each run entry now carries `outcome` (`ok`,
  `fell_back_to_baseline` or `error`), `llm_requested`, `used_baseline` and `error` (the
  exception, or the analyzer's fallback warnings); an exception is recorded as an `error`
  run, with null scores, and the eval continues. The report gains a `health` block
  (`attempted`, `ok`, `fell_back`, `errors`, …) and a `summary` block of headline mean
  scores over the `ok` runs only. When more than 5% of runs fell back or errored
  (`EVAL_MAX_UNHEALTHY_RUN_FRACTION`), `summary.scores` is null with a `withheld_reason`
  and `calibration.status` is `"withheld"`, unless `eval --ignore-health` (or
  `build_eval_report(..., ignore_health=True)`) is given. No-LLM baseline runs are `ok`,
  not fallbacks. The printed table gains an Outcome column and a reason line for every run
  that is not `ok`. The regression gate (`report_regressions`) also fails on a run that
  errored, or fell back where the baseline report's run did not; the committed no-LLM
  baseline, which predates outcomes, still loads and gates (a missing `outcome` reads as
  `ok`). Existing report fields keep their names.
- **The LLM result cache is keyed by provider and model.** The key held the schema
  fingerprint, prompt version and system prompt only, so switching `--model` or provider on
  an unchanged schema returned the previous model's cached answer. The model is now
  resolved before the cache lookup and both are part of the key (new helper
  `utils.llm_cache_segment`). Existing LLM cache entries miss once and are rewritten under
  the new key; the no-LLM key is unchanged (the bare schema fingerprint).
- **A failed LLM run is no longer cached as the model's answer.** When the LLM failed and
  the analyzer answered with the baseline, that answer was cached under the LLM key, so
  every later run replayed it (as a cache hit) until the TTL expired and the model was never
  tried again. Fallbacks are now not cached (sync and async paths); a successful LLM answer
  and the no-LLM baseline are cached as before. Fallbacks cached by earlier releases can be
  told apart (their `metadata.used_baseline` is true under an LLM key) but cannot be reached:
  the key change above means no current lookup matches them, and they age out with their
  TTL. Should a lookup under an LLM key ever find one, it is treated as a miss and the
  model is asked again.

## 0.15.2 — 2026-10-21

### Fixed
- **VCI detection no longer advertises an array-expanded edge index as a vertex-centric
  index.** `detect_vci` treated every persistent index rooted at `_from` / `_to` as a good
  VCI, so `[_from, type, toLabels[*]]` was reported with `toLabels[*]` as a discriminator
  and could alone make a relationship a `vciCandidate`. A persistent index stores one entry
  per array element, and a traversal scans all of them, so a traversal using that index
  returns each edge once per label -- inflated counts, no error (measured on ArangoDB
  3.12.9 at 20 labels per edge: 20x the rows at one hop, 400x at two). Such an index is now
  still reported but marked `traversalSafe: false` with `risk:
  "ARRAY_EXPANSION_DUPLICATES_TRAVERSAL_ROWS"`, its `[*]` fields move from
  `discriminatorFields` to `arrayExpandedFields`, `metadata.vci.warnings` names it, and it
  never makes a relationship a `vciCandidate` on its own. `indexLevel.accessPattern` now
  counts only traversal-safe indexes (and is omitted when there are none), so a risky
  `[_to, …, fromLabels[*]]` index no longer turns `out-edge` into `both`. Output for indexes without `[*]`
  fields is unchanged. r2g provisions this index shape when `LpgLayout.index_edge_labels` is
  on; it remains correct for pattern-match lookups on the edge collection, which the
  warning says.

## 0.15.1 — 2026-10-16

### Fixed
- **The OWL export now declares the entities' fields** (`owl:DatatypeProperty`, issue #13).
  `export_conceptual_model_as_owl_turtle` and `export_conceptual_model_as_jsonld` emitted classes
  and object properties but no field at all — on prod.demo `IAM`, 1,576 analyzed properties
  became 0 datatype properties, so OWL consumers (arango-sparql-py's NL prompt and ontology
  editor, Protégé, CDF) saw a schema without attributes. Each entity property is now one
  datatype property: `rdfs:domain` is its class, or an `owl:unionOf` of the classes that share
  the name (repeated `rdfs:domain` triples would mean their *intersection*); `rdfs:range xsd:*`
  only from an inferred type all those classes agree on — the baseline's default `"string"` is
  not evidence of a range and is not asserted; `phys:attributeName` (newly declared) records the
  stored field when it differs from the IRI local name (a renamed or sanitized field). A name
  already used by a class or relationship, or two names that sanitize to the same IRI, are left
  out rather than punned or merged. Relationship (edge) properties are not exported yet.

## 0.15.0 — 2026-10-13

### Added
- **Declared attribute references for document stores** (`declared_references`, issue
  ArthurKeen/arango-schema-analyzer#27). A caller can declare a reference the analyzer cannot
  see or should not have to guess — `chunks.document_id -> documents._key` — through
  `apply_reference_overlay(...)`, `AgenticSchemaAnalyzer(declared_references=...)`,
  `analysisOptions.declaredReferences` on the tool contract, or `analyze --declared-references
  FILE` on the CLI. The overlay is the shape contextual-data-fabric already carries
  (`{"references": [{fromCollection, attribute, toCollection, toAttribute}]}`). Each declaration
  is verified against the live database by full containment — every non-null value must
  resolve, compared strictly, with numeric ids cast to match string `_key`s — and merged as a
  `FOREIGN_KEY` relationship with `method: "declared"`, `confidence: 1.0` and conceptual
  `source: "declared"`. A declaration outranks an inferred relationship for the same reference
  and keeps its name. One that does not hold, names an unmapped collection, or has no non-null
  values **fails the analysis** with `INVALID_ARGUMENT` and the reason (e.g. `20/21 non-null
  values resolve`), and nothing is merged. Status lands in `metadata.declaredReferenceStatus`.
- **Secondary labels are classified, not just collected.** For each primary label, the
  snapshot records which other labels ride on its nodes (`label_cooccurrence`). A label on
  *every* node of a primary is an alias and joins the entity's conceptual `labels` — matching
  r2g's forward CSI, so a forward→reverse round trip is lossless. A label on *some* nodes of
  exactly one primary is a subtype: recorded as `partialLabels` and proposed as
  `rdfs:subClassOf` (`method: "secondary_label"`, with its share as evidence). A label that
  rides on **two or more different primaries** cuts across the types — a provenance tag
  (`SourceCRM`), tenant or status — and is recorded as `facetLabels`, never as a subtype. A
  label that is itself some node's primary label is not proposed as a subtype of another.
  Taxonomy discovery now merges its proposals with these instead of replacing them.

### Fixed
- **A real `analyze` result can be fed back into the contract.** The request schema's copy of
  `AnalysisOutput` closed `physicalMapping` without `shardFamilies` — which every analysis
  carries, even as `[]` — and closed `conceptualSchema` without `abstractClasses` /
  `subClassOfProposals`. So no real analysis was accepted as `input.analysis` (`docs`, `owl`,
  `export`, `csi`, `resolve`, `diff`) or as `input.previousAnalysis`: the request failed with
  `INVALID_REQUEST "('shardFamilies' was unexpected)"`. That broke the §3.13.5 prior-run path
  (incremental analysis and fingerprint-continuity valid time), `analyze --prior-run`, and the
  CLI `docs` / `owl` subcommands against any real database; their tests used hand-built
  analyses that omitted the key. All three are now declared (both schema copies), keeping the
  request side's input-size caps, and a live integration test feeds a real result back through
  every operation that takes one.
- **Attribute-carried relationships now export valid CSI.** CSI's physical relationship `style`
  admits only edge-backed styles, so an analysis containing a `FOREIGN_KEY` relationship (from
  `detect_foreign_keys`) produced a document that failed `validate_csi`. `to_csi` now carries
  such a relationship on the conceptual layer only, with its join under `reference`
  (`fromCollection`, `fromFields`, `toCollection`, `toKeyFields`, `confidence`, `method`,
  `evidence`, and `origin` = `declared` | `inferred`); `from_csi` restores the physical mapping,
  so the round trip is lossless. A reference with no conceptual relationship is listed in
  `provenance.unattributedReferences` rather than dropped. No CSI schema change.
- **`detectForeignKeys` works through the tool contract.** The response schema did not admit the
  `FOREIGN_KEY` relationship style the option emits, so whenever it found a reference the request
  failed response validation and returned `INTERNAL_ERROR`. Found only by running against a live
  ArangoDB; the response schema (both copies) now declares the style and its fields, and a live
  integration test pins it.
- **Label arrays now discriminate entities in LPG graphs** (issue
  ArthurKeen/arango-schema-analyzer#28). r2g's LPG layout puts every node in one collection
  with `labels: ["Account", "Customer"]`. The type-field query grouped by the whole array, so
  every value was a list, no discriminator check accepted it, and the collection collapsed to
  one entity (`Node`), with every relationship `Node -> Node`. An array-valued type field now
  groups by its **primary** (first) label — the node's identity, which r2g builds the `_key`
  namespace and CSI `typeValue` on — so the graph reverses into `LABEL` entities
  (`typeField: "labels"`, `typeValue: "Account"`). The same applies to per-type property
  sampling, endpoint resolution through the node's labels, and r2g's edge-carried
  `fromLabels` / `toLabels`. Scalar type fields are unchanged.
- **`discoverTaxonomy` works through the tool contract.** The response schema's
  `conceptualSchema` was closed and did not declare `abstractClasses` / `subClassOfProposals`,
  so any taxonomy result failed response validation and returned `INTERNAL_ERROR`. Both are
  now declared (both schema copies).

## 0.14.3 — 2026-10-12

### Fixed
- **A reference whose keys differ only in case or padding is no longer deleted by FK
  inference.** The value-overlap probe compared with AQL `==`, which is case- and
  whitespace-sensitive, so a key written `CUST1` in one collection and `cust1` (or
  `" CUST1"`) in another scored zero overlap — and zero is the hard veto, so the genuine
  relationship was removed rather than left unconfirmed. The probe now runs strict first
  and, only when the strict result leaves the outcome open (below the 0.9 mark where the
  confidence bump saturates), a second probe on `LOWER(TRIM(TO_STRING(...)))`. A rescued
  candidate's evidence says `(matched after normalizing case/whitespace)`, and the score is
  an `Overlap` float carrying a `normalized` flag, so no consumer changes. The score can only
  rise, so this can newly accept a candidate but never newly veto one. The normalized probe
  cannot use an index and spends a unit of probe budget; when the budget is gone the strict
  answer stands and the run reports `foreignKeyStatus = "degraded"`. Ported from
  relational-schema-analyzer 0.9.2, whose inference core this module mirrors.

## 0.14.2 — 2026-10-05

### Fixed
- **Upper-case collection names are singularized, so their relationships are found.**
  `utils.singularize` matched plural suffixes in lower case only, so `CUSTOMERS`, `ORDERS`
  and `USAGE_METRICS` came back unchanged. FK inference builds a target's name variants
  from it, so a `CUSTOMER_ID` field was never matched to a `CUSTOMERS` collection and the
  relationship was silently missed. Type detection named such a collection's entity in
  the plural (`CUSTOMERS`). Suffixes now match case-insensitively and a replacement letter
  follows the case it replaces (`CATEGORIES` → `CATEGORY`); lower- and mixed-case names
  are unchanged. Affects graphs whose collections keep upper-case names, typically ones
  loaded from Snowflake or Oracle sources. CSI naming already used its own
  case-insensitive `singularize` and is unaffected. Same fix as relational-schema-analyzer
  0.9.0 and r2g 0.4.2.

## 0.14.1 — 2026-10-05

### Fixed
- **An edge field that copies its endpoint collection names is no longer taken for the
  relationship type.** On the IAM demo database every dedicated edge collection
  (`CAN_ACCESS`, `CAN_ASSUME`, `ASSOCIATES`, …) also stores `destination_sub_type`, a copy
  of the target collection's name. 0.14.0 accepted it as the discriminator, mapping
  `CAN_ACCESS` as `GENERIC_WITH_TYPE` into relationships named `aws_ec2_instance`,
  `aws_s3_bucket`, …, so consumers could not express `[:CAN_ACCESS]`. For edge
  collections, a candidate field whose observed values are (≥ 90 % by mass,
  `ENDPOINT_MIRROR_FRACTION`) the names of the collection's own from/to collections is now
  dropped before every acceptance path. Verified on the live IAM database: the `IAM_DEMO`
  mapping now has its 20 real relationship types, each `DEDICATED_COLLECTION`. A genuine
  relation field next to such a mirror is still picked, and without endpoint data the
  rule does nothing.

## 0.14.0 — 2026-09-14

### Changed
- **LPG type detection converged on the analyzer (CDF unified-architecture paper Q-5,
  step 4).** Three detectors existed — this analyzer's, `arango-ontoextract`'s and
  `arango-cypher-py`'s — and could give three answers to "what is the type field" for one
  database. Ownership was decided as the analyzer's (AK, 2026-09-11); this release ports
  what the other two had and this one lacked, so they can consume the CSI `LABEL` /
  `GENERIC_WITH_TYPE` entries instead of re-detecting:
  - **Tier-1 acceptance on coverage alone.** `type`, `_type`, `entityType`, `@type`,
    `entity_type` (documents) and `type`, `relation`, `relationship`, `relType`,
    `predicate` (edges) are unambiguous type names and are now accepted when broadly
    present, regardless of the distinct-count acceptance bound — so a 40-type graph is
    recognised as LPG at the default bound instead of collapsing to one collection-named
    class. The bound (`MAX_TYPE_FIELD_DISTINCT_VALUES`, scaled by `max_entity_types`)
    still governs tier-2 names (`label`, `category`, `kind`, …), which may equally hold a
    display value. A single observed value is never tier-1 evidence (the dedicated-edge
    `relation = "<collection>"` fallback is unchanged). **Behaviour change:** where the
    0.13 contract rejected a `type` field with more than 32 distinct values at the default
    bound, 0.14 accepts it and maps the sampled top-K values, reporting the rest in
    `entityTypeCaps` / `relationshipTypeCaps` (or all of them under a raised cap /
    full-label-set mode).
  - **Candidate names** `@type`, `entity_type`, `category`, `relationship`, `predicate`
    added to the allow-list and preference order.
  - **Endpoint type fields on edges.** When sampled edges carry `_fromType` / `_toType`
    (or `fromType` / `toType`, `_from_type` / `_to_type`), per-relation entity types are
    resolved from those fields with one `COLLECT` and no `DOCUMENT()` lookups — and even
    when the vertex collections have no detectable discriminator. The snapshot records
    `edge_endpoints.endpoint_type_fields`.

### Fixed
- **Plain attributes no longer split a collection into per-value `LABEL` entities.** A
  broadened (non-allow-listed) field name is probed as a discriminator only when it carries
  a type-like token (`type`, `kind`, `class`, `category`, `label`) — `rel_kind`, `etype`,
  `node_class` still qualify; `priority`, `name`, `mcc`, `amount`, `since`, `ip` and `role`
  (an attribute of an edge, not its type) do not. Found by the Integration eval gate:
  `financial_fraud_detection` predicted 23 entities against 7 gold (`cases.priority` →
  `Priority0..4`, `customers.name` → `Name0..4`, …) and `seen_by.role` became ten relation
  types. The regression dates from 0.3.x, when the reserved-word `COLLECT` fix made
  discriminator queries run on ArangoDB 3.12 for the first time — the July baseline had
  scored a detector that never executed.
- **Eval runner analyses each fixture alone.** `run_eval` now drops every user graph and
  collection before materialising the next fixture. Previously each fixture after the first
  was scored together with its predecessors' collections (13, 18, 24, 28 predicted entities
  against 6 gold, growing in run order), and the committed baseline had been recorded that way.
- **`eval/baselines/ci_no_llm_baseline.json` regenerated** from the corrected runner and
  detector (2026-09-14). Against the 2026-07-17 baseline no metric regresses; entity and
  relationship F1 reach 1.00 on nine of ten fixtures and mapping-style accuracy on the
  generic variants rises from 0.00 to 1.00. Future regressions are measured from here.

## 0.13.1 — 2026-09-14

### Changed
- **CSI `provenance.validTimeSource` admits all five producer values.** The 0.13.0 schema
  enumerated only the two values this analyzer emits (`observed`, `fingerprint-continuity`).
  The relational twin (`relational-schema-analyzer` 0.8.0, `DESIGN-ADDENDUM-bitemporal.md`
  §2.2) also emits `catalog`, `event` and `file`, and `r2g export-csi` validates against
  this schema on write — so a catalog-dated Snowflake schema was rejected by the shared
  contract. The enum is now `catalog | event | file | fingerprint-continuity | observed`,
  strongest to weakest; this analyzer's own emission is unchanged. Converged with r2g 0.4.1,
  which de-vendors this file (prefers the installed analyzer's copy) and tests for drift.
- Dev extras: `conceptual-taxonomy` added (the taxonomy wiring tests require it); `ruff`
  banded to 0.16; `.cursor` excluded from ruff. CI had been red on these since 2026-08-22.

## 0.13.0 — 2026-09-12

### Added
- **Bitemporal stamping (PRD §3.13.5).** Every result and CSI document now carries both
  clocks the downstream temporal store (AOE) needs: **transaction time**
  (`metadata.transactionTime` / CSI `provenance.transactionTime`, an explicit alias of the
  now-always-present `analysisCompletedAt`) and **valid time** (`validTime.from` +
  `validTimeSource`). ArangoDB exposes no DDL timestamps, so `validTime.from` is bounded from
  fingerprint continuity: `observed` (this run's completion) with no prior; carried back to the
  earliest run whose shape fingerprint matches (`fingerprint-continuity`) when a prior run is
  threaded through `analyze_incremental` (`unchanged` / `stats_changed` preserve the chain,
  `shape_changed` resets to `observed`). `predecessorFingerprint` links versions. `validTime.to`
  is never set here (the temporal store closes intervals). Additive and backward-compatible:
  v1 tool-contract consumers are unaffected; the CSI schema gains the keys as optional. New
  `provenance.compute_valid_time` / `prior_valid_from`. Converged with the
  `relational-schema-analyzer` twin. Commissioned by the CDF unified-architecture paper.
- **Prior-run input on the tool contract + CLI.** The pre-existing shared field
  `input.previousAnalysis` (already required by `diff`) now also routes `analyze` through
  `analyze_incremental`, and the CLI exposes `analyze --prior-run FILE` (a saved result or its
  bare analysis). This is how a contract consumer (e.g. CDF) obtains fingerprint-continuity
  valid time — previously reachable only via the Python API. Reuses the existing field rather
  than minting a new one, keeping this project / `relational-schema-analyzer` / CDF converged.
  Per-run bitemporal stamps are now also stripped from the filesystem cache payload (they are
  re-stamped on every cache hit), matching the existing provenance-strip.

## 0.12.1 — 2026-08-21

### Added
- **FK inference can target any single-column candidate key, not only `_key`.** A reference
  whose name resolves a foreign collection *and* names one of its single-column unique-indexed
  fields (e.g. `chunks.document_code → documents.code`, where `code` is unique but not the
  document key) is now proposed — the natural-key case common when data is landed from a
  relational source. Unique-field targets rank one notch below the collection key (−0.05);
  id/key/camel references still target the key only; uniqueness supplies the many-to-one
  direction (a non-unique field is never a target); composite unique constraints stay out of
  the single-column path; the type check is unchanged. Mirrors the equivalent
  `relational-schema-analyzer` fix, keeping the two engines converged.

### Fixed
- **`detectForeignKeys` / `sampleForeignKeyOverlap` were unreachable through the v1 tool
  contract.** `tool.py` read both `analysisOptions` keys, but they were not declared in
  `request.schema.json`, and `analysisOptions` is `additionalProperties: false` — so a request
  that set them was rejected at validation, leaving document-modelled foreign-key inference
  (§6.2) reachable only via the Python API. Declared both options in the request schema (both
  copies), documented them in PRD §3.8/§4.7, and added a parity guard test. The Python default
  (`detect_foreign_keys=False`) is unchanged.

## 0.12.0 — 2026-08-18

### Fixed
- **LPG discriminator detection was inert on ArangoDB 3.12** (fixes downstream REQ-116).
  `snapshot._detect_type_fields_via_collect` built its `COLLECT` query with an **unquoted
  `distinct` projection key** — an AQL reserved word — so ArangoDB 3.12 rejected the query with
  `[ERR 1501] syntax error`. The failure was swallowed by a broad `except`, leaving
  `sample_field_value_counts` empty, so every discriminated collection fell through to
  `PG_ENTITY_COLLECTION` instead of `LPG_LABEL` — the library reported success while producing
  naive one-class-per-collection output. The key is now quoted. Committed in `d485d03` but never
  released: PyPI `0.11.0` predated the fix while repo `0.11.0` contained it; this release ends
  that version collision.

### Changed
- **The swallow that hid the bug is no longer silent.** `_detect_type_fields_via_collect` now
  catches `ArangoServerError` specifically and logs each swallowed query failure — plus a
  per-collection summary — at `WARNING`; a broad fallback still degrades gracefully but is
  logged. A one-character AQL error can no longer masquerade as "this field has no values."

### Added
- **`FOREIGN_KEY` and `JOIN_TABLE` relationship mapping styles** (PRD §3.3) — SQL-style attribute
  references and reified junction collections.
- **Foreign-key inference engine** (`fk_inference.py`) + `ArangoValueSampler` (`fk_sampler.py`),
  ported from `relational-schema-analyzer`; opt-in value-containment sampling under a bounded
  probe budget with `metadata.foreignKeyStatus` (PRD §6.2). FK detection and taxonomy discovery
  are now wired into the analyzer.
- **Conceptual-taxonomy (class-abstraction) discovery** (`taxonomy.py`, PRD §6.3), delegated to
  the optional `conceptual-taxonomy` library.
- **LPG full-label-set mode** (`min_type_value_count`) — retain the complete discriminator
  vocabulary rather than only the top-K (PRD §3.4).
- **CSI CC-12 OWL naming** applied by default in `to_csi` and enforced by `validate_csi`.
- **`analysisOptions.entityStrategy`** (`auto` | `collection`) exposed in the v1 tool contract
  (PRD §3.8), backing the existing Python `entity_strategy` override.
- **Real-ArangoDB regression test** for LPG discriminator detection
  (`tests/integration/test_lpg_discriminator_regression.py`) — asserts `sample_field_value_counts`
  is non-empty and `detectedPatterns` contains `LPG_LABEL`; verified to fail when the reserved-word
  quoting is reverted (a fixture DB never parses the AQL, so it cannot catch this class of bug).

### Infrastructure / docs
- Repository renamed `arango-schema-mapper` → `arango-schema-analyzer`; publish workflow guarded
  to the canonical repo; local `scripts/publish.sh` token-based publish path added.
- PRD documentation for the above (§3.3/§3.4/§6.2/§6.3/§3.8); denormalization-detection proposal.

## 0.11.0 — 2026-07-17

### PRD drift closure (5 gaps from 2026-07-16 prd-sync)

- **Temporal element provenance (PRD §3.13.2).** Every conceptual
  entity/relationship and physical-mapping entry now carries `firstSeenAt` /
  `lastValidatedAt` alongside the existing `source` tag. Fresh analyses stamp
  both; the incremental `unchanged` / `stats_only` branches restamp
  `lastValidatedAt` (fingerprint match = revalidation); a full re-analysis via
  `analyze_incremental` carries `firstSeenAt` forward for elements that
  survived the schema change. New `provenance.stamp_temporal_provenance` /
  `carry_forward_first_seen` helpers.
- **Cache schema versioning + invalidate (PRD §4.1).** Cache payloads stamp
  `_cache.cache_schema_version` (`defaults.CACHE_SCHEMA_VERSION`); loading
  refuses and discards entries with a mismatched or missing version (existing
  caches recompute once). `AnalysisCache` gains the PRD-specified
  `invalidate(fingerprint)` (missing entries are a no-op).
- **CI eval regression gate (PRD §3.12.3).** New
  `eval.report_regressions(current, baseline)` and `schema-analyzer eval
  --fail-on-regression` (exit 1 when a gated quality metric — entity /
  relationship / domain-range F1, mapping-style accuracy — drops more than
  `EVAL_DELTA_THRESHOLD` vs the baseline, or a baseline domain/variant
  disappears; confidence is advisory). The Integration workflow now runs the
  deterministic no-LLM eval against the committed
  `eval/baselines/ci_no_llm_baseline.json`.
- **CI Python matrix (PRD §4.6).** Test matrix extended to Python 3.13.

### Collection-per-entity strategy for pure-PG schemas

- **`entity_strategy="collection"`.** Opt-in override on
  `analyze_physical_schema` (sync + async) that skips type-discriminator
  inference: one entity per document collection (`COLLECTION`), one
  relationship per edge collection (`DEDICATED_COLLECTION`). Deterministic, no
  LLM. Fixes the auto heuristic shattering a pure property-graph schema into
  value-classes when a high-cardinality attribute (e.g. `region`) looks like a
  type tag. Default `"auto"` unchanged.

### Cypher vocabulary fidelity (docs/cypher-vocabulary-fidelity-bug-report.md)

- **Raw discriminator value kept as `aliases`.** `LABEL`-style entity mappings
  whose PascalCase name is lossy (`FIN_METRIC` → `FINMETRIC`) now carry the raw
  type value in `physicalMapping.entities[*].aliases`, flowing through the
  `cypher` export and `build_cypher_resolution_index`, so a Cypher author's
  `:FIN_METRIC` resolves without downstream normalization heuristics.
- **Transparent, configurable entity/relationship type cap.** The snapshot now
  records each candidate discriminator field's true distinct-value total
  (`sample_field_distinct_counts`) plus up to `SAMPLE_VALUE_OVERFLOW_K` (50)
  beyond-top-K values (`sample_field_value_overflow`). Discriminator values
  dropped by top-K sampling are reported in `metadata.entityTypeCaps` /
  `relationshipTypeCaps` (collection, type field, distinct total, dropped
  classes with counts) instead of vanishing silently. New
  `max_entity_types` parameter on `analyze_physical_schema` (sync + async) /
  `sample_value_top_k` on `snapshot_physical_schema` raises the cap; the
  discriminator acceptance bound scales with it. Redaction masks the new
  snapshot keys like their top-K counterparts. `SNAPSHOT_FORMAT_VERSION`
  bumped to 2 (fingerprint-keyed caches recompute once).

## 0.10.0 — 2026-07-04

### Advanced redaction: field-name masking with round-tripping (PRD §4.3)

- **`maskFieldNames` redaction mode.** Third composable LLM-egress redaction
  mode (alongside `stripSamples` / `maskFieldValues`). Replaces document *field
  names* with opaque, name-like `redacted_field_N` tokens before the snapshot is
  sent to the provider — across `candidate_type_fields`,
  `sample_field_value_counts` keys, `observed_fields.fields` / `by_type` value
  lists, `indexes[*].fields`, and sample-document keys — while preserving
  ArangoDB system fields (`_key` / `_from` / `_to` / …) and collection names.
- **Output round-tripping.** `AgenticSchemaAnalyzer` builds a snapshot-wide
  name→token map, applies it to the prompt snapshot, then un-masks the model's
  response (`redaction.unmask_field_names`) so the conceptual schema and physical
  mapping carry the **real** field names. Un-masking is an exact regex match on
  `redacted_field_<int>`, robust to tokens appearing standalone (property names)
  or embedded in prose (descriptions); unknown tokens are left intact. New
  `build_field_name_map` / `unmask_field_names` helpers; `RedactionOptions`
  gains `mask_field_names`. Exposed via `analysisOptions.redaction.maskFieldNames`.

### Caller-supplied domain context (PRD §4.7)

- **`domainContext` request field / `AgenticSchemaAnalyzer(domain_context=...)`.**
  Callers can now supply explicit business-domain priors (a domain-name string,
  or an object `{domain, description, entities, relationships}`) that override
  automatic `detect_domain` detection for the LLM prompt. Optional
  `entities`/`relationships` populate the "typical vocabulary" prompt block.
  Provided context is authoritative (`metadata.detectedDomainConfidence = 1.0`);
  new helper `domain_detect.domain_hint_from_context`. Falls back to auto-detect
  when unset.

### Incremental re-analysis + change-state detection (PRD §3.13.3)

- **Stored change-detection fingerprints.** Every analysis now stamps
  `metadata.shapeFingerprint` (collections + types + index digests) and
  `metadata.countsFingerprint` (shape + per-collection row counts) via the cheap
  `fingerprint_physical_shape` / `fingerprint_physical_counts` probes, so a later
  re-probe can decide whether a refresh is warranted without a full snapshot.
- **`assess_change_state(db, prior_shape, prior_counts)`.** Derives the
  four-valued state: `unchanged`, `stats_changed`, `shape_changed`, `no_cache`.
- **`refresh_statistics(db, prior)`.** Stats-only refresh: preserves the cached
  conceptual schema + physical mapping and recomputes only the statistics block
  (from a minimal `db.collections()` snapshot — no discriminator detection,
  sampling, OWL, or LLM), updating `countsFingerprint` and stamping
  `metadata.incrementalRefresh = "stats_only"`.
- **`AgenticSchemaAnalyzer.analyze_incremental(db, prior=...)`.** Orchestrates
  the above: `shape_changed`/`no_cache` → full analysis; `stats_changed` →
  stats-only refresh; `unchanged` → returns the prior annotated
  `incrementalRefresh = "unchanged"`. New module `schema_analyzer/incremental.py`;
  `assess_change_state` / `refresh_statistics` exported from the package root.

## 0.9.0

### Named-graph membership + scoping

- **Graph membership (default).** New `schema_analyzer/graph_membership.py` labels
  which named graph(s) each entity/relationship belongs to — derived from the
  snapshot's graph definitions — and stamps `metadata.graphMembership`
  (per-graph entity/relationship/collection lists + an `ungraphed` bucket) plus
  a per-entry `physicalMapping[*].graphs` list. Membership is many-to-many.
  Snapshot-only; absent (no-op) when the database has no named graphs.
- **Graph scoping (opt-in).** `snapshot_physical_schema(..., graph_scope=NAME)`
  / `AgenticSchemaAnalyzer.analyze_physical_schema(..., graph_scope=NAME)` /
  `analysisOptions.graphScope` restrict analysis to one named graph's
  collections (edge collections + their from/to vertices + orphans), bounding
  cost / LLM egress / focus. `INVALID_ARGUMENT` if the named graph is missing.
- **Bugfix (graph properties parsing).** `_summarize_graph_props` now accepts
  python-arango's normalized snake_case shape (`edge_definitions` with
  `edge_collection` / `from_vertex_collections` / `to_vertex_collections`,
  `orphan_collections`) in addition to the raw HTTP camelCase shape. Previously
  `graphs_detailed` edge definitions were empty for real databases (masked
  because endpoint resolution falls back to edge sampling) — this also feeds
  sharding-profile and the new membership/scoping features correctly.

### Conceptual Schema Interchange (CSI) v1

- New `schema_analyzer/csi` package defining a **direction-agnostic interchange
  document** so this library and a forward relational→graph tool (e.g. R2G) can
  exchange a conceptual model + ArangoDB physical mapping cleanly. A CSI doc is
  the three blocks `conceptualModel` (≡ `conceptualSchema`),
  `arangoPhysicalMapping` (≡ `physicalMapping`), and a small `provenance`
  envelope (`producer`, `direction` reverse/forward, `source`, `confidence`).
  Detection enrichments ride along as optional additive fields.
  - `to_csi(analysis, *, direction, source, ...)` produces a CSI doc;
    `from_csi(csi)` adapts one back into the `{conceptualSchema, physicalMapping,
    metadata}` shape this library's `diff_analyses` / `compute_gold_comparison` /
    quality / export consumers accept — so an R2G-produced CSI can be audited
    here directly.
  - Standalone JSON Schema shipped in both `docs/csi/v1/csi.schema.json` and the
    bundled `schema_analyzer/csi/v1/csi.schema.json` (kept byte-identical, with a
    parity test); `load_csi_schema_v1()` / `validate_csi()` helpers.
  - New v1 tool operation **`csi`** (`input.analysis` → `result.csi`) exposes it
    over the JSON contract / MCP, alongside `export` / `owl` / `diff` / `resolve`.

### Quality metrics expansion — gold comparison + metric history (PRD §3.12.3)

- **Gold-standard comparison.** New `compute_gold_comparison(conceptual,
  reference)` in `schema_analyzer/quality.py` scores the conceptual schema's
  entities and relationship types (precision/recall/F1, name-normalized) against
  a supplied domain-pack-style reference. When a reference is provided,
  `build_quality_block` adds a `gold` block to `metadata.qualityMetrics` and
  folds its overlap into `healthScore` as a weighted component. Wired through a
  new `AgenticSchemaAnalyzer(gold_reference=...)` constructor arg and the
  `analysisOptions.goldReference` v1 request option.
- **Metric history.** New `schema_analyzer/metric_history.py` distills each run
  into a compact `metric_snapshot` (healthScore, confidence, key structural /
  grounding ratios, gold overlap, run id / fingerprint / provenance) and
  maintains an append-only history with `append_to_history`,
  `summarize_history` (min/max/mean/latest/delta trend lines), and a
  filesystem-backed store (`load_history` / `save_history` / `record_metrics`).
  Pure and DB-free; accepts an `AnalysisResult` or a serialized dict
  (snake_case or camelCase metadata keys).

### GraphRAG template detection (PRD §6.2)

- New `schema_analyzer/graphrag.py` — deterministic, snapshot-only recognition
  of a retrieval-augmented-generation graph: text **chunks** (embedding/vector
  fields or chunk-like names + text), extracted **entities**, **similarity**
  edges, chunk→entity **mention** edges, and vector indexes. Brand-agnostic and
  complementary to the Autograph product detector (`arango_products.py`).
  Emits `metadata.graphRag` (classification + evidence + low/medium/high
  confidence) and tags participating physical-mapping entries with
  `graphRagRole` (`chunk`/`entity`/`similarity`/`mention`). `isGraphRag` is only
  asserted when ≥2 signal categories fire, to avoid false positives. Documented
  in both v1 response-schema copies.

## 0.8.0

### Transpiler export contract (PRD §6.4, adapter integration)

- **SPARQL export now emits `datatypeProperties`.** `export_mapping(target="sparql")`
  previously emitted only `classes` + `objectProperties`; it now also lists each
  entity's literal attributes as datatype properties (`iri`, `localName`,
  `label`, `domain`, `attribute`, `physical`), so a SPARQL→AQL transpiler can
  resolve literal-valued triple patterns (`?u :email ?e`) to a document-field
  access on the owning collection — not just entity/relationship patterns. The
  `SparqlExport` response-schema `$def` documents the new array (both the bundled
  and published copies, kept byte-identical). Additive and backward compatible.
- **New `docs/transpiler-integration.md`** — the contract for transpiler authors:
  how to consume the Cypher resolution index (`resolve`) and the SPARQL
  vocabulary view (`export`) to generate injection-safe AQL, including variable
  renaming, the `error`-instead-of-`aql` incomplete-mapping path, and datatype vs
  object property resolution. Documents that this library produces the *map*;
  query translation stays in the transpiler (e.g. `arango-cypher`).

### MCP remote transports + auth (PRD §3.11)

- The MCP server (`schema_analyzer/mcp_server.py`) now serves **sse** and
  **streamable-http** in addition to **stdio**, selectable via
  `--transport / --host / --port` (env fallbacks
  `SCHEMA_ANALYZER_MCP_TRANSPORT / _HOST / _PORT`). stdio remains the default,
  so existing invocations are unchanged.
- **Bearer-token auth for remote transports.** Set `SCHEMA_ANALYZER_MCP_TOKEN`
  and every HTTP request must carry `Authorization: Bearer <token>`
  (constant-time compared; missing/invalid → `401 UNAUTHENTICATED`). When
  unset, the server starts but logs a loud warning. The existing `run_tool`
  trust boundary (`SCHEMA_ANALYZER_ALLOWED_HOSTS` / `SCHEMA_ANALYZER_CACHE_ROOT`)
  is enforced for every transport.
- **Typed per-operation tools.** Alongside the generic `arangodb_schema_analyzer_run`
  / `_run_json`, the server now registers
  `schema_analyzer_snapshot | analyze | export | docs | owl` matching the §3.11
  surface, so MCP clients get typed parameters instead of one opaque request dict.

### Confidence calibration from eval feedback (PRD §3.12.3 / §6.5)

- New `schema_analyzer/eval/calibration.py` pairs each eval run's
  self-reported `metadata.confidence` with its realized quality (mean of
  entity / relationship / domain-range F1 and mapping-style accuracy) to
  measure whether confidence is calibrated and where the review gate should
  sit. Pure and DB-free — operates on report-entry dicts, so it runs on live
  results or a saved report and is unit-tested without ArangoDB.
  - `compute_calibration(entries)` returns a reliability curve (per-bin
    predicted-confidence vs observed-quality), **ECE** / **MCE** / **Brier**
    summaries, an overconfidence `gap` (mean confidence − mean quality), and a
    `recommended_review_threshold` derived by maximizing Youden's J of the
    `review_required = confidence < threshold` gate against a binary
    "good run" label (`observed quality ≥ quality_target`). Inputs, formula,
    and failure modes (empty input, all-good / all-bad non-discriminative
    cases) are documented per the §3.12.3 requirement.
  - `format_calibration_report(cal)` renders a human-readable table; the
    `eval` CLI now prints calibration after the score table.
  - **Eval report shape:** `save_eval_report` now writes
    `{"runs": [...], "calibration": {...}}` instead of a bare list.
    `compare_reports` reads both shapes (legacy list baselines still diff) and
    appends a calibration-drift section (gap / ECE / Brier / recommended
    threshold, baseline vs current) so drift is visible release-over-release.
  - New exports from `schema_analyzer.eval`: `compute_calibration`,
    `format_calibration_report`, `observed_quality`, `calibration_from_results`.
  - New tunables in `defaults.py`: `DEFAULT_CALIBRATION_BINS` (10),
    `DEFAULT_CALIBRATION_QUALITY_TARGET` (0.7).

## 0.7.0

### Internal refactor (no behavior change)

- Split the two largest modules for maintainability and isolated testing:
  `analyzer.py` (894→648 lines) extracted its post-inference enrichment pipeline
  into `enrichment.py`; `snapshot.py` (928→696 lines) extracted its DB-free
  type-discriminator heuristics into `type_detection.py`. Public import paths
  are preserved.

### CLI convenience commands

- New subcommands that connect to a database and emit a single artifact without
  hand-authoring v1 request JSON: `arangodb-schema-analyzer snapshot|analyze|docs|owl`
  with `--url/--database/--user/--password|--password-env-var`, plus
  `--provider/--model/--api-key-env-var` (analyze/docs/owl) and `--format`
  (owl). The default stdin/stdout tool mode and `eval` are unchanged.
- **Contract fix:** `metadata.vci` / `metadata.rdfTopology` are now declared
  nullable in the v1 response schema (they serialize as `null` when no signal
  is found); a baseline analyze response previously failed internal validation.

### New v1 tool-contract operations

- **`diff`** — structural diff of `input.previousAnalysis` vs `input.analysis`
  (wraps `diff_analyses`); result under `result.diff`.
- **`resolve`** — Cypher AQL resolution index from `input.analysis` (wraps
  `build_cypher_resolution_index`); result under `result.resolution`.
  Both promote previously library-only helpers to first-class operations.

### Richer OWL export (PRD §6.3)

- Turtle export now emits **`rdfs:subClassOf`** hierarchy from shard families,
  **`owl:FunctionalProperty` / `owl:InverseFunctionalProperty`** +
  `phys:observedCardinality` derived from the statistics cardinality pattern, and
  **`owl:inverseOf`** from an explicit relationship `inverseOf` field.
- New **JSON-LD export**: `export_conceptual_model_as_jsonld(analysis)` and the
  `owl` operation's `outputOptions.owlFormat: "jsonld"` (returns `result.jsonld`).

### Roadmap detections

- **RDF-topology (RPT) detection + TRIPLE mapping style** (PRD §6.1/§6.2).
  Deterministic, snapshot-only. Recognizes RDF triple/quad stores via collection
  naming (`_triples`, `quads`, …) or a subject/predicate/object field signature,
  and `rdf:type` assertion edges via sampled predicate values. Emits
  `metadata.rdfTopology` and annotates affected physical-mapping entries with
  `tripleCandidate: true` + a `triple` (`{"style": "TRIPLE"}`) block alongside the
  native style.
- **Vertex-Centric Index (VCI) detection** (PRD §6.1/§6.2). Deterministic,
  snapshot-only. Relationship mappings whose edge collection carries a
  persistent index rooted at `_from`/`_to` plus discriminator fields, and/or
  edge attributes that duplicate endpoint-vertex properties, gain a `vci` block
  (`indexLevel` with access pattern out-edge/in-edge/both + participating
  fields; `denormalization` with duplicated fields and source collections) and
  `vciCandidate: true` *alongside* the existing style. A `metadata.vci` summary
  lists the relationships involved. Also fixes a latent gap where the LLM path
  dropped `metadata.multitenancy` from the typed result.

### Transpiler, lineage & egress features (Milestone B)

- **SPARQL export target.** `export_mapping(analysis, target="sparql")` (and the
  v1 `export` operation with `outputOptions.exportTarget="sparql"`) emits an RDF
  vocabulary view — classes, object properties with IRIs/domains/ranges —
  annotated with the physical mapping so a SPARQL→AQL transpiler can resolve
  triple patterns to collections and edge traversals. The response contract
  gains a `SparqlExport` shape.
- **Cypher resolution adapter.** New `build_cypher_resolution_index(analysis)`
  precomputes, per entity label and relationship type, the injection-safe AQL
  match/traversal fragment a Cypher transpiler would otherwise re-derive;
  incomplete mappings are reported with an `error` block instead of crashing.
- **Analysis diff.** New `diff_analyses(previous, current)` (PRD §3.13.3)
  returns added/removed/changed entities and relationships, mapping-style flips,
  and the health-score delta — for stale detection and re-analysis workflows.
- **Element-level provenance.** Every conceptual entity/relationship and
  physical-mapping entry is tagged with `source` (`llm` / `baseline` / `human`,
  PRD §3.13.2); reconciliation-backfilled collections are correctly attributed
  to `baseline` even on an LLM run, and pre-existing `human` tags are preserved.
- **LLM redaction modes.** New `analysisOptions.redaction` (`stripSamples`,
  `maskFieldValues`, PRD §4.3) scrubs sampled documents and concrete field
  values from the snapshot before LLM egress while preserving structure; the
  local snapshot used for baseline/reconciliation/statistics is unaffected.

### Quality & developer experience (Milestone A)

- **Quality metrics + health score.** Every analysis now stamps
  `metadata.qualityMetrics` (deterministic structural signals — connectivity,
  orphan ratio, property richness, dangling-relationship consistency — plus
  grounding signals that check the physical mapping against the snapshot) and
  a normalized 0–100 `metadata.healthScore` composite (PRD §3.12.3). See
  `schema_analyzer/quality.py`. The v1 response contract documents both fields
  (`metadata` already allowed additional properties, so this is backward
  compatible).
- **mypy is now a blocking CI gate.** The `pydantic.mypy` plugin is enabled and
  the previously-tolerated type backlog (python-arango `Result[...]` unions,
  alias mismatches, `Any` leaks) was cleared. A small typed adapter,
  `schema_analyzer/_arango.py`, centralizes the synchronous-path casts.
- **Coverage floor raised 65% → 80%**, with new tests for the LLM retry/repair
  loop, the async analysis path, and the stdlib OpenRouter provider.
- **Contract-parity test.** `tests/test_tool_contract_schema_parity.py` asserts
  the documented (`docs/tool-contract/v1`) and bundled
  (`schema_analyzer/tool_contract/v1`) JSON schemas stay byte-identical.
- **Async path verified.** All shipped providers implement `agenerate`; the
  async `analyze_physical_schema_async` entrypoint now has end-to-end coverage.

## 0.6.1

Bugfix and hardening release. No new user-facing features and no
intentional breaking changes; existing v1 contract callers and
programmatic consumers continue to work unchanged.

### Tool contract (v1)

- **Drop `outputOptions.pretty`** from the request schema. The field was
  declared in 0.6.0 but never read by `run_tool`; pretty-printing has
  always been a CLI / caller concern. Strict callers passing `pretty`
  must remove it to keep validating.
- **Honor `outputOptions.includeSnapshotFingerprint`.** Default `true`
  (previous behavior). Setting `false` now actually omits
  `tooling.snapshotFingerprint` from the response.
- **Bound request size.** `maxLength` on string fields (URL ≤ 2048,
  password ≤ 1024, system prompt ≤ 65536, etc.) and `maxItems` on
  request-side analysis arrays (`entities` / `relationships` ≤ 50000,
  `properties` ≤ 100000). Closes a DoS surface on any process exposing
  the v1 contract over MCP / RPC. Requests within historical sizes are
  unaffected.

### Security hardening

- **Cache directory containment.** New optional `SCHEMA_ANALYZER_CACHE_ROOT`
  env var. When set, every resolved cache directory must live under the
  configured root; `..` traversal is rejected.
- **Connection host allowlist.** New optional
  `SCHEMA_ANALYZER_ALLOWED_HOSTS` env var (comma-separated host[:port]).
  When set, `connection.url` requests targeting other hosts are
  rejected before any database call. Unset preserves the historical
  trust-the-caller behavior for local CLI use.
- **Cache file permissions.** Filesystem cache writes are now `chmod 0o600`
  on POSIX hosts so cached samples are owner-only on shared systems.
- **OpenRouter provider hardening.** HTTP error bodies are scrubbed for
  bearer-token / `api_key` / `sk-…` patterns before being attached to
  `SchemaAnalyzerError`; HTTP redirects are blocked via a custom opener
  so a typo'd `base_url` cannot silently relay credentials to a
  different host.
- **LLM output allowlist.** Reconciliation now strips any
  `collectionName` / `edgeCollectionName` produced by the LLM that does
  not appear in the live snapshot, before backfill runs. Bind-parameter
  AQL already prevented injection; this closes the integrity gap so
  downstream consumers cannot trust hallucinated names.

### Internal refactor (no behavior change)

- Consolidated three near-duplicate `entity_property_names` helpers into
  one in `utils.py`; fixes a latent bug where dict-shaped properties
  were silently skipped in `tenant_scope`.
- Added shared helpers: `normalize_analysis_dict`,
  `iter_edge_definitions`, `index_edge_definitions_by_collection`,
  `split_domain_tokens` in `utils.py`; `import_optional_sdk` and
  `wrap_provider_call` in `providers/base.py`.
- Unified sync / async retry policy in `workflow.py` via a shared
  `_retry_decision` helper.
- Routed all hardwired tunables through `defaults.py`
  (`BASELINE_NO_LLM_CONFIDENCE`, `OPENROUTER_*`, `DEFAULT_*_MODEL`,
  `STATISTICS_*`, `SNAPSHOT_FORMAT_VERSION`, `DEFAULT_OWL_*_IRI`,
  `DEFAULT_EVAL_*`).
- Pre-compiled the default tenant-collection naming regex in
  `multitenancy.py`.
- Added `fresh_database` pytest fixture in `tests/conftest.py`;
  integration tests now reuse it.

### Documentation

- README: documented `--verbose` long form and the `[dev]` /
  `[openrouter]` extras; fixed regex backtick escaping in the config
  table.
- PRD: marked the MCP server as shipped (no longer "future"); widened
  the testing matrix to Python 3.10–3.13 to match the classifiers;
  documented the new env-driven security knobs in §4.3.
- CONTRIBUTING: corrected the project tree to list every `__init__.py`;
  documented `scripts/run_reverse_engineering_eval.py` as an ad-hoc
  developer runner.
- `.env.example`: clarified that `ARANGO_HOST` / `ARANGO_PASSWORD`
  fallbacks apply only to the eval CLI, plus examples for the new
  `SCHEMA_ANALYZER_*` env vars.
- `docs/tool-contract/v1/`: synchronized the schema and example copies
  with the bundled package versions.

### Tests

- 353 unit tests passing (32 integration tests skip without
  `RUN_INTEGRATION=1`). New coverage in `tests/test_tool_security.py`,
  `tests/test_phase2_helpers.py`, and the expanded `tests/test_utils.py`.

## 0.6.0

Additive, non-breaking. Existing exports continue to validate against
the v1 contract unchanged.

### New features

- **Shard-family detection (`physicalMapping.shardFamilies`).**
  Implements PRD §6.2 bullet 5. A *shard family* groups conceptual
  entities that share an identical property set and a common
  CamelCase / snake_case suffix — the structural fingerprint of the
  per-source / per-repository / per-stream collection-duplication
  pattern (e.g. `IBEX_Documents` / `MAROCCHINO_Documents` /
  `MOR1KX_Documents` / `OR1200_Documents` ⇒ family `Document`).

  Detection is deterministic, snapshot-only (no DB round-trip, no LLM
  call). Each family carries:

  - `name` / `suffix` — family label and the verbatim shared suffix.
  - `discriminator` — `{source: "field", field: <name>}` when every
    member declares a candidate discriminator field (default
    candidates: `repo`, `source`, `stream`, `upstream`); otherwise
    `{source: "collection_prefix"}` and the discriminator value is
    drawn from each member's name prefix.
  - `sharedProperties` — sorted property-name list (the bucket key).
  - `members[]` — for each member entity, its conceptual name,
    underlying `collectionName`, and `discriminatorValue` (the
    name-prefix portion).

  Downstream impact: NL→Cypher prompt builders and UI mapping panels
  can now emit UNION-aware guidance instead of silently picking one
  member alphabetically (the IBEX/MAROCCHINO/MOR1KX/OR1200 first-in-
  summary bias, defect D7 in `arango-cypher-py/docs/schema_inference_bugfix_prd.md`).

  Output is sorted by `(name, suffix)` for deterministic golden-snapshot
  output. `shardFamilies` is omitted entirely when the input has no
  usable entity dict; an empty list (`[]`) means detection ran and
  found no families (consumers can distinguish "didn't run" from "ran,
  found none").

### Tunables (`schema_analyzer/defaults.py`)

- `MIN_SHARD_FAMILY_SIZE` (default `2`) — minimum members for a family.
- `MIN_SHARD_FAMILY_SUFFIX_LEN` (default `4`) — minimum suffix length;
  short suffixes like `Op`/`Tx` are too noisy to be useful.
- `SHARD_FAMILY_DISCRIMINATOR_FIELDS` (default `("repo", "source",
  "stream", "upstream")`) — case-insensitive candidate field names
  probed in order; first one carried by *every* member wins.

### Backward compatibility

- `PhysicalMapping.shard_families` is `None` by default. `to_json`
  omits the `shardFamilies` key when `None`, preserving byte-identity
  with pre-detector output for callers that build mappings by hand.
- v1 response schema gains an additive `shardFamilies` array under
  `physicalMapping`. Existing fixtures continue to validate (the field
  is optional).
- No cache invalidation needed: `physical_fingerprint` is unchanged
  and the new field is purely additive.

## 0.5.0

Additive, non-breaking. Existing exports continue to validate against
the v1 contract unchanged.

### New features

- **Sharding-profile classification (`metadata.shardingProfile`).**
  First landing of the PRD §6.2 "Sharding-pattern detection" bullet
  (spec committed in `b3d4744`). The analyzer now classifies every
  analyzed database into one of five exclusive deployment styles, once
  per analysis:

  - `OneShard` — database-level `sharding == "single"`. Single-shard
    databases where cross-collection traversal never crosses DBServers.
    Carries an `oneShardLeader` hint when every user collection shares
    a consistent `distributeShardsLike` leader.
  - `DisjointSmartGraph` — at least one named graph is both
    `isSmart == true` and `isDisjoint == true`. The canonical
    ArangoDB multi-tenant pattern: traversal across the disjoint
    attribute is forbidden by the storage layer.
  - `SmartGraph` — at least one smart (but non-disjoint) named graph.
    Vertex collections share the smart attribute as their shard key;
    edge traversals are locality-aware.
  - `SatelliteGraph` — every user collection is a satellite (typical
    of meta-graph / ontology / reference databases).
  - `Sharded` — fall-through default for everything else; standard
    hash-sharded collections.

  Classification is deterministic and snapshot-only — no new DB round
  trip. Missing fields (older ArangoDB versions, restricted users
  whose `db.properties()` returned partial data) degrade to `Sharded`
  with `shardingProfile.status == "degraded"` and a human-readable
  `statusReason` instead of raising.

  The block carries per-graph evidence (`graphs[*].{isSmart,
  isDisjoint, smartGraphAttribute, vertexCollections,
  edgeCollections}`), per-collection evidence
  (`collections[*].{kind, numberOfShards, shardKeys,
  replicationFactor, distributeShardsLike, smartGraphAttribute,
  isDisjoint, graphName}`), the database-level properties the
  classifier used (`database.{sharding, replicationFactor,
  writeConcern}`), and a `collectionKindCounts` summary so downstream
  consumers can branch on the breakdown without iterating the full
  collections map.

  `metadata.shardingProfileStatus` mirrors `shardingProfile.status`
  for callers that only need the `"ok"` / `"degraded"` bit, matching
  the existing `metadata.statisticsStatus` convention.

- **Snapshot now carries `database` block and SmartGraph flags on
  graphs.** `snapshot["database"]` captures `{name, sharding,
  replicationFactor, writeConcern}` from `db.properties()`;
  `snapshot["graphs_detailed"][*]` now also carries `isSmart`,
  `isDisjoint`, `smartGraphAttribute`, `isSatellite` when the server
  exposes them. Unlocks the sharding-profile classifier without
  another DB probe; backwards-compatible (older consumers simply
  ignore the new keys).

### Backward compatibility

- The `database` block defaults to `{}` when `db.properties()` fails
  or is unavailable. Snapshot JSON schema is permissive
  (`additionalProperties: true`), so no consumer needs to change.
- `metadata.shardingProfile` is optional in the v1 response schema;
  pre-Unreleased cached analysis results load unchanged.
- One-time analysis-cache invalidation on upgrade.
  `fingerprint_physical_schema` hashes the whole snapshot dict, so
  adding `snapshot["database"]` and the per-graph SmartGraph flags
  changes every fingerprint exactly once; the first analysis after
  upgrade re-runs the LLM workflow and then caches normally. This is
  the standard behaviour whenever a new structural field lands — it
  matches the cache-reset behaviour of prior snapshot extensions
  (e.g. VCI flags in 0.3.0).

## 0.4.0

Additive, non-breaking. Existing single-tenant exports continue to
validate against the v1 contract unchanged.

### New features

- **#13 tenant-scope annotations.** The analyzer now classifies every
  entity in the physical mapping by its tenant role and stamps the
  result onto `physicalMapping.entities[*].tenantScope`. Three roles
  are recognised:

  - `tenant_root` — the entity that anchors the tenant hierarchy
    (default name: `Tenant`; configurable via
    `SCHEMA_ANALYZER_TENANT_ROOT_NAMES`).
  - `tenant_scoped` — belongs to a single tenant. Carries
    `tenantField` when the entity has a denormalised tenant-reference
    column (default regex: `^tenant[_-]?(id|key)$`, configurable via
    `SCHEMA_ANALYZER_TENANT_FIELD_REGEX`); omits it when the entity
    is only reachable from the tenant root via traversal.
  - `global` — cross-tenant reference data (e.g. `Cve`,
    `AppVersion`). Consumers MUST NOT add a tenant filter to queries
    against these collections.

  Detection is deterministic and depends only on the conceptual
  schema + physical mapping (no LLM call). It runs after
  reconciliation so backfilled entities are also classified, and
  before validation so the response-schema check covers the new
  field. Operators can pre-stamp `tenantScope` on any entry to
  override the heuristic — explicit annotations always win. BFS depth
  for traversal-only classification is capped at
  `TENANT_SCOPE_MAX_HOPS` (default 5; env-var overridable).

  A per-run summary lands in `metadata.tenantScopeReport` with
  `tenantEntity`, `denormScopedCount`, `traversalScopedCount`,
  `globalCount`, `tenantFieldRegex`, and a `discovery` breakdown by
  source (explicit / denorm-field / traversal).

  No-op (and no metadata block) when no tenant root is detected, so
  single-tenant graphs are byte-identical to their `0.3.0` exports.

### Tool contract additions (additive)

- `physicalMapping.entities[*].tenantScope` is now defined as an
  optional object with `role` (enum: `tenant_root` /
  `tenant_scoped` / `global`), optional `tenantField`, and optional
  `tenantEntity`. See the new `TenantScope` `$def` in
  `tool_contract/v1/response.schema.json`.
- `metadata.tenantScopeReport` is now defined as an optional object
  carrying the per-run classification summary.

### Configuration

New tunables in `defaults.py`:

- `TENANT_SCOPE_ROOT_NAMES = ("Tenant",)`
- `TENANT_SCOPE_FIELD_REGEX = r"^tenant[_-]?(id|key)$"`
- `TENANT_SCOPE_MAX_HOPS = 5`

Each is overridable at runtime via the matching
`SCHEMA_ANALYZER_TENANT_*` environment variable.

## 0.3.0

First PyPI release. Consolidates the quality + contract work originally
slated for `0.2.0` (issues #2-#6) with the cheap schema-change probes
(#7) and PRD amendment (#8) that landed on `main` shortly after.
Version `0.2.0` was prepared on `main` but never published; `0.3.0` is
the first tag to reach PyPI.

### Tool contract changes (breaking)

- **#6 key rename.** Property mappings now emit `field` (was
  `physicalFieldName`). Relationship mappings now emit
  `edgeCollectionName` and MUST NOT emit `collectionName` — the JSON
  schema rejects the latter. Entity mappings still use
  `collectionName` (unchanged). See `tool_contract/v1/response.schema.json`.
  Consumers that previously ran a `_normalize_analyzer_pm` /
  `_normalize_props` shim can delete it.

### New features

- **#7 cheap schema-change probes.** Two new top-level helpers in
  `schema_analyzer.snapshot` (re-exported from the package root):
  - `fingerprint_physical_shape(db, *, exclude_collections=None)` — hashes
    only the user-collection set, per-collection type (document vs edge),
    and per-collection sorted index digests (`type`, `fields`, `unique`,
    `sparse`, `vci`, `deduplicate`). Auto-generated index `name` / `id`
    are excluded so restarts and rebuilds don't produce false positives.
    Stable under ordinary INSERT / UPDATE / REMOVE writes.
  - `fingerprint_physical_counts(db, *, exclude_collections=None)` —
    shape fingerprint combined with `col.count()` per included
    collection; changes whenever the shape or any row count changes.
  Both probes read only python-arango primitives (`db.collections()`,
  `col.indexes()`, `col.count()`) — no AQL, no samples, no analyzer
  logic — so consumers can answer "has it changed?" in a few dozen
  milliseconds instead of running the full `snapshot_physical_schema`.
  Collection-level failures degrade gracefully (sentinel contribution)
  rather than raising. `exclude_collections` lets callers using a
  database-resident cache self-exclude their bookkeeping collection.
- **#3 statistics block.** `AgenticSchemaAnalyzer` now stamps
  `metadata.statistics` with per-collection counts, per-entity
  `estimated_count`, and a per-relationship bundle of `edge_count`,
  `source_count`, `target_count`, `avg_out_degree`, `avg_in_degree`,
  `cardinality_pattern` (`1:1` / `1:N` / `N:1` / `N:M`) and
  `selectivity`. When no live DB is available
  `metadata.statistics_status = "skipped_no_db"` and `statistics` is
  absent. Bounded AQL cost: one `LENGTH` per collection, one filtered
  `COLLECT` per LABEL / GENERIC_WITH_TYPE subset.
- **#5 reconciliation step.** After the LLM returns, the analyzer
  diffs its collection coverage against the snapshot and backfills any
  missing collections via baseline inference. The merge is reported in
  `metadata.reconciliation` with `llm_covered_collections`,
  `snapshot_collections`, `backfilled_collections`, and `strategy`; a
  user-visible warning is appended. No-op when the LLM's output is
  already complete.

### Quality

- **#4 discriminator hardening.** `_pick_best_type_field` now rejects
  candidate type fields that look like identifiers (`*Id`, `*_id`,
  `uuid`, etc.), carry too many distinct values
  (`MAX_TYPE_FIELD_DISTINCT_VALUES=32`), or cover too little of the
  collection (`MIN_TYPE_FIELD_COVERAGE_FRACTION=0.80`). Single-distinct-
  value edge discriminators are still accepted under the
  single-value-edge fallback. New tunables live in `defaults.py`.
- **#2 richer index flags.** `physicalMapping[...].indexes[*]` now
  propagates `vci`, `deduplicate`, and `storedValues` from the raw
  ArangoDB index metadata. Vertex-Centric Indexes are excluded from the
  `indexed=True` heuristic on properties.

### Documentation

- **#8 PRD §3.13.3 / §4.1 update.** The PRD now sanctions the two-
  fingerprint model (shape vs counts), a four-state change-status
  contract (`unchanged` / `stats_changed` / `shape_changed` /
  `no_cache`), stats-only refresh as the product behavior for
  `stats_changed`, storage-agnostic caching, and self-exclusion of
  database-resident cache collections from the shape fingerprint.

### CI / Release infrastructure

- Trusted-publisher GitHub Actions workflow (`publish.yml`) targeting
  PyPI and TestPyPI via OIDC — no long-lived tokens.
- `sdist` allow-list tightened in `pyproject.toml` so source
  distributions include only package code, licence, readme, changelog,
  and the tool-contract JSON schemas.
- `schema_analyzer/py.typed` added so downstream type checkers pick up
  the package's inline annotations.
- Ruff lint + format are enforced by CI; mypy runs in advisory mode.

## 0.2.0 (never published)

`0.2.0` was bumped on `main` as the planned first PyPI release but the
tag was never cut — #7 and #8 landed before release and the scope was
rolled forward into `0.3.0`. Everything originally slated for `0.2.0`
is part of `0.3.0` above.

## 0.1.0

### Initial release

- Physical schema snapshotting with deterministic ordering and fingerprinting
- Conceptual schema inference (entities, relationships, properties)
- Physical mapping generation (COLLECTION, LABEL, DEDICATED_COLLECTION, GENERIC_WITH_TYPE)
- AQL fragment helpers (`aql_entity_match`, `aql_relationship_traversal`) with injection-safe bind parameters
- LLM-assisted analysis with generate → validate → repair loop
- Provider support: OpenAI, Anthropic, OpenRouter (pluggable registry)
- Deterministic baseline inference when no LLM is configured (graceful degradation)
- Filesystem caching keyed by schema fingerprint with configurable TTL
- Tool contract v1: stable JSON API (stdin/stdout) with request/response schema validation
- CLI: tool mode (stdin JSON) and eval subcommand
- Output formats: analysis JSON, snapshot, export (Cypher), Markdown docs, OWL Turtle
- Evaluation harness with 5 domain packs, physical schema generator, and F1/accuracy scoring
- Eval report comparison for tracking quality regressions

### Quality improvements

- Centralized tunable defaults in `defaults.py` (LLM parameters, timeouts, confidence, cache)
- Unified `pascal_case()` utility replacing duplicate implementations
- Shared test helpers extracted into `conftest.py`
- Consolidated sync/async workflow via shared `_parse_and_validate()` helper
- Catch-all error handler in tool entrypoint for contract-shaped error responses
- Eliminated redundant snapshot work (tool passes pre-built snapshot to analyzer)
- TYPE_CHECKING guards for `StandardDatabase` imports
- Proper exception chaining (`raise ... from e`) across all providers and workflow
- Logging in tool.py (operation tracking) and cache.py (corrupt file warnings)
- CI: pip caching, integration tests trigger on PRs, coverage threshold at 65%
- Test coverage for: cache, docs, exports, OWL export, validation, providers, conceptual schema, CLI, tool happy paths
