"""run 级结果目录（v1.8.1，P2 方案 A）。

物理布局：``results/runs/<task_id>/<sample>/...``（一次执行的全部产物，永不覆盖）。
兼容别名：``results/<sample>``、``results/snp``、``results/cgmlst`` 指向**最新一次运行**的
相对符号链接——读方（视图、工具、报告脚本、测试夹具）无需改路径即可透明获得"最新结果"，
而历史运行仍完整保留在 runs/<task_id>/ 下。

旧扁平目录用 ``migrate_flat_results`` 搬入 ``runs/legacy-<sample>/`` 后立即替换为符号链接
（不保留第二份数据）。
"""

from __future__ import annotations

import gzip
import json
import os
import secrets
import shutil
from collections.abc import Iterable
from pathlib import Path

RUNS_DIRNAME = "runs"
COHORT_DIRS = ("snp", "cgmlst")

# ---------------------------------------------------------------------------
# 冷产物压缩（v1.10.20）：run 结束后无人再读的大文件 → gzip；需要时展开。
# 实测单株 ~89MB 中 ~85MB 是 Bakta 导出（embl/gbff/gff3/ffn/fna/faa）、合并
# annotation.json 与 eggNOG 中间表——全部只被管线在运行期消费。Web/报告/GOM
# 热路径只读 summary.json、gspec/*.json、report.html、mlst/species/quast tsv。
# -----------------------------------------------------------------------------

#: 冷目录：整个子目录 gzip（文件级，保留目录结构）
_COLD_DIRS = ("annotation/bakta", "annotation/eggnog")
#: 冷文件（相对样本目录）
_COLD_FILES = ("annotation/annotation.json",)
#: quast 中保留明文的两个小表（人类可读 + 备用核对）
_QUAST_KEEP = {"report.tsv", "transposed_report.tsv"}


def _validate_segment(name: str, label: str) -> str:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ValueError(f"invalid {label}: {name!r}")
    return name


