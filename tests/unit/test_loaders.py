"""Loaders: plan typing, online Cypher batches (fake DB), bulk/script file emitters."""

from __future__ import annotations

import csv
import json

import pytest

from kgxport import BiolinkValidator, KgxGraph, LoadPlan, build_kgx, load
from kgxport.loaders import base as base_mod
from kgxport.loaders.base import (flatten_metadata, is_transient, labels_clause, quote_name,
                                  run_with_retry, sanitize_name)
from kgxport.loaders.cypher import CypherDialect, load_online
from kgxport.loaders.falkordb import (FalkorDBDialect, FalkorDBExecutor, apply_category_labels,
                                      load_falkordb, write_falkordb_csv)
from kgxport.loaders.memgraph import MemgraphDialect, load_memgraph
from kgxport.loaders.neo4j import (Neo4jDialect, Neo4jExecutor, admin_import_command,
                                   load_neo4j, neo4j_load_csv_script)

from ..conftest import FakeExecutor


@pytest.fixture()
def graph(tmp_path, mini_profile, sample_nodes, sample_edges) -> KgxGraph:
    sample_edges[0].update(speculated=True, calibrated_confidence=0.75)
    return build_kgx(sample_nodes, sample_edges, tmp_path / "kg",
                     validator=BiolinkValidator(mini_profile))


@pytest.fixture()
def plan(graph, mini_profile) -> LoadPlan:
    return LoadPlan.from_graph(graph, profile=mini_profile)


def test_names_and_quoting():
    assert sanitize_name("biolink:treats") == "biolink_treats"
    assert sanitize_name("3prime") == "_3prime" and sanitize_name("") == "_"
    assert quote_name("a`b") == "`a``b`"
    assert labels_clause(["A", "B"]) == ":`A`:`B`" and labels_clause([]) == ""


def test_plan_types_every_column(plan):
    t = plan.schema.type_of
    assert t("speculated") == "bool"             # sniffed, no hand-kept table needed
    assert t("calibrated_confidence") == "float"
    assert t("score") == "float" and t("negated") == "bool"
    assert t("data_model_violations") == "str[]" and t("data_model_valid") == "bool"


def test_plan_mapping(plan):
    node = {"id": "CHEBI:1", "category": "biolink:Drug|biolink:ChemicalEntity", "name": "x"}
    assert plan.node_labels(node) == ("NamedThing", "Drug", "ChemicalEntity")
    assert plan.extra_labels(node) == ("Drug", "ChemicalEntity")
    edge = {"id": "e", "subject": "a", "object": "b", "predicate": "biolink:treats",
            "score": "0.5", "data_model_valid": "false", "publications": ""}
    assert plan.rel_type(edge) == "treats"
    props = plan.edge_props(edge)
    assert props == {"id": "e", "predicate": "biolink:treats", "score": 0.5,
                     "data_model_valid": False}
    assert plan.keep_edge(edge)
    strict = LoadPlan(plan.node_columns, plan.edge_columns, plan.schema, only_valid=True,
                      strip_prefix=False, category_labels=False, base_label="Entity")
    assert not strict.keep_edge(edge) and strict.rel_type(edge) == "biolink:treats"
    assert strict.node_labels(node) == ("Entity",)


@pytest.mark.parametrize("dialect", [CypherDialect(), Neo4jDialect(), MemgraphDialect(),
                                     FalkorDBDialect()])
def test_online_load_merge(graph, plan, dialect):
    db = FakeExecutor()
    report = load_online(graph, db, plan, dialect=dialect, batch_size=2)
    assert report.nodes == 5
    assert report.edges == 4 and report.skipped_edges == 1   # NOPE:1 does not exist
    assert {e["type"] for e in db.edges} == {"treats", "frobnicates"}
    assert db.labels["CHEBI:1"] >= {"NamedThing", "Drug"}
    assert db.nodes["CHEBI:1"]["data_model_valid"] is True
    first_edge = next(e for e in db.edges if e["props"].get("score") == 0.9)
    assert first_edge["props"]["speculated"] is True
    assert first_edge["props"]["predicate"] == "biolink:treats"
    assert "subject" not in first_edge["props"]
    assert db.queries[0][2] is True                          # index statement autocommits
    meta = [q for q in db.queries if "KgxGraphMeta" in q[0]]
    assert meta and json.loads(meta[0][1]["props"]["metadata_json"])["edges"] == 5
    assert all("UNWIND $rows" in q[0] for q in db.queries[1:-1])


