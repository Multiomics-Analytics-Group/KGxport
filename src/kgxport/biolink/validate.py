"""Soft (annotating) validation of KGX node and edge records against Biolink or a data model.

The validator checks records against a :class:`~kgxport.biolink.profile.BiolinkProfile`: the
Biolink Model by default, or a custom graph data model compiled with
:func:`kgxport.datamodel.load_data_model` (then triple signatures and the properties each node
and edge type declares are checked too). It never silently loses data. By default
(``policy="annotate"``) every record is kept and annotated with:

``data_model_valid``
    ``True`` when the record has no *error*-level violation.
``data_model_violations``
    The sorted list of :class:`~kgxport.biolink.codes.Violation` codes found (warnings
    included), e.g. ``["range_violation"]``.
``data_model_repaired``
    ``"reversed"`` when ``repair_reversed=True`` swapped subject and object because only the
    swapped orientation satisfies the predicate's domain/range (absent otherwise).

This lets downstream users decide how strict to be — at query time (``WHERE
r.data_model_valid``), at load time (``only_valid=True``), or at build time (``policy="drop"``)
— instead of losing knowledge to gaps in Biolink's domain/range coverage.

Performance: the per-edge work is a handful of dict lookups. Categories are reduced to
ancestor bitmasks (see :class:`~kgxport.biolink.profile.BiolinkProfile`) and the verdict for a
``(predicate, subject mask, object mask)`` combination is memoized, so millions of edges
repeating a few thousand distinct combinations cost one lookup each.
"""

from __future__ import annotations

import re
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import (Any, Dict, Iterable, Iterator, List, Mapping, MutableMapping, Optional,
                    Sequence, Tuple)

from ..kgx.encode import is_missing, to_list
from .codes import DEFAULT_SEVERITY, Severity, Violation
from .profile import BiolinkProfile, PropertySpec, load_profile

POLICIES = ("annotate", "drop", "raise")
#: Edge properties KGX/Biolink require (``id`` is assigned by the builder after validation).
DEFAULT_REQUIRED_EDGE_FIELDS = ("subject", "predicate", "object", "knowledge_level",
                                "agent_type", "primary_knowledge_source")
#: Edge properties required under a custom data model (the Translator provenance fields are
#: Biolink conventions; a model can require its own properties per edge type).
DATA_MODEL_REQUIRED_EDGE_FIELDS = ("subject", "predicate", "object")
DEFAULT_REQUIRED_NODE_FIELDS = ("id", "category")

_INT_RE = re.compile(r"^[-+]?\d+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?"
                          r"(Z|[+-]\d{2}:?\d{2})?$")
_BOOL_TEXT = frozenset({"true", "false", "1", "0", "yes", "no", "t", "f", "y", "n"})


def _scalar_conforms(value: Any, type_name: str) -> bool:
    """Whether one value fits a canonical data-model property type.

    Text that parses as the type is accepted (KGX TSV cells are text until loaded).

    Args:
        value: The value.
        type_name: One of :data:`~kgxport.biolink.profile.PROPERTY_TYPES`.

    Returns:
        True if the value fits.
    """
    if type_name == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        if isinstance(value, float):
            return value.is_integer()
        return bool(_INT_RE.match(str(value).strip()))
    if type_name == "float":
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            return True
        try:
            float(str(value).strip())
            return True
        except ValueError:
            return False
    if type_name == "boolean":
        return isinstance(value, bool) or str(value).strip().lower() in _BOOL_TEXT
    if type_name in ("date", "datetime"):
        import datetime as _dt
        if isinstance(value, _dt.date):
            return True
        text = str(value).strip()
        return bool(_DATE_RE.match(text) or (type_name == "datetime"
                                             and _DATETIME_RE.match(text)))
    return True  # string, list, any


def _out_of_range(value: Any, spec: PropertySpec) -> bool:
    """Whether a (possibly multivalued) numeric value falls outside ``minimum``/``maximum``.

    Values that are not numbers are left to the type check.

    Args:
        value: The property value (a list is checked element-wise).
        spec: The declaration.

    Returns:
        True if any element is below ``spec.minimum`` or above ``spec.maximum``.
    """
    if spec.minimum is None and spec.maximum is None:
        return False
    values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    for v in values:
        if is_missing(v) or isinstance(v, bool):
            continue
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if (spec.minimum is not None and x < spec.minimum) or \
                (spec.maximum is not None and x > spec.maximum):
            return True
    return False


