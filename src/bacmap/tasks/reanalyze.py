"""partial reanalyze（v1.10.39）：在既有 run 上补跑指定 stage。

不原地修改 base run：新 task 目录先 hardlink / copy 快照，只删除选中 stage 与
summary/report，再用 Snakemake 只重建这些目标。旧 run 保持不可变，成功后
``link_run_results`` 才把 `<sample>` 别名切到新 run。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from bacmap.core.pipeline.stages import StageSpec, get_stage
from bacmap.store import runs as runs_store
from bacmap.store.results_layout import expand_run_artifacts, run_results_dir


class ReanalyzeError(ValueError):
    """base run / 快照不满足补跑条件。"""


def _open_tasks_ro(home: Path) -> sqlite3.Connection:
    db = home / "tasks.sqlite"
    if not db.is_file():
        raise ReanalyzeError(
            "task state database (tasks.sqlite) is missing; cannot verify base run state"
        )
    from bacmap.store._sqlite import sqlite_ro_uri

    try:
        return sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=10.0)
    except sqlite3.Error as exc:
        raise ReanalyzeError(
            f"cannot open task state database (tasks.sqlite): {exc}"
        ) from exc


def _task_state_on(conn: sqlite3.Connection, task_id: str) -> str | None:
    try:
        row = conn.execute(
            "SELECT state FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
    except sqlite3.Error as exc:
        raise ReanalyzeError(
            f"cannot read task state for base run {task_id}: {exc}"
        ) from exc
    return str(row[0]) if row else None


def _task_state(home: Path, task_id: str) -> str | None:
    """读取任务行状态；库缺失/不可读抛 ReanalyzeError（不再当成“未知但可接受”）。

    返回 None 仅表示任务行不存在（无法证明成功 → 调用方按不满足 succeeded 跳过）。
    """
    with contextlib.closing(_open_tasks_ro(home)) as conn:
        return _task_state_on(conn, task_id)


def _iter_run_candidates(
    db: Path, wanted: set[str]
) -> list[dict[str, Any]]:
    """按最近优先分页遍历全部 run，返回包含全部样本的候选（不受 500 截断）。"""
    candidates: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = runs_store.list_runs(db, limit=500, offset=offset)
        if not page:
            break
        for row in page:
            if wanted.issubset(set(row["strain_ids"])):
                candidates.append(row)
        if len(page) < 500:
            break
        offset += len(page)
    return candidates


def resolve_base_run(home: Path, samples: list[str], base_run_id: str = "") -> dict[str, Any]:
    """解析 base run；省略 ID 时要求所有样本共享最近一次成功 run。"""
    db = home / "runs.sqlite"
    wanted = set(samples)
    if base_run_id:
        run = runs_store.read_run(base_run_id, db)
        if run is None:
            raise ReanalyzeError(f"base run not found: {base_run_id}")
        if not wanted.issubset(set(run.strain_ids)):
            raise ReanalyzeError("base run does not contain all requested samples")
        candidates = [run.model_dump(mode="json")]
    else:
        candidates = _iter_run_candidates(db, wanted)
    tasks_conn: sqlite3.Connection | None = None
    try:
        for row in candidates:
            task_id = str(row.get("task_id") or "")
            if not task_id:
                continue
            if tasks_conn is None:
                tasks_conn = _open_tasks_ro(home)
            if _task_state_on(tasks_conn, task_id) != "succeeded":
                continue
            directory = run_results_dir(home, task_id)
            if not directory.is_dir():
                continue
            if all((directory / sample).is_dir() for sample in samples):
                return {
                    "run_id": str(row["run_id"]),
                    "task_id": task_id,
                    "run_dir": directory,
                }
    finally:
        if tasks_conn is not None:
            tasks_conn.close()
    raise ReanalyzeError(
        "no successful base run contains all requested samples; pass --base-run explicitly"
    )


def _link_or_copy(source: Path, target: Path) -> None:
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def _snapshot_tree(source: Path, target: Path) -> None:
    for root, dirs, files in os.walk(source):
        current = Path(root)
        relative = current.relative_to(source)
        if relative.parts and relative.parts[0] == ".snakemake":
            dirs[:] = []
            continue
        destination = target / relative
        destination.mkdir(parents=True, exist_ok=True)
        for name in files:
            src = current / name
            dst = destination / name
            if dst.exists():
                continue
            if src.is_symlink():
                dst.symlink_to(os.readlink(src))
            else:
                _link_or_copy(src, dst)


def snapshot_run(base_run_dir: Path, target: Path) -> None:
    """hardlink 快照；跨文件系统回退 copy。目标必须是空/新建目录。"""
    if target.exists() and any(target.iterdir()):
        raise ReanalyzeError(f"target run directory is not empty: {target}")
    target.mkdir(parents=True, exist_ok=True)
    _snapshot_tree(base_run_dir, target)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def _annotation_preserved(target: Path, sample: str) -> bool:
    """判断快照后该样本是否保有未选中的真实注释产物（不是 disabled 占位）。"""
    path = target / sample / "annotation" / "annotation.json"
    if not path.is_file():
        return False
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if isinstance(loaded, dict) and str(loaded.get("status") or "") == "disabled":
        return False
    return bool(loaded)


_REANALYZE_MARKER = ".bacmap_reanalyze_prepared.json"
_RUN_METADATA_DROP = (
    ".database_preflight.json",
    ".bacmap_request.json",
    ".bacmap_samples.tsv",
    _REANALYZE_MARKER,
)
_RUN_METADATA_COPY = (
    ".bacmap_pipeline.json",
    "tool_selection.yaml",
)


def _is_red_sample_in_run(run_dir: Path, sample: str) -> bool:
    from bacmap.core.analysis.genome_qc import (
        evaluate_genome_qc,
        is_red_genome_summary,
    )

    summary_path = run_dir / sample / "report" / f"{sample}_summary.json"
    if summary_path.is_file() and not summary_path.is_symlink():
        try:
            loaded = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            if is_red_genome_summary(loaded):
                return True
            steps = loaded.get("steps")
            steps_map = steps if isinstance(steps, dict) else {}
            for cand in (loaded.get("genome_qc"), steps_map.get("genome_qc")):
                if (
                    isinstance(cand, dict)
                    and str(cand.get("status") or "").strip().lower() == "red"
                ):
                    return True

    checkm2_path = run_dir / sample / "qc" / "checkm2.json"
    if checkm2_path.is_file() and not checkm2_path.is_symlink():
        try:
            cm2 = json.loads(checkm2_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cm2 = None
        if isinstance(cm2, dict) and evaluate_genome_qc(cm2).status == "red":
            return True
    return False


def _assert_base_run_not_red_qc(
    base_run_dir: Path, samples: list[str], base_run_id: str
) -> None:
    red = sorted(
        sample for sample in samples if _is_red_sample_in_run(base_run_dir, sample)
    )
    if red:
        raise ReanalyzeError(
            f"cannot reanalyze sample(s) that failed CheckM2 red QC in base run "
            f"{base_run_id}: {', '.join(red)}"
        )


def _decouple_file(path: Path) -> None:
    """Break any hardlink by replacing ``path`` with an independent copy."""
    if not path.is_file() or path.is_symlink():
        return
    data = path.read_bytes()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.copy.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def prepare_reanalysis(
    home: Path,
    samples: list[str],
    steps: list[str],
    task_id: str,
    base_run_id: str = "",
    *,
    resumed: bool = False,
) -> dict[str, Any]:
    """快照 base run 并删除选中阶段/summary/report；返回 base 与新目录。

    冷产物压缩兼容：base run 的 ``annotation.json.gz`` / ``bakta/*.gz`` 等
    在新 run 目录内解压为独立明文副本（不会写穿 base 的硬链接），避免
    partial reanalyze 仅补跑 mlst/amr 时 Snakemake 把未选中的 annotation
    判定为缺失并用 disabled 占位覆盖 summary。

    恢复模式（``resumed=True``）：若目标目录已由本任务成功准备完毕（存在
    ``.bacmap_reanalyze_prepared.json`` 且样本/阶段一致），直接复用目录让
    Snakemake 断点续跑；若快照中途崩溃无标记，则清空残目录重新快照。
    """
    stages: list[StageSpec] = [get_stage(step) for step in steps]
    stage_names = [stage.name for stage in stages]
    target = run_results_dir(home, task_id)
    marker = target / _REANALYZE_MARKER
    if resumed and target.exists() and any(target.iterdir()):
        if marker.is_file():
            try:
                saved = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = {}
            saved_base_run_id = (
                str(saved.get("base_run_id") or "") if isinstance(saved, dict) else ""
            )
            if (
                isinstance(saved, dict)
                and saved.get("samples") == list(samples)
                and saved.get("stages") == stage_names
                and (not base_run_id or saved_base_run_id == base_run_id)
                and saved_base_run_id
            ):
                base = resolve_base_run(home, samples, saved_base_run_id)
                _assert_base_run_not_red_qc(base["run_dir"], samples, base["run_id"])
                return {
                    "base": base,
                    "run_dir": target,
                    "stages": stage_names,
                    "expanded_cold_artifacts": int(saved.get("expanded_cold_artifacts", 0)),
                    "annotation_preserved": bool(saved.get("annotation_preserved", False)),
                }
        shutil.rmtree(target)

    base = resolve_base_run(home, samples, base_run_id)
    _assert_base_run_not_red_qc(base["run_dir"], samples, base["run_id"])
    snapshot_run(base["run_dir"], target)
    # 预检/请求/样本表等运行级元数据属于 base run，绝不能通过硬链接带给新任务。
    for meta_name in _RUN_METADATA_DROP:
        _remove(target / meta_name)
    for copy_name in _RUN_METADATA_COPY:
        _decouple_file(target / copy_name)
    for sample in samples:
        for stage in stages:
            for relative in stage.removals_for(sample, str(target)):
                _remove(Path(relative))
        # summary/report 必须重算；其余硬链接保持原样。
        _remove(target / sample / "report" / f"{sample}_summary.json")
        _remove(target / sample / "report" / f"{sample}_summary.prelim.json")
        _remove(target / sample / "report" / f"{sample}_report.html")
    expanded = 0
    annotation_preserved = "annotation" in stage_names
    if "annotation" not in stage_names:
        # 需要保留未选阶段产物：把所有冷产物在 target 内解压成独立明文副本。
        # base run 的 .gz 仍保留（unlink 的只是 target 中的硬链接条目）。
        expanded = expand_run_artifacts(target, samples)
        annotation_preserved = any(
            _annotation_preserved(target, sample) for sample in samples
        )
    marker_tmp = target / f"{_REANALYZE_MARKER}.{os.getpid()}.tmp"
    marker_tmp.write_text(
        json.dumps(
            {
                "base_run_id": base["run_id"],
                "base_task_id": base["task_id"],
                "samples": list(samples),
                "stages": stage_names,
                "expanded_cold_artifacts": expanded,
                "annotation_preserved": annotation_preserved,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    os.replace(marker_tmp, marker)
    return {
        "base": base,
        "run_dir": target,
        "stages": stage_names,
        "expanded_cold_artifacts": expanded,
        "annotation_preserved": annotation_preserved,
    }


def reanalysis_targets(run_dir: Path, samples: list[str], steps: list[str]) -> list[str]:
    stages = [get_stage(step) for step in steps]
    targets: list[str] = []
    for sample in samples:
        for stage in stages:
            targets.extend(stage.targets_for(sample, str(run_dir)))
        targets.append(str(run_dir / sample / "report" / f"{sample}_summary.json"))
    return targets
