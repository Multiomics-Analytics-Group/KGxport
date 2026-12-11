"""Soft Biolink validation: codes, policies, repair, indexes, summaries."""

from __future__ import annotations

import pytest

from kgxport.biolink import (BiolinkValidationError, BiolinkValidator, NodeIndex,
                             SqliteNodeIndex, ValidationSummary, Violation)

PROV = {"knowledge_level": "knowledge_assertion", "agent_type": "text_mining_agent",
        "primary_knowledge_source": "infores:test"}


def edge(s, p, o, **kw):
    return {"subject": s, "predicate": p, "object": o, **PROV, **kw}


DRUG, DISEASE, GENE, PHENO = ("biolink:Drug",), ("biolink:Disease",), ("biolink:Gene",), \
    ("biolink:PhenotypicFeature",)


def codes(v, rec, s, o):
    out = v.annotate_edge(dict(rec), s, o)
    return out["data_model_violations"], out["data_model_valid"]


def test_valid_edge(validator):
    assert codes(validator, edge("C", "biolink:treats", "M"), DRUG, DISEASE) == ([], True)


@pytest.mark.parametrize("pred,s,o,expected,valid", [
    ("biolink:frobnicates", DRUG, DISEASE, ["unknown_predicate"], False),
    ("RO:0002434", DRUG, DISEASE, ["unknown_predicate"], False),
    ("biolink:treats", GENE, DISEASE, ["domain_violation"], False),
    ("biolink:treats", DRUG, GENE, ["range_violation"], False),
    ("biolink:treats", None, DISEASE, ["missing_subject"], False),
    ("biolink:treats", DRUG, None, ["missing_object"], False),
    ("biolink:treats", ("biolink:Gizmo",), DISEASE, ["unknown_subject_category"], False),
    ("biolink:treats", DRUG, ("biolink:Gizmo",), ["unknown_object_category"], False),
    ("biolink:related_to_at_instance_level", DRUG, GENE, ["abstract_predicate"], True),
    ("biolink:old_predicate", DRUG, GENE, ["deprecated_predicate"], True),
    ("biolink:affected_by", DRUG, GENE, ["noncanonical_predicate"], True),
    ("biolink:union_target", DRUG, DISEASE, [], True),
    ("biolink:union_target", DRUG, PHENO, ["range_violation"], False),
    ("gene associated with condition", GENE, PHENO, [], True),
])
def test_edge_codes(validator, pred, s, o, expected, valid):
    assert codes(validator, edge("S", pred, "O"), s, o) == (expected, valid)


def test_multiple_categories_any_satisfies(validator):
    assert codes(validator, edge("S", "treats", "O"), GENE + DRUG, DISEASE) == ([], True)


def test_property_checks(validator):
    rec = edge("S", "treats", "O", species_context_qualifier="NCBITaxon:9606")
    assert codes(validator, rec, DRUG, DISEASE) == ([], True)
    rec = edge("S", "treats", "O", made_up_qualifier="x", knowledge_level="guess")
    assert codes(validator, rec, DRUG, DISEASE) == (["invalid_qualifier", "invalid_value"], True)
    rec = {"subject": "S", "predicate": "treats", "object": "O"}
    assert codes(validator, rec, DRUG, DISEASE) == (["missing_required"], False)


def test_checks_can_be_disabled(mini_profile):
    v = BiolinkValidator(mini_profile, check_qualifiers=False, check_enums=False,
                         required_edge_fields=())
    rec = {"subject": "S", "predicate": "treats", "object": "O", "x_qualifier": 1,
           "knowledge_level": "guess"}
    assert codes(v, rec, DRUG, DISEASE) == ([], True)


def test_severity_override(mini_profile):
    v = BiolinkValidator(mini_profile, severity={"domain_violation": "warning"})
    assert codes(v, edge("S", "treats", "O"), GENE, DISEASE) == (["domain_violation"], True)
    with pytest.raises(ValueError):
        BiolinkValidator(mini_profile, severity={"not_a_code": "error"})


def test_repair_reversed(mini_profile):
    v = BiolinkValidator(mini_profile, repair_reversed=True)
    out = v.annotate_edge(edge("M", "treats", "C"), DISEASE, DRUG)
    assert (out["subject"], out["object"]) == ("C", "M")
    assert out["data_model_repaired"] == "reversed" and out["data_model_valid"]
    assert v.summary.edges_repaired == 1
    # not reversible: stays as is
    out = v.annotate_edge(edge("G", "treats", "M"), GENE, DISEASE)
    assert out["subject"] == "G" and "data_model_repaired" not in out


def test_policies(mini_profile):
    drop = BiolinkValidator(mini_profile, policy="drop")
    assert drop.annotate_edge(edge("G", "treats", "M"), GENE, DISEASE) is None
    assert drop.summary.edges_dropped == 1
    strict = BiolinkValidator(mini_profile, policy="raise")
    with pytest.raises(BiolinkValidationError) as exc:
        strict.annotate_edge(edge("G", "treats", "M"), GENE, DISEASE)
    assert exc.value.violations == ["domain_violation"]
    with pytest.raises(BiolinkValidationError):
        strict.annotate_node({"id": "X:1", "category": ["biolink:Gizmo"]})
    with pytest.raises(ValueError):
        BiolinkValidator(mini_profile, policy="lenient")


