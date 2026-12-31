"""
Central location for tunable defaults that were previously scattered as magic numbers.

Import from here instead of hard-coding values in individual modules.
"""

from __future__ import annotations

# LLM workflow
MAX_REPAIR_ATTEMPTS: int = 2
MAX_RETRIES: int = 2
RETRY_BASE_DELAY: float = 1.0

# LLM sampling (provider-level)
LLM_TEMPERATURE: float = 0.0
ANTHROPIC_MAX_TOKENS: int = 4096

# Analysis
CONFIDENCE_BASE: float = 0.9
CONFIDENCE_WARNING_PENALTY: float = 0.05
CONFIDENCE_MAX_PENALTY: float = 0.6
CONFIDENCE_FLOOR: float = 0.1
MIN_LLM_BUDGET_MS: int = 1_000
DEFAULT_TIMEOUT_MS: int = 60_000
DEFAULT_REVIEW_THRESHOLD: float = 0.6
DEFAULT_CACHE_TTL_SECONDS: int = 86_400

# Snapshot
SAMPLE_VALUE_TOP_K: int = 20
# When a candidate discriminator field has more distinct values than the
# top-K kept in ``sample_field_value_counts``, up to this many of the
# next-ranked values (with counts) are preserved in
# ``sample_field_value_overflow`` so the drop can be reported in
# ``metadata.entityTypeCaps`` / ``relationshipTypeCaps`` instead of being
# silent. Bounds snapshot bloat on high-cardinality candidate fields.
SAMPLE_VALUE_OVERFLOW_K: int = 50

# LPG full-label-set mode. A labeled property graph carries its entire label
# vocabulary in ONE discriminator field (``type``), so the top-K value cap
# (``SAMPLE_VALUE_TOP_K``) silently drops real labels and disables label-rooted
# queries. When ``min_type_value_count > 0`` the snapshot keeps EVERY distinct
# discriminator value whose document count is >= the floor (unbounded by top-K,
# bounded only by ``FULL_LABEL_SET_HARD_CAP``), filtering out only values that
# don't look like labels. Default 0 = off (top-K behaviour preserved exactly).
MIN_TYPE_VALUE_COUNT: int = 0
# Safety ceiling on the number of distinct discriminator values kept in
# full-label-set mode, so a pathological free-text field cannot return an
# unbounded row set. Doubles as the discriminator-acceptance bound in that mode
# (see ``type_detection._passes_distribution_shape``). Values beyond it spill to
# the reported ``entityTypeCaps`` / ``relationshipTypeCaps``.
FULL_LABEL_SET_HARD_CAP: int = 10_000

# Cache
DEFAULT_CACHE_DIR: str = ".schema-analyzer-cache"
# Stamped into every cache payload's ``_cache`` block; entries carrying a
# different (or no) version are refused and discarded on load (PRD §4.1).
# Bump when the cached analysis payload shape changes incompatibly.
CACHE_SCHEMA_VERSION: int = 1
# Optional environment variable that, when set, restricts every
# resolved cache directory to a subtree rooted at its value. Lets
# operators expose the v1 tool over an MCP/RPC surface without
# letting callers write under arbitrary filesystem paths via
# ``analysisOptions.cache.directory``.
CACHE_ROOT_ENV_VAR: str = "SCHEMA_ANALYZER_CACHE_ROOT"

# Connection trust
# Optional environment variable (comma-separated host[:port] list)
# that, when set, restricts the host portion of ``connection.url``
# accepted by ``run_tool``. Empty / unset preserves the historical
# trust-the-caller behaviour for local CLI use.
ALLOWED_HOSTS_ENV_VAR: str = "SCHEMA_ANALYZER_ALLOWED_HOSTS"

