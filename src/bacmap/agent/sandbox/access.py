"""沙箱访问面构建（A+D）：只读挂载 + 与真实后端一致的 context。

- 容器后端（apptainer/podman）：数据只读挂载到**稳定 guest 路径**
  （results → ``/data/results``、GOM → ``/data/gom.sqlite``、数据集 → ``/input/<id>``），
  ``context.json`` 给 guest 路径。
- 直通后端（无沙箱且 ``BACMAP_ALLOW_UNSANDBOXED=1``，仅开发）：不挂载，
  ``context.json`` 给宿主路径。
- fs_scope 由 ``SandboxSpec.allowed_readonly_roots`` 强制：只读挂载的宿主路径
  必须落在允许根内（results / GOM / 已登记数据集）。
"""

from __future__ import annotations

from pathlib import Path

from bacmap.store.datasets import Dataset
from bacmap.store.schema import read_schema_snapshot

_CONTAINER_BACKENDS = {"apptainer", "podman"}


def build_access(
    backend: str,
    *,
    results_dir: Path,
    gom_db: Path,
    datasets: list[Dataset],
) -> tuple[dict[str, str], dict]:
    """返回 ``(readonly_mounts, context)``；context 内路径与后端一致。"""
    results = Path(results_dir).resolve()
    gom = Path(gom_db).resolve()
    mounts: dict[str, str] = {}
    if backend in _CONTAINER_BACKENDS:
        ctx: dict = {"backend": backend, "datasets": {}}
        if results.is_dir():
            mounts[str(results)] = "/data/results"
            ctx["results_dir"] = "/data/results"
        if gom.is_file():
            mounts[str(gom)] = "/data/gom.sqlite"
            ctx["gom_db"] = "/data/gom.sqlite"
        # 一个 input_paths 恰好指向 home/results（或 gom.sqlite）时，宿主路径同 key
        # 会覆盖上面的规范挂载、把 /data/results 挤掉（v1.4.40 前的实测坑）。
        # 该数据经规范 guest 路径已可读，登记到 context 指向真实路径即可。
        canonical = {str(results): "/data/results", str(gom): "/data/gom.sqlite"}
        for ds in datasets:
            ds_path = str(Path(ds.resolved_path).resolve())
            guest = canonical.get(ds_path)
            if guest is None:
                mounts[ds_path] = ds.mount_guest
                guest = ds.mount_guest
            ctx["datasets"][ds.dataset_id] = guest
    elif backend == "direct":
        ctx = {"backend": backend, "datasets": {}}
        ctx["results_dir"] = str(results)
        if gom.is_file():
            ctx["gom_db"] = str(gom)
        for ds in datasets:
            ctx["datasets"][ds.dataset_id] = str(Path(ds.resolved_path).resolve())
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
        Path(results_dir).resolve(),
        Path(gom_db).resolve(),
        *(Path(ds.resolved_path).resolve() for ds in datasets),
    ]
    return tuple(roots)


def role_allowed_roots(
    role: str,
    *,
    results_dir: Path,
    gom_db: Path,
    workspace: Path | None = None,
    extra_placeholders: dict[str, Path | str] | None = None,
) -> tuple[Path, ...]:
    """Resolve a role's fs_scope read roots (``${GOM_EXPORT}`` etc.) for sandbox access."""
    from bacmap.agent import roledef

    placeholders: dict[str, Path | str] = {
        "GOM_EXPORT": Path(gom_db).resolve(),
        "RESULTS_EXPORT": Path(results_dir).resolve(),
    }
    if workspace is not None:
        placeholders["TASK_WORKSPACE"] = Path(workspace).resolve()
    if extra_placeholders:
        placeholders.update(extra_placeholders)
    resolved = roledef.load_role_def(role).resolve_fs_scope(placeholders)
    return resolved.get("read", ())
