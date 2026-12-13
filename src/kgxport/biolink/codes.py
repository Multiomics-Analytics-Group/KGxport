"""Stable violation codes emitted by :class:`~kgxport.biolink.validate.BiolinkValidator`.

The codes are plain strings (a ``str`` Enum) so they can be stored as a list property in any
graph database and queried directly, e.g. in Cypher::

    MATCH ()-[r]->() WHERE 'range_violation' IN r.data_model_violations RETURN count(r)

Codes are part of kgxport's public contract: they are never renamed, only added.
"""

from __future__ import annotations

from enum import Enum
from typing import Dict


class Severity(str, Enum):
    """How a violation affects ``data_model_valid``.

    ``ERROR`` makes the record invalid; ``WARNING`` is recorded but keeps it valid.
    """

    ERROR = "error"
    WARNING = "warning"


class Violation(str, Enum):
    """Conformance problems detected on a node or an edge.

    The same codes are used whether records are checked against the Biolink Model or a
    custom data model (:mod:`kgxport.datamodel`); "the model" below means either.
    """

    # --- edges --------------------------------------------------------------
    UNKNOWN_PREDICATE = "unknown_predicate"
    """The predicate is not a Biolink slot descending from ``related_to`` (or not an edge type
    of the data model)."""
    ABSTRACT_PREDICATE = "abstract_predicate"
    """The predicate is marked ``abstract`` in Biolink (use a more specific child)."""
    DEPRECATED_PREDICATE = "deprecated_predicate"
    """The predicate is deprecated in this Biolink version."""
    NONCANONICAL_PREDICATE = "noncanonical_predicate"
    """The predicate's inverse is the canonical direction (consider flipping the edge)."""
    MISSING_SUBJECT = "missing_subject"
    """The subject id is not among the graph's nodes."""
    MISSING_OBJECT = "missing_object"
    """The object id is not among the graph's nodes."""
    UNKNOWN_SUBJECT_CATEGORY = "unknown_subject_category"
    """No category of the subject node is a class of the model, so the domain cannot be checked."""
    UNKNOWN_OBJECT_CATEGORY = "unknown_object_category"
    """No category of the object node is a class of the model, so the range cannot be checked."""
    DOMAIN_VIOLATION = "domain_violation"
    """No subject category is (a descendant of) the predicate's domain."""
    RANGE_VIOLATION = "range_violation"
    """No object category is (a descendant of) the predicate's range."""
    SIGNATURE_VIOLATION = "signature_violation"
    """Domain and range hold, but the (subject, object) pair matches none of the predicate's
    signatures (data models declaring allowed class pairs per relationship type)."""
    INVALID_QUALIFIER = "invalid_qualifier"
    """A ``*_qualifier`` property is not a Biolink qualifier slot."""
    INVALID_VALUE = "invalid_value"
    """An enumerated property (``knowledge_level``, ``agent_type``, or a data-model property
    with ``values``) has a value outside its enum."""
    INVALID_TYPE = "invalid_type"
    """A property declared by the data model has a value of the wrong type (e.g. text in an
    ``integer`` property)."""
    OUT_OF_RANGE = "out_of_range"
    """A numeric property declared by the data model is below its ``minimum`` or above its
    ``maximum`` (e.g. an age of 250 years)."""
    MISSING_REQUIRED = "missing_required"
    """A KGX/Biolink-required property, or one the data model marks ``required``, is absent."""
    # --- nodes --------------------------------------------------------------
    UNKNOWN_CATEGORY = "unknown_category"
    """A node category is not a Biolink class (or not a node type of the data model)."""
    ABSTRACT_CATEGORY = "abstract_category"
    """Every node category is abstract or a mixin (use a concrete class)."""
    DEPRECATED_CATEGORY = "deprecated_category"
    """A node category is deprecated in this Biolink version."""
    INVALID_CURIE_PREFIX = "invalid_curie_prefix"
    """The node id prefix is not among the ``id_prefixes`` of any of its categories."""

    def __str__(self) -> str:  # pragma: no cover - trivial
        """Return the code text."""
        return self.value


#: Default severity per code. Override per validator with ``severity={...}``.
DEFAULT_SEVERITY: Dict[Violation, Severity] = {
    Violation.UNKNOWN_PREDICATE: Severity.ERROR,
    Violation.ABSTRACT_PREDICATE: Severity.WARNING,
    Violation.DEPRECATED_PREDICATE: Severity.WARNING,
    Violation.NONCANONICAL_PREDICATE: Severity.WARNING,
    Violation.MISSING_SUBJECT: Severity.ERROR,
    Violation.MISSING_OBJECT: Severity.ERROR,
    Violation.UNKNOWN_SUBJECT_CATEGORY: Severity.ERROR,
    Violation.UNKNOWN_OBJECT_CATEGORY: Severity.ERROR,
    Violation.DOMAIN_VIOLATION: Severity.ERROR,
    Violation.RANGE_VIOLATION: Severity.ERROR,
    Violation.SIGNATURE_VIOLATION: Severity.ERROR,
    Violation.INVALID_QUALIFIER: Severity.WARNING,
    Violation.INVALID_VALUE: Severity.WARNING,
    Violation.INVALID_TYPE: Severity.WARNING,
    Violation.OUT_OF_RANGE: Severity.WARNING,
    Violation.MISSING_REQUIRED: Severity.ERROR,
    Violation.UNKNOWN_CATEGORY: Severity.ERROR,
    Violation.ABSTRACT_CATEGORY: Severity.WARNING,
    Violation.DEPRECATED_CATEGORY: Severity.WARNING,
    Violation.INVALID_CURIE_PREFIX: Severity.WARNING,
}
