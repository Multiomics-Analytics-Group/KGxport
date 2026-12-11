"""Property-based round-trip tests (skipped when hypothesis is not installed)."""

from __future__ import annotations

import pytest

hypothesis = pytest.importorskip("hypothesis")
st = hypothesis.strategies

from kgxport.kgx.io import read_records  # noqa: E402
from kgxport.kgx.merge import merge_files  # noqa: E402
from kgxport.kgx.schema import PropertySchema  # noqa: E402
from kgxport.kgx.writers import write_records  # noqa: E402

_text = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="|"),
                min_size=1, max_size=30).filter(lambda s: s.strip() == s and s != "")
_tsv_safe_text = st.text(alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="|\t\n\r\x00",),
                         min_size=1, max_size=30,).filter(lambda s: s.strip() == s and s != "")


@hypothesis.settings(max_examples=60, deadline=None,
                     suppress_health_check=[hypothesis.HealthCheck.function_scoped_fixture])
@hypothesis.given(names=st.lists(_tsv_safe_text, min_size=1, max_size=5),
                  pubs=st.lists(_tsv_safe_text.filter(lambda s: "\t" not in s and "\n" not in s
                                             and "\r" not in s), max_size=4),
                  score=st.floats(allow_nan=False, allow_infinity=False, width=32),
                  flag=st.booleans(), fmt=st.sampled_from(["tsv", "jsonl"]))
def test_round_trip_any_values(tmp_path_factory, names, pubs, score, flag, fmt):
    d = tmp_path_factory.mktemp("rt")
    nodes = [{"id": f"N:{i}", "category": ["biolink:Gene"], "name": n} for i, n in enumerate(names)]
    edges = [{"id": "e", "subject": "N:0", "predicate": "biolink:related_to", "object": "N:0",
              "publications": pubs, "score": score, "negated": flag}]
    write_records(nodes, edges, d / f"n.{fmt}", d / f"e.{fmt}", fmt=fmt)
    schema = PropertySchema({"score": "float"})
    back = list(read_records(d / f"e.{fmt}", schema=schema))[0]
    assert back["publications"] == pubs
    assert back["negated"] is flag
    assert back["score"] == pytest.approx(score, rel=1e-6, abs=1e-30)
    got = [r["name"] for r in read_records(d / f"n.{fmt}")]
    expect = names if fmt == "jsonl" else [" ".join(n.replace("\t", " ").replace("\r", " ")
                                                   .replace("\n", " ").split(" ")) for n in names]
    assert got == expect


@hypothesis.settings(max_examples=30, deadline=None,
                     suppress_health_check=[hypothesis.HealthCheck.function_scoped_fixture])
@hypothesis.given(ids=st.lists(st.integers(0, 20), min_size=1, max_size=40),
                  shards=st.integers(1, 4))
def test_merge_is_idempotent_and_complete(tmp_path_factory, ids, shards):
    d = tmp_path_factory.mktemp("m")
    actual_shards = min(shards, len(ids))
    paths = []

    for s in range(actual_shards):
        part = [{"id": f"N:{i}"} for i in ids[s::actual_shards]]
        write_records(part, [], d / f"n{s}.tsv", d / f"e{s}.tsv")
        paths.append(d / f"n{s}.tsv")
    n = merge_files(paths, d / "all.tsv")
    assert n == len(set(ids))
    assert merge_files([d / "all.tsv", d / "all.tsv"], d / "again.tsv") == n
