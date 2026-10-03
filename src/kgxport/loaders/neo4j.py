"""Neo4j loading: offline ``neo4j-admin`` bulk import, online ``UNWIND`` batches, LOAD CSV.

Modes:

``bulk``
    Writes neo4j-admin *typed-header* CSVs (every KGX column becomes a typed property; the
    categories become labels and the predicate the relationship type) and runs, or returns,
    ``neo4j-admin database import full``. Fastest by far; creates a **new** database offline
    (stop the DBMS first). Scales to hundreds of millions of edges.
``script``
    Same files and command as ``bulk``, but nothing is executed.
``online``
    Batched ``UNWIND`` + ``MERGE`` through the official driver into a running database
    (idempotent; no APOC needed). See :mod:`kgxport.loaders.cypher`.

:func:`neo4j_load_csv_script` additionally writes RFC 4180 CSVs plus a no-downtime ``LOAD CSV``
script for a running database (no APOC needed).
"""

from __future__ import annotations

import csv
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..kgx.encode import LIST_DELIMITER, scalar_text
from ..kgx.graph import KgxGraph
from ..kgx.encode import local_name
from .base import (DEFAULT_BASE_LABEL, LoadPlan, LoadReport, flatten_metadata, quote_name,
                   sanitize_name)
from .cypher import CypherDialect, load_online

_ADMIN_TYPES = {"str": "string", "int": "long", "float": "double", "bool": "boolean"}


class Neo4jDialect(CypherDialect):
    """Neo4j 5 statements (uniqueness constraint instead of a plain index)."""

    name = "neo4j"

    def index_statements(self, base_label: str) -> List[str]:
        """Create the id uniqueness constraint (it also builds the backing index).

        Args:
            base_label: Base node label.

        Returns:
            Statements.
        """
        return [f"CREATE CONSTRAINT kgxport_node_id IF NOT EXISTS FOR (n:{quote_name(base_label)})"
                " REQUIRE n.id IS UNIQUE"]


class Neo4jExecutor:
    """:class:`~kgxport.loaders.base.CypherExecutor` backed by the official ``neo4j`` driver.

    Args:
        uri: Bolt/Neo4j URI (``neo4j://localhost:7687``).
        auth: ``(user, password)`` tuple or a driver auth object.
        database: Target database (``None`` = the user's home database).
        driver: An existing driver to reuse (not closed by :meth:`close`).
        **driver_kwargs: Extra ``GraphDatabase.driver`` options.
    """

    def __init__(self, uri: str = "neo4j://localhost:7687", auth: Any = None,
                 database: Optional[str] = None, driver: Any = None,
                 **driver_kwargs: Any) -> None:
        """Connect (lazily importing the driver)."""
        self._own = driver is None
        if driver is None:
            try:
                from neo4j import GraphDatabase  # type: ignore
            except ImportError as exc:  # pragma: no cover - optional dependency
                raise ImportError("the Neo4j/Memgraph loaders need the driver: "
                                  "pip install 'kgxport[neo4j]'") from exc
            driver = GraphDatabase.driver(uri, auth=auth, **driver_kwargs)
        self.driver = driver
        self.database = database

    def run(self, query: str, params: Optional[Mapping[str, Any]] = None,
            autocommit: bool = False) -> List[Dict[str, Any]]:
        """Run a query.

        Managed transactions (``execute_query``) are used by default, which the driver
        retries on transient errors; ``autocommit=True`` uses an implicit transaction (needed
        for schema/admin statements and ``CALL { } IN TRANSACTIONS``).

        Args:
            query: Cypher.
            params: Parameters.
            autocommit: Use an auto-commit transaction.

        Returns:
            Rows as dicts.
        """
        params = dict(params or {})
        if autocommit:
            kwargs = {"database": self.database} if self.database else {}
            with self.driver.session(**kwargs) as session:
                return [r.data() for r in session.run(query, params)]
        kwargs = {"database_": self.database} if self.database else {}
        records, _summary, _keys = self.driver.execute_query(query, params, **kwargs)
        return [r.data() for r in records]

    def close(self) -> None:
        """Close the driver if this executor created it."""
        if self._own:
            self.driver.close()


