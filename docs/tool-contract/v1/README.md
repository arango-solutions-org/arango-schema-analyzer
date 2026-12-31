# Tool Contract v1 (Schema Analyzer)

This document defines the **v1 JSON contract** for calling this project as a non-interactive tool from other agentic workflows.

## Overview

- **Request schema**: `request.schema.json`
- **Response schema**: `response.schema.json`
- **Examples**: `examples/`

The tool is designed to be callable via:

- **Library**: `schema_analyzer.tool.run_tool(request_dict) -> response_dict`
  (also re-exported as `schema_analyzer.run_tool`)
- **CLI**: `arangodb-schema-analyzer` (stdin JSON → stdout JSON)
- **MCP**: `arangodb-schema-analyzer-mcp` — MCP server for MCP-capable clients
  (requires the `[mcp]` install extra). Serves stdio (default), SSE and
  streamable HTTP; see [Trust model](#trust-model--operator-side-hardening) for the
  token a remote transport needs. The generic tools `arangodb_schema_analyzer_run` /
  `_run_json` take any request; `snapshot`, `analyze`, `export`, `docs` and `owl` also
  have typed tools (`schema_analyzer_<operation>`)

## Key principles

- **Stable**: `contractVersion` is required and must be `"1"`.
- **Non-interactive**: no prompts; all inputs are in the request JSON.
- **Structured errors**: failures return `ok=false` and an `error` object.
- **Secrets**: prefer `*EnvVar` fields instead of embedding secrets in JSON.

## Operations

- `snapshot`: connect to ArangoDB and return a deterministic physical schema snapshot
- `analyze`: snapshot + run the agentic analyzer, returning analysis JSON
- `export`: export analysis to a stable JSON contract for transpilers
  (`cypher` or `sparql` via `outputOptions.exportTarget`; additional targets
  may be added under the same operation without bumping `contractVersion`)
- `docs`: produce Markdown documentation from an analysis result
- `owl`: export conceptual schema + physical mapping as OWL
  (`turtle` by default, or `jsonld` via `outputOptions.owlFormat`)
- `diff`: structural diff of `input.previousAnalysis` vs `input.analysis`
  (added/removed/changed entities & relationships, mapping-style flips,
  health-score delta)
- `resolve`: flattened label/relationship-type → AQL resolution index for a
  Cypher transpiler, built from `input.analysis`
- `csi`: Conceptual Schema Interchange v1 document (`to_csi`) for
  `input.analysis`. `outputOptions.csiPublisherUri` (an absolute http(s) URI
  without query or fragment, one per published document) records
  `provenance.publisher.uri`, gives every mapping entry an id under it and also
  writes `physicalMapping` beside `arangoPhysicalMapping`; without it the
  document is unchanged. The URI may instead come from
  `input.analysis.metadata.publisherUri` (kept by `from_csi`). Ids already in the
  analysis are kept, never re-minted. The request fails with `INVALID_REQUEST`,
  naming the field or the offending ids, when the publisher URI is malformed, when
  `csiPublisherUri` and `metadata.publisherUri` differ, when carried ids belong to
  a different publisher, when a `propertyIds` entry names
  a property that no longer exists, or when the analysis uses a reserved key
  otherwise: `id` and `propertyIds` on a mapping entry, and `id` on a foreign-key
  `reference`, are reserved for mapping ids. An id is stable across a `from_csi`
  round trip. With `outputOptions.csiPrevious` published under the same
  `csiPublisherUri`, an entry at the same physical location (collection or table,
  field, path or column, edge collection, foreign-key join) keeps its id whatever it
  is now called (a property with neither `path` nor `field` is stored under its key,
  per CSI 1.1, so a new key without a `field` is a new attribute), and an id that document used is never minted for another location
  (that entry gets `<id>/<n>`); see the PRD, issue #52. Passing `csiPrevious` with
  the same URI attests it is the predecessor publication: when both documents state
  `provenance.source.ref` it must match, a `kind` or `ref` on one side only or a
  different source `kind` is refused, and with no `ref` on either side a wrong `csiPrevious`
  cannot be detected. Two entries sharing a location the other document also has,
  or an id that contradicts its location's old one, fail with `INVALID_REQUEST`.
  A `csiPrevious` under another publisher carries nothing. To move a document to a new
  publisher on purpose, remove its mapping ids and `metadata.publisherUri`, then
  supply the new `csiPublisherUri`. Conceptual names are put in OWL form by
  default; when two names would become one (`user` and `users`, or `account_id`
  and `accountId`) the request fails with `INVALID_REQUEST` naming them. Resolve it
  with `outputOptions.csiEntityOverrides` / `csiPropertyOverrides` (raw name →
  name to use, itself a PascalCase entity or lowerCamel property name), or keep the
  raw names with `outputOptions.csiOwlNaming: false`, which cannot be combined with
  overrides; the document then fails CC-12 validation wherever a raw name does not
  conform. A relational `columns[]` entry may carry `property`, the key in the
  sibling `properties` the column feeds (see the PRD); it is passed through as
  given, never inferred, follows that key through OWL renames, and the request
  fails with `INVALID_REQUEST` when it is not a non-empty string naming such a key
  or when a second column of the mapping names the same key

## Request / Response

See the JSON Schema files:

- `request.schema.json`
- `response.schema.json`

The tables below summarise `request.schema.json`, which is the source of truth and has
the full description of each option. Unknown keys are refused.

### `analysisOptions`

`analyze` uses all of them. `snapshot` uses only those that decide what is read:
`graphScope`, `sampling`, `samplingSeed`, `propertySampleLimit`, `allowedValueLimit`,
`nestedFieldDepth`, `sampleLimitPerCollection`, `includeSamplesInSnapshot` and `consent`.

| Option | Default | What it does |
|---|---|---|
| `timeoutMs` | 60000 | Analysis timeout (1,000 to 600,000). |
| `graphScope` | whole database | Restrict the run to one named graph's collections. |
| `entityStrategy` | `auto` | `auto` detects type fields; `collection` maps one entity per collection without asking an LLM; `labels` maps label arrays to the `LABELS` style. |
| `sampling` | `auto` | `auto` reads a random sample where the server has `COLLECTION_SAMPLE` (ArangoDB 4.0) and the first documents elsewhere; `first` always reads the first documents. |
| `samplingSeed` | fixed | Seed for the random sample: a string of decimal digits (unsigned 64-bit). |
| `propertySampleLimit` | 10000 | Documents per collection read to count its attributes (1 to 1,000,000). |
| `allowedValueLimit` | off | Report a text property's observed values when it has at most this many (1 to 1,000). The lists are real data; they are never sent to an LLM. |
| `nestedFieldDepth` | 0 | Levels to look inside nested objects (0 to 5). |
| `sampleLimitPerCollection` | 0 | Whole sample documents per collection (0 to 1,000). |
| `includeSamplesInSnapshot` | `false` | Keep those sample documents in the snapshot. |
| `detectForeignKeys` | `false` | Infer relationships carried by reference attributes (`FOREIGN_KEY` style). |
| `sampleForeignKeyOverlap` | `false` | With `detectForeignKeys`: confirm each candidate against the target's keys (extra queries). |
| `declaredReferences` | none | `{"references": [{"fromCollection", "attribute", "toCollection", "toAttribute"}]}`. Each is verified; one that does not hold fails the request. |
| `discoverTaxonomy` | `false` | Propose class hierarchies (needs the `[taxonomy]` extra on the server). |
| `measureKeyContainment` | `false` | With `discoverTaxonomy`: compare `_key` sets across collections as evidence (extra queries). |
| `measureDenormalization` | `false` | Measure how often a denormalized edge field equals its endpoint's field (extra queries). |
| `redaction` | off | What is masked before the snapshot reaches an LLM: `stripSamples`, `maskFieldValues`, `maskFieldNames`. |
| `goldReference` | none | `{entities, relationships}` to score the result against. |
| `reviewThreshold` | 0.6 | Confidence below which the result is marked for review. |
| `maxRepairAttempts` | 2 | Retries when an LLM answer fails validation (0 to 10). |
| `useCache` | `true` | Reuse a cached analysis for the same schema and options. |
| `cache` | none | `{"type": "filesystem", "directory"}`. Nothing is cached unless this is set. |
| `cacheTtlSeconds` | 86400 | Cache lifetime (0 to 31,536,000). |
| `consent` | none | A source owner's consent declaration; see *Source-owner consent* below. |

### `outputOptions`

| Option | Operation | Default | What it does |
|---|---|---|---|
| `includeSnapshot` | `analyze` | `false` | Return the full snapshot under `result.snapshot`. |
| `includeSnapshotFingerprint` | `snapshot`, `analyze` | `true` | Include `tooling.snapshotFingerprint`. |
| `exportTarget` | `export` | `cypher` | `cypher` or `sparql`. |
| `owlFormat` | `owl` | `turtle` | `turtle` or `jsonld`. |
| `csiPublisherUri`, `csiPrevious`, `csiOwlNaming`, `csiEntityOverrides`, `csiPropertyOverrides` | `csi` | see `csi` above | Mapping ids, carry-forward and naming. |

### Other request fields

- `connection`: `url`, `database`, `username`, `password` or `passwordEnvVar`, and
  `verifyTls` (default `true`).
- `llm`: `provider` (`openai`, `anthropic`, `openrouter`), `model`, `apiKey` or
  `apiKeyEnvVar`, `systemPrompt`, `promptVersion`. Omit it for the deterministic baseline.
- `domainContext`: business-domain priors that replace automatic domain detection.
- `input.analysis`: required by `export`, `docs`, `owl`, `resolve`, `csi` and `diff`.
- `input.previousAnalysis`: required by `diff`; on `analyze` it runs incremental analysis
  against that prior result.

### Source-owner consent (`analysisOptions.consent`)

`snapshot` and `analyze` take `analysisOptions.consent: {"document", "sourceId"?}`:

- **`document`:** a consent declaration's JSON text (`docs/consent/v1/consent_v1.schema.json`),
  exactly as written. Its SHA-256 is the declaration's identity.
- **`sourceId`:** the id the declaration must carry. Default: `arango:<connection.database>`.

The declaration is checked before the database is touched. A malformed declaration, or
one for another source, fails with `INVALID_ARGUMENT` and a fixed message.

What the result carries:
- `metadata.consent` is `{sha256, revision, mode}`, and the `csi` operation writes it as
  `provenance.consent`.
- Withheld collections and attributes appear nowhere in it.

How errors behave while a request carries a declaration:
- Validation errors name only the failing location, never a value.
- Other errors keep their `code`; a message that is not a fixed consent refusal is replaced.
- Server logs record an error's type, not its text or traceback.

## Examples

- `examples/request.analyze.json`
- `examples/response.analyze.json`

## Trust model & operator-side hardening

`run_tool` was originally written for a **trusted local caller** (CLI, in-process
library, your own MCP server). Every request field that drives I/O is
honoured as-is. When you expose this contract over a network boundary
(MCP server, HTTP gateway, agent-to-agent RPC), the *operator* — not the
caller — is responsible for the trust boundary. The library ships two
opt-in environment variables to let you tighten that boundary without
forking the contract:

| Env var | Purpose | Behaviour when unset |
|---|---|---|
| `SCHEMA_ANALYZER_ALLOWED_HOSTS` | Comma-separated `host[:port]` list. `connection.url` is rejected unless its host (or `host:port`) appears in the list; when it names several hosts separated by commas, every one must. While this is set the URL must be plain: `http(s)://host[:port]`, optionally with a user, a password and a simple path. The `eval` command checks its URL too. | All hosts allowed (preserves CLI ergonomics). |
| `SCHEMA_ANALYZER_CACHE_ROOT` | Absolute path. `analysisOptions.cache.directory` (after resolution of `~` and `..`) must lie under this root. | Any caller-supplied directory is accepted. |

The MCP server has its own gate for remote transports (SSE, streamable HTTP): set
`SCHEMA_ANALYZER_MCP_TOKEN` and every request must send it as a bearer token. Without a
token the server starts only on a loopback address and refuses any other.

Additional caps are encoded directly in `request.schema.json`:

- `connection.url` ≤ 2048 chars; passwords / API keys ≤ 1024 chars; system
  prompts ≤ 64 KiB; arrays inside `input.analysis.*` capped at 50–100 K
  items.
- `analysisOptions.timeoutMs` ≤ 600 000 (10 min);
  `sampleLimitPerCollection` ≤ 1000; `maxRepairAttempts` ≤ 10;
  `cacheTtlSeconds` ≤ 31 536 000 (1 year).

`input.snapshot` (deferred: a free-form snapshot blob the schema accepts but no operation
reads yet) cannot be size-bounded by JSON Schema alone. Hosts that expose
this contract to untrusted callers SHOULD enforce a request-body cap at
the transport layer (e.g. a few MiB).

Use `passwordEnvVar` / `apiKeyEnvVar` rather than inlining secrets, so
that request payloads can be safely logged. The analyzer never echoes
secret material into the response.

