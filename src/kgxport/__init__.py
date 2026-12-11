"""kgxport -- build, validate and load KGX knowledge graphs.

Three steps, each usable on its own:

1. **Build** a KGX graph from node/edge lists (objects, DataFrames or files):
   :func:`build_kgx`.
2. **Validate** it against the Biolink Model -- or a custom graph data model
   (:func:`load_data_model`) -- with *soft enforcement*: records are annotated with
   ``data_model_valid`` / ``data_model_violations`` instead of being dropped:
   :class:`BiolinkValidator` (pass it to :func:`build_kgx`, or use :func:`validate_kgx`).
3. **Load** it into Neo4j, Memgraph or FalkorDB, offline (bulk) or online: :func:`load`.

Example::

    from kgxport import BiolinkValidator, build_kgx, load
    graph = build_kgx(nodes, edges, "kg/", validator=BiolinkValidator(version="master"))
    # or against your own data model (YAML/JSON, node-link, Cytoscape, GraphML, Cypher...)
    graph = build_kgx(nodes, edges, "kg/",
                      validator=BiolinkValidator(load_data_model("model.yaml")))
    load(graph, backend="neo4j", mode="online", uri="neo4j://localhost:7687",
         auth=("neo4j", "secret"))
"""

from ._version import __version__
from .biolink import (BiolinkProfile, BiolinkValidationError, BiolinkValidator, Violation,
                      load_profile)
from .config import Settings, get_settings
from .datamodel import DataModel, DataModelError, load_data_model, read_data_models
from .dedup import DigestSet
from .kgx import (KgxWriter, PropertySchema, RecordSink, biolink_category, merge_shards,
                  read_records)
from .kgx.graph import KgxGraph, build_kgx, make_edge_id, read_metadata, validate_kgx
from .loaders import LoadPlan, LoadReport, load

__all__ = [
    "__version__", "build_kgx", "validate_kgx", "load", "KgxGraph", "KgxWriter",
    "RecordSink", "BiolinkValidator", "BiolinkValidationError", "BiolinkProfile",
    "load_profile", "Violation", "PropertySchema", "LoadPlan", "LoadReport", "DigestSet",
    "merge_shards", "read_records", "biolink_category", "make_edge_id", "read_metadata",
    "Settings", "get_settings", "DataModel", "DataModelError", "load_data_model",
    "read_data_models",
]
