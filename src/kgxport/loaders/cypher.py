"""Online (running-database) loading over Cypher, shared by Neo4j, Memgraph and FalkorDB.

Rows are sent in ``UNWIND $rows`` batches. Because labels and relationship types cannot be
query parameters in portable Cypher, each batch is grouped by label set (nodes) or
relationship type (edges) and the label/type is written literally (back-quoted) into the
statement — so no APOC or other plugin is needed on any backend.

Batches can be sent from several threads (``workers``); the driver releases the GIL while
waiting on the network, and transient lock conflicts are retried with back-off. In-flight
batches are bounded, so memory stays flat for any graph size.
"""

from __future__ import annotations

import time
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..kgx.graph import KgxGraph
from .base import (META_LABEL, CypherExecutor, LoadPlan, LoadReport, flatten_metadata,
                   labels_clause, quote_name, run_with_retry)


class CypherDialect:
    """Statement templates; subclasses override backend-specific statements.

    Attributes:
        name: Backend name.
        supports_if_not_exists: Whether ``CREATE INDEX ... IF NOT EXISTS`` is valid.
    """

    name = "cypher"

    def index_statements(self, base_label: str) -> List[str]:
        """Statements creating the node-id index/constraint (idempotent where possible).

        Args:
            base_label: The base node label.

        Returns:
            Cypher statements.
        """
        return [f"CREATE INDEX FOR (n:{quote_name(base_label)}) ON (n.id)"]

    def node_statement(self, base_label: str, extra_labels: Sequence[str], write: str) -> str:
        """``UNWIND`` statement writing one label-set group of nodes.

        Args:
            base_label: Base label (the MERGE key label).
            extra_labels: Additional labels.
            write: ``"merge"`` (idempotent) or ``"create"`` (empty database, faster).

        Returns:
            The statement (parameter ``$rows``: ``[{id, props}]``; returns ``c``).
        """
        if write == "create":
            return (f"UNWIND $rows AS row CREATE (n{labels_clause([base_label, *extra_labels])}"
                    f" {{id: row.id}}) SET n += row.props RETURN count(n) AS c")
        tail = f" SET n{labels_clause(extra_labels)}" if extra_labels else ""
        return (f"UNWIND $rows AS row MERGE (n{labels_clause([base_label])} {{id: row.id}}) "
                f"SET n += row.props{tail} RETURN count(n) AS c")

    def edge_statement(self, base_label: str, rel_type: str, write: str) -> str:
        """``UNWIND`` statement writing one relationship-type group of edges.

        Args:
            base_label: Base node label (endpoints are matched on it + ``id``).
            rel_type: Relationship type.
            write: ``"merge"`` (idempotent on edge ``id``) or ``"create"``.

        Returns:
            The statement (parameter ``$rows``: ``[{subject, object, id, props}]``).
        """
        lbl = labels_clause([base_label])
        head = (f"UNWIND $rows AS row MATCH (s{lbl} {{id: row.subject}}) "
                f"MATCH (o{lbl} {{id: row.object}}) ")
        rel = quote_name(rel_type)
        if write == "create":
            return head + f"CREATE (s)-[r:{rel}]->(o) SET r += row.props RETURN count(r) AS c"
        return (head + f"MERGE (s)-[r:{rel} {{id: row.id}}]->(o) SET r += row.props "
                "RETURN count(r) AS c")

    def meta_statement(self) -> str:
        """Statement upserting the graph-metadata node (params ``$id``, ``$props``).

        Returns:
            The statement.
        """
        return (f"MERGE (m:{quote_name(META_LABEL)} {{id: $id}}) SET m += $props "
                "RETURN count(m) AS c")

    def is_benign_index_error(self, exc: BaseException) -> bool:
        """Whether an index-creation error just means "already exists".

        Args:
            exc: The error.

        Returns:
            True if it can be ignored.
        """
        text = str(exc).lower()
        return "already" in text or "exists" in text or "equivalent" in text


def _count(rows: List[Dict[str, Any]]) -> int:
    """Extract ``c`` from a ``RETURN count(...) AS c`` result.

    Args:
        rows: Result rows.

    Returns:
        The count (0 when absent).
    """
    if not rows:
        return 0
    first = rows[0]
    if isinstance(first, Mapping):
        return int(first.get("c", 0) or 0)
    return int(first[0] or 0)  # pragma: no cover - positional fallback


class _Pool:
    """Bounded thread pool: at most ``2 * workers`` batches in flight."""

    def __init__(self, workers: int) -> None:
        """Create the pool (``workers <= 1`` runs inline)."""
        self.workers = max(1, int(workers))
        self._ex = ThreadPoolExecutor(self.workers) if self.workers > 1 else None
        self._pending: Set[Future] = set()
        self.results: List[Any] = []

    def submit(self, fn: Callable[[], Any]) -> None:
        """Run ``fn`` (inline or in a worker thread).

        Args:
            fn: Zero-argument callable.
        """
        if self._ex is None:
            self.results.append(fn())
            return
        while len(self._pending) >= 2 * self.workers:
            done, self._pending = wait(self._pending, return_when=FIRST_COMPLETED)
            self.results.extend(f.result() for f in done)
        self._pending.add(self._ex.submit(fn))

    def drain(self) -> List[Any]:
        """Wait for all submitted work.

        Returns:
            All results so far.
        """
        if self._pending:
            done, _ = wait(self._pending)
            self.results.extend(f.result() for f in done)
            self._pending = set()
        return self.results

    def close(self) -> None:
        """Shut the pool down, cancelling batches that have not started (after an error)."""
        if self._ex is not None:
            self._ex.shutdown(wait=True, cancel_futures=True)


