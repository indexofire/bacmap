"""gvixb 的只读结果适配器。

只消费 bacmap 已生成的结果，不在 Web 层执行生信分析。历史运行始终读取
``results/runs/<task_id>`` 的物理目录；样本页的“最新结果”入口是单独、明确的
latest scope，不会被历史运行接口复用。
"""

from __future__ import annotations

import contextlib
import gzip
import json
import math
import os
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field

from bacmap.core.utils import parse_abricate_tsv, parse_gspec_report, parse_mlst
from bacmap.interfaces.views import run_detail
from bacmap.store.results_layout import run_results_dir
from bacmap.tasks.spec import TaskId, TaskState, TaskType
from bacmap.tools._common import _validate_sample_id

_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MAX_JSON_BYTES = 24 * 1024 * 1024
_MAX_SEQUENCE_PAYLOAD_BP = 12_000_000
_MAX_FASTA_BYTES = 64 * 1024 * 1024
_MAX_TABLE_BYTES = 96 * 1024 * 1024
_MAX_ASSEMBLY_BP = 50_000_000
_MAX_CONTIGS = 10_000
_MAX_ANNOTATED_FEATURES = 20_000
_TRACK_WINDOW = 1_000
_READ_CHUNK = 1 << 20
_GFF_KINDS = {"CDS", "tRNA", "rRNA", "tmRNA", "ncRNA", "sorf", "pseudogene"}

# gvixb.phylogeny/v2 SNP 树元数据白名单：只放行流行病学字段；直接身份字段
# （patient_*、symptoms、onset_date、hospital 等 D4 键）永不进入载荷。
_TREE_STRAIN_META_KEYS = frozenset({
    "isolation_date", "collection_date", "province", "city", "district",
    "sample_source", "sample_type", "food_category", "food_name", "outbreak_id",
})
_MST_META_KEYS = _TREE_STRAIN_META_KEYS | frozenset({
    "scheme", "ST", "st", "species", "serotype", "mlst", "clade", "cluster",
    "country", "region", "year", "source",
})
_TREE_META_MISSING = {"", "N/A", "-", "NA"}
_TREE_DATE_RE = re.compile(r"^\d{4}(-\d{2}(-\d{2})?)?$")
_TREE_SUPPORT_RE = re.compile(r"\)(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)")


class GvixbModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, allow_inf_nan=False)


class GvixbLink(GvixbModel):
    id: str
    kind: Literal["genome", "tree", "mst", "circle"]
    label: str
    context: str
    url: str
    data_url: str


class GvixbManifest(GvixbModel):
    schema_id: Literal["gvixb.manifest/v1"] = Field(default="gvixb.manifest/v1", alias="schema")
    run_id: str
    views: list[GvixbLink]


class Track(GvixbModel):
    window: int
    step: int
    pos: list[int]
    gc: list[float]
    skew: list[float]


class Contig(GvixbModel):
    id: str
    name: str
    length: int
    gc: float
    topology: Literal["linear"] = "linear"
    track: Track
    # 仅供注释圈图取子序列；assembly payload 通过 exclude 保持原体积。
    sequence: str = Field(default="", exclude=True)


class AssemblyFeature(GvixbModel):
    id: str
    contig: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    strand: str
    gene: str
    product: str
    database: str
    kind: Literal["amr", "vir"]
    identity: float | None = None
    coverage: float | None = None


class AssemblyPayload(GvixbModel):
    schema_id: Literal["gvixb.assembly/v1"] = Field(default="gvixb.assembly/v1", alias="schema")
    demo: Literal[False] = False
    sample: str
    organism: str
    run_id: str | None
    scope: Literal["run", "latest"]
    source: str
    annotation_status: str
    total_bp: int
    contigs: list[Contig]
    features: list[AssemblyFeature]


class TreeRoot(GvixbModel):
    status: Literal["rooted", "unrooted", "unknown"]
    method: Literal["outgroup", "midpoint", "dated", "inference"] | None = None
    outgroup: list[str] | None = None


class TreeBranchLength(GvixbModel):
    unit: Literal[
        "substitutions_per_site", "snp", "allele_differences", "years", "none", "unknown"
    ]
    label: str | None = None
    alignment_sites: int | None = None


class TreeSupport(GvixbModel):
    labels: list[str]
    scale: Literal[1, 100]


class TreeSpec(GvixbModel):
    newick: str
    kind: Literal["inferred", "mst_derived"]
    method: str | None = None
    root: TreeRoot
    branch_length: TreeBranchLength
    support: TreeSupport | None = None


class TreeField(GvixbModel):
    key: str
    type: Literal["categorical", "numeric", "date", "text"]
    label: str | None = None
    unit: str | None = None
    role: Literal["time", "place", "source", "cluster"] | None = None
    primary: bool | None = None
    parent: str | None = None


class TreeMatrixColumn(GvixbModel):
    id: str
    label: str | None = None
    group: str | None = None


class TreeMatrix(GvixbModel):
    id: str
    label: str | None = None
    columns: list[TreeMatrixColumn]
    rows: dict[str, list[int | None]]


class TreeDistances(GvixbModel):
    unit: Literal["snp", "allele_differences", "other"]
    label: str | None = None
    samples: list[str]
    values: list[float | None]


class TreePayloadV2(GvixbModel):
    schema_id: Literal["gvixb.phylogeny/v2"] = Field(default="gvixb.phylogeny/v2", alias="schema")
    demo: Literal[False] = False
    title: str = ""
    source: str
    summary: dict[str, Any] = {}
    tree: TreeSpec
    fields: list[TreeField] = []
    metadata: dict[str, dict[str, Any]] = {}
    matrices: list[TreeMatrix] = []
    distances: TreeDistances | None = None


class MstMember(GvixbModel):
    id: str
    meta: dict[str, Any] = {}


class MstNode(GvixbModel):
    id: str
    label: str
    member_count: int = Field(default=1, ge=1)
    members: list[MstMember] | None = None
    meta: dict[str, Any] = {}
    meta_breakdown: dict[str, Any] | None = None
    profile: list[str] | None = None


class MstEdge(GvixbModel):
    source: str
    target: str
    weight: float = Field(ge=0)
    mismatch_loci: list[str] | None = None


class MstPayload(GvixbModel):
    schema_id: Literal["gvixb.mst/v1"] = Field(default="gvixb.mst/v1", alias="schema")
    demo: Literal[False] = False
    source: str
    run_id: str
    group: str
    organism: str
    scheme: str = ""
    n_loci: int = 0
    samples: list[str]
    loci: list[str] | None = None
    nodes: list[MstNode]
    edges: list[MstEdge]


class AnnotationReplicon(GvixbModel):
    id: str
    name: str
    length: int
    # gvixb 0.2 合同要求 gc 是数字（null 会被前端校验拒绝）；未知时填 0.0。
    gc: float = 0.0
    topology: Literal["circular", "linear"]
    type: Literal["chromosome", "plasmid", "contig"] = "contig"
    track: Track | None = None
    # 圈图详情面板的碱基序列/翻译；超过载荷上限时为 null。
    sequence: str | None = None


class AnnotationFeature(GvixbModel):
    clinical_gene: str = ""
    clinical_database: str = ""
    id: str
    contig: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    strand: str
    kind: str
    category: str = "unknown"
    flag: Literal["amr", "vir"] | None = None
    gene: str = ""
    locus: str = ""
    protein_id: str = ""
    product: str = ""
    ec: list[str] = []
    go: list[str] = []
    kegg_ko: list[str] = []
    kegg_pathways: list[str] = []
    pfams: list[str] = []
    eggnog_ogs: list[str] = []
    preferred_name: str = ""


class AnnotatedGenomePayload(GvixbModel):
    schema_id: Literal["gvixb.annotated-genome/v1"] = Field(
        default="gvixb.annotated-genome/v1", alias="schema"
    )
    demo: Literal[False] = False
    sample: str
    organism: str
    run_id: str | None
    scope: Literal["run", "latest"]
    source: str
    eggnog_available: bool
    eggnog_matched: int
    eggnog_total: int
    linear_contigs: int
    replicons: list[AnnotationReplicon]
    features: list[AnnotationFeature]
    categories: list[str]


