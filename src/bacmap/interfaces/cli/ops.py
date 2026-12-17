"""运维命令（v1.7.2）：``bacmap doctor`` / ``backup`` / ``restore`` / ``events prune``。

- doctor：只读体检（目录可写、库版本、沙箱后端、LLM 端点、磁盘），有 fail 项即退出码 1；
- backup：把配置、SQLite 库（用 backup API 取一致快照）、运行清单打进一个 zip；
- restore：从 zip 恢复，拒绝非空目录（除非 --force），并拒绝路径穿越条目；
- events prune：按保留期清理领域事件（管理员操作；审计保留策略见文档）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print
from bacmap.interfaces.i18n import T

_DB_NAMES = (
    "tasks.sqlite",
    "research.sqlite",  # Research Workbench 对象（v1.10）
    "dbos.sqlite",  # DBOS 系统库：工作流/步骤检查点，缺它则运行中任务无法恢复
    "runs.sqlite",
    "gom.sqlite",
    "baseline.sqlite",
    "data/bacmap.sqlite",
    "data/knowledge.sqlite",
)


def _check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def collect_checks(home: Path) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    from bacmap.config import debug_allow_cloud_d4, debug_mode

    if debug_mode():
        detail = T(
            "debug mode is enabled (environment variable or [debug] enabled=true): "
            "auth/approval/gates/Profile restrictions relaxed",
            "debug 模式已开启（环境变量或 [debug] enabled=true）："
            "鉴权/审批/门/Profile 限制已放宽",
        )
        if debug_allow_cloud_d4():
            detail += T(
                "; CLOUD D3/D4 EGRESS ENABLED (BACMAP_DEBUG_ALLOW_CLOUD_D4=1)",
                "；CLOUD D3/D4 外发已开启（BACMAP_DEBUG_ALLOW_CLOUD_D4=1）",
            )
        checks.append(_check("debug", "warn", detail))
    if not home.is_dir():
        return [_check("home", "fail", T(f"Directory not found: {home}", f"目录不存在：{home}"))]
    try:
        probe = home / ".doctor-write-probe"
        probe.write_text("ok")
        probe.unlink()
        checks.append(_check("home", "ok", str(home)))
    except OSError as exc:
        checks.append(_check("home", "fail", T(f"not writable: {exc}", f"不可写：{exc}")))

    from bacmap.store.migrations import schema_version
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    db = home / "tasks.sqlite"
    if db.is_file():
        try:
            version = schema_version(db)
            expected = len(TASKS_MIGRATIONS)
            status = "ok" if version == expected else "warn"
            checks.append(
                _check(
                    "database",
                    status,
                    T(
                        f"tasks.sqlite v{version} (expected {expected})",
                        f"tasks.sqlite v{version}（期望 {expected}）",
                    ),
                )
            )
        except sqlite3.Error as exc:
            checks.append(
                _check(
                    "database",
                    "fail",
                    T(f"tasks.sqlite cannot be read: {exc}", f"tasks.sqlite 无法读取：{exc}"),
                )
            )
    else:
        checks.append(
            _check(
                "database",
                "warn",
                T(
                    "tasks.sqlite not yet created (generated after first run)",
                    "tasks.sqlite 尚未创建（首次运行后生成）",
                ),
            )
        )

    rdb = home / "research.sqlite"
    if rdb.is_file():
        try:
            from bacmap.research.store import RESEARCH_MIGRATIONS

            version = schema_version(rdb)
            expected = len(RESEARCH_MIGRATIONS)
            checks.append(
                _check(
                    "research",
                    "ok" if version == expected else "warn",
                    T(
                        f"research.sqlite v{version} (expected {expected})",
                        f"research.sqlite v{version}（期望 {expected}）",
                    ),
                )
            )
        except sqlite3.Error as exc:
            checks.append(
                _check(
                    "research",
                    "fail",
                    T(f"research.sqlite cannot be read: {exc}", f"research.sqlite 无法读取：{exc}"),
                )
            )

    try:
        from bacmap.agent.sandbox import SandboxExecutor

        backend = SandboxExecutor().backend_name()
        status = "ok" if backend not in ("none", "unavailable") else "warn"
        checks.append(_check("sandbox", status, backend))
    except Exception as exc:  # 体检不因探测失败中断
        checks.append(
            _check(
                "sandbox",
                "warn",
                T(f"probe failed: {type(exc).__name__}", f"探测失败：{type(exc).__name__}"),
            )
        )

    try:
        from bacmap.interfaces.views import endpoint_status

        class _Home:
            def __init__(self, path: Path) -> None:
                self.home = path

        detail = endpoint_status(_Home(home))
        status = "ok" if "已连接" in detail else "warn"
        checks.append(_check("llm", status, detail))
    except Exception as exc:
        checks.append(
            _check(
                "llm",
                "warn",
                T(f"probe failed: {type(exc).__name__}", f"探测失败：{type(exc).__name__}"),
            )
        )

    usage = shutil.disk_usage(home)
    free_gb = usage.free / (1024**3)
    checks.append(
        _check(
            "disk",
            "ok" if free_gb >= 1 else "fail",
            T(f"{free_gb:.1f} GB free", f"可用 {free_gb:.1f} GB"),
        )
    )

    try:
        from bacmap.core.pipeline.resources import workflow_config
        from bacmap.core.resources import detect_resources, plan_resources

        cfg = workflow_config(home)
        configured = int(cfg.get("cores") or cfg.get("threads") or 8)
        plan = plan_resources(
            detect_resources(home),
            configured_cores=configured,
            configured_threads=int(cfg.get("threads") or configured),
        )
        checks.append(
            _check(
                "resources",
                "ok",
                T(
                    f"{plan.host.cpu_count} CPUs, load {plan.host.load1:.1f}, "
                    f"{plan.host.available_mb} MB free → cores={plan.cores}, "
                    f"threads={plan.threads}, mem_budget={plan.mem_budget_mb} MB",
                    f"{plan.host.cpu_count} 核，负载 {plan.host.load1:.1f}，"
                    f"可用 {plan.host.available_mb} MB → 并发 {plan.cores}，"
                    f"线程 {plan.threads}，内存预算 {plan.mem_budget_mb} MB",
                ),
            )
        )
    except Exception as exc:
        checks.append(
            _check(
                "resources",
                "warn",
                T(f"probe failed: {type(exc).__name__}", f"探测失败：{type(exc).__name__}"),
            )
        )

    # The installed `bacmap` shim prepends the pixi env's bin directory, but a
    # direct `.pixi/envs/default/bin/bacmap doctor` should also see its own tools.
    tool_path = os.pathsep.join(
        [str(Path(sys.executable).parent), os.environ.get("PATH", "")]
    )
    missing = [
        t
        for t in ("gside", "gspec", "gmlst", "snakemake")
        if shutil.which(t, path=tool_path) is None
    ]
    tools_detail = (
        T("missing external tools: ", "外部工具缺失：") + ", ".join(missing)
        if missing
        else T("gside/gspec/gmlst/snakemake available", "gside/gspec/gmlst/snakemake 可用")
    )
    checks.append(_check("tools", "ok" if not missing else "warn", tools_detail))
    return checks


def doctor(args: argparse.Namespace) -> None:
    home = Path(args.home)
    checks = collect_checks(home)
    ok = not any(c["status"] == "fail" for c in checks)
    if args.json:
        safe_print(json.dumps({"home": str(home), "ok": ok, "checks": checks}, ensure_ascii=False))
    else:
        for c in checks:
            mark = {"ok": "✓", "warn": "!", "fail": "✗"}[c["status"]]
            safe_print(f"{mark} {c['name']:<9} {c['detail']}")
        safe_print(
            T("all checks passed", "全部通过")
            if ok
            else T("some checks failed", "存在失败项")
        )
    if not ok:
        raise SystemExit(1)


_BACKUP_MANIFEST = "backup_manifest.json"
_BACKUP_SELECTION_FILES = (
    Path("config") / "tool_selection.yaml",
    Path("config") / "db_selection.yaml",
)
_RESEARCH_BACKUP_DIRS = ("research", "artifacts")


def _iter_backup_files(home: Path) -> list[Path]:
    files: list[Path] = []
    from bacmap.config import config_path

    cfg = config_path(home)
    if cfg.is_file():
        files.append(cfg)
    files.extend(p for p in (home / n for n in _DB_NAMES) if p.is_file())
    manifest = home / "refs" / "manifest.json"
    if manifest.is_file():
        files.append(manifest)
    runs_dir = home / "runs"
    if runs_dir.is_dir():
        files.extend(p for p in runs_dir.rglob("run_manifest.json") if p.is_file())
    themes_dir = home / "themes"
    if themes_dir.is_dir():
        files.extend(p for p in themes_dir.rglob("*") if p.is_file())
    # Research evidence tree (session artifacts/reports/manuscripts/drafts,
    # Claim exports, hotspot reports, submission packages, advstats workspaces)
    # plus content-addressed DAG artifacts referenced by research.sqlite.
    for dirname in _RESEARCH_BACKUP_DIRS:
        root = home / dirname
        if root.is_dir():
            files.extend(p for p in root.rglob("*") if p.is_file())
    for rel in _BACKUP_SELECTION_FILES:
        selection = home / rel
        if selection.is_file():
            files.append(selection)
    return files


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(db: Path, target: Path) -> None:
    with closing(sqlite3.connect(db)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def backup(args: argparse.Namespace) -> None:
    home = Path(args.home)
    out = Path(args.out)
    if not home.is_dir():
        raise SystemExit(T(f"Directory not found: {home}", f"目录不存在：{home}"))
    out.parent.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []

    def add_file(z: zipfile.ZipFile, path: Path, rel: str) -> None:
        if path.suffix == ".sqlite":
            with tempfile.TemporaryDirectory() as td:
                snap = Path(td) / path.name
                _snapshot(path, snap)
                digest = _sha256_file(snap)
                size = snap.stat().st_size
                z.write(snap, rel)
        else:
            digest = _sha256_file(path)
            size = path.stat().st_size
            z.write(path, rel)
        entries.append(
            {
                "path": rel,
                "size": size,
                "sha256": digest,
                "sqlite": path.suffix == ".sqlite",
            }
        )

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for path in _iter_backup_files(home):
            # 活动配置可能位于 XDG 路径（不在 home 下，ADR-03 解析顺序）：
            # home 内的保持相对路径；home 外的（仅 config.toml 会这样）按扁平名
            # 写入，恢复时落到 home/config.toml，恰好接回解析优先级第 2 位。
            rel = path.relative_to(home).as_posix() if path.is_relative_to(home) else path.name
            add_file(z, path, rel)
        if args.with_results:
            results = home / "results"
            if results.is_dir():
                for p in results.rglob("*"):
                    if p.is_file():
                        add_file(z, p, p.relative_to(home).as_posix())
        manifest = {
            "schema": "bacmap.backup_manifest/1",
            "created_at": datetime.now(UTC).isoformat(),
            "source_home": str(home.expanduser().resolve()),
            "files": entries,
        }
        z.writestr(
            _BACKUP_MANIFEST,
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
    count = len(entries)
    safe_print(T(f"Backed up {count} files → {out}", f"已备份 {count} 个文件 → {out}"))


def _safe_extract(z: zipfile.ZipFile, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    for name in z.namelist():
        dest = (target / name).resolve()
        if not str(dest).startswith(str(root) + "/") and dest != root:
            raise SystemExit(
                T(f"backup contains an illegal path: {name!r}", f"备份包含非法路径：{name!r}")
            )
    z.extractall(target)


def _verify_dbs(target: Path) -> None:
    for name in _DB_NAMES:
        db = target / name
        if not db.is_file():
            continue
        with closing(sqlite3.connect(db)) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        if row is None or row[0] != "ok":
            raise SystemExit(
                T(f"post-restore integrity check failed: {name}", f"恢复后完整性检查失败：{name}")
            )


def _load_backup_manifest(target: Path) -> dict[str, Any] | None:
    path = target / _BACKUP_MANIFEST
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(
            T(
                f"backup manifest is unreadable: {exc}",
                f"备份清单无法读取：{exc}",
            )
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise SystemExit(T("backup manifest is invalid", "备份清单格式非法"))
    return data


def _verify_backup_manifest(target: Path, manifest: dict[str, Any]) -> None:
    root = target.resolve()
    for entry in manifest.get("files", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise SystemExit(T("backup manifest entry is invalid", "备份清单条目非法"))
        rel = Path(entry["path"])
        if rel.is_absolute() or ".." in rel.parts:
            raise SystemExit(
                T(
                    f"backup manifest contains an illegal path: {entry['path']!r}",
                    f"备份清单包含非法路径：{entry['path']!r}",
                )
            )
        file = (target / rel).resolve()
        if not str(file).startswith(str(root) + "/") and file != root:
            raise SystemExit(
                T(
                    f"backup manifest contains an illegal path: {entry['path']!r}",
                    f"备份清单包含非法路径：{entry['path']!r}",
                )
            )
        if not file.is_file():
            raise SystemExit(
                T(
                    f"post-restore verification failed: missing {rel.as_posix()}",
                    f"恢复后校验失败：缺少 {rel.as_posix()}",
                )
            )
        expected = str(entry.get("sha256") or "")
        actual = _sha256_file(file)
        if expected and actual != expected:
            raise SystemExit(
                T(
                    f"post-restore verification failed: hash mismatch for {rel.as_posix()}",
                    f"恢复后校验失败：{rel.as_posix()} 哈希不匹配",
                )
            )
        expected_size = entry.get("size")
        if isinstance(expected_size, int) and file.stat().st_size != expected_size:
            raise SystemExit(
                T(
                    f"post-restore verification failed: size mismatch for {rel.as_posix()}",
                    f"恢复后校验失败：{rel.as_posix()} 大小不匹配",
                )
            )


def _relocate_research_db(target: Path, source_home: str | None) -> None:
    db = target / "research.sqlite"
    if not source_home or not db.is_file():
        return
    try:
        old = str(Path(source_home).expanduser().resolve()).rstrip("/")
        new = str(target.resolve()).rstrip("/")
    except OSError:
        return
    if not old or old == new:
        return
    tables_and_columns = (
        ("research_artifacts", "path"),
        ("figure_drafts", "path"),
        ("research_claim_exports", "path"),
        ("research_hotspot_reports", "path"),
        ("submission_packages", "path"),
    )
    prefix = old + "/"
    try:
        conn = sqlite3.connect(db)
        try:
            present = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            with conn:
                for table, column in tables_and_columns:
                    if table not in present:
                        continue
                    rows = conn.execute(
                        f"SELECT rowid, {column} FROM {table}"  # noqa: S608 — static identifiers
                    ).fetchall()
                    for rowid, raw in rows:
                        if not isinstance(raw, str):
                            continue
                        if raw == old:
                            updated = new
                        elif raw.startswith(prefix):
                            updated = new + raw[len(old) :]
                        else:
                            continue
                        conn.execute(
                            f"UPDATE {table} SET {column} = ? WHERE rowid = ?",  # noqa: S608
                            (updated, rowid),
                        )
        finally:
            conn.close()
    except sqlite3.Error:
        return


def _resolve_restored_path(target: Path, raw: str, source_home: str | None) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        return target.resolve() / path
    try:
        if path.resolve().is_relative_to(target.resolve()):
            return path.resolve()
    except OSError:
        pass
    if source_home:
        try:
            base = Path(source_home).expanduser().resolve()
            if path.is_relative_to(base):
                return target.resolve() / path.relative_to(base)
        except (OSError, ValueError):
            pass
    return path


def _verify_research_references(target: Path, source_home: str | None) -> int:
    db = target / "research.sqlite"
    if not db.is_file():
        return 0
    tables_and_columns = (
        ("research_artifacts", "path", "sha256", False),
        ("figure_drafts", "path", "sha256", False),
        ("research_claim_exports", "path", "sha256", False),
        ("research_hotspot_reports", "path", "sha256", False),
        ("dag_artifacts", "path", "sha256", False),
        ("submission_packages", "path", "manifest_sha256", True),
    )
    problems: list[str] = []
    checked = 0
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            present = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            for table, path_col, hash_col, is_package in tables_and_columns:
                if table not in present:
                    continue
                rows = conn.execute(
                    f"SELECT {path_col}, {hash_col} FROM {table}"  # noqa: S608 — static identifiers
                ).fetchall()
                for raw_path, expected in rows:
                    if not raw_path:
                        continue
                    candidate = _resolve_restored_path(
                        target, str(raw_path), source_home
                    )
                    target_file = (
                        candidate / "submission_manifest.json"
                        if is_package
                        else candidate
                    )
                    checked += 1
                    if not target_file.is_file():
                        problems.append(f"missing {table}: {raw_path}")
                        continue
                    if expected:
                        actual = _sha256_file(target_file)
                        if actual != str(expected):
                            problems.append(f"hash mismatch {table}: {raw_path}")
        finally:
            conn.close()
    except sqlite3.Error:
        return checked
    if problems:
        detail = "; ".join(problems[:5])
        if len(problems) > 5:
            detail += f" (+{len(problems) - 5} more)"
        raise SystemExit(
            T(
                f"post-restore research reference verification failed: {detail}",
                f"恢复后研究引用校验失败：{detail}",
            )
        )
    return checked


def restore(args: argparse.Namespace) -> None:
    source = getattr(args, "src", None) or getattr(args, "from_zip", None)
    if not source:
        raise SystemExit(T("restore requires --from", "restore 需要 --from"))
    src = Path(source)
    target = Path(args.home)
    if not src.is_file():
        raise SystemExit(T(f"backup file not found: {src}", f"备份文件不存在：{src}"))
    if target.exists() and any(target.iterdir()) and not args.force:
        raise SystemExit(
            T(
                f"target directory not empty: {target} (use --force to overwrite)",
                f"目标目录非空：{target}（确认覆盖请加 --force）",
            )
        )
    with zipfile.ZipFile(src) as z:
        has_manifest = _BACKUP_MANIFEST in z.namelist()
        _safe_extract(z, target)
    _verify_dbs(target)
    manifest = _load_backup_manifest(target) if has_manifest else None
    if manifest is not None:
        _verify_backup_manifest(target, manifest)
    source_home = (
        str(manifest.get("source_home") or "") if manifest is not None else None
    ) or None
    _relocate_research_db(target, source_home)
    _verify_research_references(target, source_home)
    safe_print(
        T(
            f"Restored → {target} (SQLite integrity check passed)",
            f"已恢复 → {target}（SQLite 完整性检查通过）",
        )
    )


def events_prune(args: argparse.Namespace) -> None:
    from bacmap.tasks.events import EventLog

    db = Path(args.home) / "tasks.sqlite"
    if not db.is_file():
        raise SystemExit(T(f"tasks.sqlite not found: {db}", f"tasks.sqlite 不存在：{db}"))
    pruned = EventLog(db).prune(older_than_days=max(0, args.days))
    if args.json:
        safe_print(json.dumps({"pruned": pruned, "days": args.days}))
    else:
        safe_print(
            T(
                f"Pruned {pruned} events older than {args.days} days",
                f"已清理 {pruned} 条早于 {args.days} 天的事件",
            )
        )


def results_migrate(args: argparse.Namespace) -> None:
    from bacmap.store.results_layout import flat_result_samples, migrate_flat_results

    home = Path(args.home)
    pending = flat_result_samples(home)
    if args.dry_run:
        names = ", ".join(pending) or T("none", "无")
        safe_print(
            T(
                f"pending migration: {len(pending)} flat result directories: {names}",
                f"待迁移 {len(pending)} 个扁平结果目录：{names}",
            )
        )
        return
    moved = migrate_flat_results(home)
    safe_print(
        T(
            f"Migrated {moved} flat result directories into results/runs/legacy-*/ "
            "and replaced with latest run links",
            f"已迁移 {moved} 个扁平结果目录到 results/runs/legacy-*/ 并替换为最新运行链接",
        )
    )


def results_reindex(args: argparse.Namespace) -> None:
    """从现有 final summary 回填菌株特征索引（v1.10.32，历史结果兼容）。

    GOM 正常路径在 analyze 的 ingest 步骤写 ``strain_genotype_index``；旧版本/
    未经过任务层的 summary 不会进入索引，Dashboard 因此少算。此命令按 summary
    重建索引行（``object_id`` 留空、pipeline_version=summary 或 legacy），不创建
    GOM 对象、不改原始结果。已存在的菌株默认跳过，``--force`` 覆盖。
    """
    from bacmap.core.analysis.assembly_qc import summary_metrics
    from bacmap.store.catalog import library_identity
    from bacmap.store.strain_index import StrainGenotypeIndex, _extract_genotype

    home = Path(args.home)
    results = home / "results"
    files = sorted(results.glob("*/report/*_summary.json"))
    seen: set[str] = set()
    candidates: list[tuple[str, Path, dict[str, Any]]] = []
    for path in files:
        sample = path.parent.parent.name
        if path.name != f"{sample}_summary.json" or sample in seen:
            continue
        seen.add(sample)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            candidates.append((sample, path, data))

    idx = StrainGenotypeIndex(home / "gom.sqlite")
    inserted = skipped = failed = backfilled = 0
    backfill_mode = bool(getattr(args, "backfill_metadata", False))
    try:
        for sample, path, summary in candidates:
            existing = idx.get_profile(sample) is not None
            if existing and not args.force and not backfill_mode:
                skipped += 1
                continue
            steps = summary.get("steps") if isinstance(summary.get("steps"), dict) else {}
            species_block = steps.get("species") if isinstance(steps, dict) else {}
            if isinstance(species_block, dict):
                species = str(species_block.get("verdict") or species_block.get("species") or "")
            else:
                species = str(species_block or "")
            payload = {
                "species_verdict": species,
                "serotype": steps.get("serotype", {}) if isinstance(steps, dict) else {},
                "mlst": steps.get("mlst", "") if isinstance(steps, dict) else "",
                "amr": steps.get("amr", {}) if isinstance(steps, dict) else {},
                "plasmid": steps.get("plasmid", {}) if isinstance(steps, dict) else {},
            }
            try:
                genotype = _extract_genotype(payload)
                steps = summary.get("steps") if isinstance(summary.get("steps"), dict) else {}
                metrics = summary_metrics(steps or {})
                identity = library_identity(home, sample)
                genes = genotype["amr_genes"]
                size_raw = metrics.get("genome_size")
                contigs_raw = metrics.get("contigs")
                gc_raw = metrics.get("gc_pct")
                genome_size = size_raw if isinstance(size_raw, int) else None
                contigs = contigs_raw if isinstance(contigs_raw, int) else None
                gc_pct = float(gc_raw) if isinstance(gc_raw, (int, float)) else None
                n_card = sum(
                    1
                    for g in genes
                    if str(g.get("database", "")).lower()
                    in {
                        "card",
                        "argannot",
                        "bacmet2",
                        "ncbi",
                        "megares",
                        "resfinder",
                        "amrfinderplus",
                    }
                )
                n_vfdb = sum(
                    1
                    for g in genes
                    if str(g.get("database", "")).lower() in {"vfdb", "victors"}
                )
                n_plasmid = len(genotype["plasmid_types"])
                specimen_id = identity["specimen_id"]
                isolate_id = identity["isolate_id"]
                owner_user_id = identity["owner_user_id"]
                if args.dry_run:
                    if existing and backfill_mode and not args.force:
                        backfilled += 1
                    else:
                        inserted += 1
                    continue
                if existing and backfill_mode and not args.force:
                    idx.backfill_metadata(
                        strain_id=sample,
                        specimen_id=specimen_id,
                        isolate_id=isolate_id,
                        genome_size=genome_size,
                        contigs=contigs,
                        gc_pct=gc_pct,
                        n_card=n_card,
                        n_vfdb=n_vfdb,
                        n_plasmid=n_plasmid,
                        owner_user_id=owner_user_id,
                    )
                    backfilled += 1
                    continue
                idx.upsert(
                    strain_id=sample,
                    organism=species,
                    species=genotype["species"],
                    serotype=genotype["serotype"],
                    serotype_method=genotype["serotype_method"],
                    mlst_scheme=genotype["mlst_scheme"],
                    mlst_st=genotype["mlst_st"],
                    plasmid_types=genotype["plasmid_types"],
                    amr_genes=genes,
                    object_id="",
                    analysis_date=(
                        str(summary.get("created_at") or "")
                        or datetime.fromtimestamp(
                            path.stat().st_mtime, UTC
                        ).isoformat()
                    ),
                    pipeline_version=str(summary.get("pipeline_version") or "legacy"),
                    specimen_id=specimen_id,
                    isolate_id=isolate_id,
                    genome_size=genome_size,
                    contigs=contigs,
                    gc_pct=gc_pct,
                    n_card=n_card,
                    n_vfdb=n_vfdb,
                    n_plasmid=n_plasmid,
                    owner_user_id=owner_user_id,
                )
                inserted += 1
            except (OSError, ValueError, sqlite3.Error):
                failed += 1
    finally:
        idx.close()

    result = {
        "scanned": len(candidates),
        "indexed": inserted,
        "backfilled_metadata": backfilled,
        "skipped_existing": skipped,
        "failed": failed,
        "dry_run": bool(args.dry_run),
    }
    if args.json:
        safe_print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    safe_print(
        T(
            f"reindex: scanned {len(candidates)}, indexed {inserted}, "
            f"backfilled {backfilled}, skipped {skipped}, failed {failed}"
            + (" (dry-run)" if args.dry_run else ""),
            f"索引回填：扫描 {len(candidates)}，写入 {inserted}，"
            f"补列 {backfilled}，跳过 {skipped}，失败 {failed}"
            + ("（dry-run）" if args.dry_run else ""),
        )
    )


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    """运维命令：顶层平铺（兼容）+ ops 二级命令组（0.1.4，PLAN #17）。"""
    # ---- ops 二级命令组（统一入口）----
    ops = sub.add_parser(
        "ops",
        help=T(
            "operations: doctor / backup / restore / results / events",
            "运维：doctor / backup / restore / results / events",
        ),
    )
    ops_sub = add_subcommands(ops, dest="ops_command")

    o_doctor = ops_sub.add_parser(
        "doctor", help=T("read-only health check", "只读体检"),
    )
    add_home(o_doctor)
    add_json(o_doctor)
    o_doctor.set_defaults(func=doctor)

    o_backup = ops_sub.add_parser("backup", help=T("back up to zip", "备份到 zip"))
    add_home(o_backup)
    o_backup.add_argument("--out", required=True, help=T("output zip path", "输出 zip 路径"))
    o_backup.add_argument(
        "--with-results", action="store_true",
        help=T("also back up results/", "连同 results/ 一起"),
    )
    o_backup.set_defaults(func=backup)

    o_restore = ops_sub.add_parser("restore", help=T("restore from zip", "从 zip 恢复"))
    add_home(o_restore)
    o_restore.add_argument(
        "--from", dest="from_zip", required=True, help=T("backup zip", "备份 zip")
    )
    o_restore.add_argument("--force", action="store_true")
    o_restore.set_defaults(func=restore)

    o_results = ops_sub.add_parser(
        "results", help=T("migrate legacy result layouts", "迁移旧版结果布局"),
    )
    add_home(o_results)
    o_results.add_argument("--dry-run", action="store_true")
    o_results.set_defaults(func=results_migrate)

    o_events = ops_sub.add_parser(
        "events", help=T("prune event logs", "清理事件日志"),
    )
    add_home(o_events)
    add_json(o_events)
    o_events.add_argument("--days", type=int, default=90)
    o_events.set_defaults(func=events_prune)

    # ---- 顶层平铺（兼容既有脚本，标记 deprecated in help）----
    d = sub.add_parser(
        "doctor",
        help=T(
            "read-only health check (dirs/database/sandbox/LLM/disk/external tools)",
            "只读体检（目录/库/沙箱/LLM/磁盘/外部工具）",
        ),
    )
    add_home(d)
    add_json(d)
    d.set_defaults(func=doctor)

    b = sub.add_parser(
        "backup",
        help=T(
            "back up config, SQLite databases and run manifests into one zip",
            "备份配置、SQLite 库与运行清单到一个 zip",
        ),
    )
    add_home(b)
    b.add_argument("--out", required=True, help=T("output zip path", "输出 zip 路径"))
    b.add_argument(
        "--with-results",
        action="store_true",
        help=T("also back up results/ (can be large)", "连同 results/ 一起备份（可能很大）"),
    )
    b.set_defaults(func=backup)

    r = sub.add_parser(
        "restore",
        help=T(
            "restore from a zip (refuses non-empty directory by default)",
            "从 zip 恢复（默认拒绝非空目录）",
        ),
    )
    add_home(r)
    r.add_argument(
        "--from", dest="from_zip", required=True,
        help=T("backup zip path", "备份 zip 路径"),
    )
    r.add_argument(
        "--force",
        action="store_true",
        help=T(
            "allow restoring into a non-empty directory (does not delete existing files)",
            "允许恢复到非空目录（不删除现有文件）",
        ),
    )
    r.set_defaults(func=restore)

    res = sub.add_parser(
        "results",
        help=T(
            "results directory maintenance (P2: run-level layout)",
            "结果目录维护（P2：run 级布局）",
        ),
    )
    rs = add_subcommands(res, dest="results_command")
    rm = rs.add_parser(
        "migrate",
        help=T(
            "migrate legacy flat results/<name> (samples + snp/cgmlst) into runs/"
            " and replace with links",
            "旧扁平 results/<name>（样本 + snp/cgmlst）迁入 runs/ 并替换为链接",
        ),
    )
    add_home(rm)
    rm.add_argument(
        "--dry-run",
        action="store_true",
        help=T("only list directories pending migration", "只列出待迁移目录"),
    )
    rm.set_defaults(func=results_migrate)

    rr = rs.add_parser(
        "reindex",
        help=T(
            "backfill strain_genotype_index from existing final summaries",
            "从现有 final summary 回填菌株特征索引",
        ),
    )
    add_home(rr)
    add_json(rr)
    rr.add_argument("--dry-run", action="store_true")
    rr.add_argument(
        "--force",
        action="store_true",
        help=T("overwrite existing index rows", "覆盖已存在的索引行"),
    )
    rr.add_argument(
        "--backfill-metadata",
        action="store_true",
        help=T(
            "update new metadata columns on existing rows without overwriting typing/GOM links",
            "只补新元数据列，不覆盖分型/GOM 关联",
        ),
    )
    rr.set_defaults(func=results_reindex)

    e = sub.add_parser("events", help=T("domain events maintenance", "领域事件维护"))
    es = add_subcommands(e, dest="events_command")
    p = es.add_parser(
        "prune",
        help=T(
            "prune events by retention period (admin operation)",
            "按保留期清理事件（管理员操作）",
        ),
    )
    add_home(p)
    add_json(p)
    p.add_argument(
        "--days",
        type=int,
        required=True,
        help=T("keep the most recent N days (0 = prune all)", "保留最近 N 天（0 = 全部清理）"),
    )
    p.set_defaults(func=events_prune)