def _value_conforms(value: Any, spec: PropertySpec) -> bool:
    """Whether a (possibly multivalued) property value fits its declared type.

    Args:
        value: The property value (a list is checked element-wise).
        spec: The declaration.

    Returns:
        True if every element fits.
    """
    if spec.type in ("string", "list", "any"):
        return True
    values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    return all(_scalar_conforms(v, spec.type) for v in values if not is_missing(v))

Record = MutableMapping[str, Any]
Categories = Tuple[str, ...]


class BiolinkValidationError(ValueError):
    """Raised under ``policy="raise"`` for the first invalid record.

    Attributes:
        record: The offending record.
        violations: Its violation codes.
    """

    def __init__(self, message: str, record: Mapping[str, Any], violations: Sequence[str]):
        """Store the record and codes."""
        super().__init__(message)
        self.record = record
        self.violations = list(violations)


@dataclass
class ValidationSummary:
    """Counts accumulated by a validator (merge summaries from parallel shards with ``+``).

    Attributes:
        nodes: Nodes checked.
        nodes_invalid: Nodes with an error-level violation.
        edges: Edges checked.
        edges_invalid: Edges with an error-level violation (after any repair).
        edges_dropped: Edges removed under ``policy="drop"``.
        edges_repaired: Edges whose orientation was repaired.
        node_violations: Count per node violation code.
        edge_violations: Count per edge violation code.
    """

    nodes: int = 0
    nodes_invalid: int = 0
    edges: int = 0
    edges_invalid: int = 0
    edges_dropped: int = 0
    edges_repaired: int = 0
    node_violations: Counter = field(default_factory=Counter)
    edge_violations: Counter = field(default_factory=Counter)

    def __add__(self, other: "ValidationSummary") -> "ValidationSummary":
        """Combine two summaries.

        Args:
            other: The summary to add.

        Returns:
            A new summary with summed counts.
        """
        return ValidationSummary(
            self.nodes + other.nodes, self.nodes_invalid + other.nodes_invalid,
            self.edges + other.edges, self.edges_invalid + other.edges_invalid,
            self.edges_dropped + other.edges_dropped, self.edges_repaired + other.edges_repaired,
            self.node_violations + other.node_violations,
            self.edge_violations + other.edge_violations)

    def to_dict(self) -> Dict[str, Any]:
        """JSON-compatible representation.

        Returns:
            The summary as plain data.
        """
        return {"nodes": self.nodes, "nodes_invalid": self.nodes_invalid,
                "edges": self.edges, "edges_invalid": self.edges_invalid,
                "edges_dropped": self.edges_dropped, "edges_repaired": self.edges_repaired,
                "node_violations": dict(sorted(self.node_violations.items())),
                "edge_violations": dict(sorted(self.edge_violations.items()))}


# ---------------------------------------------------------------------- node indexes
class NodeIndex:
    """Maps node ids to their category tuples (needed to check edge domain/range).

    Category tuples are interned, so millions of nodes sharing a few hundred category
    combinations store one small int each plus the id string.
    """

    def __init__(self) -> None:
        """Create an empty in-memory index."""
        self._combo_id: Dict[Categories, int] = {}
        self._combos: List[Categories] = []
        self._ids: Dict[str, int] = {}

    def _intern(self, categories: Categories) -> int:
        """Return the combo number for a category tuple, adding it if new.

        Args:
            categories: The categories.

        Returns:
            The combo number.
        """
        n = self._combo_id.get(categories)
        if n is None:
            n = self._combo_id[categories] = len(self._combos)
            self._combos.append(categories)
        return n

    def add(self, node_id: str, categories: Categories) -> None:
        """Record a node.

        The first record per id wins (matching the writers' de-duplication).

        Args:
            node_id: Node id.
            categories: Its categories.
        """
        if node_id not in self._ids:
            self._ids[node_id] = self._intern(categories)

    def get(self, node_id: Any) -> Optional[Categories]:
        """Return a node's categories, or ``None`` if the node is unknown.

        Args:
            node_id: Node id.

        Returns:
            The categories or ``None``.
        """
        n = self._ids.get(node_id)
        return None if n is None else self._combos[n]

    def __len__(self) -> int:
        """Number of indexed nodes."""
        return len(self._ids)

    def close(self) -> None:
        """Release resources (no-op for the in-memory index)."""


