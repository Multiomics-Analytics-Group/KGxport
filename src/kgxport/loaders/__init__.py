"""Load KGX graphs into Neo4j, Memgraph or FalkorDB (bulk, online or script modes).

Use :func:`load` as the single entry point::

    from kgxport import KgxGraph, load
    report = load(KgxGraph.open("kg/"), backend="memgraph", mode="online",
                  uri="bolt://localhost:7687")
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Union

from ..kgx.graph import KgxGraph
from .base import (DEFAULT_BASE_LABEL, CypherExecutor, LoadPlan, LoadReport, quote_name,
                   sanitize_name)
from .cypher import CypherDialect, load_online
from .falkordb import FalkorDBExecutor, load_falkordb
from .memgraph import MemgraphExecutor, load_memgraph
from .neo4j import Neo4jExecutor, load_neo4j, neo4j_load_csv_script

BACKENDS = ("neo4j", "memgraph", "falkordb")
MODES = ("online", "bulk", "script")


def load(graph: Union[KgxGraph, str], backend: str, mode: str = "online", *,
         plan: Optional[LoadPlan] = None, types: Optional[Mapping[str, str]] = None,
         base_label: str = DEFAULT_BASE_LABEL, strip_prefix: bool = True,
         category_labels: bool = True, only_valid: bool = False, profile: Any = None,
         **kwargs: Any) -> LoadReport:
    """Load a KGX graph into a graph database.

    Args:
        graph: A :class:`~kgxport.KgxGraph` or a directory containing ``nodes.*``/``edges.*``.
        backend: ``"neo4j"``, ``"memgraph"`` or ``"falkordb"``.
        mode: ``"online"`` (running database, batched UNWIND), ``"bulk"`` (backend's fast
            import path) or ``"script"`` (write files/commands, execute nothing).
        plan: A prepared :class:`LoadPlan` (built from the graph when omitted).
        types: Property type overrides, e.g. ``{"publication_date": "str"}``.
        base_label: Label carried by every node.
        strip_prefix: Relationship type ``treats`` (default) instead of ``biolink:treats``;
            the CURIE is always kept in the ``predicate`` property.
        category_labels: Add one label per Biolink category.
        only_valid: Skip edges annotated ``data_model_valid = false``.
        profile: Optional Biolink profile supplying slot types.
        **kwargs: Backend options (connection, ``out_dir``, ``batch_size``, ``workers``...).

    Returns:
        The :class:`LoadReport`.

    Raises:
        ValueError: For an unknown backend or mode.
    """
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {BACKENDS}, got {backend!r}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    if not isinstance(graph, KgxGraph):
        graph = KgxGraph.open(graph)
    plan = plan or LoadPlan.from_graph(graph, profile=profile, types=types,
                                       base_label=base_label, strip_prefix=strip_prefix,
                                       category_labels=category_labels, only_valid=only_valid)
    fn = {"neo4j": load_neo4j, "memgraph": load_memgraph, "falkordb": load_falkordb}[backend]
    return fn(graph, mode=mode, plan=plan, **kwargs)


__all__ = [
    "load", "BACKENDS", "MODES", "LoadPlan", "LoadReport", "CypherExecutor", "CypherDialect",
    "load_online", "load_neo4j", "load_memgraph", "load_falkordb", "neo4j_load_csv_script",
    "Neo4jExecutor", "MemgraphExecutor", "FalkorDBExecutor", "quote_name", "sanitize_name",
    "DEFAULT_BASE_LABEL",
]