def _is_within_root(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except OSError:
        return False


def _has_symlink_component(path: Path, base: Path) -> bool:
    """Return True if any path segment from ``base`` (exclusive) to ``path`` is a symlink."""
    try:
        rel_parts = path.relative_to(base).parts
    except ValueError:
        return True
    cur = base
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _confined_regular_file(path: Path, base: Path, base_root: Path) -> bool:
    if _has_symlink_component(path, base):
        return False
    return path.is_file() and _is_within_root(path, base_root)


def _iter_confined_files(
    subdir: Path,
    run_root: Path,
    *,
    base: Path | None = None,
    suffix: str | None = None,
    exclude_names: set[str] | None = None,
) -> list[Path]:
    if base is not None and _has_symlink_component(subdir, base):
        return []
    if subdir.is_symlink() or not subdir.is_dir() or not _is_within_root(subdir, run_root):
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(subdir, followlinks=False):
        current = Path(dirpath)
        if current.is_symlink() or not _is_within_root(current, run_root):
            dirnames[:] = []
            continue
        dirnames[:] = [
            d
            for d in dirnames
            if not (current / d).is_symlink()
            and _is_within_root(current / d, run_root)
        ]
        for fname in filenames:
            if exclude_names and fname in exclude_names:
                continue
            if suffix is not None and not fname.endswith(suffix):
                continue
            p = current / fname
            if p.is_symlink() or not p.is_file() or not _is_within_root(p, run_root):
                continue
            found.append(p)
    return found


def _gzip_file(path: Path) -> int:
    """单文件 → path.gz（原文件删除）；返回释放字节数。已是 .gz 或缺失则 0。

    先写 .tmp 再 ``os.replace``——进程中断不留下半截 .gz（此前实测到
    压缩中崩溃后恢复任务读到损坏产物）。
    """
    if path.is_symlink() or path.suffix == ".gz" or not path.is_file():
        return 0
    gz = path.with_suffix(path.suffix + ".gz")
    if gz.is_symlink():
        return 0
    tmp = gz.with_name(f".{gz.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(path, "rb") as src, gzip.open(tmp, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        os.replace(tmp, gz)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    size = path.stat().st_size
    path.unlink()
    return size


def _gunzip_file(path: Path) -> bool:
    if path.is_symlink() or path.suffix != ".gz" or not path.is_file():
        return False
    out = path.with_suffix("")
    if out.is_symlink():
        return False
    tmp = out.with_name(f".{out.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with gzip.open(path, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.replace(tmp, out)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    path.unlink()
    return True


def compact_run_artifacts(run_dir: Path | str, samples: Iterable[str] | None = None) -> dict:
    """把 run 目录中的冷产物 gzip 压缩（幂等；返回 {files, bytes_saved, samples}）。

    热路径文件不动：summary/report/gspec/typing/species/amr/contigs 与
    quast 的 report.tsv / transposed_report.tsv。需要原始文件时用
    :func:`expand_run_artifacts` 展开或手工 ``gunzip``。
    """
    run_dir = Path(run_dir)
    if run_dir.is_symlink():
        raise ValueError(f"refusing to compact symlinked run directory: {run_dir}")
    run_root = run_dir.resolve()
    if samples is not None:
        names = [_validate_segment(s, "sample") for s in samples]
    else:
        names = [
            p.name
            for p in run_dir.iterdir()
            if p.is_dir() and not p.is_symlink()
        ]
    files = 0
    saved = 0
    for sample in names:
        base = run_dir / sample
        if base.is_symlink() or not base.is_dir() or not _is_within_root(base, run_root):
            continue
        base_root = base.resolve()
        cold: list[Path] = []
        for rel in _COLD_DIRS:
            cold.extend(_iter_confined_files(base / rel, base_root, base=base))
        for rel in _COLD_FILES:
            p = base / rel
            if _confined_regular_file(p, base, base_root):
                cold.append(p)
        cold.extend(
            _iter_confined_files(
                base / "assembly" / "quast",
                base_root,
                base=base,
                exclude_names=_QUAST_KEEP,
            )
        )
        for path in cold:
            freed = _gzip_file(path)
            if freed:
                files += 1
                saved += freed
    return {"files": files, "bytes_saved": saved, "samples": names}


def _confined_html_report(
    sample_dir: Path, sample: str, runs_root_resolved: Path
) -> Path | None:
    report_dir = sample_dir / "report"
    report = report_dir / f"{sample}_report.html"
    if (
        sample_dir.is_symlink()
        or report_dir.is_symlink()
        or report.is_symlink()
        or not report.is_file()
        or not _is_within_root(report, runs_root_resolved)
    ):
        return None
    return report


def _is_red_qc_run_dir(
    sample_dir: Path, sample: str, runs_root_resolved: Path
) -> bool:
    """True when ``sample_dir`` holds a confined CheckM2 red-QC blocked summary."""
    report_dir = sample_dir / "report"
    summary_file = report_dir / f"{sample}_summary.json"
    if (
        sample_dir.is_symlink()
        or report_dir.is_symlink()
        or summary_file.is_symlink()
        or not summary_file.is_file()
        or not _is_within_root(summary_file, runs_root_resolved)
    ):
        return False
    try:
        payload = json.loads(summary_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    from bacmap.core.analysis.genome_qc import is_red_genome_summary

    return is_red_genome_summary(payload)


def repair_flat_aliases(home: Path | str) -> dict:
    """v1.10.24 别名自愈：把指向"无最终报告 run"的样本别名重指到最新完整 run。

    场景（实测）：被取消的批次在 prelim 阶段成功时抢占了扁平别名，随后
    中断——别名从此指向无报告的残缺 run，控制台"完整报告"按钮消失、
    报告 iframe 404。规则：别名指向的 run 缺 `<sample>_report.html` 时，
    按报告文件 mtime 找**最新含最终报告** 的 run 重指；没有完整 run 时保持
    原状（至少 prelim 可见）。跳过 CheckM2 红色阻断运行（合法无 HTML 报告，
    绝不回退到旧绿灯运行）、隐藏/隔离目录（如 `.purging-*`）及任何越界符号链接。
    """
    home = Path(home)
    res_root = results_root(home)
    if res_root.is_symlink() or not res_root.is_dir():
        return {"repaired": 0}
    runs_root = res_root / RUNS_DIRNAME
    if runs_root.is_symlink() or not runs_root.is_dir():
        return {"repaired": 0}
    runs_root_resolved = runs_root.resolve()
    run_dirs = [
        p
        for p in runs_root.iterdir()
        if p.is_dir()
        and not p.is_symlink()
        and not p.name.startswith(".")
        and _is_within_root(p, runs_root_resolved)
    ]
    repaired = 0
    for link in res_root.iterdir():
        if link.name in COHORT_DIRS or not link.is_symlink():
            continue
        sample = link.name
        target = link.resolve()
        if _is_within_root(target, runs_root_resolved):
            if _confined_html_report(target, sample, runs_root_resolved) is not None:
                continue  # 指向的 run 已有完整报告——无需修复
            if _is_red_qc_run_dir(target, sample, runs_root_resolved):
                continue  # CheckM2 红色阻断运行合法无 HTML 报告——绝不回退旧绿灯运行
        best: tuple[float, Path] | None = None
        for run in run_dirs:
            candidate = run / sample
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            report = _confined_html_report(candidate, sample, runs_root_resolved)
            if report is not None:
                try:
                    mtime = report.stat().st_mtime
                except OSError:
                    continue
                if best is None or mtime > best[0]:
                    best = (mtime, candidate)
        if best is not None:
            _link(link, best[1])
            repaired += 1
    return {"repaired": repaired}


def expand_run_artifacts(run_dir: Path | str, samples: Iterable[str] | None = None) -> int:
    """展开 compact 压缩的冷产物（幂等；返回展开文件数）。

    展开范围与压缩范围严格对称（冷目录 + annotation.json.gz + quast）：
    不能整树扫 ``*.gz``——assembly/ 下可能存在管线原生的 .gz 产物
    （如 Flye/Unicycler 导出的 .fasta.gz），误解压会破坏产物。
    """
    run_dir = Path(run_dir)
    if run_dir.is_symlink():
        raise ValueError(f"refusing to expand symlinked run directory: {run_dir}")
    run_root = run_dir.resolve()
    if samples is not None:
        names = [_validate_segment(s, "sample") for s in samples]
    else:
        names = [
            p.name
            for p in run_dir.iterdir()
            if p.is_dir() and not p.is_symlink()
        ]
    count = 0
    for sample in names:
        base = run_dir / sample
        if base.is_symlink() or not base.is_dir() or not _is_within_root(base, run_root):
            continue
        base_root = base.resolve()
        cold: list[Path] = []
        for rel in _COLD_DIRS:
            cold.extend(
                _iter_confined_files(base / rel, base_root, base=base, suffix=".gz")
            )
        ann = base / "annotation" / "annotation.json.gz"
        if _confined_regular_file(ann, base, base_root):
            cold.append(ann)
        cold.extend(
            _iter_confined_files(
                base / "assembly" / "quast", base_root, base=base, suffix=".gz"
            )
        )
        for p in cold:
            count += _gunzip_file(p)
    return count


def results_root(home: Path | str) -> Path:
    return Path(home) / "results"


def run_results_dir(home: Path | str, task_id: str) -> Path:
    return results_root(home) / RUNS_DIRNAME / _validate_segment(task_id, "task_id")


def _relative_target(link: Path, target: Path) -> str:
    return os.path.relpath(target, start=link.parent)


def _link(link: Path, target: Path) -> None:
    if link.exists() and not link.is_symlink():
        raise RuntimeError(
            f"refusing to replace real directory {link}; run `bacmap results migrate` first"
        )
    link.parent.mkdir(parents=True, exist_ok=True)
    # 同目录临时链接 + os.replace 原子切换：读者要么命中旧链要么命中新链，
    # 不存在 unlink→symlink_to 窗口期的 ENOENT（流式两阶段重链时并发读实测触发）。
    tmp = link.with_name(f".{link.name}.{os.getpid()}.{secrets.token_hex(4)}.link-tmp")
    try:
        tmp.symlink_to(_relative_target(link, target), target_is_directory=True)
        os.replace(tmp, link)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def link_run_results(home: Path | str, task_id: str, samples: Iterable[str]) -> None:
    """把扁平别名指向本次运行：每个样本一条，外加队列目录 snp/cgmlst（若存在）。

    升级后首次运行若仍有旧扁平实体目录，先就地迁移为链接（v1.9.2）：否则
    ``_link`` 会拒绝覆盖真实目录，导致**分析已成功却把任务标成失败**；旧数据
    迁入 ``runs/legacy-*`` 后仍完整保留，绝不删除。
    """
    home = Path(home)
    if _flat_result_dirs(home):
        migrate_flat_results(home)
    rd = run_results_dir(home, task_id)
    rd_root = rd.resolve()
    root = results_root(home)
    for sample in samples:
        name = _validate_segment(sample, "sample")
        if name == RUNS_DIRNAME:
            raise ValueError(f"invalid sample name: {sample!r}")
        target = rd / name
        if (
            not target.is_symlink()
            and target.is_dir()
            and _is_within_root(target, rd_root)
        ):
            _link(root / name, target)
    for name in COHORT_DIRS:
        target = rd / name
        if (
            not target.is_symlink()
            and target.is_dir()
            and _is_within_root(target, rd_root)
        ):
            _link(root / name, target)


def _flat_result_dirs(home: Path) -> list[Path]:
    """旧布局下仍是真实目录的扁平项（样本目录与 snp/cgmlst 队列目录）。

    v1.8.1 之前 ``results/snp``、``results/cgmlst`` 也是真实目录；若不迁移，
    新运行建立最新别名时会撞上 ``_link`` 的"拒绝覆盖真实目录"保护。
    """
    root = results_root(home)
    if not root.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(root.iterdir()):
        if p.name == RUNS_DIRNAME:
            continue
        if p.is_dir() and not p.is_symlink():
            out.append(p)
    return out


def flat_result_samples(home: Path | str) -> list[str]:
    """尚未迁移的旧扁平结果目录名（样本 + snp/cgmlst；供 dry-run / doctor 使用）。"""
    return [p.name for p in _flat_result_dirs(Path(home))]


def migrate_flat_results(home: Path | str) -> int:
    """旧扁平 ``results/<name>/`` → ``runs/legacy-<name>/<name>/`` 并替换为链接。"""
    home = Path(home)
    moved = 0
    for flat in _flat_result_dirs(home):
        base = run_results_dir(home, f"legacy-{flat.name}")
        target_root, n = base, 2
        while (target_root / flat.name).exists():
            target_root = base.with_name(f"{base.name}-{n}")
            n += 1
        target_root.mkdir(parents=True, exist_ok=True)
        target = target_root / flat.name
        shutil.move(str(flat), str(target))
        _link(flat, target)
        moved += 1
    return moved