def _batched(records: Iterable[Any], size: int) -> Iterable[List[Any]]:
    """Group an iterable into lists of ``size``.

    Args:
        records: Items.
        size: Batch size.

    Yields:
        Lists of up to ``size`` items.
    """
    batch: List[Any] = []
    for r in records:
        batch.append(r)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def load_online(graph: KgxGraph, executor: CypherExecutor, plan: LoadPlan, *,
                dialect: Optional[CypherDialect] = None, backend: str = "cypher",
                batch_size: int = 10_000, workers: int = 1, edge_workers: Optional[int] = None,
                write: str = "merge", create_indexes: bool = True, write_metadata: bool = True,
                progress: Optional[Callable[[str, int], None]] = None) -> LoadReport:
    """Load a KGX graph into a running database with batched ``UNWIND`` statements.

    Nodes are loaded first (after the id index is created), then edges.

    Args:
        graph: The KGX graph.
        executor: Database connection.
        plan: The load plan.
        dialect: Statement templates (backend-specific subclass).
        backend: Backend name for the report.
        batch_size: Rows per statement.
        workers: Parallel threads for nodes.
        edge_workers: Parallel threads for edges (default ``workers``; use 1 on Neo4j if lock
            contention on hub nodes causes many retries).
        write: ``"merge"`` (idempotent; safe to re-run) or ``"create"`` (empty database).
        create_indexes: Create the node-id index first.
        write_metadata: Upsert the ``KgxGraphMeta`` node.
        progress: Optional callback ``(phase, rows_done)``.

    Returns:
        The load report.

    Raises:
        ValueError: If ``write`` is invalid.
    """
    if write not in ("merge", "create"):
        raise ValueError("write must be 'merge' or 'create'")
    dialect = dialect or CypherDialect()
    report = LoadReport(backend=backend, mode="online")
    t0 = time.perf_counter()

    if create_indexes:
        for stmt in dialect.index_statements(plan.base_label):
            try:
                executor.run(stmt, autocommit=True)
            except Exception as exc:  # noqa: BLE001
                if not dialect.is_benign_index_error(exc):
                    raise

    # ---- nodes
    pool = _Pool(workers)
    try:
        report.nodes = _load_nodes(graph, executor, plan, dialect, pool, batch_size, write,
                                   progress)
    finally:
        pool.close()

    # ---- edges
    pool = _Pool(edge_workers if edge_workers is not None else workers)
    try:
        sent = _load_edges(graph, executor, plan, dialect, pool, batch_size, write, progress,
                           report)
    finally:
        pool.close()
    report.skipped_edges = sent - report.edges

    if write_metadata and graph.metadata:
        executor.run(dialect.meta_statement(), {"id": "kgxport:graph",
                                                "props": flatten_metadata(graph.metadata)})
    report.seconds = time.perf_counter() - t0
    return report


def _load_nodes(graph: KgxGraph, executor: CypherExecutor, plan: LoadPlan,
                dialect: CypherDialect, pool: "_Pool", batch_size: int, write: str,
                progress: Optional[Callable[[str, int], None]]) -> int:
    """Send node batches (grouped by label set); return nodes written.

    Args:
        graph: The KGX graph.
        executor: Database connection.
        plan: Load plan.
        dialect: Statement templates.
        pool: Worker pool.
        batch_size: Rows per statement.
        write: ``merge`` or ``create``.
        progress: Optional progress callback.

    Returns:
        Nodes written.
    """
    done = 0
    for batch in _batched(graph.iter_nodes(), batch_size):
        groups: Dict[Tuple[str, ...], List[Dict[str, Any]]] = defaultdict(list)
        for rec in batch:
            if not rec.get("id"):
                continue
            groups[plan.extra_labels(rec)].append({"id": str(rec["id"]),
                                                   "props": plan.node_props(rec)})
        for extra, rows in groups.items():
            stmt = dialect.node_statement(plan.base_label, extra, write)
            pool.submit(lambda s=stmt, r=rows: _count(run_with_retry(
                lambda: executor.run(s, {"rows": r}))))
        done += len(batch)
        if progress:
            progress("nodes", done)
    return sum(pool.drain())


def _load_edges(graph: KgxGraph, executor: CypherExecutor, plan: LoadPlan,
                dialect: CypherDialect, pool: "_Pool", batch_size: int, write: str,
                progress: Optional[Callable[[str, int], None]], report: LoadReport) -> int:
    """Send edge batches (grouped by relationship type); return edges sent.

    ``report.edges`` and ``report.filtered_edges`` are updated.

    Args:
        graph: The KGX graph.
        executor: Database connection.
        plan: Load plan.
        dialect: Statement templates.
        pool: Worker pool.
        batch_size: Rows per statement.
        write: ``merge`` or ``create``.
        progress: Optional progress callback.
        report: Report to update.

    Returns:
        Edges sent (written + skipped for missing endpoints).
    """
    sent = 0
    done = 0
    for batch in _batched(graph.iter_edges(), batch_size):
        groups_e: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for rec in batch:
            if not plan.keep_edge(rec):
                report.filtered_edges += 1
                continue
            groups_e[plan.rel_type(rec)].append({
                "subject": str(rec.get("subject")), "object": str(rec.get("object")),
                "id": str(rec.get("id") or ""), "props": plan.edge_props(rec)})
        for rel, rows in groups_e.items():
            sent += len(rows)
            stmt = dialect.edge_statement(plan.base_label, rel, write)
            pool.submit(lambda s=stmt, r=rows: _count(run_with_retry(
                lambda: executor.run(s, {"rows": r}))))
        done += len(batch)
        if progress:
            progress("edges", done)
    report.edges = sum(pool.drain())
    return sent
