"""Host tool: a bacmap results run -> exported AMR table -> gaxis composite figure.

Thin adapter (ADR-03): locate the run, export the AMR calls that bacmap already computed,
then ask gaxis for a recipe render. No AMR tool is re-run and no analysis is duplicated.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import math
import os
import re
import shutil
import socket
import subprocess
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gaxis.client import GaxisClient
from gaxis.models.recipe import RenderFigureRecipeRequest

from bacmap.config import BACMAP_HOME

logger = logging.getLogger(__name__)

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _is_local_or_private_url(url: str) -> bool:
    """ADR-16: D2/D3 AMR figure rendering may only target loopback/private gaxis endpoints."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except OSError:
        return False
    addresses = {str(info[4][0]).split("%", 1)[0] for info in infos}
    if not addresses:
        return False
    for raw in addresses:
        try:
            ip = ip_address(raw)
        except ValueError:
            return False
        if ip.is_unspecified or not (ip.is_loopback or ip.is_private or ip.is_link_local):
            return False
    return True


def _confined_in_run(run_dir: Path, path: Path) -> Path | None:
    """Return resolved regular file iff it stays inside ``run_dir`` (no symlink escapes)."""
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(run_dir) or not resolved.is_file():
        return None
    return resolved


def _resolve_run_dir(home: Path, run_id: str) -> Path:
    """Resolve a run directory strictly under ``<home>/results/runs``."""
    if not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid run_id: {run_id!r}")
    runs_root = (home / "results" / "runs").resolve()
    run_dir = (runs_root / run_id).resolve()
    if run_dir.parent != runs_root or not run_dir.is_dir():
        raise FileNotFoundError(f"bacmap run not found: {run_id}")
    return run_dir


def _resolve_out_dir(home: Path, raw: Any, *, run_id: str) -> Path:
    """Confine outputs to ``<home>/results/figures`` (never runs/config/data)."""
    figures_root = (home / "results" / "figures").resolve()
    if raw is None or not str(raw).strip():
        if not RUN_ID_RE.fullmatch(run_id):
            raise ValueError(f"invalid run_id: {run_id!r}")
        candidate = figures_root / run_id
    else:
        candidate = Path(str(raw)).expanduser()
        if not candidate.is_absolute():
            raise ValueError(
                "out_dir must be an absolute path inside BACMAP_HOME/results/figures"
            )
    resolved = candidate.resolve()
    if not resolved.is_relative_to(figures_root):
        raise ValueError(
            "out_dir must be a subdirectory inside BACMAP_HOME/results/figures"
        )
    if resolved == figures_root:
        if not RUN_ID_RE.fullmatch(run_id):
            raise ValueError(f"invalid run_id: {run_id!r}")
        resolved = (figures_root / run_id).resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError("out_dir must be a directory")
    return resolved


def _resolve_input_file(home: Path, raw: str, *, label: str) -> Path:
    """Confine read-only tree inputs to uploads/results CSV files."""
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    resolved = candidate.resolve()
    allowed_roots = ((home / "uploads").resolve(), (home / "results").resolve())
    if not any(
        resolved.is_relative_to(root) and resolved != root for root in allowed_roots
    ):
        raise ValueError(f"{label} must be inside BACMAP_HOME/uploads or BACMAP_HOME/results")
    if resolved.suffix.lower() != ".csv":
        raise ValueError(f"{label} must be a .csv file")
    if not resolved.is_file():
        raise FileNotFoundError(f"{label} not found: {raw}")
    return resolved


class _OutDirTracker:
    """Best-effort rollback of files created inside the figure output root."""

    _SUBDIRS = ("export", "tree", "figure")

    def __init__(self, out_dir: Path, *, stop_at: Path) -> None:
        self.out_dir = out_dir
        self.stop_at = stop_at
        self.existed = out_dir.exists()
        self._preexisting_children = {
            name: (out_dir / name).exists() for name in self._SUBDIRS
        }
        self._created_parents: list[Path] = []

    def prepare(self) -> None:
        if self.existed:
            return
        missing: list[Path] = []
        parent = self.out_dir.parent
        while parent != self.stop_at and not parent.exists():
            missing.append(parent)
            if parent.parent == parent:
                break
            parent = parent.parent
        self._created_parents = missing
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def cleanup(self) -> None:
        if not self.existed and self.out_dir != self.stop_at:
            shutil.rmtree(self.out_dir, ignore_errors=True)
            for parent in self._created_parents:
                try:
                    parent.rmdir()
                except OSError:
                    break
            return
        for name, existed in self._preexisting_children.items():
            if existed:
                continue
            path = self.out_dir / name
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            elif path.exists():
                path.unlink(missing_ok=True)


def _find_tree(run_dir: Path) -> Path | None:
    root = run_dir.resolve()
    for pattern in ("cgmlst/*/core.treefile", "cgmlst/*/*.treefile", "**/*.treefile", "**/*.nwk"):
        for match in sorted(root.glob(pattern)):
            confined = _confined_in_run(root, match)
            if confined is not None:
                return confined
    return None


