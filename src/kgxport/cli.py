"""Command-line interface: ``kgxport build | validate | merge | load | profile | audit``.

Examples::

    # Build + validate a graph from node/edge files (any supported format)
    kgxport build --nodes raw_nodes.tsv --edges raw_edges.tsv --out-dir kg/ --validate

    # Validate an existing KGX graph against a pinned Biolink release
    kgxport validate --nodes kg/nodes.tsv --edges kg/edges.tsv --out-dir kg_checked/ \\
        --biolink-version 4.2.6

    # ... or against a custom graph data model (structure + overlay)
    kgxport validate --nodes kg/nodes.tsv --edges kg/edges.tsv --out-dir kg_checked/ \\
        --data-model model.cypher model_overlay.yaml

    # Load into a running Memgraph (online) or prepare a Neo4j offline import
    kgxport load kg/ --backend memgraph --mode online --uri bolt://localhost:7687
    kgxport load kg/ --backend neo4j --mode script --out-dir kg/neo4j

    # Inspect / pre-fetch the Biolink profile, or compile a data model
    kgxport profile --biolink-version master
    kgxport profile --data-model model.yaml --save model-profile.json.gz
"""

from __future__ import annotations

import argparse
import json
import shlex
import logging
import sys
from typing import List, Optional

from .biolink import BiolinkProfile, BiolinkValidator, load_profile, profile_summary
from .datamodel import DataModelError, available_formats, load_data_model, read_data_models
from .kgx.graph import KgxGraph, build_kgx
from .kgx.merge import merge_shards
from .loaders import BACKENDS, MODES, load


def _add_model_args(ap: argparse.ArgumentParser) -> None:
    """Add the options choosing what to validate against: Biolink or a custom data model.

    Args:
        ap: The (sub)parser.
    """
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--biolink-version", default=None,
                       help="Biolink reference: master (default via KGXPORT_BIOLINK_VERSION), "
                            "a release tag like 4.2.6, 'bundled', or a path to a "
                            "YAML/profile.")
    group.add_argument("--data-model", nargs="+", default=None, metavar="PATH",
                       help="Validate against a custom graph data model instead of Biolink: "
                            "YAML/JSON, node-link or Cytoscape JSON, GraphML/GML, Cypher, or a "
                            "compiled OttoKG ontology directory. Several files are layered "
                            "(later ones overlay earlier ones).")
    ap.add_argument("--data-model-format", default=None, choices=available_formats(),
                    help="Force the data-model reader (normally detected per file).")


def _add_validation_args(ap: argparse.ArgumentParser) -> None:
    """Add the shared validation options.

    Args:
        ap: The (sub)parser.
    """
    _add_model_args(ap)
    ap.add_argument("--policy", choices=["annotate", "drop", "raise"], default="annotate",
                    help="annotate (default, soft), drop invalid edges, or raise.")
    ap.add_argument("--repair-reversed", action="store_true",
                    help="Swap subject/object when only the reverse satisfies domain/range.")


def _profile(args: argparse.Namespace, refresh: bool = False) -> BiolinkProfile:
    """Resolve the profile the options select: a data model, or a Biolink version.

    Args:
        args: Parsed arguments.
        refresh: Re-download a Biolink profile even if cached.

    Returns:
        The profile.
    """
    if getattr(args, "data_model", None):
        return load_data_model(args.data_model, args.data_model_format)
    return load_profile(args.biolink_version, refresh=refresh)


