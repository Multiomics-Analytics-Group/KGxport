# Creating the kgxport repository

This folder is a complete, untracked project tree. Nothing has been committed. These are the
steps to publish it under the MoNA GitHub organization and connect OttoKG to it.

> **Placeholder URL:** the URLs below use `MoNA-group` as the organization name. If your
> organization is called something else, replace it in `pyproject.toml` (`[project.urls]`),
> `README.md`, and in OttoKG's `.github/workflows/ci.yml`, `README.md` and
> `docs/ARCHITECTURE.md`.
> ```bash
> grep -rl "MoNA-group" . ../OttoKG --include=*.md --include=*.toml --include=*.yml
> ```

## 1. Check it locally

```bash
cd kgxport
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
ruff check src tests
pytest                      # ~150 offline unit tests; integration tests are deselected
python scripts/benchmark.py # throughput sanity check
```

Optional: test against real databases. The loaders were checked against a fake database
only, because no database server could be reached from the build environment.

```bash
docker run -d --name kgx-neo4j -p 7687:7687 -e NEO4J_AUTH=neo4j/kgxport-test neo4j:5
docker run -d --name kgx-memgraph -p 7688:7687 memgraph/memgraph
docker run -d --name kgx-falkor -p 6379:6379 falkordb/falkordb
pip install -e ".[all]"
KGXPORT_TEST_NEO4J_URI=neo4j://localhost:7687 KGXPORT_TEST_NEO4J_AUTH=neo4j:kgxport-test \
KGXPORT_TEST_MEMGRAPH_URI=bolt://localhost:7688 KGXPORT_TEST_FALKORDB_URL=redis://localhost:6379 \
pytest -m integration -v
```

## 2. Create the repository and the first commit

Create an **empty** repository `kgxport` in the MoNA organization on GitHub, with no README
and no licence (both are already here). Then:

```bash
cd kgxport
git init -b main
git add .
git commit -m "feat: kgxport 0.1.0 - KGX build, soft Biolink validation, Neo4j/Memgraph/FalkorDB loading

Extracted from OttoKG (ottokg.kgx, ottokg.sinks, ottokg.neo4j_bulk and the domain/range
checks of ottokg.stage4_serialization) and generalized:

- build_kgx: KGX TSV/JSONL from objects, DataFrames or files; stable edge ids; dedup
- BiolinkValidator: soft enforcement (data_model_valid / data_model_violations), annotate/drop/raise
- load_profile: Biolink version configurable (master default, tags, bundled 4.4.5, files)
- loaders: neo4j-admin / LOAD CSV / UNWIND, Memgraph analytical LOAD CSV, FalkorDB bulk loader
- canonical property graph: relationship type = predicate local name, CURIE in 'predicate'
- kgxport CLI: build, validate, merge, load, profile, audit"
git remote add origin git@github.com:MoNA-group/kgxport.git
git push -u origin main
git tag -a v0.1.0 -m "kgxport 0.1.0"
git push origin v0.1.0
```

**Optional: keep the OttoKG history** of the extracted modules. Instead of the plain
`git init` above, you can start from a filtered copy of OttoKG (needs `git-filter-repo`):

```bash
git clone ../OttoKG kgxport-history && cd kgxport-history
git filter-repo --path ottokg/kgx.py --path ottokg/sinks.py --path ottokg/neo4j_bulk.py \
    --path tests/test_kgx.py --path tests/test_neo4j_bulk.py --path tests/test_sinks.py
# then copy this folder's contents over it, commit, and push as above
```

## 3. Publish to PyPI (optional, recommended)

Until kgxport is on PyPI, OttoKG installs it from GitHub (see step 4).

1. On PyPI, add a *trusted publisher* for `MoNA-group/kgxport` (workflow `release.yml`).
   `kgxport` was not taken on 2026-10-03.
2. Add a release workflow, or build and upload by hand:
   ```bash
   pip install build twine && python -m build && twine upload dist/*
   ```

## 4. Commit the OttoKG side

The OttoKG changes are already in your OttoKG working tree, uncommitted. Your own earlier
uncommitted edits to `lib/README.md` and `ottokg/__init__.py` are preserved. Review them with
`git diff`, then:

```bash
cd ../OttoKG
pip install -e ../kgxport           # until kgxport is on PyPI
pip install -e ".[dev]" && pytest   # two pre-existing failures are unrelated (see below)
git checkout -b feat/kgxport
git add -A ottokg scripts tests app docs README.md pyproject.toml requirements.txt .github
git commit -m "feat: build on kgxport; soft Biolink validation; Neo4j/Memgraph/FalkorDB loading

- KGX writing, shard merging, dedup and graph-DB loading now come from kgxport
  (ottokg.kgx is a thin KGNode/KGEdge -> KGX adapter; public API and edge ids unchanged)
- Stage 4: evidence check stays hard; the Biolink check is soft by default
  (biolink_policy=annotate keeps and flags edges with data_model_valid/data_model_violations;
  biolink_policy=drop restores the previous behaviour)
- OTTOKG_BIOLINK_VERSION (default master) for build_ontology.py and validation;
  OTTOKG_BIOLINK_PROFILE=ontology|full; docs/BIOLINK_VERSIONING.md
- load_graph / scripts/load_graph.py: Neo4j, Memgraph, FalkorDB (bulk/online/script);
  relationship types are predicate local names (treats), CURIE kept in 'predicate'
- evaluate_biored.py scores annotate and drop from one run and reports both
- app: 'Only Biolink-valid edges' filter and a 'Flagged by Biolink' panel
- removed ottokg.neo4j_bulk, write_to_neo4j, validate_with_linkml and scripts/kgx_to_neo4j.py
  (use load_graph / scripts/load_graph.py; --load-csv for a no-downtime Neo4j script)
- fix: ottokg/pubmed.py imports Path (was an undefined name)"
```

Before pushing, check that the kgxport pin in OttoKG's `.github/workflows/ci.yml`
(`kgxport @ git+https://github.com/MoNA-group/kgxport.git@v0.1.0`) points at the tag you
pushed. `docs/application_note.docx` is untracked in OttoKG and was not touched; it is not
part of this change.

## Known follow-ups

- **Unverified loader paths:** the FalkorDB bulk-loader flags and the `ARRAY` cell format
  follow the `falkordb-bulk-loader` documentation but have not been run against a real server.
  The CI `integration` job is the first real check.
- **Pre-existing OttoKG issues, not introduced here:**
  - two failing tests, `test_communities.py::test_community_names_labels_each_community_separately`
    and `test_ontology_selection.py::test_a_selection_widens_retrieval`;