class SqliteNodeIndex(NodeIndex):
    """Disk-backed :class:`NodeIndex` for node sets too large for memory (~50M+ nodes).

    Args:
        path: SQLite file path; a temporary file is used (and deleted on close) when omitted.
        batch: Number of inserts buffered per transaction.
    """

    def __init__(self, path: Optional[str] = None, batch: int = 50_000) -> None:
        """Open (and create) the index database."""
        super().__init__()
        self._tmp = None
        if path is None:
            self._tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
            path = self._tmp.name
            self._tmp.close()
        self._path = path
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA journal_mode=OFF")
        self._db.execute("PRAGMA synchronous=OFF")
        self._db.execute("CREATE TABLE IF NOT EXISTS n (id TEXT PRIMARY KEY, c INTEGER)")
        self._pending: List[Tuple[str, int]] = []
        self._batch = batch
        self._count = 0

    def add(self, node_id: str, categories: Categories) -> None:
        """Buffer one node for insertion.

        Args:
            node_id: Node id.
            categories: Its categories.
        """
        self._pending.append((node_id, self._intern(categories)))
        self._count += 1
        if len(self._pending) >= self._batch:
            self._flush()

    def _flush(self) -> None:
        """Insert buffered nodes in one transaction."""
        if self._pending:
            with self._db:
                self._db.executemany("INSERT OR IGNORE INTO n VALUES (?, ?)", self._pending)
            self._pending.clear()

    def get(self, node_id: Any) -> Optional[Categories]:
        """Look a node up (flushing pending inserts first).

        Args:
            node_id: Node id.

        Returns:
            The categories or ``None``.
        """
        if self._pending:
            self._flush()
        row = self._db.execute("SELECT c FROM n WHERE id = ?", (str(node_id),)).fetchone()
        return None if row is None else self._combos[row[0]]

    def __len__(self) -> int:
        """Number of nodes added (including duplicates replaced)."""
        return self._count

    def close(self) -> None:
        """Close the database and delete a temporary file."""
        import os

        self._db.close()
        if self._tmp is not None and os.path.exists(self._path):
            os.unlink(self._path)


# ---------------------------------------------------------------------- validator
def _swap_directional_qualifiers(rec: Record) -> None:
    """Swap ``subject_*`` / ``object_*`` properties after reversing an edge (in place).

    Biolink qualifiers such as ``subject_aspect_qualifier`` / ``object_aspect_qualifier``
    describe a specific endpoint, so they must follow it when subject and object are swapped.

    Args:
        rec: The (already reversed) edge record.
    """
    suffixes = {k[len("subject_"):] for k in rec if k.startswith("subject_")}
    suffixes |= {k[len("object_"):] for k in rec if k.startswith("object_")}
    for suffix in suffixes:
        s_key, o_key = "subject_" + suffix, "object_" + suffix
        s_val, o_val = rec.pop(s_key, None), rec.pop(o_key, None)
        if o_val is not None:
            rec[s_key] = o_val
        if s_val is not None:
            rec[o_key] = s_val


@dataclass(frozen=True)
class TripleVerdict:
    """Memoized result of checking one (predicate, subject, object) combination.

    Attributes:
        codes: Violation codes for the asserted orientation.
        reversible: Whether swapping subject/object would clear all domain/range codes.
    """

    codes: Tuple[str, ...]
    reversible: bool = False


