# Contributing

## Contributor License Agreement

Contributions from outside Arango are welcome. Before we can accept a pull request, you
must have signed the applicable agreement:

- [Individual Contributor License Agreement](https://arango.ai/contributor-license)
- [Corporate Contributor License Agreement](https://arango.ai/corporate-cla), if you
  contribute on behalf of your employer

These are the same agreements as for ArangoDB itself. To sign, fill in and sign the
agreement, then email a scan of it as a PDF to
[cla@arangodb.com](mailto:cla@arangodb.com). The agreement itself lists the fax and postal
alternatives. Sign before you open the pull request, and mention in the pull request that
you have sent it. We cannot merge a pull request from a contributor who has not signed.

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev,mcp]"
```

CI installs the same two extras. Without `mcp`, the MCP server's tests are skipped, not
failed, so a local run can pass while CI fails.

## Running tests

```bash
# Unit tests (default)
pytest -q

# With verbose output
pytest -v

# Integration tests (requires Docker ArangoDB on port 18529)
docker compose up -d
export RUN_INTEGRATION=1
export ARANGO_URL=http://localhost:18529
export ARANGO_DB=schema_analyzer_it
export ARANGO_USER=root
export ARANGO_PASS=openSesame
pytest -q -m integration
```

## Linting and formatting

```bash
ruff check .           # lint
ruff format --check .  # format check
ruff format .          # auto-format
mypy schema_analyzer/  # type checking
```

## Project structure

```
schema_analyzer/
├── __init__.py            # Public API re-exports (see __all__)
├── analyzer.py            # AgenticSchemaAnalyzer (main entry point)
├── cli.py                 # CLI: tool mode, convenience subcommands, eval
├── tool.py                # Tool contract v1 entrypoint (run_tool)
├── tool_contract_v1.py    # Contract JSON Schema loading and validation
├── mcp_server.py          # MCP server: stdio, SSE, streamable HTTP
│
│   # Reading the database
├── snapshot.py            # Physical schema introspection + fingerprints
├── sampling.py            # Which documents a snapshot reads (random or first)
├── type_detection.py      # Type-field (discriminator) heuristics
├── graph_membership.py    # Named-graph membership and graph scoping
├── nested_fields.py       # Values inside nested objects (`path`)
├── list_values.py         # Attributes that hold a list (`multiValued`)
├── field_types.py         # Property types from sampled values
├── allowed_values.py      # Observed allowed values of text properties (opt-in)
│
│   # Inferring the model
├── baseline.py            # Deterministic inference (no LLM)
├── workflow.py            # LLM generate → validate → repair loop
├── validation.py          # LLM output validation schema
├── reconcile.py           # Backfill + LLM collection-name allowlist
├── enrichment.py          # Passes every analysis path runs after inference
├── domain_detect.py       # Business-domain detection (LLM prompt priors)
├── redaction.py           # Masks the snapshot before it reaches an LLM
├── fk_inference.py        # Foreign-key inference (port of relational-schema-analyzer)
├── fk_sampler.py          # Value-containment probes for foreign keys
├── declared_references.py # Caller-declared references, verified and merged
├── taxonomy.py            # Class-hierarchy discovery (conceptual-taxonomy)
├── conceptual.py          # ConceptualSchema dataclass
├── mapping.py             # PhysicalMapping with AQL helpers
│
│   # Detectors and metadata
├── arango_products.py     # First-party Arango product collections
├── graphrag.py            # metadata.graphRag
├── multitenancy.py        # metadata.multitenancy
├── rdf_topology.py        # RDF triple stores (TRIPLE annotation)
├── shard_families.py      # physicalMapping.shardFamilies
├── sharding_profile.py    # metadata.shardingProfile
├── statistics.py          # metadata.statistics (counts + cardinality)
├── tenant_scope.py        # tenantScope annotator
├── vci.py                 # Vertex-centric indexes, denormalized edge fields
├── provenance.py          # Element provenance, valid time, producer versions
├── quality.py             # Quality metrics, health score, gold comparison
├── metric_history.py      # Metric snapshots across runs
│
│   # Outputs and re-analysis
├── docs.py                # Markdown documentation generator
├── exports.py             # Transpiler exports (Cypher, SPARQL) + resolution index
├── owl_export.py          # OWL export (Turtle, JSON-LD)
├── diff.py                # Structural diff between two analyses
├── incremental.py         # Change-state detection, stats-only refresh
├── cache.py               # Filesystem caching by schema fingerprint
│
│   # Shared
├── _arango.py             # Typed helpers around python-arango
├── defaults.py            # Centralized tunable constants
├── errors.py              # SchemaAnalyzerError
├── types.py               # Pydantic models (AnalysisMetadata, AnalysisResult)
├── utils.py               # Shared utilities (pascal_case, sha256, …)
├── py.typed               # PEP 561 marker
│
├── csi/                   # Conceptual Schema Interchange (to_csi / from_csi / validate_csi)
│   ├── __init__.py
│   ├── id_carry.py        # Mapping ids carried from the last published document
│   ├── naming.py          # OWL naming and the shared singularizer
│   ├── naming_known_answers.py  # Known answers shared with sibling projects
│   ├── data/              # Vendored noun dictionary
│   └── v1/csi.schema.json # Bundled CSI schema
├── domains/               # Domain packs (<name>/domain.json), shipped in the wheel
├── eval/
│   ├── calibration.py     # Confidence calibration from eval feedback
│   ├── domain_loader.py   # Load domain specs from schema_analyzer/domains/
│   ├── generator.py       # Physical schema generator (PG + LPG variants)
│   ├── runner.py          # Eval orchestration and reporting
│   └── scoring.py         # F1, domain/range, mapping style scoring
├── providers/
│   ├── __init__.py        # Provider registry / create_provider()
│   ├── base.py            # LLMProvider protocol
│   ├── openai_provider.py
│   ├── anthropic_provider.py
│   └── openrouter_provider.py
└── tool_contract/v1/
    ├── request.schema.json   # Bundled v1 request schema
    └── response.schema.json  # Bundled v1 response schema
```

## Guidelines

- Keep outputs deterministic (ordering, stable JSON).
- Do not log or persist secrets (API keys, credentials).
- Add/adjust tests for behavior changes (golden fixtures where appropriate).
- Use `defaults.py` for tunable constants — avoid scattering magic numbers.
- Use `pascal_case()` from `utils.py` — do not create local copies.
- Shared test helpers live in `tests/conftest.py` — prefer importing over duplicating.
- Provider implementations should use `raise ... from e` for proper exception chaining.
- All tool responses (including unexpected errors) must be contract-shaped JSON.
- The JSON Schemas are kept twice, and the copies must stay byte-identical: edit
  `schema_analyzer/tool_contract/v1/` and `docs/tool-contract/v1/` together, and
  `schema_analyzer/csi/v1/` and `docs/csi/v1/` together. A new request option must be
  declared there, or requests that use it are refused.
- Add a `CHANGELOG.md` entry under `## Unreleased` for every user-facing change, and
  update the README and `docs/tool-contract/v1/README.md` when you add an export, a CLI
  flag or a request option.

## Adding a new LLM provider

1. Create `schema_analyzer/providers/my_provider.py` implementing the `LLMProvider` protocol
2. Register in `schema_analyzer/providers/__init__.py` `_REGISTRY`
3. Use constants from `defaults.py` for temperature, max_tokens, etc.
4. Wrap SDK errors as `SchemaAnalyzerError(code="PROVIDER_ERROR")` with `raise ... from e`

## Adding a new domain pack

1. Create `schema_analyzer/domains/<name>/domain.json` with entities and relationships
2. The eval harness auto-discovers domains via `list_domains()`, and domain detection
   scores against them; both read the packaged directory, so the pack ships in the wheel
3. Run `arangodb-schema-analyzer eval --domains <name>` to test

## Ad-hoc dev scripts

`scripts/run_reverse_engineering_eval.py` is an ad-hoc developer runner that materializes the bundled domain packs, snapshots them, calls the analyzer, and prints per-variant F1 / domain-range / mapping-style scores. It overlaps with the supported `arangodb-schema-analyzer eval` CLI; prefer the CLI for repeatable runs and use the script only for quick local iteration.
