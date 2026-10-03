"""Streaming KGX writers (TSV and JSON Lines) with compact de-duplication.

The writers accept plain record dicts (see :mod:`kgxport.records`) and stream them straight
to disk, so producing a graph of any size needs only the de-duplication state in memory.
:class:`KgxWriter` is also the building block for per-worker *shards* in parallel pipelines:
each worker writes its own shard, and :func:`kgxport.kgx.merge.merge_shards` combines them.

Column handling (TSV): pass ``node_columns``/``edge_columns`` to fix the header (columns not
present in a record are written empty). When omitted, the header is taken from the first
record written, core KGX columns first; keys first seen *later* cannot be added to an
already-written header, so they are dropped with a single warning per column (declare the
columns, or use JSON Lines, to keep heterogeneous records lossless).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import IO, Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..dedup import DigestSet
from .encode import CORE_EDGE_COLUMNS, CORE_NODE_COLUMNS, LIST_DELIMITER, tsv_cell
from .io import open_text

logger = logging.getLogger(__name__)

WRITE_FORMATS = ("tsv", "jsonl")


def order_columns(keys: Iterable[str], core: Sequence[str]) -> List[str]:
    """Order columns with the KGX core columns first, the rest in first-seen order.

    Args:
        keys: Column names in first-seen order.
        core: Core columns to put first (only those present are kept).

    Returns:
        The ordered column list.
    """
    keys = list(dict.fromkeys(keys))
    present = set(keys)
    return [c for c in core if c in present] + [k for k in keys if k not in core]


def _json_default(value: Any) -> Any:
    """JSON fallback for sets/tuples and other non-JSON scalars.

    Args:
        value: The value json could not encode.

    Returns:
        A JSON-encodable substitute.
    """
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    return str(value)


class RecordSink:
    """Interface for consumers of node/edge record streams (context-managed)."""

    n_nodes: int = 0
    n_edges: int = 0

    def add(self, nodes: Iterable[Mapping[str, Any]] = (),
            edges: Iterable[Mapping[str, Any]] = ()) -> Tuple[int, int]:  # pragma: no cover
        """Consume a batch of node and edge records.

        Args:
            nodes: Node records.
            edges: Edge records.

        Returns:
            ``(nodes_written, edges_written)`` for this batch.
        """
        raise NotImplementedError

    def close(self) -> None:
        """Flush and release resources."""

    def __enter__(self) -> "RecordSink":
        """Enter the context manager.

        Returns:
            The sink.
        """
        return self

    def __exit__(self, *exc: object) -> None:
        """Close on exit."""
        self.close()


class _Stream:
    """One output file (nodes or edges) with lazy TSV header handling."""

    def __init__(self, path: "os.PathLike[str] | str", fmt: str,
                 columns: Optional[Sequence[str]], core: Sequence[str],
                 delimiter: str) -> None:
        """Open the file and, if the columns are known, write the TSV header.

        Args:
            path: Output path (``.gz`` compresses).
            fmt: ``"tsv"`` or ``"jsonl"``.
            columns: Fixed column order, or ``None`` to take it from the first record.
            core: Core columns placed first when the header is inferred.
            delimiter: Multivalue separator for TSV cells.
        """
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self.fmt = fmt
        self.core = tuple(core)
        self.delimiter = delimiter
        self.fh: IO[str] = open_text(path, "w")
        self.columns: Optional[List[str]] = list(columns) if columns is not None else None
        self._colset = set(self.columns or ())
        self._warned: set = set()
        if self.fmt == "tsv" and self.columns is not None:
            self.fh.write("\t".join(self.columns) + "\n")

    def write(self, rec: Mapping[str, Any]) -> None:
        """Write one record.

        Args:
            rec: The record.
        """
        if self.fmt == "jsonl":
            if any(type(v) is float and v != v for v in rec.values()):  # NaN -> null (strict JSON)
                rec = {k: (None if type(v) is float and v != v else v) for k, v in rec.items()}
            self.fh.write(json.dumps(rec, ensure_ascii=False, default=_json_default) + "\n")
            return
        if self.columns is None:
            self.columns = order_columns(rec.keys(), self.core)
            self._colset = set(self.columns)
            self.fh.write("\t".join(self.columns) + "\n")
        extra = [k for k in rec if k not in self._colset and k not in self._warned]
        for k in extra:
            self._warned.add(k)
            logger.warning("%s: column %r is not in the TSV header and is dropped; declare "
                           "it in node_columns/edge_columns to keep it", self.path, k)
        self.fh.write("\t".join(tsv_cell(rec.get(c), self.delimiter) for c in self.columns)
                      + "\n")

    def finish_header(self) -> None:
        """Write a header for an empty TSV whose columns were declared lazily (no-op else)."""
        if self.fmt == "tsv" and self.columns is None:
            self.columns = list(self.core)
            self.fh.write("\t".join(self.columns) + "\n")

    def flush(self) -> None:
        """Flush the handle."""
        self.fh.flush()

    def close(self) -> None:
        """Close the handle."""
        self.fh.close()


class KgxWriter(RecordSink):
    """Stream node and edge records to a KGX node/edge file pair.

    Args:
        nodes_path: Output path for nodes (``.gz`` suffix compresses).
        edges_path: Output path for edges.
        fmt: ``"tsv"`` (KGX TSV) or ``"jsonl"`` (KGX JSON Lines).
        node_columns: Fixed TSV node columns (inferred from the first node when omitted).
        edge_columns: Fixed TSV edge columns (inferred from the first edge when omitted).
        dedup: Skip nodes/edges whose ``id`` was already written.
        flush_each_batch: Flush both files at the end of every :meth:`add` call, so shard
            files are tail-able during long runs.
        delimiter: Multivalue separator in TSV cells.

    Example:
        >>> import tempfile, os
        >>> d = tempfile.mkdtemp()
        >>> with KgxWriter(os.path.join(d, "n.tsv"), os.path.join(d, "e.tsv")) as w:
        ...     w.add([{"id": "X:1", "category": ["biolink:Gene"]}], [])
        (1, 0)
    """

    def __init__(self, nodes_path: "os.PathLike[str] | str", edges_path: "os.PathLike[str] | str",
                 fmt: str = "tsv", node_columns: Optional[Sequence[str]] = None,
                 edge_columns: Optional[Sequence[str]] = None, dedup: bool = True,
                 flush_each_batch: bool = True, delimiter: str = LIST_DELIMITER) -> None:
        """Open both output files."""
        if fmt not in WRITE_FORMATS:
            raise ValueError(f"fmt must be one of {WRITE_FORMATS}, got {fmt!r}")
        self.fmt = fmt
        self.nodes_path, self.edges_path = str(nodes_path), str(edges_path)
        self.dedup = dedup
        self.flush_each_batch = flush_each_batch
        self._nodes = _Stream(nodes_path, fmt, node_columns, CORE_NODE_COLUMNS, delimiter)
        self._edges = _Stream(edges_path, fmt, edge_columns, CORE_EDGE_COLUMNS, delimiter)
        self._seen_nodes = DigestSet()
        self._seen_edges = DigestSet()
        self.n_nodes = 0
        self.n_edges = 0
        self.n_duplicate_nodes = 0
        self.n_duplicate_edges = 0
        self._closed = False

    def write_node(self, rec: Mapping[str, Any]) -> bool:
        """Write one node record unless it is a duplicate.

        Args:
            rec: The node record (must contain ``id``).

        Returns:
            True if written.
        """
        if self.dedup and not self._seen_nodes.add_if_new(rec.get("id")):
            self.n_duplicate_nodes += 1
            return False
        self._nodes.write(rec)
        self.n_nodes += 1
        return True

    def write_edge(self, rec: Mapping[str, Any]) -> bool:
        """Write one edge record unless it is a duplicate (by ``id``).

        Args:
            rec: The edge record (must contain ``id``).

        Returns:
            True if written.
        """
        if self.dedup and not self._seen_edges.add_if_new(rec.get("id")):
            self.n_duplicate_edges += 1
            return False
        self._edges.write(rec)
        self.n_edges += 1
        return True

    def add(self, nodes: Iterable[Mapping[str, Any]] = (),
            edges: Iterable[Mapping[str, Any]] = ()) -> Tuple[int, int]:
        """Write a batch of nodes then edges.

        Args:
            nodes: Node records.
            edges: Edge records.

        Returns:
            ``(nodes_written, edges_written)`` in this batch.
        """
        n = sum(1 for r in nodes if self.write_node(r))
        e = sum(1 for r in edges if self.write_edge(r))
        if self.flush_each_batch:
            self.flush()
        return n, e

    def flush(self) -> None:
        """Flush both files."""
        self._nodes.flush()
        self._edges.flush()

    @property
    def node_columns(self) -> Optional[List[str]]:
        """The TSV node header (``None`` until known)."""
        return self._nodes.columns

    @property
    def edge_columns(self) -> Optional[List[str]]:
        """The TSV edge header (``None`` until known)."""
        return self._edges.columns

    def close(self) -> None:
        """Write pending headers and close both files (idempotent)."""
        if self._closed:
            return
        self._nodes.finish_header()
        self._edges.finish_header()
        self._nodes.close()
        self._edges.close()
        self._closed = True


def write_records(nodes: Iterable[Mapping[str, Any]], edges: Iterable[Mapping[str, Any]],
                  nodes_path: "os.PathLike[str] | str", edges_path: "os.PathLike[str] | str",
                  fmt: str = "tsv", **kwargs: Any) -> Dict[str, int]:
    """Write already-normalized KGX records in one call.

    Args:
        nodes: Node records.
        edges: Edge records.
        nodes_path: Nodes output path.
        edges_path: Edges output path.
        fmt: ``"tsv"`` or ``"jsonl"``.
        **kwargs: Forwarded to :class:`KgxWriter`.

    Returns:
        ``{"nodes": n, "edges": m}`` written.
    """
    with KgxWriter(nodes_path, edges_path, fmt=fmt, **kwargs) as w:
        w.add(nodes, edges)
        return {"nodes": w.n_nodes, "edges": w.n_edges}
