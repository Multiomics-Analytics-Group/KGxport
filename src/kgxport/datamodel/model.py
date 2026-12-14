"""The custom graph data model: node types, edge types and their properties.

A :class:`DataModel` describes the target graph when it is not (only) the Biolink Model. It is
the same intermediate representation OttoKG grounds against (``ottokg.graph_schema``), so one
model file drives both extraction in OttoKG and validation in kgxport. It is implemented here
with plain dataclasses, so kgxport keeps PyYAML as its only core dependency.

Names are normalized on the way in, exactly as OttoKG does, so every reader agrees on them:

* node types become identifier-safe class names (``"lactic acid bacterium"`` ->
  ``LacticAcidBacterium``; names that already are identifiers, e.g. ``Strain``, are kept);
* edge types become identifier-safe predicate names (``"produced by"`` -> ``produced_by``;
  ``TREATS`` and ``producedBy`` are kept as written, so a graph-database round trip preserves
  relationship types). A ``prefix:`` is stripped, so ``ferm:produces`` -> ``produces``.

:meth:`DataModel.to_profile` compiles a model into a :class:`~kgxport.biolink.BiolinkProfile`
(with the model's ``namespace``), which :class:`~kgxport.biolink.BiolinkValidator` checks
records against exactly as it checks Biolink: class subsumption, domain/range, triple
signatures, ID prefixes, and the declared properties (type, required, allowed values).

OttoKG-only fields (``examples``, ``fallback_predicates``, ``scope``, ``hypothesis``...) are
accepted and ignored, so an OttoKG schema file is a valid kgxport data model as is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_PREFIX_RE = re.compile(r"^[A-Za-z][\w.\-]*:(?=[A-Za-z])")
_NAMESPACE_RE = re.compile(r"^[A-Za-z][\w.\-]*$")

#: Canonical property types; readers map their own spellings onto these.
PROPERTY_TYPES = ("string", "integer", "float", "boolean", "date", "datetime", "list", "any")
_TYPE_ALIASES = {
    "str": "string", "text": "string", "string": "string", "char": "string", "uri": "string",
    "int": "integer", "integer": "integer", "long": "integer",
    "float": "float", "double": "float", "number": "float", "decimal": "float",
    "bool": "boolean", "boolean": "boolean",
    "date": "date", "localdate": "date",
    "datetime": "datetime", "localdatetime": "datetime", "zoneddatetime": "datetime",
    "timestamp": "datetime",
    "list": "list", "array": "list",
    "any": "any", "object": "any", "map": "any", "point": "any", "duration": "any",
}

#: Model-level keys OttoKG uses that kgxport does not need (accepted, ignored).
_IGNORED_MODEL_KEYS = frozenset({"domain", "fallback_predicates", "core_classes", "examples",
                                 "predicate_choice", "context"})
_IGNORED_NODE_KEYS = frozenset({"scope"})
_IGNORED_EDGE_KEYS = frozenset({"negation_cues", "hypothesis"})


class DataModelError(ValueError):
    """Raised when a data model cannot be read or has unresolved references."""


# ---------------------------------------------------------------------- name normalization
def node_name(raw: Any) -> str:
    """Normalize a node-type name to an identifier-safe class name.

    Identifiers are kept as written (``Strain``, ``RNA_product``); anything else is
    PascalCased from its words (``"lactic acid bacterium"`` -> ``LacticAcidBacterium``).

    Args:
        raw: The name as written in the source (backticks and a ``prefix:`` are ignored).

    Returns:
        The class name, or ``""`` when ``raw`` has no letters or digits.
    """
    text = _PREFIX_RE.sub("", str(raw).strip().strip("`").strip())
    if _IDENT_RE.match(text):
        return text
    words = _WORD_RE.findall(text)
    name = "".join(w[:1].upper() + w[1:] for w in words)
    return name if not name[:1].isdigit() else "T" + name


def edge_name(raw: Any) -> str:
    """Normalize an edge-type name to an identifier-safe predicate name.

    Identifiers are kept as written (``treats``, ``TREATS``, ``producedBy``); anything else
    becomes lower snake case (``"produced by"`` -> ``produced_by``).

    Args:
        raw: The name as written in the source (backticks and a ``prefix:`` are ignored).

    Returns:
        The predicate name, or ``""`` when ``raw`` has no letters or digits.
    """
    text = _PREFIX_RE.sub("", str(raw).strip().strip("`").strip())
    if _IDENT_RE.match(text):
        return text
    name = "_".join(w.lower() for w in _WORD_RE.findall(text))
    return name if not name[:1].isdigit() else "r_" + name


def humanize(name: str) -> str:
    """Human-readable label for a class or predicate name.

    ``ChemicalEntity`` -> ``chemical entity``, ``PRODUCED_BY`` -> ``produced by``.

    Args:
        name: A normalized node or edge name.

    Returns:
        The lower-case, space-separated label.
    """
    spaced = _CAMEL_RE.sub(" ", name).replace("_", " ")
    return " ".join(spaced.split()).lower()


def property_type(raw: Any) -> str:
    """Map a type spelling (``STRING``, ``int``, ``LIST<STRING>``...) to a canonical type.

    Args:
        raw: The type as written (a string or a Python type).

    Returns:
        One of :data:`PROPERTY_TYPES` (``"any"`` when unrecognised).
    """
    if isinstance(raw, type):
        raw = raw.__name__
    text = str(raw or "").strip().lower()
    if text.startswith(("list", "array")) or text.endswith("[]"):
        return "list"
    return _TYPE_ALIASES.get(re.sub(r"[^a-z]", "", text), "any")


def _split(value: Any) -> List[str]:
    """Coerce ``None``, a comma/pipe-separated string or an iterable into a list of strings.

    Args:
        value: ``None``, ``""``, a ``"a, b|c"`` string, or any iterable of values.

    Returns:
        The non-empty, whitespace-stripped items as strings.
    """
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [v.strip() for v in re.split(r"[,|]", value) if v.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


def _dedup(values: Any) -> List[Any]:
    """Drop empty values and duplicates, keeping first-seen order.

    Args:
        values: Any iterable of hashable values.

    Returns:
        The unique non-empty values in first-seen order.
    """
    return list(dict.fromkeys(v for v in values if v))


def _truthy(value: Any) -> bool:
    """Interpret string booleans (``"true"``/``"1"``/``"yes"``) as GraphML/YAML may write them.

    Args:
        value: A bool or a string.

    Returns:
        The boolean value.
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _plain(obj: Any) -> Any:
    """Turn pydantic models / dataclasses (e.g. an OttoKG ``GraphSchema``) into plain data.

    Args:
        obj: Any object.

    Returns:
        A dict for model-like objects, ``obj`` otherwise.
    """
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "__dataclass_fields__") and not isinstance(obj, type):
        return asdict(obj)
    return obj