def _export_metadata(run_dir: Path, out_dir: Path) -> Path | None:
    import json

    root = run_dir.resolve()
    rows = [["sample", "species", "serotype", "st"]]
    for summary in sorted(root.glob("*/report/*_summary.json")):
        confined = _confined_in_run(root, summary)
        if confined is None:
            continue
        try:
            payload = json.loads(confined.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        steps = payload.get("steps", {}) if isinstance(payload, dict) else {}
        species = steps.get("species", {})
        if isinstance(species, dict):
            raw_verdict = species.get("verdict")
            if isinstance(raw_verdict, dict):
                raw_verdict = raw_verdict.get("species")
            species_name = raw_verdict or species.get("species", "")
        else:
            species_name = str(species)
        serotype = steps.get("serotype", {})
        sero = serotype.get("value", "") if isinstance(serotype, dict) else ""
        mlst = steps.get("mlst", {})
        st = mlst.get("st", "") if isinstance(mlst, dict) else ""
        rows.append([summary.parts[-3], str(species_name), str(sero), str(st)])
    if len(rows) == 1:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "metadata.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows(rows)
    return path


TREE_RECIPES = {
    "source": "amr-tree-source-summary",
    "st": "amr-tree-st-summary",
    "species": "amr-tree-metadata-summary",
    "none": "amr-sample-tree-summary",
}


def _select_tree_recipe(metadata: Path | None, requested: str = "auto") -> str:
    """Honour an explicit annotation column, else pick the richest varied one."""
    requested = (requested or "auto").strip().lower()
    if requested == "auto":
        return _choose_tree_recipe(metadata) if metadata else "amr-sample-tree-summary"
    if requested not in TREE_RECIPES:
        raise ValueError(f"tree_annotation must be auto|source|st|species|none, got {requested!r}")
    if requested == "none":
        return TREE_RECIPES[requested]
    if metadata is None:
        raise ValueError(f"run has no summary metadata for tree_annotation={requested!r}")
    with metadata.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    if requested not in (rows[0] if rows else {}):
        raise ValueError(f"metadata has no {requested!r} column")
    if not any((row.get(requested) or "").strip() for row in rows):
        raise ValueError(f"metadata has no values for tree_annotation={requested!r}")
    return TREE_RECIPES[requested]


def _choose_tree_recipe(metadata: Path) -> str:
    """Pick the richest annotation the run actually has: source > ST > species."""
    with metadata.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    for column, recipe in (
        ("source", "amr-tree-source-summary"),
        ("st", "amr-tree-st-summary"),
    ):
        values = {
            value.strip()
            for row in rows
            if (value := (row.get(column) or "").strip())
            and value.upper() not in {"NA", "N/A", "-", "UNKNOWN"}
        }
        if len(values) > 1:
            return recipe
    return "amr-tree-metadata-summary"


def _convert_tree(tree: Path, out_dir: Path, metadata: Path | None = None) -> Path:
    binary = shutil.which("gaxis")
    if not binary:
        raise RuntimeError("gaxis CLI not found for newick conversion")
    command = [
        binary,
        "analysis",
        "run",
        "newick-to-table",
        "--input",
        str(tree),
        "--out",
        str(out_dir),
    ]
    if metadata is not None:
        command += ["--metadata", str(metadata)]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"gaxis newick-to-table timed out after {exc.timeout}s") from exc
    except OSError as exc:
        raise RuntimeError(f"gaxis CLI failed: {exc}") from exc
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout)[-300:])
    matches = sorted(out_dir.glob("*/tree_edges.csv"))
    if not matches:
        raise RuntimeError("newick-to-table produced no tree_edges.csv")
    return matches[-1]


