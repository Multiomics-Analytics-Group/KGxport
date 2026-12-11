"""KGX value normalization and cell encoding.

KGX (https://github.com/biolink/kgx) represents a graph as node and edge records whose
``category`` (and a few other properties) are *lists* of ``biolink:``-prefixed CURIEs. In
TSV, multivalued cells are pipe-delimited and booleans are lowercase ``true``/``false``.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Iterable, List, Optional

#: Prefix of Biolink Model CURIEs.
BIOLINK_PREFIX = "biolink:"
#: Separator for multivalued KGX TSV cells.
LIST_DELIMITER = "|"
#: Category used when a node has none.
DEFAULT_NODE_CATEGORY = "biolink:NamedThing"
#: Category assigned to an edge when it has none.
DEFAULT_EDGE_CATEGORY = "biolink:Association"

#: Fields KGX treats as multivalued, independent of any Biolink profile.
KGX_LIST_FIELDS = frozenset({
    "category", "provided_by", "publications", "xref", "xrefs", "synonym", "synonyms",
    "same_as", "knowledge_source", "aggregator_knowledge_source", "supporting_data_source",
    "data_model_violations",
})
#: Fields that are booleans in every KGX graph kgxport produces.
KGX_BOOL_FIELDS = frozenset({"negated", "data_model_valid"})
#: Core node/edge columns, in the order kgxport writes them first.
CORE_NODE_COLUMNS = ("id", "category", "name")
CORE_EDGE_COLUMNS = ("id", "subject", "predicate", "object", "category")
#: Annotation columns added by :class:`kgxport.biolink.BiolinkValidator`.
VALIDATION_COLUMNS = ("data_model_valid", "data_model_violations", "data_model_repaired")

_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def category_curie(name: Optional[str], namespace: str = "biolink") -> Optional[str]:
    """Return a class as a CURIE in ``namespace`` (``Drug`` -> ``biolink:Drug``).

    Bare class names get the prefix; values that already carry any CURIE prefix are returned
    unchanged. Empty input yields ``biolink:NamedThing`` under Biolink and ``None`` for a
    custom data model (which has no universal root class).

    Args:
        name: A class name, possibly prefixed.
        namespace: The model's CURIE prefix.

    Returns:
        The prefixed CURIE, or ``None``.
    """
    if namespace == "biolink":
        return biolink_category(name)
    name = (name or "").strip()
    if not name:
        return None
    return name if ":" in name else f"{namespace}:{name}"


def predicate_curie(name: Optional[str], namespace: str = "biolink") -> str:
    """Return a predicate as a CURIE in ``namespace``.

    Under Biolink this is :func:`biolink_predicate`. For a custom data model a bare name is
    normalized like the model's edge types (``"produced by"`` -> ``ferm:produced_by``,
    ``TREATS`` kept) and prefixed; CURIEs are returned unchanged.

    Args:
        name: A predicate name or CURIE.
        namespace: The model's CURIE prefix.

    Returns:
        The prefixed CURIE (empty input gives ``"<namespace>:related_to"``).
    """
    if namespace == "biolink":
        return biolink_predicate(name)
    name = (name or "").strip()
    if not name:
        return f"{namespace}:related_to"
    if ":" in name:
        return name
    from ..datamodel.model import edge_name

    return f"{namespace}:{edge_name(name) or name}"


def biolink_category(name: Optional[str]) -> str:
    """Return a Biolink class as a ``biolink:``-prefixed CURIE.

    Bare class names (``Drug``) get the prefix; values that already carry any CURIE prefix
    are returned unchanged; empty input yields ``biolink:NamedThing``.

    Args:
        name: A Biolink class name, possibly prefixed.

    Returns:
        The prefixed CURIE.
    """
    name = (name or "").strip()
    if not name:
        return DEFAULT_NODE_CATEGORY
    return name if ":" in name else BIOLINK_PREFIX + name


def biolink_predicate(name: Optional[str]) -> str:
    """Return a Biolink predicate as a ``biolink:``-prefixed snake_case CURIE.

    ``"treats"``, ``"biolink:treats"`` and ``"gene associated with condition"`` are all
    accepted.

    Args:
        name: A predicate name or CURIE.

    Returns:
        The prefixed CURIE (``biolink:related_to`` for empty input).
    """
    name = (name or "").strip()
    if not name:
        return "biolink:related_to"
    if ":" in name:
        return name
    return BIOLINK_PREFIX + name.replace(" ", "_")


def local_name(curie: Any) -> str:
    """Return the local part of a CURIE (``biolink:treats`` -> ``treats``).

    Args:
        curie: A CURIE or bare name.

    Returns:
        The text after the last ``:``.
    """
    return str(curie).rsplit(":", 1)[-1].strip()


def to_list(value: Any, delimiter: str = LIST_DELIMITER) -> List[str]:
    """Normalize a possibly multivalued value to a list of non-empty strings.

    Lists/tuples/sets are kept (stringified); strings are split on ``delimiter``; ``None``
    and empty values give ``[]``.

    Args:
        value: The raw value.
        delimiter: Separator used inside string values.

    Returns:
        The list of values.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(v) for v in value if v is not None and str(v) != ""]
    if isinstance(value, float) and math.isnan(value):
        return []
    s = str(value).strip()
    if not s:
        return []
    if s.startswith("[") and s.endswith("]"):  # JSON-array text (e.g. from a CSV export)
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(v) for v in parsed if v is not None and str(v) != ""]
        except ValueError:
            pass
    return [p for p in s.split(delimiter) if p]