def test_online_create_mode_only_valid_and_threads(graph, mini_profile):
    plan = LoadPlan.from_graph(graph, profile=mini_profile, only_valid=True)
    db = FakeExecutor()
    seen = []
    report = load_online(graph, db, plan, write="create", workers=3, batch_size=1,
                         progress=lambda phase, n: seen.append(phase))
    assert report.filtered_edges == 4 and report.edges == 1
    assert any("CREATE (s)-[r:`treats`]->(o)" in q[0] for q in db.queries)
    assert "nodes" in seen and "edges" in seen
    with pytest.raises(ValueError):
        load_online(graph, db, plan, write="upsert")


def test_online_retries_transient_errors(graph, plan, monkeypatch):
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: None)
    db = FakeExecutor(fail_times=2)
    assert load_online(graph, db, plan).nodes == 5
    bad = FakeExecutor(fail_times=1, error=RuntimeError("syntax error"))
    with pytest.raises(RuntimeError):
        load_online(graph, bad, plan)


def test_index_errors_benign_or_raised(graph, plan):
    class Exists(FakeExecutor):
        def run(self, query, params=None, autocommit=False):
            if query.startswith("CREATE INDEX"):
                raise RuntimeError("Index already exists")
            return super().run(query, params, autocommit)

    assert load_online(graph, Exists(), plan, dialect=FalkorDBDialect()).nodes == 5

    class Broken(FakeExecutor):
        def run(self, query, params=None, autocommit=False):
            if query.startswith("CREATE INDEX"):
                raise RuntimeError("permission denied")
            return super().run(query, params, autocommit)

    with pytest.raises(RuntimeError):
        load_online(graph, Broken(), plan)


def test_retry_helpers(monkeypatch):
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: None)
    assert is_transient(RuntimeError("Neo.TransientError.Transaction.DeadlockDetected"))
    assert not is_transient(ValueError("bad syntax"))
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("conflicting transactions")
        return "ok"

    assert run_with_retry(flaky) == "ok" and len(calls) == 3


def test_flatten_metadata():
    out = flatten_metadata({"a": 1, "b": {"c": 2}, "d": None, "e": [1]})
    assert out["a"] == 1 and out["b"] == '{"c": 2}' and "d" not in out and out["e"] == "[1]"
    assert json.loads(out["metadata_json"])["b"] == {"c": 2}


# ---------------------------------------------------------------------- neo4j
def test_neo4j_script_mode_admin_csv(graph, plan, tmp_path):
    report = load_neo4j(graph, mode="script", plan=plan, out_dir=tmp_path / "n4j",
                        database="kg", admin_args=["--threads=4"])
    assert report.nodes == 5 and report.edges == 5 and report.returncode is None
    cmd = report.commands[0]
    assert cmd[:4] == ["neo4j-admin", "database", "import", "full"]
    assert cmd[-2:] == ["--threads=4", "kg"]
    with open(report.files["edges_csv"], newline="") as fh:
        rows = list(csv.reader(fh))
    header = rows[0]
    assert header[:3] == [":START_ID", ":END_ID", ":TYPE"]
    assert {"score:double", "speculated:boolean",
            "calibrated_confidence:double", "data_model_violations:string[]",
            "data_model_valid:boolean", "category:string[]"} <= set(header)
    row = dict(zip(header, rows[1]))
    assert row[":TYPE"] == "treats" and row["predicate"] == "biolink:treats"
    assert row["speculated:boolean"] == "true"
    with open(report.files["nodes_csv"], newline="") as fh:
        nrows = list(csv.reader(fh))
    assert nrows[0][0] == "id:ID" and nrows[0][-1] == ":LABEL"
    assert nrows[1][-1] == "NamedThing|Drug"
    assert any("CREATE CONSTRAINT" in s for s in report.cypher)
    assert any("KgxGraphMeta" in s for s in report.cypher)