class BiolinkValidator:
    """Annotate KGX records with their conformance to Biolink or a data model (soft by default).

    Args:
        profile: A compiled profile. When omitted, :func:`~kgxport.biolink.profile.
            load_profile` resolves ``version`` (default ``KGXPORT_BIOLINK_VERSION`` /
            ``master``) on first use.
        version: Biolink reference used when ``profile`` is omitted.
        policy: ``"annotate"`` (keep everything, default), ``"drop"`` (remove invalid
            edges; nodes are always kept and annotated) or ``"raise"``.
        repair_reversed: Swap subject/object when only the swapped orientation satisfies the
            predicate's domain/range (sets ``data_model_repaired="reversed"``).
        severity: Per-code severity overrides, e.g. ``{"invalid_curie_prefix": "error"}``.
        check_qualifiers: Flag ``*_qualifier`` properties that are not Biolink qualifiers.
        check_prefixes: Flag node ids whose prefix is not preferred for their category.
        check_enums: Flag enum-ranged values (``knowledge_level``, ``agent_type``) outside
            their Biolink enum.
        check_properties: Check the properties a data model declares per node/edge type
            (``missing_required``, ``invalid_value``, ``invalid_type``). Biolink profiles
            declare none, so this only matters for custom data models.
        required_edge_fields: Edge properties that must be present. Default: the KGX/Biolink
            set (``subject``, ``predicate``, ``object``, ``knowledge_level``, ``agent_type``,
            ``primary_knowledge_source``) for Biolink, ``subject``/``predicate``/``object``
            for a custom data model.
        required_node_fields: Node properties that must be present.
        valid_field: Name of the boolean annotation.
        violations_field: Name of the violation-list annotation.
        repaired_field: Name of the repair annotation.

    Custom data models are validated the same way: pass the profile from
    :func:`kgxport.datamodel.load_data_model` (or use :meth:`from_data_model`). Edges are then
    also checked against the model's triple signatures (``signature_violation``), and records
    against the properties their type declares.

    Example:
        >>> from kgxport.biolink import BiolinkProfile
        >>> prof = BiolinkProfile.from_tables(
        ...     {"Drug": ["NamedThing"], "Disease": ["NamedThing"]},
        ...     [{"predicate": "treats", "domain": ["Drug"], "range": ["Disease"]}])
        >>> v = BiolinkValidator(prof, required_edge_fields=())
        >>> e = v.annotate_edge({"subject": "D", "predicate": "biolink:treats", "object": "X"},
        ...                     ("biolink:Disease",), ("biolink:Drug",))
        >>> e["data_model_valid"], e["data_model_violations"]
        (False, ['domain_violation', 'range_violation'])
    """

    def __init__(self, profile: Optional[BiolinkProfile] = None, *,
                 version: Optional[str] = None, policy: str = "annotate",
                 repair_reversed: bool = False,
                 severity: Optional[Mapping[str, str]] = None, check_qualifiers: bool = True,
                 check_prefixes: bool = True, check_enums: bool = True,
                 check_properties: bool = True,
                 required_edge_fields: Optional[Sequence[str]] = None,
                 required_node_fields: Sequence[str] = DEFAULT_REQUIRED_NODE_FIELDS,
                 valid_field: str = "data_model_valid",
                 violations_field: str = "data_model_violations",
                 repaired_field: str = "data_model_repaired") -> None:
        """Configure the validator (the profile is loaded lazily)."""
        if policy not in POLICIES:
            raise ValueError(f"policy must be one of {POLICIES}, got {policy!r}")
        self._profile = profile
        self._version = version
        self.policy = policy
        self.repair_reversed = repair_reversed
        self.severity: Dict[str, Severity] = {v.value: s for v, s in DEFAULT_SEVERITY.items()}
        for code, sev in (severity or {}).items():
            self.severity[str(Violation(code).value)] = Severity(sev)
        self.check_qualifiers = check_qualifiers
        self.check_prefixes = check_prefixes
        self.check_enums = check_enums
        self.check_properties = check_properties
        self._required_edge_fields = (None if required_edge_fields is None
                                      else tuple(required_edge_fields))
        self.required_node_fields = tuple(required_node_fields)
        self.valid_field = valid_field
        self.violations_field = violations_field
        self.repaired_field = repaired_field
        self.summary = ValidationSummary()
        self._triples: Dict[Tuple[Any, ...], TripleVerdict] = {}
        self._prefix_ok: Dict[Tuple[str, Categories], bool] = {}
        self._key_plans: Dict[Tuple[str, ...], Tuple[Tuple[str, ...], Tuple[str, ...]]] = {}
        self._signature_masks: Dict[str, Tuple[Tuple[int, int], ...]] = {}
        self._node_specs: Dict[Categories, Dict[str, PropertySpec]] = {}
        self._edge_specs: Dict[str, Dict[str, PropertySpec]] = {}

    @classmethod
    def from_data_model(cls, source: Any, format: Optional[str] = None,
                        **kwargs: Any) -> "BiolinkValidator":
        """Build a validator for a custom graph data model.

        Args:
            source: Model file(s) (overlays last), a compiled OttoKG ontology directory, a
                :class:`~kgxport.datamodel.DataModel`, a dict, or an OttoKG ``GraphSchema``
                (see :func:`kgxport.datamodel.load_data_model`).
            format: Force a reader for files (normally detected).
            **kwargs: Validator options (``policy``, ``repair_reversed``, ``severity``...).

        Returns:
            The validator.
        """
        from ..datamodel import load_data_model

        return cls(load_data_model(source, format), **kwargs)

    # ------------------------------------------------------------------ profile
    @property
    def profile(self) -> BiolinkProfile:
        """The profile: Biolink, or a custom data model (resolved on first access)."""
        if self._profile is None:
            self._profile = load_profile(self._version)
        return self._profile

    @property
    def required_edge_fields(self) -> Tuple[str, ...]:
        """Edge properties that must be present (default depends on the profile)."""
        if self._required_edge_fields is None:  # resolved once, from the profile
            self._required_edge_fields = (DEFAULT_REQUIRED_EDGE_FIELDS if self.profile.is_biolink
                                          else DATA_MODEL_REQUIRED_EDGE_FIELDS)
        return self._required_edge_fields

    @required_edge_fields.setter
    def required_edge_fields(self, value: Sequence[str]) -> None:
        """Set the required edge properties."""
        self._required_edge_fields = tuple(value)

    # ------------------------------------------------------------------ declared properties
    def node_property_specs(self, classes: Categories) -> Dict[str, PropertySpec]:
        """Properties the data model declares for nodes of ``classes`` (inherited included).

        A property declared by several of the classes (or their ancestors) is required if any
        declaration requires it; the nearest declaration's type and values are used.

        Args:
            classes: Known (normalized) class names of a node.

        Returns:
            ``{property: spec}`` (empty for Biolink profiles).
        """
        hit = self._node_specs.get(classes)
        if hit is not None:
            return hit
        prof = self.profile
        out: Dict[str, PropertySpec] = {}
        if prof.node_properties:
            for c in classes:
                chain = [c] + [a for a in prof.ancestors(c) if a != c]
                for owner in chain:
                    for name, spec in prof.node_properties.get(owner, {}).items():
                        prev = out.get(name)
                        if prev is None:
                            out[name] = spec
                        elif spec.required and not prev.required:
                            out[name] = replace(prev, required=True)
        if len(self._node_specs) < 10_000:
            self._node_specs[classes] = out
        return out

    def edge_property_specs(self, predicate: Any) -> Dict[str, PropertySpec]:
        """Properties the data model declares for edges of ``predicate`` (inherited included).

        Args:
            predicate: Predicate name or CURIE.

        Returns:
            ``{property: spec}`` (empty for Biolink profiles or unknown predicates).
        """
        key = str(predicate)
        hit = self._edge_specs.get(key)
        if hit is not None:
            return hit
        prof = self.profile
        out: Dict[str, PropertySpec] = {}
        if prof.edge_properties:
            for owner in prof.predicate_ancestors(predicate):  # nearest first
                for name, spec in prof.edge_properties.get(owner, {}).items():
                    prev = out.get(name)
                    if prev is None:
                        out[name] = spec
                    elif spec.required and not prev.required:
                        out[name] = replace(prev, required=True)
        if len(self._edge_specs) < 10_000:
            self._edge_specs[key] = out
        return out

    @staticmethod
    def _declared_codes(rec: Mapping[str, Any], specs: Mapping[str, PropertySpec]) -> List[str]:
        """Codes for the declared-property checks (required, enum values, type, range).

        Args:
            rec: The record.
            specs: The declarations that apply to it.

        Returns:
            The codes.
        """
        codes: List[str] = []
        for name, spec in specs.items():
            val = rec.get(name)
            if is_missing(val) or (isinstance(val, (list, tuple)) and not val):
                if spec.required:
                    codes.append(Violation.MISSING_REQUIRED.value)
                continue
            if spec.values:
                allowed = spec.values
                vals = val if isinstance(val, (list, tuple, set, frozenset)) else [val]
                if any(str(v) not in allowed for v in vals if not is_missing(v)):
                    codes.append(Violation.INVALID_VALUE.value)
                    continue
            if not _value_conforms(val, spec):
                codes.append(Violation.INVALID_TYPE.value)
            elif _out_of_range(val, spec):
                codes.append(Violation.OUT_OF_RANGE.value)
        return codes

    def property_codes(self, rec: Mapping[str, Any], *,
                       categories: Optional[Iterable[Any]] = None,
                       predicate: Any = None) -> List[str]:
        """Check only the properties the data model declares for one record.

        The full record checks (:meth:`node_codes`, :meth:`annotate_edge`) include these. This
        is for callers that validate attributes on their own, e.g. before records are written.

        Args:
            rec: The record holding the property values.
            categories: The node's categories, for a node record.
            predicate: The edge's predicate, for an edge record.

        Returns:
            ``missing_required``, ``invalid_value``, ``invalid_type`` and ``out_of_range``
            codes (empty for Biolink profiles, unknown types, or ``check_properties=False``).
        """
        if not self.check_properties:
            return []
        if predicate is not None:
            return self._declared_codes(rec, self.edge_property_specs(predicate))
        prof = self.profile
        known = tuple(n for n in (prof.normalize_class(c) for c in to_list(categories))
                      if n is not None)
        return self._declared_codes(rec, self.node_property_specs(known)) if known else []

    def is_error(self, code: str) -> bool:
        """Whether ``code`` is error-level under this validator's severities.

        Args:
            code: A violation code.

        Returns:
            True for errors.
        """
        return self.severity.get(code, Severity.ERROR) is Severity.ERROR

    def _finish(self, rec: Record, codes: Iterable[str]) -> bool:
        """Write the annotation fields and return validity.

        Args:
            rec: The record to annotate.
            codes: Its violation codes.

        Returns:
            ``data_model_valid``.
        """
        if not codes:
            rec[self.valid_field] = True
            rec[self.violations_field] = []
            return True
        codes = sorted(set(codes))
        valid = not any(self.is_error(c) for c in codes)
        rec[self.valid_field] = valid
        rec[self.violations_field] = codes
        return valid

    # ------------------------------------------------------------------ nodes
    def node_codes(self, rec: Mapping[str, Any]) -> List[str]:
        """Return the violation codes of a node record (without annotating it).

        Args:
            rec: The node record.

        Returns:
            The codes.
        """
        prof = self.profile
        codes: List[str] = [Violation.MISSING_REQUIRED.value
                            for f in self.required_node_fields if is_missing(rec.get(f))][:1]
        cats = tuple(to_list(rec.get("category")))
        known = []
        for c in cats:
            name = prof.normalize_class(c)
            if name is None:
                codes.append(Violation.UNKNOWN_CATEGORY.value)
                continue
            known.append(name)
            info = prof.classes[name]
            if info.deprecated:
                codes.append(Violation.DEPRECATED_CATEGORY.value)
        if known and all(prof.classes[k].abstract or prof.classes[k].mixin for k in known):
            codes.append(Violation.ABSTRACT_CATEGORY.value)
        if self.check_prefixes and known:
            node_id = str(rec.get("id") or "")
            if ":" in node_id and not self._prefix_allowed(node_id.split(":", 1)[0],
                                                           tuple(known)):
                codes.append(Violation.INVALID_CURIE_PREFIX.value)
        if self.check_properties and known and prof.node_properties:
            codes += self._declared_codes(rec, self.node_property_specs(tuple(known)))
        return codes

    def _prefix_allowed(self, prefix: str, classes: Categories) -> bool:
        """Whether ``prefix`` is preferred for any of ``classes`` (case-insensitive).

        Classes without ``id_prefixes`` inherit the union of their ancestors'; when nothing
        declares prefixes the check passes.

        Args:
            prefix: CURIE prefix.
            classes: Known class names.

        Returns:
            True if allowed (or unconstrained).
        """
        key = (prefix.lower(), classes)
        hit = self._prefix_ok.get(key)
        if hit is not None:
            return hit
        prof = self.profile
        allowed: set = set()
        for c in classes:
            own = prof.classes[c].id_prefixes
            if own:
                allowed.update(p.lower() for p in own)
            else:
                for anc in prof.ancestors(c):
                    allowed.update(p.lower() for p in prof.classes[anc].id_prefixes)
        ok = (not allowed) or key[0] in allowed
        self._prefix_ok[key] = ok
        return ok

    def annotate_node(self, rec: Record) -> Record:
        """Annotate a node record in place (nodes are never dropped).

        Args:
            rec: The node record.

        Returns:
            The same record.

        Raises:
            BiolinkValidationError: Under ``policy="raise"`` when the node is invalid.
        """
        codes = self.node_codes(rec)
        valid = self._finish(rec, codes)
        s = self.summary
        s.nodes += 1
        s.node_violations.update(rec[self.violations_field])
        if not valid:
            s.nodes_invalid += 1
            if self.policy == "raise":
                raise BiolinkValidationError(f"invalid node {rec.get('id')!r}: {codes}", rec,
                                             codes)
        return rec

    # ------------------------------------------------------------------ edges
    def check_triple(self, predicate: Any, subject_categories: Optional[Iterable[Any]],
                     object_categories: Optional[Iterable[Any]]) -> TripleVerdict:
        """Check predicate validity and domain/range for one combination (memoized).

        Args:
            predicate: Predicate name or CURIE.
            subject_categories: Subject node categories, or ``None`` if the node is missing.
            object_categories: Object node categories, or ``None`` if the node is missing.

        Returns:
            The verdict (codes + whether reversing would fix domain/range).
        """
        prof = self.profile
        smask = None if subject_categories is None else prof.categories_mask(subject_categories)
        omask = None if object_categories is None else prof.categories_mask(object_categories)
        key = (str(predicate), smask, omask)
        hit = self._triples.get(key)
        if hit is not None:
            return hit
        codes: List[str] = []
        pred = prof.predicate(predicate)
        if pred is None:
            codes.append(Violation.UNKNOWN_PREDICATE.value)
        else:
            if pred.abstract:
                codes.append(Violation.ABSTRACT_PREDICATE.value)
            if pred.deprecated:
                codes.append(Violation.DEPRECATED_PREDICATE.value)
            if not pred.canonical and pred.inverse:
                inv = prof.predicates.get(pred.inverse)
                if inv is not None and inv.canonical:
                    codes.append(Violation.NONCANONICAL_PREDICATE.value)
        if smask is None:
            codes.append(Violation.MISSING_SUBJECT.value)
        elif smask == 0:
            codes.append(Violation.UNKNOWN_SUBJECT_CATEGORY.value)
        if omask is None:
            codes.append(Violation.MISSING_OBJECT.value)
        elif omask == 0:
            codes.append(Violation.UNKNOWN_OBJECT_CATEGORY.value)
        reversible = False
        if pred is not None and smask and omask:
            dmask = prof.classes_mask(pred.domain) if pred.domain else 0
            rmask = prof.classes_mask(pred.range) if pred.range else 0
            sigs = self._signatures(pred.name) if pred.signatures else ()
            dom_ok = not dmask or bool(smask & dmask)
            rng_ok = not rmask or bool(omask & rmask)
            sig_ok = not sigs or any(smask & sb and omask & ob for sb, ob in sigs)
            if not dom_ok:
                codes.append(Violation.DOMAIN_VIOLATION.value)
            if not rng_ok:
                codes.append(Violation.RANGE_VIOLATION.value)
            if dom_ok and rng_ok and not sig_ok:
                codes.append(Violation.SIGNATURE_VIOLATION.value)
            if not (dom_ok and rng_ok and sig_ok):
                reversible = ((not dmask or bool(omask & dmask))
                              and (not rmask or bool(smask & rmask))
                              and (not sigs or any(omask & sb and smask & ob
                                                   for sb, ob in sigs)))
        verdict = TripleVerdict(tuple(codes), reversible)
        if len(self._triples) < 1_000_000:
            self._triples[key] = verdict
        return verdict

    def _signatures(self, predicate: str) -> Tuple[Tuple[int, int], ...]:
        """A predicate's signatures as ``(subject bit, object bit)`` masks (memoized).

        Args:
            predicate: Normalized predicate name.

        Returns:
            One mask pair per signature (pairs naming unknown classes are skipped).
        """
        hit = self._signature_masks.get(predicate)
        if hit is None:
            prof = self.profile
            pairs = []
            for s, o in prof.predicates[predicate].signatures:
                sb, ob = prof.classes_mask([s]), prof.classes_mask([o])
                if sb and ob:
                    pairs.append((sb, ob))
            hit = self._signature_masks[predicate] = tuple(pairs)
        return hit

    def _keys_plan(self, keys: Tuple[str, ...]) -> Tuple[bool, Tuple[str, ...]]:
        """Pre-compute, per distinct key layout, which keys need property checks.

        Records from one source share their key layout, so this runs once per layout.

        Args:
            keys: The record's keys, in order.

        Returns:
            ``(has_invalid_qualifier_key, enum_keys)``.
        """
        hit = self._key_plans.get(keys)
        if hit is None:
            prof = self.profile
            bad_q = tuple(k for k in keys if k.endswith("_qualifier") and k not in prof.qualifiers) \
                if (self.check_qualifiers and prof.qualifiers) else ()
            enum_keys = tuple(k for k in keys if k in prof.slot_enums) if self.check_enums else ()
            hit = (bad_q, enum_keys)
            if len(self._key_plans) < 10_000:
                self._key_plans[keys] = hit
        return hit

    def _property_codes(self, rec: Mapping[str, Any]) -> List[str]:
        """Codes for required/qualifier/enum checks on an edge's properties.

        Args:
            rec: The edge record.

        Returns:
            The codes.
        """
        prof = self.profile
        codes: List[str] = []
        for f in self._required_edge_fields or self.required_edge_fields:
            if is_missing(rec.get(f)):
                codes.append(Violation.MISSING_REQUIRED.value)
                break
        bad_q, enum_keys = self._keys_plan(tuple(rec))
        for k in bad_q:
            if not is_missing(rec[k]):
                codes.append(Violation.INVALID_QUALIFIER.value)
                break
        for k in enum_keys:
            val = rec[k]
            if is_missing(val):
                continue
            values = prof.enums.get(prof.slot_enums[k])
            if values and (val not in values if type(val) is str
                           else any(v not in values for v in to_list(val))):
                codes.append(Violation.INVALID_VALUE.value)
                break
        if self.check_properties and prof.edge_properties:
            codes += self._declared_codes(rec, self.edge_property_specs(rec.get("predicate")))
        return codes

    def annotate_edge(self, rec: Record, subject_categories: Optional[Iterable[Any]],
                      object_categories: Optional[Iterable[Any]]) -> Optional[Record]:
        """Annotate (and possibly repair or drop) an edge record in place.

        Args:
            rec: The edge record (``subject``/``predicate``/``object`` required).
            subject_categories: Categories of the subject node (``None`` if not in the graph).
            object_categories: Categories of the object node (``None`` if not in the graph).

        Returns:
            The record, or ``None`` if it was dropped under ``policy="drop"``.

        Raises:
            BiolinkValidationError: Under ``policy="raise"`` when the edge is invalid.
        """
        s = self.summary
        s.edges += 1
        verdict = self.check_triple(rec.get("predicate"), subject_categories, object_categories)
        codes = list(verdict.codes)
        if self.repair_reversed and verdict.reversible:
            rec["subject"], rec["object"] = rec.get("object"), rec.get("subject")
            _swap_directional_qualifiers(rec)
            rec[self.repaired_field] = "reversed"
            s.edges_repaired += 1
            codes = list(self.check_triple(rec.get("predicate"), object_categories,
                                           subject_categories).codes)
        codes += self._property_codes(rec)
        valid = self._finish(rec, codes)
        s.edge_violations.update(rec[self.violations_field])
        if valid:
            return rec
        s.edges_invalid += 1
        if self.policy == "drop":
            s.edges_dropped += 1
            return None
        if self.policy == "raise":
            raise BiolinkValidationError(
                f"invalid edge {rec.get('subject')} {rec.get('predicate')} "
                f"{rec.get('object')}: {rec[self.violations_field]}", rec,
                rec[self.violations_field])
        return rec

    # ------------------------------------------------------------------ streams
    def annotate_nodes(self, nodes: Iterable[Record], index: Optional[NodeIndex] = None
                       ) -> Iterator[Record]:
        """Annotate a stream of nodes, recording their categories in ``index``.

        Args:
            nodes: Node records.
            index: Index to fill (needed later by :meth:`annotate_edges`).

        Yields:
            The annotated nodes.
        """
        for rec in nodes:
            self.annotate_node(rec)
            if index is not None and not is_missing(rec.get("id")):
                index.add(str(rec["id"]), tuple(to_list(rec.get("category"))))
            yield rec

    def annotate_edges(self, edges: Iterable[Record], index: NodeIndex) -> Iterator[Record]:
        """Annotate a stream of edges against a filled node index.

        Args:
            edges: Edge records.
            index: Node index filled by :meth:`annotate_nodes`.

        Yields:
            The annotated edges (dropped ones are skipped under ``policy="drop"``).
        """
        for rec in edges:
            out = self.annotate_edge(rec, index.get(rec.get("subject")),
                                     index.get(rec.get("object")))
            if out is not None:
                yield out

    def validate_graph(self, nodes: Iterable[Record], edges: Iterable[Record]
                       ) -> Tuple[List[Record], List[Record]]:
        """Annotate an in-memory graph (convenience for small graphs and tests).

        Args:
            nodes: Node records.
            edges: Edge records.

        Returns:
            ``(nodes, edges)`` lists after annotation (and dropping, per policy).
        """
        index = NodeIndex()
        out_nodes = list(self.annotate_nodes(nodes, index))
        out_edges = list(self.annotate_edges(edges, index))
        return out_nodes, out_edges

    def reset_summary(self) -> ValidationSummary:
        """Return the current summary and start a new one.

        Returns:
            The summary accumulated so far.
        """
        out, self.summary = self.summary, ValidationSummary()
        return out
