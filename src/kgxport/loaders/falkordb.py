"""FalkorDB loading: ``falkordb-bulk-insert`` CSVs, or online ``UNWIND`` batches.

Modes:

``bulk``
    Writes schema-enforced CSVs for the ``falkordb-bulk-insert`` tool (from the
    ``falkordb-bulk-loader`` package, extra ``falkordb``): one node file (all nodes carry the
    base label; ids are the ``NamedThing`` id space) and one relationship file per type. The
    tool builds a **new** graph key in a single pass. Category labels are then added with
    batched ``SET n:Label`` statements (the bulk tool assigns one label per file), followed by
    the ``id`` index and the metadata node.
``script``
    Writes the same CSVs and returns the command and Cypher without executing anything.
``online``
    Batched ``UNWIND`` statements through the ``falkordb`` client into an existing graph.

The bulk-loader command line is built from the tool's documented options
(``--enforce-schema``, ``--id-type``, ``--skip-invalid-nodes``, ``--skip-invalid-edges``,
``--nodes-with-label``, ``--relations-with-type``, ``--server-url``); pass ``extra_args`` /
``bulk_insert`` to adapt to other versions.
"""

from __future__ import annotations

import csv
import json
import subprocess
import time
from pathlib import Path
from typing import IO, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..kgx.encode import scalar_text
from ..kgx.graph import KgxGraph
from .base import LoadPlan, LoadReport, flatten_metadata, labels_clause, quote_name, sanitize_name
from .cypher import CypherDialect, _batched, load_online

_FALKOR_TYPES = {"str": "STRING", "int": "INT", "float": "DOUBLE", "bool": "BOOLEAN"}


class FalkorDBDialect(CypherDialect):
    """FalkorDB statement variants."""

    name = "falkordb"

    def index_statements(self, base_label: str) -> List[str]:
        """Range index on the node id (errors if it exists; treated as benign).

        Args:
            base_label: Base node label.

        Returns:
            Statements.
        """
        return [f"CREATE INDEX FOR (n:{quote_name(base_label)}) ON (n.id)"]


class FalkorDBExecutor:
    """:class:`~kgxport.loaders.base.CypherExecutor` for FalkorDB (``falkordb`` client).

    Args:
        graph_name: Graph key to load into.
        url: ``redis://[:password@]host:port`` URL (used when ``host`` is not given).
        host: Server host.
        port: Server port.
        password: Optional password.
        db: An existing ``FalkorDB`` client to reuse.
    """

    def __init__(self, graph_name: str = "kgxport", url: str = "redis://localhost:6379",
                 host: Optional[str] = None, port: int = 6379,
                 password: Optional[str] = None, db: Any = None) -> None:
        """Connect (lazily importing the client)."""
        if db is None:
            try:
                from falkordb import FalkorDB  # type: ignore
            except ImportError as exc:  # pragma: no cover - optional dependency
                raise ImportError("the FalkorDB loader needs the client: "
                                  "pip install 'kgxport[falkordb]'") from exc
            db = (FalkorDB(host=host, port=port, password=password) if host
                  else FalkorDB.from_url(url))
        self.db = db
        self.graph = db.select_graph(graph_name)

    def run(self, query: str, params: Optional[Mapping[str, Any]] = None,
            autocommit: bool = False) -> List[Dict[str, Any]]:
        """Run a query (FalkorDB executes each query atomically).

        Args:
            query: Cypher.
            params: Parameters.
            autocommit: Ignored (kept for interface compatibility).

        Returns:
            Rows as dicts keyed by column name.
        """
        res = self.graph.query(query, dict(params or {}))
        header = getattr(res, "header", None) or []
        names = [h[1] if isinstance(h, (list, tuple)) and len(h) > 1 else str(h)
                 for h in header]
        rows = getattr(res, "result_set", None) or []
        return [dict(zip(names, r)) for r in rows]

    def close(self) -> None:
        """Close the underlying connection when the client supports it."""
        conn = getattr(self.db, "connection", None)
        close = getattr(conn, "close", None)
        if callable(close):
            close()


def _header(column: str, type_name: str) -> str:
    """Schema-enforced bulk-loader header token.

    Args:
        column: Column name.
        type_name: Schema type.

    Returns:
        e.g. ``score:DOUBLE``, ``category:ARRAY``.
    """
    if type_name.endswith("[]"):
        return f"{column}:ARRAY"
    return f"{column}:{_FALKOR_TYPES.get(type_name, 'STRING')}"


