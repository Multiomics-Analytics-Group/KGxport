# Validating against a custom data model

By default kgxport validates against the [Biolink Model](https://biolink.github.io/biolink-model/).
If your graph follows its own data model (your own node types, relationship types and their
properties), kgxport can validate against that model instead. Validation behaves the same way:
records are annotated with `data_model_valid` / `data_model_violations` (the field names can be
changed), the `annotate` / `drop` / `raise` policies apply, and reversed edges can be repaired.

kgxport reads the same model formats that [OttoKG](https://github.com/Multiomics-Analytics-Group/OttoKG)
accepts for custom graph schemas. The model file that grounds OttoKG's extraction can
therefore also validate the KGX it exports.

```python
from kgxport import BiolinkValidator, build_kgx, load_data_model

profile = load_data_model("model.yaml")              # or [structure, overlay, ...]
graph = build_kgx(nodes, edges, "kg/", validator=BiolinkValidator(profile))
print(graph.metadata["data_model"], graph.metadata["validation"])
```

```bash
kgxport validate --nodes kg/nodes.tsv --edges kg/edges.tsv --out-dir checked/ \
    --data-model model.cypher model_overlay.yaml
kgxport build --nodes raw_nodes.tsv --edges raw_edges.tsv --out-dir kg/ --validate \
    --data-model model.yaml
kgxport profile --data-model model.yaml --lint --save model-profile.json.gz
```

`--data-model` and `--biolink-version` are mutually exclusive. Any path accepted as a Biolink
version (`BiolinkValidator(version=...)`, `load_profile(...)`, `--biolink-version`, or
`KGXPORT_BIOLINK_VERSION`) is also recognised as a data model when it is one. For example, a
YAML file with `node_types` / `edge_types` is a data model, and one with `classes` / `slots`
is a Biolink Model YAML.

## Formats

| Format | Input | Detected from |
|---|---|---|
| `yaml` / `json` | The model itself (types as a list or a `{name: {...}}` map) | `.yaml`/`.yml`; JSON with `node_types` |
| `node-link` | networkx node-link JSON (`nodes` + `links`/`edges`) | JSON with `nodes` and `links`/`edges` |
| `cytoscape` | Cytoscape.js JSON (`elements`) | JSON with `elements` |
| `graphml` / `gml` | A model graph saved by networkx, yEd, … (needs `pip install "kgxport[datamodel]"`) | `.graphml` / `.gml` |
| `cypher` | Cypher patterns (`CREATE`/`MERGE`/`MATCH`) | `.cypher` / `.cql` / `.cyp` |
| `ottokg` | A compiled OttoKG ontology directory | directory with `biolink_classes.json` |

`--data-model-format` (or `format=`) forces a reader. Several files are layered: later files
overlay earlier ones. Types are matched by name, list fields are unioned, properties are merged
by name, and non-empty scalars win. References are checked once, after merging. A common setup
is to take the structure from a Cypher file and add ID prefixes and property constraints in a
small YAML overlay.

In graph-shaped inputs (networkx, node-link, Cytoscape, GraphML/GML), **a node is a node type
and an edge is a relationship type between two node types**. Each edge adds one
`(subject, object)` signature to its type. In Cypher, every
`(a:Label {props})-[:TYPE {props}]->(b:Label)` pattern declares the types and a signature.
Property maps hold types (`{name: STRING, mw: FLOAT}`, where a trailing `!` marks a required
property) or example values whose types are inferred. Extra labels become parents.

You can also pass a `DataModel`, a dict in the YAML layout, or an OttoKG `GraphSchema` object
(anything with `model_dump()`) to `load_data_model`.

## The YAML/JSON model

```yaml
name: Fermentation KG
version: "0.1"
namespace: ferm                 # categories are ferm:<Class>, predicates ferm:<name>

node_types:
  Microorganism:
    id_prefixes: [NCBITaxon]    # node ids must use one of these (inherited by subclasses)
    properties:
      gram_stain: {type: string, values: [positive, negative]}
  Strain:
    parents: [Microorganism]    # subsumption: a Strain satisfies Microorganism constraints
    properties:
      culture_collection_id: {type: string, required: true}
  Metabolite:
    id_prefixes: [CHEBI]
    properties:
      molecular_weight: {type: float, minimum: 0, unit: g/mol}
  Food: {id_prefixes: [FOODON]}

edge_types:
  produces:
    signatures: [[Microorganism, Metabolite]]    # allowed (subject, object) class pairs
    properties:
      yield_g_per_l: float
      evidence: {values: [measured, predicted], required: true}
  ferments:
    domain: [Microorganism]                      # Biolink-style constraints work too
    range: [Food]
    properties:
      days: {type: integer, minimum: 0, maximum: 365, unit: days}
  associated_with: {}                            # no constraints: any pair
```

| Node type field | Meaning |
|---|---|
| `parents` | Superclasses. Subsumption follows all of them. |
| `id_prefixes` | CURIE prefixes allowed for node ids (case-insensitive). Subclasses that declare none inherit them. |
| `properties` | Declared attributes. Subclasses inherit them. |
| `label`, `description`, `aliases` | Documentation. Kept for OttoKG; not used in validation. |

| Edge type field | Meaning |
|---|---|
| `domain` / `range` | Classes allowed as subject / object. When omitted, they are taken from the classes the signatures use. |
| `signatures` | Allowed `(subject, object)` pairs, with subsumption on both ends. Stricter than domain/range: `HAS` allowed for (Gene, Food) and (Food, Phenotype) does not allow (Gene, Phenotype). |
| `parents` | More general edge types. Their properties are inherited. |
| `inverse`, `symmetric` | Recorded in the profile. |
| `properties` | Declared attributes. |

An edge type with neither `domain`/`range` nor `signatures` accepts any pair of classes.

Names are normalized the same way OttoKG normalizes them:

- **Node types.** Identifiers are kept (`Strain`, `RNA_product`); other names are
  PascalCased (`"lactic acid bacterium"` becomes `LacticAcidBacterium`).
- **Edge types.** Identifiers are kept (`produces`, `TREATS`, `producedBy`); other names become
  snake case (`"produced by"` becomes `produced_by`).

Matching is case-sensitive. A category or predicate validates when it is written bare
(`Strain`) or with the model's namespace (`ferm:Strain`). With another prefix
(`biolink:Strain`), it is reported as unknown.

OttoKG-only fields are accepted and ignored: `domain` (the model-level phrase),
`fallback_predicates`, `core_classes`, `examples`, `predicate_choice`, `context`, `scope`,
`negation_cues` and `hypothesis`. Unknown fields are logged as warnings and also ignored.

## Attributes (properties)

Node and edge types declare the attributes their records carry under `properties`
(`attributes` and `props` are accepted as synonyms). A property can be written as
`name: type`, as `name: {type, required, values, unit, minimum, maximum, description}`, as a
list of `{name, ...}`, or as the string `"a:int, b"`.

| Property field | Meaning | Checked as |
|---|---|---|
| `type` | `string` (default), `integer`, `float`, `boolean`, `date`, `datetime`, `list` or `any`. Spellings such as `int`, `STRING`, `double` or `LIST<STRING>` are mapped to these | `invalid_type` |
| `required` | Every record of the type must set it | `missing_required` (error) |
| `values` | Allowed values (an enumeration) | `invalid_value` |
| `minimum` / `maximum` | Inclusive numeric bounds (`min` / `max` are accepted too). Only for `integer` and `float` | `out_of_range` |
| `unit` | Unit of the values (`mg`, `years`, `mmHg`). Documentation, not converted | – |
| `description` | Definition | – |

```yaml
node_types:
  Patient:
    properties:
      sex: {values: [female, male, other, unknown]}
      age: {type: integer, minimum: 0, maximum: 130, unit: years}
edge_types:
  takes:                                   # Patient -> Drug
    properties:
      dose: {type: float, minimum: 0}
      dose_unit: {values: [mg, g, mcg, mL, units]}
      route: {values: [oral, intravenous, intramuscular, subcutaneous, topical, inhaled]}
```

Attributes are inherited: a subclass gets its parents' properties, and an edge type gets those
of its `parents`. In KGX, an attribute is a column (TSV) or a key (JSON Lines) of the node or
edge record, next to `id`, `category`, `subject`, `predicate` and `object`, so attribute names
should not reuse those names. `kgxport profile --data-model ... --lint` reports bounds that
cannot be checked (on a non-numeric type, or `minimum` > `maximum`).

To check only the attributes of a record (for example values extracted from text, before the
graph is written), use `BiolinkValidator.property_codes`:

```python
v = BiolinkValidator(load_data_model("model.yaml"))
v.property_codes({"dose": -5, "route": "oral"}, predicate="takes")      # ['out_of_range']
v.property_codes({"age": 54}, categories=["clin:Patient"])              # []
```

## What is checked

Under a data model, kgxport checks everything it checks under Biolink, plus signatures and
declared properties:

| Code | Severity | Condition |
|---|---|---|
| `unknown_predicate` | error | The predicate is not an edge type of the model |
| `unknown_category` / `unknown_subject_category` / `unknown_object_category` | error | The category is not a node type of the model |
| `domain_violation` / `range_violation` | error | The subject / object class is not allowed |
| `signature_violation` | error | Domain and range hold, but the pair matches no signature |
| `missing_subject` / `missing_object` | error | The endpoint is not among the graph's nodes |
| `missing_required` | error | `id`/`category` (nodes) or `subject`/`predicate`/`object` (edges) is missing, or a property the type marks `required` is missing |
| `invalid_value` | warning | A property with `values` has a value outside them |
| `invalid_type` | warning | A property value does not fit its declared type |
| `out_of_range` | warning | A numeric property is below its `minimum` or above its `maximum` |
| `invalid_curie_prefix` | warning | The node id prefix is not in the class's `id_prefixes` |

The Translator provenance fields that Biolink requires (`knowledge_level`, `agent_type`,
`primary_knowledge_source`) are not required under a data model. Set `required_edge_fields=`
to change this. A record that has several categories conforms if any of them does, and it
gets the properties declared by all of them.

Type checks accept text that parses as the declared type. This is needed because KGX TSV cells
are text until they are loaded, so `"90.08"` passes as `float` and `"3"` as `integer`.

Use `check_properties=False` to turn off the declared-property checks. Use
`severity={"signature_violation": "warning"}` to change the severity of any code.

## Building with a data model

`build_kgx` writes bare categories and predicates with the validator's namespace. For example,
`category: "Strain"` is written as `ferm:Strain` and `predicate: "produces"` as `ferm:produces`.
Nodes and edges without a category get none (Biolink's defaults are `biolink:NamedThing` and
`biolink:Association`). To normalize without validating, pass `namespace="ferm"`.

In TSV, every attribute the model declares gets a column, even when the first records leave it
empty (inferred columns would otherwise only cover the first `column_sample` records).

`graph_metadata.json` records the model under `data_model`, with its name, version, namespace,
source and the SHA-256 of its normalized content, instead of under `biolink`.

When you load the graph, pass the profile to use the property types the model declares
(`float`, `integer`, `boolean`, `list`). For example,
`load(graph, "neo4j", profile=load_data_model("model.yaml"))`. Relationship types are the
predicate's local name (`produces`), as they are for Biolink. Nodes still carry the base
label `NamedThing` unless you set `base_label=` (or `--base-label`).
