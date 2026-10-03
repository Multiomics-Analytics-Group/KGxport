"""Memgraph loading: parallel ``LOAD CSV`` in analytical mode, or online ``UNWIND`` batches.

Modes:

``bulk``
    Follows Memgraph's import best practices: switch to ``IN_MEMORY_ANALYTICAL`` storage
    (no delta tracking), create the ``:NamedThing(id)`` index, ``LOAD CSV`` the nodes, then
    load the relationship files *in parallel* (one CSV chunk per worker), then switch back to
    ``IN_MEMORY_TRANSACTIONAL``. The CSV files must be readable by the Memgraph server: write
    them to a directory mounted into the container and pass ``server_dir`` (the same
    directory as the server sees it, e.g. ``/var/lib/memgraph/import``).
``script``
    Writes the same CSVs and returns the Cypher statements without executing anything.
``online``
    Batched ``UNWIND`` statements over Bolt (works without any shared filesystem).

Memgraph speaks Bolt, so the official ``neo4j`` Python driver is used (extra ``memgraph``).
"""

from __future__ import annotations

import csv
import time
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from typing import IO, Any, Dict, List, Optional, Sequence, Tuple

from ..kgx.encode import LIST_DELIMITER, scalar_text
from ..kgx.graph import KgxGraph
from .base import (LoadPlan, LoadReport, flatten_metadata, labels_clause, quote_name,
                   run_with_retry, sanitize_name)
from .cypher import CypherDialect, _Pool, load_online
from .neo4j import Neo4jExecutor, _cypher_literal


class MemgraphDialect(CypherDialect):
    """Memgraph statement variants."""

    name = "memgraph"

    def index_statements(self, base_label: str) -> List[str]:
        """Label-property index on ``id`` (Memgraph's syntax; idempotent there).

        Args:
            base_label: Base node label.

        Returns:
            Statements.
        """
        return [f"CREATE INDEX ON :{quote_name(base_label)}(id)"]


class MemgraphExecutor(Neo4jExecutor):
    """Bolt executor for Memgraph (``neo4j`` driver; no database name by default).

    Args:
        uri: Bolt URI (``bolt://localhost:7687``).
        auth: ``(user, password)``; Memgraph's default is no authentication.
        **kwargs: Forwarded to :class:`~kgxport.loaders.neo4j.Neo4jExecutor`.
    """

    def __init__(self, uri: str = "bolt://localhost:7687", auth: Any = ("", ""),
                 **kwargs: Any) -> None:
        """Connect."""
        super().__init__(uri, auth, **kwargs)


def _expr(col: str, type_name: str) -> str:
    """Cypher expression converting a LOAD CSV text cell to the column's type.

    Args:
        col: Column name.
        type_name: Schema type.

    Returns:
        The expression (``NULLIF ''`` turns empty cells into null, which every branch keeps).
    """
    ref = "row." + quote_name(col)
    scalar, is_list = type_name.rstrip("[]"), type_name.endswith("[]")
    conv = {"int": "ToInteger({})", "float": "ToFloat({})", "bool": "({} = 'true')"}.get(
        scalar, "{}")
    if is_list:
        return (f"CASE WHEN {ref} IS NULL THEN null ELSE "
                f"[v IN split({ref}, '{LIST_DELIMITER}') | {conv.format('v')}] END")
    return conv.format(ref)


def _prop_map(cols: Sequence[str], plan: LoadPlan) -> str:
    """Cypher map literal of typed column expressions.

    Args:
        cols: Columns.
        plan: Load plan (types).

    Returns:
        The map text.
    """
    return "{" + ", ".join(f"{quote_name(c)}: {_expr(c, plan.schema.type_of(c))}"
                           for c in cols) + "}"


def _cell(value: Any) -> str:
    """CSV cell text for a typed value (lists ``|``-joined).

    Args:
        value: Typed value.

    Returns:
        Cell text.
    """
    if isinstance(value, list):
        return LIST_DELIMITER.join(scalar_text(v) for v in value)
    return scalar_text(value)


class _HandleCache:
    """Keep at most ``max_open`` CSV files open, reopening evicted ones in append mode."""

    def __init__(self, max_open: int) -> None:
        """Create an empty cache."""
        self.max_open = max(1, max_open)
        self._open: "OrderedDict[str, Tuple[IO[str], Any]]" = OrderedDict()

    def writer(self, path: str, header: Optional[Sequence[str]] = None) -> Any:
        """Return a csv writer for ``path`` (creating the file with ``header`` if given).

        Args:
            path: File path.
            header: Header row; when given the file is created (truncated) and written.

        Returns:
            A ``csv.writer``.
        """
        hit = self._open.get(path)
        if hit is not None and header is None:
            self._open.move_to_end(path)
            return hit[1]
        if len(self._open) >= self.max_open:
            _, (old_fh, _) = self._open.popitem(last=False)
            old_fh.close()
        fh = open(path, "w" if header is not None else "a", encoding="utf-8", newline="")
        w = csv.writer(fh)
        if header is not None:
            w.writerow(header)
        self._open[path] = (fh, w)
        return w

    def close_all(self) -> None:
        """Close every open file."""
        for fh, _ in self._open.values():
            fh.close()
        self._open.clear()


