"""build_kgx / validate_kgx / KgxGraph."""

from __future__ import annotations

import dataclasses
import json

import pytest

from kgxport import BiolinkValidator, KgxGraph, build_kgx, make_edge_id, read_metadata, validate_kgx
from kgxport.kgx.io import read_columns, read_records


def test_build_without_validation(tmp_path, sample_nodes, sample_edges):
    g = build_kgx(sample_nodes, sample_edges, tmp_path)
    assert g.metadata["nodes"] == 5 and g.metadata["edges"] == 5
    assert "validation" not in g.metadata
    nodes = list(g.iter_nodes())
    assert nodes[0]["category"] == "biolink:Drug"  # TSV text
    edges = list(read_records(g.edges_path))
    assert all(e["id"].startswith("kgxport:e-") for e in edges)
    assert edges[0]["predicate"] == "biolink:treats"
    assert edges[0]["category"] == "biolink:Association"
    assert "data_model_valid" not in read_columns(g.edges_path)


def test_build_with_validation_annotates_everything(tmp_path, mini_profile, sample_nodes,
                                                    sample_edges):
    g = build_kgx(sample_nodes, sample_edges, tmp_path, validator=BiolinkValidator(mini_profile))
    cols = read_columns(g.edges_path)
    assert cols[-3:] == ["data_model_valid", "data_model_violations", "data_model_repaired"]
    edges = list(g.iter_edges())
    assert [e.get("data_model_valid") for e in edges] == ["true", "false", "false", "false", "false"]
    assert edges[1]["data_model_violations"] == "domain_violation|range_violation"
    meta = read_metadata(tmp_path)
    assert meta["biolink"]["biolink_version"] == "9.9.9"
    assert meta["validation"]["edges_invalid"] == 4
    assert meta["validation"]["policy"] == "annotate"


def test_drop_policy_and_repair(tmp_path, mini_profile, sample_nodes, sample_edges):
    v = BiolinkValidator(mini_profile, policy="drop", repair_reversed=True)
    sample_edges[1]["publications"] = ["PMID:2"]  # otherwise the repaired edge duplicates #0
    g = build_kgx(sample_nodes, sample_edges, tmp_path, validator=v, fmt="jsonl")
    edges = list(g.iter_edges())
    assert len(edges) == 2
    assert edges[1]["data_model_repaired"] == "reversed" and edges[1]["subject"] == "CHEBI:1"
    assert g.metadata["validation"]["edges_dropped"] == 3


def test_edge_ids_are_stable_and_provenance_aware():
    a = {"subject": "A", "predicate": "biolink:treats", "object": "B", "publications": ["P:2", "P:1"]}
    b = dict(a, publications=["P:1", "P:2"])
    c = dict(a, publications=["P:3"])
    d = dict(a, species_context_qualifier="NCBITaxon:9606")
    assert make_edge_id(a) == make_edge_id(b) != make_edge_id(c) != make_edge_id(d)
    assert make_edge_id(a, prefix="x:").startswith("x:")
    assert make_edge_id(a, id_fields=()) == make_edge_id(c, id_fields=())


def test_existing_ids_kept_unless_overwritten(tmp_path):
    edges = [{"id": "keep:1", "subject": "A", "predicate": "related_to", "object": "B"}]
    g = build_kgx([{"id": "A"}, {"id": "B"}], edges, tmp_path / "a")
    assert next(g.iter_edges())["id"] == "keep:1"
    g = build_kgx([{"id": "A"}], edges, tmp_path / "b", overwrite_ids=True, id_prefix="new:")
    assert next(g.iter_edges())["id"].startswith("new:")


def test_custom_edge_id_maps_defaults_and_transforms(tmp_path):
    nodes = [{"curie": "A:1", "category": "Gene"}, {"curie": "A:2", "category": "Gene"},
             {"curie": "SKIP", "category": "Gene"}]
    edges = [{"s": "A:1", "p": "related_to", "o": "A:2"}]
    g = build_kgx(nodes, edges, tmp_path, node_map={"curie": "id"},
                  edge_map={"s": "subject", "p": "predicate", "o": "object"},
                  node_defaults={"provided_by": ["infores:me"]},
                  edge_defaults={"primary_knowledge_source": "infores:me"},
                  node_transform=lambda r: None if r["id"] == "SKIP" else r,
                  edge_transform=lambda r: {**r, "note": "x"},
                  edge_id=lambda r: f"{r['subject']}>{r['object']}")
    nodes_out = list(g.iter_nodes())
    assert [n["id"] for n in nodes_out] == ["A:1", "A:2"]
    assert nodes_out[0]["provided_by"] == "infores:me"
    e = next(g.iter_edges())
    assert e["id"] == "A:1>A:2" and e["primary_knowledge_source"] == "infores:me"
    assert e["note"] == "x"


