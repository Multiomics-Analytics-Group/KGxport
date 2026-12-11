"""Custom graph data models: readers, compilation, and validation against them."""

from __future__ import annotations

import json
import logging

import pytest

from kgxport import BiolinkValidator, build_kgx, load_data_model, read_data_models
from kgxport.biolink import BiolinkProfile, load_profile, profile_summary
from kgxport.cli import main
from kgxport.datamodel import (DataModel, DataModelError, detect_format, edge_name,
                               from_records, is_data_model, node_name, parse_cypher,
                               read_data_model)
from kgxport.kgx.io import read_records

from ..conftest import FIXTURES

MODEL = FIXTURES / "ferm-model.yaml"

MICROBE, STRAIN, METAB, ACID = ("ferm:Microorganism",), ("ferm:Strain",), \
    ("ferm:Metabolite",), ("ferm:Acid",)
FOOD, GENE, PHENO = ("ferm:Food",), ("ferm:Gene",), ("ferm:Phenotype",)


@pytest.fixture(scope="module")
def ferm() -> BiolinkProfile:
    return load_data_model(MODEL)


@pytest.fixture()
def fv(ferm) -> BiolinkValidator:
    return BiolinkValidator(ferm)


def codes(v, rec, s, o):
    out = v.annotate_edge(dict(rec), s, o)
    return out["data_model_violations"], out["data_model_valid"]


def edge(s, p, o, **kw):
    return {"subject": s, "predicate": p, "object": o, **kw}


# --------------------------------------------------------------------------- names
@pytest.mark.parametrize("raw,expected", [
    ("Strain", "Strain"), ("lactic acid bacterium", "LacticAcidBacterium"),
    ("`Food Product`", "FoodProduct"), ("ferm:Food", "Food"), ("RNA_product", "RNA_product"),
    ("3D structure", "T3DStructure"),
])
def test_node_name(raw, expected):
    assert node_name(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("treats", "treats"), ("TREATS", "TREATS"), ("producedBy", "producedBy"),
    ("produced by", "produced_by"), ("ferm:produces", "produces"), ("is-part-of", "is_part_of"),
])
def test_edge_name(raw, expected):
    assert edge_name(raw) == expected


# --------------------------------------------------------------------------- reading
def test_yaml_model_reads_and_ignores_ottokg_fields(caplog):
    with caplog.at_level(logging.WARNING):
        m = read_data_models(MODEL)
    assert not caplog.records  # domain/fallback_predicates/examples are known OttoKG fields
    assert (m.name, m.version, m.namespace) == ("Fermentation KG", "0.1", "ferm")
    assert m.node_index()["Strain"].parents == ["Microorganism"]
    produces = m.edge_index()["produces"]
    assert produces.signatures == [("Microorganism", "Metabolite")]
    assert [(p.name, p.type, p.required, p.values) for p in produces.properties] == [
        ("yield_g_per_l", "float", False, []), ("evidence", "string", True,
                                                ["measured", "predicted"])]
    assert m.edge_index()["HAS"].effective_domain_range() == (["Gene", "Food"],
                                                              ["Food", "Phenotype"])
    assert m.edge_index()["associated_with"].effective_domain_range() == ([], [])
    assert m.source == str(MODEL)


def test_unknown_fields_warn(caplog):
    with caplog.at_level(logging.WARNING):
        DataModel.from_dict({"node_types": {"A": {"colour": "red"}}})
    assert "colour" in caplog.text


def test_reference_errors_are_reported_together():
    with pytest.raises(DataModelError) as exc:
        DataModel.from_dict({
            "node_types": [{"name": "A", "parents": ["B"]}, {"name": "B", "parents": ["A"]},
                           {"name": "C"}, {"name": "C"}],
            "edge_types": {"r": {"signatures": [["A", "Nope"]], "inverse": "missing"}}})
    msg = str(exc.value)
    for part in ("duplicate node type 'C'", "unknown node type 'Nope'",
                 "unknown edge type 'missing'", "its own ancestor"):
        assert part in msg
    with pytest.raises(DataModelError, match="valid CURIE prefix"):
        DataModel.from_dict({"namespace": "not a prefix"})
    with pytest.raises(DataModelError, match="pair"):
        DataModel.from_dict({"edge_types": {"r": {"signatures": [["A"]]}}})


