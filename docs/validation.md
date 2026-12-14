# Validation reference

`BiolinkValidator` annotates records. It never removes them unless you ask it to
(`policy="drop"`). It validates against the Biolink Model, or against a custom graph data
model loaded with `load_data_model`. The codes are the same for both; custom models add the
codes listed in [data-models.md](data-models.md#what-is-checked).

## Annotations

| Field | Type | Present on | Meaning |
|---|---|---|---|
| `data_model_valid` | bool | nodes, edges | No error-level violation |
| `data_model_violations` | list[str] | nodes, edges | Sorted violation codes (errors and warnings) |
| `data_model_repaired` | str | edges | `reversed` if `repair_reversed=True` swapped subject/object |

The names can be changed (`valid_field=`, `violations_field=`, `repaired_field=`).

## Violation codes

Codes are stable: they are never renamed, only added. Severity can be overridden per validator,
e.g. `BiolinkValidator(severity={"invalid_curie_prefix": "error"})`.

### Edges

| Code | Default severity | Condition |
|---|---|---|
| `unknown_predicate` | error | Predicate is not a Biolink slot descending from `related to` (non-`biolink:` CURIEs included) |
| `abstract_predicate` | warning | Predicate is `abstract` in Biolink (use a concrete child) |
| `deprecated_predicate` | warning | Predicate is deprecated in this version |
| `noncanonical_predicate` | warning | Predicate's inverse is the canonical direction |
| `missing_subject` / `missing_object` | error | Endpoint id is not among the graph's nodes |
| `unknown_subject_category` / `unknown_object_category` | error | No category of the endpoint is a Biolink class, so domain/range can't be checked |
| `domain_violation` | error | No subject category is (a descendant of) the predicate's domain |
| `range_violation` | error | No object category is (a descendant of) the predicate's range |
| `signature_violation` | error | Domain and range hold, but the (subject, object) pair matches none of the predicate's signatures (data models only) |
| `invalid_qualifier` | warning | A `*_qualifier` property is not a Biolink qualifier slot |
| `invalid_value` | warning | An enum-ranged property (`knowledge_level`, `agent_type`, …, or a data-model property with `values`) has a value outside its enum |
| `invalid_type` | warning | A property declared by the data model has a value of the wrong type (data models only) |
| `out_of_range` | warning | A numeric property is below its declared `minimum` or above its `maximum` (data models only) |
| `missing_required` | error | One of `subject`, `predicate`, `object`, `knowledge_level`, `agent_type`, `primary_knowledge_source` is missing (configurable; only the first three under a data model), or a property the data model marks `required` is missing |

### Nodes

| Code | Default severity | Condition |
|---|---|---|
| `unknown_category` | error | A category is not a Biolink class |
| `abstract_category` | warning | Every category is abstract or a mixin |
| `deprecated_category` | warning | A category is deprecated |
| `invalid_curie_prefix` | warning | The id prefix is not in the categories' `id_prefixes` (inherited from ancestors when a class declares none; case-insensitive) |
| `missing_required` | error | `id` or `category` missing, or a property the data model marks `required` is missing |
| `invalid_value` / `invalid_type` / `out_of_range` | warning | A node property declared by the data model breaks its `values`, type or bounds (data models only) |

## Semantics

- **Subsumption** follows `is_a`, `mixins` and `union_of`. For example, `Drug` satisfies the
  `treats` domain `ChemicalOrDrugOrTreatment` through its mixin.
- **Multiple categories:** a node satisfies a constraint if *any* of its categories does.
- **Domain/range inheritance:** a predicate without its own domain/range inherits the nearest
  one along `is_a` (then mixins), as Biolink intends.
- **Repair:** with `repair_reversed=True`, an edge that fails domain or range in its asserted
  orientation but passes both when swapped is swapped and marked `data_model_repaired=reversed`.
  In `build_kgx`, the edge id is computed *after* repair, so a repaired edge that duplicates
  an existing one is de-duplicated.
- **Policies:** `annotate` keeps everything. `drop` removes invalid **edges**; nodes are always
  kept and annotated. `raise` raises `BiolinkValidationError` on the first invalid record.

## Relation to the `kgx` toolkit

The `kgx` Validator produces one aggregated report per graph. kgxport needs a verdict per
record, and it has to be fast and light enough to run inside every worker of a parallel
pipeline. For a release-time conformance certificate, run the official tool on the output:
`kgxport audit --nodes kg/nodes.tsv --edges kg/edges.tsv --biolink-version 4.2.6`
(requires `pip install "kgxport[kgx]"`).