def write_memgraph_csv(graph: KgxGraph, plan: LoadPlan, out_dir: "str | Path",
                       chunk_rows: int = 1_000_000, max_open: int = 256) -> Dict[str, Any]:
    """Write LOAD CSV inputs: one node file per label set, edge files per type and chunk.

    Args:
        graph: The KGX graph.
        plan: The load plan.
        out_dir: Output directory.
        chunk_rows: Maximum rows per edge file (each file is one parallel unit of work).
        max_open: Maximum node files kept open at once (one file per label set).

    Returns:
        ``node_files`` (``[(path, extra_labels)]``), ``edge_files`` (``[(path, type)]``),
        counts and the column lists.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    node_cols = list(plan.node_columns)
    edge_cols = list(plan.edge_columns)
    node_paths: Dict[Tuple[str, ...], str] = {}
    handles = _HandleCache(max_open)
    n_nodes = 0
    try:
        for rec in graph.iter_nodes():
            extra = plan.extra_labels(rec)
            path = node_paths.get(extra)
            if path is None:
                path = node_paths[extra] = str(out / f"memgraph_nodes_{len(node_paths):04d}.csv")
                handles.writer(path, header=node_cols)
            handles.writer(path).writerow(
                [_cell(plan.schema.cast(c, rec.get(c))) for c in node_cols])
            n_nodes += 1
    finally:
        handles.close_all()

    edge_state: Dict[str, List[Any]] = {}  # type -> [fh, writer, rows, chunk, paths]
    edge_files: List[Tuple[str, str]] = []
    n_edges = n_filtered = 0
    try:
        for rec in graph.iter_edges():
            if not plan.keep_edge(rec):
                n_filtered += 1
                continue
            rel = plan.rel_type(rec)
            st = edge_state.get(rel)
            if st is None or st[2] >= chunk_rows:
                chunk = 0 if st is None else st[3] + 1
                if st is not None:
                    st[0].close()
                path = out / f"memgraph_edges_{sanitize_name(rel)}_{chunk:04d}.csv"
                fh = open(path, "w", encoding="utf-8", newline="")
                w = csv.writer(fh)
                w.writerow(edge_cols)
                st = edge_state[rel] = [fh, w, 0, chunk]
                edge_files.append((str(path), rel))
            st[1].writerow([_cell(plan.schema.cast(c, rec.get(c))) for c in edge_cols])
            st[2] += 1
            n_edges += 1
    finally:
        for st in edge_state.values():
            st[0].close()
    return {"node_files": [(p, extra) for extra, p in node_paths.items()],
            "edge_files": edge_files, "n_nodes": n_nodes, "n_edges": n_edges,
            "n_filtered": n_filtered, "node_columns": node_cols, "edge_columns": edge_cols}


def memgraph_statements(files: Dict[str, Any], plan: LoadPlan,
                        server_dir: Optional[str] = None, write: str = "create",
                        analytical: bool = True) -> Dict[str, List[str]]:
    """Cypher statements loading the CSVs written by :func:`write_memgraph_csv`.

    Args:
        files: Result of :func:`write_memgraph_csv`.
        plan: Load plan.
        server_dir: Directory of the CSVs as seen by the Memgraph server (default: the local
            paths, valid when Memgraph runs on the same filesystem).
        write: ``"create"`` (fresh database, fastest) or ``"merge"``.
        analytical: Switch to ``IN_MEMORY_ANALYTICAL`` during the load.

    Returns:
        ``{"pre": [...], "nodes": [...], "edges": [...], "post": [...]}``; the ``edges``
        statements are independent and may run in parallel.
    """
    def server_path(p: str) -> str:
        return str(PurePosixPath(server_dir) / Path(p).name) if server_dir else p

    base = plan.base_label
    node_cols = [c for c in files["node_columns"] if c != "id"]
    edge_cols = [c for c in files["edge_columns"] if c not in ("subject", "object")]
    pre = (["STORAGE MODE IN_MEMORY_ANALYTICAL"] if analytical else [])
    pre += MemgraphDialect().index_statements(base)
    nodes = []
    for path, extra in files["node_files"]:
        labels = labels_clause([base, *extra])
        head = (f"LOAD CSV FROM {_cypher_literal(server_path(path))} WITH HEADER NULLIF '' "
                "AS row ")
        if write == "create":
            nodes.append(head + f"CREATE (n{labels} {{id: row.id}}) "
                         f"SET n += {_prop_map(node_cols, plan)}")
        else:
            nodes.append(head + f"MERGE (n{labels_clause([base])} {{id: row.id}}) "
                         f"SET n += {_prop_map(node_cols, plan)}"
                         + (f" SET n{labels_clause(extra)}" if extra else ""))
    edges = []
    lbl = labels_clause([base])
    for path, rel in files["edge_files"]:
        head = (f"LOAD CSV FROM {_cypher_literal(server_path(path))} WITH HEADER NULLIF '' "
                f"AS row MATCH (s{lbl} {{id: row.subject}}) MATCH (o{lbl} {{id: row.object}}) ")
        verb = (f"CREATE (s)-[r:{quote_name(rel)}]->(o)" if write == "create"
                else f"MERGE (s)-[r:{quote_name(rel)} {{id: row.id}}]->(o)")
        edges.append(head + verb + f" SET r += {_prop_map(edge_cols, plan)}")
    post = (["STORAGE MODE IN_MEMORY_TRANSACTIONAL"] if analytical else [])
    return {"pre": pre, "nodes": nodes, "edges": edges, "post": post}


def load_memgraph(graph: KgxGraph, *, mode: str = "online", plan: Optional[LoadPlan] = None,
                  uri: str = "bolt://localhost:7687", auth: Any = ("", ""),
                  executor: Any = None, out_dir: Optional["str | Path"] = None,
                  server_dir: Optional[str] = None, workers: int = 4,
                  chunk_rows: int = 1_000_000, write: Optional[str] = None,
                  analytical: bool = True, **online_kwargs: Any) -> LoadReport:
    """Load a KGX graph into Memgraph.

    Args:
        graph: The KGX graph.
        mode: ``"online"``, ``"bulk"`` (write CSVs and execute LOAD CSV) or ``"script"``.
        plan: Load plan (default: :meth:`LoadPlan.from_graph`).
        uri: Bolt URI.
        auth: ``(user, password)``.
        executor: Pre-built executor (overrides ``uri``/``auth``); each parallel edge file
            reuses it (the driver is thread-safe).
        out_dir: Directory for the CSVs (bulk/script).
        server_dir: The CSV directory as seen by the server (bulk).
        workers: Parallel threads (online batches, or bulk edge files).
        chunk_rows: Rows per edge CSV in bulk mode.
        write: ``"create"`` or ``"merge"`` (default: ``create`` for bulk, ``merge`` online).
        analytical: Use ``IN_MEMORY_ANALYTICAL`` during bulk loads.
        **online_kwargs: Forwarded to :func:`~kgxport.loaders.cypher.load_online`.

    Returns:
        The load report.
    """
    plan = plan or LoadPlan.from_graph(graph)
    own = executor is None and mode != "script"
    if mode == "online":
        executor = executor or MemgraphExecutor(uri, auth)
        try:
            return load_online(graph, executor, plan, dialect=MemgraphDialect(),
                               backend="memgraph", workers=workers, write=write or "merge",
                               **online_kwargs)
        finally:
            if own:
                executor.close()
    if mode not in ("bulk", "script"):
        raise ValueError("mode must be 'online', 'bulk' or 'script'")
    if out_dir is None:
        raise ValueError("bulk/script mode needs out_dir")
    t0 = time.perf_counter()
    files = write_memgraph_csv(graph, plan, out_dir, chunk_rows)
    stmts = memgraph_statements(files, plan, server_dir, write or "create", analytical)
    report = LoadReport(backend="memgraph", mode=mode, nodes=files["n_nodes"],
                        edges=files["n_edges"], filtered_edges=files["n_filtered"],
                        files={"node_files": [p for p, _ in files["node_files"]],
                               "edge_files": [p for p, _ in files["edge_files"]]},
                        cypher=stmts["pre"] + stmts["nodes"] + stmts["edges"] + stmts["post"])
    if mode == "bulk":
        executor = executor or MemgraphExecutor(uri, auth)
        try:
            for s in stmts["pre"]:
                try:
                    executor.run(s, autocommit=True)
                except Exception as exc:  # noqa: BLE001 - index may already exist
                    if not MemgraphDialect().is_benign_index_error(exc):
                        raise
            try:
                for s in stmts["nodes"]:
                    executor.run(s, autocommit=True)
                pool = _Pool(workers)
                try:
                    for s in stmts["edges"]:
                        pool.submit(lambda q=s: run_with_retry(
                            lambda: executor.run(q, autocommit=True)))
                    pool.drain()
                finally:
                    pool.close()
            finally:
                # Always leave analytical mode, even if a LOAD CSV failed: analytical mode has
                # no transactional guarantees.
                for s in stmts["post"]:
                    executor.run(s, autocommit=True)
            if graph.metadata:
                executor.run(MemgraphDialect().meta_statement(),
                             {"id": "kgxport:graph", "props": flatten_metadata(graph.metadata)})
        finally:
            if own:
                executor.close()
    report.seconds = time.perf_counter() - t0
    return report