@dataclass(frozen=True)
class _Scope:
    root: Path
    run_id: str | None
    kind: Literal["run", "latest"]
    results_root: Path | None = None


def _run_scope(engine: Any, run_id: str) -> tuple[_Scope, dict[str, Any]]:
    run = run_detail(engine.home, run_id)
    if run is None:
        raise FileNotFoundError("运行记录不存在")
    try:
        task = engine.get_task(TaskId(run["task_id"]))
    except KeyError as exc:
        raise FileNotFoundError("运行对应的分析任务不存在") from exc
    if task.get("task_type") != TaskType.ANALYZE.value:
        raise PermissionError("仅分析任务支持 gvixb")
    if task.get("state") != TaskState.SUCCEEDED.value:
        raise RuntimeError("分析尚未成功完成")
    results_root = (Path(engine.home) / "results").resolve()
    return _Scope(run_results_dir(engine.home, run["task_id"]), run_id, "run", results_root), run


def _latest_scope(engine: Any, sample_id: str) -> _Scope:
    if not _validate_sample_id(sample_id):
        raise PermissionError("非法样本 ID")
    results_root = (Path(engine.home) / "results").resolve()
    return _Scope(Path(engine.home) / "results" / sample_id, None, "latest", results_root)


def _artifact(scope: _Scope, relative: Path, *, required: bool = False) -> Path | None:
    """Resolve one fixed artifact and reject symlink escapes outside this scope."""
    try:
        root = scope.root.resolve(strict=True)
    except OSError:
        root = None
    if root is None or not root.is_dir():
        if required:
            raise FileNotFoundError("结果目录不存在")
        return None
    if scope.results_root is not None and not root.is_relative_to(scope.results_root):
        raise PermissionError("结果目录越过 results 目录边界")
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PermissionError("结果文件越过运行目录边界") from exc
    if not candidate.is_file():
        if required:
            raise FileNotFoundError("该运行没有所需结果文件")
        return None
    return candidate


def _resolve_sample_artifact(
    scope: _Scope, sample_id: str, relatives: tuple[Path, ...]
) -> Path | None:
    """按候选顺序解析样本产物；每个候选透明回退 ``.gz`` 冷产物变体。

    现行 pipeline 用菌株名命名产物（v1.10.22 assembly 改名；Bakta/eggNOG 本就带
    prefix），v1.10.20 起注释目录整体 gzip（``annotation/bakta``、
    ``annotation/eggnog``）。历史运行与展开后的目录仍按旧名读取。
    候选一律经过 ``_artifact`` 的运行目录边界检查（含符号链接逃逸拒绝）。
    """
    for relative in relatives:
        variants = (relative, Path(f"{relative}.gz"))
        for variant in variants:
            path = _artifact(scope, _sample_relative(scope, sample_id, variant))
            if path is not None:
                return path
    return None


def _read_text(path: Path, limit: int, what: str) -> str:
    """读文本，透明支持 ``.gz`` 冷产物；解压后超过 limit 抛 ValueError。"""
    total = 0
    chunks: list[str] = []
    try:
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as handle:
            while chunk := handle.read(_READ_CHUNK):
                total += len(chunk)
                if total > limit:
                    raise ValueError(f"{what}超过 gvixb 的安全上限")
                chunks.append(chunk)
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"{what}无法读取") from exc
    return "".join(chunks)


def _reject_nonfinite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _read_json(scope: _Scope, relative: Path, *, required: bool = True) -> dict[str, Any] | None:
    path = _artifact(scope, relative, required=required)
    if path is None:
        return None
    if path.stat().st_size > _MAX_JSON_BYTES:
        raise ValueError("结果 JSON 超过 gvixb 的 24 MiB 安全上限")
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=_reject_nonfinite_constant,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("结果 JSON 无法解析") from exc
    if not isinstance(value, dict):
        raise ValueError("结果 JSON 顶层必须是对象")
    return value


def _organism(summary: dict[str, Any] | None) -> str:
    species = ((summary or {}).get("steps", {}) or {}).get("species", {}) or {}
    if not isinstance(species, dict):
        return ""
    verdict = species.get("verdict")
    if isinstance(verdict, dict):
        verdict = verdict.get("species")
    value = verdict or species.get("species") or ""
    return str(value).replace("_", " ") if value else ""