CYPHER = """
// fermentation model
CREATE (s:Strain {name: STRING, ncbi_taxon: STRING!})-[:PRODUCES {yield: FLOAT}]->(m:Metabolite {name: 'lactate, L-', mw: 90.08})
CREATE (s)-[:GROWS_ON]->(:Substrate {added: date('2020-01-01'), n: 3, ok: true})
CREATE (m)<-[:INHIBITS]-(:Compound:Metabolite)
MATCH (a:Strain)-[:CO_OCCURS_WITH]-(b:`Starter Culture`)
CREATE (p:Process)-[:USES|CONSUMES]->(:Substrate)
"""


def test_cypher_patterns():
    m = parse_cypher(CYPHER, namespace="ferm")
    nodes, edges = m.node_index(), m.edge_index()
    assert set(nodes) == {"Strain", "Metabolite", "Substrate", "Compound", "StarterCulture",
                          "Process"}
    assert [(p.name, p.type, p.required) for p in nodes["Strain"].properties] == [
        ("name", "string", False), ("ncbi_taxon", "string", True)]
    assert [(p.name, p.type) for p in nodes["Substrate"].properties] == [
        ("added", "date"), ("n", "integer"), ("ok", "boolean")]
    assert nodes["Compound"].parents == ["Metabolite"]
    assert edges["GROWS_ON"].signatures == [("Strain", "Substrate")]
    assert edges["INHIBITS"].signatures == [("Compound", "Metabolite")]
    assert edges["CO_OCCURS_WITH"].signatures == [("Strain", "StarterCulture"),
                                                  ("StarterCulture", "Strain")]
    assert edges["USES"].signatures == edges["CONSUMES"].signatures == [("Process", "Substrate")]


def test_cypher_file_with_yaml_overlay(tmp_path):
    base = tmp_path / "model.cypher"
    base.write_text(CYPHER)
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(
        "namespace: ferm\n"
        "node_types:\n  Strain: {id_prefixes: [NCBITaxon], properties: {name: {required: true}}}\n"
        "edge_types:\n  PRODUCES: {properties: {yield: {values: ['1', '2']}}}\n")
    m = read_data_models([base, overlay])
    assert m.name == "model" and m.namespace == "ferm" and " + " in m.source
    strain = m.node_index()["Strain"]
    assert strain.id_prefixes == ["NCBITaxon"]
    assert [(p.name, p.type, p.required) for p in strain.properties][0] == ("name", "string",
                                                                           True)
    assert m.edge_index()["PRODUCES"].properties[0].values == ["1", "2"]
    alone = tmp_path / "alone.yaml"
    alone.write_text("edge_types: {r: {domain: [Strain]}}\n")
    assert read_data_models([base, alone]).edge_index()["r"].domain == ["Strain"]
    with pytest.raises(DataModelError, match="unknown node type 'Strain'"):
        read_data_models([alone])  # an overlay alone is incomplete


def test_node_link_cytoscape_and_detection(tmp_path):
    nl = tmp_path / "model.json"
    nl.write_text(json.dumps({
        "directed": True, "multigraph": True, "graph": {"namespace": "ex", "name": "NL"},
        "nodes": [{"id": "Strain"}, {"id": "Metabolite", "synonyms": ["compound"]}],
        "links": [{"source": "Strain", "target": "Metabolite", "key": "produces"}]}))
    assert detect_format(nl) == "node-link" and is_data_model(nl)
    m = read_data_model(nl)
    assert (m.namespace, m.name) == ("ex", "NL")
    assert m.edge_types[0].signatures == [("Strain", "Metabolite")]

    cy = tmp_path / "cy.json"
    cy.write_text(json.dumps({"elements": [
        {"data": {"id": "a", "name": "Strain"}}, {"data": {"id": "b", "name": "Metabolite"}},
        {"data": {"source": "a", "target": "b", "label": "PRODUCES"}}]}))
    assert detect_format(cy) == "cytoscape"
    assert read_data_model(cy).edge_types[0].signatures == [("Strain", "Metabolite")]

    weird = tmp_path / "x.json"
    weird.write_text("{\"a\": 1}")
    with pytest.raises(DataModelError, match="neither"):
        detect_format(weird)
    assert not is_data_model(weird)
    with pytest.raises(DataModelError, match="no relationship type"):
        from_records([("A", {})], [("A", "A", {})])


def test_graphml(tmp_path):
    nx = pytest.importorskip("networkx")
    g = nx.MultiDiGraph(namespace="ex")
    g.add_node("Strain", aliases="microbe, bug", properties="ncbi:string, gram:boolean")
    g.add_edge("Strain", "Metabolite", key="produces", symmetric="false")
    path = tmp_path / "m.graphml"
    nx.write_graphml(g, path)
    m = read_data_model(path)
    strain = m.node_index()["Strain"]
    assert strain.aliases == ["microbe", "bug"]
    assert [(p.name, p.type) for p in strain.properties] == [("ncbi", "string"),
                                                             ("gram", "boolean")]
    assert m.edge_types[0].symmetric is False


