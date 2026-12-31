"""运维命令（v1.7.2）：``bacmap doctor`` / ``backup`` / ``restore`` / ``events prune``。

- doctor：只读体检（目录可写、库版本、沙箱后端、LLM 端点、磁盘），有 fail 项即退出码 1；
- backup：把配置、SQLite 库（用 backup API 取一致快照）、运行清单打进一个 zip；
- restore：从 zip 恢复，拒绝非空目录（除非 --force），并拒绝路径穿越条目；
- events prune：按保留期清理领域事件（管理员操作；审计保留策略见文档）。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import zipfile
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print, safe_print_json
from bacmap.interfaces.i18n import T
from bacmap.store._sqlite import sqlite_session

_DB_NAMES = (
    "tasks.sqlite",
    "research.sqlite",  # Research Workbench 对象（v1.10）
    "dbos.sqlite",  # DBOS 系统库：工作流/步骤检查点，缺它则运行中任务无法恢复
    "runs.sqlite",
    "gom.sqlite",
    "baseline.sqlite",
    "data/bacmap.sqlite",
    "data/knowledge.sqlite",
    "data/snv.sqlite",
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
        with tempfile.NamedTemporaryFile(
            dir=home, prefix=".doctor-write-probe-", delete=True
        ) as probe:
            probe.write(b"ok")
            probe.flush()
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

    from bacmap.workflow.snv_surveillance import find_ska_binary

    ska_bin = shutil.which("ska", path=tool_path) or find_ska_binary()
    checks.append(
        _check(
            "ska2",
            "ok" if ska_bin else "warn",
            T(
                f"ska available ({ska_bin})",
                f"ska 可用（{ska_bin}）",
            )
            if ska_bin
            else T(
                "ska not found (SNV surveillance & Mode A SKA2 degrade to skipped_tool)",
                "未找到 ska（SNV 监测与模式 A SKA2 比对将降级为 skipped_tool）",
            ),
        )
    )
    return checks


def doctor(args: argparse.Namespace) -> None:
    home = Path(args.home)
    checks = collect_checks(home)
    ok = not any(c["status"] == "fail" for c in checks)
    if args.json:
        safe_print_json({"home": str(home), "ok": ok, "checks": checks})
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
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_BACKUP_EXTRA_FILES = (
    Path("personal.json"),
    Path("config") / "tool_selection.yaml",
    Path("config") / "db_selection.yaml",
    Path("workflows") / "bacmap" / "config" / "samples.tsv",
    Path("workflows") / "bacmap" / "config" / "config.local.yaml",
)
_BACKUP_RECURSIVE_DIRS = (
    Path("themes"),
    Path("research"),
    Path("artifacts"),
    Path("config") / "pipelines",
    Path("workflows") / "custom_rules",
    Path("imports"),
)
_SENSITIVE_MODE_PATHS = frozenset({"personal.json", "web.env"})


def _has_symlink_ancestor(path: Path, base: Path) -> bool:
    """Return True if ``path`` or any directory between ``base`` and ``path`` is a symlink."""
    try:
        rel = path.relative_to(base)
    except ValueError:
        return True
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _walk_confined_files(
    root: Path, home: Path, home_root: Path, *, name_filter: str | None = None
) -> list[Path]:
    if root.is_symlink() or not root.is_dir() or _has_symlink_ancestor(root, home):
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if current.is_symlink() or _has_symlink_ancestor(current, home):
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            d for d in dirnames if not (current / d).is_symlink()
        )
        for fname in sorted(filenames):
            if name_filter is not None and fname != name_filter:
                continue
            cand = current / fname
            if cand.is_symlink() or not cand.is_file():
                continue
            try:
                if not cand.resolve().is_relative_to(home_root):
                    continue
            except OSError:
                continue
            found.append(cand)
    return found


def _iter_backup_files(home: Path) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    home_root = home.resolve()

    def _add(p: Path, *, allow_external: bool = False) -> None:
        if p.is_symlink() or not p.is_file():
            return
        if not allow_external and _has_symlink_ancestor(p, home):
            return
        try:
            resolved = p.resolve()
        except OSError:
            return
        if not allow_external and not resolved.is_relative_to(home_root):
            return
        if resolved not in seen:
            seen.add(resolved)
            files.append(p)

    from bacmap.config import config_path

    cfg = config_path(home)
    _add(cfg, allow_external=not cfg.is_relative_to(home))
    for name in _DB_NAMES:
        _add(home / name)
    _add(home / "refs" / "manifest.json")
    for p in _walk_confined_files(
        home / "runs", home, home_root, name_filter="run_manifest.json"
    ):
        _add(p)
    for rel_dir in _BACKUP_RECURSIVE_DIRS:
        for p in _walk_confined_files(home / rel_dir, home, home_root):
            _add(p)
    for rel_file in _BACKUP_EXTRA_FILES:
        _add(home / rel_file)
    return files


def _collect_result_links(home: Path) -> list[dict[str, str]]:
    """收集 results/ 下指向 runs/ 的顶层相对符号链接（供 restore 重建）。"""
    results = home / "results"
    if not results.is_dir() or results.is_symlink():
        return []
    results_root = results.resolve()
    links: list[dict[str, str]] = []
    for entry in sorted(results.iterdir()):
        if not entry.is_symlink():
            continue
        raw_target = os.readlink(entry)
        if os.path.isabs(raw_target):
            continue
        try:
            resolved = entry.resolve()
            if not resolved.is_relative_to(results_root):
                continue
        except OSError:
            continue
        links.append(
            {
                "link": f"results/{entry.name}",
                "target": raw_target,
            }
        )
    return links


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot(db: Path, target: Path) -> None:
    with (
        closing(sqlite3.connect(db, timeout=30.0)) as src,
        closing(sqlite3.connect(target, timeout=30.0)) as dst,
    ):
        src.backup(dst)
        # 确保备份快照为自包含 DELETE 日志模式，不携带 WAL 模式头。
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.commit()


def backup(args: argparse.Namespace) -> None:
    home = Path(args.home).expanduser()
    out = Path(args.out).expanduser()
    if not home.is_dir():
        raise SystemExit(T(f"Directory not found: {home}", f"目录不存在：{home}"))
    if out.is_symlink():
        raise SystemExit(
            T(
                f"backup output must not be a symlink: {out}",
                f"备份输出路径不能是符号链接：{out}",
            )
        )
    if out.exists() and out.is_dir():
        raise SystemExit(
            T(
                f"backup output is a directory: {out}",
                f"备份输出路径是目录：{out}",
            )
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".bacmap-backup-", suffix=".zip.tmp", dir=str(out.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    excluded = {tmp_path.resolve(), out.resolve()}
    entries: list[dict[str, Any]] = []
    result_links: list[dict[str, str]] = []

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

    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for path in _iter_backup_files(home):
                if path.resolve() in excluded:
                    continue
                # 活动配置可能位于 XDG 路径（不在 home 下，ADR-03 解析顺序）：
                # home 内的保持相对路径；home 外的（仅 config.toml 会这样）按扁平名
                # 写入，恢复时落到 home/config.toml，恰好接回解析优先级第 2 位。
                rel = (
                    path.relative_to(home).as_posix()
                    if path.is_relative_to(home)
                    else path.name
                )
                add_file(z, path, rel)
            if args.with_results:
                results = home / "results"
                home_root = home.resolve()
                if results.is_dir() and not results.is_symlink():
                    for p in _walk_confined_files(results, home, home_root):
                        if p.resolve() not in excluded:
                            add_file(z, p, p.relative_to(home).as_posix())
                    result_links = _collect_result_links(home)
            manifest: dict[str, Any] = {
                "schema": "bacmap.backup_manifest/1",
                "created_at": datetime.now(UTC).isoformat(),
                "source_home": str(home.resolve()),
                "files": entries,
            }
            if result_links:
                manifest["result_links"] = result_links
            z.writestr(
                _BACKUP_MANIFEST,
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
        with tmp_path.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(tmp_path, out)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    count = len(entries)
    safe_print(T(f"Backed up {count} files → {out}", f"已备份 {count} 个文件 → {out}"))


def _validate_archive_member_path(raw_name: str) -> str:
    if not raw_name or "\\" in raw_name or "\x00" in raw_name:
        raise SystemExit(
            T(
                f"backup contains an illegal path: {raw_name!r}",
                f"备份包含非法路径：{raw_name!r}",
            )
        )
    stripped = raw_name.rstrip("/")
    if not stripped:
        raise SystemExit(
            T(
                f"backup contains an illegal path: {raw_name!r}",
                f"备份包含非法路径：{raw_name!r}",
            )
        )
    rel = Path(stripped)
    if rel.is_absolute() or any(part in {"", ".", ".."} for part in rel.parts):
        raise SystemExit(
            T(
                f"backup contains an illegal path: {raw_name!r}",
                f"备份包含非法路径：{raw_name!r}",
            )
        )
    return rel.as_posix()


def _safe_extract(z: zipfile.ZipFile, target: Path) -> set[str]:
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    extracted: set[str] = set()
    for info in z.infolist():
        if info.flag_bits & 0x1:
            raise SystemExit(
                T(
                    f"backup contains an encrypted entry: {info.filename!r}",
                    f"备份包含加密条目：{info.filename!r}",
                )
            )
        file_type = stat.S_IFMT(info.external_attr >> 16)
        if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise SystemExit(
                T(
                    f"backup contains an unsupported special file: {info.filename!r}",
                    f"备份包含不支持的特殊文件或符号链接：{info.filename!r}",
                )
            )
        if info.is_dir():
            if info.filename.rstrip("/"):
                norm = _validate_archive_member_path(info.filename)
                dest_dir = (target / norm).resolve()
                if not dest_dir.is_relative_to(root):
                    raise SystemExit(
                        T(
                            f"backup contains an illegal path: {info.filename!r}",
                            f"备份包含非法路径：{info.filename!r}",
                        )
                    )
                try:
                    dest_dir.mkdir(parents=True, exist_ok=True)
                except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
                    raise SystemExit(
                        T(
                            f"backup contains conflicting file/directory path: {info.filename!r}",
                            f"备份包含文件与目录同名冲突路径：{info.filename!r}",
                        )
                    ) from exc
            continue
        norm = _validate_archive_member_path(info.filename)
        if norm in extracted:
            raise SystemExit(
                T(
                    f"backup contains duplicate entry: {norm!r}",
                    f"备份包含重复条目：{norm!r}",
                )
            )
        dest = (target / norm).resolve()
        if not dest.is_relative_to(root) or dest == root:
            raise SystemExit(
                T(
                    f"backup contains an illegal path: {info.filename!r}",
                    f"备份包含非法路径：{info.filename!r}",
                )
            )
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info, "r") as src, dest.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
            raise SystemExit(
                T(
                    f"backup contains conflicting file/directory path: {info.filename!r}",
                    f"备份包含文件与目录同名冲突路径：{info.filename!r}",
                )
            ) from exc
        extracted.add(norm)
    return extracted


def _verify_dbs(target: Path) -> None:
    for name in _DB_NAMES:
        db = target / name
        if not db.is_file():
            continue
        try:
            with sqlite_session(
                db, timeout=30.0, wal=False, foreign_keys=False, row_factory=False
            ) as conn:
                row = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.Error as exc:
            raise SystemExit(
                T(
                    f"post-restore integrity check failed: {name} ({exc})",
                    f"恢复后完整性检查失败：{name}（{exc}）",
                )
            ) from exc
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


def _verify_backup_manifest(
    target: Path, manifest: dict[str, Any], extracted_paths: set[str]
) -> None:
    root = target.resolve()
    manifest_paths: set[str] = set()
    for entry in manifest.get("files", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise SystemExit(T("backup manifest entry is invalid", "备份清单条目非法"))
        norm = _validate_archive_member_path(entry["path"])
        if norm in manifest_paths:
            raise SystemExit(
                T(
                    f"backup manifest contains duplicate entry: {norm!r}",
                    f"备份清单包含重复条目：{norm!r}",
                )
            )
        file = (target / norm).resolve()
        if not file.is_relative_to(root) or file == root:
            raise SystemExit(
                T(
                    f"backup manifest contains an illegal path: {entry['path']!r}",
                    f"备份清单包含非法路径：{entry['path']!r}",
                )
            )
        if file.is_symlink() or not file.is_file():
            raise SystemExit(
                T(
                    f"post-restore verification failed: missing {norm}",
                    f"恢复后校验失败：缺少 {norm}",
                )
            )
        expected = entry.get("sha256")
        if not isinstance(expected, str) or not _HEX64_RE.fullmatch(expected):
            raise SystemExit(
                T(
                    f"post-restore verification failed: invalid hash for {norm}",
                    f"恢复后校验失败：{norm} 哈希格式非法",
                )
            )
        actual = _sha256_file(file)
        if not hmac.compare_digest(actual, expected):
            raise SystemExit(
                T(
                    f"post-restore verification failed: hash mismatch for {norm}",
                    f"恢复后校验失败：{norm} 哈希不匹配",
                )
            )
        expected_size = entry.get("size")
        if (
            isinstance(expected_size, int)
            and not isinstance(expected_size, bool)
            and file.stat().st_size != expected_size
        ):
            raise SystemExit(
                T(
                    f"post-restore verification failed: size mismatch for {norm}",
                    f"恢复后校验失败：{norm} 大小不匹配",
                )
            )
        manifest_paths.add(norm)
    extra = sorted(extracted_paths - manifest_paths - {_BACKUP_MANIFEST})
    if extra:
        raise SystemExit(
            T(
                f"post-restore verification failed: unlisted archive files: {', '.join(extra[:5])}",
                f"恢复后校验失败：归档包含未在清单中声明的文件：{', '.join(extra[:5])}",
            )
        )


def _restore_result_links(stage: Path, manifest: dict[str, Any] | None) -> None:
    if manifest is None:
        return
    links = manifest.get("result_links")
    if not isinstance(links, list):
        return
    results_dir = stage / "results"
    if not results_dir.is_dir():
        return
    results_root = results_dir.resolve()
    for item in links:
        if not isinstance(item, dict):
            raise SystemExit(T("backup result_links entry is invalid", "备份结果链接条目非法"))
        raw_link = item.get("link")
        raw_target = item.get("target")
        if not isinstance(raw_link, str) or not isinstance(raw_target, str):
            raise SystemExit(T("backup result_links entry is invalid", "备份结果链接条目非法"))
        norm_link = _validate_archive_member_path(raw_link)
        parts = Path(norm_link).parts
        if len(parts) != 2 or parts[0] != "results":
            raise SystemExit(
                T(
                    f"backup contains an illegal result link: {raw_link!r}",
                    f"备份包含非法结果链接：{raw_link!r}",
                )
            )
        if (
            not raw_target
            or os.path.isabs(raw_target)
            or "\\" in raw_target
            or "\x00" in raw_target
        ):
            raise SystemExit(
                T(
                    f"backup contains an illegal result link target: {raw_target!r}",
                    f"备份包含非法结果链接目标：{raw_target!r}",
                )
            )
        link_path = stage / norm_link
        resolved_target = (link_path.parent / raw_target).resolve()
        if not resolved_target.is_relative_to(results_root):
            raise SystemExit(
                T(
                    f"backup contains an illegal result link target: {raw_target!r}",
                    f"备份包含非法结果链接目标：{raw_target!r}",
                )
            )
        if not link_path.exists() and not link_path.is_symlink():
            link_path.symlink_to(raw_target, target_is_directory=True)


def _relocate_research_db(
    stage: Path, source_home: str | None, *, final_target: Path | None = None
) -> None:
    db = stage / "research.sqlite"
    if not source_home or not db.is_file():
        return
    dest_root = final_target if final_target is not None else stage
    try:
        old = str(Path(source_home).expanduser().resolve()).rstrip("/")
        new = str(dest_root.expanduser().resolve()).rstrip("/")
    except OSError as exc:
        raise SystemExit(
            T(
                f"failed to resolve research relocation paths: {exc}",
                f"解析研究路径迁移目录失败：{exc}",
            )
        ) from exc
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
        with sqlite_session(
            db, timeout=30.0, wal=False, foreign_keys=False, row_factory=False
        ) as conn:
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
    except sqlite3.Error as exc:
        raise SystemExit(
            T(
                f"failed to relocate research.sqlite: {exc}",
                f"迁移 research.sqlite 路径失败：{exc}",
            )
        ) from exc


def _resolve_staged_research_path(
    stage: Path, final_target: Path, raw: str, source_home: str | None
) -> Path | None:
    stage_root = stage.resolve()
    final_root = final_target.expanduser().resolve()
    path = Path(raw)
    candidate: Path | None = None
    if not path.is_absolute():
        candidate = (stage_root / path).resolve()
    else:
        try:
            resolved = path.resolve()
            if resolved.is_relative_to(stage_root):
                candidate = resolved
            elif resolved.is_relative_to(final_root):
                candidate = (stage_root / resolved.relative_to(final_root)).resolve()
            elif source_home:
                src_base = Path(source_home).expanduser().resolve()
                if resolved.is_relative_to(src_base):
                    candidate = (stage_root / resolved.relative_to(src_base)).resolve()
        except (OSError, ValueError):
            return None
    if candidate is None or not candidate.is_relative_to(stage_root):
        return None
    return candidate


def _verify_research_references(
    stage: Path, source_home: str | None, *, final_target: Path | None = None
) -> int:
    db = stage / "research.sqlite"
    if not db.is_file():
        return 0
    dest_root = final_target if final_target is not None else stage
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
        with sqlite_session(
            db, read_only=True, timeout=30.0, row_factory=False
        ) as conn:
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
                    candidate = _resolve_staged_research_path(
                        stage, dest_root, str(raw_path), source_home
                    )
                    checked += 1
                    if candidate is None:
                        problems.append(f"out-of-root {table}: {raw_path}")
                        continue
                    target_file = (
                        candidate / "submission_manifest.json"
                        if is_package
                        else candidate
                    )
                    if target_file.is_symlink() or not target_file.is_file():
                        problems.append(f"missing {table}: {raw_path}")
                        continue
                    if expected:
                        actual = _sha256_file(target_file)
                        if not hmac.compare_digest(actual, str(expected)):
                            problems.append(f"hash mismatch {table}: {raw_path}")
    except sqlite3.Error as exc:
        raise SystemExit(
            T(
                f"post-restore research reference verification failed: {exc}",
                f"恢复后研究引用校验失败：{exc}",
            )
        ) from exc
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


def _assert_safe_restore_dir(target: Path, target_root: Path, rel_dir: Path) -> Path:
    """校验 target 到 dest_dir 的每一级已存在路径都不是符号链接且落在 target_root 内。"""
    if target.is_symlink():
        raise SystemExit(
            T(
                f"restore target must not be a symlink: {target}",
                f"恢复目标不能是符号链接：{target}",
            )
        )
    cur = target
    for part in rel_dir.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            raise SystemExit(
                T(
                    f"restore refused: symlink in target path: {cur}",
                    f"拒绝恢复：目标路径包含符号链接：{cur}",
                )
            )
        if cur.exists() and not cur.resolve().is_relative_to(target_root):
            raise SystemExit(
                T(
                    f"restore refused: target path escapes home: {cur}",
                    f"拒绝恢复：目标路径越出数据目录：{cur}",
                )
            )
    return cur


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise SystemExit(
            T(
                f"restore refused: symlink in target path: {path}",
                f"拒绝恢复：目标路径包含符号链接：{path}",
            )
        )


def _clean_sqlite_sidecars(stage: Path, target: Path, target_root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(stage, followlinks=False):
        rel_dir = Path(dirpath).relative_to(stage)
        dest_dir = _assert_safe_restore_dir(target, target_root, rel_dir)
        for fname in filenames:
            if not fname.endswith(".sqlite"):
                continue
            dest_db = dest_dir / fname
            _reject_symlink(dest_db)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(f"{dest_db}{suffix}")
                _reject_symlink(sidecar)
                sidecar.unlink(missing_ok=True)


def _promote_staged_restore(stage: Path, target: Path) -> None:
    """将已通过全部校验的暂存目录落入目标 home，先清理陈旧 SQLite sidecar。"""
    _reject_symlink(target)
    target.mkdir(parents=True, exist_ok=True)
    target_root = target.resolve()
    # 1. 先清理即将被覆盖的 SQLite 库的陈旧 -wal/-shm/-journal 旁路文件，
    #    避免旧 WAL 帧在下次打开时覆盖刚恢复的干净快照。
    _clean_sqlite_sidecars(stage, target, target_root)
    # 2. 逐项原子移入（--force 时保留目标目录中与备份无关的其它文件）。
    for dirpath, dirnames, filenames in os.walk(stage, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(stage)
        dest_dir = _assert_safe_restore_dir(target, target_root, rel_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        # 处理符号链接目录（如 results/<sample>）并阻止 os.walk 深入其中
        kept_dirs: list[str] = []
        for dname in dirnames:
            src_sub = current / dname
            dest_sub = dest_dir / dname
            if src_sub.is_symlink():
                if dest_sub.is_dir() and not dest_sub.is_symlink():
                    shutil.rmtree(dest_sub)
                os.replace(src_sub, dest_sub)
            else:
                _reject_symlink(dest_sub)
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in filenames:
            src_item = current / fname
            dest_item = dest_dir / fname
            if not src_item.is_symlink():
                _reject_symlink(dest_item)
            if dest_item.is_dir() and not dest_item.is_symlink():
                shutil.rmtree(dest_item)
            os.replace(src_item, dest_item)
            rel_posix = (rel_dir / fname).as_posix()
            if rel_posix in _SENSITIVE_MODE_PATHS and not dest_item.is_symlink():
                os.chmod(dest_item, 0o600)


def restore(args: argparse.Namespace) -> None:
    source = getattr(args, "src", None) or getattr(args, "from_zip", None)
    if not source:
        raise SystemExit(T("restore requires --from", "restore 需要 --from"))
    src = Path(source).expanduser()
    target = Path(args.home).expanduser()
    if not src.is_file():
        raise SystemExit(T(f"backup file not found: {src}", f"备份文件不存在：{src}"))
    _reject_symlink(target)
    if target.exists() and not target.is_dir():
        raise SystemExit(
            T(
                f"restore target is not a directory: {target}",
                f"恢复目标不是目录：{target}",
            )
        )
    if target.exists() and any(target.iterdir()) and not args.force:
        raise SystemExit(
            T(
                f"target directory not empty: {target} (use --force to overwrite)",
                f"目标目录非空：{target}（确认覆盖请加 --force）",
            )
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".bacmap-restore-", dir=str(target.parent)
    ) as td:
        stage = Path(td)
        try:
            with zipfile.ZipFile(src) as z:
                has_manifest = _BACKUP_MANIFEST in z.namelist()
                extracted_paths = _safe_extract(z, stage)
        except zipfile.BadZipFile as exc:
            raise SystemExit(
                T(f"backup archive is corrupt: {exc}", f"备份压缩包损坏：{exc}")
            ) from exc
        manifest = _load_backup_manifest(stage) if has_manifest else None
        if manifest is not None:
            _verify_backup_manifest(stage, manifest, extracted_paths)
        _verify_dbs(stage)
        source_home = (
            str(manifest.get("source_home") or "") if manifest is not None else None
        ) or None
        _relocate_research_db(stage, source_home, final_target=target)
        _verify_research_references(stage, source_home, final_target=target)
        _restore_result_links(stage, manifest)
        _promote_staged_restore(stage, target)
    safe_print(
        T(
            f"Restored → {target} (SQLite integrity check passed)",
            f"已恢复 → {target}（SQLite 完整性检查通过）",
        )
    )


def events_prune(args: argparse.Namespace) -> None:
    from bacmap.tasks.events import EventLog

    if isinstance(args.days, bool) or args.days < 0:
        raise SystemExit(
            T(
                f"--days must be >= 0, got {args.days!r}",
                f"--days 不能为负：{args.days!r}",
            )
        )
    try:
        datetime.now(UTC) - timedelta(days=args.days)
    except OverflowError as exc:
        raise SystemExit(
            T(
                f"--days is out of range, got {args.days!r}",
                f"--days 超出有效范围：{args.days!r}",
            )
        ) from exc
    db = Path(args.home) / "tasks.sqlite"
    if not db.is_file():
        raise SystemExit(T(f"tasks.sqlite not found: {db}", f"tasks.sqlite 不存在：{db}"))
    pruned = EventLog(db).prune(older_than_days=args.days)
    if args.json:
        safe_print_json({"pruned": pruned, "days": args.days})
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


def _existing_strain_ids_ro(gom_db: Path) -> set[str]:
    if not gom_db.is_file():
        return set()
    try:
        with sqlite_session(
            gom_db, read_only=True, timeout=30.0, row_factory=False
        ) as conn:
            rows = conn.execute("SELECT strain_id FROM strain_genotype_index").fetchall()
            return {str(row[0]) for row in rows if row and row[0]}
    except sqlite3.Error:
        return set()


def _scan_reindex_candidates(home: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    results = home / "results"
    if results.is_symlink() or not results.is_dir():
        return []
    results_root = results.resolve()
    files = sorted(results.glob("*/report/*_summary.json"))
    seen: set[str] = set()
    candidates: list[tuple[str, Path, dict[str, Any]]] = []
    for path in files:
        sample_dir = path.parent.parent
        sample = sample_dir.name
        if sample == "runs" or path.name != f"{sample}_summary.json" or sample in seen:
            continue
        try:
            resolved_sample = sample_dir.resolve()
            resolved_report = path.parent.resolve()
            resolved_path = path.resolve()
        except OSError:
            continue
        if not (
            resolved_sample.is_relative_to(results_root)
            and resolved_report.is_relative_to(results_root)
            and resolved_path.is_relative_to(results_root)
        ):
            continue
        if not resolved_path.is_file():
            continue
        seen.add(sample)
        try:
            data = json.loads(resolved_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            candidates.append((sample, resolved_path, data))
    return candidates


def results_reindex(args: argparse.Namespace) -> None:
    """从现有 final summary 回填菌株特征索引（v1.10.32，历史结果兼容）。

    GOM 正常路径在 analyze 的 ingest 步骤写 ``strain_genotype_index``；旧版本/
    未经过任务层的 summary 不会进入索引，Dashboard 因此少算。此命令按 summary
    重建索引行（``object_id`` 留空、pipeline_version=summary 或 legacy），不创建
    GOM 对象、不改原始结果。已存在的菌株默认跳过，``--force`` 覆盖。
    """
    from bacmap.core.analysis.assembly_qc import summary_metrics
    from bacmap.store.catalog import library_identities, library_identity
    from bacmap.store.strain_index import StrainGenotypeIndex, _extract_genotype

    home = Path(args.home)
    candidates = _scan_reindex_candidates(home)

    gom_db = home / "gom.sqlite"
    idx: StrainGenotypeIndex | None = None
    existing_ro: set[str] = set()
    if args.dry_run:
        existing_ro = _existing_strain_ids_ro(gom_db)
    else:
        idx = StrainGenotypeIndex(gom_db)

    identities_map: dict[str, dict[str, str]] | None = None
    if candidates:
        try:
            identities_map = library_identities(home, [s for s, _, _ in candidates])
        except (OSError, ValueError, sqlite3.Error):
            identities_map = None

    inserted = skipped = failed = backfilled = 0
    backfill_mode = bool(getattr(args, "backfill_metadata", False))
    try:
        for sample, path, summary in candidates:
            existing = (
                sample in existing_ro
                if idx is None
                else idx.get_profile(sample) is not None
            )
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
                identity = (
                    identities_map[sample]
                    if identities_map is not None and sample in identities_map
                    else library_identity(home, sample)
                )
                genes = genotype["amr_genes"]
                size_raw = metrics.get("genome_size")
                contigs_raw = metrics.get("contigs")
                gc_raw = metrics.get("gc_pct")
                genome_size = (
                    size_raw
                    if isinstance(size_raw, int) and not isinstance(size_raw, bool)
                    else None
                )
                contigs = (
                    contigs_raw
                    if isinstance(contigs_raw, int) and not isinstance(contigs_raw, bool)
                    else None
                )
                gc_pct = (
                    float(gc_raw)
                    if isinstance(gc_raw, (int, float))
                    and not isinstance(gc_raw, bool)
                    and math.isfinite(float(gc_raw))
                    else None
                )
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
                if args.dry_run or idx is None:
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
        if idx is not None:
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
        safe_print_json(result, indent=2)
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
