"""Streaming readers for KGX node/edge files.

Formats: KGX TSV (``.tsv``, multivalued cells ``|``-delimited), CSV (``.csv``), JSON Lines
(``.jsonl``), the single-file KGX JSON graph (``.json`` with ``nodes``/``edges`` arrays), and
Parquet (``.parquet``, needs the ``arrow`` extra). Any of these may be gzip-compressed
(``.gz`` suffix). Readers yield one dict per record so memory stays constant.

TSV is parsed with :mod:`csv` in ``QUOTE_NONE`` mode (KGX TSV is not quoted), which is both
faster than and more correct than a manual ``split("\\t")``.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import os
import sys
from pathlib import Path
from typing import IO, Any, Dict, Iterator, List, Optional

from .schema import PropertySchema

FORMATS = ("tsv", "csv", "jsonl", "json", "parquet")

# KGX evidence cells can be long; lift the csv module's 128 KiB default field limit.
csv.field_size_limit(min(sys.maxsize, 2**31 - 1))


def detect_format(path: "os.PathLike[str] | str") -> str:
    """Infer the KGX file format from a path's extension(s).

    Args:
        path: File path, optionally ending in ``.gz``.

    Returns:
        One of :data:`FORMATS`.

    Raises:
        ValueError: If the extension is not recognized.
    """
    name = str(path).lower()
    if name.endswith(".gz"):
        name = name[:-3]
    for ext, fmt in ((".tsv", "tsv"), (".txt", "tsv"), (".csv", "csv"), (".jsonl", "jsonl"),
                     (".ndjson", "jsonl"), (".json", "json"), (".parquet", "parquet")):
        if name.endswith(ext):
            return fmt
    raise ValueError(f"cannot infer KGX format from {path!s}; pass fmt=")


def open_text(path: "os.PathLike[str] | str", mode: str = "r") -> IO[str]:
    """Open a (possibly gzip-compressed) text file as UTF-8.

    Args:
        path: File path; ``.gz`` files are transparently (de)compressed.
        mode: ``"r"``, ``"w"`` or ``"a"``.

    Returns:
        A text file handle.
    """
    if str(path).endswith(".gz"):
        return io.TextIOWrapper(gzip.open(path, mode + "b"), encoding="utf-8", newline="")
    return open(path, mode, encoding="utf-8", newline="")


def read_columns(path: "os.PathLike[str] | str", fmt: Optional[str] = None,
                 sample: int = 1) -> List[str]:
    """Return the column names of a KGX file.

    For TSV/CSV this is the header; for JSON formats the union of the keys of the first
    ``sample`` records, in first-seen order.

    Args:
        path: File path.
        fmt: Format override.
        sample: Number of records to inspect for keyed formats.

    Returns:
        The column names (empty for an empty file).
    """
    fmt = fmt or detect_format(path)
    if fmt in ("tsv", "csv"):
        with open_text(path) as fh:
            reader = _reader(fh, fmt)
            return next(reader, [])
    cols: Dict[str, None] = {}
    for i, rec in enumerate(read_records(path, fmt=fmt)):
        if i >= sample:
            break
        cols.update(dict.fromkeys(rec))
    return list(cols)


def _reader(fh: IO[str], fmt: str):
    """Build a csv reader for KGX TSV (unquoted) or CSV (RFC 4180).

    Args:
        fh: Open text handle.
        fmt: ``"tsv"`` or ``"csv"``.

    Returns:
        A ``csv.reader``.
    """
    if fmt == "tsv":
        return csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE)
    return csv.reader(fh)


def read_records(path: "os.PathLike[str] | str", fmt: Optional[str] = None,
                 part: Optional[str] = None,
                 schema: Optional[PropertySchema] = None) -> Iterator[Dict[str, Any]]:
    """Stream records from a KGX file.

    TSV/CSV values are returned as text unless a ``schema`` is given, in which case each
    record is cast with :meth:`PropertySchema.cast_record` (lists split, numbers parsed).
    Empty TSV cells are dropped from the record (KGX treats them as absent).

    Args:
        path: File path.
        fmt: Format override (inferred from the extension when omitted).
        part: For single-file KGX JSON, ``"nodes"`` or ``"edges"``; when omitted the file's
            name decides (``*edges*`` -> edges, otherwise nodes).
        schema: Optional schema used to type the values.

    Yields:
        One dict per record.
    """
    fmt = fmt or detect_format(path)
    if fmt not in FORMATS:
        raise ValueError(f"unsupported KGX format {fmt!r}; use one of {FORMATS}")
    cast = schema.cast_record if schema is not None else None
    if fmt in ("tsv", "csv"):
        with open_text(path) as fh:
            reader = _reader(fh, fmt)
            header = next(reader, None)
            if header is None:
                return
            n = len(header)
            for row in reader:
                if not row or (len(row) == 1 and not row[0].strip()):
                    continue
                if len(row) < n:
                    row = row + [""] * (n - len(row))
                rec = {k: v for k, v in zip(header, row)
                       if v != "" or (schema is not None and k in schema.types)}
                yield cast(rec) if cast else rec
    elif fmt == "jsonl":
        with open_text(path) as fh:
            for line in fh:
                if line.strip():
                    rec = json.loads(line)
                    yield cast(rec) if cast else rec
    elif fmt == "json":
        key = part or ("edges" if "edge" in Path(str(path)).name.lower() else "nodes")
        with open_text(path) as fh:
            data = json.load(fh)
        for rec in data.get(key, []):
            yield cast(rec) if cast else rec
    else:  # parquet
        try:
            import pyarrow.parquet as pq  # type: ignore
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise ImportError("reading Parquet needs the 'arrow' extra: "
                              "pip install 'kgxport[arrow]'") from exc
        pf = pq.ParquetFile(str(path))  # pragma: no cover - optional dependency
        for batch in pf.iter_batches():  # pragma: no cover
            for rec in batch.to_pylist():
                yield cast(rec) if cast else rec


def count_records(path: "os.PathLike[str] | str", fmt: Optional[str] = None) -> int:
    """Count the records of a KGX file without parsing values.

    Args:
        path: File path.
        fmt: Format override.

    Returns:
        The number of non-empty records.
    """
    fmt = fmt or detect_format(path)
    if fmt in ("tsv", "jsonl"):
        with open_text(path) as fh:
            n = sum(1 for line in fh if line.strip())
        return max(0, n - 1) if fmt == "tsv" else n
    return sum(1 for _ in read_records(path, fmt=fmt))