def test_compiled_ottokg_directory(tmp_path):
    d = tmp_path / "onto"
    d.mkdir()
    (d / "biolink_classes.json").write_text(json.dumps({
        "parents": {"Microorganism": [], "Metabolite": [], "Acid": ["Metabolite"]},
        "class_terms": [{"class": "Acid", "label": "acid"}],
        "curie_prefixes": {"Metabolite": ["CHEBI"]},
        "schema": {"name": "ferm", "namespace": "ferm", "fallback_predicates": []}}))
    (d / "biolink_predicates.json").write_text(json.dumps({"predicates": [
        {"predicate": "ferm:produces", "domain": ["Microorganism"], "range": ["Metabolite"],
         "signatures": [["Microorganism", "Metabolite"]]}]}))
    assert is_data_model(d) and detect_format(d) == "ottokg"
    prof = load_profile(str(d))  # a path is resolved like any profile file
    assert prof.namespace == "ferm" and prof.predicates["produces"].signatures
    v = BiolinkValidator(prof)
    assert v.check_triple("ferm:produces", MICROBE, ACID).codes == ()


def test_dict_and_model_objects(ferm):
    class FakeGraphSchema:  # what OttoKG's pydantic GraphSchema offers
        def model_dump(self):
            return read_data_models(MODEL).to_dict()

    prof = load_data_model(FakeGraphSchema())
    assert prof.meta["sha256"] == ferm.meta["sha256"]
    assert load_data_model(read_data_models(MODEL)).meta["sha256"] == ferm.meta["sha256"]


# --------------------------------------------------------------------------- profile
def test_profile_namespace_and_names(ferm):
    assert ferm.namespace == "ferm" and not ferm.is_biolink and ferm.version == "0.1"
    assert ferm.normalize_class("ferm:Strain") == "Strain"
    assert ferm.normalize_class("strain") is None  # data-model names are case-sensitive
    assert ferm.normalize_class("Strain") == "Strain"
    assert ferm.normalize_class("biolink:Strain") is None
    assert ferm.normalize_predicate("ferm:HAS") == "HAS"
    assert ferm.normalize_predicate("produced by") == "produced_by"
    assert ferm.predicates["produces"].inverse == "produced_by"  # made symmetric
    assert ferm.curie("produces") == "ferm:produces"
    assert ferm.slot_types["yield_g_per_l"] == "float" and ferm.slot_types["days"] == "int"
    assert ferm.predicate_ancestors("overproduces") == ["overproduces", "produces"]
    s = profile_summary(ferm)
    assert s["data_model"] == "Fermentation KG" and s["namespace"] == "ferm"
    assert s["n_classes"] == 7 and s["n_predicates"] == 7


def test_profile_round_trip(ferm, tmp_path):
    path = ferm.save(tmp_path / "ferm.json.gz")
    again = BiolinkProfile.load_file(path)
    assert again.to_dict() == ferm.to_dict()
    assert again.predicates["HAS"].signatures == (("Gene", "Food"), ("Food", "Phenotype"))
    assert again.node_properties["Strain"]["culture_collection_id"].required
    assert again.namespace == "ferm"
    # A model YAML is recognised as a data model, not compiled as a Biolink YAML.
    assert BiolinkProfile.load_file(MODEL).namespace == "ferm"
    assert load_profile(str(MODEL)).namespace == "ferm"
    assert not is_data_model(FIXTURES / "mini-biolink.yaml")


# --------------------------------------------------------------------------- validation
@pytest.mark.parametrize("pred,s,o,expected,valid", [
    ("ferm:produces", MICROBE, METAB, [], True),
    ("produces", STRAIN, ACID, [], True),                            # subsumption, bare name
    ("ferm:produces", METAB, METAB, ["domain_violation"], False),
    ("ferm:produces", MICROBE, FOOD, ["range_violation"], False),
    ("ferm:HAS", GENE, FOOD, [], True),
    ("ferm:HAS", FOOD, PHENO, [], True),
    ("ferm:HAS", GENE, PHENO, ["signature_violation"], False),       # domain/range each hold
    ("ferm:overproduces", MICROBE, ACID, ["domain_violation"], False),
    ("ferm:ferments", STRAIN, FOOD, [], True),
    ("ferm:associated_with", GENE, METAB, [], True),                 # unconstrained
    ("biolink:treats", MICROBE, METAB, ["unknown_predicate"], False),
    ("ferm:produces", ("biolink:Drug",), METAB, ["unknown_subject_category"], False),
    ("ferm:produces", None, METAB, ["missing_subject"], False),
])
def test_edge_codes(fv, pred, s, o, expected, valid):
    assert codes(fv, edge("S", pred, "O", evidence="measured"), s, o) == (expected, valid)


