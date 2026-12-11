# Loading into graph databases

```python
from kgxport import KgxGraph, load
graph = KgxGraph.open("kg/")               # or the result of build_kgx(...)
report = load(graph, backend, mode, **options)
print(report.summary())
```

## The canonical property graph

Every backend gets the same shape, so the same Cypher works everywhere:

```cypher
(:NamedThing:Drug {id: 'CHEBI:15365', category: ['biolink:Drug'], name: 'aspirin',
                   data_model_valid: true, data_model_violations: []})
  -[:treats {id: 'kgxport:e-…', predicate: 'biolink:treats', publications: ['PMID:1'],
             data_model_valid: true, data_model_violations: [], …}]->
(:NamedThing:Disease {id: 'MONDO:0005148', …})

(:KgxGraphMeta {id: 'kgxport:graph', biolink_version: '4.4.5', edges: 1, metadata_json: '…'})
```

| Option | Default | Effect |
|---|---|---|
| `strip_prefix` | `True` | Relationship type `treats`. `False` uses `biolink:treats`, which must be back-quoted in every query |
| `base_label` | `NamedThing` | Label on every node; the `id` index or constraint is built on it |
| `category_labels` | `True` | Adds one label per category |
| `only_valid` | `False` | Skips edges with `data_model_valid = false` |
| `types` | — | Property type overrides: `{"col": "str"|"int"|"float"|"bool"` (append `[]` for lists)`}` |

Property types are resolved in this order:

1. explicit `types`;
2. the Biolink profile's slot ranges, if `profile=` is given;
3. kgxport's KGX defaults (`category` and `publications` are lists, `negated` is a boolean, …);
4. a sniff of the data.

The plan scans **every record** once (`LoadPlan.from_graph(graph, sample=None)`). This finds
columns that first appear late in a JSON Lines file, and makes sniffed types fit every value.
For very large graphs, `sample=N` limits the scan; a later value that does not fit a sniffed
type is then kept as text, with a warning. Strings with leading zeros (`"007"`) stay strings.
Empty values are not stored.

## Neo4j

| Mode | What happens |
|---|---|
| `bulk` | Writes `neo4j_nodes.csv` / `neo4j_edges.csv` with typed headers (`score:double`, `category:string[]`, `:LABEL`, `:TYPE`) and, with `run=True`, runs `neo4j-admin database import full`. **Offline**: stop the DBMS first. Afterwards run `report.cypher` (id constraint and metadata node). |
| `script` | Same files and command, nothing executed. |
| `online` | `UNWIND $rows` batches of `MERGE` statements via the official driver. Idempotent and needs no plugins. `write="create"` is faster on an empty database. |

`neo4j_load_csv_script(graph, plan, out_dir)` is the no-downtime alternative, with no APOC
needed. It writes the graph as RFC 4180 CSV (`neo4j_load_nodes.csv`, `neo4j_load_edges.csv`)
and returns a `LOAD CSV` script for those files. Raw KGX TSV can't be used here: Neo4j always
treats `"` as a quote character, and evidence text often starts with one. Copy the two files
into Neo4j's `import/` directory and run the script with `cypher-shell -f`.

Options: `uri`, `auth`, `database`, `out_dir`, `run`, `neo4j_admin`, `admin_args`,
`batch_size`, `workers`, `edge_workers` (set it to 1 if hub nodes cause lock retries).

## Memgraph

| Mode | What happens |
|---|---|
| `bulk` | `STORAGE MODE IN_MEMORY_ANALYTICAL` → `CREATE INDEX ON :NamedThing(id)` → `LOAD CSV` nodes (one file per label set) → `LOAD CSV` edges **in parallel** (files split by type and `chunk_rows`) → back to `IN_MEMORY_TRANSACTIONAL`. The CSVs must be readable by the server: write them to a directory mounted into the container and pass `server_dir` (the same directory as the server sees it). |
| `script` | Writes the CSVs and returns the statements. |
| `online` | `UNWIND` batches over Bolt, `workers` threads, with retries on conflicts. |

Options: `uri` (default `bolt://localhost:7687`), `auth`, `out_dir`, `server_dir`, `workers`,
`chunk_rows`, `write`, `analytical`. If a `LOAD CSV` statement fails, the storage mode is still
switched back to `IN_MEMORY_TRANSACTIONAL`.

Analytical mode is not ACID and disables durability during the import. That's the trade-off
Memgraph recommends for initial bulk loads. Snapshot afterwards if you need persistence.

## FalkorDB

| Mode | What happens |
|---|---|
| `bulk` | Writes schema-enforced CSVs (`id:ID(NamedThing)`, `score:DOUBLE`, `category:ARRAY` as Python-literal lists, one relationship file per type) and runs `falkordb-bulk-insert GRAPH --enforce-schema --id-type STRING --skip-invalid-nodes --skip-invalid-edges --nodes-with-label NamedThing … --relations-with-type treats …`. Dangling edges, which soft validation keeps in the KGX file, are skipped rather than aborting the import. Then it creates the `id` index, adds the category labels in batches, and writes the metadata node. The bulk tool creates a **new** graph key. |
| `script` | Same files and command, nothing executed. |
| `online` | `UNWIND` batches through the `falkordb` client into an existing graph. |

Options: `graph_name`, `url` (or `host`/`port`/`password`), `out_dir`, `run`, `bulk_insert`,
`extra_args`, `batch_size`, `workers`.

The bulk-loader command line follows the `falkordb-bulk-loader` documentation. If your
installed version uses different flag names, pass `extra_args` or edit
`report.commands[0]` (script mode).

## Performance notes

- For a new database, `bulk` is the fastest path on every backend, by an order of magnitude
  or more. Use `online` for incremental updates or when you have no access to the server's
  filesystem.
- Online loading creates the `id` index **before** loading. Edges are matched on it.
- Batches are grouped by label set or relationship type, so each statement has literal labels
  or types. That makes statements cacheable and avoids APOC.
- At most `2 × workers` batches are in flight, so memory stays flat.