# Baseline inference
BASELINE_NO_LLM_CONFIDENCE: float = 0.1
MIN_TYPE_FIELD_DISTINCT_VALUES: int = 2
# Fields with more distinct values than this are rejected as discriminators
# (they are almost always ID-like, not type labels).
MAX_TYPE_FIELD_DISTINCT_VALUES: int = 32
# Minimum fraction of documents whose values fall within the observed top-K
# distinct values for the field to count as a genuine discriminator.
MIN_TYPE_FIELD_COVERAGE_FRACTION: float = 0.80
# Discriminator values must be strings of at most this length and match the
# pattern [A-Za-z0-9_-]+. Longer values look like content, not type labels.
MAX_TYPE_VALUE_LENGTH: int = 64
# Cap on the number of non-allow-listed candidate fields probed per collection
# during snapshot COLLECT-based discriminator detection, to bound AQL cost.
MAX_BROADENED_TYPE_CANDIDATES: int = 10
UNRESOLVED_ENDPOINT: str = "Any"

# Shard-family detection (PRD §6.2 bullet 5 — see docs/PRD.md)
# A shard family groups structurally-identical entities whose names
# share a common suffix (e.g. ``IBEXDocument`` / ``MAROCCHINODocument``
# / ``MOR1KXDocument`` / ``OR1200Document`` → family ``Document``).
# Buckets smaller than this are skipped — a "family of one" is just an
# entity.
MIN_SHARD_FAMILY_SIZE: int = 2
# Minimum length of the common suffix used to label a family. Shorter
# suffixes (``Op``, ``Tx``) trigger too many false positives across
# unrelated entities. The suffix must end on a capital-letter boundary
# (i.e. the character just before the suffix is lower-case or the
# suffix starts at index 0); this gates against accidental substring
# matches like ``Tenant`` matching ``CurrentTenant`` and
# ``ParentTenant`` while rejecting ``MultitenantConfig``.
MIN_SHARD_FAMILY_SUFFIX_LEN: int = 4
# Discriminator field probe: when every member collection of a family
# carries one of these field names, the family is annotated with
# ``discriminator.source = "field"``. Otherwise the discriminator
# falls back to ``"collection_prefix"`` (the prefix portion of each
# member's conceptual name).
SHARD_FAMILY_DISCRIMINATOR_FIELDS: tuple[str, ...] = (
    "repo",
    "source",
    "stream",
    "upstream",
)

# Multitenancy detection (PRD §6.2 bullet 4 — see docs/PRD.md)
# Threshold for `discriminator_field` style: a candidate property
# (e.g. ``tenantId``, ``org_id``) is treated as a tenant-discriminator
# only when it appears in at least this fraction of the analysed
# user collections. Set conservatively — a one-off ``tenantId`` field
# on a single audit collection should NOT trigger discriminator-style
# multitenancy classification.
MIN_TENANT_FIELD_COVERAGE_FRACTION: float = 0.5
# Cap on the number of distinct tenant identifiers reported per
# collection. We only need a small sample for evidence; large
# tenant pools (thousands of distinct values) would bloat the
# response and hurt fingerprint stability.
MAX_TENANT_DISTINCT_VALUES: int = 50
# Candidate tenant-discriminator property names probed in order
# (case-insensitive). The first name carried by enough collections
# wins. Order reflects ArangoDB community convention plus widely-used
# SaaS naming patterns. Operators can override via
# ``Analyzer(tenant_discriminator_fields=...)``.
TENANT_DISCRIMINATOR_FIELDS: tuple[str, ...] = (
    "tenantId",
    "tenant_id",
    "TENANT_ID",
    "tenant",
    "orgId",
    "org_id",
    "organizationId",
    "accountId",
    "account_id",
    "customerId",
    "workspaceId",
)
# Collection-per-tenant naming pattern (PRD §6.2 bullet 4, case 4).
# A regex with two named groups: ``base`` (the conceptual base name)
# and ``tenant`` (the per-tenant discriminator). Both groups must
# contain at least 2 chars to suppress trivial matches like
# ``a__b``.
TENANT_COLLECTION_NAMING_PATTERNS: tuple[str, ...] = (
    r"^(?P<base>[A-Za-z][A-Za-z0-9]+)__(?P<tenant>[A-Za-z0-9][A-Za-z0-9_-]+)$",
    r"^(?P<tenant>[A-Za-z0-9][A-Za-z0-9_-]+?)_(?P<base>[A-Z][A-Za-z0-9]+)$",
)
# Database-naming pattern that hints "this snapshot is one tenant
# of a database-per-tenant deployment". Single-database scope means
# we cannot prove the pattern from one snapshot alone — at best we
# can flag the result as ``unknown_single_db`` so an orchestrator
# aggregating multiple databases can confirm.
TENANT_DATABASE_NAMING_PATTERNS: tuple[str, ...] = (
    r"^tenant[_-]?[A-Za-z0-9]+$",
    r"^[A-Za-z0-9]+[_-]tenant$",
)

