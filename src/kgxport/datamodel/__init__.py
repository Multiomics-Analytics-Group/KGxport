"""Custom graph data models: validate against your own node/relationship types, not only Biolink.

A data model is read from the same formats OttoKG accepts for custom graph schemas -- the
YAML/JSON schema format, networkx node-link or Cytoscape JSON, GraphML/GML, Cypher patterns,
or a compiled OttoKG ontology directory -- and compiled into a profile that
:class:`~kgxport.biolink.BiolinkValidator` checks records against exactly as it checks
Biolink::

    from kgxport import BiolinkValidator, build_kgx, load_data_model

    profile = load_data_model(["model.cypher", "model_overlay.yaml"])  # structure + overlay
    graph = build_kgx(nodes, edges, "kg/", validator=BiolinkValidator(profile))

or, from the command line, ``kgxport validate ... --data-model model.yaml``. See
``docs/data-models.md``.
"""

from .model import (PROPERTY_TYPES, DataModel, DataModelError, EdgeType, NodeType, PropertyDef,
                    edge_name, humanize, node_name, property_type)
from .readers import (available_formats, detect_format, from_networkx, from_records,
                      is_data_model, load_data_model, parse_cypher, read_data_model,
                      read_data_models, register_reader)

__all__ = [
    "PROPERTY_TYPES", "DataModel", "DataModelError", "EdgeType", "NodeType", "PropertyDef",
    "available_formats", "detect_format", "edge_name", "from_networkx", "from_records",
    "humanize", "is_data_model", "load_data_model", "node_name", "parse_cypher",
    "property_type", "read_data_model", "read_data_models", "register_reader",
]
