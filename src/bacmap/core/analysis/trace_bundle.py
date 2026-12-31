"""跨实验室脱敏溯源交换包（模式 A：cgMLST 等位基因谱 + SKA2 `.skf` 草图）纯领域模型。

职责边界（ADR-02 / ADR-16）：
- 本模块位于纯领域层 ``core/``，不依赖 ``store/workflow/tasks/interfaces``；
- 严格执行 D1/D2 脱敏白名单：绝不携带 D3/D4 临床/患者隐私字段、宿主绝对路径或原始 FASTQ；
- 打包与解包阶段强制执行 Zip-Slip / 符号链接 / Zip-Bomb / 未知成员 / SHA256 完整性校验；
- 提供 HierCC 规范的成对 cgMLST 等位基因距离计算（任一方缺失位点忽略）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bacmap.core.analysis.cgmlst_types import CgmlstProfile

TRACE_BUNDLE_SCHEMA = "bacmap.trace_bundle/1"
TRACE_BUNDLE_SUFFIX = ".bacmap-trace.zip"
ALLOWED_ZIP_ENTRIES = frozenset({"manifest.json", "cgmlst_profile.json", "sketch.skf"})
ALLOWED_TAG_KEYS = frozenset({"year", "region", "source_type", "serotype", "note"})
ALLOWED_CHECKM2_KEYS = frozenset(
    {
        "completeness",
        "contamination",
        "source",
        "coding_density",
        "contig_n50",
        "genome_size",
        "gc_content",
        "total_coding_sequences",
    }
)
MAX_BUNDLE_UNCOMPRESSED_BYTES = 128 * 1024 * 1024  # 128 MiB 防 zip bomb
MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_DECOMPRESSION_RATIO = 100
MAX_TAG_VALUE_LEN = 128
_SAFE_TOKEN_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}\Z")
_SAFE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is forbidden: {token!r}")


def _loads_strict_json(raw_bytes: bytes, label: str) -> Any:
    try:
        return json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"invalid {label}: {exc}") from exc


class CgmlstModalityMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    included: bool = False
    file: str = ""
    sha256: str = ""
    size_bytes: int = Field(default=0, ge=0)
    scheme: str = ""
    st_raw: str = ""
    n_called: int = Field(default=0, ge=0)
    n_total: int = Field(default=0, ge=0)


class SkfModalityMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    included: bool = False
    file: str = ""
    sha256: str = ""
    size_bytes: int = Field(default=0, ge=0)
    profile_key: str = ""
    kmer_size: int = Field(default=0, ge=0)
    gate_status: str = ""


class TraceBundleModalities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cgmlst: CgmlstModalityMeta = Field(default_factory=CgmlstModalityMeta)
    skf: SkfModalityMeta = Field(default_factory=SkfModalityMeta)


class TraceBundleManifest(BaseModel):
    """脱敏溯源交换包清单（仅 D1/D2 字段，无宿主路径或临床 PII）。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["bacmap.trace_bundle/1"] = Field(
        default="bacmap.trace_bundle/1", alias="schema"
    )
    bundle_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
    )
    exported_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    source_lab: str = Field(default="", max_length=128)
    sample_id: str = Field(min_length=1, max_length=128)
    species_code: str = Field(default="", max_length=32)
    species_name: str = Field(default="", max_length=128)
    mlst_st: str = Field(default="", max_length=64)
    checkm2: dict[str, Any] | None = None
    data_class: Literal["D1", "D2"] = "D2"
    privacy_note: str = (
        "Desensitized traceability bundle (cgMLST allele profile and/or SKA2 split k-mer sketch). "
        "No D3/D4 patient or clinical metadata."
    )
    modalities: TraceBundleModalities = Field(default_factory=TraceBundleModalities)
    tags: dict[str, str] = Field(default_factory=dict)

    @field_validator("bundle_id")
    @classmethod
    def _validate_bundle_id(cls, value: str) -> str:
        if value in {".", ".."} or not _SAFE_ID_RE.fullmatch(value):
            raise ValueError(f"invalid bundle_id: {value!r}")
        return value

    @field_validator("sample_id")
    @classmethod
    def _validate_sample_id(cls, value: str) -> str:
        if value in {".", ".."} or not _SAFE_ID_RE.fullmatch(value):
            raise ValueError(f"invalid sample_id: {value!r}")
        return value

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for raw_k, raw_v in value.items():
            key = str(raw_k).strip().lower()
            if key not in ALLOWED_TAG_KEYS:
                raise ValueError(f"disallowed trace tag key: {raw_k!r}")
            text = str(raw_v)
            if len(text) > MAX_TAG_VALUE_LEN:
                raise ValueError(f"trace tag value exceeds {MAX_TAG_VALUE_LEN} chars: {key!r}")
            cleaned[key] = text
        return cleaned

    @field_validator("checkm2")
    @classmethod
    def _validate_checkm2(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        cleaned: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            key = str(raw_k).strip()
            if key not in ALLOWED_CHECKM2_KEYS:
                raise ValueError(f"disallowed checkm2 field: {raw_k!r}")
            if raw_v is None:
                cleaned[key] = None
            elif isinstance(raw_v, bool):
                raise ValueError(f"invalid checkm2 value for {key!r}")
            elif isinstance(raw_v, (int, float)):
                if not math.isfinite(float(raw_v)):
                    raise ValueError(f"non-finite checkm2 value for {key!r}")
                cleaned[key] = raw_v
            elif isinstance(raw_v, str):
                cleaned[key] = raw_v[:128]
            else:
                raise ValueError(f"unsupported checkm2 value type for {key!r}")
        return cleaned

    def to_wire_dict(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sanitize_trace_tags(
    raw_tags: dict[str, Any] | None,
) -> tuple[dict[str, str], list[str]]:
    """按 ADR-16 仅保留 D1/D2 粗粒度流调标签，丢弃任何未知或疑似 PII 键。"""
    if not raw_tags:
        return {}, []
    clean: dict[str, str] = {}
    dropped: list[str] = []
    for raw_k, raw_v in raw_tags.items():
        key = str(raw_k).strip().lower()
        if key not in ALLOWED_TAG_KEYS:
            dropped.append(str(raw_k))
            continue
        val = str(raw_v or "").strip()
        if not val:
            continue
        clean[key] = val[:MAX_TAG_VALUE_LEN]
    return clean, dropped


def _validate_zip_members(zf: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    """校验压缩包成员白名单、路径安全、无符号链接/特殊文件且解压体积/压缩比不超限。"""
    members: dict[str, zipfile.ZipInfo] = {}
    total_size = 0
    for info in zf.infolist():
        name = info.filename
        if info.flag_bits & 0x1:
            raise ValueError(f"encrypted entry is forbidden in trace bundle: {name!r}")
        if name.startswith("/") or "\\" in name or ".." in Path(name).parts:
            raise ValueError(f"unsafe zip member path: {name!r}")
        file_type = stat.S_IFMT(info.external_attr >> 16)
        if file_type not in (0, stat.S_IFREG):
            raise ValueError(f"non-regular entry is forbidden in trace bundle: {name!r}")
        if name not in ALLOWED_ZIP_ENTRIES:
            raise ValueError(f"unexpected member in trace bundle: {name!r}")
        if name in members:
            raise ValueError(f"duplicate member in trace bundle: {name!r}")
        if name == "manifest.json" and int(info.file_size) > MAX_MANIFEST_BYTES:
            raise ValueError(
                f"manifest.json exceeds max size ({MAX_MANIFEST_BYTES} bytes)"
            )
        if int(info.file_size) > 65536 and (
            info.compress_size <= 0
            or (info.file_size / info.compress_size) > MAX_DECOMPRESSION_RATIO
        ):
            raise ValueError(
                f"trace bundle entry {name!r} exceeds max decompression ratio"
            )
        total_size += int(info.file_size)
        if total_size > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise ValueError(
                "trace bundle exceeds max uncompressed size "
                f"({MAX_BUNDLE_UNCOMPRESSED_BYTES} bytes)"
            )
        members[name] = info
    if "manifest.json" not in members:
        raise ValueError("trace bundle missing required manifest.json")
    return members


def _read_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int = MAX_BUNDLE_UNCOMPRESSED_BYTES,
    budget: list[int] | None = None,
) -> bytes:
    limit = max_bytes
    if budget is not None:
        limit = min(limit, budget[0])
    chunks: list[bytes] = []
    read_total = 0
    try:
        with zf.open(info, "r") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                read_total += len(chunk)
                if read_total > limit:
                    raise ValueError(
                        f"trace bundle entry {info.filename!r} exceeds size limit"
                    )
                chunks.append(chunk)
    except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError(f"corrupt trace bundle entry {info.filename!r}: {exc}") from exc
    data = b"".join(chunks)
    if len(data) > 65536 and (
        info.compress_size <= 0
        or (len(data) / info.compress_size) > MAX_DECOMPRESSION_RATIO
    ):
        raise ValueError(
            f"trace bundle entry {info.filename!r} exceeds max decompression ratio"
        )
    if budget is not None:
        budget[0] -= len(data)
    return data


def _verify_modality_consistency(
    manifest: TraceBundleManifest, members: dict[str, zipfile.ZipInfo]
) -> None:
    cg_meta = manifest.modalities.cgmlst
    skf_meta = manifest.modalities.skf
    if not cg_meta.included and not skf_meta.included:
        raise ValueError(
            "trace bundle must include at least one modality (cgMLST or SKA2 .skf)"
        )
    if cg_meta.included:
        if "cgmlst_profile.json" not in members:
            raise ValueError("manifest declares cgmlst but cgmlst_profile.json is missing")
        if not _HEX64_RE.fullmatch(cg_meta.sha256):
            raise ValueError("cgmlst_profile.json sha256 is missing or invalid")
    elif "cgmlst_profile.json" in members:
        raise ValueError(
            "archive contains cgmlst_profile.json but manifest declares cgmlst.included=false"
        )

    if skf_meta.included:
        if "sketch.skf" not in members:
            raise ValueError("manifest declares skf but sketch.skf is missing")
        if not _HEX64_RE.fullmatch(skf_meta.sha256):
            raise ValueError("sketch.skf sha256 is missing or invalid")
    elif "sketch.skf" in members:
        raise ValueError(
            "archive contains sketch.skf but manifest declares skf.included=false"
        )


def _load_manifest_and_members(
    zf: zipfile.ZipFile, budget: list[int]
) -> tuple[TraceBundleManifest, dict[str, zipfile.ZipInfo], bytes]:
    members = _validate_zip_members(zf)
    manifest_bytes = _read_bounded(
        zf, members["manifest.json"], max_bytes=MAX_MANIFEST_BYTES, budget=budget
    )
    manifest_raw = _loads_strict_json(manifest_bytes, "trace bundle manifest.json")
    manifest = TraceBundleManifest.model_validate(manifest_raw)
    _verify_modality_consistency(manifest, members)
    return manifest, members, manifest_bytes


def write_trace_bundle(
    out_path: Path,
    manifest: TraceBundleManifest,
    *,
    cgmlst_payload: dict[str, Any] | None = None,
    skf_path: Path | None = None,
) -> TraceBundleManifest:
    """原子写出脱敏溯源交换包 ``.bacmap-trace.zip`` 并补全各模态 SHA256 与大小。"""
    cg_bytes: bytes | None = None
    skf_bytes: bytes | None = None

    cg_meta = CgmlstModalityMeta()
    if cgmlst_payload is not None:
        alleles_raw = cgmlst_payload.get("alleles")
        alleles: dict[str, int | None] = {}
        if isinstance(alleles_raw, dict):
            for k, v in alleles_raw.items():
                alleles[str(k)] = _safe_allele_int(v)
        cg_scheme = str(cgmlst_payload.get("scheme") or "")
        cg_st_raw = str(cgmlst_payload.get("st_raw") or "-")
        called_default = sum(1 for v in alleles.values() if v is not None)
        cg_n_called = _safe_nonneg_int(cgmlst_payload.get("n_called"), called_default)
        cg_n_total = _safe_nonneg_int(cgmlst_payload.get("n_total"), len(alleles))
        clean_cg: dict[str, Any] = {
            "sample_id": manifest.sample_id,
            "scheme": cg_scheme,
            "st_raw": cg_st_raw,
            "alleles": alleles,
            "n_called": cg_n_called,
            "n_total": cg_n_total,
            "missing_loci": _safe_str_list(cgmlst_payload.get("missing_loci")),
            "novel_loci": _safe_str_list(cgmlst_payload.get("novel_loci")),
            "ambiguous_loci": _safe_str_list(cgmlst_payload.get("ambiguous_loci")),
        }
        cg_bytes = (
            json.dumps(clean_cg, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        if len(cg_bytes) > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise ValueError("cgmlst payload exceeds trace bundle size limit")
        cg_meta = CgmlstModalityMeta(
            included=True,
            file="cgmlst_profile.json",
            sha256=sha256_bytes(cg_bytes),
            size_bytes=len(cg_bytes),
            scheme=cg_scheme,
            st_raw=cg_st_raw,
            n_called=cg_n_called,
            n_total=cg_n_total,
        )

    skf_meta = manifest.modalities.skf.model_copy()
    if skf_path is not None and skf_path.is_file():
        if skf_path.stat().st_size > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise ValueError("skf file exceeds trace bundle size limit")
        with skf_path.open("rb") as fh:
            skf_bytes = fh.read(MAX_BUNDLE_UNCOMPRESSED_BYTES + 1)
        if len(skf_bytes) > MAX_BUNDLE_UNCOMPRESSED_BYTES:
            raise ValueError("skf file exceeds trace bundle size limit")
        skf_meta = SkfModalityMeta(
            included=True,
            file="sketch.skf",
            sha256=sha256_bytes(skf_bytes),
            size_bytes=len(skf_bytes),
            profile_key=skf_meta.profile_key,
            kmer_size=skf_meta.kmer_size,
            gate_status=skf_meta.gate_status or "ok",
        )
    else:
        skf_meta = SkfModalityMeta(included=False, gate_status=skf_meta.gate_status)

    if not cg_meta.included and not skf_meta.included:
        raise ValueError("trace bundle must include at least one modality (cgMLST or SKA2 .skf)")

    final_manifest = manifest.model_copy(
        update={
            "modalities": TraceBundleModalities(cgmlst=cg_meta, skf=skf_meta),
            "data_class": "D2" if skf_meta.included else "D1",
        }
    )
    manifest_bytes = (
        json.dumps(final_manifest.to_wire_dict(), ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(
            f"manifest.json exceeds max size ({MAX_MANIFEST_BYTES} bytes)"
        )
    total_uncompressed = (
        len(manifest_bytes)
        + (len(cg_bytes) if cg_bytes is not None else 0)
        + (len(skf_bytes) if skf_bytes is not None else 0)
    )
    if total_uncompressed > MAX_BUNDLE_UNCOMPRESSED_BYTES:
        raise ValueError(
            "trace bundle exceeds max uncompressed size "
            f"({MAX_BUNDLE_UNCOMPRESSED_BYTES} bytes)"
        )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(
        out_path.suffix + f".{os.getpid()}.{secrets.token_hex(6)}.tmp"
    )
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest_bytes)
            if cg_bytes is not None:
                zf.writestr("cgmlst_profile.json", cg_bytes)
            if skf_bytes is not None:
                zf.writestr("sketch.skf", skf_bytes)
        os.replace(tmp_path, out_path)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return final_manifest


def _safe_nonneg_int(value: Any, fallback: int) -> int:
    if value is None or isinstance(value, bool):
        return fallback
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return fallback
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return fallback
    else:
        return fallback
    return parsed if parsed >= 0 else fallback


def _safe_allele_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed >= 0 else None


def _safe_str_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if item is not None]


def inspect_trace_bundle(
    bundle_path: Path,
    *,
    include_alleles: bool = False,
    max_alleles: int = 200,
) -> dict[str, Any]:
    """校验并读取溯源交换包的完整元数据、cgMLST 谱与 SKF 草图信息（纯只读）。"""
    path = Path(bundle_path)
    if not path.is_file():
        raise FileNotFoundError(f"trace bundle not found: {path.name}")
    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError(f"invalid trace bundle zip archive: {exc}") from exc

    budget = [MAX_BUNDLE_UNCOMPRESSED_BYTES]
    with zf:
        manifest, members, _manifest_bytes = _load_manifest_and_members(zf, budget)

        cg_summary: dict[str, Any] | None = None
        if manifest.modalities.cgmlst.included:
            cg_bytes = _read_bounded(zf, members["cgmlst_profile.json"], budget=budget)
            actual_cg_sha = sha256_bytes(cg_bytes)
            expected_cg_sha = manifest.modalities.cgmlst.sha256
            if not hmac.compare_digest(actual_cg_sha, expected_cg_sha):
                raise ValueError("cgmlst_profile.json sha256 mismatch")
            cg_data = _loads_strict_json(cg_bytes, "cgmlst_profile.json")
            if not isinstance(cg_data, dict):
                raise ValueError("invalid cgmlst_profile.json: root must be a JSON object")
            alleles_raw = cg_data.get("alleles")
            alleles_map: dict[str, Any] = alleles_raw if isinstance(alleles_raw, dict) else {}
            cg_summary = {
                "scheme": str(cg_data.get("scheme") or manifest.modalities.cgmlst.scheme),
                "st_raw": str(cg_data.get("st_raw") or manifest.modalities.cgmlst.st_raw),
                "n_called": _safe_nonneg_int(
                    cg_data.get("n_called"), manifest.modalities.cgmlst.n_called
                ),
                "n_total": _safe_nonneg_int(
                    cg_data.get("n_total"), manifest.modalities.cgmlst.n_total
                ),
                "missing_count": len(_safe_str_list(cg_data.get("missing_loci"))),
                "novel_count": len(_safe_str_list(cg_data.get("novel_loci"))),
                "ambiguous_count": len(_safe_str_list(cg_data.get("ambiguous_loci"))),
                "sha256": actual_cg_sha,
            }
            if include_alleles:
                limit = max(1, int(max_alleles))
                sorted_keys = sorted(alleles_map.keys())
                cg_summary["alleles"] = {k: alleles_map[k] for k in sorted_keys[:limit]}
                cg_summary["alleles_truncated"] = len(sorted_keys) > limit

        skf_summary: dict[str, Any] | None = None
        if manifest.modalities.skf.included:
            skf_bytes = _read_bounded(zf, members["sketch.skf"], budget=budget)
            actual_skf_sha = sha256_bytes(skf_bytes)
            if not hmac.compare_digest(actual_skf_sha, manifest.modalities.skf.sha256):
                raise ValueError("sketch.skf sha256 mismatch")
            skf_summary = {
                "profile_key": manifest.modalities.skf.profile_key,
                "kmer_size": manifest.modalities.skf.kmer_size,
                "gate_status": manifest.modalities.skf.gate_status,
                "size_bytes": len(skf_bytes),
                "sha256": actual_skf_sha,
            }

    return {
        "verified": True,
        "bundle_sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
        "manifest": manifest.to_wire_dict(),
        "cgmlst": cg_summary,
        "skf": skf_summary,
    }


def extract_trace_bundle_part(
    bundle_path: Path,
    part: Literal["manifest", "cgmlst", "skf"],
) -> tuple[bytes, str, str]:
    """校验并提取交换包中的指定部分，返回 ``(bytes, media_type, filename)``。"""
    path = Path(bundle_path)
    if not path.is_file():
        raise FileNotFoundError(f"trace bundle not found: {path.name}")
    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError(f"invalid trace bundle zip archive: {exc}") from exc

    budget = [MAX_BUNDLE_UNCOMPRESSED_BYTES]
    with zf:
        manifest, members, manifest_bytes = _load_manifest_and_members(zf, budget)
        if part == "manifest":
            return manifest_bytes, "application/json", f"{manifest.sample_id}_manifest.json"
        if part == "cgmlst":
            if not manifest.modalities.cgmlst.included:
                raise FileNotFoundError("trace bundle does not include cgmlst_profile.json")
            data = _read_bounded(zf, members["cgmlst_profile.json"], budget=budget)
            if not hmac.compare_digest(sha256_bytes(data), manifest.modalities.cgmlst.sha256):
                raise ValueError("cgmlst_profile.json sha256 mismatch")
            return data, "application/json", f"{manifest.sample_id}_cgmlst_profile.json"
        if part == "skf":
            if not manifest.modalities.skf.included:
                raise FileNotFoundError("trace bundle does not include sketch.skf")
            data = _read_bounded(zf, members["sketch.skf"], budget=budget)
            if not hmac.compare_digest(sha256_bytes(data), manifest.modalities.skf.sha256):
                raise ValueError("sketch.skf sha256 mismatch")
            return data, "application/octet-stream", f"{manifest.sample_id}.skf"
        raise ValueError(f"unsupported trace bundle part: {part!r}")


def load_trace_bundle_for_compare(
    bundle_path: Path,
    extract_dir: Path,
) -> tuple[TraceBundleManifest, CgmlstProfile | None, Path | None]:
    """校验并把交换包解包到临时目录供一次性只读比对（调用方负责销毁临时目录）。"""
    path = Path(bundle_path)
    if not path.is_file():
        raise FileNotFoundError(f"trace bundle not found: {path.name}")
    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        raise ValueError(f"invalid trace bundle zip archive: {exc}") from exc

    budget = [MAX_BUNDLE_UNCOMPRESSED_BYTES]
    with zf:
        manifest, members, _manifest_bytes = _load_manifest_and_members(zf, budget)

        cg_profile: CgmlstProfile | None = None
        if manifest.modalities.cgmlst.included:
            cg_bytes = _read_bounded(zf, members["cgmlst_profile.json"], budget=budget)
            if not hmac.compare_digest(sha256_bytes(cg_bytes), manifest.modalities.cgmlst.sha256):
                raise ValueError("cgmlst_profile.json sha256 mismatch")
            raw = _loads_strict_json(cg_bytes, "cgmlst_profile.json")
            if not isinstance(raw, dict):
                raise ValueError("invalid cgmlst_profile.json: root must be a JSON object")
            raw_alleles_obj = raw.get("alleles")
            raw_alleles: dict[str, Any] = (
                raw_alleles_obj if isinstance(raw_alleles_obj, dict) else {}
            )
            alleles: dict[str, int | None] = {}
            for k, v in raw_alleles.items():
                alleles[str(k)] = _safe_allele_int(v)
            called_default = sum(1 for v in alleles.values() if v is not None)
            cg_profile = CgmlstProfile(
                sample_id=str(raw.get("sample_id") or manifest.sample_id),
                scheme=str(raw.get("scheme") or manifest.modalities.cgmlst.scheme),
                st_raw=str(raw.get("st_raw") or "-"),
                alleles=alleles,
                n_called=_safe_nonneg_int(raw.get("n_called"), called_default),
                n_total=_safe_nonneg_int(raw.get("n_total"), len(alleles)),
                missing_loci=_safe_str_list(raw.get("missing_loci")),
                novel_loci=_safe_str_list(raw.get("novel_loci")),
                ambiguous_loci=_safe_str_list(raw.get("ambiguous_loci")),
            )

        skf_out: Path | None = None
        if manifest.modalities.skf.included:
            skf_bytes = _read_bounded(zf, members["sketch.skf"], budget=budget)
            if not hmac.compare_digest(sha256_bytes(skf_bytes), manifest.modalities.skf.sha256):
                raise ValueError("sketch.skf sha256 mismatch")
            extract_root = Path(extract_dir)
            extract_root.mkdir(parents=True, exist_ok=True)
            safe_name = (
                manifest.sample_id if _SAFE_ID_RE.fullmatch(manifest.sample_id) else "query"
            )
            skf_out = extract_root / f"{safe_name}.skf"
            skf_out.write_bytes(skf_bytes)

    return manifest, cg_profile, skf_out


def cgmlst_allele_distance(
    query: CgmlstProfile,
    target: CgmlstProfile,
) -> dict[str, Any]:
    """按 HierCC 规范计算两株 cgMLST 谱的成对等位基因差异（任一方缺失位点忽略）。"""
    all_loci = set(query.alleles.keys()) | set(target.alleles.keys())
    total_loci = max(len(all_loci), query.n_total, target.n_total)
    comparable = 0
    mismatches = 0
    for locus, q_val in query.alleles.items():
        if q_val is None:
            continue
        t_val = target.alleles.get(locus)
        if t_val is None:
            continue
        comparable += 1
        if q_val != t_val:
            mismatches += 1
    ratio = (comparable / total_loci) if total_loci > 0 else 0.0
    return {
        "distance": mismatches,
        "comparable_loci": comparable,
        "total_loci": total_loci,
        "comparable_ratio": round(ratio, 6),
    }
