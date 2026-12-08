"""Readers turning graph data models into a :class:`~kgxport.datamodel.model.DataModel`.

The formats (and their conventions) are the ones OttoKG accepts for custom graph schemas, so
the same model file can drive OttoKG extraction and kgxport validation:

======================= ========================================== ===========================
format                  input                                      detected from
======================= ========================================== ===========================
``yaml`` / ``json``     the model itself (types as a list or map)  ``.yaml``/``.yml``; JSON
                                                                   with ``node_types``
``node-link``           networkx node-link JSON (``nodes`` +       JSON with ``nodes`` and
                        ``links``/``edges``)                       ``links``/``edges``
``cytoscape``           Cytoscape.js JSON (``elements``)           JSON with ``elements``
``graphml`` / ``gml``   a model graph saved by networkx/yEd/...    ``.graphml`` / ``.gml``
                        (needs ``networkx``)
``cypher``              Cypher patterns (``CREATE``/``MATCH``)     ``.cypher``/``.cql``/``.cyp``
``ottokg``              a compiled OttoKG ontology directory       directory with
                                                                   ``biolink_classes.json``
======================= ========================================== ===========================

Graph-shaped inputs (networkx objects, node-link, Cytoscape, GraphML/GML) share one convention,
implemented once in :func:`from_records`: **a node is a node type and an edge is a relationship
type between two node types**. Each edge contributes one ``(subject, object)`` signature to its
relationship type. Recognised attributes (all optional):

* node: ``label``, ``description``, ``parents`` (or ``is_a``/``subclass_of``), ``aliases``
  (or ``synonyms``), ``id_prefixes`` (or ``prefixes``), ``properties``;
* edge: the type name in ``type`` (or ``predicate``/``relationship``/``interaction``/``name``/
  ``label``, a multigraph key, or a GraphML/GML edge id), ``description``, ``aliases``,
  ``properties``, ``symmetric``, ``inverse``;
* graph: any :class:`~kgxport.datamodel.model.DataModel` field (``name``, ``namespace``...).

Several files can be layered with :func:`read_data_models`: e.g. the structure from a Cypher
file, then a small YAML overlay adding ID prefixes and property constraints.

Adding a format is one function::

    @register_reader("owl-lite", suffixes=(".ttl",))
    def read_owl_lite(path: Path) -> DataModel: ...
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import (Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple,
                    Union)

from .model import DataModel, DataModelError, _truthy, edge_name, node_name

ReadFn = Callable[[Path], DataModel]
PathLike = Union[str, Path]

_READERS: Dict[str, ReadFn] = {}
_SUFFIXES: Dict[str, str] = {}
#: The class file of a compiled OttoKG ontology directory.
OTTOKG_CLASSES_FILE = "biolink_classes.json"
OTTOKG_PREDICATES_FILE = "biolink_predicates.json"

_NODE_KEYS = {
    "label": ("label",),
    "description": ("description", "definition", "desc", "comment"),
    "parents": ("parents", "parent", "is_a", "subclass_of", "mixins"),
    "aliases": ("aliases", "synonyms", "alias"),
    "id_prefixes": ("id_prefixes", "prefixes", "id_prefix", "curie_prefixes"),
    "properties": ("properties", "attributes", "props"),
}
_EDGE_KEYS = {
    "description": ("description", "definition", "desc", "comment"),
    "aliases": ("aliases", "synonyms", "alias"),
    "properties": ("properties", "attributes", "props"),
    "inverse": ("inverse", "inverse_of"),
    "symmetric": ("symmetric",),
}
_EDGE_TYPE_KEYS = ("type", "predicate", "relationship", "rel_type", "relation", "interaction",
                   "name", "label")
_MODEL_FIELDS = ("name", "version", "description", "namespace", "source")


def register_reader(name: str, suffixes: Sequence[str] = ()) -> Callable[[ReadFn], ReadFn]:
    """Decorator registering a data-model reader ``fn(path) -> DataModel``.

    Readers return the model *unchecked* (references are checked once all overlays are
    merged).

    Args:
        name: Format name (case-insensitive).
        suffixes: File suffixes (with the dot) that select this reader.

    Returns:
        A decorator that registers and returns the reader unchanged.
    """
    def deco(fn: ReadFn) -> ReadFn:
        _READERS[name.lower()] = fn
        for s in suffixes:
            _SUFFIXES[s.lower()] = name.lower()
        return fn
    return deco


def available_formats() -> List[str]:
    """The registered data-model format names, sorted.

    Returns:
        The sorted list of format names.
    """
    return sorted(_READERS)


def _json_kind(data: Any) -> Optional[str]:
    """Classify a parsed JSON/YAML document as a data model format, if it is one.

    Args:
        data: The parsed document.

    Returns:
        ``"json"`` (the model itself), ``"node-link"``, ``"cytoscape"`` or ``None``.
    """
    if isinstance(data, dict):
        if "node_types" in data or "edge_types" in data:
            return "json"
        if "elements" in data:
            return "cytoscape"
        if "nodes" in data and ("links" in data or "edges" in data):
            return "node-link"
    return None


def detect_format(path: PathLike) -> str:
    """Guess a data model's format from its suffix (and, for JSON, its top-level keys).

    Args:
        path: The model file or compiled OttoKG ontology directory.

    Returns:
        The format name.

    Raises:
        DataModelError: If the format cannot be determined.
    """
    p = Path(path)
    if p.is_dir():
        if (p / OTTOKG_CLASSES_FILE).exists():
            return "ottokg"
        raise DataModelError(f"{p} is a directory without a compiled OttoKG ontology "
                             f"({OTTOKG_CLASSES_FILE})")
    suffix = p.suffix.lower()
    if suffix == ".json":
        kind = _json_kind(json.loads(p.read_text(encoding="utf-8")))
        if kind is None:
            raise DataModelError(f"{p.name}: JSON is neither a data model (node_types/"
                                 "edge_types), node-link (nodes + links/edges) nor Cytoscape "
                                 "(elements)")
        return kind
    if suffix in _SUFFIXES:
        return _SUFFIXES[suffix]
    raise DataModelError(f"cannot tell the data-model format of {p.name!r}; pass format= one "
                         f"of {', '.join(available_formats())}")


def is_data_model(path: PathLike) -> bool:
    """Whether ``path`` looks like a custom data model rather than a Biolink file/profile.

    YAML files count when they declare ``node_types``/``edge_types`` (a Biolink Model YAML
    has ``classes``/``slots``); JSON when it is a model, node-link or Cytoscape document (a
    compiled kgxport profile has ``classes``/``predicates``); GraphML, GML and Cypher files
    and compiled OttoKG directories always do.

    Args:
        path: A file or directory path.

    Returns:
        True for a data model.
    """
    p = Path(path)
    if p.is_dir():
        return (p / OTTOKG_CLASSES_FILE).exists()
    suffix = p.suffix.lower()
    if suffix in (".graphml", ".gml", ".cypher", ".cql", ".cyp"):
        return True
    if suffix in (".yaml", ".yml", ".json"):
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            return False
        if suffix == ".json":
            try:
                return _json_kind(json.loads(text)) is not None
            except ValueError:
                return False
        # Cheap check on top-level keys, without parsing a (large) Biolink YAML.
        return re.search(r"^(node_types|edge_types)\s*:", text, re.M) is not None
    return False


def read_data_model(path: PathLike, format: Optional[str] = None,
                    partial: bool = False) -> DataModel:
    """Read one data-model file (or compiled OttoKG ontology directory).

    Args:
        path: Location of the model.
        format: Reader name; detected from the file when omitted.
        partial: Skip the cross-reference checks (for overlays merged later).

    Returns:
        The model, with ``source`` set to the path when the file does not name one.

    Raises:
        DataModelError: If the format is unknown, the file cannot be parsed or the model is
            invalid.
    """
    p = Path(path)
    fmt = (format or detect_format(p)).lower()
    if fmt not in _READERS:
        raise DataModelError(f"unknown data-model format {fmt!r}; available: "
                             f"{', '.join(available_formats())}")
    try:
        model = _READERS[fmt](p)
    except DataModelError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DataModelError(f"cannot read {fmt} data model {p}: {exc}") from exc
    if not model.source:
        model.source = str(p)
    return model if partial else model.check()


def read_data_models(paths: Union[PathLike, Sequence[PathLike]],
                     format: Optional[str] = None) -> DataModel:
    """Read and layer one or more data-model files; later files overlay earlier ones.

    References are checked once, on the merged result, so an overlay may refer to types that
    only an earlier file defines.

    Args:
        paths: Model files, base first (a single path is accepted too).
        format: Force one reader for every file (normally detected per file).

    Returns:
        The merged, checked model.

    Raises:
        DataModelError: If no path is given or the merged model is invalid.
    """
    if isinstance(paths, (str, Path)):
        paths = [paths]
    if not paths:
        raise DataModelError("no data-model files given")
    merged = read_data_model(paths[0], format, partial=True)
    for p in paths[1:]:
        merged = merged.merge(read_data_model(p, format, partial=True))
    if len(paths) > 1:
        merged.source = " + ".join(str(p) for p in paths)
    return merged.check()


def load_data_model(source: Any, format: Optional[str] = None) -> Any:
    """Compile a custom graph data model into a validation profile.

    Args:
        source: One or more model files (overlays last), a compiled OttoKG ontology
            directory, a :class:`DataModel`, a dict in the model format, or an OttoKG
            ``GraphSchema`` (anything with ``model_dump()``).
        format: Force a reader for files (normally detected).

    Returns:
        A :class:`~kgxport.biolink.BiolinkProfile` with the model's namespace, ready for
        :class:`~kgxport.biolink.BiolinkValidator`.

    Raises:
        DataModelError: If the model cannot be read or is invalid.

    Example:
        >>> from kgxport import BiolinkValidator, load_data_model
        >>> profile = load_data_model({"namespace": "ferm",
        ...     "node_types": {"Microbe": {}, "Metabolite": {}},
        ...     "edge_types": {"produces": {"signatures": [["Microbe", "Metabolite"]]}}})
        >>> v = BiolinkValidator(profile)
        >>> v.check_triple("ferm:produces", ["ferm:Metabolite"], ["ferm:Microbe"]).codes
        ('domain_violation', 'range_violation')
    """
    if isinstance(source, DataModel):
        model = source.check()
    elif isinstance(source, (str, Path)) or (
            isinstance(source, (list, tuple)) and source
            and all(isinstance(s, (str, Path)) for s in source)):
        model = read_data_models(source, format)
    else:
        model = DataModel.from_dict(source)
    return model.to_profile()


# --------------------------------------------------------------------------- #
# The model itself (YAML / JSON)                                              #
# --------------------------------------------------------------------------- #
@register_reader("yaml", suffixes=(".yaml", ".yml"))
def _read_yaml(path: Path) -> DataModel:
    """Read a YAML data model (the OttoKG schema format).

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    import yaml

    return DataModel.from_dict(yaml.safe_load(path.read_text(encoding="utf-8")) or {},
                               partial=True)


