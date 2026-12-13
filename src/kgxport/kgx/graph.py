"""Build a KGX graph from node and edge lists (objects or paths), optionally validating it.

:func:`build_kgx` is the package's main entry point for step 1 (build) and step 2 (validate):
it streams nodes then edges through normalization -> validation annotation (Biolink or a
custom data model) -> edge-id assignment -> de-duplication -> a KGX writer, in a single pass
with flat memory (only the node-category index and the de-duplication digests are held). The
result is a :class:`KgxGraph`: the paths of the written files plus a ``graph_metadata.json``
recording counts, the Biolink version (or data model) and the validation summary.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import (Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional,
                    Sequence, Tuple, Union)

from .._version import __version__
from ..dedup import DigestSet
from ..records import FieldMap, Record, apply_field_map, is_path, iter_source
from .encode import (CORE_EDGE_COLUMNS, CORE_NODE_COLUMNS, DEFAULT_EDGE_CATEGORY,
                     KGX_LIST_FIELDS, category_curie, is_missing, predicate_curie, to_list)
from .io import detect_format, read_columns, read_records
from .schema import PropertySchema
from .writers import KgxWriter, order_columns

PathLike = Union[str, "os.PathLike[str]"]
METADATA_FILE = "graph_metadata.json"
DEFAULT_ID_PREFIX = "kgxport:e-"
#: Edge fields that, besides subject/predicate/object, make two assertions distinct.
DEFAULT_ID_FIELDS = ("negated", "primary_knowledge_source", "publications")


# ---------------------------------------------------------------------- graph handle
@dataclass
class KgxGraph:
    """A KGX node/edge file pair on disk, plus its metadata.

    Attributes:
        nodes_path: Path of the nodes file.
        edges_path: Path of the edges file.
        fmt: ``"tsv"`` or ``"jsonl"`` (or any readable format for graphs opened from disk).
        metadata: Graph-level metadata (counts, Biolink version, validation summary, ...).
        metadata_path: Where the metadata JSON lives (``None`` if not written).
    """

    nodes_path: str
    edges_path: str
    fmt: str = "tsv"
    metadata: Dict[str, Any] = field(default_factory=dict)
    metadata_path: Optional[str] = None

    @classmethod
    def open(cls, nodes: PathLike, edges: Optional[PathLike] = None,
             fmt: Optional[str] = None) -> "KgxGraph":
        """Open an existing graph from a directory or a nodes/edges path pair.

        A directory must contain ``nodes.<ext>`` and ``edges.<ext>`` (any supported format,
        optionally ``.gz``); its ``graph_metadata.json`` is loaded when present.

        Args:
            nodes: Directory, or the nodes file path.
            edges: The edges file path (omit when ``nodes`` is a directory).
            fmt: Format override.

        Returns:
            The graph handle.

        Raises:
            FileNotFoundError: If the files cannot be found.
        """
        if edges is None:
            d = Path(nodes)
            if not d.is_dir():
                raise FileNotFoundError(f"{d} is not a directory; pass nodes and edges paths")
            found = None
            for ext in ("tsv", "jsonl", "csv", "json", "parquet"):
                for suffix in (f".{ext}", f".{ext}.gz"):
                    n, e = d / f"nodes{suffix}", d / f"edges{suffix}"
                    if n.exists() and e.exists():
                        found = (n, e)
                        break
                if found:
                    break
            if not found:
                raise FileNotFoundError(f"no nodes.<ext>/edges.<ext> pair in {d}")
            nodes, edges = found
            meta_path = d / METADATA_FILE
        else:
            meta_path = Path(nodes).parent / METADATA_FILE
        for p in (nodes, edges):
            if not Path(p).exists():
                raise FileNotFoundError(str(p))
        meta: Dict[str, Any] = {}
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return cls(str(nodes), str(edges), fmt or detect_format(nodes), meta,
                   str(meta_path) if meta_path.exists() else None)

    def iter_nodes(self, schema: Optional[PropertySchema] = None) -> Iterator[Dict[str, Any]]:
        """Stream node records.

        Args:
            schema: Optional schema to type the values.

        Yields:
            Node records.
        """
        return read_records(self.nodes_path, fmt=self.fmt, part="nodes", schema=schema)

    def iter_edges(self, schema: Optional[PropertySchema] = None) -> Iterator[Dict[str, Any]]:
        """Stream edge records.

        Args:
            schema: Optional schema to type the values.

        Yields:
            Edge records.
        """
        return read_records(self.edges_path, fmt=self.fmt, part="edges", schema=schema)

    def node_columns(self) -> List[str]:
        """Column names of the nodes file (for keyed formats, from the first 1000 records)."""
        return read_columns(self.nodes_path, self.fmt, sample=1000)

    def edge_columns(self) -> List[str]:
        """Column names of the edges file (for keyed formats, from the first 1000 records)."""
        return read_columns(self.edges_path, self.fmt, sample=1000)

    def write_metadata(self, path: Optional[PathLike] = None) -> str:
        """Write :attr:`metadata` as JSON.

        Args:
            path: Destination (default: ``graph_metadata.json`` next to the nodes file).

        Returns:
            The written path.
        """
        dest = Path(path) if path else Path(self.nodes_path).parent / METADATA_FILE
        dest.write_text(json.dumps(self.metadata, indent=2, ensure_ascii=False, default=str),
                        encoding="utf-8")
        self.metadata_path = str(dest)
        return str(dest)


# ---------------------------------------------------------------------- normalization
def normalize_node(rec: Record, field_map: FieldMap = None,
                   defaults: Optional[Mapping[str, Any]] = None,
                   namespace: str = "biolink") -> Record:
    """Normalize a node record to KGX conventions (in place).

    ``category`` becomes a list of CURIEs in ``namespace`` (``biolink:NamedThing`` if absent
    under Biolink; empty for a custom data model); known multivalued fields become lists;
    ``defaults`` fill missing fields.

    Args:
        rec: The node record.
        field_map: Optional field renames applied first.
        defaults: Values for missing fields.
        namespace: CURIE prefix for bare category names (a data model's namespace).

    Returns:
        The same record.
    """
    apply_field_map(rec, field_map)
    for k, v in (defaults or {}).items():
        if is_missing(rec.get(k)):
            rec[k] = v
    cats = [category_curie(c, namespace) for c in to_list(rec.get("category"))]
    cats = [c for c in cats if c] or [c for c in [category_curie(None, namespace)] if c]
    rec["category"] = cats
    for k in KGX_LIST_FIELDS:
        if k in rec and k != "category" and not isinstance(rec[k], list):
            rec[k] = to_list(rec[k])
    return rec


def normalize_edge(rec: Record, field_map: FieldMap = None,
                   defaults: Optional[Mapping[str, Any]] = None,
                   namespace: str = "biolink") -> Record:
    """Normalize an edge record to KGX conventions (in place).

    ``predicate`` becomes a CURIE in ``namespace``, ``category`` a list (default
    ``biolink:Association`` under Biolink, empty for a custom data model), known multivalued
    fields lists; ``defaults`` fill missing fields (e.g. Translator provenance).

    Args:
        rec: The edge record.
        field_map: Optional field renames applied first.
        defaults: Values for missing fields.
        namespace: CURIE prefix for bare predicate/category names (a data model's namespace).

    Returns:
        The same record.
    """
    apply_field_map(rec, field_map)
    for k, v in (defaults or {}).items():
        if is_missing(rec.get(k)):
            rec[k] = v
    rec["predicate"] = predicate_curie(rec.get("predicate"), namespace)
    cats = [category_curie(c, namespace) for c in to_list(rec.get("category"))]
    rec["category"] = ([c for c in cats if c]
                       or ([DEFAULT_EDGE_CATEGORY] if namespace == "biolink" else []))
    for k in KGX_LIST_FIELDS:
        if k in rec and k != "category" and not isinstance(rec[k], list):
            rec[k] = to_list(rec[k])
    return rec


@lru_cache(maxsize=4096)
def _id_field_plan(keys: Tuple[str, ...], id_fields: Tuple[str, ...]) -> Tuple[str, ...]:
    """Identity fields for one key layout: ``id_fields`` plus every ``*_qualifier`` key.

    Args:
        keys: The record's keys.
        id_fields: Configured identity fields.

    Returns:
        The ordered fields to hash.
    """
    return id_fields + tuple(sorted(k for k in keys
                                    if k.endswith("_qualifier") and k not in id_fields))


def make_edge_id(rec: Mapping[str, Any], id_fields: Optional[Sequence[str]] = None,
                 prefix: str = DEFAULT_ID_PREFIX) -> str:
    """Content-addressed, stable edge id.

    The id hashes subject, predicate, object, the ``id_fields`` values and every
    ``*_qualifier`` value, so the same assertion always gets the same id (idempotent loads)
    while the same triple with different provenance or context gets a different one.

    Args:
        rec: The edge record.
        id_fields: Extra identity fields (default :data:`DEFAULT_ID_FIELDS`).
        prefix: Id prefix.

    Returns:
        ``prefix`` + 20 hex characters.
    """
    fields = _id_field_plan(tuple(rec), DEFAULT_ID_FIELDS if id_fields is None
                            else tuple(id_fields))
    parts: List[str] = [str(rec.get("subject", "")), str(rec.get("predicate", "")),
                        str(rec.get("object", ""))]
    for f in fields:
        v = rec.get(f)
        if isinstance(v, (list, tuple, set)):
            v = "|".join(sorted(str(x) for x in v))
        parts.append(f"{f}={'' if is_missing(v) else v}")
    raw = "\x1f".join(parts)
    return prefix + hashlib.blake2b(raw.encode("utf-8"), digest_size=10).hexdigest()


def _peek_columns(records: Iterable[Record], core: Sequence[str], n: int
                  ) -> Tuple[List[str], Iterator[Record]]:
    """Infer columns from the first ``n`` records without losing them.

    Args:
        records: The (already normalized) record stream.
        core: Core columns placed first.
        n: How many records to inspect.

    Returns:
        ``(columns, stream)`` where ``stream`` replays the inspected records.
    """
    it = iter(records)
    head = list(itertools.islice(it, n))
    keys: Dict[str, None] = {}
    for r in head:
        keys.update(dict.fromkeys(r))
    return order_columns(keys, core), itertools.chain(head, it)


def _columns_for(source: Any, fmt: Optional[str], stream: Iterable[Record],
                 core: Sequence[str], declared: Optional[Sequence[str]],
                 extra: Sequence[str], sample: int, field_map: FieldMap = None
                 ) -> Tuple[Optional[List[str]], Iterable[Record]]:
    """Decide the output columns for one record stream.

    For TSV/CSV inputs the file header (with ``field_map`` renames applied) is combined with
    the keys of the first ``sample`` *normalized* records, so columns introduced by
    defaults or transforms are kept too.

    Args:
        source: The original input (used to read a file header cheaply).
        fmt: Input format override.
        stream: The normalized record stream.
        core: Core columns.
        declared: User-declared columns (wins when given).
        extra: Columns appended (validation annotations).
        sample: Records inspected for inferred columns.
        field_map: Renames applied to the input records.

    Returns:
        ``(columns or None, stream)``.
    """
    if declared is not None:
        cols = list(declared)
        #extra = [c for c in extra if c.startswith("biolink_")]
    elif is_path(source) and (fmt or detect_format(source)) in ("tsv", "csv"):
        renames = dict(field_map or {})
        header = [renames.get(c, c) for c in read_columns(source, fmt)]
        peeked, stream = _peek_columns(stream, core, sample)
        cols = order_columns(header + peeked, core)
    else:
        cols, stream = _peek_columns(stream, core, sample)
    for c in extra:
        if c not in cols:
            cols.append(c)
    return cols, stream


def _declared_property_names(profile: Any) -> Tuple[List[str], List[str]]:
    """Node and edge property names a data model declares, in declaration order.

    Args:
        profile: The validator's profile (Biolink profiles declare none).

    Returns:
        ``(node property names, edge property names)``.
    """
    def names(table: Mapping[str, Mapping[str, Any]]) -> List[str]:
        return list(dict.fromkeys(n for specs in table.values() for n in specs))

    return (names(getattr(profile, "node_properties", {}) or {}),
            names(getattr(profile, "edge_properties", {}) or {}))


# ---------------------------------------------------------------------- build
def build_kgx(
    nodes: Any,
    edges: Any,
    out_dir: Optional[PathLike] = None,
    *,
    nodes_path: Optional[PathLike] = None,
    edges_path: Optional[PathLike] = None,
    fmt: str = "tsv",
    compress: bool = False,
    nodes_fmt: Optional[str] = None,
    edges_fmt: Optional[str] = None,
    node_map: FieldMap = None,
    edge_map: FieldMap = None,
    node_defaults: Optional[Mapping[str, Any]] = None,
    edge_defaults: Optional[Mapping[str, Any]] = None,
    node_transform: Optional[Callable[[Record], Optional[Record]]] = None,
    edge_transform: Optional[Callable[[Record], Optional[Record]]] = None,
    node_columns: Optional[Sequence[str]] = None,
    edge_columns: Optional[Sequence[str]] = None,
    edge_id: Optional[Callable[[Record], str]] = None,
    id_prefix: str = DEFAULT_ID_PREFIX,
    id_fields: Optional[Sequence[str]] = None,
    overwrite_ids: bool = False,
    validator: Any = None,
    namespace: Optional[str] = None,
    index: Any = "memory",
    dedup: bool = True,
    column_sample: int = 1000,
    metadata: Optional[Mapping[str, Any]] = None,
) -> KgxGraph:
    """Build (and optionally validate) a KGX graph from node and edge lists or files.

    Args:
        nodes: Node input: iterable of mappings/pydantic models/dataclasses, a DataFrame, or
            a KGX file path.
        edges: Edge input, same kinds as ``nodes``.
        out_dir: Output directory (``nodes.<fmt>``, ``edges.<fmt>``, ``graph_metadata.json``).
        nodes_path: Explicit nodes output path (overrides ``out_dir`` naming).
        edges_path: Explicit edges output path.
        fmt: Output format, ``"tsv"`` or ``"jsonl"``.
        compress: Gzip the outputs (``.gz``) when the paths are derived from ``out_dir``.
        nodes_fmt: Input format override for a nodes path.
        edges_fmt: Input format override for an edges path.
        node_map: ``{source_field: kgx_field}`` renames for nodes (e.g. ``{"curie": "id"}``).
        edge_map: Renames for edges.
        node_defaults: Values for missing node fields (e.g. ``{"provided_by": [...]}``).
        edge_defaults: Values for missing edge fields (e.g. ``primary_knowledge_source``,
            ``knowledge_level``, ``agent_type``).
        node_transform: Optional per-node callable (after normalization); return ``None`` to
            skip the node.
        edge_transform: Optional per-edge callable (after normalization, before validation).
        node_columns: Fixed TSV node columns (inferred when omitted).
        edge_columns: Fixed TSV edge columns (inferred when omitted).
        edge_id: Callable computing an edge id (default :func:`make_edge_id`).
        id_prefix: Prefix for generated edge ids.
        id_fields: Identity fields for generated ids (see :func:`make_edge_id`).
        overwrite_ids: Regenerate ids even for edges that already have one.
        validator: A :class:`~kgxport.biolink.BiolinkValidator` (built on the Biolink Model
            or on a custom data model), ``True`` for a default one (Biolink version from
            ``KGXPORT_BIOLINK_VERSION``, default ``master``), or ``None``/``False`` to skip
            validation.
        namespace: CURIE prefix given to bare category and predicate names. Defaults to the
            validator's model namespace (``biolink``, or e.g. ``ferm`` for a data model), or
            ``biolink`` without a validator. Under a non-Biolink namespace, nodes and edges
            without a category get none (no ``biolink:NamedThing`` / ``biolink:Association``).
        index: Node index for validation: ``"memory"`` (default), ``"sqlite"`` (disk-backed,
            for very large node sets) or a :class:`~kgxport.biolink.NodeIndex` instance.
        dedup: Drop duplicate node ids and edge ids.
        column_sample: Records inspected to infer TSV columns from object inputs.
        metadata: Extra metadata merged into ``graph_metadata.json``.

    Returns:
        The written :class:`KgxGraph`.

    Raises:
        ValueError: If neither ``out_dir`` nor both explicit paths are given.
    """
    from ..biolink.profile import profile_summary
    from ..biolink.validate import BiolinkValidator, NodeIndex, SqliteNodeIndex

    if nodes_path is None or edges_path is None:
        if out_dir is None:
            raise ValueError("pass out_dir, or both nodes_path and edges_path")
        ext = fmt + (".gz" if compress else "")
        nodes_path = nodes_path or Path(out_dir) / f"nodes.{ext}"
        edges_path = edges_path or Path(out_dir) / f"edges.{ext}"
    if validator is True:
        validator = BiolinkValidator()
    elif validator is False:
        validator = None
    extra_cols = ([validator.valid_field, validator.violations_field, validator.repaired_field]
                  if validator is not None else [])
    if namespace is None:
        namespace = validator.profile.namespace if validator is not None else "biolink"

    node_index: Optional[NodeIndex] = None
    if validator is not None:
        if isinstance(index, NodeIndex):
            node_index = index
        elif index == "sqlite":
            node_index = SqliteNodeIndex()
        else:
            node_index = NodeIndex()

    seen_nodes = DigestSet()
    pre_dup_nodes = [0]

    def node_stream() -> Iterator[Record]:
        for rec in iter_source(nodes, fmt=nodes_fmt):
            rec = normalize_node(rec, node_map, node_defaults, namespace)
            if node_transform is not None:
                rec = node_transform(rec)
                if rec is None:
                    continue
            # De-duplicate *before* validation so the node index (used to check edges) holds
            # exactly the record that is written: the first one per id.
            if dedup and not seen_nodes.add_if_new(rec.get("id")):
                pre_dup_nodes[0] += 1
                continue
            yield rec

    def edge_stream() -> Iterator[Record]:
        for rec in iter_source(edges, fmt=edges_fmt):
            rec = normalize_edge(rec, edge_map, edge_defaults, namespace)
            if edge_transform is not None:
                rec = edge_transform(rec)
                if rec is None:
                    continue
            yield rec

    n_stream: Iterable[Record] = node_stream()
    e_stream: Iterable[Record] = edge_stream()
    n_cols, e_cols = None, None
    if fmt == "tsv":
        # Attributes declared by a data model always get a column, so a property that the
        # first records leave empty is not dropped from the TSV.
        node_attrs, edge_attrs = (_declared_property_names(validator.profile)
                                  if validator is not None else ([], []))
        node_extra = ["category", *(node_defaults or {}), *node_attrs] + extra_cols[:2]
        edge_extra = ["category", *(edge_defaults or {}), *edge_attrs] + extra_cols
        n_cols, n_stream = _columns_for(nodes, nodes_fmt, n_stream, CORE_NODE_COLUMNS,
                                        node_columns, node_extra, column_sample, node_map)
        e_cols, e_stream = _columns_for(edges, edges_fmt, e_stream, CORE_EDGE_COLUMNS,
                                        edge_columns, edge_extra, column_sample, edge_map)
        if "id" not in e_cols:
            e_cols.insert(0, "id")

    make_id = edge_id or (lambda r: make_edge_id(r, id_fields, id_prefix))
    try:
        with KgxWriter(nodes_path, edges_path, fmt=fmt, node_columns=n_cols,
                       edge_columns=e_cols, dedup=dedup, flush_each_batch=False) as writer:
            stream_n = (validator.annotate_nodes(n_stream, node_index)
                        if validator is not None else n_stream)
            for rec in stream_n:
                writer.write_node(rec)
            stream_e = (validator.annotate_edges(e_stream, node_index)
                        if validator is not None else e_stream)
            for rec in stream_e:
                if overwrite_ids or is_missing(rec.get("id")):
                    rec["id"] = make_id(rec)
                writer.write_edge(rec)
            counts = {"nodes": writer.n_nodes, "edges": writer.n_edges,
                      "duplicate_nodes": writer.n_duplicate_nodes + pre_dup_nodes[0],
                      "duplicate_edges": writer.n_duplicate_edges}
    finally:
        if node_index is not None and not isinstance(index, NodeIndex):
            node_index.close()

    meta: Dict[str, Any] = {
        "kgxport_version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "format": fmt,
        "nodes_file": os.path.basename(str(nodes_path)),
        "edges_file": os.path.basename(str(edges_path)),
        **counts,
    }
    if validator is not None:
        prof = validator.profile
        meta["biolink" if prof.is_biolink else "data_model"] = profile_summary(prof)
        meta["validation"] = {"policy": validator.policy,
                              "repair_reversed": validator.repair_reversed,
                              **validator.summary.to_dict()}
    meta.update(dict(metadata or {}))
    graph = KgxGraph(str(nodes_path), str(edges_path), fmt, meta)
    graph.write_metadata(Path(out_dir) / METADATA_FILE if out_dir else None)
    return graph


def validate_kgx(nodes: PathLike, edges: PathLike, out_dir: PathLike, *,
                 validator: Any = True, fmt: str = "tsv", **kwargs: Any) -> KgxGraph:
    """Validate existing KGX files, writing annotated copies to ``out_dir``.

    Existing edge ids are kept (even when ``repair_reversed`` swaps an edge), so references
    to them stay valid.

    Args:
        nodes: Input nodes file.
        edges: Input edges file.
        out_dir: Output directory for the annotated graph.
        validator: Validator (``True`` for a default one).
        fmt: Output format.
        **kwargs: Forwarded to :func:`build_kgx`.

    Returns:
        The annotated graph.
    """
    return build_kgx(nodes, edges, out_dir, validator=validator, fmt=fmt, **kwargs)


def read_metadata(path: PathLike) -> Dict[str, Any]:
    """Load a ``graph_metadata.json`` file.

    Args:
        path: Metadata file or the directory that contains it.

    Returns:
        The metadata dict.
    """
    p = Path(path)
    if p.is_dir():
        p = p / METADATA_FILE
    return json.loads(p.read_text(encoding="utf-8"))
