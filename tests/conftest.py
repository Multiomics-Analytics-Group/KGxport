"""Shared fixtures: a tiny Biolink model compiled offline, sample graphs, a fake database."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

from kgxport.biolink import BiolinkProfile, BiolinkValidator, compile_yaml

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def mini_profile() -> BiolinkProfile:
    """The mini Biolink model in tests/fixtures, compiled once."""
    text = (FIXTURES / "mini-biolink.yaml").read_text(encoding="utf-8")
    return compile_yaml(text, meta={"ref": "test", "source": "fixture"})


@pytest.fixture()
def validator(mini_profile: BiolinkProfile) -> BiolinkValidator:
    """A default (annotate) validator over the mini profile."""
    return BiolinkValidator(mini_profile)


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path_factory, monkeypatch):
    """Keep every test's Biolink cache private and offline-safe."""
    from kgxport.biolink import clear_profile_cache

    monkeypatch.setenv("KGXPORT_CACHE_DIR", str(tmp_path_factory.mktemp("cache")))
    clear_profile_cache()
    yield
    clear_profile_cache()


PROV = {"knowledge_level": "knowledge_assertion", "agent_type": "text_mining_agent",
        "primary_knowledge_source": "infores:test"}


@pytest.fixture()
def sample_nodes() -> List[Dict[str, Any]]:
    """Five nodes covering valid, unknown-category and deprecated cases."""
    return [
        {"id": "CHEBI:1", "category": "Drug", "name": "aspirin"},
        {"id": "MONDO:1", "category": ["biolink:Disease"], "name": "diabetes"},
        {"id": "NCBIGene:1", "category": "biolink:Gene", "name": "INS"},
        {"id": "HP:1", "category": "PhenotypicFeature", "name": "fever"},
        {"id": "X:1", "category": "Gizmo", "name": "mystery"},
    ]


@pytest.fixture()
def sample_edges() -> List[Dict[str, Any]]:
    """Edges: valid, reversed, domain-violating, unknown predicate, dangling."""
    return [
        {"subject": "CHEBI:1", "predicate": "treats", "object": "MONDO:1", "score": 0.9, **PROV},
        {"subject": "MONDO:1", "predicate": "biolink:treats", "object": "CHEBI:1", **PROV},
        {"subject": "NCBIGene:1", "predicate": "biolink:treats", "object": "MONDO:1", **PROV},
        {"subject": "CHEBI:1", "predicate": "biolink:frobnicates", "object": "HP:1", **PROV},
        {"subject": "CHEBI:1", "predicate": "biolink:causes", "object": "NOPE:1", **PROV},
    ]


class FakeExecutor:
    """In-memory stand-in for a Cypher database connection.

    It understands the statements kgxport's online loaders emit well enough to keep a node-id
    set and count the rows a real database would write.
    """

    def __init__(self, fail_times: int = 0, error: Optional[Exception] = None) -> None:
        self.queries: List[tuple] = []
        self.node_ids: set = set()
        self.nodes: Dict[str, Dict[str, Any]] = {}
        self.edges: List[Dict[str, Any]] = []
        self.labels: Dict[str, set] = {}
        self._fail = fail_times
        self._error = error or RuntimeError("TransientError: deadlock detected")
        self.closed = False

    def run(self, query: str, params: Optional[Mapping[str, Any]] = None,
            autocommit: bool = False) -> List[Dict[str, Any]]:
        if self._fail > 0 and "UNWIND" in query:
            self._fail -= 1
            raise self._error
        self.queries.append((query, dict(params or {}), autocommit))
        rows = (params or {}).get("rows")
        if rows is None:
            return [{"c": 1}]
        if "MATCH (s" in query:
            ok = [r for r in rows if r["subject"] in self.node_ids and r["object"] in self.node_ids]
            rel = re.search(r"\[r:`([^`]+)`", query).group(1)
            for r in ok:
                self.edges.append({"type": rel, **r})
            return [{"c": len(ok)}]
        labels = re.findall(r":`([^`]+)`", query)
        for r in rows:
            self.node_ids.add(r["id"])
            self.nodes.setdefault(r["id"], {}).update(r["props"])
            self.labels.setdefault(r["id"], set()).update(labels)
        return [{"c": len(rows)}]

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def fake_db() -> FakeExecutor:
    """A fresh fake database."""
    return FakeExecutor()