def is_missing(value: Any) -> bool:
    """Whether a value counts as absent (``None``, ``""``, NaN, or an empty list).

    Args:
        value: The value to test.

    Returns:
        True if the value is missing.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return len(value) == 0
    return False


def parse_bool(value: Any) -> Optional[bool]:
    """Parse a boolean-ish value.

    Args:
        value: ``bool``, number, or text such as ``"true"``/``"False"``/``"1"``.

    Returns:
        The boolean, or ``None`` for missing/unrecognized values.
    """
    if isinstance(value, bool):
        return value
    if is_missing(value):
        return None
    s = str(value).strip().lower()
    if s in ("true", "t", "1", "yes", "y", "on"):
        return True
    if s in ("false", "f", "0", "no", "n", "off"):
        return False
    return None


def scalar_text(value: Any) -> str:
    """Render a scalar as single-line text (booleans lowercase, ``None``/NaN empty).

    Args:
        value: The scalar to render.

    Returns:
        The text, with tabs/CR/LF collapsed to spaces.
    """
    if type(value) is str:  # fast path: the overwhelmingly common case
        if "\t" in value or "\n" in value or "\r" in value:
            return value.replace("\t", " ").replace("\r", " ").replace("\n", " ")
        return value
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and math.isnan(value):
        return ""
    if isinstance(value, dict):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")


def tsv_cell(value: Any, delimiter: str = LIST_DELIMITER) -> str:
    """Encode one value as a KGX TSV cell.

    Lists are joined with ``delimiter``; booleans become ``true``/``false``; tabs and
    newlines are collapsed so the TSV grid stays intact.

    Args:
        value: The value to encode.
        delimiter: Multivalue separator.

    Returns:
        The cell text.
    """
    if type(value) is list or isinstance(value, (tuple, set, frozenset)):
        return delimiter.join([scalar_text(v) for v in value])
    return scalar_text(value)


def class_label_to_name(label: str) -> str:
    """Convert a Biolink class label to its PascalCase element name.

    ``"gene or gene product"`` -> ``"GeneOrGeneProduct"``; ``"RNA product"`` ->
    ``"RNAProduct"`` (only the first letter of each word is upper-cased).

    Args:
        label: The space-separated class label (or an already PascalCase name).

    Returns:
        The PascalCase name.
    """
    label = label.strip()
    if " " not in label and "_" not in label:
        return label[:1].upper() + label[1:]
    return "".join(w[:1].upper() + w[1:] for w in re.split(r"[ _]+", label) if w)


def slot_label_to_name(label: str) -> str:
    """Convert a Biolink slot label to its snake_case element name.

    Args:
        label: e.g. ``"gene associated with condition"`` or ``"biolink:treats"``.

    Returns:
        e.g. ``"gene_associated_with_condition"``.
    """
    return local_name(label).strip().replace(" ", "_")


def class_name_to_label(name: str) -> str:
    """Convert a PascalCase class name back to a lowercase label (``ChemicalEntity`` ->
    ``chemical entity``).

    Args:
        name: PascalCase class name.

    Returns:
        The lowercase space-separated label.
    """
    return " ".join(_CAMEL_RE.sub(" ", local_name(name)).split()).lower()


def iter_nonempty(values: Iterable[Any]) -> Iterable[Any]:
    """Yield the values that are not :func:`is_missing`.

    Args:
        values: Values to filter.

    Yields:
        The non-missing values.
    """
    return (v for v in values if not is_missing(v))
