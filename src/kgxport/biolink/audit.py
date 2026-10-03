"""Optional full-conformance audit with the official ``kgx`` Validator.

kgxport's own :class:`~kgxport.biolink.BiolinkValidator` is the *annotating* engine (fast,
per-record verdicts). The ``kgx`` toolkit's Validator reports aggregated errors for a whole
graph and is useful as a release-time conformance certificate. It is a heavy dependency, so
it is optional (``pip install 'kgxport[kgx]'``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional


def audit_with_kgx(nodes_path: str, edges_path: str, fmt: str = "tsv",
                   biolink_version: Optional[str] = None,
                   report_path: Optional[str] = None) -> Dict[str, Any]:  # pragma: no cover
    """Run the ``kgx`` Validator over a KGX file pair (streaming) and write its report.

    Args:
        nodes_path: KGX nodes file.
        edges_path: KGX edges file.
        fmt: KGX input format understood by ``kgx`` (``tsv``, ``jsonl``...).
        biolink_version: Biolink version for ``kgx`` (e.g. ``"4.2.6"``); ``None`` uses kgx's
            default. Use the version recorded in the graph's ``graph_metadata.json`` so both
            validators agree.
        report_path: Where to write the JSON report (default: ``kgx_validation_report.json``
            next to the nodes file).

    Returns:
        The report as a dict (error type -> message -> affected identifiers).

    Raises:
        ImportError: If ``kgx`` is not installed.
    """
    try:
        from kgx.transformer import Transformer  # type: ignore
        from kgx.validator import Validator  # type: ignore
    except ImportError as exc:
        raise ImportError("the audit needs the kgx toolkit: pip install 'kgxport[kgx]'") from exc
    if biolink_version:
        Validator.set_biolink_model(biolink_version)
    validator = Validator()
    transformer = Transformer(stream=True)
    transformer.transform(input_args={"filename": [nodes_path, edges_path], "format": fmt},
                          output_args={"format": "null"}, inspector=validator)
    dest = Path(report_path or Path(nodes_path).parent / "kgx_validation_report.json")
    with open(dest, "w", encoding="utf-8") as fh:
        validator.write_report(fh)
    return json.loads(dest.read_text(encoding="utf-8") or "{}")
