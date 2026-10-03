# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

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