# Tenant-scope annotator (issue #13)
# Conceptual entity names treated as tenant roots. First match in the
# tuple that exists in the schema becomes the canonical tenant root.
TENANT_SCOPE_ROOT_NAMES: tuple[str, ...] = ("Tenant",)
# Regex that identifies a denormalised tenant-reference field on
# non-root entities. Default matches TENANT_ID, tenant_id, tenantId,
# tenant_key, TENANT-ID. Compiled case-insensitively at use site.
TENANT_SCOPE_FIELD_REGEX: str = r"^tenant[_-]?(id|key)$"
# BFS depth cap when deciding whether a non-denorm entity is reachable
# from the tenant root over the conceptual relationship graph. Used to
# distinguish "tenant_scoped via traversal" from "global metadata".
TENANT_SCOPE_MAX_HOPS: int = 5

# Eval harness
DEFAULT_EVAL_SAMPLE_LIMIT: int = 3
DEFAULT_EVAL_SCALE: int = 5
DEFAULT_EVAL_SEED: int = 1
EVAL_DELTA_THRESHOLD: float = 0.005
# Headline eval scores are withheld when more than this fraction of runs failed:
# fell back to the baseline although an LLM was requested, or raised. A score built
# from the runs that happened to succeed would otherwise read as the model's score.
# `eval --ignore-health` reports them anyway.
EVAL_MAX_UNHEALTHY_RUN_FRACTION: float = 0.05

# Confidence calibration (eval feedback → reviewThreshold; PRD §3.12.3 / §6.5)
# Number of equal-width bins over [0, 1] for the reliability curve.
DEFAULT_CALIBRATION_BINS: int = 10
# A run is treated as "good" (the binary target for threshold selection) when
# its composite observed quality is at least this value.
DEFAULT_CALIBRATION_QUALITY_TARGET: float = 0.7

# Provider / network
OPENROUTER_ERROR_BODY_MAX_CHARS: int = 2000
OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"
DEFAULT_OPENAI_MODEL: str = "gpt-4o-mini"
DEFAULT_ANTHROPIC_MODEL: str = "claude-3-5-sonnet-latest"
DEFAULT_OPENROUTER_MODEL: str = "openai/gpt-4o-mini"

# Statistics (PRD §6.2 statistics block)
# Average degree above this is treated as the high-cardinality side
# of a relationship (drives the 1:1 / 1:N / N:1 / N:M classification
# emitted on every metadata.statistics block).
STATISTICS_CARDINALITY_THRESHOLD: float = 1.5
# Decimal places used when rounding average in/out degree.
STATISTICS_DEGREE_ROUND: int = 2
# Decimal places used when rounding selectivity (edge_count / (S × T)).
STATISTICS_SELECTIVITY_ROUND: int = 6

