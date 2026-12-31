"""内置算子（P1）：把现有确定性能力接入研究编排层。

只做适配与校验，不新写生信算法（ADR-20）；所有计算复用 ``bacmap.research``
既有实现，保证 CLI/Web/MCP 与 DAG 三条路径结果一致。
"""

from __future__ import annotations

import re
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from bacmap.research.models import (
    AnalysisSession,
    ResearchProfile,
    SessionStatus,
    StatResult,
)
from bacmap.research.operators.spec import (
    OperatorContext,
    OperatorError,
    PortType,
    ResourceSpec,
    operator,
)

MAX_SCRIPT_RESULT_BYTES = 1024 * 1024
_ENV_BASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*(?:@sha256:[0-9a-f]{64})?$")
_ENV_TAG_SUFFIX_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_APT_PACKAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._:-]*(?:=[A-Za-z0-9+._:~-]+)?$")
_PIP_REQUIREMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-\[\],<>=!~]*$")


def _report_data_class(ctx: OperatorContext) -> int:
    """Resolve the plan data class for report labels without a hardcoded D2."""
    if ctx.data_class is not None:
        return int(ctx.data_class)
    db_path = ctx.home / "research.sqlite"
    if not db_path.is_file():
        return 2
    from bacmap.research.dagstore import DagStore

    with DagStore(ctx.home) as store:
        run = store.get_run(ctx.task_id)
        if run is not None:
            return int(run["data_class"])
        table_id = ctx.input_artifacts.get("table", "")
        if table_id:
            artifact_class = store.artifact_data_class(table_id)
            if artifact_class is not None:
                return artifact_class
    return 2


# ---------------------------------------------------------------------------
# cohort.from_run
# ---------------------------------------------------------------------------


class CohortFromRunParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, max_length=64, description="既有分析 run 的 id")


@operator(
    name="cohort.from_run",
    version="1.0",
    doc="从既有分析 run 读取菌株集合（不重跑管线）",
    inputs={},
    outputs={"cohort": PortType.COHORT},
    params=CohortFromRunParams,
    data_class=2,
    # 读取可变的 runs.sqlite；run 记录内容变化时输入产物 id 不会变，故不缓存。
    determinism="stochastic",
    resources=ResourceSpec(cpu=1, mem_gb=1, timeout_s=60),
)
def cohort_from_run(ctx: OperatorContext) -> dict[str, Any]:
    from bacmap.research.stats import red_qc_strain_ids
    from bacmap.store import runs

    run = runs.read_run(str(ctx.params["run_id"]), ctx.home / "runs.sqlite")
    if run is None:
        raise OperatorError("not_found", f"no such run: {ctx.params['run_id']}")
    if not run.strain_ids:
        raise OperatorError("empty_cohort", f"run {run.run_id} has no strains")
    red_ids = red_qc_strain_ids(ctx.home, list(run.strain_ids))
    eligible = [sid for sid in run.strain_ids if sid not in red_ids]
    if not eligible:
        raise OperatorError(
            "empty_cohort",
            f"run {run.run_id} has no eligible strains after excluding CheckM2 red-QC genomes",
        )
    return {"cohort": {"run_id": run.run_id, "isolate_ids": eligible}}


# ---------------------------------------------------------------------------
# stats.assoc
# ---------------------------------------------------------------------------


class AssocParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gene: str = Field(min_length=1, max_length=128, description="AMR 基因名，如 blaCTX-M-15")
    test_name: str = Field(min_length=1, max_length=128, description="药敏项目，如 meropenem")


@operator(
    name="stats.assoc",
    version="1.0",
    doc="2×2 列联表关联分析（基因存在 × 表型耐药，Woolf 95% CI）",
    inputs={"cohort": PortType.COHORT},
    outputs={"table": PortType.TABLE},
    params=AssocParams,
    data_class=2,
    # 读取可变的 GOM/药敏 SQLite；输入产物 id 不能覆盖底层数据变化，故不缓存。
    determinism="stochastic",
    resources=ResourceSpec(cpu=1, mem_gb=1, timeout_s=120),
)
def stats_assoc(ctx: OperatorContext) -> dict[str, Any]:
    from bacmap.research.stats import analyze_amr_association

    cohort = ctx.inputs["cohort"]
    run_id = str(cohort.get("run_id") or "")
    if not run_id:
        raise OperatorError("invalid_input", "cohort is missing run_id")
    stat = analyze_amr_association(ctx.home, run_id, ctx.params["gene"], ctx.params["test_name"])
    return {
        "table": {
            "run_id": run_id,
            "gene": str(ctx.params["gene"]),
            "test_name": str(ctx.params["test_name"]),
            "stat": stat.model_dump(mode="json"),
        }
    }