@pytest.mark.parametrize("node,expected,valid", [
    ({"id": "CHEBI:1", "category": ["biolink:Drug"]}, [], True),
    ({"id": "HGNC:1", "category": ["biolink:Drug"]}, ["invalid_curie_prefix"], True),
    ({"id": "chebi:1", "category": ["biolink:Drug"]}, [], True),        # case-insensitive
    ({"id": "X:1", "category": ["biolink:Gizmo"]}, ["unknown_category"], False),
    ({"id": "X:1", "category": ["biolink:OldThing"]}, ["deprecated_category"], True),
    ({"id": "X:1", "category": ["biolink:AbstractThing"]}, ["abstract_category"], True),
    ({"id": "X:1", "category": ["biolink:ChemicalOrDrugOrTreatment"]},
     ["abstract_category"], True),
    ({"id": "X:1"}, ["missing_required"], False),
    ({"id": "PUBCHEM.COMPOUND:9", "category": ["biolink:Drug"]}, ["invalid_curie_prefix"], True),
])
def test_node_codes(validator, node, expected, valid):
    out = validator.annotate_node(dict(node))
    assert (out["data_model_violations"], out["data_model_valid"]) == (expected, valid)


def test_prefix_inherited_from_ancestors(mini_profile):
    v = BiolinkValidator(mini_profile)
    # PhenotypicFeature declares HP; DiseaseOrPhenotypicFeature declares none -> inherit nothing
    out = v.annotate_node({"id": "FOO:1", "category": ["biolink:DiseaseOrPhenotypicFeature"]})
    assert out["data_model_violations"] == []
    off = BiolinkValidator(mini_profile, check_prefixes=False)
    assert off.annotate_node({"id": "HGNC:1", "category": ["biolink:Drug"]})["data_model_valid"]


def test_memoization_reuses_verdicts(validator):
    for _ in range(100):
        validator.check_triple("biolink:treats", DRUG, DISEASE)
    assert len(validator._triples) == 1


@pytest.mark.parametrize("index_cls", [NodeIndex, SqliteNodeIndex])
def test_graph_streaming_with_indexes(validator, index_cls, sample_nodes, sample_edges):
    from kgxport.kgx.graph import normalize_edge, normalize_node

    index = index_cls()
    nodes = list(validator.annotate_nodes((normalize_node(dict(n)) for n in sample_nodes), index))
    edges = list(validator.annotate_edges((normalize_edge(dict(e)) for e in sample_edges), index))
    index.close()
    assert len(nodes) == 5 and len(edges) == 5
    assert [e["data_model_valid"] for e in edges] == [True, False, False, False, False]
    s = validator.summary
    assert (s.nodes, s.nodes_invalid, s.edges, s.edges_invalid) == (5, 1, 5, 4)
    assert s.edge_violations["missing_object"] == 1


def test_sqlite_index_on_disk(tmp_path):
    idx = SqliteNodeIndex(str(tmp_path / "idx.sqlite"), batch=2)
    for i in range(5):
        idx.add(f"N:{i}", ("biolink:Gene",))
    assert idx.get("N:4") == ("biolink:Gene",) and idx.get("N:9") is None and len(idx) == 5
    idx.close()
    assert (tmp_path / "idx.sqlite").exists()   # caller-owned file is kept


def test_summary_addition_and_reset(validator):
    validator.annotate_node({"id": "X:1", "category": ["biolink:Gizmo"]})
    first = validator.reset_summary()
    validator.annotate_node({"id": "X:2", "category": ["biolink:Gizmo"]})
    total = first + validator.summary
    assert total.nodes == 2 and total.node_violations["unknown_category"] == 2
    assert total.to_dict()["node_violations"] == {"unknown_category": 2}
    assert ValidationSummary().to_dict()["edges"] == 0


def test_validate_graph_convenience(validator, sample_nodes, sample_edges):
    nodes, edges = validator.validate_graph(
        [dict(n, category=[f"biolink:{n['category']}" if isinstance(n["category"], str) and ":"
                           not in n["category"] else n["category"]][0]) for n in sample_nodes],
        [dict(e) for e in sample_edges])
    assert len(nodes) == 5 and len(edges) == 5


def test_violation_codes_are_stable_strings():
    assert Violation.DOMAIN_VIOLATION == "domain_violation"
    assert {v.value for v in Violation} >= {"unknown_predicate", "range_violation"}


def test_lazy_profile_uses_configured_version(monkeypatch):
    monkeypatch.setenv("KGXPORT_BIOLINK_VERSION", "bundled")
    v = BiolinkValidator()
    assert v.profile.version.count(".") == 2


def test_repair_swaps_directional_qualifiers(mini_profile):
    v = BiolinkValidator(mini_profile, repair_reversed=True)
    out = v.annotate_edge(edge("M", "treats", "C", subject_aspect_qualifier="activity",
                               object_direction_qualifier="increased"), DISEASE, DRUG)
    assert out["data_model_repaired"] == "reversed"
    assert out["object_aspect_qualifier"] == "activity"
    assert out["subject_direction_qualifier"] == "increased"
    assert "subject_aspect_qualifier" not in out and "object_direction_qualifier" not in out


def test_node_index_keeps_first_record():
    idx = NodeIndex()
    idx.add("A", ("biolink:Drug",))
    idx.add("A", ("biolink:Gene",))
    assert idx.get("A") == ("biolink:Drug",)