def _export_run(run_id: str, out_dir: Path, *, home: Path | None = None) -> Path:
    root = Path(home).resolve() if home is not None else Path(BACMAP_HOME).resolve()
    run_dir = _resolve_run_dir(root, run_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[tuple[str, str, str]] = []
    for sample_dir in sorted(run_dir.iterdir()):
        try:
            resolved_sample = sample_dir.resolve(strict=True)
        except OSError:
            continue
        if not resolved_sample.is_relative_to(run_dir) or not resolved_sample.is_dir():
            continue
        amr = _confined_in_run(run_dir, sample_dir / "amr" / "amrfinderplus.tsv")
        if amr is None:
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


def _parse_render_params(args: dict[str, Any]) -> tuple[float, int]:
    raw_prev = args.get("min_prevalence", 0.3)
    raw_supp = args.get("min_support", 2)
    if isinstance(raw_prev, bool):
        raise ValueError("min_prevalence must be a finite number in [0, 1]")
    try:
        min_prevalence = float(raw_prev)
    except (TypeError, ValueError) as exc:
        raise ValueError("min_prevalence must be a finite number in [0, 1]") from exc
    if not math.isfinite(min_prevalence) or not (0.0 <= min_prevalence <= 1.0):
        raise ValueError("min_prevalence must be a finite number in [0, 1]")
    if isinstance(raw_supp, bool):
        raise ValueError("min_support must be an integer >= 1")
    if isinstance(raw_supp, float) and (not math.isfinite(raw_supp) or not raw_supp.is_integer()):
        raise ValueError("min_support must be an integer >= 1")
    try:
        min_support = int(raw_supp)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("min_support must be an integer >= 1") from exc
    if min_support < 1:
        raise ValueError("min_support must be an integer >= 1")
    return min_prevalence, min_support


async def _render(args: dict[str, Any], home: Path | None = None) -> str:  # noqa: C901
    token = os.environ.get("BACMAP_GAXIS_TOKEN", "") or os.environ.get("GAXIS_MCP_TOKEN", "")
    url = (os.environ.get("BACMAP_GAXIS_URL") or "").strip()
    if not token or not url:
        return json.dumps({"error": "BACMAP_GAXIS_URL/TOKEN not configured"})
    if not await asyncio.to_thread(_is_local_or_private_url, url):
        return json.dumps(
            {
                "error": (
                    "ADR-16: BACMAP_GAXIS_URL must be a loopback or private endpoint "
                    "for AMR figure rendering"
                )
            }
        )
    run_id = str(args.get("run_id") or "")
    root = Path(home).resolve() if home is not None else Path(BACMAP_HOME).resolve()
    tracker: _OutDirTracker | None = None
    completed = False

    def _prepare() -> tuple[Path, Path, str | None, _OutDirTracker, Path, float, int]:
        min_prev, min_supp = _parse_render_params(args)
        r_dir = _resolve_run_dir(root, run_id)
        o_dir = _resolve_out_dir(root, args.get("out_dir"), run_id=run_id)
        raw_tree = args.get("tree_edges_path")
        t_edges: str | None = None
        if raw_tree is not None:
            t_edges = str(_resolve_input_file(root, str(raw_tree), label="tree_edges_path"))
        out_tracker = _OutDirTracker(o_dir, stop_at=root)
        out_tracker.prepare()
        try:
            exported = _export_run(run_id, o_dir / "export", home=root)
        except Exception:
            out_tracker.cleanup()
            raise
        return r_dir, o_dir, t_edges, out_tracker, exported, min_prev, min_supp

    try:
        (
            run_dir,
            out_dir,
            tree_edges,
            tracker,
            data_path,
            min_prevalence,
            min_support,
        ) = await asyncio.to_thread(_prepare)
    except (OSError, ValueError) as exc:
        if tracker is not None:
            await asyncio.to_thread(tracker.cleanup)
        return json.dumps({"error": str(exc)})
    except subprocess.TimeoutExpired as exc:
        if tracker is not None:
            await asyncio.to_thread(tracker.cleanup)
        return json.dumps({"error": f"AMR figure timed out after {exc.timeout}s"})
    except Exception as exc:
        if tracker is not None:
            await asyncio.to_thread(tracker.cleanup)
        logger.exception("AMR figure preparation failed")
        return json.dumps({"error": f"AMR figure render failed: {exc}"})
    try:
        recipe_id = "amr-tree-summary" if tree_edges else "amr-summary"
        inputs = {"tree_edges": str(tree_edges)} if tree_edges else {}
        if tree_edges is None:
            tree = await asyncio.to_thread(_find_tree, run_dir)
            if tree is not None:
                metadata = await asyncio.to_thread(_export_metadata, run_dir, out_dir / "tree")
                try:
                    converted = await asyncio.to_thread(
                        _convert_tree, tree, out_dir / "tree", metadata
                    )
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                    return json.dumps({"error": f"tree conversion failed: {exc}"})
                inputs["tree_edges"] = str(converted)
                annotation = str(args.get("tree_annotation") or "auto")
                try:
                    recipe_id = await asyncio.to_thread(
                        _select_tree_recipe, metadata, annotation
                    )
                except ValueError as exc:
                    return json.dumps({"error": str(exc)})
        try:
            async with GaxisClient(url, token=token, timeout_s=900) as client:
                result = await client.render_figure_recipe(
                    RenderFigureRecipeRequest(
                        recipe_id=recipe_id,
                        data_path=str(data_path),
                        out_dir=str(out_dir / "figure"),
                        run_analysis=True,
                        inputs=inputs,
                        analysis_params={
                            "min_prevalence": min_prevalence,
                            "min_support": min_support,
                        },
                    )
                )
        except Exception as exc:
            return json.dumps({"error": f"gaxis upstream failed: {exc}"})
        completed = True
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
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return json.dumps({"error": f"AMR figure render failed: {exc}"})
    except Exception as exc:
        logger.exception("AMR figure render failed")
        return json.dumps({"error": f"AMR figure render failed: {exc}"})
    finally:
        if not completed and tracker is not None:
            await asyncio.to_thread(tracker.cleanup)