@register_reader("json")
def _read_json(path: Path) -> DataModel:
    """Read a JSON data model (the OttoKG schema format).

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    return DataModel.from_dict(json.loads(path.read_text(encoding="utf-8")), partial=True)


# --------------------------------------------------------------------------- #
# Graph-shaped models: one builder for networkx, node-link, Cytoscape, GraphML #
# --------------------------------------------------------------------------- #
def _pick(attrs: Mapping[str, Any], keys: Sequence[str]) -> Any:
    """First non-empty value of ``attrs`` among ``keys``.

    Args:
        attrs: Attribute mapping to search.
        keys: Candidate keys, in priority order.

    Returns:
        The first value that is not ``None``/empty, else ``None``.
    """
    for k in keys:
        v = attrs.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def from_records(nodes: Iterable[Tuple[Any, Mapping[str, Any]]],
                 edges: Iterable[Tuple[Any, Any, Mapping[str, Any]]],
                 graph: Optional[Mapping[str, Any]] = None, directed: bool = True,
                 partial: bool = False, **meta: Any) -> DataModel:
    """Build a model from a graph whose nodes are node types and edges are relationship types.

    Args:
        nodes: ``(node_id, attributes)`` pairs; the id is the node-type name.
        edges: ``(source_id, target_id, attributes)`` triples; the attributes name the
            relationship type (see the module docstring for the recognised keys).
        graph: Graph-level attributes (model name, namespace, ...).
        directed: When False, each edge allows both orientations.
        partial: Skip the cross-reference checks.
        **meta: Model fields that override ``graph`` (e.g. ``namespace="ferm"``).

    Returns:
        The model.

    Raises:
        DataModelError: If an edge names no relationship type.
    """
    node_types: Dict[str, Dict[str, Any]] = {}
    for node_id, attrs in nodes:
        attrs = dict(attrs or {})
        entry: Dict[str, Any] = {"name": node_name(attrs.get("name") or node_id)}
        for fld, keys in _NODE_KEYS.items():
            value = _pick(attrs, keys)
            if value is not None:
                entry[fld] = value
        node_types[str(node_id)] = entry

    edge_types: Dict[str, Dict[str, Any]] = {}
    for src, tgt, attrs in edges:
        attrs = dict(attrs or {})
        raw = _pick(attrs, _EDGE_TYPE_KEYS)
        if raw is None:
            raise DataModelError(f"edge {src!r} -> {tgt!r} has no relationship type "
                                 f"(set one of: {', '.join(_EDGE_TYPE_KEYS)})")
        name = edge_name(raw)
        entry = edge_types.setdefault(name, {"name": name, "signatures": []})
        for fld, keys in _EDGE_KEYS.items():
            value = _pick(attrs, keys)
            if value is not None and fld not in entry:
                entry[fld] = _truthy(value) if fld == "symmetric" else value
        s = node_types.get(str(src), {}).get("name") or node_name(str(src))
        o = node_types.get(str(tgt), {}).get("name") or node_name(str(tgt))
        for node_id, nm in ((src, s), (tgt, o)):  # endpoints imply their node types
            node_types.setdefault(str(node_id), {"name": nm})
        entry["signatures"].append((s, o))
        if not directed and s != o:
            entry["signatures"].append((o, s))

    data = {k: v for k, v in (graph or {}).items() if k in _MODEL_FIELDS and v not in (None, "")}
    data.update({k: v for k, v in meta.items() if v is not None})
    data["node_types"] = list(node_types.values())
    data["edge_types"] = list(edge_types.values())
    return DataModel.from_dict(data, partial=partial)


def from_networkx(graph: Any, partial: bool = False, edge_id_is_type: bool = False,
                  **meta: Any) -> DataModel:
    """Build a model from a networkx graph of node types connected by relationship types.

    Works with ``Graph``/``DiGraph`` and their multigraph variants; in a multigraph an edge
    without a type attribute uses its key as the relationship type.

    Args:
        graph: The networkx graph (``graph.graph`` supplies model-level fields).
        partial: Skip the cross-reference checks.
        edge_id_is_type: Fall back to an edge's ``id`` attribute for its type (how GraphML/GML
            files written from a multigraph carry the edge key).
        **meta: Model fields overriding ``graph.graph``.

    Returns:
        The model.
    """
    if graph.is_multigraph():
        edges: Iterable = ((u, v, {**({"type": k} if isinstance(k, str) else {}), **d})
                           for u, v, k, d in graph.edges(keys=True, data=True))
    else:
        edges = graph.edges(data=True)
    if edge_id_is_type:  # GraphML/GML store a multigraph key as the edge id
        edges = ((u, v, {**({"type": d["id"]} if "id" in d else {}), **d}) for u, v, d in edges)
    return from_records(graph.nodes(data=True), edges, graph=dict(graph.graph),
                        directed=graph.is_directed(), partial=partial, **meta)


@register_reader("node-link")
def _read_node_link(path: Path) -> DataModel:
    """Read a node-link JSON graph (networkx ``node_link_data`` style).

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    links = data.get("links", data.get("edges", []))
    return from_records(
        ((n.get("id"), n) for n in data.get("nodes", [])),
        ((e.get("source"), e.get("target"), {**({"type": e["key"]} if isinstance(
            e.get("key"), str) else {}), **e}) for e in links),
        graph=data.get("graph", {}), directed=data.get("directed", True), partial=True)