def test_neo4j_bulk_runs_command(graph, plan, tmp_path, monkeypatch):
    from kgxport.loaders import neo4j as n4j

    class Done:
        returncode = 0

    ran = []
    monkeypatch.setattr(n4j.subprocess, "run", lambda cmd, check=False: ran.append(cmd) or Done())
    report = load_neo4j(graph, mode="bulk", plan=plan, out_dir=tmp_path, run=True,
                        neo4j_admin="/opt/neo4j/bin/neo4j-admin")
    assert report.returncode == 0 and ran[0][0] == "/opt/neo4j/bin/neo4j-admin"
    with pytest.raises(ValueError):
        load_neo4j(graph, mode="bulk", plan=plan)
    with pytest.raises(ValueError):
        load_neo4j(graph, mode="turbo", plan=plan, out_dir=tmp_path)


def test_neo4j_online_with_executor_and_driver(graph, plan):
    db = FakeExecutor()
    report = load_neo4j(graph, plan=plan, executor=db)
    assert report.backend == "neo4j" and report.edges == 4 and not db.closed
    assert "REQUIRE n.id IS UNIQUE" in db.queries[0][0]

    class Rec:
        def __init__(self, d):
            self._d = d

        def data(self):
            return self._d

    class Session:
        def __init__(self, log):
            self.log = log

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def run(self, q, p):
            self.log.append(("session", q))
            return [Rec({"c": 1})]

    class Driver:
        def __init__(self):
            self.log = []

        def session(self, **kw):
            self.log.append(("kw", kw))
            return Session(self.log)

        def execute_query(self, q, p, **kw):
            self.log.append(("tx", kw))
            return [Rec({"c": len(p.get("rows", []))})], None, None

        def close(self):
            self.log.append("closed")

    d = Driver()
    ex = Neo4jExecutor(driver=d, database="kg")
    assert ex.run("RETURN 1", autocommit=True) == [{"c": 1}]
    assert ex.run("UNWIND $rows AS r RETURN count(r) AS c", {"rows": [1, 2]}) == [{"c": 2}]
    assert ("kw", {"database": "kg"}) in d.log and ("tx", {"database_": "kg"}) in d.log
    ex.close()
    assert "closed" not in d.log   # reused driver is not closed


def test_neo4j_load_csv_script(graph, plan, tmp_path):
    script = neo4j_load_csv_script(graph, plan, tmp_path / "imp", batch_rows=500,
                                   nodes_filename="n.csv", edges_filename="e.csv")
    assert "FROM 'file:///n.csv'" in script and "IN TRANSACTIONS OF 500 ROWS" in script
    assert "FIELDTERMINATOR" not in script          # RFC 4180 CSV, not raw KGX TSV
    assert "SET n:`Drug`" in script and "apoc" not in script.lower()
    assert "MERGE (s)-[r:`treats` {id: row.id}]->(o)" in script
    assert "`speculated`: (toLower(row.`speculated`) = 'true')" in script
    assert "`calibrated_confidence`: toFloat(row.`calibrated_confidence`)" in script
    assert "WHERE row.predicate = 'biolink:frobnicates'" in script
    assert "KgxGraphMeta" in script
    with open(tmp_path / "imp" / "e.csv", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][:4] == ["id", "subject", "predicate", "object"] and len(rows) == 6
    only = LoadPlan(plan.node_columns, plan.edge_columns, plan.schema, only_valid=True)
    neo4j_load_csv_script(graph, only, tmp_path / "only")
    assert len((tmp_path / "only" / "neo4j_load_edges.csv").read_text().splitlines()) == 2


