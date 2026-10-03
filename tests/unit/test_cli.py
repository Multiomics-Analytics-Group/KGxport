"""Command-line interface."""

from __future__ import annotations

import json

from kgxport.cli import main
from kgxport.kgx.graph import build_kgx

from ..conftest import FIXTURES


def test_build_validate_merge_load_profile(tmp_path, sample_nodes, sample_edges, capsys):
    raw = build_kgx(sample_nodes, sample_edges, tmp_path / "raw")
    mini = str(FIXTURES / "mini-biolink.yaml")
    assert main(["build", "--nodes", raw.nodes_path, "--edges", raw.edges_path, "--out-dir",
                 str(tmp_path / "b"), "--validate", "--biolink-version", mini,
                 "--repair-reversed"]) == 0
    meta = json.loads(capsys.readouterr().out)
    assert meta["validation"]["edges_repaired"] == 1

    assert main(["validate", "--nodes", raw.nodes_path, "--edges", raw.edges_path,
                 "--out-dir", str(tmp_path / "v"), "--biolink-version", mini,
                 "--policy", "drop", "--index", "sqlite"]) == 0
    meta = json.loads(capsys.readouterr().out)
    assert meta["edges"] == 1 and meta["validation"]["edges_dropped"] == 4

    assert main(["merge", "--nodes", raw.nodes_path, raw.nodes_path, "--edges",
                 raw.edges_path, "--out-nodes", str(tmp_path / "m/n.tsv"), "--out-edges",
                 str(tmp_path / "m/e.tsv")]) == 0
    assert json.loads(capsys.readouterr().out) == {"nodes": 5, "edges": 5}

    assert main(["load", str(tmp_path / "b"), "--backend", "neo4j", "--mode", "script",
                 "--out-dir", str(tmp_path / "n4j"), "--only-valid"]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("neo4j-admin database import full")
    assert "CREATE CONSTRAINT" in out.out and "filtered 3" in out.err

    assert main(["load", str(tmp_path / "b"), "--backend", "memgraph", "--mode", "script",
                 "--out-dir", str(tmp_path / "mg"), "--keep-biolink-prefix"]) == 0
    assert "`biolink:treats`" in capsys.readouterr().out

    assert main(["load", str(tmp_path / "b"), "--backend", "falkordb", "--mode", "script",
                 "--out-dir", str(tmp_path / "fk"), "--graph-name", "g1"]) == 0
    assert "falkordb-bulk-insert g1" in capsys.readouterr().out
    # bulk without --run only writes files (nothing executed, no server needed)
    assert main(["load", str(tmp_path / "b"), "--backend", "falkordb", "--mode", "bulk",
                 "--out-dir", str(tmp_path / "fk2")]) == 0
    assert (tmp_path / "fk2" / "falkordb_nodes.csv").exists()
    assert "falkordb-bulk-insert" in capsys.readouterr().out

    save = tmp_path / "p.json.gz"
    assert main(["profile", "--biolink-version", "bundled", "--save", str(save)]) == 0
    assert json.loads(capsys.readouterr().out)["n_predicates"] > 100 and save.exists()