def _track(sequence: str) -> Track:
    pos: list[int] = []
    gc: list[float] = []
    skew: list[float] = []
    for start in range(0, len(sequence), _TRACK_WINDOW):
        window = sequence[start : start + _TRACK_WINDOW].upper()
        a, c = window.count("A"), window.count("C")
        g, t = window.count("G"), window.count("T")
        called = a + c + g + t
        if not called:
            continue
        pos.append(start + len(window) // 2)
        gc.append(round(100 * (g + c) / called, 3))
        skew.append(round((g - c) / (g + c), 5) if g + c else 0.0)
    return Track(window=_TRACK_WINDOW, step=_TRACK_WINDOW, pos=pos, gc=gc, skew=skew)


def _iter_bounded_lines(handle: Any, limit: int, err_msg: str) -> Iterator[str]:
    total_bytes = 0
    while True:
        remaining = limit - total_bytes
        raw = handle.readline(remaining + 1)
        if not raw:
            break
        total_bytes += len(raw)
        if total_bytes > limit:
            raise ValueError(err_msg)
        yield raw


def _read_fasta(path: Path) -> list[Contig]:  # noqa: C901 — 流式校验大小/bp/contig 上限
    if not path.name.endswith(".gz") and path.stat().st_size > _MAX_FASTA_BYTES:
        raise ValueError("组装 FASTA 超过 gvixb 的 64 MiB 安全上限")
    contigs: list[Contig] = []
    seen_ids: set[str] = set()
    current_id = ""
    current_name = ""
    chunks: list[str] = []
    total_bp = 0
    running_bp = 0

    def finish() -> None:
        nonlocal total_bp
        if not current_id:
            return
        sequence = "".join(chunks)
        if not sequence:
            raise ValueError("组装 FASTA 含空 contig")
        total_bp += len(sequence)
        if total_bp > _MAX_ASSEMBLY_BP:
            raise ValueError("组装总长度超过 gvixb 的 50 Mbp 安全上限")
        upper = sequence.upper()
        called = sum(upper.count(base) for base in "ACGT")
        contigs.append(
            Contig(
                id=current_id,
                name=current_name,
                length=len(sequence),
                gc=round(100 * (upper.count("G") + upper.count("C")) / called, 3)
                if called
                else 0.0,
                track=_track(sequence),
                sequence=upper,
            )
        )

    try:
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rt", encoding="ascii") as handle:
            for raw in _iter_bounded_lines(
                handle, _MAX_FASTA_BYTES, "组装 FASTA 超过 gvixb 的 64 MiB 安全上限"
            ):
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    finish()
                    header = line[1:].strip()
                    parts = header.split()
                    if not parts:
                        raise ValueError("组装 FASTA 含空序列头")
                    current_id = parts[0]
                    current_name = header or current_id
                    chunks = []
                    if current_id in seen_ids:
                        raise ValueError("组装 FASTA 含重复 contig ID")
                    seen_ids.add(current_id)
                    if len(contigs) >= _MAX_CONTIGS:
                        raise ValueError("contig 数量超过 gvixb 的 10000 条安全上限")
                else:
                    if not current_id or not re.fullmatch(r"[A-Za-z*.-]+", line):
                        raise ValueError("组装 FASTA 格式无效")
                    running_bp += len(line)
                    if running_bp > _MAX_ASSEMBLY_BP:
                        raise ValueError("组装总长度超过 gvixb 的 50 Mbp 安全上限")
                    chunks.append(line)
            finish()
    except (OSError, UnicodeError) as exc:
        raise ValueError("组装 FASTA 无法读取") from exc
    if not contigs:
        raise ValueError("组装 FASTA 不含序列")
    return contigs


def _fasta_gc_by_id(path: Path) -> dict[str, float]:
    """Bakta FASTA（可 .gz）→ {contig_id: GC%}；流式只读描述性统计。"""
    if not path.name.endswith(".gz") and path.stat().st_size > _MAX_FASTA_BYTES:
        raise ValueError("注释 FASTA 超过 gvixb 的 64 MiB 安全上限")
    out: dict[str, float] = {}
    current = ""
    gc_bases = 0
    called = 0

    def finish() -> None:
        nonlocal current, gc_bases, called
        if current:
            out[current] = round(100 * gc_bases / called, 3) if called else 0.0
        current, gc_bases, called = "", 0, 0

    try:
        opener = gzip.open if path.name.endswith(".gz") else open
        with opener(path, "rt", encoding="ascii") as handle:
            for raw in _iter_bounded_lines(
                handle, _MAX_FASTA_BYTES, "注释 FASTA 超过 gvixb 的 64 MiB 安全上限"
            ):
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    finish()
                    parts = line[1:].split()
                    current = parts[0] if parts else ""
                    continue
                upper = line.upper()
                gc_bases += upper.count("G") + upper.count("C")
                called += sum(upper.count(base) for base in "ACGT")
    except (OSError, UnicodeError):
        return {}
    finish()
    return out


def _annotation_gc_by_id(scope: _Scope, sample_id: str) -> dict[str, float]:
    path = _resolve_sample_artifact(
        scope,
        sample_id,
        (
            Path("annotation") / "bakta" / f"{sample_id}.fna",
            Path("annotation") / "bakta" / "contigs.fna",
        ),
    )
    return _fasta_gc_by_id(path) if path is not None else {}


def _optional_float(row: dict[str, str], key: str) -> float | None:
    try:
        if not row.get(key):
            return None
        val = float(row[key])
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _sample_relative(scope: _Scope, sample_id: str, suffix: Path) -> Path:
    return Path(sample_id) / suffix if scope.kind == "run" else suffix


def _screen_rows_or_none(scope: _Scope, sample_id: str, kind: str) -> list[dict[str, str]] | None:
    """一个库的基因筛查行：gspec screen JSON（v1.10.19+）优先，旧 abricate TSV 回退。

    行结构统一映射为 abricate 列名（见 ``parse_gspec_report``），两个布局的
    消费逻辑完全一致；候选文件都经过 ``_artifact`` 的运行目录边界检查。
    未检出（无任何候选文件）返回 None——与"检测了但没有命中"的空列表区分。
    """
    candidates = (
        Path("gspec") / "panels" / f"{kind}.json",
        Path("gspec") / f"{kind}.json",
        Path("amr") / f"abricate_{kind}.tsv",
        Path("plasmid") / f"abricate_{kind}.tsv",
    )
    for relative in candidates:
        path = _artifact(scope, _sample_relative(scope, sample_id, relative))
        if path is None:
            continue
        text = _read_text(path, _MAX_TABLE_BYTES, f"基因筛查结果（{relative}）")
        if path.suffix == ".json":
            rows = parse_gspec_report(text)
            if rows or len(text) > 0:
                return rows
            continue
        return parse_abricate_tsv(text)
    return None


def _screen_rows(scope: _Scope, sample_id: str, kind: str) -> list[dict[str, str]]:
    return _screen_rows_or_none(scope, sample_id, kind) or []


def _screen_features(
    scope: _Scope, sample_id: str, contigs: list[Contig]
) -> list[AssemblyFeature]:
    known = {contig.id: contig for contig in contigs}
    features: list[AssemblyFeature] = []
    specs: tuple[tuple[str, Literal["amr", "vir"]], ...] = (
        ("card", "amr"),
        ("vfdb", "vir"),
    )
    for kind, feature_kind in specs:
        for row in _screen_rows(scope, sample_id, kind):
            contig_id = row.get("SEQUENCE", "")
            if contig_id not in known:
                raise ValueError("基因筛查结果引用了组装中不存在的 contig")
            try:
                raw_start = row["START"]
                raw_end = row["END"]
                if isinstance(raw_start, bool) or isinstance(raw_end, bool):
                    raise ValueError("invalid bool coordinate")
                start, end = int(raw_start) - 1, int(raw_end)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("基因筛查结果缺少有效坐标") from exc
            if start < 0 or end <= start or end > known[contig_id].length:
                raise ValueError("基因筛查结果坐标超出 contig 边界")
            features.append(
                AssemblyFeature(
                    id=f"{feature_kind}:{len(features)}",
                    contig=contig_id,
                    start=start,
                    end=end,
                    strand=row.get("STRAND") or "+",
                    gene=row.get("GENE") or f"{feature_kind}_{len(features)}",
                    product=row.get("PRODUCT") or "",
                    database=row.get("DATABASE") or kind,
                    kind=feature_kind,
                    identity=_optional_float(row, "%IDENTITY"),
                    coverage=_optional_float(row, "%COVERAGE"),
                )
            )
    return features


def assembly_payload(engine: Any, run_id: str, sample_id: str) -> AssemblyPayload:
    scope, run = _run_scope(engine, run_id)
    if not _validate_sample_id(sample_id) or sample_id not in run["strain_ids"]:
        raise PermissionError("样本不属于该运行")
    return _assembly_payload(scope, sample_id)


def latest_assembly_payload(engine: Any, sample_id: str) -> AssemblyPayload:
    return _assembly_payload(_latest_scope(engine, sample_id), sample_id)


def _assembly_artifact(scope: _Scope, sample_id: str) -> Path | None:
    """组装 FASTA：现行菌株名（``{sample}.fasta``）优先，旧 ``contigs.fasta`` 回退。"""
    return _resolve_sample_artifact(
        scope,
        sample_id,
        (Path("assembly") / f"{sample_id}.fasta", Path("assembly") / "contigs.fasta"),
    )


def _assembly_payload(scope: _Scope, sample_id: str) -> AssemblyPayload:
    fasta = _assembly_artifact(scope, sample_id)
    if fasta is None:
        raise FileNotFoundError("该运行没有组装结果文件")
    contigs = _read_fasta(fasta)
    features = _screen_features(scope, sample_id, contigs)
    summary_path = _sample_relative(scope, sample_id, Path("report") / f"{sample_id}_summary.json")
    summary = _read_json(scope, summary_path, required=False)
    annotation_file = _resolve_sample_artifact(
        scope, sample_id, (Path("annotation") / "annotation.json",)
    )
    annotation: dict[str, Any] = {}
    if annotation_file is not None:
        try:
            loaded_ann = json.loads(
                _read_text(annotation_file, _MAX_JSON_BYTES, "注释汇总 JSON")
            )
            if isinstance(loaded_ann, dict):
                annotation = loaded_ann
        except ValueError:
            annotation = {}
    status = str(annotation.get("status") or "unavailable")
    source = (
        f"bacmap 运行 {scope.run_id} · 同一运行的组装与筛查结果"
        if scope.kind == "run"
        else "bacmap 样本最新结果别名 · 非历史运行视图"
    )
    return AssemblyPayload(
        sample=sample_id,
        organism=_organism(summary),
        run_id=scope.run_id,
        scope=scope.kind,
        source=source,
        annotation_status=status,
        total_bp=sum(contig.length for contig in contigs),
        contigs=contigs,
        features=features,
    )


class TreeCohortRemovedError(Exception):
    """该队列的进化树视图已撤下（cgMLST Newick 是 MST 序列化结果，非系统发育树）。"""


def tree_payload(engine: Any, run_id: str, cohort: str, group: str) -> TreePayloadV2:
    scope, _ = _run_scope(engine, run_id)
    if cohort not in ("snp", "cgmlst") or not _GROUP_RE.fullmatch(group):
        raise PermissionError("非法队列类型或分组")
    if cohort == "cgmlst":
        raise TreeCohortRemovedError(
            f"cgMLST 队列不再提供进化树视图，请使用 MST：/api/v1/gvixb/runs/{run_id}/mst/{group}"
        )
    return _snp_tree_payload(scope, Path(engine.home), run_id, group)


def _tree_meta_value(value: Any) -> str:
    text = str(value).strip() if value is not None else ""
    return "" if text in _TREE_META_MISSING else text


def _tree_date(value: Any) -> str:
    text = _tree_meta_value(value).replace("/", "-")
    return text if _TREE_DATE_RE.fullmatch(text) else ""


def _load_tree_strain_metadata(
    db: Path, isolate_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """批量只读查询 strain_metadata 白名单列（绝不读取 D4 患者列，也不触发迁移）。"""
    unique_ids = list(dict.fromkeys(iid for iid in isolate_ids if iid))
    if not unique_ids or not db.is_file():
        return {}
    from bacmap.store._sqlite import sqlite_ro_uri

    uri = sqlite_ro_uri(db)
    if not os.access(db.parent, os.W_OK) and not Path(f"{db}-wal").exists():
        uri = f"{uri}&immutable=1"
    out: dict[str, dict[str, Any]] = {}
    try:
        with contextlib.closing(
            sqlite3.connect(uri, uri=True, timeout=5)
        ) as conn:
            table_cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(strain_metadata)").fetchall()
            }
            if "strain_id" not in table_cols:
                return {}
            # 仅白名单常量列名，无 SQL 注入面
            selected_cols = sorted(col for col in _TREE_STRAIN_META_KEYS if col in table_cols)
            if not selected_cols:
                return {}
            col_sql = ", ".join(["strain_id", *selected_cols])
            for start in range(0, len(unique_ids), 500):
                chunk = unique_ids[start : start + 500]
                marks = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT {col_sql} FROM strain_metadata WHERE strain_id IN ({marks})",  # noqa: S608
                    chunk,
                ).fetchall()
                for row in rows:
                    sid = str(row[0])
                    out[sid] = {
                        col: row[idx + 1]
                        for idx, col in enumerate(selected_cols)
                    }
    except sqlite3.Error:
        return {}
    return out


