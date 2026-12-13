# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Richer node and edge attributes in data models: a property can declare a `unit` and numeric
  bounds (`minimum` / `maximum`, or `min` / `max`). Values outside the bounds are reported as
  the new warning code `out_of_range`. `unit`, `minimum` and `maximum` are kept in compiled
  and saved profiles.
- `BiolinkValidator.property_codes(rec, categories=... | predicate=...)` checks only the
  attributes of one record (required, values, type, range), e.g. values extracted from text
  before the graph is written.
- `DataModel.lint()` (and `kgxport profile --data-model ... --lint`) reports bounds that cannot
  be checked: on a non-numeric property, or `minimum` greater than `maximum`.

### Changed
- `build_kgx` gives every attribute the validator's data model declares a TSV column, so an
  attribute missing from the first `column_sample` records is no longer dropped.
- Inherited property declarations keep all their fields (unit, bounds) when a subtype makes them
  required.
- Profiles ignore unknown property-spec fields when loaded, so profiles saved by a newer kgxport
  stay readable.


## [0.2.0] - 2026-12-11

### Added
- Validation against custom graph data models, in addition to Biolink. The new
  `kgxport.datamodel` package reads the formats OttoKG accepts for custom graph schemas: the
  YAML/JSON schema format, networkx node-link and Cytoscape JSON, GraphML/GML (with the new
  `datamodel` extra), Cypher patterns, and compiled OttoKG ontology directories. Files can be
  layered as overlays. Names are normalized as OttoKG normalizes them. The reader is a port
  of OttoKG's that does not depend on pydantic.
- `load_data_model` compiles a model into a profile that has the model's `namespace`.
  `BiolinkValidator(profile)` and `BiolinkValidator.from_data_model(...)` validate against it
  the same way they validate against Biolink: subsumption, domain/range, ID prefixes,
  policies and reversal repair.
- Triple signatures (allowed subject/object class pairs per predicate), reported as the new
  error code `signature_violation`. Edges whose signatures rule out the swapped orientation
  are not repaired.
- Checks on declared properties, per node and edge type and inherited by subtypes:
  `missing_required` for required properties, `invalid_value` for enumerations, and the new
  warning code `invalid_type` for wrongly typed values. Declared types also type database
  loads (`load(..., profile=...)`).
- CLI: `--data-model PATH [PATH ...]` and `--data-model-format` on `build`, `validate` and
  `profile`. `kgxport profile --data-model ... --lint` reports gaps in the model.
- `build_kgx(namespace=...)`: bare categories and predicates get the model's namespace. It
  defaults to the validator's namespace. `graph_metadata.json` records a custom model under
  `data_model`.
- `category_curie` / `predicate_curie` helpers and `BiolinkProfile.namespace`, `is_biolink`,
  `curie()` and `predicate_ancestors()`.

### Changed
- `BiolinkValidator(required_edge_fields=None)` (the new default) resolves to the KGX/Biolink
  provenance fields for Biolink profiles and to `subject`/`predicate`/`object` for data
  models.
- `build_kgx` now writes the validator's configured annotation field names as TSV columns.
  Before, it always wrote `biolink_valid`/`biolink_violations`/`biolink_repaired`. New default
  fields are `data_model_valid`/`data_model_violations`/`data_model_repaired`.

## [0.1.0] - 2026-10-03

First release. The code was extracted from OttoKG (`ottokg.kgx`, `ottokg.sinks`,
`ottokg.neo4j_bulk` and the domain/range checks in `ottokg.stage4_serialization`) and
generalized.

### Added
- `build_kgx`: builds KGX TSV/JSONL from objects, DataFrames or files, with field maps,
  defaults, content-addressed edge ids, de-duplication and `graph_metadata.json`.
- `BiolinkValidator`: soft (annotating) Biolink validation with stable violation codes,
  `annotate`/`drop`/`raise` policies, optional subject/object reversal repair, and in-memory
  or SQLite node indexes.
- `BiolinkProfile` / `load_profile`: version-aware Biolink profiles (`master` by default,
  release tags, a bundled 4.4.5 snapshot, or local files), compiled to bitmasks and cached.
- Loaders for Neo4j (neo4j-admin bulk, online UNWIND, LOAD CSV script), Memgraph (parallel
  LOAD CSV in analytical mode, online) and FalkorDB (bulk loader, online), all producing the
  same canonical property graph. Relationship types use the predicate's local name; the CURIE
  is kept in `predicate`.
- `KgxWriter` streaming sinks and `merge_shards` (in-memory digest or external-sort de-dup).
- `kgxport` CLI: `build`, `validate`, `merge`, `load`, `profile`, `audit`.

### Fixed (relative to the OttoKG code it replaces)
- Every KGX column is loaded with a proper type. Previously `speculated` and
  `calibrated_confidence` were stored as strings, and the LOAD CSV script dropped several
  columns.
- TSV booleans are written as `true`/`false`, and TSV is parsed with `csv` (`QUOTE_NONE`).
- Online Neo4j writes are batched, replacing one round trip per record.
- The Neo4j `LOAD CSV` path reads RFC 4180 CSV converted from KGX. Raw TSV was not safe:
  Neo4j always treats `"` as a quote character.
