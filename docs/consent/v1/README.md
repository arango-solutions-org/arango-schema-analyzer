# Consent declaration v1

The shared contract for a source owner's consent declaration
([contextual-data-fabric ADR-0008](https://github.com/arango-solutions-org/contextual-data-fabric/blob/main/docs/architecture/module-05-federated-query-engine/adr/ADR-0008-source-owner-consent.md),
D1). This library publishes it; contextual-data-fabric and r2g-arango keep pinned copies
and check them for drift against the released files.

| File | What it is |
|---|---|
| `consent_v1.schema.json` | The declaration's JSON Schema. A byte-identical copy ships in the package (`schema_analyzer/consent/v1/`). |
| `consent_policy_vectors.json` | Shared test vectors: declarations that must be accepted or refused, and names that must be offered or withheld. |
| `case_folding.json` | The case-folding table names are matched with (see *Name matching*). A byte-identical copy ships in the package. |

## Reading a declaration

A declaration is refused, not interpreted, when:

- it does not pass `consent_v1.schema.json`;
- **any object in it repeats a key**, at the top level or nested (for example two
  `tables` keys, or one collection listed twice under `columns`). JSON readers disagree
  on which value wins, so one file could declare two scopes; every reader of the
  contract refuses it instead (ADR-0008 D1, amended 2026-12-09);
- its `sourceId` is not the source being read.

The declaration's identity is the SHA-256 of its exact bytes.

## Name matching

A declared name and a physical name are compared case-folded, with double quotes
removed, as dot-separated segments, whole segments only (ADR-0008 D1, amended
2026-12-04). For an ArangoDB source, `tables` lists collections, document and edge
alike, and `columns` lists attributes under their collection, a nested attribute as a
dotted path. Excluding an attribute excludes everything nested under it; allowing a
nested path offers only that path.

- *Exclude mode:* a declared name and a collection name match when either one's
  segments end the other's: excluding `public.payroll` withholds `payroll` and
  `db.public.payroll`, excluding `payroll` withholds `crm.payroll`, and excluding
  `sales.payroll` does not withhold `crm.payroll`.
- *Allow mode:* a declared name offers the collection it equals, or whose last part it
  equals: allowing `payroll` offers `crm.payroll`, allowing `public.payroll` offers
  neither `payroll` nor `db.public.payroll`.
- The same rule matches the keys of `columns`.

An artifact never names an object that holds a withheld attribute: excluding
`address.street` keeps a mapping of `address` out of every artifact, since a consumer
reads that mapping from the stored object, while `address.city` may still be named.

**Case folding** is full Unicode case folding (statuses `C` and `F` of the Unicode
Character Database's `CaseFolding.txt`), as decided for ADR-0008 D1 on 2026-12-04,
fixed to one Unicode version by `case_folding.json`:

- Unicode version: **16.0.0** *(proposed; to be agreed in arango-schema-analyzer#90)*.
- The table records the Unicode version and the SHA-256 of the `CaseFolding.txt` it was
  generated from; `scripts/generate_case_folding.py` regenerates it byte for byte from
  that file. `fold` maps a code point (hexadecimal) to its folding; a character not in
  it folds to itself.
- Implementations fold with the table, never with a language runtime's own case
  folding: Python's `str.casefold()` follows the interpreter's Unicode version, so two
  interpreters could match one declaration differently.

Where names are matched inside a database, an implementation that cannot confirm the
database folds a name exactly as the matching rule does withholds that name, or refuses
the analysis when it cannot check at all. It never guesses.