def _snp_sample_meta(
    meta_by_isolate: dict[str, dict[str, Any]],
    library_isolate: dict[str, str],
    scope: _Scope,
    sample: str,
) -> dict[str, Any]:
    record: dict[str, Any] = {}
    summary = _read_json(
        scope, _sample_relative(scope, sample, Path("report") / f"{sample}_summary.json"),
        required=False,
    )
    steps = (summary or {}).get("steps", {}) if isinstance(summary, dict) else {}
    st = parse_mlst(steps.get("mlst")).get("st")
    if _tree_meta_value(st):
        record["ST"] = _tree_meta_value(st)
    serotype = steps.get("serotype")
    serotype_value = serotype.get("value") if isinstance(serotype, dict) else serotype
    if _tree_meta_value(serotype_value):
        record["serotype"] = _tree_meta_value(serotype_value)
    isolate_id = library_isolate.get(sample) or sample
    meta = meta_by_isolate.get(isolate_id)
    if meta is not None:
        for key in ("isolation_date", "collection_date"):
            date = _tree_date(meta.get(key, ""))
            if date:
                record[key] = date
        for key in _TREE_STRAIN_META_KEYS - {"isolation_date", "collection_date"}:
            value = _tree_meta_value(meta.get(key, ""))
            if value:
                record[key] = value
    return record


def _snp_fields(metadata: dict[str, dict[str, Any]]) -> list[TreeField]:
    present = {key for record in metadata.values() for key in record}

    def field(
        key: str,
        type_: Literal["categorical", "numeric", "date", "text"],
        label: str,
        *,
        role: Literal["time", "place", "source", "cluster"] | None = None,
        primary: bool = False,
        parent: str | None = None,
    ) -> TreeField | None:
        if key not in present:
            return None
        if parent is not None and parent not in present:
            parent = None
        return TreeField(
            key=key, type=type_, label=label, role=role,
            primary=True if primary else None, parent=parent,
        )

    declared = [
        field("isolation_date", "date", "分离日期", role="time", primary=True),
        field("collection_date", "date", "采样日期", role="time",
              primary="isolation_date" not in present),
        field("province", "categorical", "省份", role="place"),
        field("city", "categorical", "城市", role="place", parent="province"),
        field("district", "categorical", "区县", role="place", parent="city"),
        field("sample_source", "categorical", "样本来源", role="source"),
        field("sample_type", "categorical", "样本类型", role="source"),
        field("food_category", "categorical", "食品类别", role="source", parent="sample_source"),
        field("food_name", "categorical", "食品名称", role="source", parent="food_category"),
        field("outbreak_id", "categorical", "暴发事件", role="cluster"),
        field("ST", "categorical", "ST"),
        field("serotype", "categorical", "血清型"),
    ]
    return [f for f in declared if f is not None]


_TREE_MATRIX_SPECS = (
    ("amr", "card", "AMR 基因（CARD）"),
    ("vf", "vfdb", "毒力基因（VFDB）"),
    ("plasmid", "plasmidfinder", "质粒复制子（PlasmidFinder）"),
)


def _snp_matrices(scope: _Scope, samples: list[str]) -> list[TreeMatrix]:
    matrices: list[TreeMatrix] = []
    for matrix_id, kind, label in _TREE_MATRIX_SPECS:
        rows_by_sample = {s: _screen_rows_or_none(scope, s, kind) for s in samples}
        if all(rows is None for rows in rows_by_sample.values()):
            continue
        genes = sorted({
            row["GENE"]
            for rows in rows_by_sample.values() if rows
            for row in rows if row.get("GENE")
        })
        groups: dict[str, str] = {}
        if kind == "card":
            for rows in rows_by_sample.values():
                for row in rows or []:
                    gene = row.get("GENE", "")
                    resistance = row.get("RESISTANCE", "")
                    if gene and resistance and gene not in groups:
                        groups[gene] = re.split(r"[;,]", resistance)[0].strip()
        columns = [
            TreeMatrixColumn(id=gene, group=groups.get(gene) or None) for gene in genes
        ]
        rows_out: dict[str, list[int | None]] = {}
        for s, rows in rows_by_sample.items():
            if rows is None:
                rows_out[s] = [None] * len(genes)
                continue
            hits = {row.get("GENE") for row in rows}
            rows_out[s] = [1 if gene in hits else 0 for gene in genes]
        matrices.append(TreeMatrix(id=matrix_id, label=label, columns=columns, rows=rows_out))
    return matrices


def _snp_tree_payload(scope: _Scope, home: Path, run_id: str, group: str) -> TreePayloadV2:
    summary = _read_json(scope, Path("snp") / group / "snp_summary.json")
    if summary is None:
        raise FileNotFoundError("队列汇总不存在")
    newick = summary.get("tree_newick")
    if not isinstance(newick, str) or not newick.strip():
        raise ValueError("队列结果不含 Newick 树")
    raw_samples = summary.get("samples", [])
    if not isinstance(raw_samples, list):
        raise ValueError("队列结果 samples 必须是列表")
    samples: list[str] = []
    for value in raw_samples:
        if value is None:
            continue
        sample_id = str(value)
        if not _validate_sample_id(sample_id):
            raise ValueError("队列结果含非法样本 ID")
        samples.append(sample_id)

    support = (
        TreeSupport(labels=["SH-aLRT", "UFBoot"], scale=100)
        if _TREE_SUPPORT_RE.search(newick)
        else None
    )
    method = "IQ-TREE · GTR · 核心 SNP 比对" + (" · SH-aLRT/UFBoot ×1000" if support else "")
    n_snp_sites = _optional_int(summary.get("n_snp_sites"))
    summary_out: dict[str, Any] = {"n_samples": len(samples)}
    for key, value in (
        ("organism", summary.get("organism")),
        ("n_snp_sites", n_snp_sites),
        ("missing_rate", _optional_float_value(summary.get("missing_rate"))),
    ):
        if value is not None:
            summary_out[key] = value

    # library → isolate → strain_metadata（单次批量只读白名单字段；DB 缺失时静默跳过）。
    from bacmap.store.catalog import cached_libraries

    library_isolate = {
        str(row.get("sample") or ""): str(row.get("isolate") or "")
        for row in cached_libraries(home)
    }
    db = home / "data" / "bacmap.sqlite"
    isolate_ids = [library_isolate.get(sample) or sample for sample in samples]
    meta_by_isolate = _load_tree_strain_metadata(db, isolate_ids)
    metadata = {
        sample: _snp_sample_meta(meta_by_isolate, library_isolate, scope, sample)
        for sample in samples
    }
    metadata = {s: record for s, record in metadata.items() if record}

    pairwise = summary.get("pairwise_distances")
    distances = None
    if isinstance(pairwise, dict) and pairwise:
        values: list[float | None] = []
        for i, a in enumerate(samples):
            for b in samples[i + 1:]:
                value = pairwise.get(f"{a}|{b}", pairwise.get(f"{b}|{a}"))
                values.append(_optional_float_value(value))
        distances = TreeDistances(
            unit="snp",
            label="核心 SNP 差异（两两比较，跳过 N 位点）",
            samples=samples,
            values=values,
        )

    organism = str(summary.get("organism") or "")
    return TreePayloadV2(
        title=f"{organism or group} 核心 SNP 树 · {group}",
        source=f"bacmap 运行 {run_id} · snp 队列",
        summary=summary_out,
        tree=TreeSpec(
            newick=newick,
            kind="inferred",
            method=method,
            root=TreeRoot(status="unrooted"),
            branch_length=TreeBranchLength(
                unit="substitutions_per_site",
                label="替换数 / 位点（核心 SNP 比对）",
                alignment_sites=n_snp_sites,
            ),
            support=support,
        ),
        fields=_snp_fields(metadata),
        metadata=metadata,
        matrices=_snp_matrices(scope, samples),
        distances=distances,
    )