# ---------------------------------------------------------------------- the model
@dataclass
class PropertyDef:
    """An attribute a node or edge type can carry.

    Attributes:
        name: Property name, as written in the source.
        type: Canonical type, one of :data:`PROPERTY_TYPES`.
        required: Whether every instance must set it.
        description: Free-text definition.
        values: Allowed values (an enumeration), empty when unconstrained.
        unit: Unit the values are expressed in (``"mg"``, ``"years"``, ``"mmHg"``).
        minimum: Smallest allowed numeric value (inclusive); ``min`` is accepted too.
        maximum: Largest allowed numeric value (inclusive); ``max`` is accepted too.
    """

    name: str
    type: str = "string"
    required: bool = False
    description: str = ""
    values: List[str] = field(default_factory=list)
    unit: str = ""
    minimum: Optional[float] = None
    maximum: Optional[float] = None

    @classmethod
    def coerce(cls, value: Any) -> "PropertyDef":
        """Build a property from a dict, a :class:`PropertyDef` or a bare name.

        Args:
            value: ``{"name", "type", ...}``, a property object, or a name.

        Returns:
            The property, with its type canonicalized.
        """
        value = _plain(value)
        if not isinstance(value, Mapping):
            value = {"name": str(value)}
        value = {**value}
        for short, full in (("min", "minimum"), ("max", "maximum")):
            if short in value and full not in value:
                value[full] = value.pop(short)
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in value.items() if k in known}
        for bound in ("minimum", "maximum"):
            if data.get(bound) is not None:
                try:
                    data[bound] = float(data[bound])
                except (TypeError, ValueError):
                    raise DataModelError(f"property {data.get('name')!r}: {bound} must be a "
                                         f"number, got {data[bound]!r}") from None
        data["unit"] = str(data.get("unit") or "").strip()
        data["name"] = str(data.get("name", "")).strip()
        data["type"] = property_type(data.get("type", "string"))
        data["required"] = _truthy(data.get("required", False))
        data["values"] = [str(v) for v in _split(data.get("values"))] \
            if isinstance(data.get("values"), str) else [str(v) for v in data.get("values") or []]
        return cls(**data)