def test_load_csv_quotes_and_shared_types(tmp_path):
    """Quotes in evidence survive; two predicates sharing a local name both get a statement."""
    g = build_kgx([{"id": "A", "category": "Gene"}, {"id": "B", "category": "Gene"}],
                  [{"subject": "A", "predicate": "biolink:treats", "object": "B",
                    "supporting_text": '"Quoted," she said'},
                   {"subject": "A", "predicate": "ex:treats", "object": "B"}], tmp_path / "kg")
    plan = LoadPlan.from_graph(g)
    script = neo4j_load_csv_script(g, plan, tmp_path / "imp")
    assert "row.predicate = 'biolink:treats'" in script and "row.predicate = 'ex:treats'" in script
    with open(tmp_path / "imp" / "neo4j_load_edges.csv", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["supporting_text"] == '"Quoted," she said'


def test_admin_command_defaults():
    cmd = admin_import_command("n.csv", "e.csv")
    assert "--array-delimiter=|" in cmd and cmd[-1] == "neo4j"


# ---------------------------------------------------------------------- memgraph
def test_memgraph_script_files_and_statements(graph, plan, tmp_path):
    report = load_memgraph(graph, mode="script", plan=plan, out_dir=tmp_path / "mg",
                           server_dir="/var/lib/memgraph/import", chunk_rows=1)
    assert report.nodes == 5 and report.edges == 5
    assert len(report.files["edge_files"]) == 5            # chunk_rows=1: one file per edge
    assert report.cypher[0] == "STORAGE MODE IN_MEMORY_ANALYTICAL"
    assert report.cypher[-1] == "STORAGE MODE IN_MEMORY_TRANSACTIONAL"
    loads = [s for s in report.cypher if s.startswith("LOAD CSV")]
    assert all("'/var/lib/memgraph/import/memgraph_" in s for s in loads)
    assert any("CREATE (n:`NamedThing`:`Drug` {id: row.id})" in s for s in loads)
    assert any("CREATE (s)-[r:`treats`]->(o)" in s for s in loads)
    assert any("ToFloat(row.`score`)" in s for s in loads)


def test_memgraph_bulk_executes_in_order(graph, plan, tmp_path):
    db = FakeExecutor()
    report = load_memgraph(graph, mode="bulk", plan=plan, out_dir=tmp_path, executor=db,
                           workers=2, write="merge", analytical=False)
    stmts = [q[0] for q in db.queries]
    assert stmts[0].startswith("CREATE INDEX ON :`NamedThing`(id)")
    first_edge = next(i for i, s in enumerate(stmts) if "MATCH (s" in s)
    assert all("MATCH (s" not in s for s in stmts[:first_edge])
    assert any("MERGE (n:`NamedThing` {id: row.id})" in s for s in stmts)
    assert "KgxGraphMeta" in stmts[-1] and report.mode == "bulk"
    assert not db.closed


def test_memgraph_online(graph, plan):
    db = FakeExecutor()
    report = load_memgraph(graph, plan=plan, executor=db, workers=2)
    assert report.backend == "memgraph" and report.edges == 4
    with pytest.raises(ValueError):
        load_memgraph(graph, mode="bulk", plan=plan)


# ---------------------------------------------------------------------- falkordb
def test_falkordb_csv_and_command(graph, plan, tmp_path):
    files = write_falkordb_csv(graph, plan, tmp_path)
    with open(files["nodes_csv"], newline="") as fh:
        header = next(csv.reader(fh))
    assert header[0] == "id:ID(NamedThing)" and "category:ARRAY" in header
    rel_files = dict((rel, p) for p, rel in files["edge_files"])
    with open(rel_files["treats"], newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][:2] == [":START_ID(NamedThing)", ":END_ID(NamedThing)"]
    row = dict(zip(rows[0], rows[1]))
    assert row["category:ARRAY"] == '["biolink:Association"]'
    assert row["data_model_violations:ARRAY"] == ""            # empty list -> empty cell
    assert row["score:DOUBLE"] == "0.9"
    report = load_falkordb(graph, mode="script", plan=plan, out_dir=tmp_path / "s",
                           graph_name="kg", url="redis://db:6379")
    cmd = report.commands[0]
    assert cmd[:4] == ["falkordb-bulk-insert", "kg", "--server-url", "redis://db:6379"]
    assert "--enforce-schema" in cmd and cmd.count("--relations-with-type") == 3


def test_falkordb_bulk_post_steps(graph, plan, tmp_path, monkeypatch):
    from kgxport.loaders import falkordb as fk

    class Done:
        returncode = 0

    monkeypatch.setattr(fk.subprocess, "run", lambda cmd, check=False: Done())
    db = FakeExecutor()
    db.node_ids.update(n["id"] for n in graph.iter_nodes())
    report = load_falkordb(graph, mode="bulk", plan=plan, out_dir=tmp_path, executor=db)
    stmts = [q[0] for q in db.queries]
    assert report.returncode == 0
    assert stmts[0].startswith("CREATE INDEX FOR (n:`NamedThing`) ON (n.id)")
    assert any("SET n:`Drug`" in s for s in stmts)
    assert "KgxGraphMeta" in stmts[-1]


def test_apply_category_labels_counts(graph, plan, tmp_path):
    files = write_falkordb_csv(graph, plan, tmp_path)
    db = FakeExecutor()
    db.run = lambda q, p=None, autocommit=False: [{"c": len(p["ids"])}]
    assert apply_category_labels(db, files["labels_csv"], plan, batch_size=2) == 5


def test_falkordb_executor_maps_rows():
    class Res:
        header = [[1, "c"], [1, "d"]]
        result_set = [[3, "x"]]

    class G:
        def query(self, q, p):
            return Res()

    class DB:
        def select_graph(self, name):
            assert name == "kg"
            return G()

    ex = FalkorDBExecutor("kg", db=DB())
    assert ex.run("MATCH (n) RETURN 1") == [{"c": 3, "d": "x"}]
    ex.close()


def test_falkordb_online(graph, plan):
    db = FakeExecutor()
    assert load_falkordb(graph, plan=plan, executor=db).edges == 4


# ---------------------------------------------------------------------- dispatcher
def test_load_dispatch_and_errors(graph, tmp_path):
    db = FakeExecutor()
    report = load(str(tmp_path / "kg"), "neo4j", executor=db, only_valid=True)
    assert report.edges == 1 and report.filtered_edges == 4
    report = load(graph, "memgraph", "script", out_dir=tmp_path / "x",
                  types={"score": "str"}, strip_prefix=False)
    assert any("`biolink:treats`" in s for s in report.cypher)
    with pytest.raises(ValueError):
        load(graph, "arangodb")
    with pytest.raises(ValueError):
        load(graph, "neo4j", "fast")


def test_plan_scans_all_records_for_columns_and_types(tmp_path):
    """Late JSONL columns are found; sniffed types fit every value (full scan)."""
    nodes = [{"id": f"N:{i}", "rank": str(i)} for i in range(1500)]
    nodes[-1]["rank"] = "0.5"
    nodes[-1]["late"] = "x"
    nodes[0]["code"] = "007"
    g = build_kgx(nodes, [], tmp_path, fmt="jsonl")
    plan = LoadPlan.from_graph(g)
    assert "late" in plan.node_columns
    assert plan.schema.type_of("rank") == "float"
    assert plan.schema.type_of("code") == "str"           # leading zeros are identifiers
    sampled = LoadPlan.from_graph(g, sample=10)
    assert "late" not in sampled.node_columns
    assert sampled.schema.type_of("rank") == "int"
    assert sampled.schema.cast("rank", "0.5") == "0.5"     # too-narrow sniff: kept as text


def test_memgraph_bulk_restores_storage_mode_on_failure(graph, plan, tmp_path):
    class Failing(FakeExecutor):
        def run(self, query, params=None, autocommit=False):
            if "MATCH (s" in query:
                raise RuntimeError("syntax error in LOAD CSV")
            return super().run(query, params, autocommit)

    db = Failing()
    with pytest.raises(RuntimeError):
        load_memgraph(graph, mode="bulk", plan=plan, out_dir=tmp_path, executor=db, workers=2)
    assert db.queries[-1][0] == "STORAGE MODE IN_MEMORY_TRANSACTIONAL"


def test_memgraph_many_label_sets_with_few_open_files(tmp_path):
    from kgxport.loaders.memgraph import write_memgraph_csv

    nodes = [{"id": f"N:{i}", "category": f"biolink:C{i % 7}"} for i in range(50)]
    g = build_kgx(nodes, [], tmp_path / "kg")
    files = write_memgraph_csv(g, LoadPlan.from_graph(g), tmp_path / "mg", max_open=2)
    assert len(files["node_files"]) == 7
    rows = sum(len(open(p).read().splitlines()) - 1 for p, _ in files["node_files"])
    assert rows == 50


def test_falkordb_array_cells_are_python_literals():
    from kgxport.loaders.falkordb import _cell

    assert _cell([True, False]) == "[True, False]"
    assert _cell(["a", 'b"c']) == '["a", "b\\"c"]'
    assert _cell([1, 2.5]) == "[1, 2.5]" and _cell([]) == ""


def test_falkordb_command_skips_invalid_records(graph, plan, tmp_path):
    report = load_falkordb(graph, mode="script", plan=plan, out_dir=tmp_path)
    assert {"--skip-invalid-nodes", "--skip-invalid-edges"} <= set(report.commands[0])
