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
python -m pip install -e ".[dev]"
```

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
├── __init__.py          # Public API re-exports (see __all__)
├── analyzer.py          # AgenticSchemaAnalyzer (main entry point)
├── baseline.py          # Deterministic inference (no LLM fallback)
├── cache.py             # Filesystem caching by schema fingerprint
├── cli.py               # CLI: tool mode + eval subcommand
├── conceptual.py        # ConceptualSchema dataclass
├── defaults.py          # Centralized tunable constants
├── docs.py              # Markdown documentation generator
├── domain_detect.py     # Domain (PG / LPG / hybrid) detection helpers
├── errors.py            # SchemaAnalyzerError
├── exports.py           # Transpiler export (Cypher)
├── mapping.py           # PhysicalMapping with AQL helpers
├── mcp_server.py        # MCP stdio server (arangodb-schema-analyzer-mcp)
├── multitenancy.py      # metadata.multitenancy classification (0.6.0)
├── owl_export.py        # OWL Turtle export
├── reconcile.py         # Backfill + LLM collection-name allowlist
├── shard_families.py    # physicalMapping.shardFamilies grouping (0.6.0)
├── sharding_profile.py  # metadata.shardingProfile classification (0.5.0)
├── snapshot.py          # Physical schema introspection + fingerprints
├── statistics.py        # metadata.statistics (counts + cardinality)
├── tenant_scope.py      # tenantScope annotator (0.4.0)
├── tool.py              # Tool contract v1 entrypoint (run_tool)
├── tool_contract_v1.py  # JSON Schema validation
├── types.py             # Pydantic models (AnalysisMetadata, AnalysisResult)
├── utils.py             # Shared utilities (pascal_case, sha256, entity_property_names, …)
├── validation.py        # LLM output validation schema
├── workflow.py          # Generate → validate → repair loop
├── py.typed             # PEP 561 marker
├── domains/             # Domain packs (<name>/domain.json), shipped in the wheel
├── eval/
│   ├── __init__.py
│   ├── domain_loader.py # Load domain specs from schema_analyzer/domains/
│   ├── generator.py     # Physical schema generator (PG + LPG variants)
│   ├── runner.py        # Eval orchestration and reporting
│   └── scoring.py       # F1, domain/range, mapping style scoring
├── providers/
│   ├── __init__.py      # Provider registry / create_provider()
│   ├── base.py          # LLMProvider protocol
│   ├── openai_provider.py
│   ├── anthropic_provider.py
│   └── openrouter_provider.py
└── tool_contract/
    ├── __init__.py
    └── v1/
        ├── __init__.py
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
