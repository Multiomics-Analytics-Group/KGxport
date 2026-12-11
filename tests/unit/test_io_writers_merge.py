"""Streaming readers, writers and shard merging."""

from __future__ import annotations

import gzip
import json
import logging
import shutil

import pytest

from kgxport.kgx.io import count_records, detect_format, read_columns, read_records
from kgxport.kgx.merge import list_shards, merge_files, merge_shards
from kgxport.kgx.schema import PropertySchema
from kgxport.kgx.writers import KgxWriter, write_records

NODES = [{"id": "A:1", "category": ["biolink:Gene"], "name": "a\tb"},
         {"id": "A:2", "category": ["biolink:Gene", "biolink:NamedThing"], "name": "c"}]
EDGES = [{"id": "e1", "subject": "A:1", "predicate": "biolink:related_to", "object": "A:2",
          "negated": False, "publications": ["PMID:1", "PMID:2"], "score": 0.5}]


@pytest.mark.parametrize("name,fmt", [("n.tsv", "tsv"), ("n.tsv.gz", "tsv"), ("x.jsonl", "jsonl"),
                                      ("x.json", "json"), ("x.csv", "csv"), ("x.parquet", "parquet"),
                                      ("x.ndjson", "jsonl")])
def test_detect_format(name, fmt):
    assert detect_format(name) == fmt


def test_detect_format_unknown():
    with pytest.raises(ValueError):
        detect_format("graph.xml")


@pytest.mark.parametrize("fmt,ext", [("tsv", "tsv"), ("jsonl", "jsonl"), ("tsv", "tsv.gz")])
def test_write_then_read_round_trip(tmp_path, fmt, ext):
    n, e = tmp_path / f"nodes.{ext}", tmp_path / f"edges.{ext}"
    counts = write_records(NODES, EDGES, n, e, fmt=fmt)
    assert counts == {"nodes": 2, "edges": 1}
    schema = PropertySchema({"score": "float"})
    nodes = list(read_records(n, fmt=fmt, schema=schema))
    edges = list(read_records(e, fmt=fmt, schema=schema))
    assert nodes[1]["category"] == ["biolink:Gene", "biolink:NamedThing"]
    assert edges[0]["publications"] == ["PMID:1", "PMID:2"]
    assert edges[0]["negated"] is False and edges[0]["score"] == 0.5
    if fmt == "tsv":
        assert nodes[0]["name"] == "a b"  # tab collapsed, grid intact
        raw = (gzip.open(e, "rt") if ext.endswith(".gz") else open(e)).read()
        assert "\tfalse\t" in raw  # lowercase booleans
    assert count_records(n, fmt) == 2


def test_writer_dedup_and_counts(tmp_path):
    with KgxWriter(tmp_path / "n.tsv", tmp_path / "e.tsv") as w:
        assert w.add(NODES + NODES, EDGES + EDGES) == (2, 1)
    assert (w.n_duplicate_nodes, w.n_duplicate_edges) == (2, 1)
    with KgxWriter(tmp_path / "n2.tsv", tmp_path / "e2.tsv", dedup=False) as w2:
        w2.add(NODES + NODES, [])
    assert w2.n_nodes == 4


def test_writer_declared_columns_and_late_keys(tmp_path, caplog):
    with KgxWriter(tmp_path / "n.tsv", tmp_path / "e.tsv", node_columns=["id", "name"]) as w:
        with caplog.at_level(logging.WARNING):
            w.add([{"id": "A", "name": "x", "extra": 1}, {"id": "B", "extra": 2}], [])
    assert read_columns(tmp_path / "n.tsv") == ["id", "name"]
    assert sum("extra" in r.message for r in caplog.records) == 1  # warned once


def test_writer_inferred_header_core_first_and_empty_files(tmp_path):
    with KgxWriter(tmp_path / "n.tsv", tmp_path / "e.tsv") as w:
        w.add([{"name": "x", "id": "A", "category": ["biolink:Gene"]}], [])
    assert read_columns(tmp_path / "n.tsv") == ["id", "category", "name"]
    assert read_columns(tmp_path / "e.tsv")[:4] == ["id", "subject", "predicate", "object"]
    assert list(read_records(tmp_path / "e.tsv")) == []


def test_writer_rejects_bad_format(tmp_path):
    with pytest.raises(ValueError):
        KgxWriter(tmp_path / "n", tmp_path / "e", fmt="xml")


def test_read_json_graph_and_csv(tmp_path):
    p = tmp_path / "graph.json"
    p.write_text(json.dumps({"nodes": NODES, "edges": EDGES}))
    assert len(list(read_records(p, part="edges"))) == 1
    assert len(list(read_records(p))) == 2
    c = tmp_path / "nodes.csv"
    c.write_text('id,name\nA,"x, y"\n\nB\n')
    rows = list(read_records(c))
    assert rows == [{"id": "A", "name": "x, y"}, {"id": "B"}]
    assert read_columns(tmp_path / "graph.json") == ["id", "category", "name"]


def test_merge_tsv_with_dedup_and_missing_shard(tmp_path):
    shards = []
    for i in range(3):
        n, e = tmp_path / f"n{i}.tsv", tmp_path / f"e{i}.tsv"
        write_records(NODES, EDGES, n, e)
        shards.append((str(n), str(e)))
    counts = merge_shards([s[0] for s in shards] + [str(tmp_path / "absent.tsv")],
                          [s[1] for s in shards], tmp_path / "N.tsv", tmp_path / "E.tsv")
    assert counts == {"nodes": 2, "edges": 1}
    nodup = merge_files([s[0] for s in shards], tmp_path / "nodes_merged.tsv", dedup=False)
    assert nodup == 6
    assert list_shards(tmp_path, "n?.tsv") == sorted(s[0] for s in shards)


def test_merge_rejects_different_headers(tmp_path):
    write_records(NODES, [], tmp_path / "a.tsv", tmp_path / "x.tsv")
    write_records([{"id": "Z"}], [], tmp_path / "b.tsv", tmp_path / "y.tsv")
    with pytest.raises(ValueError):
        merge_files([tmp_path / "a.tsv", tmp_path / "b.tsv"], tmp_path / "out.tsv")


def test_merge_jsonl(tmp_path):
    for i in range(2):
        write_records(NODES, EDGES, tmp_path / f"n{i}.jsonl", tmp_path / f"e{i}.jsonl", fmt="jsonl")
    counts = merge_shards([tmp_path / "n0.jsonl", tmp_path / "n1.jsonl"],
                          [tmp_path / "e0.jsonl", tmp_path / "e1.jsonl"],
                          tmp_path / "N.jsonl", tmp_path / "E.jsonl")
    assert counts == {"nodes": 2, "edges": 1}
    with pytest.raises(ValueError):
        merge_files([tmp_path / "n0.jsonl"], tmp_path / "N.parquet", fmt="parquet")


@pytest.mark.skipif(shutil.which("sort") is None, reason="needs the system sort")
def test_merge_external_dedup(tmp_path):
    for i in range(2):
        write_records(NODES, EDGES, tmp_path / f"n{i}.tsv", tmp_path / f"e{i}.tsv")
    n = merge_files([tmp_path / "e0.tsv", tmp_path / "e1.tsv"], tmp_path / "E.tsv",
                    dedup="external")
    assert n == 1
    assert read_columns(tmp_path / "E.tsv")[0] == "id"
    with pytest.raises(ValueError):
        merge_files([tmp_path / "n0.jsonl"], tmp_path / "N.jsonl", dedup="external")
