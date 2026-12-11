# Choosing a Biolink Model version

kgxport validates against a **profile**: a compact, compiled view of one Biolink Model
version (classes, predicates, domain/range, qualifiers, enums, slot types). Which version you
validate against changes the results, so the choice is a reproducibility decision as well as
a configuration one.

## How to set it

In order of precedence:

1. `BiolinkValidator(profile=...)` or `BiolinkValidator(version=...)` in code, or
   `--biolink-version` on the CLI;
2. the `KGXPORT_BIOLINK_VERSION` environment variable;
3. the default, `master`.

| Value | Meaning | Network | Cached |
|---|---|---|---|
| `master` (default) | Development head of `biolink/biolink-model` | yes, at most once per `KGXPORT_BIOLINK_TTL_HOURS` (24 h) | yes, with a TTL |
| `4.2.6` / `v4.2.6` | A release tag | once | forever |
| `bundled` | The snapshot shipped inside kgxport (recorded in its metadata) | never | n/a |
| `/path/biolink-model.yaml` | A local model file (compiled on load) | never | in-process only |
| `/path/profile.json.gz` | A profile saved with `BiolinkProfile.save` / `kgxport profile --save` | never | n/a |

Other settings: `KGXPORT_BIOLINK_URL` (download template containing `{ref}`, for mirrors) and
`KGXPORT_CACHE_DIR` (default `~/.cache/kgxport`).

**Offline behaviour.** If `master` cannot be downloaded, kgxport falls back to a stale cached
copy, then to the bundled snapshot, and logs a warning. If a **pinned tag** cannot be
downloaded, kgxport raises an error, unless the bundled snapshot *is* that tag or you pass
`allow_fallback=True`. That way a pinned run never silently validates against a different
model.

## Implications of tracking `master`

Tracking `master` gives you the newest predicates, classes and qualifiers, which suits active
development and catching modelling issues early. The cost is reproducibility:

- **Results drift.** Biolink regularly adds, deprecates and re-scopes predicates and changes
  domain/range. The same KGX input can get different `data_model_valid` / `data_model_violations`
  annotations on different days. Counts in papers, dashboards or regression tests can change
  without any change to your code or data.
- **Breaking changes land unannounced.** A predicate you use can become deprecated
  (`deprecated_predicate`) or move under a new parent. Its domain/range then changes as well,
  because domain/range is inherited along `is_a`.
- **Downstream disagreement.** Tools that pin a release, such as KGX, Translator services and
  ontology builds, may judge the same edge differently.
- **Cache staleness.** Within the TTL window you validate against the copy downloaded earlier,
  not the live head. Use `kgxport profile --refresh` to update now.

**What kgxport records so you can audit drift.** `graph_metadata.json → biolink` stores the
model's own `version` string, the git ref, the source URL and the **SHA-256 of the YAML**. Two
graphs validated against byte-identical models have the same hash, even when both say
`master`.

## Recommendations

| Situation | Use |
|---|---|
| Exploratory work, development | `master` (default) |
| Results in a paper, a release, a benchmark, CI regression tests | a **pinned tag**, e.g. `KGXPORT_BIOLINK_VERSION=4.2.6` |
| Air-gapped / HPC nodes without internet | `bundled`, or a saved profile file copied to the cluster |
| Comparing two graphs | the same pinned version, and check `biolink.sha256` in both metadata files |

To freeze the exact `master` you validated against, save the profile with
`kgxport profile --biolink-version master --save biolink-profile.json.gz` and point
`KGXPORT_BIOLINK_VERSION` at that file.

## Host applications

Applications that embed kgxport (for example OttoKG) should forward their own Biolink setting
to kgxport, so extraction schema and validation use the same model. Applications that keep
their own Biolink *subset* can build a profile from it with `BiolinkProfile.from_tables(...)`.
In that case the subset's provenance should be recorded in `meta`.