def _properties(value: Any) -> List[PropertyDef]:
    """Accept properties as a list, a ``{name: type}`` / ``{name: {...}}`` map or ``"a:int, b"``.

    Args:
        value: The property declaration in any of the accepted shapes (falsy for none).

    Returns:
        The property definitions.
    """
    if not value:
        return []
    if isinstance(value, str):  # "name:type, other:type" (GraphML/GML attributes are scalars)
        value = {k.strip(): (t.strip() or "string") for k, _, t in
                 (item.partition(":") for item in re.split(r"[,|]", value)) if k.strip()}
    if isinstance(value, Mapping):
        return [PropertyDef.coerce({"name": k, **v} if isinstance(v, Mapping)
                                   else {"name": k, "type": v}) for k, v in value.items()]
    return [PropertyDef.coerce(v) for v in value]


def _merge_properties(a: Sequence[PropertyDef], b: Sequence[PropertyDef]) -> List[PropertyDef]:
    """Union two property lists by name; ``b``'s non-default fields win.

    Args:
        a: The base property definitions.
        b: The overriding property definitions.

    Returns:
        The merged list, in ``a``'s order followed by properties only ``b`` defines.
    """
    default = PropertyDef(name="")
    by_name = {p.name: p for p in a}
    for p in b:
        if p.name in by_name:
            changes = {f.name: getattr(p, f.name) for f in fields(PropertyDef)
                       if getattr(p, f.name) != getattr(default, f.name)}
            by_name[p.name] = replace(by_name[p.name], **changes)
        else:
            by_name[p.name] = p
    return list(by_name.values())


def _warn_unknown(kind: str, name: str, data: Mapping[str, Any], known: set) -> None:
    """Log keys a reader does not understand (they are ignored, not fatal).

    Args:
        kind: ``"node type"``, ``"edge type"`` or ``"data model"``.
        name: The item's name.
        data: The raw item.
        known: Keys that are understood or deliberately ignored.
    """
    extra = sorted(set(data) - known)
    if extra:
        logger.warning("%s %r: ignoring unknown field(s) %s", kind, name, ", ".join(extra))


@dataclass
class NodeType:
    """A node type (an entity class).

    Attributes:
        name: Identifier-safe class name (see :func:`node_name`).
        label: Human-readable label.
        description: Definition of the class.
        parents: Superclasses; subsumption follows all of them.
        aliases: Synonyms of the class name.
        id_prefixes: CURIE prefixes whose identifiers denote instances (e.g. ``MONDO``);
            inherited by subclasses that declare none.
        properties: Attributes instances carry (inherited by subclasses).
    """

    name: str
    label: str = ""
    description: str = ""
    parents: List[str] = field(default_factory=list)
    aliases: List[str] = field(default_factory=list)
    id_prefixes: List[str] = field(default_factory=list)
    properties: List[PropertyDef] = field(default_factory=list)

    @classmethod
    def coerce(cls, value: Any) -> "NodeType":
        """Build a node type from a dict (OttoKG IR field names) or a node-type object.

        Args:
            value: The raw node type.

        Returns:
            The normalized node type.
        """
        data = dict(_plain(value) or {})
        known = {f.name for f in fields(cls)}
        _warn_unknown("node type", str(data.get("name")), data, known | _IGNORED_NODE_KEYS)
        return cls(name=node_name(data.get("name", "")),
                   label=str(data.get("label") or ""),
                   description=str(data.get("description") or ""),
                   parents=_dedup(node_name(p) for p in _split(data.get("parents"))),
                   aliases=_dedup(_split(data.get("aliases"))),
                   id_prefixes=_dedup(_split(data.get("id_prefixes"))),
                   properties=_properties(data.get("properties")))


