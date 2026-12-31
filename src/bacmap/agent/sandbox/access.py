"""沙箱访问面构建（A+D）：只读挂载 + 与真实后端一致的 context。

- 容器后端（apptainer/podman）：数据只读挂载到**稳定 guest 路径**
  （results → ``/data/results``、GOM → ``/data/gom.sqlite``、数据集 → ``/input/<id>``），
  ``context.json`` 给 guest 路径。
- 直通后端（无沙箱且 ``BACMAP_ALLOW_UNSANDBOXED=1``，仅开发）：不挂载，
  ``context.json`` 给宿主路径（均为 resolve 后的绝对路径）。
- unavailable 后端：不返回任何宿主路径。
- fs_scope 由 ``SandboxSpec.allowed_readonly_roots`` 强制：只读挂载的宿主路径
  必须落在允许根内（results / GOM / 已登记数据集 / 角色读范围）。

另提供 ``validate_input_path(s)`` 作为 mine 外部输入路径准入助手
（tasks/engine 应在 DatasetRegistry.register 前调用；管理员允许根通过
``allowed_roots`` 传入，默认拒绝敏感系统路径/特殊文件/符号链接逃逸/超限目录）。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path

from bacmap.store.datasets import Dataset
from bacmap.store.schema import read_schema_snapshot

_CONTAINER_BACKENDS = {"apptainer", "podman"}

# 拒绝的宿主敏感根（精确命中或位于其下）。/tmp 不拒绝；/home 本身拒绝但子目录
# 由管理员 allowlist/显式数据根放行（避免把整个 home 挂进沙箱）。
_SENSITIVE_SYSTEM_ROOTS = tuple(
    Path(p)
    for p in (
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/lib",
        "/lib64",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/sys",
        "/usr",
        "/var",
    )
)
_SENSITIVE_COMPONENTS = frozenset(
    {".ssh", ".gnupg", ".aws", ".kube", ".docker", ".password-store"}
)

PROTECTED_HOME_DIRS = frozenset(
    {
        "data",
        "config",
        "imports",
        "uploads",
        "research",
        "backups",
        "workflows",
        "auth",
        "chat",
        "logs",
        "workspaces",
    }
)
PROTECTED_HOME_FILES = frozenset(
    {
        "personal.json",
        "config.toml",
        "config.local.yaml",
        "runs.sqlite",
        "tasks.sqlite",
        "gom.sqlite",
        "dbos.sqlite",
        "baseline.sqlite",
    }
)
_PROTECTED_DB_SUFFIXES = (".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".db")


class InputPathError(ValueError):
    """外部输入路径未通过沙箱准入检查。"""


def reject_protected_home_path(resolved: Path, home: Path) -> None:
    """Reject paths pointing at, containing, or inside protected areas of a bacmap home."""
    resolved_path = Path(resolved).resolve()
    home_root = Path(home).resolve()
    if resolved_path == home_root or home_root.is_relative_to(resolved_path):
        raise InputPathError(
            f"refusing path pointing at or containing protected bacmap home: {resolved_path}"
        )
    if resolved_path.is_relative_to(home_root):
        rel = resolved_path.relative_to(home_root)
        name_low = rel.name.lower()
        if (
            not rel.parts
            or rel.parts[0] in PROTECTED_HOME_DIRS
            or rel.name in PROTECTED_HOME_FILES
            or ".sqlite" in name_low
            or name_low.endswith(_PROTECTED_DB_SUFFIXES)
        ):
            raise InputPathError(
                f"refusing path inside protected bacmap home area: {resolved_path}"
            )


def _is_within(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _reject_sensitive(resolved: Path) -> None:
    if resolved == Path(resolved.anchor):
        raise InputPathError(f"refusing filesystem root as sandbox input: {resolved}")
    try:
        home = Path.home().resolve()
    except OSError:  # pragma: no cover - 极简环境
        home = None
    if home is not None and (resolved == home or resolved in home.parents):
        raise InputPathError(f"refusing home/ancestor as sandbox input: {resolved}")
    if _is_within(resolved, _SENSITIVE_SYSTEM_ROOTS):
        raise InputPathError(f"refusing sensitive system path as sandbox input: {resolved}")
    parts = {p.lower() for p in resolved.parts}
    if parts & _SENSITIVE_COMPONENTS:
        raise InputPathError(f"refusing sensitive credential path as sandbox input: {resolved}")


def validate_input_path(
    path: str | Path,
    *,
    allowed_roots: Iterable[Path | str] | None = None,
    max_files: int = 10_000,
    max_total_bytes: int = 100 * 1024 * 1024 * 1024,
    max_depth: int = 32,
) -> Path:
    """Validate one external input path before registering/mounting it.

    Rules (fail-closed):
    - must be an absolute path without control characters;
    - symlinks are resolved, and the resolved target must stay inside
      ``allowed_roots`` when configured (prevents symlink escape);
    - reject filesystem root, home/ancestors, sensitive system/credential paths;
    - only regular files or directories (no devices/fifos/sockets);
    - bounded recursive scan: file count, total bytes, depth, and nested
      symlinks must stay inside the input root.
    """
    raw = str(path) if isinstance(path, (str, Path)) else ""
    if not raw or any(ord(ch) < 32 for ch in raw):
        raise InputPathError(f"invalid sandbox input path: {path!r}")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise InputPathError(f"sandbox input path must be absolute: {raw!r}")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise InputPathError(f"sandbox input path unavailable: {raw!r} ({exc})") from exc

    roots: tuple[Path, ...] = ()
    if allowed_roots is not None:
        roots = tuple(Path(r).expanduser().resolve() for r in allowed_roots)
        if not roots or not _is_within(resolved, roots):
            raise InputPathError(
                f"sandbox input path is outside allowed roots: {resolved}"
            )
    _reject_sensitive(resolved)

    try:
        st = resolved.stat()
    except OSError as exc:
        raise InputPathError(f"cannot stat sandbox input path {resolved}: {exc}") from exc
    if stat.S_ISREG(st.st_mode):
        if st.st_size > max_total_bytes:
            raise InputPathError(f"sandbox input file exceeds size limit: {resolved}")
        return resolved
    if not stat.S_ISDIR(st.st_mode):
        raise InputPathError(
            "sandbox input must be a regular file or directory "
            f"(not device/fifo/socket): {resolved}"
        )
    _scan_input_directory(
        resolved,
        max_files=max_files,
        max_total_bytes=max_total_bytes,
        max_depth=max_depth,
    )
    return resolved


def _scan_input_entry(
    entry: os.DirEntry[str],
    root: Path,
    depth: int,
    stack: list[tuple[Path, int]],
) -> tuple[int, int, int]:
    """Validate one directory entry; return ``(file_count, non_file_count, total_bytes)``."""
    entry_path = Path(entry.path)
    if entry.name.lower() in _SENSITIVE_COMPONENTS:
        raise InputPathError(
            f"refusing sensitive credential path in sandbox input: {entry_path}"
        )
    try:
        lst = entry.stat(follow_symlinks=False)
    except OSError as exc:
        raise InputPathError(
            f"cannot stat sandbox input entry {entry_path}: {exc}"
        ) from exc
    if stat.S_ISLNK(lst.st_mode):
        try:
            target = entry_path.resolve(strict=True)
            target_st = target.stat()
        except (OSError, RuntimeError) as exc:
            raise InputPathError(
                f"broken/unsafe symlink in sandbox input: {entry_path}"
            ) from exc
        if not _is_within(target, (root,)):
            raise InputPathError(
                f"symlink escapes sandbox input root: {entry_path} -> {target}"
            )
        _reject_sensitive(target)
        if not (stat.S_ISREG(target_st.st_mode) or stat.S_ISDIR(target_st.st_mode)):
            raise InputPathError(
                f"symlink points to special file in sandbox input: {entry_path} -> {target}"
            )
        return 0, 1, 0
    if stat.S_ISDIR(lst.st_mode):
        stack.append((entry_path, depth + 1))
        return 0, 1, 0
    if not stat.S_ISREG(lst.st_mode):
        raise InputPathError(
            f"special file in sandbox input directory is refused: {entry_path}"
        )
    return 1, 0, int(lst.st_size)


def _scan_input_directory(
    root: Path, *, max_files: int, max_total_bytes: int, max_depth: int
) -> None:
    count = 0
    non_file_count = 0
    total = 0
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        if depth > max_depth:
            raise InputPathError(
                f"sandbox input directory depth exceeds {max_depth}: {root}"
            )
        try:
            with os.scandir(directory) as scanner:
                for entry in scanner:
                    files, non_files, size = _scan_input_entry(entry, root, depth, stack)
                    count += files
                    non_file_count += non_files
                    total += size
                    if count > max_files:
                        raise InputPathError(
                            f"sandbox input directory exceeds {max_files} files: {root}"
                        )
                    if non_file_count > max_files:
                        raise InputPathError(
                            f"sandbox input directory exceeds {max_files} "
                            f"directory/symlink entries: {root}"
                        )
                    if total > max_total_bytes:
                        raise InputPathError(
                            f"sandbox input directory exceeds size limit: {root}"
                        )
        except OSError as exc:
            raise InputPathError(
                f"cannot scan sandbox input directory {directory}: {exc}"
            ) from exc


def validate_input_paths(
    paths: Iterable[str | Path],
    *,
    allowed_roots: Iterable[Path | str] | None = None,
    max_files: int = 10_000,
    max_total_bytes: int = 100 * 1024 * 1024 * 1024,
    max_depth: int = 32,
) -> list[Path]:
    """Validate every input path (see :func:`validate_input_path`)."""
    return [
        validate_input_path(
            path,
            allowed_roots=allowed_roots,
            max_files=max_files,
            max_total_bytes=max_total_bytes,
            max_depth=max_depth,
        )
        for path in paths
    ]


def build_access(
    backend: str,
    *,
    results_dir: Path,
    gom_db: Path,
    datasets: list[Dataset],
) -> tuple[dict[str, str], dict]:
    """返回 ``(readonly_mounts, context)``；context 内路径与后端一致（全部 resolved）。"""
    results = Path(results_dir).expanduser().resolve()
    gom = Path(gom_db).expanduser().resolve()
    mounts: dict[str, str] = {}
    if backend in _CONTAINER_BACKENDS:
        ctx: dict = {"backend": backend, "datasets": {}}
        # 一个 input_paths 恰好指向 home/results（或 gom.sqlite），或多个数据集
        # 解析到同一宿主路径时，宿主路径同 key 会覆盖既有挂载把先前的 guest 路径
        # 挤掉。经 canonical 复用到已挂载的规范 guest 路径，确保 context 中每个路径
        # 在容器内都真实可读。
        canonical: dict[str, str] = {}
        if results.is_dir():
            mounts[str(results)] = "/data/results"
            ctx["results_dir"] = "/data/results"
            canonical[str(results)] = "/data/results"
        if gom.is_file():
            mounts[str(gom)] = "/data/gom.sqlite"
            ctx["gom_db"] = "/data/gom.sqlite"
            canonical[str(gom)] = "/data/gom.sqlite"
        for ds in datasets:
            ds_path = str(Path(ds.resolved_path).expanduser().resolve())
            guest = canonical.get(ds_path)
            if guest is None:
                mounts[ds_path] = ds.mount_guest
                guest = ds.mount_guest
                canonical[ds_path] = guest
            ctx["datasets"][ds.dataset_id] = guest
    elif backend == "direct":
        ctx = {"backend": backend, "datasets": {}}
        ctx["results_dir"] = str(results)
        if gom.is_file():
            ctx["gom_db"] = str(gom)
        for ds in datasets:
            ctx["datasets"][ds.dataset_id] = str(
                Path(ds.resolved_path).expanduser().resolve()
            )
    elif backend == "unavailable":
        # No sandbox can start; never leak host absolute paths into context.json.
        return {}, {"backend": backend, "datasets": {}}
    else:
        raise ValueError(f"unsupported sandbox backend: {backend!r}")
    schema = read_schema_snapshot(gom)
    if schema:
        # 脚本先查 schema/真实取值，再决定查询与分列，避免把样本 ID 格式等假设写死。
        ctx["schema"] = {"gom.sqlite": schema}
    return mounts, ctx


def allowed_roots(
    *, results_dir: Path, gom_db: Path, datasets: list[Dataset]
) -> tuple[Path, ...]:
    """只读挂载的允许根（fs_scope 白名单，供 SandboxSpec 校验）。"""
    roots = [
        Path(results_dir).expanduser().resolve(),
        Path(gom_db).expanduser().resolve(),
        *(Path(ds.resolved_path).expanduser().resolve() for ds in datasets),
    ]
    return tuple(roots)


def role_allowed_roots(
    role: str,
    *,
    results_dir: Path,
    gom_db: Path,
    workspace: Path | None = None,
    extra_placeholders: dict[str, Path | str] | None = None,
    mode: str = "read",
) -> tuple[Path, ...]:
    """Resolve one role fs_scope mode (default read) for sandbox access.

    Only the requested mode is resolved, so roles with write placeholders not
    relevant to sandbox read access (curator/literature) resolve cleanly.
    """
    from bacmap.agent import roledef

    placeholders: dict[str, Path | str] = {
        "GOM_EXPORT": Path(gom_db).expanduser().resolve(),
        "RESULTS_EXPORT": Path(results_dir).expanduser().resolve(),
    }
    if workspace is not None:
        placeholders["TASK_WORKSPACE"] = Path(workspace).expanduser().resolve()
    if extra_placeholders:
        placeholders.update(extra_placeholders)
    resolved = roledef.load_role_def(role).resolve_fs_scope(placeholders, mode=mode)
    return resolved.get(mode, ())