# ---------------------------------------------------------------------------
# figure.forest
# ---------------------------------------------------------------------------


class ForestParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(default="", max_length=200)


@operator(
    name="figure.forest",
    version="1.0",
    doc="关联结果森林图（SVG，沿用既有 figure contract）",
    inputs={"table": PortType.TABLE},
    outputs={"figure": PortType.FIGURE},
    params=ForestParams,
    data_class=2,
    resources=ResourceSpec(cpu=1, mem_gb=1, timeout_s=60),
)
def figure_forest(ctx: OperatorContext) -> dict[str, Any]:
    import hashlib
    import json

    from bacmap.research.figures import build_forest_spec
    from bacmap.research.render import render_forest_svg

    table = ctx.inputs["table"]
    stat = StatResult.model_validate(table["stat"])
    data_class = _report_data_class(ctx)
    # 同一定义（run/gene/test/stat）必须得到相同的 figure_id；不能混入
    # task_id/node_id/当前时间，否则 deterministic 声明与跨任务缓存都会失真。
    identity = json.dumps(
        {
            "run_id": str(table["run_id"]),
            "gene": str(table["gene"]),
            "test_name": str(table["test_name"]),
            "stat": stat.model_dump(mode="json"),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    session_id = "dag-" + hashlib.sha256(identity.encode()).hexdigest()[:12]
    session = AnalysisSession(
        session_id=session_id,
        run_id=str(table["run_id"]),
        gene=str(table["gene"]),
        test_name=str(table["test_name"]),
        profile=ResearchProfile.RESEARCH,
        status=SessionStatus.REVIEW_REQUIRED,
        data_class=data_class,
        created_by="dag",
        created_at=stat.created_at,
        updated_at=stat.created_at,
    )
    spec = build_forest_spec(session, stat)
    if ctx.params.get("title"):
        spec = spec.model_copy(update={"title": str(ctx.params["title"])})
    svg = render_forest_svg(spec)
    return {
        "figure": {
            "format": "svg",
            "data": svg,
            "figure_id": spec.figure_id,
            "source": spec.source.model_dump(mode="json"),
        }
    }


# ---------------------------------------------------------------------------
# text.report
# ---------------------------------------------------------------------------


class ReportParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    template: str = Field(default="surveillance-zh", max_length=64)


@operator(
    name="text.report",
    version="1.0",
    doc="中文监测报告（数字槽位 + 证据绑定；不含 LLM 行文）",
    inputs={"table": PortType.TABLE, "figure": PortType.FIGURE},
    outputs={"text": PortType.TEXT},
    params=ReportParams,
    data_class=2,
    determinism="stochastic",
    # 发表门在导出路径接入（P2）；当前仅声明意图，不作为执行期门。
    approval="none",
    resources=ResourceSpec(cpu=1, mem_gb=1, timeout_s=60),
)
def text_report(ctx: OperatorContext) -> dict[str, Any]:
    from bacmap.research.numeric_audit import audit_numbers
    from bacmap.research.report_dag import render_surveillance_report

    if ctx.params.get("template") != "surveillance-zh":
        raise OperatorError(
            "unsupported_template", f"unknown report template: {ctx.params.get('template')}"
        )
    table = ctx.inputs["table"]
    stat = StatResult.model_validate(table["stat"])
    rendered = render_surveillance_report(
        run_id=str(table["run_id"]),
        gene=str(table["gene"]),
        drug=str(table["test_name"]),
        stat=stat,
        table_artifact=ctx.input_artifacts.get("table", ""),
        figure_artifact=ctx.input_artifacts.get("figure", ""),
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        data_class=_report_data_class(ctx),
    )
    violations = audit_numbers(rendered["markdown"], rendered["slots"])
    if violations:
        raise OperatorError(
            "numeric_audit_failed",
            f"numbers without provenance: {', '.join(violations[:10])}",
        )
    return {
        "text": {
            "format": "markdown",
            "template": str(ctx.params.get("template") or "surveillance-zh"),
            "markdown": rendered["markdown"],
            "slots": rendered["slots"],
            "claims": rendered["claims"],
            "audit": {"ok": True, "violations": []},
        }
    }


# ---------------------------------------------------------------------------
# script.python（P4：沙箱内任意代码）
# ---------------------------------------------------------------------------


class ScriptParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1, max_length=20_000, description="Python 脚本全文")
    objective: str = Field(default="", max_length=500)
    image: str = Field(default="docker://python:3.12-slim", max_length=200)

    @field_validator("image")
    @classmethod
    def _check_image(cls, value: str) -> str:
        return _validate_env_base(value)


def _reject_script_json_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON constant is not allowed: {value}")


def _read_script_result(sandbox: Path) -> Any:
    """Read result.json only if it is a bounded regular file inside the workspace."""
    import json
    import os
    import stat as stat_mod

    result_path = sandbox / "result.json"
    try:
        entry = result_path.lstat()
    except FileNotFoundError as exc:
        raise OperatorError(
            "missing_result", "script must write /workspace/result.json"
        ) from exc
    except OSError as exc:
        raise OperatorError(
            "invalid_result", f"result.json cannot be inspected: {exc}"
        ) from exc
    if stat_mod.S_ISLNK(entry.st_mode):
        raise OperatorError(
            "invalid_result", "result.json must be a regular file, not a symlink"
        )
    if not stat_mod.S_ISREG(entry.st_mode):
        raise OperatorError(
            "invalid_result",
            "result.json must be a regular file (FIFO/device rejected)",
        )
    sandbox_root = sandbox.resolve()
    try:
        resolved = result_path.resolve(strict=True)
    except OSError as exc:
        raise OperatorError(
            "invalid_result", f"result.json cannot be resolved: {exc}"
        ) from exc
    if not resolved.is_relative_to(sandbox_root):
        raise OperatorError("invalid_result", "result.json escapes the sandbox workspace")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(result_path, flags)
    except OSError as exc:
        raise OperatorError(
            "invalid_result", f"result.json cannot be opened safely: {exc}"
        ) from exc
    try:
        file_stat = os.fstat(fd)
        if not stat_mod.S_ISREG(file_stat.st_mode):
            raise OperatorError(
                "invalid_result", "result.json must be a regular file"
            )
        if file_stat.st_size > MAX_SCRIPT_RESULT_BYTES:
            raise OperatorError(
                "invalid_result",
                f"result.json exceeds {MAX_SCRIPT_RESULT_BYTES} bytes",
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_SCRIPT_RESULT_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_SCRIPT_RESULT_BYTES:
        raise OperatorError(
            "invalid_result", f"result.json exceeds {MAX_SCRIPT_RESULT_BYTES} bytes"
        )
    try:
        return json.loads(
            raw.decode("utf-8"), parse_constant=_reject_script_json_constant
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise OperatorError(
            "invalid_result", f"result.json is not valid JSON: {exc}"
        ) from exc


def _validated_env_image(env_payload: Any) -> tuple[str, str]:
    """Return (digest-pinned image ref, digest) from an env.build artifact."""
    if not isinstance(env_payload, dict):
        raise OperatorError("invalid_env", "env input must be an env.build artifact object")
    pinned = env_payload.get("image")
    digest = env_payload.get("digest")
    tag = env_payload.get("tag")
    if (
        not isinstance(pinned, str)
        or "@sha256:" not in pinned
        or not isinstance(digest, str)
        or not digest.startswith("sha256:")
        or not re.fullmatch(r"[0-9a-f]{8,64}", digest[len("sha256:") :])
        or not pinned.endswith("@" + digest)
    ):
        raise OperatorError(
            "invalid_env",
            "env input must carry a digest-pinned image (tag@sha256:<digest>);"
            " mutable bare tags are rejected",
        )
    pinned_tag = pinned[: -(len(digest) + 1)]
    if not pinned_tag.startswith("bacmap-env:") or not _ENV_TAG_SUFFIX_RE.fullmatch(
        pinned_tag[len("bacmap-env:") :]
    ):
        raise OperatorError(
            "invalid_env",
            "env input image must use a valid 'bacmap-env:<tag>' name",
        )
    if tag is not None and (not isinstance(tag, str) or tag != pinned_tag):
        raise OperatorError(
            "invalid_env",
            "env input tag must match the pinned 'bacmap-env:' image name",
        )
    return pinned, digest


@operator(
    name="script.python",
    version="1.0",
    doc=(
        "在无网络沙箱内执行 Python 脚本；脚本读取 /workspace/inputs/data.json，"
        "必须把 JSON 结果写入 /workspace/result.json"
    ),
    inputs={"data": PortType.ARTIFACT, "env": PortType.ENV},
    optional_inputs=("data", "env"),
    outputs={"result": PortType.ARTIFACT, "log": PortType.TEXT},
    params=ScriptParams,
    data_class=3,
    approval="code",
    determinism="stochastic",
    resources=ResourceSpec(cpu=1, mem_gb=4, timeout_s=3600),
)
def script_python(ctx: OperatorContext) -> dict[str, Any]:
    import json
    import shutil

    from bacmap.research.operators.spec import SandboxRequest

    if ctx.runner is None:
        raise OperatorError("sandbox_unavailable", "no sandbox runner in this context")
    sandbox = ctx.workdir / "sandbox"
    # 复用节点工作区重跑时，旧的 result.json/inputs/data.json 不能冒充本次结果。
    if sandbox.exists():
        shutil.rmtree(sandbox)
    sandbox.mkdir(parents=True, exist_ok=True)
    (sandbox / "analysis.py").write_text(str(ctx.params["code"]), encoding="utf-8")
    data = ctx.inputs.get("data")
    if data is not None:
        inputs_dir = sandbox / "inputs"
        inputs_dir.mkdir(exist_ok=True)
        (inputs_dir / "data.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    image = str(ctx.params["image"])
    env_digest = ""
    env = ctx.inputs.get("env")
    if env is not None:
        image, env_digest = _validated_env_image(env)
    result = ctx.runner(
        SandboxRequest(
            kind="run",
            image=image,
            command=("python", "/workspace/analysis.py"),
            workspace=sandbox,
            timeout_s=3600,
            cpu=2,
            mem_gb=4,
        )
    )
    log = {
        "stdout": result.stdout[-4000:],
        "stderr": result.stderr[-2000:],
        "backend": result.backend,
        "returncode": result.returncode,
        "env_digest": env_digest,
        "image": image,
    }
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-500:]
        raise OperatorError("sandbox_failed", f"script exited {result.returncode}: {detail}")
    payload = _read_script_result(sandbox)
    return {"result": payload, "log": log}


# ---------------------------------------------------------------------------
# env.build（P4：镜像构建；唯一允许联网的执行路径）
# ---------------------------------------------------------------------------


def _validate_env_base(base: str) -> str:
    from bacmap.research.config import validate_image_base

    value = str(base)
    if (
        not value
        or value != value.strip()
        or len(value) > 200
        or ".." in value
    ):
        raise ValueError(f"invalid env.build base image reference: {base!r}")
    return validate_image_base(value)


def _validate_apt_packages(values: list[str]) -> list[str]:
    if len(values) > 100:
        raise ValueError("env.build apt package list exceeds 100 entries")
    validated: list[str] = []
    for raw in values:
        item = str(raw)
        if not item or len(item) > 200 or not _APT_PACKAGE_RE.fullmatch(item):
            raise ValueError(f"invalid env.build apt package: {raw!r}")
        validated.append(item)
    return validated


def _validate_pip_specs(values: list[str]) -> list[str]:
    if len(values) > 100:
        raise ValueError("env.build pip package list exceeds 100 entries")
    validated: list[str] = []
    for raw in values:
        item = str(raw)
        if not item or len(item) > 200 or not _PIP_REQUIREMENT_RE.fullmatch(item):
            raise ValueError(f"invalid env.build pip requirement: {raw!r}")
        validated.append(item)
    return validated


def _validate_http_url(value: str, label: str) -> str:
    from bacmap.research.config import validate_http_url

    text = str(value)
    if len(text) > 500:
        raise ValueError(f"invalid env.build {label}: {value!r}")
    return validate_http_url(text, f"env.build {label}")


def _validate_env_tag(tag: str, digest: str) -> str:
    if not tag:
        return f"bacmap-env:{digest}"
    if not tag.startswith("bacmap-env:"):
        raise ValueError(
            f"env.build tag must be in the 'bacmap-env:' namespace: {tag!r}"
        )
    suffix = tag[len("bacmap-env:") :]
    if not _ENV_TAG_SUFFIX_RE.fullmatch(suffix):
        raise ValueError(f"invalid env.build tag: {tag!r}")
    if suffix != digest and not suffix.startswith(f"{digest}-"):
        raise ValueError(
            "env.build tag must be digest-bound to the rendered Dockerfile"
            f" (bacmap-env:{digest}...): {tag!r}"
        )
    return tag


class EnvBuildParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base: str = Field(default="python:3.12-slim", max_length=200)
    apt: list[str] = Field(default_factory=list, max_length=100)
    pip: list[str] = Field(default_factory=list, max_length=100)
    script: str = Field(default="", max_length=20_000)
    tag: str = Field(default="", max_length=120)

    @field_validator("base")
    @classmethod
    def _validate_base(cls, value: str) -> str:
        return _validate_env_base(value)

    @field_validator("apt")
    @classmethod
    def _validate_apt(cls, value: list[str]) -> list[str]:
        return _validate_apt_packages(value)

    @field_validator("pip")
    @classmethod
    def _validate_pip(cls, value: list[str]) -> list[str]:
        return _validate_pip_specs(value)

    @field_validator("tag")
    @classmethod
    def _validate_tag_namespace(cls, value: str) -> str:
        if not value:
            return value
        if not value.startswith("bacmap-env:"):
            raise ValueError(
                f"env.build tag must be in the 'bacmap-env:' namespace: {value!r}"
            )
        suffix = value[len("bacmap-env:") :]
        if not _ENV_TAG_SUFFIX_RE.fullmatch(suffix):
            raise ValueError(f"invalid env.build tag: {value!r}")
        return value


def render_env_dockerfile(params: dict[str, Any], *, proxy: str = "", pypi: str = "") -> str:
    """确定性渲染 Dockerfile（相同输入 → 相同文本 → 相同 tag）。"""
    parsed = EnvBuildParams.model_validate(params)
    base = parsed.base
    if base.startswith("docker://"):
        base = base[len("docker://") :]
    if pypi:
        _validate_http_url(pypi, "pypi mirror")
    if proxy:
        _validate_http_url(proxy, "proxy")
    lines = [f"FROM {base}"]
    env_pairs: list[str] = []
    if pypi:
        env_pairs.append(f"PIP_INDEX_URL={pypi}")
    if proxy:
        env_pairs.extend([f"HTTP_PROXY={proxy}", f"HTTPS_PROXY={proxy}"])
    if env_pairs:
        lines.append("ENV " + " ".join(env_pairs))
    apt = parsed.apt
    if apt:
        lines.append(
            "RUN apt-get update && apt-get install -y --no-install-recommends "
            + " ".join(shlex.quote(pkg) for pkg in apt)
            + " && rm -rf /var/lib/apt/lists/*"
        )
    pip = parsed.pip
    if pip:
        lines.append(
            "RUN pip install --no-cache-dir "
            + " ".join(shlex.quote(req) for req in pip)
        )
    if parsed.script:
        import hashlib

        script_sha = hashlib.sha256(parsed.script.encode("utf-8")).hexdigest()
        lines.append(f"# setup.sh sha256={script_sha}")
        lines.append("COPY setup.sh /tmp/setup.sh")
        lines.append("RUN bash /tmp/setup.sh")
    return "\n".join(lines) + "\n"


@operator(
    name="env.build",
    version="1.0",
    doc=(
        "按白名单镜像源构建不可变分析镜像（Podman）；产物为镜像 tag + digest，"
        "供 script.* 节点引用"
    ),
    inputs={},
    outputs={"env": PortType.ENV},
    params=EnvBuildParams,
    data_class=0,
    approval="code",
    determinism="stochastic",
    resources=ResourceSpec(cpu=2, mem_gb=8, timeout_s=3600),
)
def env_build(ctx: OperatorContext) -> dict[str, Any]:
    import hashlib

    from bacmap.research.config import load_research_config
    from bacmap.research.operators.spec import SandboxRequest

    try:
        parsed = EnvBuildParams.model_validate(ctx.params)
    except ValidationError as exc:
        raise OperatorError("invalid_params", f"invalid env.build params: {exc}") from exc
    try:
        config = load_research_config(ctx.home)
    except ValueError as exc:
        message = str(exc)
        code = (
            "invalid_mirror"
            if ("mirror" in message.lower() or "proxy" in message.lower())
            else "invalid_config"
        )
        raise OperatorError(code, message) from exc
    if not config.env.allow_network:
        raise OperatorError(
            "network_disabled",
            "image build needs network; set [research.env] allow_network = true",
        )
    if not config.env.mirrors:
        raise OperatorError(
            "no_mirrors",
            "image build needs a mirror allowlist; set [research.env] mirrors = [...]",
        )
    if ctx.runner is None:
        raise OperatorError("sandbox_unavailable", "no sandbox runner in this context")

    mirrors = list(config.env.mirrors)
    try:
        for mirror in mirrors:
            _validate_http_url(mirror, "mirror")
        if config.env.proxy:
            _validate_http_url(config.env.proxy, "proxy")
    except ValueError as exc:
        raise OperatorError("invalid_mirror", str(exc)) from exc

    pypi = next((m for m in mirrors if "pypi" in m.lower()), "")
    try:
        dockerfile = render_env_dockerfile(
            parsed.model_dump(), proxy=config.env.proxy, pypi=pypi
        )
    except ValueError as exc:
        raise OperatorError("invalid_params", str(exc)) from exc
    digest = hashlib.sha256(dockerfile.encode()).hexdigest()[:12]
    try:
        tag = _validate_env_tag(parsed.tag, digest)
    except ValueError as exc:
        raise OperatorError("invalid_tag", str(exc)) from exc
    import shutil

    workdir = ctx.workdir / "build"
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    if parsed.script:
        (workdir / "setup.sh").write_text(parsed.script, encoding="utf-8")

    result = ctx.runner(
        SandboxRequest(
            kind="build",
            workspace=workdir,
            dockerfile=dockerfile,
            tag=tag,
            network=True,
            timeout_s=3600,
            cpu=2,
            mem_gb=8,
        )
    )
    image_id = str(result.image_id or "").strip()
    if result.returncode != 0 or not image_id:
        detail = (result.stderr or result.stdout or "").strip()[-500:]
        raise OperatorError(
            "build_failed",
            f"podman build exited {result.returncode}: {detail or 'no image id'}",
        )
    digest_ref = (
        image_id if image_id.startswith("sha256:") else f"sha256:{image_id}"
    ).lower()
    if not re.fullmatch(r"sha256:[0-9a-f]{8,64}", digest_ref):
        raise OperatorError(
            "build_failed", f"invalid image digest from builder: {image_id!r}"
        )
    return {
        "env": {
            "image": f"{tag}@{digest_ref}",
            "tag": tag,
            "digest": digest_ref,
            "dockerfile": dockerfile,
            "mirrors": mirrors,
            "built_by": f"dag:{ctx.task_id}",
        }
    }


# ---------------------------------------------------------------------------
# text.manuscript（P5：英文 IMRAD 稿）
# ---------------------------------------------------------------------------


class ManuscriptParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    template: str = Field(default="imrad-en", max_length=64)
    title: str = Field(default="", max_length=300)


@operator(
    name="text.manuscript",
    version="1.0",
    doc="英文 IMRAD 稿（数据成文；不含文献引用；数字经审计门）",
    inputs={"table": PortType.TABLE, "figure": PortType.FIGURE},
    optional_inputs=("figure",),
    outputs={"text": PortType.TEXT},
    params=ManuscriptParams,
    data_class=2,
    determinism="stochastic",
    resources=ResourceSpec(cpu=1, mem_gb=1, timeout_s=60),
)
def text_manuscript(ctx: OperatorContext) -> dict[str, Any]:
    from bacmap.research.numeric_audit import audit_numbers
    from bacmap.research.report_dag import render_imrad_manuscript

    if ctx.params.get("template") != "imrad-en":
        raise OperatorError(
            "unsupported_template",
            f"unknown manuscript template: {ctx.params.get('template')}",
        )
    table = ctx.inputs["table"]
    stat = StatResult.model_validate(table["stat"])
    rendered = render_imrad_manuscript(
        run_id=str(table["run_id"]),
        gene=str(table["gene"]),
        drug=str(table["test_name"]),
        stat=stat,
        table_artifact=ctx.input_artifacts.get("table", ""),
        figure_artifact=ctx.input_artifacts.get("figure", ""),
        title=str(ctx.params.get("title") or ""),
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        data_class=_report_data_class(ctx),
    )
    violations = audit_numbers(rendered["markdown"], rendered["slots"])
    if violations:
        raise OperatorError(
            "numeric_audit_failed",
            f"numbers without provenance: {', '.join(violations[:10])}",
        )
    return {
        "text": {
            "format": "markdown",
            "template": "imrad-en",
            "markdown": rendered["markdown"],
            "slots": rendered["slots"],
            "claims": rendered["claims"],
            "audit": {"ok": True, "violations": []},
        }
    }
