# Domains (ground truth specs)

This folder contains **domain descriptions** used for evaluation.

Each domain is defined as a `domain.json` file that serves as the ground-truth conceptual model:
- entities (names + example properties)
- relationship types (from/to + example properties)

These specs are used by:
- the **physical schema generator** (to create multiple ArangoDB physical schema variants + sample data)
- the **integration evaluation harness** (to compare analyzer outputs vs ground truth)
- **automatic domain detection** (`domain_detect.py`, domain priors for the LLM prompt)

Included domains:
- `healthcare`
- `financial_fraud_detection`
- `insurance`
- `intelligence`
- `network_asset_management`

Add a new pack by creating `schema_analyzer/domains/<name>/domain.json`; the eval
harness auto-discovers it via `list_domains()`, and automatic domain detection
(`domain_detect.py`) scores against it. The packs live inside the package so the
wheel and sdist ship them.

