"""Coercion of user inputs (objects, DataFrames, file paths) into plain record dicts.

Everything downstream of this module works on one ``dict`` per node/edge, streamed, so
memory stays flat regardless of graph size. Supported inputs:

* an iterable of ``Mapping`` objects, pydantic v1/v2 models, dataclasses, or objects
  exposing ``to_dict()``/``_asdict()``;
* a pandas or polars ``DataFrame`` (streamed row-by-row, no full copy);
* a ``str``/``os.PathLike`` pointing to a KGX file (``.tsv``, ``.csv``, ``.jsonl``,
  ``.json`` — the KGX ``{"nodes": [...], "edges": [...]}`` form — or ``.parquet``), read by
  :mod:`kgxport.kgx.io`.
"""

from __future__ import annotations

import dataclasses
import os
from typing import Any, Callable, Dict, Iterable, Iterator, Mapping, Optional

Record = Dict[str, Any]
#: A callable renaming/transforming fields, or a ``{source_field: kgx_field}`` mapping.
FieldMap = Optional[Mapping[str, str]]


def to_record(obj: Any) -> Record:
    """Convert one node/edge object into a fresh, mutable ``dict``.

    Args:
        obj: A mapping, pydantic model, dataclass instance, or an object with
            ``to_dict()``/``_asdict()``.

    Returns:
        A new dict (the input is never mutated).

    Raises:
        TypeError: If the object type is not supported.
    """
    if isinstance(obj, Mapping):
        return dict(obj)
    dump = getattr(obj, "model_dump", None)  # pydantic v2
    if callable(dump):
        return dump()
    legacy = getattr(obj, "dict", None)  # pydantic v1
    if callable(legacy) and hasattr(obj, "__fields__"):
        return legacy()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    for attr in ("to_dict", "_asdict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            return dict(fn())
    raise TypeError(f"cannot convert {type(obj).__name__} to a record; pass mappings, "
                    "pydantic models, dataclasses or a file path")


def is_path(source: Any) -> bool:
    """Whether ``source`` should be treated as a file path.

    Args:
        source: Candidate input.

    Returns:
        True for ``str`` and ``os.PathLike`` values.
    """
    return isinstance(source, (str, os.PathLike))


def _iter_dataframe(df: Any) -> Iterator[Record]:
    """Stream rows of a pandas/polars DataFrame as dicts without materializing a copy.

    Args:
        df: A pandas or polars DataFrame.

    Yields:
        One dict per row.
    """
    if hasattr(df, "iter_rows"):  # polars
        yield from df.iter_rows(named=True)
        return
    cols = [str(c) for c in df.columns]
    for row in df.itertuples(index=False, name=None):
        yield dict(zip(cols, row))


def iter_source(source: Any, *, fmt: Optional[str] = None) -> Iterator[Record]:
    """Stream records from any supported input.

    Args:
        source: Iterable of objects, a DataFrame, or a file path.
        fmt: Force the file format for path inputs (``"tsv"``, ``"csv"``, ``"jsonl"``,
            ``"json"``, ``"parquet"``); inferred from the extension when omitted.

    Yields:
        One fresh record dict per node/edge.
    """
    if source is None:
        return
    if is_path(source):
        from .kgx.io import read_records  # local import: avoids a cycle

        yield from read_records(source, fmt=fmt)
        return
    if hasattr(source, "itertuples") or hasattr(source, "iter_rows"):
        yield from _iter_dataframe(source)
        return
    for obj in source:
        yield to_record(obj)


def apply_field_map(rec: Record, field_map: FieldMap) -> Record:
    """Rename fields of a record in place according to ``field_map``.

    Args:
        rec: The record to modify.
        field_map: ``{source_name: target_name}``; ``None`` is a no-op.

    Returns:
        The same record, for chaining.
    """
    if field_map:
        for src, dst in field_map.items():
            if src in rec and src != dst:
                rec[dst] = rec.pop(src)
    return rec


def mapped(source: Iterable[Record], transform: Optional[Callable[[Record], Optional[Record]]]
           ) -> Iterator[Record]:
    """Apply an optional per-record transform, skipping records it maps to ``None``.

    Args:
        source: Records to transform.
        transform: Callable returning the transformed record or ``None`` to skip it.

    Yields:
        The transformed records.
    """
    if transform is None:
        yield from source
        return
    for rec in source:
        out = transform(rec)
        if out is not None:
            yield out
