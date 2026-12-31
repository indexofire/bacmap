# 数据库/参考基因组预检（v1.10.38）：只检查，不下载。
# 引擎在任务提交/工作流入口已做同一预检；此规则是直接 `snakemake` 的兜底。

import os
from pathlib import Path


def _preflight_inputs(wc=None):
    """Files/directories whose change must invalidate the preflight marker."""
    candidates = [
        _CONFIG_TEMPLATE,
        _CONFIG_LOCAL,
        _SAMPLES_FILE,
    ]
    request_manifest = WORKDIR / ".bacmap_request.json"
    if request_manifest.is_file():
        candidates.append(request_manifest)
    pipeline_manifest_raw = str(os.environ.get("BACMAP_PIPELINE_MANIFEST") or "").strip()
    if pipeline_manifest_raw:
        pm_path = Path(pipeline_manifest_raw).expanduser()
        if not pm_path.is_file() and not pm_path.is_absolute():
            pm_path = PROJECT_ROOT / pm_path
        if pm_path.is_file():
            candidates.append(pm_path)
    try:
        if TOOL_SELECTION_PATH.is_file():
            candidates.append(TOOL_SELECTION_PATH)
        if TOOL_SELECTION_PATH.parent.is_dir():
            candidates.append(TOOL_SELECTION_PATH.parent)
    except OSError:
        pass
    refs_raw = os.environ.get("BACMAP_REFS_DIR", "")
    roots = [PROJECT_ROOT / "refs", PROJECT_ROOT / "data" / "db" / "amrfinderplus"]
    if refs_raw:
        refs = Path(refs_raw).expanduser()
        roots.append(refs if refs.is_absolute() else PROJECT_ROOT / refs)
    for env_name in ("GMLST_CACHE_DIR", "GSPEC_DATADIR"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            roots.append(Path(raw).expanduser())
    # Database cache layout mirrors resource preflight (provider/<scheme>);
    # parent directories catch a removed/replaced DB root too.
    for root in roots:
        if root.exists():
            candidates.append(root)
        if root.parent.exists():
            candidates.append(root.parent)
    seen = set()
    out = []
    for path in candidates:
        text = str(path)
        if text not in seen and Path(path).exists():
            seen.add(text)
            out.append(text)
    return out


rule database_preflight:
    input:
        _preflight_inputs
    output:
        str(WORKDIR) + "/.database_preflight.json"
    params:
        home=str(PROJECT_ROOT),
        workdir=str(WORKDIR),
        samples=" ".join(SAMPLES),
        samples_file=str(_SAMPLES_FILE),
    resources: mem_mb=_mem_mb("default_mb")
    script:
        "../scripts/preflight_databases.py"
