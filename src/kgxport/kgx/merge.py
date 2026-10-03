"""Streaming merge of KGX shards produced by parallel workers.

Shards are concatenated line-by-line (no parsing beyond the key column), optionally
de-duplicated by a key column with a compact :class:`~kgxport.dedup.DigestSet`. When even the
digest set of edge ids is too large for memory, ``dedup="external"`` hands the job to the
system ``sort`` (TSV only), which spills to disk.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Union

from ..dedup import DigestSet
from .io import detect_format, open_text

DedupMode = Union[bool, str]


def _merge_tsv(paths: Sequence[str], out_path: str, key: str, dedup: bool) -> int:
    """Concatenate TSV shards that share a header, optionally de-duplicating on ``key``.

    Args:
        paths: Shard paths (missing files are skipped).
        out_path: Output path.
        key: Key column for de-duplication.
        dedup: Whether to de-duplicate.

    Returns:
        Records written.

    Raises:
        ValueError: If shard headers differ or the key column is absent.
    """
    seen = DigestSet()
    written = 0
    header: Optional[str] = None
    key_idx = -1
    with open_text(out_path, "w") as out:
        for path in paths:
            if not os.path.exists(path):
                continue
            with open_text(path) as fh:
                file_header = fh.readline().rstrip("\r\n")
                if not file_header:
                    continue
                if header is None:
                    header = file_header
                    cols = header.split("\t")
                    if dedup:
                        if key not in cols:
                            raise ValueError(f"dedup key {key!r} not in header of {path}")
                        key_idx = cols.index(key)
                    out.write(header + "\n")
                elif file_header != header:
                    raise ValueError(f"shard {path} has a different header; cannot merge")
                for line in fh:
                    if not line.strip():
                        continue
                    if dedup:
                        parts = line.rstrip("\r\n").split("\t")
                        k = parts[key_idx] if key_idx < len(parts) else ""
                        if not seen.add_if_new(k):
                            continue
                    out.write(line if line.endswith("\n") else line + "\n")
                    written += 1
    return written


def _merge_jsonl(paths: Sequence[str], out_path: str, key: str, dedup: bool) -> int:
    """Concatenate JSON Lines shards, optionally de-duplicating on ``key``.

    Args:
        paths: Shard paths (missing files are skipped).
        out_path: Output path.
        key: Field used as the de-duplication key.
        dedup: Whether to de-duplicate.

    Returns:
        Records written.
    """
    seen = DigestSet()
    written = 0
    with open_text(out_path, "w") as out:
        for path in paths:
            if not os.path.exists(path):
                continue
            with open_text(path) as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    if dedup and not seen.add_if_new(json.loads(line).get(key)):
                        continue
                    out.write(line if line.endswith("\n") else line + "\n")
                    written += 1
    return written


def _external_dedup_tsv(path: str, key: str) -> int:
    """De-duplicate a TSV file in place on ``key`` with the system ``sort`` (disk-backed).

    Keeps the first occurrence per key in sorted order (``sort -u`` semantics); the header
    is preserved. Row order is not preserved.

    Args:
        path: TSV file to de-duplicate (uncompressed).
        key: Key column.

    Returns:
        Records remaining.

    Raises:
        RuntimeError: If ``sort`` is unavailable.
    """
    if shutil.which("sort") is None:  # pragma: no cover - platform dependent
        raise RuntimeError("dedup='external' needs the system 'sort' command")
    with open(path, encoding="utf-8") as fh:
        header = fh.readline()
    idx = header.rstrip("\r\n").split("\t").index(key) + 1
    tmp_body = tempfile.NamedTemporaryFile("w", delete=False, suffix=".tsv",
                                           dir=os.path.dirname(path) or ".")
    tmp_body.close()
    env = dict(os.environ, LC_ALL="C")
    with open(tmp_body.name, "w", encoding="utf-8") as out:
        tail = subprocess.Popen(["tail", "-n", "+2", path], stdout=subprocess.PIPE)
        subprocess.run(["sort", "-t", "\t", "-k", f"{idx},{idx}", "-u"], stdin=tail.stdout,
                       stdout=out, env=env, check=True)
        tail.wait()
    n = 0
    with open(path, "w", encoding="utf-8") as out, open(tmp_body.name, encoding="utf-8") as fh:
        out.write(header)
        for line in fh:
            out.write(line)
            n += 1
    os.unlink(tmp_body.name)
    return n


def merge_files(paths: Sequence[Union[str, os.PathLike]], out_path: Union[str, os.PathLike],
                fmt: Optional[str] = None, key: str = "id", dedup: DedupMode = True) -> int:
    """Merge shard files of one kind (nodes *or* edges) into ``out_path``.

    Args:
        paths: Shard paths; missing shards (e.g. a worker that never started) are skipped.
        out_path: Output path.
        fmt: ``"tsv"`` or ``"jsonl"`` (inferred from ``out_path`` when omitted).
        key: De-duplication key column/field.
        dedup: ``True`` (in-memory digest set), ``False``, or ``"external"`` (TSV only;
            system ``sort``, for key sets that do not fit in memory).

    Returns:
        Records written.

    Raises:
        ValueError: For unsupported format/dedup combinations.
    """
    fmt = fmt or detect_format(out_path)
    str_paths = [str(p) for p in paths]
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    if dedup == "external":
        if fmt != "tsv" or str(out_path).endswith(".gz"):
            raise ValueError("dedup='external' supports uncompressed TSV only")
        _merge_tsv(str_paths, str(out_path), key, dedup=False)
        return _external_dedup_tsv(str(out_path), key)
    if fmt == "tsv":
        return _merge_tsv(str_paths, str(out_path), key, bool(dedup))
    if fmt == "jsonl":
        return _merge_jsonl(str_paths, str(out_path), key, bool(dedup))
    raise ValueError(f"cannot merge format {fmt!r}; use 'tsv' or 'jsonl'")


def merge_shards(node_shards: Sequence[Union[str, os.PathLike]],
                 edge_shards: Sequence[Union[str, os.PathLike]],
                 out_nodes: Union[str, os.PathLike], out_edges: Union[str, os.PathLike],
                 fmt: Optional[str] = None, dedup_nodes: DedupMode = True,
                 dedup_edges: DedupMode = True, node_key: str = "id",
                 edge_key: str = "id") -> Dict[str, int]:
    """Merge per-worker node/edge shards into one KGX file pair (streaming).

    Args:
        node_shards: Node shard paths.
        edge_shards: Edge shard paths.
        out_nodes: Merged nodes path.
        out_edges: Merged edges path.
        fmt: ``"tsv"`` or ``"jsonl"`` (inferred from the output paths when omitted).
        dedup_nodes: Node de-duplication mode (see :func:`merge_files`).
        dedup_edges: Edge de-duplication mode.
        node_key: Node key column.
        edge_key: Edge key column.

    Returns:
        ``{"nodes": n, "edges": m}`` records written.
    """
    n = merge_files(node_shards, out_nodes, fmt, node_key, dedup_nodes)
    e = merge_files(edge_shards, out_edges, fmt, edge_key, dedup_edges)
    return {"nodes": n, "edges": e}


def list_shards(directory: Union[str, os.PathLike], pattern: str) -> List[str]:
    """List shard files in ``directory`` matching a glob ``pattern``, sorted.

    Args:
        directory: Directory to search.
        pattern: Glob, e.g. ``"nodes.*.tsv"``.

    Returns:
        Sorted shard paths.
    """
    return sorted(str(p) for p in Path(directory).glob(pattern))