# RDF-topology (RPT) detection (PRD §6.1/§6.2 — TRIPLE mapping style)
# Collection-name patterns (case-insensitive) that signal an RDF triple/quad
# store: ``triples``, ``_triples``, ``spo_triples``, ``quads``, ``statements``.
RDF_TRIPLE_COLLECTION_NAME_PATTERNS: tuple[str, ...] = (
    r"(?i)^_?triples?$",
    r"(?i)_triples?$",
    r"(?i)^s?p?o?_?quads?$",
    r"(?i)^quads?$",
    r"(?i)^statements?$",
    r"(?i)^spo$",
)
# Field-name sets that signal a subject/predicate/object document shape. A
# collection whose observed fields are a superset of any of these is a triple
# store regardless of its name.
RDF_TRIPLE_FIELD_SIGNATURES: tuple[frozenset[str], ...] = (
    frozenset({"subject", "predicate", "object"}),
    frozenset({"s", "p", "o"}),
)
# Field names that carry the predicate of a reified-as-edge triple.
RDF_PREDICATE_FIELD_NAMES: tuple[str, ...] = ("predicate", "p", "rel", "relation", "relType")
# Discriminator values that denote an ``rdf:type`` assertion edge.
RDF_TYPE_PREDICATE_VALUES: frozenset[str] = frozenset(
    {"rdf:type", "type", "a", "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"}
)

# GraphRAG template detection (PRD §6.2)
# Generic (brand-agnostic) recognition of a retrieval-augmented-generation
# graph: text chunks carrying embeddings, extracted entities, similarity
# edges, and chunk→entity mention edges. Distinct from the Autograph product
# detector (arango_products.py), which keys off Arango's branded naming.
GRAPHRAG_TEXT_FIELDS: frozenset[str] = frozenset(
    {"text", "content", "body", "passage", "chunk", "chunk_text", "page_content", "document"}
)
GRAPHRAG_EMBEDDING_FIELDS: frozenset[str] = frozenset(
    {"embedding", "embeddings", "vector", "vectors", "embedding_vector", "dense_vector"}
)
GRAPHRAG_CHUNK_NAME_PATTERNS: tuple[str, ...] = (
    r"(?i)chunks?$",
    r"(?i)^text_?units?$",
    r"(?i)passages?$",
    r"(?i)embeddings?$",
)
GRAPHRAG_ENTITY_NAME_PATTERNS: tuple[str, ...] = (
    r"(?i)^entit(y|ies)$",
    r"(?i)_entit(y|ies)$",
    r"(?i)^nodes?$",
    r"(?i)^concepts?$",
)
GRAPHRAG_SIMILARITY_EDGE_NAME_PATTERNS: tuple[str, ...] = (
    r"(?i)similar",
    r"(?i)^knn$",
    r"(?i)neighbou?rs?$",
    r"(?i)related",
)
GRAPHRAG_SIMILARITY_EDGE_FIELDS: frozenset[str] = frozenset({"score", "similarity", "distance", "cosine", "weight"})
GRAPHRAG_MENTION_EDGE_NAME_PATTERNS: tuple[str, ...] = (
    r"(?i)mention",
    r"(?i)has_?entit",
    r"(?i)refers?_?to",
    r"(?i)appears_?in",
    r"(?i)contains_?entit",
)
# Index ``type`` strings that denote a vector / embedding index.
GRAPHRAG_VECTOR_INDEX_TYPES: frozenset[str] = frozenset({"vector"})

# Snapshot format
# Bumped when the on-disk shape of snapshot_physical_schema() changes
# in a way that fingerprint-keyed caches must invalidate.
# v2: per-field distinct-value totals (``sample_field_distinct_counts``),
# beyond-top-K overflow values (``sample_field_value_overflow``), and the
# effective ``sample_value_top_k`` recorded on the snapshot.
# v3: attribute counts per collection or type value (``observed_fields.field_counts``
# / ``field_counts_by_type``, ``sampled`` / ``sampled_by_type``), each candidate type
# field's document count (``sample_field_present_counts``) and the effective
# ``property_sample_limit`` (PRD §3.4, issue #92).
# v4: each attribute's count of values per kind (``observed_fields.field_kinds`` /
# ``field_kinds_by_type``), the evidence property types are read from (PRD §3.2,
# issues #21 / #86).
SNAPSHOT_FORMAT_VERSION: int = 4