@register_reader("cytoscape")
def _read_cytoscape(path: Path) -> DataModel:
    """Read a Cytoscape.js JSON export (grouped ``{nodes, edges}`` or flat ``elements``).

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    elements = data.get("elements", [])
    if isinstance(elements, dict):
        nodes, edges = elements.get("nodes", []), elements.get("edges", [])
    else:  # flat list; edges are the elements whose data has a source
        nodes = [e for e in elements if "source" not in e.get("data", {})]
        edges = [e for e in elements if "source" in e.get("data", {})]
    return from_records(
        ((n["data"].get("id"), n["data"]) for n in nodes),
        ((e["data"].get("source"), e["data"].get("target"), e["data"]) for e in edges),
        graph=data.get("data", {}), directed=True, partial=True)


def _networkx() -> Any:
    """Import networkx, with an installation hint when it is missing.

    Returns:
        The networkx module.

    Raises:
        DataModelError: If networkx is not installed.
    """
    try:
        import networkx as nx  # type: ignore
    except ImportError as exc:
        raise DataModelError("reading GraphML/GML data models needs networkx: "
                             "pip install 'kgxport[datamodel]'") from exc
    return nx


@register_reader("graphml", suffixes=(".graphml",))
def _read_graphml(path: Path) -> DataModel:
    """Read a GraphML model graph (edge ids are taken as edge type names).

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    return from_networkx(_networkx().read_graphml(path), partial=True, edge_id_is_type=True)


