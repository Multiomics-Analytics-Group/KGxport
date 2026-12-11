"""Backend-neutral loading plan, Cypher executors, and the shared property-graph shape.

Every backend loads the same **canonical property graph** from a KGX graph:

* each node has a base label (``NamedThing`` by default) plus one label per Biolink category
  (``Drug``, ``ChemicalEntity`` - the ``biolink:`` prefix removed); its properties are all
  KGX columns, typed, including ``id`` (unique) and ``category`` (the full CURIE list);
* each edge's relationship type is the predicate's local name (``treats``); the full CURIE is
  kept in the ``predicate`` property (``strip_prefix=False`` uses ``biolink:treats`` as the
  type instead, always back-quoted); its properties are all KGX columns except
  ``subject``/``object`` (which are the endpoints), including ``id``, ``data_model_valid`` and
  ``data_model_violations``;
* one ``KgxGraphMeta`` node stores the graph metadata (Biolink version, counts, validation).

A :class:`LoadPlan` captures these decisions once (labels, relationship types, property types)
so the Neo4j, Memgraph and FalkorDB emitters only differ in syntax and transport.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Tuple

from ..kgx.encode import is_missing, local_name, parse_bool
from ..kgx.graph import KgxGraph
from ..kgx.schema import PropertySchema

logger = logging.getLogger(__name__)

DEFAULT_BASE_LABEL = "NamedThing"
META_LABEL = "KgxGraphMeta"
_IDENT_RE = re.compile(r"[^A-Za-z0-9_]")


def sanitize_name(name: str) -> str:
    """Make a label / relationship-type token safe for every backend and for file names.

    Non-alphanumeric characters become ``_``; a leading digit is prefixed with ``_``.

    Args:
        name: Raw label or type.

    Returns:
        The sanitized token (never empty).
    """
    token = _IDENT_RE.sub("_", name.strip()) or "_"
    return "_" + token if token[0].isdigit() else token


def quote_name(name: str) -> str:
    """Back-quote a label/type for Cypher (works on Neo4j, Memgraph and FalkorDB).

    Args:
        name: Label or relationship type.

    Returns:
        The quoted identifier.
    """
    return "`" + name.replace("`", "``") + "`"


def labels_clause(labels: Iterable[str]) -> str:
    """Render ``:`A`:`B``` for a label sequence.

    Args:
        labels: Labels.

    Returns:
        The label clause (empty string for no labels).
    """
    return "".join(":" + quote_name(lbl) for lbl in labels)


def _scan_columns(records: Iterable[Mapping[str, Any]], schema: PropertySchema,
                  sample: Optional[int], header: List[str]) -> List[str]:
    """Collect column names (header first, then first-seen order) while inferring types.

    Args:
        records: Record stream.
        schema: Schema whose unknown columns are typed from the scanned values.
        sample: Maximum records to scan (``None`` = all).
        header: Known header columns (TSV/CSV), kept first.

    Returns:
        The ordered column names.
    """
    keys: Dict[str, None] = dict.fromkeys(header)

    def tap(it: Iterable[Mapping[str, Any]]) -> Iterable[Mapping[str, Any]]:
        for i, rec in enumerate(it):
            if sample is not None and i >= sample:
                return
            keys.update(dict.fromkeys(rec))
            yield rec

    schema.infer(tap(records), limit=None)
    return list(keys)


@dataclass
class LoadPlan:
    """How KGX records map onto the canonical property graph.

    Attributes:
        node_columns: Node columns present in the graph.
        edge_columns: Edge columns present in the graph.
        schema: Property types used to cast every value.
        base_label: Label carried by every node (indexed on ``id``).
        category_labels: Add one label per Biolink category.
        strip_prefix: Use ``treats`` (True, default) or ``biolink:treats`` as the type.
        only_valid: Skip edges whose ``data_model_valid`` is false (hard enforcement at load time).
        valid_field: Name of the validity annotation.
    """

    node_columns: List[str]
    edge_columns: List[str]
    schema: PropertySchema
    base_label: str = DEFAULT_BASE_LABEL
    category_labels: bool = True
    strip_prefix: bool = True
    only_valid: bool = False
    valid_field: str = "data_model_valid"

    @classmethod
    def from_graph(cls, graph: KgxGraph, schema: Optional[PropertySchema] = None,
                   profile: Any = None, types: Optional[Mapping[str, str]] = None,
                   sample: Optional[int] = None, **options: Any) -> "LoadPlan":
        """Build a plan by scanning a graph's columns and values.

        By default every record is scanned once (``sample=None``), so columns that only
        appear late in a JSON Lines file are found and sniffed types fit every value. For
        very large graphs, ``sample=N`` scans only the first ``N`` records per file (values
        that then do not fit a sniffed type are kept as text, with a warning).

        Args:
            graph: The KGX graph.
            schema: Base schema (default: KGX defaults, plus ``profile`` slot types).
            profile: Optional :class:`~kgxport.biolink.BiolinkProfile` for slot types.
            types: Explicit ``{column: type}`` overrides (highest priority).
            sample: Records scanned per file (``None`` = all).
            **options: Other :class:`LoadPlan` fields (``base_label``, ``strip_prefix``...).

        Returns:
            The plan.
        """
        schema = schema.copy() if schema is not None else PropertySchema(profile=profile)
        if types:
            for col, t in PropertySchema(types).types.items():
                if col in types:
                    schema.types[col] = t
                    schema._explicit.add(col)
        node_cols = _scan_columns(graph.iter_nodes(), schema, sample,
                                  graph.node_columns() if graph.fmt in ("tsv", "csv") else [])
        edge_cols = _scan_columns(graph.iter_edges(), schema, sample,
                                  graph.edge_columns() if graph.fmt in ("tsv", "csv") else [])
        return cls(node_cols, edge_cols, schema, **options)

    # ------------------------------------------------------------------ mapping
    def node_labels(self, rec: Mapping[str, Any]) -> Tuple[str, ...]:
        """Labels for a node: the base label, then one per category.

        Args:
            rec: The node record.

        Returns:
            The label tuple (base label first, no duplicates).
        """
        labels = [self.base_label] if self.base_label else []
        if self.category_labels:
            for c in self.schema.cast("category", rec.get("category")) or []:
                lbl = sanitize_name(local_name(c))
                if lbl not in labels:
                    labels.append(lbl)
        return tuple(labels)

    def extra_labels(self, rec: Mapping[str, Any]) -> Tuple[str, ...]:
        """Labels other than the base label.

        Args:
            rec: The node record.

        Returns:
            The category labels.
        """
        return tuple(lbl for lbl in self.node_labels(rec) if lbl != self.base_label)

    def rel_type(self, rec: Mapping[str, Any]) -> str:
        """Relationship type for an edge.

        Args:
            rec: The edge record.

        Returns:
            ``treats`` (default) or ``biolink:treats`` (``strip_prefix=False``).
        """
        pred = str(rec.get("predicate") or "biolink:related_to").strip()
        if self.strip_prefix:
            return sanitize_name(local_name(pred))
        return pred

    def node_props(self, rec: Mapping[str, Any]) -> Dict[str, Any]:
        """Typed node properties, missing values omitted.

        Args:
            rec: The node record.

        Returns:
            The property map (includes ``id``).
        """
        out: Dict[str, Any] = {}
        for k, v in rec.items():
            val = self.schema.cast(k, v)
            if not is_missing(val):
                out[k] = val
        return out

    def edge_props(self, rec: Mapping[str, Any]) -> Dict[str, Any]:
        """Typed edge properties (without ``subject``/``object``), missing values omitted.

        Args:
            rec: The edge record.

        Returns:
            The property map (includes ``id`` and ``predicate``).
        """
        out: Dict[str, Any] = {}
        for k, v in rec.items():
            if k in ("subject", "object"):
                continue
            val = self.schema.cast(k, v)
            if not is_missing(val):
                out[k] = val
        return out

    def keep_edge(self, rec: Mapping[str, Any]) -> bool:
        """Whether to load an edge under :attr:`only_valid`.

        Args:
            rec: The edge record.

        Returns:
            False only when ``only_valid`` is set and the edge is annotated invalid.
        """
        if not self.only_valid:
            return True
        return parse_bool(rec.get(self.valid_field)) is not False


@dataclass
class LoadReport:
    """Outcome of a load.

    Attributes:
        backend: ``neo4j``, ``memgraph`` or ``falkordb``.
        mode: ``online``, ``bulk`` or ``script``.
        nodes: Nodes written (or exported, for bulk/script).
        edges: Edges written (or exported).
        skipped_edges: Edges whose endpoints were not found (online modes).
        filtered_edges: Edges excluded by ``only_valid``.
        seconds: Wall time.
        files: Files written for bulk/script modes.
        commands: Shell commands to run (bulk/script modes).
        cypher: Cypher statements to run (bulk/script modes).
        returncode: Exit code of an executed command, if any.
    """

    backend: str
    mode: str
    nodes: int = 0
    edges: int = 0
    skipped_edges: int = 0
    filtered_edges: int = 0
    seconds: float = 0.0
    files: Dict[str, Any] = field(default_factory=dict)
    commands: List[List[str]] = field(default_factory=list)
    cypher: List[str] = field(default_factory=list)
    returncode: Optional[int] = None

    @property
    def edges_per_second(self) -> float:
        """Edge throughput."""
        return self.edges / self.seconds if self.seconds > 0 else 0.0

    def summary(self) -> str:
        """One-line human-readable summary.

        Returns:
            The summary text.
        """
        return (f"{self.backend}/{self.mode}: {self.nodes} nodes, {self.edges} edges "
                f"(skipped {self.skipped_edges}, filtered {self.filtered_edges}) in "
                f"{self.seconds:.1f}s")


# ---------------------------------------------------------------------- executors
class CypherExecutor(Protocol):
    """Minimal interface the online loaders need from a database connection."""

    def run(self, query: str, params: Optional[Mapping[str, Any]] = None,
            autocommit: bool = False) -> List[Dict[str, Any]]:
        """Run a query and return its rows as dicts."""

    def close(self) -> None:
        """Release the connection."""


_TRANSIENT_HINTS = ("transient", "deadlock", "conflict", "serializ", "temporar",
                    "serviceunavailable", "sessionexpired", "lock")


def is_transient(exc: BaseException) -> bool:
    """Heuristic: is this database error worth retrying?

    Args:
        exc: The exception.

    Returns:
        True for lock conflicts, deadlocks and transient availability errors.
    """
    text = (type(exc).__name__ + " " + str(exc)).lower()
    return any(h in text for h in _TRANSIENT_HINTS)


def run_with_retry(fn: Callable[[], Any], retries: int = 6, base_delay: float = 0.1) -> Any:
    """Call ``fn`` and retry transient failures with jittered exponential back-off.

    Args:
        fn: Zero-argument callable.
        retries: Maximum retries.
        base_delay: First back-off delay in seconds.

    Returns:
        ``fn()``'s result.
    """
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - classify any driver error
            if attempt >= retries or not is_transient(exc):
                raise
            delay = base_delay * (2 ** attempt) * (0.5 + random.random())
            logger.debug("transient error (%s); retrying in %.2fs", exc, delay)
            time.sleep(delay)
    return None  # pragma: no cover


def flatten_metadata(meta: Mapping[str, Any]) -> Dict[str, Any]:
    """Flatten graph metadata into scalar properties (nested values as JSON strings).

    Args:
        meta: The metadata dict.

    Returns:
        A property map storable on a node in any backend.
    """
    out: Dict[str, Any] = {}
    for k, v in meta.items():
        if isinstance(v, (str, int, float, bool)) or v is None:
            if v is not None:
                out[k] = v
        else:
            out[k] = json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)
    out["metadata_json"] = json.dumps(meta, ensure_ascii=False, sort_keys=True, default=str)
    return out
