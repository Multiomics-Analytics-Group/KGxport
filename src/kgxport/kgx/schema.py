"""Property typing shared by the KGX readers and every database loader.

A :class:`PropertySchema` maps a column name to one of the scalar types ``str``, ``int``,
``float``, ``bool``, optionally multivalued (``"str[]"``, ``"float[]"``, ...). Types are
resolved, highest priority first, from:

1. explicit overrides passed by the caller;
2. the Biolink profile's slot ranges and ``multivalued`` flags (when a profile is given);
3. kgxport's KGX defaults (``category`` is ``str[]``, ``negated`` is ``bool``, ...);
4. a sniff of sample values for any column still unknown.

This replaces hand-kept type tables, so every column reaches the database with a usable
type: a ``speculated`` flag stays a boolean and a ``calibrated_confidence`` stays a float.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, Optional

from .encode import (KGX_BOOL_FIELDS, KGX_LIST_FIELDS, LIST_DELIMITER, is_missing, parse_bool,
                     to_list)

if TYPE_CHECKING:  # pragma: no cover
    from ..biolink.profile import BiolinkProfile

logger = logging.getLogger(__name__)

SCALAR_TYPES = ("str", "int", "float", "bool")

#: Numeric/boolean columns kgxport knows about regardless of the Biolink profile.
_DEFAULT_TYPES: Dict[str, str] = {
    **{f: "str[]" for f in KGX_LIST_FIELDS},
    **{f: "bool" for f in KGX_BOOL_FIELDS},
}


def _split(type_name: str) -> tuple:
    """Split ``"float[]"`` into ``("float", True)``.

    Args:
        type_name: A schema type name.

    Returns:
        ``(scalar_type, is_list)``.
    """
    if type_name.endswith("[]"):
        return type_name[:-2], True
    return type_name, False


def _cast_scalar(scalar: str, value: Any) -> Any:
    """Cast one value to ``scalar`` type, returning ``None`` when it cannot be cast.

    Args:
        scalar: ``"str"``, ``"int"``, ``"float"`` or ``"bool"``.
        value: The raw value.

    Returns:
        The cast value or ``None``.
    """
    if is_missing(value):
        return None
    if scalar == "bool":
        return parse_bool(value)
    if scalar == "float":
        if isinstance(value, bool):
            return float(value)
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if scalar == "int":
        if isinstance(value, bool):
            return int(value)
        try:
            return int(value)
        except (TypeError, ValueError):
            try:
                f = float(value)
                return int(f) if f.is_integer() else None
            except (TypeError, ValueError):
                return None
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _sniff_scalar(value: Any) -> Optional[str]:
    """Guess the scalar type of one value.

    Args:
        value: A Python value or TSV text.

    Returns:
        ``"bool"``, ``"int"``, ``"float"``, ``"str"`` or ``None`` when missing.
    """
    if is_missing(value):
        return None
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    s = str(value).strip()
    if s.lower() in ("true", "false"):
        return "bool"
    if len(s) > 1 and s[0] == "0" and s[1].isdigit():
        return "str"  # leading zeros are identifiers ("007"), not numbers
    try:
        int(s)
        return "int"
    except ValueError:
        pass
    try:
        float(s)
        return "float"
    except ValueError:
        return "str"


_WIDEN = {("int", "float"): "float", ("float", "int"): "float"}


class PropertySchema:
    """Column-name -> type mapping with casting helpers.

    Args:
        types: Explicit ``{column: type}`` overrides (``"str"``, ``"int"``, ``"float"``,
            ``"bool"``, optionally suffixed with ``[]``).
        profile: Optional Biolink profile whose slot ranges supply types.

    Example:
        >>> s = PropertySchema({"score": "float"})
        >>> s.cast("score", "0.5"), s.cast("category", "biolink:Drug|biolink:ChemicalEntity")
        (0.5, ['biolink:Drug', 'biolink:ChemicalEntity'])
    """

    def __init__(self, types: Optional[Mapping[str, str]] = None,
                 profile: Optional["BiolinkProfile"] = None) -> None:
        """Build the schema from defaults, the profile, then explicit overrides."""
        merged: Dict[str, str] = dict(_DEFAULT_TYPES)
        if profile is not None:
            for name, info in profile.slot_types.items():
                if name in ("id", "subject", "object", "predicate"):
                    continue
                merged[name] = info
            merged.update({f: "str[]" for f in KGX_LIST_FIELDS})
            merged.update({f: "bool" for f in KGX_BOOL_FIELDS})
        for col, t in (types or {}).items():
            scalar, _ = _split(t)
            if scalar not in SCALAR_TYPES:
                raise ValueError(f"unknown type {t!r} for column {col!r}")
            merged[col] = t
        self.types: Dict[str, str] = merged
        self._explicit = set((types or {}).keys())
        self._inferred: set = set()
        self._warned: set = set()

    # ------------------------------------------------------------------ queries
    def type_of(self, column: str) -> str:
        """Return the type of ``column`` (``"str"`` when unknown).

        Args:
            column: Column name.

        Returns:
            The type name.
        """
        return self.types.get(column, "str")

    def knows(self, column: str) -> bool:
        """Whether ``column`` has a declared (non-default) type.

        Args:
            column: Column name.

        Returns:
            True if typed by override, profile or KGX defaults.
        """
        return column in self.types

    def is_list(self, column: str) -> bool:
        """Whether ``column`` is multivalued.

        Args:
            column: Column name.

        Returns:
            True for ``...[]`` types.
        """
        return _split(self.type_of(column))[1]

    # ------------------------------------------------------------------ casting
    def cast(self, column: str, value: Any, delimiter: str = LIST_DELIMITER) -> Any:
        """Cast a raw value (Python object or TSV text) to the column's type.

        Args:
            column: Column name.
            value: Raw value.
            delimiter: Multivalue separator for text input.

        Returns:
            The typed value; lists for multivalued columns; ``None`` for missing values.
        """
        scalar, is_list = _split(self.type_of(column))
        if is_list:
            raw = to_list(value, delimiter)
            out = [_cast_scalar(scalar, v) for v in raw]
            if len([v for v in out if v is not None]) < len(raw):
                self._cast_failed(column, value)
                if column in self._inferred:
                    return [str(v) for v in raw]
            return [v for v in out if v is not None]
        if isinstance(value, (list, tuple)):  # a list in a scalar column: keep first value
            value = value[0] if value else None
        out = _cast_scalar(scalar, value)
        if out is None and not is_missing(value):
            self._cast_failed(column, value)
            if column in self._inferred:  # a sniffed type was too narrow: keep the text
                return str(value)
        return out

    def _cast_failed(self, column: str, value: Any) -> None:
        """Log (once per column) that a value did not fit the column's type.

        Args:
            column: Column name.
            value: The offending value.
        """
        if column not in self._warned:
            self._warned.add(column)
            logger.warning("value %r of column %r does not fit type %s; %s", value, column,
                           self.type_of(column),
                           "kept as text" if column in self._inferred else "dropped")

    def cast_record(self, rec: Mapping[str, Any]) -> Dict[str, Any]:
        """Cast every field of a record.

        Args:
            rec: The record.

        Returns:
            A new typed dict.
        """
        return {k: self.cast(k, v) for k, v in rec.items()}

    # ------------------------------------------------------------------ inference
    def infer(self, records: Iterable[Mapping[str, Any]],
              limit: Optional[int] = 1000) -> "PropertySchema":
        """Type columns that are still unknown by sniffing sample records.

        Python ``list`` values make a column multivalued; scalar types widen ``int`` ->
        ``float`` and anything else mixed -> ``str``. Columns the schema already knows are
        not changed.

        Args:
            records: Sample records (only the first ``limit`` are read).
            limit: Maximum number of records to inspect (``None`` = all).

        Returns:
            ``self``, for chaining.
        """
        seen: Dict[str, Optional[str]] = {}
        lists: set = set()
        for i, rec in enumerate(records):
            if limit is not None and i >= limit:
                break
            for col, val in rec.items():
                if col in self.types:
                    continue
                if isinstance(val, (list, tuple, set)):
                    lists.add(col)
                    vals = list(val)
                else:
                    vals = [val]
                for v in vals:
                    t = _sniff_scalar(v)
                    if t is None:
                        seen.setdefault(col, None)
                        continue
                    prev = seen.get(col)
                    if prev is None or prev == t:
                        seen[col] = t
                    else:
                        seen[col] = _WIDEN.get((prev, t), "str")
        for col, t in seen.items():
            scalar = t or "str"
            self.types[col] = scalar + ("[]" if col in lists else "")
            self._inferred.add(col)
        return self

    def copy(self) -> "PropertySchema":
        """Return an independent copy.

        Returns:
            The copied schema.
        """
        clone = PropertySchema.__new__(PropertySchema)
        clone.types = dict(self.types)
        clone._explicit = set(self._explicit)
        clone._inferred = set(self._inferred)
        clone._warned = set()
        return clone