def test_multiple_categories_any_pair_satisfies_signatures(fv):
    assert codes(fv, edge("S", "ferm:HAS", "O"), GENE + FOOD, PHENO) == ([], True)


def test_repair_reversed_respects_signatures(ferm):
    v = BiolinkValidator(ferm, repair_reversed=True)
    out = v.annotate_edge(edge("M", "ferm:produces", "B", evidence="measured"), METAB,
                          MICROBE)
    assert out["data_model_repaired"] == "reversed" and out["data_model_valid"]
    assert (out["subject"], out["object"]) == ("B", "M")
    # (Phenotype, Gene) reversed is (Gene, Phenotype): still not a signature -> not repaired
    out = v.annotate_edge(edge("P", "ferm:HAS", "G"), PHENO, GENE)
    assert "data_model_repaired" not in out and not out["data_model_valid"]
    assert v.check_triple("ferm:inhibits", MICROBE, METAB).reversible


def test_required_edge_fields_default_per_model(fv, validator):
    # Biolink provenance fields are not required under a custom model...
    assert fv.required_edge_fields == ("subject", "predicate", "object")
    assert validator.required_edge_fields[-1] == "primary_knowledge_source"
    # ...but an explicit setting still wins.
    v = BiolinkValidator(fv.profile, required_edge_fields=("source",))
    assert codes(v, edge("S", "associated_with", "O"), GENE, GENE) == (["missing_required"],
                                                                        False)


@pytest.mark.parametrize("node,expected,valid", [
    ({"id": "NCBITaxon:1", "category": "ferm:Microorganism"}, [], True),
    ({"id": "NCBITaxon:1", "category": ["ferm:Microorganism"], "gram_stain": "purple"},
     ["invalid_value"], True),
    ({"id": "NCBITaxon:2", "category": ["ferm:Strain"]}, ["missing_required"], False),
    ({"id": "NCBITaxon:2", "category": ["ferm:Strain"], "culture_collection_id": "DSM 20174",
      "gram_stain": "positive"}, [], True),                          # inherited enum
    ({"id": "CHEBI:1", "category": ["ferm:Acid"], "molecular_weight": "90.08"}, [], True),
    ({"id": "CHEBI:1", "category": ["ferm:Acid"], "molecular_weight": "heavy"},
     ["invalid_type"], True),
    ({"id": "HP:1", "category": ["ferm:Acid"]}, ["invalid_curie_prefix"], True),
    ({"id": "X:1", "category": ["ferm:Gizmo"]}, ["unknown_category"], False),
])
def test_node_codes(fv, node, expected, valid):
    out = fv.annotate_node(dict(node))
    assert (out["data_model_violations"], out["data_model_valid"]) == (expected, valid)


@pytest.mark.parametrize("props,expected,valid", [
    ({"evidence": "measured", "yield_g_per_l": 1.5}, [], True),
    ({"evidence": "measured", "yield_g_per_l": "1.5"}, [], True),    # TSV text
    ({"evidence": "measured", "yield_g_per_l": "high"}, ["invalid_type"], True),
    ({"evidence": "guessed"}, ["invalid_value"], True),
    ({}, ["missing_required"], False),
    ({"evidence": ["measured", "predicted"]}, [], True),             # multivalued
])
def test_edge_property_codes(fv, props, expected, valid):
    assert codes(fv, edge("S", "ferm:produces", "O", **props), MICROBE, METAB) == (expected,
                                                                                    valid)


def test_edge_properties_are_inherited_and_typed(fv):
    # overproduces inherits produces' required 'evidence'
    assert codes(fv, edge("S", "ferm:overproduces", "O"), STRAIN, ACID) == (
        ["missing_required"], False)
    assert codes(fv, edge("S", "ferm:ferments", "O", days="3"), MICROBE, FOOD) == ([], True)
    assert codes(fv, edge("S", "ferm:ferments", "O", days="3.5"), MICROBE, FOOD) == (
        ["invalid_type"], True)
    off = BiolinkValidator(fv.profile, check_properties=False)
    assert codes(off, edge("S", "ferm:overproduces", "O"), STRAIN, ACID) == ([], True)
    assert off.annotate_node({"id": "N:1", "category": ["ferm:Strain"]})["data_model_valid"]