def _cell(value: Any) -> str:
    """Bulk-loader cell: arrays as Python-literal lists, scalar booleans lowercase.

    Args:
        value: Typed value.

    Returns:
        The cell text.
    """
    if isinstance(value, list):
        if not value:
            return ""
        # The bulk loader parses arrays as Python literals: True/False, quoted strings.
        return "[" + ", ".join(repr(v) if isinstance(v, (bool, int, float))
                               else json.dumps(v, ensure_ascii=False) for v in value) + "]"
    return scalar_text(value)


def write_falkordb_csv(graph: KgxGraph, plan: LoadPlan, out_dir: "str | Path"
                       ) -> Dict[str, Any]:
    """Write schema-enforced CSVs for ``falkordb-bulk-insert``.

    Args:
        graph: The KGX graph.
        plan: The load plan.
        out_dir: Output directory.

    Returns:
        ``nodes_csv``, ``edge_files`` (``[(path, type)]``), ``label_sets``
        (``{labels: [ids]}`` is *not* kept in memory; see ``labels_csv``), counts.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base = plan.base_label
    node_props = [c for c in plan.node_columns if c != "id"]
    nodes_csv = out / "falkordb_nodes.csv"
    labels_csv = out / "falkordb_node_labels.csv"
    n_nodes = 0
    with open(nodes_csv, "w", encoding="utf-8", newline="") as fh, \
            open(labels_csv, "w", encoding="utf-8", newline="") as lh:
        w, lw = csv.writer(fh), csv.writer(lh)
        w.writerow([f"id:ID({base})"] + [_header(c, plan.schema.type_of(c)) for c in node_props])
        lw.writerow(["id", "labels"])
        for rec in graph.iter_nodes():
            w.writerow([scalar_text(rec.get("id"))]
                       + [_cell(plan.schema.cast(c, rec.get(c))) for c in node_props])
            extra = plan.extra_labels(rec)
            if extra:
                lw.writerow([scalar_text(rec.get("id")), ":".join(extra)])
            n_nodes += 1

    edge_props = [c for c in plan.edge_columns if c not in ("subject", "object")]
    edge_header = [f":START_ID({base})", f":END_ID({base})"] + [
        _header(c, plan.schema.type_of(c)) for c in edge_props]
    handles: Dict[str, Tuple[IO[str], Any, str]] = {}
    n_edges = n_filtered = 0
    try:
        for rec in graph.iter_edges():
            if not plan.keep_edge(rec):
                n_filtered += 1
                continue
            rel = plan.rel_type(rec)
            if rel not in handles:
                path = out / f"falkordb_edges_{sanitize_name(rel)}.csv"
                fh = open(path, "w", encoding="utf-8", newline="")
                ew = csv.writer(fh)
                ew.writerow(edge_header)
                handles[rel] = (fh, ew, str(path))
            handles[rel][1].writerow(
                [scalar_text(rec.get("subject")), scalar_text(rec.get("object"))]
                + [_cell(plan.schema.cast(c, rec.get(c))) for c in edge_props])
            n_edges += 1
    finally:
        for fh, _, _ in handles.values():
            fh.close()
    return {"nodes_csv": str(nodes_csv), "labels_csv": str(labels_csv),
            "edge_files": [(p, rel) for rel, (_, _, p) in handles.items()],
            "n_nodes": n_nodes, "n_edges": n_edges, "n_filtered": n_filtered}


def bulk_insert_command(graph_name: str, files: Dict[str, Any], plan: LoadPlan,
                        url: str = "redis://localhost:6379",
                        bulk_insert: str = "falkordb-bulk-insert",
                        extra_args: Sequence[str] = ()) -> List[str]:
    """Build the ``falkordb-bulk-insert`` command for the written CSVs.

    Args:
        graph_name: Graph key to create (must not exist).
        files: Result of :func:`write_falkordb_csv`.
        plan: Load plan (base label).
        url: Server URL.
        bulk_insert: Executable name.
        extra_args: Additional flags.

    Returns:
        The argv list.
    """
    # --skip-invalid-edges: soft validation keeps dangling edges (missing_subject/object) in
    # the KGX file; like neo4j-admin's --skip-bad-relationships they are skipped, not fatal.
    cmd = [bulk_insert, graph_name, "--server-url", url, "--enforce-schema",
           "--id-type", "STRING", "--skip-invalid-nodes", "--skip-invalid-edges",
           "--nodes-with-label", plan.base_label, files["nodes_csv"]]
    for path, rel in files["edge_files"]:
        cmd += ["--relations-with-type", rel, path]
    return cmd + list(extra_args)


def apply_category_labels(executor: Any, labels_csv: str, plan: LoadPlan,
                          batch_size: int = 10_000) -> int:
    """Add category labels after a bulk insert, batched per label set.

    Args:
        executor: FalkorDB executor.
        labels_csv: The ``id,labels`` file written by :func:`write_falkordb_csv`.
        plan: Load plan (base label).
        batch_size: Ids per statement.

    Returns:
        Nodes relabelled.
    """
    base = labels_clause([plan.base_label])
    total = 0
    with open(labels_csv, encoding="utf-8", newline="") as fh:
        rows = csv.reader(fh)
        next(rows, None)
        for batch in _batched(rows, batch_size):
            groups: Dict[str, List[str]] = {}
            for node_id, labels in batch:
                groups.setdefault(labels, []).append(node_id)
            for labels, ids in groups.items():
                stmt = (f"UNWIND $ids AS id MATCH (n{base} {{id: id}}) "
                        f"SET n{labels_clause(labels.split(':'))} RETURN count(n) AS c")
                res = executor.run(stmt, {"ids": ids})
                total += int(res[0]["c"]) if res else 0
    return total


def load_falkordb(graph: KgxGraph, *, mode: str = "online", plan: Optional[LoadPlan] = None,
                  graph_name: str = "kgxport", url: str = "redis://localhost:6379",
                  host: Optional[str] = None, port: int = 6379,
                  password: Optional[str] = None, executor: Any = None,
                  out_dir: Optional["str | Path"] = None, run: bool = True,
                  bulk_insert: str = "falkordb-bulk-insert", extra_args: Sequence[str] = (),
                  **online_kwargs: Any) -> LoadReport:
    """Load a KGX graph into FalkorDB.

    Args:
        graph: The KGX graph.
        mode: ``"online"``, ``"bulk"`` or ``"script"``.
        plan: Load plan (default: :meth:`LoadPlan.from_graph`).
        graph_name: Graph key.
        url: Server URL (bulk tool, and the client when ``host`` is not given).
        host: Server host for the client.
        port: Server port for the client.
        password: Server password for the client.
        executor: Pre-built executor.
        out_dir: Directory for the CSVs (bulk/script).
        run: In bulk mode, execute the bulk tool and the post-import statements.
        bulk_insert: Bulk tool executable.
        extra_args: Extra bulk tool flags.
        **online_kwargs: Forwarded to :func:`~kgxport.loaders.cypher.load_online`.

    Returns:
        The load report.
    """
    plan = plan or LoadPlan.from_graph(graph)

    def connect() -> Any:
        return executor or FalkorDBExecutor(graph_name, url, host, port, password)

    if mode == "online":
        ex = connect()
        try:
            return load_online(graph, ex, plan, dialect=FalkorDBDialect(), backend="falkordb",
                               **online_kwargs)
        finally:
            if executor is None:
                ex.close()
    if mode not in ("bulk", "script"):
        raise ValueError("mode must be 'online', 'bulk' or 'script'")
    if out_dir is None:
        raise ValueError("bulk/script mode needs out_dir")
    t0 = time.perf_counter()
    files = write_falkordb_csv(graph, plan, out_dir)
    cmd = bulk_insert_command(graph_name, files, plan, url, bulk_insert, extra_args)
    dialect = FalkorDBDialect()
    report = LoadReport(backend="falkordb", mode=mode, nodes=files["n_nodes"],
                        edges=files["n_edges"], filtered_edges=files["n_filtered"],
                        files={"nodes_csv": files["nodes_csv"], "labels_csv": files["labels_csv"],
                               "edge_files": [p for p, _ in files["edge_files"]]},
                        commands=[cmd], cypher=dialect.index_statements(plan.base_label))
    if mode == "bulk" and run:
        report.returncode = subprocess.run(cmd, check=False).returncode
        if report.returncode == 0:
            ex = connect()
            try:
                for stmt in dialect.index_statements(plan.base_label):
                    try:
                        ex.run(stmt)
                    except Exception as exc:  # noqa: BLE001
                        if not dialect.is_benign_index_error(exc):
                            raise
                if plan.category_labels:
                    apply_category_labels(ex, files["labels_csv"], plan)
                if graph.metadata:
                    ex.run(dialect.meta_statement(), {"id": "kgxport:graph",
                                                      "props": flatten_metadata(graph.metadata)})
            finally:
                if executor is None:
                    ex.close()
    report.seconds = time.perf_counter() - t0
    return report