# Shared-collection sampling (PRD §3.4, issues #92 / #46)
# Documents read to find a collection's candidate type fields. A field is judged by
# its value in the first document that holds it, so one document without a type
# field no longer hides the field from the whole collection.
TYPE_FIELD_PROBE_DOCS: int = 1000
# Documents the attribute-counting pass reads per collection (callers raise or lower
# it with ``property_sample_limit``; the tool contract allows 1 to 1,000,000).
PROPERTY_SAMPLE_LIMIT: int = 10000
# A type value the counting pass does not reach is read on its own, up to this many.
# With random sampling, so is one the sample holds fewer than this many of.
PROPERTY_SAMPLE_PER_UNREACHED_TYPE: int = 100
# Seed for ``COLLECTION_SAMPLE`` and the per-type-value read order (PRD §3.4, "Which
# documents are read"). Fixed so the same database analyzed twice reads the same
# documents; a decimal string because the server takes an unsigned 64-bit integer as
# text. Callers pick another with ``sampling_seed`` (``analysisOptions.samplingSeed``).
DEFAULT_SAMPLING_SEED: str = "20261225"

# OWL Turtle export
# Default IRIs used by ``export_conceptual_model_as_owl_turtle``.
# Callers can override per-call; consolidating them here makes the
# project namespace tunable without editing the export module.
DEFAULT_OWL_BASE_IRI: str = "http://arangodb.com/schema/hybrid#"
DEFAULT_OWL_PHYSICAL_IRI: str = "http://arangodb.com/schema/physical#"

# Fingerprint display
FINGERPRINT_DISPLAY_LENGTH: int = 16

# CLI / tool defaults
DEFAULT_ARANGO_URL: str = "http://localhost:8529"
DEFAULT_ARANGO_USER: str = "root"
DEFAULT_EVAL_DATABASE: str = "schema_analyzer_eval"
TOOL_ERROR_EXIT_CODE: int = 2
FALLBACK_LIBRARY_VERSION: str = "0.0.0-dev"
DEFAULT_EXPORT_TARGET: str = "cypher"


# ── Foreign-key inference (PRD §6.2) ────────────────────────────────────────
# Ported from ``relational_schema_analyzer.fk_inference.InferenceOptions``. Kept
# byte-comparable with RSA's values on purpose: the two detectors share a threshold
# rather than drifting apart, which also settles §6.4.1's open FK-inference question.

FK_MIN_CONFIDENCE = 0.4
FK_GENERIC_KEY_NAMES = frozenset({"id", "uuid", "pk", "key"})
FK_MAX_CANDIDATES_PER_FIELD = 3
FK_ALLOW_COMPOSITE = True
FK_OVERLAP_VETO_ON_ZERO = True

# Distinct values sampled from the referencing field per containment probe.
FK_PROBE_SAMPLE_SIZE = 50
# Hard cap on probes per analysis run. Containment probing is the first cross-collection
# DB cost in this analyzer and scales with candidate count, not collection count; on
# exhaustion the run reports `metadata.foreignKeyStatus = "degraded"` rather than
# silently truncating.
FK_MAX_PROBES = 200

# Source-owner consent declarations (issue #70). Operational bounds on a declaration,
# far above what an owner writes by hand; a larger one is refused before parsing.
CONSENT_MAX_BYTES = 1_048_576
# Collection and attribute names across both lists of a scope.
CONSENT_MAX_NAMES = 10_000
# Dotted attribute paths: segments per path and characters per path.
CONSENT_MAX_PATH_SEGMENTS = 32
CONSENT_MAX_PATH_LENGTH = 1_024
# Nesting levels the in-query attribute projection builds; a deeper listed path is refused.
CONSENT_MAX_PROJECTION_DEPTH = 16

# Denormalization measurement (PRD §6.2, opt-in via ``measureDenormalization``): edges
# read per probe, and probes per analysis. One probe covers one edge field against one
# endpoint vertex collection on one side (``_from`` / ``_to``); past the cap the run
# reports ``metadata.vci.denormalizationStatus = "degraded"`` instead of going quiet.
DENORMALIZATION_SAMPLE_SIZE = 100
DENORMALIZATION_MAX_PROBES = 64