def test_from_data_model_shortcut():
    v = BiolinkValidator.from_data_model(MODEL, policy="drop")
    assert v.policy == "drop" and v.profile.namespace == "ferm"
    assert v.annotate_edge(edge("G", "ferm:HAS", "P"), GENE, PHENO) is None


# --------------------------------------------------------------------------- build + CLI
NODES = [
    {"id": "NCBITaxon:1590", "category": "Strain", "name": "L. plantarum",
     "culture_collection_id": "DSM 20174"},
    {"id": "NCBITaxon:562", "category": "Microorganism", "name": "E. coli"},
    {"id": "CHEBI:422", "category": "Acid", "name": "lactic acid"},
    {"id": "FOODON:1", "category": "Food", "name": "sauerkraut"},
    {"id": "NCBIGene:1", "category": "Gene"},
    {"id": "HP:1", "category": "ferm:Phenotype"},
]
EDGES = [
    {"subject": "NCBITaxon:1590", "predicate": "produces", "object": "CHEBI:422",
     "evidence": "measured", "yield_g_per_l": 12.5},
    {"subject": "CHEBI:422", "predicate": "produces", "object": "NCBITaxon:562",
     "evidence": "measured"},
    {"subject": "NCBIGene:1", "predicate": "HAS", "object": "HP:1"},
    {"subject": "NCBITaxon:1590", "predicate": "ferments", "object": "FOODON:1", "days": 3},
]


def test_build_kgx_with_data_model(tmp_path, ferm):
    v = BiolinkValidator(ferm, repair_reversed=True)
    g = build_kgx([dict(n) for n in NODES], [dict(e) for e in EDGES], tmp_path, validator=v)
    nodes = {n["id"]: n for n in read_records(g.nodes_path)}
    edges = list(read_records(g.edges_path))
    assert nodes["CHEBI:422"]["category"] == "ferm:Acid"            # namespace, not biolink:
    assert all(e["predicate"].startswith("ferm:") for e in edges)
    assert all(not e.get("category") for e in edges)                 # no biolink:Association
    assert [e["data_model_valid"] for e in edges] == ["true", "true", "false", "true"]
    assert edges[2]["data_model_violations"] == "signature_violation"
    assert edges[1]["data_model_repaired"] == "reversed"
    assert "biolink" not in g.metadata
    assert g.metadata["data_model"]["namespace"] == "ferm"
    assert g.metadata["validation"]["edge_violations"] == {"signature_violation": 1}
    # The namespace can also be given explicitly, without validation.
    raw = build_kgx([dict(n) for n in NODES], [dict(e) for e in EDGES], tmp_path / "raw",
                    namespace="ferm")
    assert next(read_records(raw.nodes_path))["category"] == "ferm:Strain"
    assert "validation" not in raw.metadata


def test_biolink_build_unchanged(tmp_path, sample_nodes, sample_edges):
    g = build_kgx(sample_nodes, sample_edges, tmp_path)
    edges = list(read_records(g.edges_path))
    assert edges[0]["predicate"] == "biolink:treats"
    assert edges[0]["category"] == "biolink:Association"


def test_cli_data_model(tmp_path, capsys):
    raw = build_kgx([dict(n) for n in NODES], [dict(e) for e in EDGES], tmp_path / "raw",
                    namespace="ferm")
    assert main(["validate", "--nodes", raw.nodes_path, "--edges", raw.edges_path,
                 "--out-dir", str(tmp_path / "v"), "--data-model", str(MODEL)]) == 0
    meta = json.loads(capsys.readouterr().out)
    assert meta["data_model"]["data_model"] == "Fermentation KG"
    assert meta["validation"]["edges_invalid"] == 2  # reversed produces + HAS signature

    assert main(["profile", "--data-model", str(MODEL), "--lint", "--save",
                 str(tmp_path / "p.json")]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["namespace"] == "ferm"
    assert any("associated_with" in w for w in summary["warnings"])
    assert BiolinkProfile.load_file(tmp_path / "p.json").namespace == "ferm"

    bad = tmp_path / "bad.yaml"
    bad.write_text("edge_types: {r: {domain: [Nope]}}\n")
    assert main(["profile", "--data-model", str(bad)]) == 2
    assert "unknown node type 'Nope'" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["validate", "--nodes", "n", "--edges", "e", "--out-dir", "o",
              "--data-model", str(MODEL), "--biolink-version", "bundled"])