@dataclass
class EdgeType:
    """An edge type (a predicate / relationship type).

    ``domain``/``range`` constrain subject and object classes independently (Biolink style);
    ``signatures`` list the allowed ``(subject class, object class)`` pairs (property-graph
    style), which is stricter: ``HAS`` allowed for (Gene, Disease) and (Disease, Phenotype)
    does not admit (Gene, Phenotype). Either, both or neither may be given; with neither the
    predicate accepts any class.

    Attributes:
        name: Identifier-safe predicate name (see :func:`edge_name`).
        label: Human-readable label.
        description: Definition.
        domain: Classes allowed as subject.
        range: Classes allowed as object.
        signatures: Allowed ``(subject, object)`` class pairs; subsumption applies to both.
        parents: More general predicates (their properties are inherited).
        aliases: Alternative phrasings of the relationship.
        inverse: Name of the inverse predicate, if any.
        symmetric: Whether ``a p b`` implies ``b p a``.
        properties: Attributes edges of this type carry.
    """

    name: str
    label: str = ""
    description: str = ""
    domain: List[str] = field(default_factory=list)
    range: List[str] = field(default_factory=list)
    signatures: List[Tuple[str, str]] = field(default_factory=list)
    parents: List[str] = field(default_factory=list)
    aliases: List[str] = field(default_factory=list)
    inverse: Optional[str] = None
    symmetric: bool = False
    properties: List[PropertyDef] = field(default_factory=list)

    @classmethod
    def coerce(cls, value: Any) -> "EdgeType":
        """Build an edge type from a dict (OttoKG IR field names) or an edge-type object.

        Args:
            value: The raw edge type.

        Returns:
            The normalized edge type.

        Raises:
            DataModelError: If a signature is not a ``(subject, object)`` pair.
        """
        data = dict(_plain(value) or {})
        known = {f.name for f in fields(cls)}
        name = edge_name(data.get("name", ""))
        _warn_unknown("edge type", name, data, known | _IGNORED_EDGE_KEYS)
        pairs: List[Tuple[str, str]] = []
        for pair in data.get("signatures") or []:
            if isinstance(pair, Mapping):
                pair = (pair.get("subject") or pair.get("source"),
                        pair.get("object") or pair.get("target"))
            try:
                s, o = pair
            except (TypeError, ValueError) as exc:
                raise DataModelError(f"edge type {name!r}: signature {pair!r} is not a "
                                     f"(subject, object) pair") from exc
            pairs.append((node_name(s), node_name(o)))
        return cls(name=name, label=str(data.get("label") or ""),
                   description=str(data.get("description") or ""),
                   domain=_dedup(node_name(c) for c in _split(data.get("domain"))),
                   range=_dedup(node_name(c) for c in _split(data.get("range"))),
                   signatures=list(dict.fromkeys(pairs)),
                   parents=_dedup(edge_name(p) for p in _split(data.get("parents"))),
                   aliases=_dedup(_split(data.get("aliases"))),
                   inverse=edge_name(data["inverse"]) if data.get("inverse") else None,
                   symmetric=_truthy(data.get("symmetric", False)),
                   properties=_properties(data.get("properties")))

    def effective_domain_range(self) -> Tuple[List[str], List[str]]:
        """Domain and range as validation sees them (the same rule as OttoKG).

        An explicit ``domain``/``range`` wins; otherwise each side is the set of classes the
        signatures use; with neither, the side is unconstrained (``[]``).

        Returns:
            ``(domain, range)``.
        """
        dom = self.domain or _dedup(s for s, _ in self.signatures)
        rng = self.range or _dedup(o for _, o in self.signatures)
        return dom, rng


