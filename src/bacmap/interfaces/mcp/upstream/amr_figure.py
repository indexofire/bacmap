"""Host tool: a bacmap results run -> exported AMR table -> gaxis composite figure.

Thin adapter (ADR-03): locate the run, export the AMR calls that bacmap already computed,
then ask gaxis for a recipe render. No AMR tool is re-run and no analysis is duplicated.
"""

from __future__ import annotations

import asyncio
import csv
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gaxis.client import GaxisClient
from gaxis.models.recipe import RenderFigureRecipeRequest
from mcp.server.mcpserver import MCPServer

from bacmap.config import BACMAP_HOME
from bacmap.interfaces.mcp.profiles import ProfileSpec
from bacmap.interfaces.mcp.upstream.gaxis import _local_or_private
from bacmap.tools.spec import DataClass

RANK = {"D1": 1, "D2": 2, "D3": 3, "D4": 4}


def _export_run(run_id: str, out_dir: Path) -> Path:
    run_dir = Path(BACMAP_HOME) / "results" / "runs" / run_id
    if not run_dir.is_dir():
        raise FileNotFoundError(f"bacmap run not found: {run_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[tuple[str, str, str]] = []
    for sample_dir in sorted(run_dir.iterdir()):
        amr = sample_dir / "amr" / "amrfinderplus.tsv"
        if not amr.is_file():
            continue
        seen: set[str] = set()
        with amr.open(newline="", encoding="utf-8", errors="replace") as handle:
            for record in csv.DictReader(handle, delimiter="\t"):
                gene = (record.get("Element symbol") or "").strip()
                klass = (record.get("Class") or "").strip()
                if not gene or gene == "NA" or gene in seen:
                    continue
                seen.add(gene)
                rows.append((sample_dir.name, gene, klass or "unclassified"))
    if not rows:
        raise ValueError(f"no AMR calls in run {run_id}")
    path = out_dir / "amr_long.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["sample", "gene", "gene_class"])
        writer.writerows(rows)
    return path


async def _render(args: dict[str, Any]) -> str:
    token = os.environ.get("BACMAP_GAXIS_TOKEN", "") or os.environ.get("GAXIS_MCP_TOKEN", "")
    url = os.environ.get("BACMAP_GAXIS_URL", "")
    if not token or not url:
        return json.dumps({"error": "BACMAP_GAXIS_URL/TOKEN not configured"})
    run_id = str(args.get("run_id") or "")
    out_dir = Path(args.get("out_dir") or (Path(BACMAP_HOME) / "results" / "figures" / run_id))
    try:
        data_path = _export_run(run_id, out_dir / "export")
    except (OSError, ValueError) as exc:
        return json.dumps({"error": str(exc)})
    tree_edges = args.get("tree_edges_path")
    inputs = {"tree_edges": str(tree_edges)} if tree_edges else {}
    try:
        async with GaxisClient(url, token=token, timeout_s=900) as client:
            result = await client.render_figure_recipe(
                RenderFigureRecipeRequest(
                    recipe_id="amr-tree-summary" if tree_edges else "amr-summary",
                    data_path=str(data_path),
                    out_dir=str(out_dir / "figure"),
                    run_analysis=True,
                    inputs=inputs,
                    analysis_params={
                        "min_prevalence": float(args.get("min_prevalence", 0.3)),
                        "min_support": int(args.get("min_support", 2)),
                    },
                )
            )
    except Exception as exc:
        return json.dumps({"error": f"gaxis upstream failed: {exc}"})
    return json.dumps(
        {
            "figure_id": result.figure_id,
            "kind": result.kind,
            "analysis_run_id": result.analysis_run_id,
            "outputs": [output.path for output in result.outputs],
            "panels": result.panels,
            "lint_ok": result.lint.ok,
            "out_dir": str(out_dir),
        }
    )


def register(server: MCPServer, profile: ProfileSpec) -> list[str]:
    """Register ``bacmap_chart_amr_summary`` when the profile allows D3 data."""
    if RANK[profile.max_data_class.name] < RANK[DataClass.D3.name]:
        return []
    url = os.environ.get("BACMAP_GAXIS_URL", "")
    if not url:
        return []
    if not _local_or_private(urlparse(url).hostname or ""):
        return []

    @server.tool(
        name="bacmap_chart_amr_summary",
        description=(
            "[gaxis/D3] Export AMR calls from a bacmap results run and render the gaxis "
            "AMR summary (network + prevalence, or + tree when tree_edges_path is given)."
        ),
    )
    def bacmap_chart_amr_summary(
        run_id: str,
        min_prevalence: float = 0.3,
        min_support: int = 2,
        tree_edges_path: str | None = None,
        out_dir: str | None = None,
    ) -> str:
        return asyncio.run(
            _render(
                {
                    "run_id": run_id,
                    "min_prevalence": min_prevalence,
                    "min_support": min_support,
                    "tree_edges_path": tree_edges_path,
                    "out_dir": out_dir,
                }
            )
        )

    return ["bacmap_chart_amr_summary"]
