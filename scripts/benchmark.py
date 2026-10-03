#!/usr/bin/env python
"""Micro-benchmark: build + validate a synthetic graph and report throughput.

    python scripts/benchmark.py --edges 1000000 --biolink-version bundled

Use it to catch performance regressions in the writer and the validator (CI can compare the
reported edges/s against a stored baseline).
"""

from __future__ import annotations

import argparse
import random
import tempfile
import time

from kgxport import BiolinkValidator, build_kgx, load_profile

CATS = ["biolink:Drug", "biolink:Disease", "biolink:Gene", "biolink:Protein",
        "biolink:PhenotypicFeature", "biolink:SmallMolecule"]
PREDS = ["biolink:treats", "biolink:causes", "biolink:interacts_with",
         "biolink:gene_associated_with_condition", "biolink:affects", "biolink:related_to"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--nodes", type=int, default=50_000)
    ap.add_argument("--edges", type=int, default=500_000)
    ap.add_argument("--biolink-version", default="bundled")
    ap.add_argument("--fmt", default="tsv")
    args = ap.parse_args()
    rnd = random.Random(0)
    nodes = [{"id": f"X:{i}", "category": rnd.choice(CATS)} for i in range(args.nodes)]

    def edges():
        for _ in range(args.edges):
            yield {"subject": f"X:{rnd.randrange(args.nodes)}", "predicate": rnd.choice(PREDS),
                   "object": f"X:{rnd.randrange(args.nodes)}",
                   "knowledge_level": "knowledge_assertion", "agent_type": "text_mining_agent",
                   "primary_knowledge_source": "infores:bench",
                   "publications": [f"PMID:{rnd.randrange(10**7)}"]}

    validator = BiolinkValidator(load_profile(args.biolink_version))
    with tempfile.TemporaryDirectory() as d:
        t0 = time.perf_counter()
        g = build_kgx(nodes, edges(), d, fmt=args.fmt, validator=validator)
        dt = time.perf_counter() - t0
    print(f"{g.metadata['edges']:,} edges + {g.metadata['nodes']:,} nodes in {dt:.1f}s "
          f"-> {g.metadata['edges'] / dt:,.0f} edges/s (build+validate+write)")
    print(f"invalid edges: {g.metadata['validation']['edges_invalid']:,}; distinct verdicts "
          f"memoized: {len(validator._triples):,}")


if __name__ == "__main__":
    main()
