"""End-to-end loads into real databases.

Skipped unless the matching environment variable points at a running server, e.g.::

    docker run -d -p 7687:7687 -e NEO4J_AUTH=neo4j/testtest neo4j:5
    docker run -d -p 7688:7687 memgraph/memgraph
    docker run -d -p 6379:6379 falkordb/falkordb
    KGXPORT_TEST_NEO4J_URI=neo4j://localhost:7687 KGXPORT_TEST_NEO4J_AUTH=neo4j:testtest \\
    KGXPORT_TEST_MEMGRAPH_URI=bolt://localhost:7688 \\
    KGXPORT_TEST_FALKORDB_URL=redis://localhost:6379 pytest -m integration

The same fixture graph is loaded through every backend and the same Cypher checks are run,
so the three stores are verified to hold the identical canonical graph.
"""

from __future__ import annotations

import os
import uuid

import pytest

from kgxport import BiolinkValidator, build_kgx, load
from kgxport.loaders.falkordb import FalkorDBExecutor
from kgxport.loaders.memgraph import MemgraphExecutor
from kgxport.loaders.neo4j import Neo4jExecutor

pytestmark = pytest.mark.integration

CHECKS = {
    "nodes": ("MATCH (n:NamedThing) RETURN count(n) AS c", 5),
    "drug_label": ("MATCH (n:Drug) RETURN count(n) AS c", 1),
    "edges": ("MATCH (:NamedThing)-[r]->(:NamedThing) RETURN count(r) AS c", 4),
    "treats": ("MATCH ()-[r:treats]->() RETURN count(r) AS c", 3),
    "invalid": ("MATCH ()-[r]->() WHERE r.data_model_valid = false RETURN count(r) AS c", 3),
    "typed_bool": ("MATCH ()-[r]->() WHERE r.speculated = true RETURN count(r) AS c", 1),
    "typed_float": ("MATCH ()-[r]->() WHERE r.score > 0.5 RETURN count(r) AS c", 1),
    "violations": ("MATCH ()-[r]->() WHERE 'domain_violation' IN r.data_model_violations "
                   "RETURN count(r) AS c", 2),
    "meta": ("MATCH (m:KgxGraphMeta) RETURN count(m) AS c", 1),
}


@pytest.fixture()
def kg(tmp_path, mini_profile, sample_nodes, sample_edges):
    sample_edges[0].update(speculated=True)
    return build_kgx(sample_nodes, sample_edges, tmp_path / "kg",
                     validator=BiolinkValidator(mini_profile))


def _check(executor):
    for name, (query, expected) in CHECKS.items():
        got = executor.run(query)[0]["c"]
        assert got == expected, f"{name}: {got} != {expected}"


def _auth(var):
    raw = os.environ.get(var)
    return tuple(raw.split(":", 1)) if raw else None


@pytest.mark.skipif(not os.environ.get("KGXPORT_TEST_NEO4J_URI"), reason="no Neo4j")
def test_neo4j_online(kg):
    ex = Neo4jExecutor(os.environ["KGXPORT_TEST_NEO4J_URI"], _auth("KGXPORT_TEST_NEO4J_AUTH"))
    try:
        ex.run("MATCH (n) DETACH DELETE n")
        report = load(kg, "neo4j", executor=ex, batch_size=2)
        assert report.edges == 4 and report.skipped_edges == 1
        _check(ex)
        load(kg, "neo4j", executor=ex)   # idempotent re-load
        _check(ex)
    finally:
        ex.close()


@pytest.mark.skipif(not os.environ.get("KGXPORT_TEST_MEMGRAPH_URI"), reason="no Memgraph")
def test_memgraph_online(kg):
    ex = MemgraphExecutor(os.environ["KGXPORT_TEST_MEMGRAPH_URI"],
                          _auth("KGXPORT_TEST_MEMGRAPH_AUTH") or ("", ""))
    try:
        ex.run("MATCH (n) DETACH DELETE n", autocommit=True)
        load(kg, "memgraph", executor=ex, workers=2, batch_size=2)
        _check(ex)
    finally:
        ex.close()


@pytest.mark.skipif(not os.environ.get("KGXPORT_TEST_MEMGRAPH_IMPORT_DIR"),
                    reason="needs a directory shared with the Memgraph server")
def test_memgraph_bulk(kg):
    shared = os.environ["KGXPORT_TEST_MEMGRAPH_IMPORT_DIR"]
    server = os.environ.get("KGXPORT_TEST_MEMGRAPH_SERVER_DIR", shared)
    ex = MemgraphExecutor(os.environ["KGXPORT_TEST_MEMGRAPH_URI"])
    try:
        ex.run("MATCH (n) DETACH DELETE n", autocommit=True)
        load(kg, "memgraph", "bulk", executor=ex, out_dir=shared, server_dir=server)
        _check(ex)
    finally:
        ex.close()


@pytest.mark.skipif(not os.environ.get("KGXPORT_TEST_FALKORDB_URL"), reason="no FalkorDB")
def test_falkordb_online(kg):
    name = f"kgxport_test_{uuid.uuid4().hex[:8]}"
    ex = FalkorDBExecutor(name, os.environ["KGXPORT_TEST_FALKORDB_URL"])
    try:
        load(kg, "falkordb", executor=ex, batch_size=2)
        _check(ex)
    finally:
        try:
            ex.graph.delete()
        finally:
            ex.close()
