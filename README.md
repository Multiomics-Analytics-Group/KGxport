# kgxport

**Build KGX knowledge graphs, validate them against Biolink (or your own graph data model)
with soft enforcement, and bulk-load them into Neo4j, Memgraph or FalkorDB.**

kgxport takes a node list and an edge list (Python objects, DataFrames or files) through
three independent steps:

| Step | What it does | Entry point |
|---|---|---|
| **Build** | Normalizes records to the [KGX](https://github.com/biolink/kgx) format (`biolink:` CURIE categories, list-valued fields, stable content-addressed edge ids) and streams them to KGX TSV or JSON Lines. | `build_kgx` |
| **Validate** | Checks every node and edge against the [Biolink Model](https://biolink.github.io/biolink-model/), or against a custom data model, and **annotates** it (`data_model_valid`, `data_model_violations`) instead of dropping it. | `BiolinkValidator`, `load_data_model` |
| **Load** | Loads the graph into a graph database: offline bulk import, online batched `UNWIND`, or script-only. | `load` |

Memory stays flat as graphs grow. Records are streamed, the Biolink checks are bitmask
operations with memoized verdicts, and de-duplication keeps a 16-byte digest per id rather than
the id itself. For edge-id sets too large for RAM, shard merging can de-duplicate on disk.

## Install

```bash
pip install kgxport                  # build + validate + CSV/script export (needs only PyYAML)
pip install "kgxport[neo4j]"         # + Neo4j / Memgraph online loading (Bolt driver)
pip install "kgxport[falkordb]"      # + FalkorDB client and bulk loader
pip install "kgxport[datamodel]"     # + networkx, for GraphML/GML data models
pip install "kgxport[all]"
```

Python ≥ 3.10.

## Quick start

```python
from kgxport import BiolinkValidator, build_kgx, load

nodes = [
    {"id": "CHEBI:15365", "category": "Drug", "name": "aspirin"},
    {"id": "MONDO:0005148", "category": "Disease", "name": "type 2 diabetes"},
]
edges = [
    {"subject": "CHEBI:15365", "predicate": "treats", "object": "MONDO:0005148",
     "publications": ["PMID:123"]},
]

graph = build_kgx(
    nodes, edges, "kg/",                       # writes kg/nodes.tsv, kg/edges.tsv, kg/graph_metadata.json
    edge_defaults={"primary_knowledge_source": "infores:my-kg",
                   "knowledge_level": "knowledge_assertion",
                   "agent_type": "manual_agent"},
    validator=BiolinkValidator(),              # Biolink "master" by default; see below
)
print(graph.metadata["validation"])            # counts per violation code

load(graph, backend="neo4j", mode="online",
     uri="neo4j://localhost:7687", auth=("neo4j", "secret"))
```

The same steps from the command line:

```bash
kgxport build --nodes raw_nodes.tsv --edges raw_edges.tsv --out-dir kg/ --validate
kgxport load kg/ --backend memgraph --mode online --uri bolt://localhost:7687 --workers 8
kgxport load kg/ --backend neo4j --mode script --out-dir kg/neo4j   # prints the neo4j-admin command
kgxport validate --nodes other/nodes.tsv --edges other/edges.tsv --out-dir checked/ --biolink-version 4.2.6
```

## Soft Biolink validation

Biolink's domain/range constraints don't cover every legitimate use case, so a hard filter
silently erases real knowledge. kgxport keeps every record and annotates it instead:

| Field | Meaning |
|---|---|
| `data_model_valid` | `true` when there is no *error*-level violation |
| `data_model_violations` | sorted list of codes, e.g. `["range_violation"]` (warnings included) |
| `data_model_repaired` | `"reversed"` when `repair_reversed=True` swapped subject/object to satisfy domain/range |

The codes are stable strings, listed in [docs/validation.md](docs/validation.md). They include
`unknown_predicate`, `domain_violation`, `range_violation`, `missing_subject`,
`unknown_category`, `invalid_qualifier`, `noncanonical_predicate` and others.
`ValidationSummary` and `graph_metadata.json` count each code.

You choose where to be strict:

```python
BiolinkValidator(policy="annotate")   # default: keep and annotate everything
BiolinkValidator(policy="drop")       # drop invalid edges at build time
BiolinkValidator(policy="raise")      # fail on the first invalid record
load(graph, "neo4j", only_valid=True) # keep everything on disk, load only valid edges
```

```cypher
// ...or decide at query time
MATCH (d:Drug)-[r:treats]->(x) WHERE r.data_model_valid RETURN d, x
MATCH ()-[r]->() WHERE 'range_violation' IN r.data_model_violations RETURN r.predicate, count(*)
```

### Which Biolink version?

`KGXPORT_BIOLINK_VERSION` (or `version=`/`--biolink-version`) selects the model:

- `master` (default): the latest development head, cached for 24 h;
- a release tag such as `4.2.6`;
- `bundled`: the offline snapshot shipped in the wheel;
- a path to a `biolink-model.yaml` or a compiled profile.

Every graph records the exact version and the YAML's SHA-256 in `graph_metadata.json`.
**Read [docs/biolink-versioning.md](docs/biolink-versioning.md) before publishing results:**
tracking `master` means the same input can validate differently from one week to the next.

## Validating against your own data model

If your graph follows its own model instead of Biolink, describe the model once and validate
against it in the same soft way. kgxport reads the formats that
[OttoKG](https://github.com/Multiomics-Analytics-Group/OttoKG) accepts for custom graph
schemas:

- a YAML/JSON model with node types, edge types and their properties;
- networkx node-link or Cytoscape JSON;
- GraphML/GML;
- Cypher patterns;
- a compiled OttoKG ontology directory.

Several files can be layered, for example a Cypher structure plus a YAML overlay.

```python
from kgxport import BiolinkValidator, build_kgx, load_data_model

profile = load_data_model("model.yaml")          # namespace e.g. "ferm"
graph = build_kgx(nodes, edges, "kg/", validator=BiolinkValidator(profile))
```

```bash
kgxport validate --nodes kg/nodes.tsv --edges kg/edges.tsv --out-dir checked/ --data-model model.yaml
```

kgxport checks subsumption, domain/range, ID prefixes and the predicate's triple
**signatures** (allowed subject/object class pairs, reported as `signature_violation`). It
also checks the attributes (properties) each node and edge type declares: required properties,
allowed values, value types and numeric ranges. See [docs/data-models.md](docs/data-models.md).

## Loading

All backends receive the same property graph:

- **Nodes:** labelled `NamedThing` plus one label per category (`:NamedThing:Drug`). All KGX
  columns become typed properties, with `id` unique.
- **Relationships:** the type is the predicate's local name (`treats`). The full CURIE is kept
  in the `predicate` property. All KGX columns become typed properties, including
  `data_model_valid` and `data_model_violations`.
- **Metadata:** one `KgxGraphMeta` node holds the graph metadata.

| Backend | `bulk` (fastest, new database) | `online` (running database) |
|---|---|---|
| Neo4j | `neo4j-admin database import full` with typed-header CSVs | batched `UNWIND`/`MERGE`, no APOC |
| Memgraph | parallel `LOAD CSV` in `IN_MEMORY_ANALYTICAL` mode | batched `UNWIND` over Bolt, multi-threaded |
| FalkorDB | `falkordb-bulk-insert` with schema-enforced CSVs, then labels and index | batched `UNWIND` via the `falkordb` client |

`mode="script"` writes the files and returns the commands/Cypher without executing
anything. Property types come from the Biolink slot definitions, kgxport's KGX defaults, a
sniff of the data, and your overrides (`types={"publication_date": "str"}`), so booleans stay
booleans and scores stay floats. Details: [docs/loaders.md](docs/loaders.md).

## Parallel pipelines

Writers are streaming sinks, so parallel producers can each write a shard and merge at the end:

```python
from kgxport import KgxWriter, merge_shards

with KgxWriter(f"shards/nodes.{worker}.tsv", f"shards/edges.{worker}.tsv") as w:
    for doc in my_documents:
        w.add(doc.nodes, doc.edges)          # flushed per call, tail-able

merge_shards(node_shards, edge_shards, "kg/nodes.tsv", "kg/edges.tsv")   # streaming, de-duplicated
merge_shards(..., dedup_edges="external")    # disk-backed `sort -u` when ids exceed RAM
```

## Development

```bash
pip install -e ".[dev]"
pytest                       # unit tests (offline; integration tests are deselected)
pytest -m integration        # needs running databases, see tests/integration/test_backends.py
ruff check src tests
python scripts/benchmark.py  # throughput check
```

## License

Apache-2.0. Developed by the Multi-omics Network Analytics (MoNA) group, DTU Health Tech, as
the graph-building core of [OttoKG](https://github.com/Multiomics-Analytics-Group/OttoKG).