def _validator(args: argparse.Namespace) -> BiolinkValidator:
    """Build a validator from parsed CLI options.

    Args:
        args: Parsed arguments.

    Returns:
        The validator.
    """
    return BiolinkValidator(_profile(args), policy=args.policy,
                            repair_reversed=args.repair_reversed)


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser.

    Returns:
        The parser.
    """
    ap = argparse.ArgumentParser(prog="kgxport", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true", help="Log progress.")
    sub = ap.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="Build a KGX graph from node/edge files.")
    b.add_argument("--nodes", required=True)
    b.add_argument("--edges", required=True)
    b.add_argument("--out-dir", required=True)
    b.add_argument("--fmt", choices=["tsv", "jsonl"], default="tsv")
    b.add_argument("--gzip", action="store_true", help="Compress the outputs.")
    b.add_argument("--validate", action="store_true",
                   help="Annotate with Biolink (or --data-model) validation.")
    _add_validation_args(b)

    v = sub.add_parser("validate", help="Annotate an existing KGX graph (soft validation).")
    v.add_argument("--nodes", required=True)
    v.add_argument("--edges", required=True)
    v.add_argument("--out-dir", required=True)
    v.add_argument("--fmt", choices=["tsv", "jsonl"], default="tsv")
    v.add_argument("--index", choices=["memory", "sqlite"], default="memory",
                   help="Node index (sqlite for very large node sets).")
    _add_validation_args(v)

    m = sub.add_parser("merge", help="Merge per-worker KGX shards.")
    m.add_argument("--nodes", nargs="+", required=True, help="Node shard files.")
    m.add_argument("--edges", nargs="+", required=True, help="Edge shard files.")
    m.add_argument("--out-nodes", required=True)
    m.add_argument("--out-edges", required=True)
    m.add_argument("--dedup", choices=["memory", "external", "none"], default="memory")

    lo = sub.add_parser("load", help="Load a KGX graph into a graph database.")
    lo.add_argument("graph", help="Directory with nodes.*/edges.* (or the nodes file).")
    lo.add_argument("--edges", help="Edges file (when 'graph' is a nodes file).")
    lo.add_argument("--backend", choices=BACKENDS, required=True)
    lo.add_argument("--mode", choices=MODES, default="online")
    lo.add_argument("--uri", help="Bolt URI (neo4j/memgraph).")
    lo.add_argument("--user", default=None)
    lo.add_argument("--password", default=None)
    lo.add_argument("--database", default=None, help="Neo4j database name.")
    lo.add_argument("--url", default="redis://localhost:6379", help="FalkorDB server URL.")
    lo.add_argument("--graph-name", default="kgxport", help="FalkorDB graph key.")
    lo.add_argument("--out-dir", help="Directory for bulk/script files.")
    lo.add_argument("--server-dir", help="Memgraph: the out-dir as seen by the server.")
    lo.add_argument("--run", action="store_true",
                    help="Bulk mode: execute the import tool (neo4j-admin, falkordb-bulk-insert). "
                         "Without it, bulk mode only writes the files (Memgraph always runs).")
    lo.add_argument("--batch-size", type=int, default=10_000)
    lo.add_argument("--workers", type=int, default=1)
    lo.add_argument("--write", choices=["merge", "create"], default=None)
    lo.add_argument("--keep-biolink-prefix", action="store_true",
                    help="Use biolink:treats instead of treats as the relationship type.")
    lo.add_argument("--only-valid", action="store_true",
                    help="Skip edges annotated data_model_valid=false.")
    lo.add_argument("--base-label", default="NamedThing")

    p = sub.add_parser("profile", help="Resolve, cache and summarize a Biolink profile, or "
                                       "compile and summarize a data model.")
    _add_model_args(p)
    p.add_argument("--refresh", action="store_true", help="Re-download even if cached.")
    p.add_argument("--save", help="Also write the compiled profile to this path.")
    p.add_argument("--lint", action="store_true",
                   help="With --data-model: also print warnings about gaps in the model.")

    a = sub.add_parser("audit", help="Full conformance report with the kgx toolkit.")
    a.add_argument("--nodes", required=True)
    a.add_argument("--edges", required=True)
    a.add_argument("--fmt", default="tsv")
    a.add_argument("--biolink-version", default=None)
    a.add_argument("--report", default=None)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    """Run the CLI.

    Args:
        argv: Arguments (default ``sys.argv[1:]``).

    Returns:
        Process exit code.
    """
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        return _run(args)
    except DataModelError as exc:
        print(f"kgxport: {exc}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    """Execute a parsed command.

    Args:
        args: Parsed arguments.

    Returns:
        Process exit code.
    """
    if args.command in ("build", "validate"):
        validate = args.command == "validate" or args.validate
        kwargs = {"index": args.index} if args.command == "validate" else {
            "compress": args.gzip}
        graph = build_kgx(args.nodes, args.edges, args.out_dir, fmt=args.fmt,
                          validator=_validator(args) if validate else None, **kwargs)
        print(json.dumps(graph.metadata, indent=2, default=str))
        return 0
    if args.command == "merge":
        dedup = {"memory": True, "external": "external", "none": False}[args.dedup]
        counts = merge_shards(args.nodes, args.edges, args.out_nodes, args.out_edges,
                              dedup_nodes=dedup, dedup_edges=dedup)
        print(json.dumps(counts))
        return 0
    if args.command == "load":
        graph = KgxGraph.open(args.graph, args.edges)
        opts = {}
        if args.backend in ("neo4j", "memgraph"):
            if args.uri:
                opts["uri"] = args.uri
            if args.user is not None or args.password is not None:
                opts["auth"] = (args.user or "", args.password or "")
        if args.backend == "neo4j":
            opts["database"] = args.database
            if args.mode == "bulk":
                opts["run"] = args.run
        if args.backend == "falkordb":
            opts.update(url=args.url, graph_name=args.graph_name)
            if args.mode == "bulk":
                opts["run"] = args.run
        if args.backend == "memgraph" and args.server_dir:
            opts["server_dir"] = args.server_dir
        if args.mode in ("bulk", "script"):
            opts["out_dir"] = args.out_dir or "kgxport_import"
        if args.mode == "online":
            opts["batch_size"] = args.batch_size
            if args.write:
                opts["write"] = args.write
        if args.backend == "memgraph" or args.mode == "online":
            opts["workers"] = args.workers
        report = load(graph, args.backend, args.mode, base_label=args.base_label,
                      strip_prefix=not args.keep_biolink_prefix, only_valid=args.only_valid,
                      **opts)
        print(report.summary(), file=sys.stderr)
        for cmd in report.commands:
            print(shlex.join(cmd))
        if report.mode == "script":
            for stmt in report.cypher:
                print(stmt.rstrip(";") + ";")
        return int(report.returncode or 0)
    if args.command == "profile":
        prof = _profile(args, refresh=args.refresh)
        if args.save:
            prof.save(args.save)
        summary = profile_summary(prof)
        if args.lint and args.data_model:
            summary["warnings"] = read_data_models(args.data_model,
                                                   args.data_model_format).lint()
        print(json.dumps(summary, indent=2))
        return 0
    if args.command == "audit":  # pragma: no cover - needs the kgx extra
        from .biolink.audit import audit_with_kgx

        report = audit_with_kgx(args.nodes, args.edges, args.fmt, args.biolink_version,
                                args.report)
        print(json.dumps({k: len(v) for k, v in report.items()}, indent=2))
        return 0
    return 2  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