def _table_lines(path: Path) -> list[str]:
    return _read_text(path, _MAX_TABLE_BYTES, "注释表格").splitlines()


def _attrs(field: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in field.split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        out[key.strip()] = unquote(value.strip())
    return out


def _split_values(value: Any) -> list[str]:
    return [
        item.strip() for item in str(value or "").split(",")
        if item.strip() and item.strip() != "-"
    ]


def _cog_letters(value: Any) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[A-Z]", str(value or ""))))


def _replicon_table(scope: _Scope, sample_id: str) -> dict[str, dict[str, str]]:
    path = _resolve_sample_artifact(
        scope,
        sample_id,
        (
            Path("annotation") / "bakta" / f"{sample_id}.replicons.tsv",
            Path("annotation") / "bakta" / "replicons.tsv",
        ),
    )
    if path is None:
        return {}
    rows = _table_lines(path)
    if not rows:
        return {}
    header: dict[str, int] | None = None
    start = 0
    lowered = [cell.strip().lower() for cell in rows[0].split("\t")]
    if any("original" in cell or "new" in cell or "topology" in cell for cell in lowered):
        header = {cell: i for i, cell in enumerate(lowered)}
        start = 1

    def cell(row: list[str], name: str, default: int) -> str:
        index = header.get(name, default) if header else default
        return row[index].strip() if index < len(row) else ""

    out: dict[str, dict[str, str]] = {}
    for raw in rows[start:]:
        row = raw.split("\t")
        if not row or not row[0].strip():
            continue
        original = cell(row, "original locus id", 0).strip()
        new = cell(row, "new locus id", 1).strip()
        if new in {"", "-"}:
            new = original
        topology = cell(row, "topology", 3).strip().lower()
        topology = "circular" if topology in {"c", "circular"} else "linear"
        kind = cell(row, "type", 2).strip().lower()
        kind = {
            "c": "chromosome", "chromosome": "chromosome",
            "p": "plasmid", "plasmid": "plasmid",
        }.get(kind, "contig")
        name = cell(row, "name", 4).strip()
        clean_name = "" if name in {"-", ""} else name
        out[new] = {
            "original": original, "topology": topology,
            "type": kind, "name": clean_name,
        }
    return out


def _parse_eggNOG(scope: _Scope, sample_id: str) -> tuple[dict[str, dict[str, Any]], int, bool]:
    path = _resolve_sample_artifact(
        scope,
        sample_id,
        (
            Path("annotation") / "eggnog" / f"{sample_id}.emapper.annotations",
            Path("annotation") / "eggnog" / "emapper.annotations",
            Path("annotation") / "eggnog" / "emapper.annotations.tsv",
        ),
    )
    if path is not None:
        rows = _table_lines(path)
        header: list[str] | None = None
        records: list[dict[str, Any]] = []
        for raw in rows:
            if not raw or raw.startswith("##"):
                continue
            if raw.startswith("#"):
                names = [cell.lstrip("#").strip().lower() for cell in raw.split("\t")]
                if "query" in names:
                    header = names
                continue
            cells = raw.split("\t")
            if header:
                record = dict(zip(header, cells, strict=False))
            elif len(cells) >= 22:
                # eggNOG v2/v3 documented default when --no_file_comments was used.
                record = dict(zip(
                    ["query", "seed_ortholog", "evalue", "score", "eggnog_ogs", "tax_ceiling",
                     "farthest_donor_lineage", "cog_category", "preferred_name", "gos", "ec",
                     "kegg_ko", "kegg_pathway", "kegg_module", "kegg_reaction", "kegg_rclass",
                     "brite", "kegg_tc", "cazy", "bigg_reaction", "pfams", "annotation_confidence"],
                    cells, strict=False,
                ))
            else:
                raise ValueError("eggNOG 注释表缺少可识别表头")
            if record.get("query"):
                records.append(record)
        return {str(row["query"]): row for row in records}, len(records), True
    return {}, 0, False


def _gff_sequence_line(
    line: str,
    seq_ids: list[str],
    seen_seq_ids: set[str],
    seq_lengths: dict[str, int],
) -> bool | None:
    """Consume directives/embedded FASTA; True=sequence body, False=handled directive."""
    if line.startswith("##FASTA"):
        return False
    if line.startswith(">"):
        parts = line[1:].split()
        if not parts:
            return True
        seq_id = parts[0]
        if seq_id not in seen_seq_ids:
            seen_seq_ids.add(seq_id)
            seq_ids.append(seq_id)
        return True
    if line.startswith("##sequence-region"):
        cells = line[len("##sequence-region") :].split()
        if len(cells) >= 3:
            seq_id, length = cells[0], int(cells[2])
            seq_lengths[seq_id] = length
            if seq_id not in seen_seq_ids:
                seen_seq_ids.add(seq_id)
                seq_ids.append(seq_id)
        return False
    return None


def _parse_gff_features(path: Path) -> tuple[list[str], dict[str, int], list[dict[str, Any]]]:
    seq_ids: list[str] = []
    seen_seq_ids: set[str] = set()
    seq_lengths: dict[str, int] = {}
    features: list[dict[str, Any]] = []
    seen_features: set[tuple[str, str]] = set()
    in_fasta = False
    text = _read_text(path, _MAX_TABLE_BYTES, "Bakta GFF3")
    try:
        for raw in text.splitlines():
            line = raw.rstrip("\n\r")
            if line.startswith("##FASTA"):
                in_fasta = True
                continue
            if in_fasta:
                if line.startswith(">"):
                    _gff_sequence_line(line, seq_ids, seen_seq_ids, seq_lengths)
                continue
            if _gff_sequence_line(line, seq_ids, seen_seq_ids, seq_lengths) is not None:
                continue
            if not line or line.startswith("#"):
                continue
            cells = line.split("\t")
            if len(cells) < 9:
                continue
            seq_id, _source, kind, start, end, _score, strand, _phase, attr_field = cells[:9]
            if kind not in _GFF_KINDS:
                continue
            attrs = _attrs(attr_field)
            feature_id = attrs.get("ID") or f"{seq_id}:{start}:{end}:{strand}"
            if (seq_id, feature_id) in seen_features:
                continue
            seen_features.add((seq_id, feature_id))
            if seq_id not in seen_seq_ids:
                seen_seq_ids.add(seq_id)
                seq_ids.append(seq_id)
            start_pos = int(start) - 1
            end_pos = int(end)
            if start_pos < 0 or end_pos <= start_pos:
                raise ValueError("Bakta GFF3 特征坐标无效")
            features.append({
                "seqid": seq_id,
                "gff_id": feature_id,
                "kind": kind.lower(),
                "start": start_pos,
                "end": end_pos,
                "strand": strand if strand in "+-" else "+",
                "gene": attrs.get("gene") or attrs.get("Name") or "",
                "locus": attrs.get("locus_tag") or "",
                "product": attrs.get("product") or "",
                "protein_id": attrs.get("protein_id") or "",
                "cog": _cog_letters(attrs.get("cog_category") or attrs.get("COG")),
                "ec": _split_values(attrs.get("EC")),
            })
            if len(features) > _MAX_ANNOTATED_FEATURES:
                raise ValueError("注释特征超过 gvixb 的 20000 条安全上限")
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("Bakta GFF3 无法适配") from exc
    return seq_ids, seq_lengths, features


def _gff_annotation(
    scope: _Scope, sample_id: str, contigs: list[Contig]
) -> tuple[dict[str, int], list[AnnotationReplicon], list[dict[str, Any]]]:
    path = _resolve_sample_artifact(
        scope,
        sample_id,
        (
            Path("annotation") / "bakta" / f"{sample_id}.gff3",
            Path("annotation") / "bakta" / "annotation.gff3",
        ),
    )
    if path is None:
        raise FileNotFoundError("该运行没有 Bakta GFF3 注释")
    seq_ids, seq_lengths, features = _parse_gff_features(path)
    assembly_by_id = {contig.id: contig for contig in contigs}
    # Bakta renames input contigs (contig00001 → contig_1) in the GFF/fna;
    # the annotation table has no original-name column for assembly input.
    # Map by exact length when unique so GC/GC-skew tracks still render.
    assembly_by_length: dict[int, list[Contig]] = {}
    for contig in contigs:
        assembly_by_length.setdefault(contig.length, []).append(contig)
    replicon_table = _replicon_table(scope, sample_id)
    gc_by_id = _annotation_gc_by_id(scope, sample_id)

    resolved_entries: list[tuple[str, dict[str, str], str, Contig | None, int]] = []
    for seq_id in seq_ids:
        table = replicon_table.get(seq_id, {})
        source_id = seq_id if seq_id in assembly_by_id else table.get("original", "")
        source = assembly_by_id.get(source_id)
        length = seq_lengths.get(seq_id) or (source.length if source else 0)
        if source is None and length > 0:
            candidates = assembly_by_length.get(length, [])
            if len(candidates) == 1:
                source = candidates[0]
                source_id = source.id
        if length <= 0:
            continue
        resolved_entries.append((seq_id, table, source_id, source, length))

    include_sequence = (
        sum(entry[4] for entry in resolved_entries) <= _MAX_SEQUENCE_PAYLOAD_BP
    )
    replicons: list[AnnotationReplicon] = []
    assembly_to_replicon: dict[str, int] = {}
    for seq_id, table, source_id, source, length in resolved_entries:
        raw_type = table.get("type", "contig")
        replicon_type: Literal["chromosome", "plasmid", "contig"] = (
            "chromosome" if raw_type == "chromosome"
            else "plasmid" if raw_type == "plasmid"
            else "contig"
        )
        topology: Literal["circular", "linear"] = (
            "circular" if table.get("topology") == "circular" else "linear"
        )
        # 优先用 Bakta fna 的精确 contig GC（改名后 assembly 映射可能缺失）；
        # 再不济退回装配 contig 的 GC；两者都没有时填 0.0（合同不接受 null）。
        gc_value = gc_by_id.get(seq_id)
        if gc_value is None and source is not None:
            gc_value = source.gc
        replicon = AnnotationReplicon(
            id=seq_id,
            name=table.get("name") or source_id or seq_id,
            length=length,
            gc=gc_value if gc_value is not None else 0.0,
            topology=topology,
            type=replicon_type,
            track=source.track if source else None,
            sequence=source.sequence if include_sequence and source else None,
        )
        if source_id:
            assembly_to_replicon[source_id] = len(replicons)
        replicons.append(replicon)

    replicons_by_id = {replicon.id: replicon for replicon in replicons}
    for feature in features:
        rep = replicons_by_id.get(feature["seqid"])
        if rep is None:
            raise ValueError("Bakta GFF3 特征引用未知复制子")
        max_end = rep.length * 2 if rep.topology == "circular" else rep.length
        if (
            feature["start"] < 0
            or feature["end"] <= feature["start"]
            or feature["start"] >= rep.length
            or feature["end"] > max_end
        ):
            raise ValueError("Bakta GFF3 特征坐标超出复制子边界")
    return assembly_to_replicon, replicons, features


def _annotate_features(
    scope: _Scope,
    sample_id: str,
    contigs: list[Contig],
    assembly_to_replicon: dict[str, int],
    replicons: list[AnnotationReplicon],
    raw_features: list[dict[str, Any]],
) -> tuple[list[AnnotationFeature], int, int, bool]:
    eggnog, eggnog_total, eggnog_available = _parse_eggNOG(scope, sample_id)
    eggnog_matched = 0
    for feature in raw_features:
        record = None
        for key in (feature["locus"], feature["protein_id"], feature.get("gff_id", "")):
            if key and str(key) in eggnog:
                record = eggnog[str(key)]
                break
        if record:
            eggnog_matched += 1
            feature["eggnog"] = True
            feature["preferred_name"] = str(record.get("preferred_name") or "")
            feature["cog"] = _cog_letters(record.get("cog_category")) or feature["cog"]
            feature["ec"] = _split_values(record.get("ec")) or feature["ec"]
            feature["go"] = _split_values(record.get("gos"))
            feature["kegg_ko"] = _split_values(record.get("kegg_ko"))
            feature["kegg_pathways"] = _split_values(record.get("kegg_pathway"))
            feature["pfams"] = _split_values(record.get("pfams"))
            feature["eggnog_ogs"] = _split_values(record.get("eggnog_ogs"))

    screens = _screen_features(scope, sample_id, contigs)
    replicon_index_by_id = {replicon.id: i for i, replicon in enumerate(replicons)}
    replicon_features: dict[int, list[int]] = {}
    for index, feature in enumerate(raw_features):
        replicon_index = replicon_index_by_id.get(feature["seqid"])
        if replicon_index is not None:
            replicon_features.setdefault(replicon_index, []).append(index)

    for screen in screens:
        replicon_index = assembly_to_replicon.get(screen.contig)
        targets = replicon_features.get(replicon_index, []) if replicon_index is not None else []
        best_index, best_overlap = None, 0
        for index in targets:
            candidate = raw_features[index]
            overlap = min(candidate["end"], screen.end) - max(candidate["start"], screen.start)
            if overlap > best_overlap:
                best_index, best_overlap = index, overlap
        if best_index is not None and best_overlap > 0:
            raw_features[best_index]["flag"] = screen.kind
            raw_features[best_index]["clinical_gene"] = screen.gene
            raw_features[best_index]["clinical_database"] = screen.database

    output: list[AnnotationFeature] = []
    for index, feature in enumerate(raw_features):
        kind = str(feature["kind"])
        cog = feature.get("cog") or []
        category = cog[0] if cog else {
            "cds": "cds", "trna": "trna", "rrna": "rrna", "tmrna": "tmrna",
            "ncrna": "ncrna", "sorf": "sorf", "pseudogene": "pseudogene",
        }.get(kind, "unknown")
        output.append(AnnotationFeature(
            id=f"feature:{index}",
            contig=feature["seqid"],
            start=int(feature["start"]),
            end=int(feature["end"]),
            strand=str(feature["strand"]),
            kind=kind,
            category=category,
            flag=feature.get("flag"),
            gene=feature.get("gene") or feature.get("preferred_name") or "",
            locus=feature.get("locus") or "",
            product=feature.get("product") or "",
            protein_id=feature.get("protein_id") or "",
            ec=feature.get("ec", []),
            go=feature.get("go", []),
            kegg_ko=feature.get("kegg_ko", []),
            kegg_pathways=feature.get("kegg_pathways", []),
            pfams=feature.get("pfams", []),
            eggnog_ogs=feature.get("eggnog_ogs", []),
            preferred_name=feature.get("preferred_name") or "",
            clinical_gene=feature.get("clinical_gene") or "",
            clinical_database=feature.get("clinical_database") or "",
        ))
    return output, eggnog_total, eggnog_matched, eggnog_available


def _annotated_payload(scope: _Scope, sample_id: str) -> AnnotatedGenomePayload:
    fasta = _assembly_artifact(scope, sample_id)
    if fasta is None:
        raise FileNotFoundError("该运行没有组装结果文件")
    contigs = _read_fasta(fasta)
    assembly_to_replicon, replicons, raw_features = _gff_annotation(scope, sample_id, contigs)
    features, eggnog_total, eggnog_matched, eggnog_available = _annotate_features(
        scope, sample_id, contigs, assembly_to_replicon, replicons, raw_features
    )
    summary_path = _sample_relative(scope, sample_id, Path("report") / f"{sample_id}_summary.json")
    summary = _read_json(scope, summary_path, required=False)
    tools = ["Bakta GFF3"] + (["eggNOG-mapper"] if eggnog_available else [])
    prefix = (
        f"bacmap 运行 {scope.run_id}" if scope.kind == "run"
        else "bacmap 样本最新结果别名"
    )
    return AnnotatedGenomePayload(
        sample=sample_id,
        organism=_organism(summary),
        run_id=scope.run_id,
        scope=scope.kind,
        source=f"{prefix} · {' + '.join(tools)} 坐标与功能注释",
        eggnog_available=eggnog_available,
        eggnog_matched=eggnog_matched,
        eggnog_total=eggnog_total,
        linear_contigs=sum(1 for replicon in replicons if replicon.topology == "linear"),
        replicons=replicons,
        features=features,
        categories=list(dict.fromkeys(feature.category for feature in features)),
    )


def annotated_genome_payload(engine: Any, run_id: str, sample_id: str) -> AnnotatedGenomePayload:
    scope, run = _run_scope(engine, run_id)
    if not _validate_sample_id(sample_id) or sample_id not in run["strain_ids"]:
        raise PermissionError("样本不属于该运行")
    return _annotated_payload(scope, sample_id)


def latest_annotated_genome_payload(engine: Any, sample_id: str) -> AnnotatedGenomePayload:
    return _annotated_payload(_latest_scope(engine, sample_id), sample_id)


def _has_bakta_annotation(scope: _Scope, sample_id: str) -> bool:
    return _resolve_sample_artifact(
        scope,
        sample_id,
        (
            Path("annotation") / "bakta" / f"{sample_id}.gff3",
            Path("annotation") / "bakta" / "annotation.gff3",
        ),
    ) is not None


def latest_annotation_link(engine: Any, sample_id: str) -> GvixbLink | None:
    try:
        scope = _latest_scope(engine, sample_id)
        if not _has_bakta_annotation(scope, sample_id):
            return None
    except PermissionError:
        return None
    return GvixbLink(
        id=f"circle:{sample_id}",
        kind="circle",
        label=f"3D 注释圈图 · {sample_id}",
        context="最新结果 · Bakta",
        url=f"/gvixb/samples/{sample_id}/annotation",
        data_url=f"/api/v1/gvixb/samples/{sample_id}/annotated-genome",
    )


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return None


def _optional_float_value(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    return None


def _profiles_meta(scope: Any, group: str) -> tuple[list[str], dict[str, dict[str, str]]]:
    # cgmlst_profiles.tsv -> (loci, per-sample {scheme, ST}). The TSV header
    # carries the locus names the gmlst MST payload omits; File/ST columns
    # supply per-sample metadata for node meta and member tables.
    path = _artifact(scope, Path("cgmlst") / group / "cgmlst_profiles.tsv", required=False)
    if path is None:
        return [], {}
    lines = _read_text(path, _MAX_TABLE_BYTES, "cgMLST 谱型表").splitlines()
    if not lines:
        return [], {}
    header = lines[0].split("\t")
    loci = [c for c in header[3:] if c]
    meta: dict[str, dict[str, str]] = {}
    for line in lines[1:]:
        cells = line.split("\t")
        if len(cells) < 3 or not cells[0]:
            continue
        meta[cells[0]] = {"scheme": cells[1], "ST": cells[2]}
    return loci, meta


def _filter_mst_meta(raw: dict[str, Any]) -> dict[str, Any]:
    return {str(k): v for k, v in raw.items() if str(k) in _MST_META_KEYS}


def _mst_member(entry: Any, sample_meta: dict[str, dict[str, str]]) -> MstMember:
    mid = str(entry.get("id") if isinstance(entry, dict) else entry)
    m = entry.get("meta") if isinstance(entry, dict) else None
    raw = dict(m) if isinstance(m, dict) else dict(sample_meta.get(mid, {}))
    return MstMember(id=mid, meta=_filter_mst_meta(raw))


def _parse_mst_member_count(raw_mc: Any, members_raw: Any) -> int:
    if isinstance(raw_mc, bool):
        raise ValueError("gmlst MST 节点 member_count 格式无效")
    if isinstance(raw_mc, float) and (not math.isfinite(raw_mc) or not raw_mc.is_integer()):
        raise ValueError("gmlst MST 节点 member_count 格式无效")
    if raw_mc is None or raw_mc == 0:
        return len(members_raw) if isinstance(members_raw, list) else 1
    try:
        member_count = int(raw_mc)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("gmlst MST 节点 member_count 格式无效") from exc
    if member_count < 0:
        raise ValueError("gmlst MST 节点 member_count 必须为非负整数")
    return member_count


def _mst_node(node: dict[str, Any], sample_meta: dict[str, dict[str, str]]) -> MstNode:
    raw_id = node.get("id")
    if raw_id is None or isinstance(raw_id, bool) or not str(raw_id).strip():
        raise ValueError("gmlst MST 节点缺少有效 ID")
    node_id = str(raw_id)
    label = str(node.get("label") or node_id)
    raw_meta = node.get("meta")
    if raw_meta is not None and not isinstance(raw_meta, dict):
        raise ValueError("gmlst MST 节点 meta 必须是对象")
    meta = _filter_mst_meta(dict(raw_meta or {}))
    members_raw = node.get("members")
    members = (
        [_mst_member(m, sample_meta) for m in members_raw]
        if isinstance(members_raw, list)
        else None
    )
    # Fill ST/scheme when gmlst ran without --metadata. Aggregated labels look
    # like "S1 (+3)" so the TSV lookup needs the representative sample name;
    # member metas then give a real per-field breakdown for the aggregated node.
    representative = label.split(" (")[0]
    for key, value in _filter_mst_meta(sample_meta.get(representative, {})).items():
        meta.setdefault(key, value)
    breakdown = node.get("meta_breakdown")
    if isinstance(breakdown, dict):
        breakdown = {
            str(k): v for k, v in breakdown.items() if str(k) in _MST_META_KEYS
        }
    elif members and breakdown is None:
        counts: dict[str, dict[str, int]] = {}
        for member in members:
            for key, value in member.meta.items():
                if key not in _MST_META_KEYS:
                    continue
                bucket = counts.setdefault(key, {})
                bucket[str(value)] = bucket.get(str(value), 0) + 1
        if counts:
            breakdown = counts
    profile = node.get("profile")
    profile_key = node.get("profile_key")
    member_count = _parse_mst_member_count(node.get("member_count"), members_raw)
    if isinstance(profile, list):
        alleles = [str(a) for a in profile]
    elif profile_key:
        alleles = [str(a) for a in str(profile_key).split("|")]
    else:
        alleles = None
    return MstNode(
        id=node_id,
        label=label,
        member_count=member_count or 1,
        members=members,
        meta=meta,
        meta_breakdown=dict(breakdown) if isinstance(breakdown, dict) else None,
        profile=alleles,
    )


def mst_payload(engine: Any, run_id: str, group: str) -> MstPayload:
    scope, _ = _run_scope(engine, run_id)
    if not _GROUP_RE.fullmatch(group):
        raise PermissionError("非法 cgMLST 分组")
    raw = _read_json(scope, Path("cgmlst") / group / "mst_payload.json")
    if raw is None:
        raise FileNotFoundError("MST 结果不存在")
    graph: dict[str, Any] = raw
    if not ("nodes" in graph and "edges" in graph) and isinstance(raw.get("data"), dict):
        graph = raw["data"]
    nodes_raw, edges_raw = graph.get("nodes"), graph.get("edges")
    if not isinstance(nodes_raw, list) or not isinstance(edges_raw, list):
        raise ValueError("gmlst MST 载荷缺少 nodes/edges")
    loci, sample_meta = _profiles_meta(scope, group)
    nodes = [
        _mst_node(node, sample_meta)
        for node in nodes_raw
        if isinstance(node, dict) and "id" in node
    ]
    if len(nodes) != len(nodes_raw) or len({node.id for node in nodes}) != len(nodes):
        raise ValueError("gmlst MST 节点 ID 缺失或重复")
    known = {node.id for node in nodes}
    edges: list[MstEdge] = []
    for edge in edges_raw:
        if not isinstance(edge, dict):
            raise ValueError("gmlst MST 边格式无效")
        raw_source, raw_target = edge.get("source"), edge.get("target")
        if (
            raw_source is None
            or raw_target is None
            or isinstance(raw_source, bool)
            or isinstance(raw_target, bool)
        ):
            raise ValueError("gmlst MST 边缺少有效节点 ID")
        source, target = str(raw_source), str(raw_target)
        if source not in known or target not in known:
            raise ValueError("gmlst MST 边引用未知节点")
        raw_weight = edge.get("weight")
        if raw_weight is None or isinstance(raw_weight, bool):
            raise ValueError("gmlst MST 边缺少有效权重")
        try:
            weight = float(raw_weight)
        except (TypeError, ValueError) as exc:
            raise ValueError("gmlst MST 边权重格式无效") from exc
        if not math.isfinite(weight) or weight < 0:
            raise ValueError("gmlst MST 边权重必须为非负有限数")
        mismatch = edge.get("mismatch_loci")
        edges.append(
            MstEdge(
                source=source,
                target=target,
                weight=weight,
                mismatch_loci=(
                    [str(x) for x in mismatch] if isinstance(mismatch, list) else None
                ),
            )
        )
    summary_path = Path("cgmlst") / group / "cgmlst_summary.json"
    summary = _read_json(scope, summary_path, required=False) or {}
    raw_samples = summary.get("samples")
    samples_list = (
        [str(value) for value in raw_samples if value is not None]
        if isinstance(raw_samples, list)
        else []
    )
    return MstPayload(
        source=f"bacmap 运行 {run_id} · gmlst visual mst 原始拓扑",
        run_id=run_id,
        group=group,
        organism=str(summary.get("organism") or ""),
        scheme=str(summary.get("scheme") or ""),
        n_loci=_optional_int(summary.get("n_loci")) or 0,
        samples=samples_list,
        loci=loci or None,
        nodes=nodes,
        edges=edges,
    )


def _confined_subdir(scope_root: Path, name: str) -> Path | None:
    """Return ``scope_root / name`` iff it resolves inside ``scope_root`` as a dir."""
    candidate = scope_root / name
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_dir() or not resolved.is_relative_to(scope_root):
        return None
    return resolved


def run_visualizations(engine: Any, run_id: str) -> list[GvixbLink]:  # noqa: C901
    """Capabilities are derived from actual artifacts; no speculative buttons."""
    try:
        scope, run = _run_scope(engine, run_id)
    except (FileNotFoundError, PermissionError, RuntimeError):
        return []
    try:
        scope_root = scope.root.resolve(strict=True)
    except OSError:
        return []
    if not scope_root.is_dir():
        return []
    if scope.results_root is not None and not scope_root.is_relative_to(scope.results_root):
        return []
    views: list[GvixbLink] = []
    for sample in run["strain_ids"]:
        if not _validate_sample_id(sample):
            continue
        try:
            has_assembly = _assembly_artifact(scope, sample) is not None
        except PermissionError:
            continue
        if not has_assembly:
            continue
        views.append(
            GvixbLink(
                id=f"genome:{sample}",
                kind="genome",
                label=f"3D 基因组 · {sample}",
                context=sample,
                url=f"/gvixb/runs/{run_id}/genome/{sample}",
                data_url=f"/api/v1/gvixb/runs/{run_id}/genome/{sample}",
            )
        )
        try:
            has_bakta = _has_bakta_annotation(scope, sample)
        except PermissionError:
            has_bakta = False
        if has_bakta:
            views.append(
                GvixbLink(
                    id=f"circle:{sample}",
                    kind="circle",
                    label=f"3D 注释圈图 · {sample}",
                    context=sample,
                    url=f"/gvixb/runs/{run_id}/annotation/{sample}",
                    data_url=f"/api/v1/gvixb/runs/{run_id}/annotated-genome/{sample}",
                )
            )
    snp_base = _confined_subdir(scope_root, "snp")
    if snp_base is not None:
        for directory in sorted(snp_base.iterdir()):
            group = directory.name
            if not directory.is_dir() or not _GROUP_RE.fullmatch(group):
                continue
            try:
                snp_ok = _artifact(scope, Path("snp") / group / "snp_summary.json") is not None
            except PermissionError:
                continue
            if snp_ok:
                views.append(
                    GvixbLink(
                        id=f"tree:snp:{group}",
                        kind="tree",
                        label=f"3D SNP 树 · {group}",
                        context=f"snp / {group}",
                        url=f"/gvixb/runs/{run_id}/tree/snp/{group}",
                        data_url=f"/api/v1/gvixb/runs/{run_id}/tree/snp/{group}",
                    )
                )
    # cgMLST 只暴露 MST 视图：其 Newick 是 MST 序列化结果（聚合标签、内部节点
    # 带样本），不是系统发育树。
    cgmlst_base = _confined_subdir(scope_root, "cgmlst")
    if cgmlst_base is not None:
        for directory in sorted(cgmlst_base.iterdir()):
            group = directory.name
            if not directory.is_dir() or not _GROUP_RE.fullmatch(group):
                continue
            try:
                mst_ok = _artifact(scope, Path("cgmlst") / group / "mst_payload.json") is not None
            except PermissionError:
                continue
            if mst_ok:
                views.append(
                    GvixbLink(
                        id=f"mst:{group}",
                        kind="mst",
                        label=f"3D 最小生成树 · {group}",
                        context=f"cgMLST / {group}",
                        url=f"/gvixb/runs/{run_id}/mst/{group}",
                        data_url=f"/api/v1/gvixb/runs/{run_id}/mst/{group}",
                    )
                )
    return views


def run_manifest(engine: Any, run_id: str) -> GvixbManifest:
    _run_scope(engine, run_id)
    return GvixbManifest(run_id=run_id, views=run_visualizations(engine, run_id))


def latest_genome_link(engine: Any, sample_id: str) -> GvixbLink | None:
    try:
        scope = _latest_scope(engine, sample_id)
        if _assembly_artifact(scope, sample_id) is None:
            return None
    except PermissionError:
        return None
    return GvixbLink(
        id=f"genome:{sample_id}",
        kind="genome",
        label="使用 gvixb 查看 3D 基因组",
        context="最新结果",
        url=f"/gvixb/samples/{sample_id}/genome",
        data_url=f"/api/v1/gvixb/samples/{sample_id}/genome",
    )


def gom_visualizations(engine: Any, obj: dict[str, Any]) -> list[GvixbLink]:
    payload = obj.get("payload", {})
    run_id = payload.get("run_id") if isinstance(payload, dict) else None
    if not isinstance(run_id, str):
        return []
    views = run_visualizations(engine, run_id)
    analysis_type = payload.get("analysis_type")
    if analysis_type == "sample_analysis":
        wanted = {f"genome:{payload.get('sample_id')}", f"circle:{payload.get('sample_id')}"}
    elif analysis_type == "snp_cohort":
        wanted = {f"tree:snp:{payload.get('group')}"}
    elif analysis_type == "cgmlst_cohort":
        group = payload.get("group")
        return [view for view in views if view.id == f"mst:{group}"]
    else:
        return []
    return [view for view in views if view.id in wanted]