def test_inputs_pydantic_dataclass_dataframe(tmp_path):
    @dataclasses.dataclass
    class Node:
        id: str
        category: str

    pydantic = pytest.importorskip("pydantic")

    class Edge(pydantic.BaseModel):
        subject: str
        predicate: str
        object: str

    g = build_kgx([Node("A", "Gene"), Node("B", "Gene")], [Edge(subject="A", predicate="related_to",
                                                                  object="B")], tmp_path / "x")
    assert g.metadata["nodes"] == 2 and g.metadata["edges"] == 1
    pd = pytest.importorskip("pandas")
    g2 = build_kgx(pd.DataFrame([{"id": "A", "category": "Gene"}]),
                   pd.DataFrame([{"subject": "A", "predicate": "related_to", "object": "A"}]),
                   tmp_path / "y")
    assert g2.metadata["edges"] == 1
    with pytest.raises(TypeError):
        build_kgx([object()], [], tmp_path / "z")


def test_paths_in_paths_out_and_validate_kgx(tmp_path, mini_profile, sample_nodes, sample_edges):
    src = build_kgx(sample_nodes, sample_edges, tmp_path / "raw")
    out = validate_kgx(src.nodes_path, src.edges_path, tmp_path / "checked",
                       validator=BiolinkValidator(mini_profile), index="sqlite")
    edges = list(out.iter_edges())
    assert [e["id"] for e in edges] == [e["id"] for e in src.iter_edges()]
    assert out.metadata["validation"]["edges"] == 5


def test_jsonl_gzip_and_open(tmp_path, sample_nodes, sample_edges):
    g = build_kgx(sample_nodes, sample_edges, tmp_path, fmt="jsonl", compress=True)
    assert g.nodes_path.endswith("nodes.jsonl.gz")
    again = KgxGraph.open(tmp_path)
    assert again.fmt == "jsonl" and again.metadata["edges"] == 5
    assert again.node_columns()[:2] == ["id", "category"]
    assert KgxGraph.open(g.nodes_path, g.edges_path).metadata["nodes"] == 5
    with pytest.raises(FileNotFoundError):
        KgxGraph.open(tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        KgxGraph.open(tmp_path / "a.tsv", tmp_path / "b.tsv")


def test_build_requires_destination(sample_nodes):
    with pytest.raises(ValueError):
        build_kgx(sample_nodes, [])


def test_validator_true_uses_configured_profile(tmp_path, monkeypatch, sample_nodes):
    monkeypatch.setenv("KGXPORT_BIOLINK_VERSION", "bundled")
    g = build_kgx(sample_nodes, [], tmp_path, validator=True, metadata={"project": "t"})
    meta = json.loads((tmp_path / "graph_metadata.json").read_text())
    assert meta["project"] == "t" and meta["biolink"]["n_predicates"] > 100
    assert g.metadata["validation"]["nodes"] == 5


def test_declared_columns_still_get_annotations(tmp_path, mini_profile, sample_nodes):
    g = build_kgx(sample_nodes, [], tmp_path, node_columns=["id", "category"],
                  validator=BiolinkValidator(mini_profile))
    print(read_columns(g.nodes_path))
    assert read_columns(g.nodes_path) == ["id", "category", "data_model_valid", "data_model_violations"]


def test_repaired_duplicate_collapses(tmp_path, mini_profile, sample_nodes, sample_edges):
    v = BiolinkValidator(mini_profile, repair_reversed=True)
    g = build_kgx(sample_nodes, sample_edges[:2], tmp_path, validator=v)
    assert g.metadata["edges"] == 1 and g.metadata["duplicate_edges"] == 1


def test_tsv_inputs_keep_renamed_and_added_columns(tmp_path):
    """Field-map renames and transform-added keys survive TSV path inputs."""
    from kgxport.kgx.writers import write_records

    write_records([{"curie": "A", "category": ["biolink:Gene"]}, {"curie": "B"}],
                  [{"source": "A", "predicate": "related_to", "target": "B"}],
                  tmp_path / "n.tsv", tmp_path / "e.tsv", dedup=False)
    g = build_kgx(tmp_path / "n.tsv", tmp_path / "e.tsv", tmp_path / "out",
                  node_map={"curie": "id"}, edge_map={"source": "subject", "target": "object"},
                  edge_transform=lambda r: {**r, "added": 1})
    cols = read_columns(g.edges_path)
    assert {"subject", "object", "added"} <= set(cols) and "source" not in cols
    assert [n["id"] for n in g.iter_nodes()] == ["A", "B"]


def test_duplicate_nodes_first_wins_for_validation(tmp_path, mini_profile):
    """The node index uses the same (first) record the writer keeps."""
    nodes = [{"id": "CHEBI:1", "category": "Drug"}, {"id": "MONDO:1", "category": "Disease"},
             {"id": "CHEBI:1", "category": "Gene"}]
    edges = [{"subject": "CHEBI:1", "predicate": "treats", "object": "MONDO:1"}]
    g = build_kgx(nodes, edges, tmp_path,
                  validator=BiolinkValidator(mini_profile, required_edge_fields=()))
    assert next(g.iter_edges())["data_model_valid"] == "true"
    assert g.metadata["nodes"] == 2 and g.metadata["duplicate_nodes"] == 1
    assert g.metadata["validation"]["nodes"] == 2


def test_jsonl_nan_becomes_null(tmp_path):
    g = build_kgx([{"id": "A", "score": float("nan")}], [], tmp_path, fmt="jsonl")
    line = open(g.nodes_path).read()
    assert "NaN" not in line and json.loads(line)["score"] is None