@dataclass
class DataModel:
    """A complete graph data model: node types and edge types.

    Attributes:
        name: Model name (provenance).
        version: Model version (provenance).
        description: What the graph is about.
        namespace: CURIE prefix of the model's classes and predicates: categories are
            ``<namespace>:<Class>`` and predicates ``<namespace>:<name>``.
        source: Where the model was read from (provenance).
        node_types: The node types.
        edge_types: The edge types.
    """

    name: str = "data model"
    version: str = ""
    description: str = ""
    namespace: str = "schema"
    source: str = ""
    node_types: List[NodeType] = field(default_factory=list)
    edge_types: List[EdgeType] = field(default_factory=list)

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_dict(cls, data: Any, partial: bool = False) -> "DataModel":
        """Build a model from its dict form (the OttoKG schema format).

        ``node_types`` / ``edge_types`` may be lists or ``{name: {...}}`` maps. An OttoKG
        ``GraphSchema`` object (anything with ``model_dump()``) is accepted as well.

        Args:
            data: The parsed document or model object.
            partial: Skip the cross-reference checks (for overlays that only make sense once
                merged).

        Returns:
            The model.

        Raises:
            DataModelError: If the model is invalid.
        """
        data = dict(_plain(data) or {})
        for key in ("node_types", "edge_types"):
            value = data.get(key)
            if isinstance(value, Mapping):
                data[key] = [{"name": k, **(_plain(v) or {})} for k, v in value.items()]
        known = {f.name for f in fields(cls)}
        _warn_unknown("data model", str(data.get("name")), data, known | _IGNORED_MODEL_KEYS)
        namespace = str(data.get("namespace") or "schema").strip().rstrip(":")
        if not _NAMESPACE_RE.match(namespace):
            raise DataModelError(f"namespace {data.get('namespace')!r} is not a valid CURIE "
                                 f"prefix")
        model = cls(name=str(data.get("name") or "data model"),
                    version=str(data.get("version") or ""),
                    description=str(data.get("description") or ""),
                    namespace=namespace, source=str(data.get("source") or ""),
                    node_types=[NodeType.coerce(n) for n in data.get("node_types") or []],
                    edge_types=[EdgeType.coerce(e) for e in data.get("edge_types") or []])
        if not partial:
            model.check()
        return model

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to the (OttoKG-compatible) dict form.

        Returns:
            The model as plain data, types as lists.
        """
        out = asdict(self)
        for e in out["edge_types"]:
            e["signatures"] = [list(p) for p in e["signatures"]]
        return out

    # ------------------------------------------------------------------ checks
    def check(self) -> "DataModel":
        """Check that every cross-reference resolves.

        Rejects empty or duplicate type names and properties without a name; verifies
        parents, domains/ranges, signatures and inverses; rejects class parent cycles.

        Returns:
            The model (for chaining).

        Raises:
            DataModelError: Listing every problem found.
        """
        nodes, edges = self.node_index(), self.edge_index()
        errors: List[str] = []
        for kind, items in (("node", self.node_types), ("edge", self.edge_types)):
            seen: set = set()
            for t in items:
                if not t.name:
                    errors.append(f"{kind} type with an empty name")
                elif t.name in seen:
                    errors.append(f"duplicate {kind} type {t.name!r}")
                seen.add(t.name)
                if any(not p.name for p in t.properties):
                    errors.append(f"{kind} type {t.name!r} has a property with no name")
        errors += [f"{where} references unknown node type {ref!r}"
                   for ref, where in self._node_references() if ref not in nodes]
        errors += [f"{where} references unknown edge type {ref!r}"
                   for ref, where in self._edge_references() if ref not in edges]
        errors += self._cycles()
        if errors:
            raise DataModelError("invalid data model:\n  - "
                                 + "\n  - ".join(dict.fromkeys(errors)))
        return self

    def _node_references(self) -> Iterator[Tuple[str, str]]:
        """Every place the model names a node type.

        Yields:
            ``(node type, where)`` pairs.
        """
        for n in self.node_types:
            for p in n.parents:
                yield p, f"node {n.name!r} parent"
        for e in self.edge_types:
            for c in e.domain:
                yield c, f"edge {e.name!r} domain"
            for c in e.range:
                yield c, f"edge {e.name!r} range"
            for pair in e.signatures:
                for c in pair:
                    yield c, f"edge {e.name!r} signature"

    def _edge_references(self) -> Iterator[Tuple[str, str]]:
        """Every place the model names an edge type.

        Yields:
            ``(edge type, where)`` pairs.
        """
        for e in self.edge_types:
            for p in e.parents:
                yield p, f"edge {e.name!r} parent"
            if e.inverse:
                yield e.inverse, f"edge {e.name!r} inverse"

    def _cycles(self) -> List[str]:
        """Node and edge types that are their own ancestor.

        Returns:
            One message per type on a parent cycle.
        """
        bad = []
        for kind, items in (("node", self.node_types), ("edge", self.edge_types)):
            parents = {t.name: t.parents for t in items}
            for start in parents:
                stack, seen = list(parents[start]), set()
                while stack:
                    c = stack.pop()
                    if c == start:
                        bad.append(f"{kind} type {start!r} is its own ancestor")
                        break
                    if c not in seen:
                        seen.add(c)
                        stack.extend(parents.get(c, []))
        return bad

    def lint(self) -> List[str]:
        """Warnings about gaps that weaken validation (the model is still usable).

        Returns:
            Human-readable warnings.
        """
        out: List[str] = []
        free = [e.name for e in self.edge_types if not (e.domain or e.range or e.signatures)]
        if free:
            out.append(f"edge type(s) with no domain/range/signatures accept any classes: "
                       f"{', '.join(free[:10])}" + (" ..." if len(free) > 10 else ""))
        if self.node_types and not any(n.id_prefixes for n in self.node_types):
            out.append("no node type declares id_prefixes, so node ids are not checked "
                       "(invalid_curie_prefix)")
        for kind, items in (("node type", self.node_types), ("edge type", self.edge_types)):
            for item in items:
                for p in item.properties:
                    where = f"{kind} {item.name!r}, property {p.name!r}"
                    bounded = p.minimum is not None or p.maximum is not None
                    if bounded and p.type not in ("integer", "float", "any"):
                        out.append(f"{where}: minimum/maximum are only checked for integer "
                                   f"and float values, not {p.type}")
                    if bounded and None not in (p.minimum, p.maximum) and \
                            p.minimum > p.maximum:
                        out.append(f"{where}: minimum {p.minimum:g} > maximum {p.maximum:g}")
        return out

    # ------------------------------------------------------------------ lookups
    def node_index(self) -> Dict[str, NodeType]:
        """Node types keyed by name.

        Returns:
            A ``{name: NodeType}`` mapping.
        """
        return {n.name: n for n in self.node_types}

    def edge_index(self) -> Dict[str, EdgeType]:
        """Edge types keyed by name.

        Returns:
            A ``{name: EdgeType}`` mapping.
        """
        return {e.name: e for e in self.edge_types}

    def curie(self, local: str) -> str:
        """Prefix a class or predicate name with the model's namespace.

        Args:
            local: The class or predicate name.

        Returns:
            ``"<namespace>:<local>"``.
        """
        return f"{self.namespace}:{local}"

    # ------------------------------------------------------------------ composition
    def merge(self, other: "DataModel") -> "DataModel":
        """Overlay ``other`` onto this model and return the result (neither is modified).

        Types are matched by name. Non-empty scalar fields of ``other`` win; list fields are
        unioned (first-seen order); properties are merged by name. This is how a structural
        model (e.g. a Cypher file) is enriched with descriptions, ID prefixes or property
        constraints from a small YAML overlay. The result is not checked; call :meth:`check`.

        Args:
            other: The overlay.

        Returns:
            The merged model.
        """
        def merge_item(a: Any, b: Any) -> Any:
            default = type(b)(name=b.name)
            changes: Dict[str, Any] = {}
            for f in fields(b):
                new, old = getattr(b, f.name), getattr(a, f.name)
                if f.name == "name" or new == getattr(default, f.name):
                    continue
                if f.name == "properties":
                    changes[f.name] = _merge_properties(old, new)
                elif isinstance(new, list):
                    changes[f.name] = list(dict.fromkeys([*old, *new]))
                else:
                    changes[f.name] = new
            return replace(a, **changes)

        def merge_types(mine: List[Any], theirs: List[Any]) -> List[Any]:
            index = {t.name: t for t in mine}
            for t in theirs:
                index[t.name] = merge_item(index[t.name], t) if t.name in index else t
            return list(index.values())

        default = DataModel()
        changes: Dict[str, Any] = {
            f.name: getattr(other, f.name) for f in fields(DataModel)
            if f.name not in ("node_types", "edge_types")
            and getattr(other, f.name) != getattr(default, f.name)}
        return replace(self, **changes,
                       node_types=merge_types(self.node_types, other.node_types),
                       edge_types=merge_types(self.edge_types, other.edge_types))

    # ------------------------------------------------------------------ compilation
    def sha256(self) -> str:
        """Content hash of the model (stable across readers that produce the same model).

        Returns:
            The hex SHA-256 of the canonical JSON form (``source`` excluded).
        """
        data = self.to_dict()
        data.pop("source", None)
        payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_profile(self) -> Any:
        """Compile the model into a validation profile.

        Classes keep their parents and ID prefixes; predicates get their effective
        domain/range (see :meth:`EdgeType.effective_domain_range`), signatures, parents,
        inverse and symmetry; declared properties become per-type property specs and, for
        database typing, slot types.

        Returns:
            A :class:`~kgxport.biolink.BiolinkProfile` whose ``namespace`` is the model's.
        """
        from .._version import __version__
        from ..biolink.profile import (PROFILE_FORMAT, PROPERTY_DB_TYPES, BiolinkProfile,
                                       ClassInfo, PredicateInfo, PropertySpec)

        def specs(props: Sequence[PropertyDef]) -> Dict[str, PropertySpec]:
            return {p.name: PropertySpec(type=p.type, required=p.required,
                                         values=tuple(p.values), unit=p.unit,
                                         minimum=p.minimum, maximum=p.maximum) for p in props}

        classes = {n.name: ClassInfo(name=n.name, parents=tuple(n.parents),
                                     id_prefixes=tuple(n.id_prefixes))
                   for n in self.node_types}
        predicates = {}
        for e in self.edge_types:
            dom, rng = e.effective_domain_range()
            predicates[e.name] = PredicateInfo(
                name=e.name, domain=tuple(dom), range=tuple(rng), parents=tuple(e.parents),
                canonical=True, inverse=e.inverse, symmetric=e.symmetric,
                signatures=tuple(e.signatures))
        # A predicate whose inverse names it back is symmetric in the table, as for Biolink.
        for name, info in list(predicates.items()):
            inv = predicates.get(info.inverse) if info.inverse else None
            if inv is not None and inv.inverse is None:
                predicates[inv.name] = replace(inv, inverse=name)
        slot_types: Dict[str, str] = {}
        for item in (*self.node_types, *self.edge_types):
            for p in item.properties:
                db = PROPERTY_DB_TYPES.get(p.type, "str")
                if slot_types.setdefault(p.name, db) != db:
                    slot_types[p.name] = "str"  # conflicting declarations: keep as text
        meta = {"format": PROFILE_FORMAT, "namespace": self.namespace, "naming": "schema",
                "data_model": self.name, "model_version": self.version,
                "source": self.source, "sha256": self.sha256(),
                "compiled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "kgxport_version": __version__}
        return BiolinkProfile(classes, predicates, slot_types=slot_types, meta=meta,
                              node_properties={n.name: specs(n.properties)
                                               for n in self.node_types},
                              edge_properties={e.name: specs(e.properties)
                                               for e in self.edge_types})


__all__ = ["DataModel", "DataModelError", "EdgeType", "NodeType", "PropertyDef",
           "PROPERTY_TYPES", "edge_name", "humanize", "node_name", "property_type"]
