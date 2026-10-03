"""Compiled, version-aware view of the Biolink Model used for fast validation.

A :class:`BiolinkProfile` holds exactly what validation and typing need from the Biolink
Model, in flat lookup tables:

* classes: parents (``is_a`` + mixins + ``union_of``), ``id_prefixes``, abstract/mixin/
  deprecated flags;
* predicates (slots descending from ``related to``): domain/range (inherited along ``is_a``
  when not declared), flags, canonical direction and inverse;
* qualifier slots, slot value types (for database typing), and enum values.

Subsumption is pre-computed as **integer bitmasks**: every class gets one bit, and each class's
ancestor closure is the OR of its ancestors' bits. "Is category C (a descendant of) any class
in D?" is then ``anc_mask[C] & mask(D) != 0`` — one machine operation instead of a graph walk.

Profiles are obtained with :func:`load_profile`, which resolves the configured Biolink version
(``master`` by default, a release tag, ``bundled``, or a local file), downloads and compiles
the model YAML when needed, and caches the result on disk and in memory. See
``docs/biolink-versioning.md``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from .._version import __version__
from ..config import Settings, get_settings
from ..kgx.encode import BIOLINK_PREFIX, class_label_to_name, slot_label_to_name

logger = logging.getLogger(__name__)

#: Profile JSON format version (bumped on incompatible changes).
PROFILE_FORMAT = 1
#: Bundled snapshot shipped with the package.
BUNDLED_PROFILE = Path(__file__).resolve().parent.parent / "data" / "biolink" / "biolink-model.json.gz"
#: Refs that move over time (cached with a TTL rather than forever).
MOVING_REFS = frozenset({"master", "main", "latest"})

_TAG_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
_LINKML_SCALARS = {
    "boolean": "bool", "integer": "int", "float": "float", "double": "float",
    "decimal": "float",
}


class BiolinkProfileError(RuntimeError):
    """Raised when a Biolink profile cannot be resolved, downloaded or parsed."""


@dataclass(frozen=True)
class ClassInfo:
    """A Biolink class.

    Attributes:
        name: PascalCase class name (``ChemicalEntity``).
        parents: Direct parents: ``is_a`` first, then mixins and unions it belongs to.
        id_prefixes: Preferred CURIE prefixes for instances of the class.
        abstract: Whether the class is abstract.
        mixin: Whether the class is a mixin.
        deprecated: Whether the class is deprecated.
    """

    name: str
    parents: Tuple[str, ...] = ()
    id_prefixes: Tuple[str, ...] = ()
    abstract: bool = False
    mixin: bool = False
    deprecated: bool = False


@dataclass(frozen=True)
class PredicateInfo:
    """A Biolink predicate (a slot descending from ``related to``).

    Attributes:
        name: snake_case slot name (``treats``).
        domain: Allowed subject classes (empty = unconstrained).
        range: Allowed object classes (empty = unconstrained).
        parents: Direct parent predicates (``is_a`` then mixins).
        abstract: Whether the predicate is abstract.
        mixin: Whether the predicate is a mixin.
        deprecated: Whether the predicate is deprecated.
        canonical: Whether the predicate is annotated as the canonical direction.
        inverse: The inverse predicate name, if declared.
        symmetric: Whether the predicate is symmetric.
    """

    name: str
    domain: Tuple[str, ...] = ()
    range: Tuple[str, ...] = ()
    parents: Tuple[str, ...] = ()
    abstract: bool = False
    mixin: bool = False
    deprecated: bool = False
    canonical: bool = False
    inverse: Optional[str] = None
    symmetric: bool = False

    @property
    def curie(self) -> str:
        """The predicate CURIE (``biolink:treats``)."""
        return BIOLINK_PREFIX + self.name


def _truthy(value: Any) -> bool:
    """Interpret YAML flags that may be booleans or strings (``deprecated: 'true'``).

    Args:
        value: The YAML value.

    Returns:
        True for truthy flags.
    """
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "no", "0")
    return bool(value)


class BiolinkProfile:
    """Flat, bitmask-compiled Biolink lookup tables.

    Build one with :func:`load_profile`, :meth:`from_model` (a parsed Biolink YAML),
    :meth:`from_tables` (a custom/subset schema) or :meth:`from_dict` (a saved profile).

    Args:
        classes: Class table keyed by PascalCase name.
        predicates: Predicate table keyed by snake_case name.
        qualifiers: Names of qualifier slots.
        slot_types: ``{slot: type}`` for database typing (``"bool"``, ``"float[]"``, ...).
        enums: ``{enum_name: permissible values}``.
        slot_enums: ``{slot: enum_name}`` for enum-ranged slots.
        meta: Provenance (``biolink_version``, ``ref``, ``source``, ``sha256``, ...).
    """

    def __init__(self, classes: Mapping[str, ClassInfo], predicates: Mapping[str, PredicateInfo],
                 qualifiers: Iterable[str] = (), slot_types: Optional[Mapping[str, str]] = None,
                 enums: Optional[Mapping[str, Iterable[str]]] = None,
                 slot_enums: Optional[Mapping[str, str]] = None,
                 meta: Optional[Mapping[str, Any]] = None) -> None:
        """Store the tables and pre-compute the ancestor bitmasks."""
        self.classes: Dict[str, ClassInfo] = dict(classes)
        self.predicates: Dict[str, PredicateInfo] = dict(predicates)
        self.qualifiers: FrozenSet[str] = frozenset(qualifiers)
        self.slot_types: Dict[str, str] = dict(slot_types or {})
        self.enums: Dict[str, FrozenSet[str]] = {k: frozenset(v) for k, v in (enums or {}).items()}
        self.slot_enums: Dict[str, str] = dict(slot_enums or {})
        self.meta: Dict[str, Any] = dict(meta or {})
        self._bit: Dict[str, int] = {c: 1 << i for i, c in enumerate(sorted(self.classes))}
        self._anc: Dict[str, int] = {}
        for c in self.classes:
            self._anc[c] = self._closure_mask(c)
        self._class_cache: Dict[str, Optional[str]] = {}
        self._pred_cache: Dict[str, Optional[str]] = {}
        self._mask_cache: Dict[Tuple[str, ...], int] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ basics
    @property
    def version(self) -> str:
        """The Biolink Model version string recorded in the profile (``"unknown"`` if absent)."""
        return str(self.meta.get("biolink_version") or "unknown")

    def __repr__(self) -> str:
        """Short description."""
        return (f"BiolinkProfile(version={self.version!r}, classes={len(self.classes)}, "
                f"predicates={len(self.predicates)})")

    def _closure_mask(self, cls: str) -> int:
        """OR of the bits of ``cls`` and all its ancestors.

        Args:
            cls: Class name.

        Returns:
            The ancestor bitmask.
        """
        mask, stack, seen = 0, [cls], set()
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            mask |= self._bit.get(c, 0)
            info = self.classes.get(c)
            if info is not None:
                stack.extend(p for p in info.parents if p not in seen)
        return mask

    # ------------------------------------------------------------------ names
    def normalize_class(self, name: Any) -> Optional[str]:
        """Resolve a category to a known PascalCase class name.

        Accepts ``biolink:Drug``, ``Drug``, ``drug`` or ``"chemical entity"``; CURIEs with a
        non-Biolink prefix resolve to ``None``.

        Args:
            name: The category.

        Returns:
            The class name, or ``None`` if it is not a Biolink class.
        """
        key = str(name or "").strip()
        hit = self._class_cache.get(key, ...)
        if hit is not ...:
            return hit  # type: ignore[return-value]
        result: Optional[str] = None
        if key:
            prefix, _, local = key.rpartition(":")
            if not prefix or prefix.lower() == "biolink":
                if local in self.classes:
                    result = local
                else:
                    cand = class_label_to_name(local)
                    result = cand if cand in self.classes else None
        self._class_cache[key] = result
        return result

    def normalize_predicate(self, name: Any) -> Optional[str]:
        """Resolve a predicate to a known snake_case predicate name.

        Args:
            name: ``biolink:treats``, ``treats`` or ``"gene associated with condition"``.

        Returns:
            The predicate name, or ``None`` if unknown (or not a Biolink CURIE).
        """
        key = str(name or "").strip()
        hit = self._pred_cache.get(key, ...)
        if hit is not ...:
            return hit  # type: ignore[return-value]
        result: Optional[str] = None
        if key:
            prefix, _, local = key.rpartition(":")
            if not prefix or prefix.lower() == "biolink":
                cand = slot_label_to_name(local)
                result = cand if cand in self.predicates else None
        self._pred_cache[key] = result
        return result

    def predicate(self, name: Any) -> Optional[PredicateInfo]:
        """Look up a predicate by any accepted spelling.

        Args:
            name: Predicate name or CURIE.

        Returns:
            The :class:`PredicateInfo`, or ``None``.
        """
        p = self.normalize_predicate(name)
        return self.predicates.get(p) if p else None

    # ------------------------------------------------------------------ subsumption
    def ancestors(self, cls: str) -> List[str]:
        """Return a class and all its ancestors (is_a, mixins, unions).

        Args:
            cls: Class name (any accepted spelling).

        Returns:
            Sorted ancestor names including ``cls`` itself (empty if unknown).
        """
        c = self.normalize_class(cls)
        if c is None:
            return []
        mask = self._anc[c]
        return sorted(name for name, bit in self._bit.items() if mask & bit)

    def categories_mask(self, categories: Iterable[Any]) -> int:
        """OR of the ancestor masks of every known category (unknown ones are ignored).

        Args:
            categories: Category names/CURIEs.

        Returns:
            The combined mask (0 when no category is known).
        """
        key = categories if type(categories) is tuple else tuple(str(c) for c in categories)
        hit = self._mask_cache.get(key)
        if hit is not None:
            return hit
        mask = 0
        for c in key:
            name = self.normalize_class(c)
            if name is not None:
                mask |= self._anc[name]
        with self._lock:
            if len(self._mask_cache) < 65536:
                self._mask_cache[key] = mask
        return mask

    def classes_mask(self, classes: Iterable[str]) -> int:
        """OR of the *own* bits of ``classes`` (used for domain/range sets).

        Args:
            classes: Class names.

        Returns:
            The mask (0 when none is known).
        """
        mask = 0
        for c in classes:
            name = self.normalize_class(c)
            if name is not None:
                mask |= self._bit[name]
        return mask

    def satisfies(self, categories: Iterable[Any], allowed: Sequence[str]) -> bool:
        """Whether any category is (a descendant of) any allowed class.

        An empty ``allowed`` is unconstrained (always True).

        Args:
            categories: Category names/CURIEs.
            allowed: Allowed class names.

        Returns:
            True if the constraint holds.
        """
        if not allowed:
            return True
        return bool(self.categories_mask(categories) & self.classes_mask(allowed))

    def is_subclass_of(self, cls: str, parent: str) -> bool:
        """Whether ``cls`` equals or descends from ``parent``.

        Args:
            cls: Candidate class.
            parent: Candidate ancestor.

        Returns:
            True if subsumed.
        """
        return self.satisfies([cls], [parent])

    # ------------------------------------------------------------------ construction
    @classmethod
    def from_model(cls, model: Mapping[str, Any], *, meta: Optional[Mapping[str, Any]] = None
                   ) -> "BiolinkProfile":
        """Compile a parsed Biolink Model YAML (``yaml.safe_load`` output).

        Args:
            model: The parsed YAML with ``classes``, ``slots``, ``types`` and ``enums``.
            meta: Extra provenance merged into the profile meta.

        Returns:
            The compiled profile.
        """
        raw_classes: Mapping[str, Any] = model.get("classes") or {}
        raw_slots: Mapping[str, Any] = model.get("slots") or {}
        raw_types: Mapping[str, Any] = model.get("types") or {}
        raw_enums: Mapping[str, Any] = model.get("enums") or {}

        cname = {label: class_label_to_name(label) for label in raw_classes}
        unions: Dict[str, List[str]] = {}
        for label, cdef in raw_classes.items():
            for member in (cdef or {}).get("union_of") or []:
                unions.setdefault(class_label_to_name(member), []).append(cname[label])
        classes: Dict[str, ClassInfo] = {}
        for label, cdef in raw_classes.items():
            cdef = cdef or {}
            parents: List[str] = []
            if cdef.get("is_a"):
                parents.append(class_label_to_name(cdef["is_a"]))
            parents += [class_label_to_name(m) for m in cdef.get("mixins") or []]
            parents += unions.get(cname[label], [])
            classes[cname[label]] = ClassInfo(
                name=cname[label], parents=tuple(dict.fromkeys(parents)),
                id_prefixes=tuple(dict.fromkeys(cdef.get("id_prefixes") or [])),
                abstract=_truthy(cdef.get("abstract")), mixin=_truthy(cdef.get("mixin")),
                deprecated=_truthy(cdef.get("deprecated")))

        def slot_parents(label: str) -> List[str]:
            sdef = raw_slots.get(label) or {}
            out = [sdef["is_a"]] if sdef.get("is_a") else []
            return out + list(sdef.get("mixins") or [])

        def slot_ancestors(label: str) -> List[str]:
            seen: Dict[str, None] = {}
            stack = [label]
            while stack:
                s = stack.pop(0)
                if s in seen:
                    continue
                seen[s] = None
                stack.extend(slot_parents(s))
            return list(seen)

        def inherited(label: str, key: str) -> Optional[str]:
            for s in slot_ancestors(label):  # breadth-first: own value, then nearest parent
                val = (raw_slots.get(s) or {}).get(key)
                if val:
                    return val
            return None

        predicates: Dict[str, PredicateInfo] = {}
        qualifiers: List[str] = []
        for label, sdef in raw_slots.items():
            sdef = sdef or {}
            anc = slot_ancestors(label)
            name = slot_label_to_name(label)
            if "qualifier" in anc and label != "qualifier":
                qualifiers.append(name)
            if "related to" not in anc:
                continue
            dom, rng = inherited(label, "domain"), inherited(label, "range")
            ann = sdef.get("annotations") or {}
            canonical = ann.get("canonical_predicate")
            if isinstance(canonical, Mapping):
                canonical = canonical.get("value")
            predicates[name] = PredicateInfo(
                name=name,
                domain=(class_label_to_name(dom),) if dom and dom in raw_classes else (),
                range=(class_label_to_name(rng),) if rng and rng in raw_classes else (),
                parents=tuple(slot_label_to_name(p) for p in slot_parents(label)),
                abstract=_truthy(sdef.get("abstract")), mixin=_truthy(sdef.get("mixin")),
                deprecated=_truthy(sdef.get("deprecated")), canonical=_truthy(canonical),
                inverse=slot_label_to_name(sdef["inverse"]) if sdef.get("inverse") else None,
                symmetric=_truthy(sdef.get("symmetric")))

        # Biolink often declares ``inverse`` on one side only; make it symmetric so a
        # non-canonical predicate can always find its canonical inverse.
        for name, info in list(predicates.items()):
            inv = predicates.get(info.inverse) if info.inverse else None
            if inv is not None and inv.inverse is None:
                predicates[inv.name] = PredicateInfo(**{**asdict(inv), "inverse": name})

        def base_type(type_name: str) -> str:
            seen = set()
            t = type_name
            while t in raw_types and t not in seen:
                seen.add(t)
                nxt = (raw_types.get(t) or {}).get("typeof")
                if not nxt:
                    break
                t = nxt
            return _LINKML_SCALARS.get(str(t).lower(), "str")

        slot_types: Dict[str, str] = {}
        slot_enums: Dict[str, str] = {}
        for label, sdef in raw_slots.items():
            sdef = sdef or {}
            name = slot_label_to_name(label)
            rng = inherited(label, "range")
            scalar = "str"
            if rng:
                if rng in raw_enums:
                    slot_enums[name] = rng
                elif rng not in raw_classes:
                    scalar = base_type(rng)
            multivalued = _truthy(sdef.get("multivalued"))
            if name in predicates:  # predicates are relationship types, not properties
                continue
            slot_types[name] = scalar + ("[]" if multivalued else "")

        enums = {name: list((edef or {}).get("permissible_values") or {})
                 for name, edef in raw_enums.items()}
        full_meta = {"format": PROFILE_FORMAT, "biolink_version": str(model.get("version") or ""),
                     "compiled_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "kgxport_version": __version__, **dict(meta or {})}
        return cls(classes, predicates, qualifiers, slot_types, enums, slot_enums, full_meta)

    @classmethod
    def from_tables(cls, parents: Mapping[str, Sequence[str]],
                    predicates: Iterable[Mapping[str, Any]],
                    id_prefixes: Optional[Mapping[str, Sequence[str]]] = None,
                    qualifiers: Iterable[str] = (), slot_types: Optional[Mapping[str, str]] = None,
                    meta: Optional[Mapping[str, Any]] = None) -> "BiolinkProfile":
        """Build a profile from plain tables (e.g. a host application's Biolink subset).

        Args:
            parents: ``{class: [parent, ...]}`` multi-parent class graph.
            predicates: Records with ``predicate`` (name or CURIE) and optional ``domain`` /
                ``range`` lists of class names, and optional ``deprecated``/``abstract``/
                ``canonical``/``inverse`` flags.
            id_prefixes: Optional ``{class: [prefix, ...]}``.
            qualifiers: Qualifier slot names.
            slot_types: Optional ``{slot: type}``.
            meta: Provenance (e.g. ``{"biolink_version": "4.2.6", "source": "subset"}``).

        Returns:
            The profile.
        """
        names = set(parents) | {p for ps in parents.values() for p in ps}
        id_prefixes = id_prefixes or {}
        classes = {c: ClassInfo(name=c, parents=tuple(parents.get(c, ())),
                                id_prefixes=tuple(id_prefixes.get(c, ())))
                   for c in names if c}
        preds: Dict[str, PredicateInfo] = {}
        for p in predicates:
            name = slot_label_to_name(str(p["predicate"]))

            def _as_tuple(v: Any) -> Tuple[str, ...]:
                if not v:
                    return ()
                return tuple([v] if isinstance(v, str) else v)

            preds[name] = PredicateInfo(
                name=name, domain=_as_tuple(p.get("domain")), range=_as_tuple(p.get("range")),
                abstract=bool(p.get("abstract")), deprecated=bool(p.get("deprecated")),
                canonical=bool(p.get("canonical", True)),
                inverse=slot_label_to_name(p["inverse"]) if p.get("inverse") else None,
                symmetric=bool(p.get("symmetric")))
        full_meta = {"format": PROFILE_FORMAT, "source": "tables",
                     "kgxport_version": __version__, **dict(meta or {})}
        return cls(classes, preds, qualifiers, slot_types, meta=full_meta)

    # ------------------------------------------------------------------ (de)serialization
    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a JSON-compatible dict.

        Returns:
            The profile as plain data.
        """
        return {
            "meta": self.meta,
            "classes": {k: {f: v for f, v in asdict(c).items() if f != "name" and v}
                        for k, c in sorted(self.classes.items())},
            "predicates": {k: {f: v for f, v in asdict(p).items() if f != "name" and v}
                           for k, p in sorted(self.predicates.items())},
            "qualifiers": sorted(self.qualifiers),
            "slot_types": dict(sorted(self.slot_types.items())),
            "enums": {k: sorted(v) for k, v in sorted(self.enums.items())},
            "slot_enums": dict(sorted(self.slot_enums.items())),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BiolinkProfile":
        """Rebuild a profile serialized with :meth:`to_dict`.

        Args:
            data: The serialized profile.

        Returns:
            The profile.

        Raises:
            BiolinkProfileError: If the format version is unsupported.
        """
        meta = dict(data.get("meta") or {})
        if int(meta.get("format", PROFILE_FORMAT)) > PROFILE_FORMAT:
            raise BiolinkProfileError(f"profile format {meta.get('format')} is newer than "
                                      f"this kgxport supports ({PROFILE_FORMAT}); upgrade kgxport")

        def tup(d: Mapping[str, Any], *keys: str) -> Dict[str, Any]:
            out = dict(d)
            for k in keys:
                if k in out:
                    out[k] = tuple(out[k])
            return out

        classes = {k: ClassInfo(name=k, **tup(v, "parents", "id_prefixes"))
                   for k, v in (data.get("classes") or {}).items()}
        preds = {k: PredicateInfo(name=k, **tup(v, "domain", "range", "parents"))
                 for k, v in (data.get("predicates") or {}).items()}
        return cls(classes, preds, data.get("qualifiers") or (), data.get("slot_types"),
                   data.get("enums"), data.get("slot_enums"), meta)

    def save(self, path: "os.PathLike[str] | str") -> Path:
        """Write the profile as JSON (gzip-compressed when the path ends in ``.gz``).

        Args:
            path: Output path.

        Returns:
            The written path.
        """
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))
        tmp = p.with_name(p.name + f".tmp{os.getpid()}")
        if p.suffix == ".gz":
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                fh.write(payload)
        else:
            tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, p)  # atomic: concurrent workers never read a half-written cache
        return p

    @classmethod
    def load_file(cls, path: "os.PathLike[str] | str") -> "BiolinkProfile":
        """Load a profile from a compiled JSON(.gz) or a Biolink Model YAML file.

        Args:
            path: File path.

        Returns:
            The profile.

        Raises:
            BiolinkProfileError: If the file cannot be parsed.
        """
        p = Path(path)
        name = p.name.lower()
        try:
            if name.endswith((".yaml", ".yml")):
                text = p.read_text(encoding="utf-8")
                return compile_yaml(text, meta={"source": str(p), "ref": "file"})
            opener = gzip.open if name.endswith(".gz") else open
            with opener(p, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
                return cls.from_dict(json.load(fh))
        except BiolinkProfileError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface any parse error uniformly
            raise BiolinkProfileError(f"cannot load Biolink profile from {p}: {exc}") from exc


# ---------------------------------------------------------------------- compile + resolve
def compile_yaml(text: str, meta: Optional[Mapping[str, Any]] = None) -> BiolinkProfile:
    """Compile Biolink Model YAML text into a profile.

    Args:
        text: The ``biolink-model.yaml`` content.
        meta: Extra provenance (``source``, ``ref``).

    Returns:
        The compiled profile, with the YAML's SHA-256 recorded in ``meta``.

    Raises:
        BiolinkProfileError: If PyYAML is missing or the text is not a Biolink model.
    """
    try:
        import yaml  # type: ignore
    except ImportError as exc:  # pragma: no cover - PyYAML is a core dependency
        raise BiolinkProfileError("compiling a Biolink YAML needs PyYAML") from exc
    model = yaml.safe_load(text)
    if not isinstance(model, dict) or "classes" not in model or "slots" not in model:
        raise BiolinkProfileError("not a Biolink Model YAML (no classes/slots)")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return BiolinkProfile.from_model(model, meta={"sha256": sha, **dict(meta or {})})


def _git_refs(version: str) -> List[str]:
    """Candidate git refs for a user-facing version string.

    ``"4.2.6"`` -> ``["v4.2.6", "4.2.6"]``; branches are returned unchanged.

    Args:
        version: Version or branch name.

    Returns:
        Refs to try, in order.
    """
    m = _TAG_RE.match(version)
    if m:
        return [f"v{m.group(1)}", m.group(1)]
    return [version]


def _cache_path(settings: Settings, ref: str) -> Path:
    """Location of the cached compiled profile for ``ref``.

    Args:
        settings: kgxport settings.
        ref: Git ref.

    Returns:
        The cache file path.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", ref)
    return Path(settings.cache_dir) / "biolink" / f"biolink-{safe}.json.gz"


def _download(url: str, timeout: float = 60.0) -> str:
    """Download a text file over HTTPS.

    Args:
        url: The URL.
        timeout: Socket timeout in seconds.

    Returns:
        The decoded text.
    """
    req = urllib.request.Request(url, headers={"User-Agent": f"kgxport/{__version__}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - https URL
        return resp.read().decode("utf-8")


def bundled_profile() -> BiolinkProfile:
    """Return the Biolink snapshot shipped inside the package (no network).

    Returns:
        The bundled profile; its ``meta`` records the Biolink version and source commit.
    """
    return BiolinkProfile.load_file(BUNDLED_PROFILE)


_MEMO: Dict[Tuple[str, str, str], BiolinkProfile] = {}
_MEMO_LOCK = threading.Lock()


def load_profile(version: Optional[str] = None, *, settings: Optional[Settings] = None,
                 refresh: bool = False, allow_fallback: Optional[bool] = None) -> BiolinkProfile:
    """Resolve, download/compile if needed, and cache a Biolink profile.

    Resolution order for ``version`` (default: ``settings.biolink_version``, i.e.
    ``KGXPORT_BIOLINK_VERSION`` or ``"master"``):

    1. ``"bundled"`` -> the snapshot shipped with kgxport;
    2. an existing file path -> loaded directly (YAML is compiled);
    3. a git ref (``master``, ``v4.2.6``, ``4.2.6``) -> on-disk cache if fresh (pinned tags
       never expire; ``master`` expires after ``biolink_ttl_hours``), else the bundled
       snapshot when it *is* that tag, else download + compile + cache.

    If a download fails, moving refs (``master``) fall back to a stale cache entry or the
    bundled snapshot with a warning; pinned tags raise unless ``allow_fallback=True``.

    Args:
        version: Biolink reference (see above).
        settings: Settings supplying defaults, URL template and cache directory.
        refresh: Ignore the caches and download again.
        allow_fallback: Permit falling back to a stale/bundled profile on download failure
            (default: True for moving refs, False for pinned tags).

    Returns:
        The profile. Its ``meta`` records ``biolink_version``, ``ref``, ``source`` and
        ``sha256`` so outputs can be traced to the exact model they were validated against.

    Raises:
        BiolinkProfileError: If the profile cannot be obtained.
    """
    settings = settings or get_settings()
    version = (version or settings.biolink_version or "master").strip()
    memo_key = (version, settings.biolink_url, str(settings.cache_dir))
    if not refresh:
        with _MEMO_LOCK:
            hit = _MEMO.get(memo_key)
        if hit is not None:
            return hit
    profile = _resolve(version, settings, refresh, allow_fallback)
    with _MEMO_LOCK:
        _MEMO[memo_key] = profile
    return profile


def clear_profile_cache() -> None:
    """Forget profiles memoized in this process (the on-disk cache is kept)."""
    with _MEMO_LOCK:
        _MEMO.clear()


def _resolve(version: str, settings: Settings, refresh: bool,
             allow_fallback: Optional[bool]) -> BiolinkProfile:
    """Implementation of :func:`load_profile` without the in-process memo.

    Args:
        version: Biolink reference.
        settings: Settings.
        refresh: Bypass caches.
        allow_fallback: Fallback policy (see :func:`load_profile`).

    Returns:
        The profile.
    """
    if version.lower() == "bundled":
        return bundled_profile()
    if os.path.exists(version):
        return BiolinkProfile.load_file(version)

    moving = version.lower() in MOVING_REFS
    if allow_fallback is None:
        allow_fallback = moving
    refs = _git_refs(version)
    cache = _cache_path(settings, refs[0])
    if not refresh and cache.exists():
        age_h = (time.time() - cache.stat().st_mtime) / 3600.0
        if not moving or age_h < settings.biolink_ttl_hours:
            try:
                return BiolinkProfile.load_file(cache)
            except BiolinkProfileError:
                logger.warning("ignoring unreadable Biolink cache %s", cache)
    if not moving and not refresh:
        try:
            snap = bundled_profile()
            if _TAG_RE.match(version) and snap.version == _TAG_RE.match(version).group(1):
                return snap
        except BiolinkProfileError:  # pragma: no cover - broken install
            pass

    errors: List[str] = []
    for ref in refs:
        url = settings.biolink_url.format(ref=ref)
        try:
            text = _download(url)
        except Exception as exc:  # noqa: BLE001 - network errors vary by platform
            errors.append(f"{url}: {exc}")
            continue
        profile = compile_yaml(text, meta={"ref": ref, "source": url})
        try:
            profile.save(cache)
        except OSError as exc:  # read-only home, etc.: still usable, just not cached
            logger.warning("could not cache Biolink profile at %s: %s", cache, exc)
        logger.info("compiled Biolink %s (ref %s) from %s", profile.version, ref, url)
        return profile

    msg = f"could not download Biolink Model for {version!r}: " + "; ".join(errors)
    if not allow_fallback:
        raise BiolinkProfileError(msg + ". Pass a local file path, use version='bundled', "
                                  "or allow_fallback=True.")
    if cache.exists():
        logger.warning("%s; using stale cached profile %s", msg, cache)
        return BiolinkProfile.load_file(cache)
    snap = bundled_profile()
    logger.warning("%s; falling back to the bundled Biolink %s snapshot", msg, snap.version)
    return snap


def profile_summary(profile: BiolinkProfile) -> Dict[str, Any]:
    """Return a small provenance dict suitable for graph metadata.

    Args:
        profile: The profile.

    Returns:
        ``biolink_version``, ``ref``, ``source``, ``sha256`` and table sizes.
    """
    meta = profile.meta
    return {"biolink_version": profile.version, "ref": meta.get("ref"),
            "source": meta.get("source"), "sha256": meta.get("sha256"),
            "n_classes": len(profile.classes), "n_predicates": len(profile.predicates)}


__all__ = [
    "BiolinkProfile", "BiolinkProfileError", "ClassInfo", "PredicateInfo", "compile_yaml",
    "load_profile", "bundled_profile", "clear_profile_cache", "profile_summary",
    "BUNDLED_PROFILE",
]