# ---------------------------------------------------------------------- admin import
def _admin_header(column: str, type_name: str) -> str:
    """neo4j-admin typed header token for a property column.

    Args:
        column: Column name.
        type_name: Schema type (``float``, ``str[]``...).

    Returns:
        e.g. ``score:double`` or ``category:string[]``.
    """
    is_list = type_name.endswith("[]")
    scalar = _ADMIN_TYPES.get(type_name.rstrip("[]"), "string")
    if scalar == "string" and not is_list:
        return column
    return f"{column}:{scalar}{'[]' if is_list else ''}"


def _csv_value(value: Any, delimiter: str) -> str:
    """Encode a typed value as a neo4j-admin / LOAD CSV cell.

    Args:
        value: Typed value (list, bool, number, str or None).
        delimiter: Array delimiter.

    Returns:
        The cell text.
    """
    if isinstance(value, list):
        return delimiter.join(scalar_text(v) for v in value)
    return scalar_text(value)


def write_admin_csv(graph: KgxGraph, plan: LoadPlan, out_dir: "str | Path",
                    array_delimiter: str = LIST_DELIMITER) -> Dict[str, Any]:
    """Convert a KGX graph to neo4j-admin import CSVs (streaming, constant memory).

    Args:
        graph: The KGX graph.
        plan: The load plan (types, labels, relationship types, ``only_valid``).
        out_dir: Output directory (created if needed).
        array_delimiter: Array delimiter (pass the same to the import command).

    Returns:
        ``nodes_csv``, ``edges_csv``, ``n_nodes``, ``n_edges``, ``n_filtered`` and the headers.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    nodes_csv, edges_csv = out / "neo4j_nodes.csv", out / "neo4j_edges.csv"
    schema = plan.schema

    node_props = [c for c in plan.node_columns if c != "id"]
    node_header = ["id:ID"] + [_admin_header(c, schema.type_of(c)) for c in node_props] + [
        ":LABEL"]
    n_nodes = 0
    with open(nodes_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(node_header)
        for rec in graph.iter_nodes():
            row = [scalar_text(rec.get("id"))]
            row += [_csv_value(schema.cast(c, rec.get(c)), array_delimiter) for c in node_props]
            row.append(array_delimiter.join(plan.node_labels(rec)))
            w.writerow(row)
            n_nodes += 1

    edge_props = [c for c in plan.edge_columns if c not in ("subject", "object")]
    edge_header = [":START_ID", ":END_ID", ":TYPE"] + [
        _admin_header(c, schema.type_of(c)) for c in edge_props]
    n_edges = n_filtered = 0
    with open(edges_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(edge_header)
        for rec in graph.iter_edges():
            if not plan.keep_edge(rec):
                n_filtered += 1
                continue
            row = [scalar_text(rec.get("subject")), scalar_text(rec.get("object")),
                   plan.rel_type(rec)]
            row += [_csv_value(schema.cast(c, rec.get(c)), array_delimiter) for c in edge_props]
            w.writerow(row)
            n_edges += 1
    return {"nodes_csv": str(nodes_csv), "edges_csv": str(edges_csv), "n_nodes": n_nodes,
            "n_edges": n_edges, "n_filtered": n_filtered, "node_header": node_header,
            "edge_header": edge_header}


def admin_import_command(nodes_csv: str, edges_csv: str, database: str = "neo4j",
                         array_delimiter: str = LIST_DELIMITER,
                         neo4j_admin: str = "neo4j-admin",
                         extra_args: Sequence[str] = ()) -> List[str]:
    """Build the offline ``neo4j-admin database import full`` command (Neo4j 5).

    Args:
        nodes_csv: Nodes CSV path.
        edges_csv: Relationships CSV path.
        database: Target database name.
        array_delimiter: Array delimiter used in the CSVs.
        neo4j_admin: ``neo4j-admin`` executable.
        extra_args: Additional flags (e.g. ``["--threads=16"]``).

    Returns:
        The argv list.
    """
    return [neo4j_admin, "database", "import", "full", "--overwrite-destination=true",
            "--skip-bad-relationships=true", "--skip-duplicate-nodes=true",
            f"--array-delimiter={array_delimiter}", f"--nodes={nodes_csv}",
            f"--relationships={edges_csv}", *extra_args, database]


def post_import_statements(base_label: str = DEFAULT_BASE_LABEL) -> List[str]:
    """Cypher to run once after an admin import (id uniqueness constraint).

    Args:
        base_label: Base node label.

    Returns:
        Statements.
    """
    return Neo4jDialect().index_statements(base_label)


def neo4j_load_csv_script(graph: KgxGraph, plan: LoadPlan, out_dir: "str | Path",
                          batch_rows: int = 10_000,
                          nodes_filename: str = "neo4j_load_nodes.csv",
                          edges_filename: str = "neo4j_load_edges.csv") -> str:
    """Write LOAD CSV inputs and return a script loading them into a running Neo4j.

    No downtime and no APOC: labels and relationship types are literal, one statement per
    distinct category / predicate. KGX TSV cannot be read by ``LOAD CSV`` directly (Neo4j
    always treats ``"`` as a quote character, and evidence quotes often start with one), so
    the graph is re-written as RFC 4180 CSV (lists ``|``-joined) in ``out_dir``. Copy the two
    files into Neo4j's ``import/`` directory and run the script with ``cypher-shell -f``.

    Args:
        graph: The KGX graph.
        plan: The load plan (types, labels, ``only_valid``).
        out_dir: Where the two CSV files are written.
        batch_rows: Rows per transaction.
        nodes_filename: Nodes CSV file name (as referenced under ``import/``).
        edges_filename: Edges CSV file name.

    Returns:
        The script.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    node_cols = list(plan.node_columns)
    edge_cols = list(plan.edge_columns)
    categories: Dict[str, str] = {}
    with open(out / nodes_filename, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(node_cols)
        for rec in graph.iter_nodes():
            for c in plan.schema.cast("category", rec.get("category")) or []:
                categories.setdefault(c, sanitize_name(local_name(c)))
            w.writerow([_csv_value(plan.schema.cast(c, rec.get(c)), LIST_DELIMITER)
                        for c in node_cols])
    predicates: Dict[str, str] = {}
    with open(out / edges_filename, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(edge_cols)
        for rec in graph.iter_edges():
            if not plan.keep_edge(rec):
                continue
            predicates.setdefault(str(rec.get("predicate")), plan.rel_type(rec))
            w.writerow([_csv_value(plan.schema.cast(c, rec.get(c)), LIST_DELIMITER)
                        for c in edge_cols])

    def expr(col: str) -> str:
        ref = "row." + quote_name(col)
        t = plan.schema.type_of(col)
        scalar, is_list = t.rstrip("[]"), t.endswith("[]")
        conv = {"int": "toInteger({})", "float": "toFloat({})",
                "bool": "(toLower({}) = 'true')"}.get(scalar, "{}")
        if is_list:
            return f"[v IN split({ref}, '{LIST_DELIMITER}') | {conv.format('v')}]"
        return conv.format(ref)

    def prop_map(cols: Sequence[str]) -> str:
        return "{" + ", ".join(f"{quote_name(c)}: {expr(c)}" for c in cols) + "}"

    base = quote_name(plan.base_label)
    node_props = [c for c in node_cols if c != "id"]
    edge_props = [c for c in edge_cols if c not in ("subject", "object")]
    src_n = f"LOAD CSV WITH HEADERS FROM 'file:///{nodes_filename}' AS row"
    src_e = f"LOAD CSV WITH HEADERS FROM 'file:///{edges_filename}' AS row"
    parts = ["// Generated by kgxport. Copy the CSV files into Neo4j's import/ directory, then:"
             "\n// cypher-shell -f <this file>"]
    parts += [s + ";" for s in post_import_statements(plan.base_label)]
    parts.append(
        f"{src_n}\nCALL {{ WITH row\n  MERGE (n:{base} {{id: row.id}})\n"
        f"  SET n += {prop_map(node_props)}\n}} IN TRANSACTIONS OF {batch_rows} ROWS;")
    if plan.category_labels:
        for curie, label in sorted(categories.items()):
            if label == plan.base_label:
                continue
            parts.append(
                f"MATCH (n:{base}) WHERE {_cypher_literal(curie)} IN n.category\n"
                f"CALL {{ WITH n SET n:{quote_name(label)} }} IN TRANSACTIONS OF "
                f"{batch_rows} ROWS;")
    for pred, rel in sorted(predicates.items()):
        parts.append(
            f"{src_e}\nWITH row WHERE row.predicate = {_cypher_literal(pred)}\nCALL {{ WITH row\n"
            f"  MATCH (s:{base} {{id: row.subject}})\n  MATCH (o:{base} {{id: row.object}})\n"
            f"  MERGE (s)-[r:{quote_name(rel)} {{id: row.id}}]->(o)\n"
            f"  SET r += {prop_map(edge_props)}\n}} IN TRANSACTIONS OF {batch_rows} ROWS;")
    if graph.metadata:
        props = flatten_metadata(graph.metadata)
        parts.append("MERGE (m:`KgxGraphMeta` {id: 'kgxport:graph'}) SET m += {"
                     + ", ".join(f"{quote_name(k)}: {_cypher_literal(v)}"
                                 for k, v in props.items()) + "};")
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------------- entry point
def load_neo4j(graph: KgxGraph, *, mode: str = "online", plan: Optional[LoadPlan] = None,
               uri: str = "neo4j://localhost:7687", auth: Any = None,
               database: Optional[str] = None, executor: Any = None,
               out_dir: Optional["str | Path"] = None, run: bool = False,
               neo4j_admin: str = "neo4j-admin", array_delimiter: str = LIST_DELIMITER,
               admin_args: Sequence[str] = (), **online_kwargs: Any) -> LoadReport:
    """Load a KGX graph into Neo4j.

    Args:
        graph: The KGX graph.
        mode: ``"online"``, ``"bulk"`` (write CSVs and run neo4j-admin when ``run=True``) or
            ``"script"`` (write CSVs and return the command, never execute).
        plan: Load plan (default: :meth:`LoadPlan.from_graph`).
        uri: Bolt URI (online).
        auth: ``(user, password)`` (online).
        database: Database name (online: ``None`` = home db; bulk: default ``"neo4j"``).
        executor: Pre-built executor (online; overrides ``uri``/``auth``).
        out_dir: Directory for the CSVs (bulk/script).
        run: Execute neo4j-admin (bulk mode only; the database must be offline).
        neo4j_admin: ``neo4j-admin`` executable.
        array_delimiter: Array delimiter for the CSVs.
        admin_args: Extra neo4j-admin flags.
        **online_kwargs: Forwarded to :func:`~kgxport.loaders.cypher.load_online`
            (``batch_size``, ``workers``, ``write``...).

    Returns:
        The load report.
    """
    plan = plan or LoadPlan.from_graph(graph)
    if mode == "online":
        own = executor is None
        executor = executor or Neo4jExecutor(uri, auth, database)
        try:
            return load_online(graph, executor, plan, dialect=Neo4jDialect(), backend="neo4j",
                               **online_kwargs)
        finally:
            if own:
                executor.close()
    if mode not in ("bulk", "script"):
        raise ValueError("mode must be 'online', 'bulk' or 'script'")
    if out_dir is None:
        raise ValueError("bulk/script mode needs out_dir")
    t0 = time.perf_counter()
    res = write_admin_csv(graph, plan, out_dir, array_delimiter)
    cmd = admin_import_command(res["nodes_csv"], res["edges_csv"], database or "neo4j",
                               array_delimiter, neo4j_admin, admin_args)
    report = LoadReport(backend="neo4j", mode=mode, nodes=res["n_nodes"], edges=res["n_edges"],
                        filtered_edges=res["n_filtered"],
                        files={"nodes_csv": res["nodes_csv"], "edges_csv": res["edges_csv"]},
                        commands=[cmd], cypher=post_import_statements(plan.base_label))
    if graph.metadata:
        props = flatten_metadata(graph.metadata)
        report.cypher.append(
            "MERGE (m:`KgxGraphMeta` {id: 'kgxport:graph'}) SET m += "
            + "{" + ", ".join(f"{quote_name(k)}: {_cypher_literal(v)}"
                              for k, v in props.items()) + "}")
    if mode == "bulk" and run:
        report.returncode = subprocess.run(cmd, check=False).returncode
    report.seconds = time.perf_counter() - t0
    return report


def _cypher_literal(value: Any) -> str:
    """Render a scalar as a Cypher literal.

    Args:
        value: str, int, float or bool.

    Returns:
        The literal text.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"