@register_reader("gml", suffixes=(".gml",))
def _read_gml(path: Path) -> DataModel:
    """Read a GML model graph (edge ids are taken as edge type names).

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    return from_networkx(_networkx().read_gml(path), partial=True, edge_id_is_type=True)


# --------------------------------------------------------------------------- #
# Cypher patterns                                                             #
# --------------------------------------------------------------------------- #
_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_STRING_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
# A node pattern; one level of nested parentheses is allowed for values such as date('...').
_NODE_RE = re.compile(r"\(((?:[^()]|\([^()]*\))*)\)")
_REL_RE = re.compile(r"(<)?-\s*\[([^\]]*)\]\s*-(>)?")
_LABELS_RE = re.compile(r":\s*(`[^`]+`|[A-Za-z_][\w]*)")
_VAR_RE = re.compile(r"^\s*([A-Za-z_]\w*)")
_CYPHER_TYPES = {"STRING", "INTEGER", "INT", "FLOAT", "BOOLEAN", "BOOL", "DATE", "DATETIME",
                 "LOCALDATETIME", "ZONED", "POINT", "DURATION", "LIST", "MAP", "ANY", "LONG"}


def _split_top(text: str, sep: str = ",") -> List[str]:
    """Split on ``sep`` outside brackets/parentheses/strings.

    Args:
        text: The text to split.
        sep: The separator character.

    Returns:
        The top-level parts, stripped, empties removed.
    """
    parts, depth, buf, quote = [], 0, [], ""
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _cypher_value_type(value: str) -> str:
    """Infer a property type from a Cypher type name (``STRING``) or an example value.

    Args:
        value: A Cypher type name or a literal value.

    Returns:
        The declared type as written, or an inferred type name.
    """
    v = value.strip()
    head = re.split(r"[^A-Za-z]", v, maxsplit=1)[0].upper()
    if head in _CYPHER_TYPES and v[:1] not in "'\"":
        return v  # a declared type, e.g. STRING or LIST<STRING>
    if v[:1] in "'\"":
        return "string"
    if v[:1] == "[":
        return "list"
    if v.lower() in ("true", "false"):
        return "boolean"
    if re.fullmatch(r"[-+]?\d+", v):
        return "integer"
    if re.fullmatch(r"[-+]?(\d+\.\d*|\.\d+)([eE][-+]?\d+)?", v):
        return "float"
    fn = v.split("(", 1)[0].strip().lower()
    if fn in ("date", "datetime", "localdatetime"):
        return fn
    return "any"


def _cypher_props(body: str) -> List[Dict[str, Any]]:
    """Parse a ``{key: TYPE_or_value, ...}`` map into property definitions.

    Args:
        body: A node or relationship pattern body containing a property map.

    Returns:
        A list of ``{"name", "type", "required"}`` dicts (empty when there is no map).
    """
    m = re.search(r"\{(.*)\}", body, re.S)
    if not m:
        return []
    props = []
    for item in _split_top(m.group(1)):
        key, sep, value = item.partition(":")
        key = key.strip().strip("`")
        if not key:
            continue
        required = value.strip().endswith("!")  # `name: STRING!` (GraphQL-style marker)
        props.append({"name": key,
                      "type": _cypher_value_type(value.rstrip("! ")) if sep else "any",
                      "required": required})
    return props


def _cypher_node(body: str, variables: Dict[str, str]) -> Tuple[Optional[str], List[str], list]:
    """Resolve a node pattern body to ``(type, extra labels, properties)``.

    Args:
        body: The text inside the node pattern's parentheses.
        variables: ``{variable: label}`` bindings seen so far; updated when the pattern binds a
            labelled variable.

    Returns:
        A ``(type, extra_labels, properties)`` tuple; ``type`` is ``None`` for an unlabelled,
        unbound pattern.
    """
    head = body.split("{", 1)[0]
    labels = [lab.strip("`") for lab in _LABELS_RE.findall(head)]
    var = _VAR_RE.match(head)
    var_name = var.group(1) if var else None
    if labels:
        if var_name:
            variables[var_name] = labels[0]
        return labels[0], labels[1:], _cypher_props(body)
    return (variables.get(var_name) if var_name else None), [], _cypher_props(body)


def _adjacent(text: str, pos: int, index: Any, before: bool) -> Optional[int]:
    """Start offset of the node pattern touching ``pos`` (only whitespace between), else None.

    Args:
        text: The Cypher text.
        pos: Offset of a relationship pattern's start (``before=True``) or end.
        index: Mapping (or set) of node-pattern boundary offsets to node-pattern starts.
        before: Look left of ``pos`` when true, right of it otherwise.

    Returns:
        The adjacent node pattern's start offset, or ``None``.
    """
    if before:
        j = pos
        while j > 0 and text[j - 1].isspace():
            j -= 1
        return index.get(j)
    j = pos
    while j < len(text) and text[j].isspace():
        j += 1
    return j if j in index else None


def parse_cypher(text: str, partial: bool = False, **meta: Any) -> DataModel:
    """Build a model from Cypher path patterns.

    Every ``(a:Label {props})-[:TYPE {props}]->(b:Label)`` pattern (in ``CREATE``, ``MERGE`` or
    ``MATCH`` clauses alike) declares the node types, a relationship type and the
    ``(Label, Label)`` signature; ``<-[...]-`` is read right to left and an undirected
    ``-[...]-`` allows both orientations. Variables bound earlier resolve later bare references
    (``(d)``). ``[:A|B]`` declares both types. Property maps may hold types
    (``{name: STRING, mw: FLOAT}``; a trailing ``!`` marks a required property) or example
    values (``{name: 'x', n: 3}``), whose type is inferred. A node with several labels
    (``(:Drug:ChemicalEntity)``) takes the first as its type and the others as parents.

    Args:
        text: Cypher source.
        partial: Skip the cross-reference checks.
        **meta: Model fields (``name``, ``namespace``...).

    Returns:
        The model.
    """
    clean = _STRING_RE.sub(lambda m: "'" + "x" * (len(m.group(0)) - 2) + "'",
                           _COMMENT_RE.sub(" ", text))
    original = _COMMENT_RE.sub(" ", text)
    variables: Dict[str, str] = {}
    node_types: Dict[str, Dict[str, Any]] = {}
    edge_types: Dict[str, Dict[str, Any]] = {}

    def add_node(label: str, extra: List[str], props: list) -> str:
        name = node_name(label)
        entry = node_types.setdefault(name, {"name": name, "parents": [], "properties": []})
        entry["parents"] = list(dict.fromkeys(entry["parents"] + [node_name(x) for x in extra]))
        known = {p["name"] for p in entry["properties"]}
        entry["properties"] += [p for p in props if p["name"] not in known]
        for x in extra:
            node_types.setdefault(node_name(x), {"name": node_name(x), "parents": [],
                                                 "properties": []})
        return name

    tokens = sorted([("node", m) for m in _NODE_RE.finditer(clean)]
                    + [("rel", m) for m in _REL_RE.finditer(clean)], key=lambda t: t[1].start())
    resolved: Dict[int, Optional[str]] = {}
    for kind, m in tokens:
        if kind == "node":
            body = original[m.start(1):m.end(1)]
            label, extra, props = _cypher_node(body, variables)
            resolved[m.start()] = add_node(label, extra, props) if label else None

    nodes_by_end = {m.end(): m.start() for kind, m in tokens if kind == "node"}
    nodes_by_start = {m.start() for kind, m in tokens if kind == "node"}
    for kind, m in tokens:
        if kind != "rel":
            continue
        left = _adjacent(clean, m.start(), nodes_by_end, before=True)
        right = _adjacent(clean, m.end(), nodes_by_start, before=False)
        if left is None or right is None:
            continue
        s, o = resolved.get(left), resolved.get(right)
        if not s or not o:
            continue
        body = original[m.start(2):m.end(2)]
        head = body.split("{", 1)[0]
        types = [t.strip().lstrip(":").strip().strip("`")
                 for t in head.split(":", 1)[1].split("|")] if ":" in head else []
        props = _cypher_props(body)
        for t in filter(None, types):
            name = edge_name(t)
            entry = edge_types.setdefault(name, {"name": name, "signatures": [],
                                                 "properties": []})
            known = {p["name"] for p in entry["properties"]}
            entry["properties"] += [p for p in props if p["name"] not in known]
            pair = (s, o) if not m.group(1) else (o, s)
            entry["signatures"].append(pair)
            if not m.group(1) and not m.group(3) and s != o:  # undirected
                entry["signatures"].append((o, s))

    data = dict(meta)
    data["node_types"] = list(node_types.values())
    data["edge_types"] = list(edge_types.values())
    return DataModel.from_dict(data, partial=partial)


@register_reader("cypher", suffixes=(".cypher", ".cql", ".cyp"))
def _read_cypher(path: Path) -> DataModel:
    """Read a Cypher schema script (``CREATE``/``MERGE`` patterns); the file stem names it.

    Args:
        path: The file to read.

    Returns:
        The (unchecked) model.
    """
    return parse_cypher(path.read_text(encoding="utf-8"), partial=True, name=path.stem)


# --------------------------------------------------------------------------- #
# Compiled OttoKG ontology directories                                        #
# --------------------------------------------------------------------------- #
@register_reader("ottokg")
def _read_ottokg(path: Path) -> DataModel:
    """Read a compiled OttoKG ontology directory (``biolink_classes.json`` + predicates).

    This is what OttoKG grounded a graph against, so validating its KGX output against the
    directory checks exactly the schema the extractor used. Directories without a ``schema``
    block (Biolink builds of earlier OttoKG versions) are read with the ``biolink`` namespace.

    Args:
        path: The ontology directory.

    Returns:
        The (unchecked) model.
    """
    classes = json.loads((path / OTTOKG_CLASSES_FILE).read_text(encoding="utf-8"))
    preds = json.loads((path / OTTOKG_PREDICATES_FILE).read_text(encoding="utf-8"))
    preds = preds.get("predicates", []) if isinstance(preds, dict) else preds
    parents = classes.get("parents") or {k: ([v] if v else [])
                                         for k, v in (classes.get("hierarchy") or {}).items()}
    meta = dict(classes.get("schema") or {
        "name": "Biolink Model (OttoKG subset)", "namespace": "biolink",
        "version": classes.get("biolink_version", ""),
        "source": classes.get("biolink_source", "")})
    terms = {t["class"]: t for t in classes.get("class_terms") or []}
    prefixes = classes.get("curie_prefixes") or {}
    nodes = []
    for name, ps in parents.items():
        t = terms.get(name, {})
        nodes.append({"name": name, "label": t.get("label", ""),
                      "description": t.get("description", ""), "parents": ps,
                      "aliases": t.get("aliases", []), "id_prefixes": prefixes.get(name, []),
                      "properties": t.get("properties", [])})
    edges = []
    for p in preds:
        edges.append({"name": p["predicate"], "label": p.get("label", ""),
                      "description": p.get("definition", ""), "domain": p.get("domain", []),
                      "range": p.get("range", []), "signatures": p.get("signatures", []),
                      "parents": p.get("parents", []), "aliases": p.get("aliases", []),
                      "inverse": p.get("inverse") or None,
                      "symmetric": p.get("symmetric", False),
                      "properties": p.get("properties", [])})
    data = {k: v for k, v in meta.items() if k in _MODEL_FIELDS}
    data.update(node_types=nodes, edge_types=edges)
    return DataModel.from_dict(data, partial=True)


__all__ = ["OTTOKG_CLASSES_FILE", "available_formats", "detect_format", "from_networkx",
           "from_records", "is_data_model", "load_data_model", "parse_cypher",
           "read_data_model", "read_data_models", "register_reader"]
