"""样本登记（v1.4.38/39）：组装 FASTA 与 reads FASTQ → samples.tsv。

- CLI ``task submit --fasta-dir/--fastq-dir``（同步登记，即时反馈）与引擎 ``analyze``
  参数 ``fasta_dir``/``fastq_dir``（任务内登记，写操作经由任务引擎，助手可直接规划）
  共用本模块；
- FASTA：``species`` 省略时逐株 ``gside scan --mode marker`` 自动识别并落码；
  FASTQ：无法装配前识别物种，``species`` 省略时登记为 ``UNK``（gside 在管线内鉴定，
  物种特异分型不路由——需要血清型/DEC 时请显式给 species）；
- 幂等：已登记样本 ID 复用；samples.tsv 缺失时按标准表头新建。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bacmap.core.species_codes import UNK as _SPECIES_UNK
from bacmap.core.species_codes import species_code
from bacmap.core.utils import sha256_file as _sha256_file
from bacmap.tools._common import _validate_sample_id

_FASTA_EXTS = {".fna", ".fasta", ".fa"}
# `sample` 列语义 = dataset_id（历史列名保留，避免改 10 个 .smk 规则）；
# isolate/platform 为 v1.8 身份模型列；checksum 用于同名冲突检测；
# specimen（v1.10.27）为样本（送检编号），可空，后续由 `bacmap specimen import` 补录。
_HEADER = [
    "sample", "species", "R1", "R2", "longread",
    "assembly", "isolate", "platform", "checksum", "specimen",
]
_IDENTITY_COLUMNS = ("isolate", "platform", "checksum", "specimen")

_logger = logging.getLogger(__name__)

_READ_STEMS = (".fastq.gz", ".fq.gz", ".fastq.bz2", ".fq.bz2", ".fastq", ".fq")
_MATE_PAT = re.compile(r"^(?P<prefix>.+?)[_.]?(?P<mate>R?[12])(_001)?$", re.IGNORECASE)
_LONGREAD_SUFFIX_PAT = re.compile(
    r"^(?P<base>.+?)(?:__|_|-)(?:ont|nanopore|long|longread|lr|hifi|pacbio|pb)$",
    re.IGNORECASE,
)


def parse_dataset_name(stem: str) -> tuple[str, str, str]:
    """文件名 → (dataset_id, isolate_id, platform)。

    约定 ``<isolate>__<platform>[__<date>]``；不含 ``__`` 时前两者都取 stem、platform=unknown。
    例：``HZCPE-01__ilm__20261012`` → (...,``HZCPE-01``,``ilm``)。
    """
    parts = [p for p in stem.split("__")]
    if len(parts) >= 2 and parts[0]:
        return stem, parts[0], parts[1] or "unknown"
    return stem, stem, "unknown"


def _checksum(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        h.update(f"{p.name}\0{_sha256_file(p)}\n".encode())
    return h.hexdigest()


def _strip_read_ext(name: str) -> str:
    for ext in _READ_STEMS:
        if name.lower().endswith(ext):
            return name[: -len(ext)]
    return name


def scan_fasta_dir(fasta_dir: Path) -> list[Path]:
    """递归收集组装 FASTA（.fna/.fasta/.fa，大小写不敏感；.gz 不收——下游需明文）。

    v1.10.20 链接去重：外部工具（如 shigapass）常在子目录留指向原始组装的
    符号链接（``run/x.fasta -> ../x.fna``）。同一物理文件经不同文件名会被
    复合校验和（含文件名）误判为"不同内容"的 dataset 碰撞——这里按
    ``resolve()`` 去重，每个物理文件只保留排序在前的代表路径。
    """
    files = sorted(
        p for p in fasta_dir.rglob("*") if p.is_file() and p.suffix.lower() in _FASTA_EXTS
    )
    seen: set[Path] = set()
    deduped: list[Path] = []
    for fa in files:
        real = fa.resolve()
        if real in seen:
            continue
        seen.add(real)
        deduped.append(fa)
    return deduped


def scan_fastq_pairs(fastq_dir: Path) -> list[tuple[Path, Path | None]]:
    """递归识别 reads 配对（``*_R1/_R2``、``*_1/_2``，含 ``_001`` 变体，大小写不敏感）。

    以（父目录|前缀）为键配对；返回 (R1, R2) 列表，未配对的 R1 其 R2 为 None。
    """
    r1s: dict[str, Path] = {}
    r2s: dict[str, Path] = {}
    for p in sorted(fastq_dir.rglob("*")):
        if not p.is_file() or (
            ".fastq" not in p.name.lower() and ".fq" not in p.name.lower()
        ):
            continue
        stem = _strip_read_ext(p.name)
        m = _MATE_PAT.match(stem)
        if not m:
            continue
        key = f"{p.parent}|{m.group('prefix')}"
        if m.group("mate").upper() in ("R1", "1"):
            r1s[key] = p
        else:
            r2s[key] = p
    return [(r1s[k], r2s.get(k)) for k in sorted(r1s)]


def _gside_species_name(verdict: dict[str, Any]) -> str:
    """从 gside 原始 JSON 提取物种名：顶层 ``verdict``（多法仲裁）优先，
    回退 ``methods.<mode>.species``（单法运行时物种嵌在此层）。"""
    top = verdict.get("verdict")
    if isinstance(top, str) and top.strip():
        return top.strip()
    if isinstance(top, dict):
        name = str(top.get("species") or "").strip()
        if name:
            return name
    for m in (verdict.get("methods") or {}).values():
        if not isinstance(m, dict):
            continue
        name = str(m.get("species") or "").strip()
        if name:
            return name
        # ANI/mash/sourmash 走 MethodEnvelope：物种嵌在 result 里
        # （{"method": "ani", "result": {"species": ...}}），只看顶层会漏。
        nested = m.get("result")
        if isinstance(nested, dict):
            name = str(nested.get("species") or "").strip()
            if name:
                return name
    return ""


# 登记阶段的物种鉴定档位（v1.10.47）：marker 便宜但只认预设靶基因，对"表型基因
# 做物种标签"的种（如 CDI 的 tcdA/tcdB）会漏；漏了就补一档 ANI 再判，仍判不出
# 才跳过——绝不因为单档未命中就丢样本。档位名直接使用 gside 规范模式名。
@dataclass(frozen=True)
class SpeciesCall:
    """单株物种判定结果：``code`` 为空表示全部档位都未识别。"""

    code: str = ""
    method: str = ""
    attempts: tuple[dict[str, str], ...] = ()

    def tried(self) -> str:
        return "、".join(item.get("mode", "") for item in self.attempts)

    def summary(self) -> str:
        """逐档结论（含失败原因/ANI 命中），用于跳过原因与日志。"""
        parts: list[str] = []
        for item in self.attempts:
            text = f"{item.get('mode', '')}={item.get('species', '')}"
            extra: list[str] = []
            if item.get("error"):
                extra.append(f"error {item['error'][:60]}")
            if item.get("ani"):
                extra.append(f"ani {item['ani']}")
            if item.get("af"):
                extra.append(f"af {item['af']}")
            if extra:
                text += "(" + ", ".join(extra) + ")"
            parts.append(text)
        return "；".join(parts)


_UNRESOLVED_SPECIES_NAMES = frozenset(
    {
        "",
        "unknown",
        "unk",
        "n/a",
        "na",
        "none",
        "unidentified",
        "unclassified",
        "pending_gside",
        "pending_gspec",
    }
)


def _is_unresolved_species(name: str) -> bool:
    low = (name or "").strip().lower()
    return (
        not low
        or low in _UNRESOLVED_SPECIES_NAMES
        or low.startswith("not_")
        or species_code(name) == _SPECIES_UNK
    )


def _gside_verdict(
    fasta: Path, mode: str, timeout: int
) -> tuple[str, bool, dict[str, Any]]:
    """跑一档 ``gside scan --mode <mode>`` → ``(物种名, 调用是否成功)``。

    ``ran`` 为 False 表示调用失败或 gside 不可用；``ran`` 为 True 但名字为空
    表示这一档确实判不出。
    """
    try:
        proc = subprocess.run(
            ["gside", "scan", str(fasta), "--mode", mode],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", False, {}
    if proc.returncode != 0:
        return "", False, {}
    try:
        verdict = json.loads(proc.stdout)
    except ValueError:
        return "", False, {}
    if not isinstance(verdict, dict):
        return "", False, {}
    entry = (verdict.get("methods") or {}).get(mode) or {}
    name = _gside_species_name(verdict)
    if _is_unresolved_species(name):
        return "", True, entry if isinstance(entry, dict) else {}
    return name, True, entry if isinstance(entry, dict) else {}


def detect_species_call(
    fasta: Path, *, tiers: tuple[str, ...] = ("marker", "ani"), timeout: int = 120
) -> SpeciesCall:
    """按 ``tiers`` 逐档识别物种，返回命中的档位与全部尝试记录。"""
    attempts: list[dict[str, str]] = []
    for mode in tiers:
        name, ran, raw_entry = _gside_verdict(fasta, mode, timeout)
        if not ran:
            attempts.append({"mode": mode, "species": "unsupported"})
            continue
        entry: dict[str, Any] = raw_entry
        attempt: dict[str, str] = {"mode": mode, "species": name or "Unknown"}
        # 单法失败/未过阈值的原因必须留痕：否则"该档没命中"和"该档根本没跑起来"
        # 在结果里长得一模一样。
        nested = entry.get("result")
        result: dict[str, Any] = nested if isinstance(nested, dict) else entry
        if entry.get("error"):
            attempt["error"] = str(entry["error"])[:160]
        elif result.get("ani") is not None:
            attempt["ani"] = f"{float(result['ani']):.2f}"
            if result.get("aligned_fraction") is not None:
                attempt["af"] = f"{float(result['aligned_fraction']):.2f}"
        attempts.append(attempt)
        code = species_code(name) if name else ""
        if code and code != _SPECIES_UNK:
            return SpeciesCall(code=code, method=mode, attempts=tuple(attempts))
        # 本档判不出 → 升下一档（gside 认得但 bacmap 无对应码也视为未命中）。
    return SpeciesCall(attempts=tuple(attempts))


def detect_species(fasta: Path, timeout: int = 120) -> str:
    """gside 识别单株 → 三字母物种码；失败/未识别返回空串（兼容旧调用方）。"""
    return detect_species_call(fasta, timeout=timeout).code


def _load_table(home: Path) -> tuple[Path, list[str], list[list[str]]]:
    """读 samples.tsv → (路径, 表头, 行列表)；缺失/损坏给默认表头。

    v2（5 列）自动升级为 v3（8 列）：isolate 取原 sample、platform=unknown、checksum 空。
    """
    tsv = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    raw = tsv.read_text(encoding="utf-8-sig").splitlines() if tsv.is_file() else []
    header = raw[0].split("\t") if raw and raw[0].split("\t")[0] == "sample" else []
    body = [ln.split("\t") for ln in raw[1:] if ln.strip()] if header else []
    if not header:
        header = list(_HEADER)
    if "assembly" not in header:  # v1.x 四列表升级
        header.append("assembly")
    if "longread" not in header:  # v1.4.42 长读列（PLAN #4）
        r2_idx = header.index("R2") + 1 if "R2" in header else len(header)
        header.insert(r2_idx, "longread")
        # 同步在已有行插入空值（位置对齐）
        for parts in body:
            if len(parts) >= r2_idx:
                parts.insert(r2_idx, "")
    for col in _IDENTITY_COLUMNS:
        if col not in header:
            header.append(col)
    rows: list[list[str]] = []
    for parts in body:
        record = dict(zip(header, parts, strict=False))
        record.setdefault("isolate", record.get("sample", ""))
        record.setdefault("platform", "unknown")
        record.setdefault("checksum", "")
        record.setdefault("specimen", "")
        rows.append([str(record.get(col, "")) for col in header])
    return tsv, header, rows


_TSV_FORBIDDEN_CHARS = ("\x00", "\t", "\r", "\n")


def _validate_tsv_cell(value: str, label: str = "cell") -> str:
    if any(ch in value for ch in _TSV_FORBIDDEN_CHARS):
        raise ValueError(f"{label} 不得包含制表符、换行或 NUL 控制字符")
    return value


def _save_table(tsv: Path, header: list[str], rows: list[list[str]]) -> None:
    for col in header:
        _validate_tsv_cell(str(col), "header")
    for row in rows:
        for cell in row:
            _validate_tsv_cell(str(cell), "samples.tsv 字段")
    tsv.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join("\t".join(row) for row in rows)
    content = "\t".join(header) + "\n" + (body + "\n" if body else "")
    tmp = tsv.with_name(f".{tsv.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, tsv)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def list_libraries(home: Path) -> list[dict[str, str]]:
    """samples.tsv → 测序数据（library）行（列名→值）；缺失/损坏返回 []。

    v1.10.27 身份模型：``sample`` 列是 library ID，``isolate``/``specimen``
    指向上层实体。Web/API 的测序数据列表与样本详情都复用本函数。
    """
    _, header, rows = _load_table(Path(home))
    return [dict(zip(header, row, strict=False)) for row in rows]


def _existing(rows: list[list[str]], header: list[str], dataset_id: str) -> list[str] | None:
    idx = header.index("sample")
    for row in rows:
        if row[idx] == dataset_id:
            return row
    return None


def _guard_collision(
    existing: list[str],
    header: list[str],
    *,
    dataset_id: str,
    checksum: str,
    new_path: str,
) -> None:
    record = dict(zip(header, existing, strict=False))
    # v1.10.20 兜底：新文件 resolve 后与登记路径指向同一物理文件 → 必然同源
    # （复合校验和含文件名，同一文件的符号链接/换名副本会被误判"内容不同"）。
    old_path = record.get("assembly") or record.get("R1") or ""
    try:
        if old_path and Path(new_path).resolve() == Path(old_path).resolve():
            return
    except OSError:
        pass
    old_sum = record.get("checksum", "")
    if old_sum and checksum and old_sum != checksum:
        old_path = record.get("assembly") or record.get("R1") or ""
        raise ValueError(
            f"dataset id collision: {dataset_id!r} already registered with different content"
            f" (existing path: {old_path}; new path: {new_path}). "
            "Rename the file or use a distinct dataset id, e.g. "
            f"{dataset_id}__<platform>__<yyyymmdd>."
        )
    if not old_sum:
        old_path = record.get("assembly") or record.get("R1") or ""
        old_files = [Path(record[k]) for k in ("R1", "R2") if record.get(k)]
        if not old_files and record.get("assembly"):
            old_files = [Path(record["assembly"])]
        if old_files and all(p.is_file() for p in old_files):
            old_sum = _checksum(old_files)
            if old_sum != checksum:
                raise ValueError(
                    f"dataset id collision: {dataset_id!r} already registered with different "
                    f"content at {old_path} (legacy row, checksum recomputed). "
                    "Rename the file or use a distinct dataset id."
                )
        elif old_path and old_path != new_path:
            raise ValueError(
                f"dataset id collision: {dataset_id!r} is registered to {old_path}, "
                f"but this run points at {new_path}. Rename the file or use a distinct dataset id."
            )


_MODALITY_FIELDS = ("R1", "R2", "longread", "assembly")

_SAMPLES_LOCKS_GUARD = threading.Lock()
_SAMPLES_LOCKS: dict[str, threading.Lock] = {}


def ensure_samples_lock_link(config_dir: Path, workflows_dir: Path) -> None:
    """Keep ``config/samples.tsv.lock`` linked to the outer lock inode.

    The authoritative lock file lives in ``workflows_dir`` (outside the
    ``bacmap/`` directory swapped by ``runner.deploy()``) so concurrent
    deployments never unlink or split the lock inode.  Pointing the legacy
    ``config/samples.tsv.lock`` path at it via relative symlink preserves
    backward compatibility for external lock readers and tests.
    """
    auth_lock = Path(workflows_dir) / ".bacmap.samples.tsv.lock"
    config_dir.mkdir(parents=True, exist_ok=True)
    link_path = config_dir / "samples.tsv.lock"
    target = os.path.relpath(auth_lock, config_dir)
    try:
        if link_path.is_symlink() and os.readlink(link_path) == target:
            return
        tmp_link = config_dir / f".samples.tsv.lock.{os.getpid()}.{secrets.token_hex(4)}.lnk"
        try:
            os.symlink(target, tmp_link)
            os.replace(tmp_link, link_path)
        except BaseException:
            tmp_link.unlink(missing_ok=True)
            raise
    except OSError:
        _logger.debug("could not refresh legacy samples.tsv.lock symlink", exc_info=True)


@contextmanager
def samples_table_lock_for_workflows_dir(workflows_dir: Path) -> Iterator[None]:
    """Serialize samples.tsv updates and workflow deploys across threads/processes."""
    base = Path(workflows_dir)
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / ".bacmap.samples.tsv.lock"
    key = str(lock_path.resolve())
    with _SAMPLES_LOCKS_GUARD:
        tlock = _SAMPLES_LOCKS.setdefault(key, threading.Lock())
    with tlock, lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def _samples_table_lock(home: Path) -> Iterator[None]:
    """Serialize read-modify-write updates to samples.tsv across processes/threads."""
    workflows_dir = Path(home) / "workflows"
    with samples_table_lock_for_workflows_dir(workflows_dir):
        ensure_samples_lock_link(workflows_dir / "bacmap" / "config", workflows_dir)
        yield


def _resolve_input_path(raw: str, home: Path | None = None) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute() and home is not None:
        return Path(home) / path
    return path


def _record_checksum(record: dict[str, str], *, home: Path | None = None) -> str:
    """Composite content checksum covering every non-empty input modality."""
    paths = [
        _resolve_input_path(str(record.get(field) or ""), home)
        for field in _MODALITY_FIELDS
        if str(record.get(field) or "").strip()
    ]
    return _checksum(paths) if paths else ""


def _same_path_or_content(
    old_path: str, new_path: str, *, home: Path | None = None
) -> bool:
    try:
        old_p = _resolve_input_path(old_path, home)
        new_p = _resolve_input_path(new_path, home)
        if old_p.resolve() == new_p.resolve():
            return True
        if old_p.is_file() and new_p.is_file():
            return _sha256_file(old_p) == _sha256_file(new_p)
    except OSError:
        return False
    return False


def _legacy_checksum_matches(
    record: dict[str, str],
    stored: str,
    *,
    home: Path | None = None,
    full_checksum: str | None = None,
) -> bool:
    """Whether ``stored`` validates at least one legacy modality subset.

    Older releases wrote only R1+R2 (or only the single registering modality)
    into ``checksum`` even for hybrid samples.  Those rows are accepted and
    upgraded to the composite checksum on the next merge, while genuinely
    inconsistent stored checksums still fail closed.
    """
    full = _record_checksum(record, home=home) if full_checksum is None else full_checksum
    if not stored or stored == full:
        return True
    subsets: list[list[str]] = []
    for field in _MODALITY_FIELDS:
        if str(record.get(field) or "").strip():
            subsets.append([field])
    if record.get("R1") and record.get("R2"):
        subsets.append(["R1", "R2"])
    for fields in subsets:
        paths = [_resolve_input_path(str(record[field]), home) for field in fields]
        if stored == _checksum(paths):
            return True
    return False


def _apply_merged_metadata(
    record: dict[str, str],
    *,
    species: str,
    isolate: str,
    platform: str,
) -> None:
    old_species = str(record.get("species") or "").strip()
    new_species = str(species or "").strip()
    if (
        new_species
        and new_species.upper() != _SPECIES_UNK
        and (not old_species or old_species.upper() == _SPECIES_UNK)
    ):
        record["species"] = new_species

    old_isolate = str(record.get("isolate") or "").strip()
    if isolate and (not old_isolate or old_isolate == "unknown"):
        record["isolate"] = isolate

    old_platform = str(record.get("platform") or "").strip()
    if platform and (not old_platform or old_platform == "unknown"):
        record["platform"] = platform


def _merge_registration(
    row: list[str],
    header: list[str],
    *,
    dataset_id: str,
    incoming: dict[str, str],
    isolate: str = "",
    platform: str = "",
    species: str = "",
    home: Path | None = None,
) -> str:
    """Merge incoming input modalities into an existing samples.tsv row.

    Every modality is checked before replacement: an already-present modality
    may only be reused when it resolves to the same physical file or carries
    identical content; changed content always raises ``ValueError``.  Adding a
    previously empty modality (for example a long read to a short-read row, or
    short reads to a long-read-only row) is allowed; the stored composite
    checksum is recomputed across all populated modalities.
    """
    record = {
        col: str(row[idx]) if idx < len(row) else ""
        for idx, col in enumerate(header)
    }
    old = {field: str(record.get(field) or "").strip() for field in _MODALITY_FIELDS}
    old_sum = str(record.get("checksum") or "").strip()
    old_full = _record_checksum(old, home=home) if old_sum else ""
    if old_sum and not _legacy_checksum_matches(
        record, old_sum, home=home, full_checksum=old_full
    ):
        old_paths = [record[field] for field in _MODALITY_FIELDS if record.get(field)]
        raise ValueError(
            f"dataset id collision: {dataset_id!r} existing input files no longer "
            f"match the recorded checksum (existing paths: {old_paths}). "
            "Rename the file or use a distinct dataset id."
        )

    merged = dict(old)
    for field, raw_new in incoming.items():
        if field not in _MODALITY_FIELDS:
            continue
        new_path = str(raw_new or "").strip()
        if not new_path:
            continue
        old_path = merged.get(field, "")
        if old_path:
            if _same_path_or_content(old_path, new_path, home=home):
                continue
            raise ValueError(
                f"dataset id collision: {dataset_id!r} already registered "
                f"{field} with different content (existing: {old_path}; new: {new_path}). "
                f"Rename the file or use a distinct dataset id, e.g. "
                f"{dataset_id}__<platform>__<yyyymmdd>."
            )
        merged[field] = new_path

    merged_sum = _record_checksum(merged, home=home)
    if old_sum and merged_sum != old_sum:
        # A checksum change is legal when either (a) a new modality was added,
        # or (b) a legacy subset checksum validated above is being upgraded to
        # the full composite checksum of the unchanged existing modalities.
        added = any(merged[field] and not old[field] for field in _MODALITY_FIELDS)
        if not added and merged_sum != old_full:
            raise ValueError(
                f"dataset id collision: {dataset_id!r} merged content differs from "
                f"recorded checksum (existing paths unchanged)."
            )

    for field in _MODALITY_FIELDS:
        record[field] = merged.get(field, "")
    record["checksum"] = merged_sum
    _apply_merged_metadata(
        record,
        species=species,
        isolate=isolate,
        platform=platform,
    )

    if len(row) < len(header):
        row.extend([""] * (len(header) - len(row)))
    for idx, col in enumerate(header):
        row[idx] = str(record.get(col, ""))
    return merged_sum


def _ensure_isolates(
    home: Path,
    rows: list[list[str]],
    header: list[str],
    *,
    owner_user_id: str = "",
) -> None:
    """把本次登记触及的 samples.tsv 行同步进身份表（幂等；失败不阻断登记）。

    ``owner_user_id`` 只在新登记行上生效：已有样本/菌株的归属不会被后续
    登记静默改写（换归属走管理员接口）。调用方应只传入本轮新增/合并的行，
    避免扫描全表或误认领他人/遗留行。
    """
    if not rows or "isolate" not in header:
        return
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService

    idx = header.index("isolate")
    sidx = header.index("specimen") if "specimen" in header else None
    owner = owner_user_id or None
    try:
        with (
            IsolateService(home / "data" / "bacmap.sqlite") as svc,
            SpecimenService(home / "data" / "bacmap.sqlite") as specimens,
        ):
            for row in rows:
                isolate = row[idx] if len(row) > idx else ""
                specimen = row[sidx] if sidx is not None and len(row) > sidx else ""
                try:
                    if specimen:
                        specimens.ensure(specimen, owner_user_id=owner)
                    if isolate:
                        svc.ensure(isolate, specimen_id=specimen or None, owner_user_id=owner)
                except ValueError as exc:
                    _logger.warning(
                        "skipping isolate/specimen sync for isolate=%r specimen=%r: %s",
                        isolate,
                        specimen,
                        exc,
                    )
    except OSError as exc:  # 注册表不可写不应让数据登记失败（登记本身已完成）
        _logger.warning("isolate/specimen registry unavailable during sync: %s", exc)


def _count_gom_links(gom_db: Path, isolate_id: str) -> int:
    import sqlite3

    from bacmap.store._sqlite import sqlite_ro_uri

    with closing(
        sqlite3.connect(sqlite_ro_uri(gom_db), uri=True, timeout=30.0)
    ) as conn:
        conn.execute("PRAGMA busy_timeout = 30000")
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        n_index = 0
        if "strain_genotype_index" in tables:
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(strain_genotype_index)").fetchall()
            }
            if "isolate_id" in cols:
                n_index = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM strain_genotype_index "
                        "WHERE strain_id = ? OR isolate_id = ?",
                        (isolate_id, isolate_id),
                    ).fetchone()[0]
                )
            else:
                n_index = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM strain_genotype_index WHERE strain_id = ?",
                        (isolate_id,),
                    ).fetchone()[0]
                )
        n_obj = 0
        if "genome_objects" in tables:
            n_obj = int(
                conn.execute(
                    "SELECT COUNT(*) FROM genome_objects WHERE strain_id = ?",
                    (isolate_id,),
                ).fetchone()[0]
            )
    return n_index + n_obj


def isolate_links(home: Path, isolate_id: str) -> dict[str, int]:
    """菌株的关联计数（安全删除判定）：libraries/metadata/lab_results/gom/runs。"""
    counts = {"libraries": 0, "metadata": 0, "lab_results": 0, "gom": 0, "runs": 0}

    _tsv, header, rows = _load_table(home)
    if "isolate" in header:
        idx = header.index("isolate")
        counts["libraries"] = sum(
            1 for row in rows if len(row) > idx and row[idx] == isolate_id
        )

    data_db = home / "data" / "bacmap.sqlite"
    if data_db.is_file():
        from bacmap.store.lab_results import LabResultService
        from bacmap.store.strain_metadata import StrainMetadataService

        with StrainMetadataService(data_db) as meta:
            counts["metadata"] = 1 if meta.get(isolate_id) is not None else 0
        with LabResultService(data_db) as lab:
            counts["lab_results"] = len(lab.get_by_strain(isolate_id))

    gom_db = home / "gom.sqlite"
    if gom_db.is_file():
        counts["gom"] = _count_gom_links(gom_db, isolate_id)

    runs_db = home / "runs.sqlite"
    if runs_db.is_file():
        import sqlite3

        from bacmap.store._sqlite import sqlite_ro_uri

        with closing(
            sqlite3.connect(sqlite_ro_uri(runs_db), uri=True, timeout=30.0)
        ) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            rows = conn.execute("SELECT strain_ids FROM analysis_runs").fetchall()
        counts["runs"] = sum(
            1 for (raw,) in rows if isolate_id in json.loads(raw or "[]")
        )
    return counts


def delete_isolate(home: Path, isolate_id: str) -> dict[str, Any]:
    """安全删除菌株（v1.10.33）：仅允许无任何关联的空菌株。

    关联包括测序数据（samples.tsv isolate 列）、元数据、化验结果、GOM 对象/
    特征索引与运行记录。有关联时抛出 ValueError 并列出原因，不删除任何数据。
    """
    from bacmap.store.isolates import IsolateService

    db = home / "data" / "bacmap.sqlite"
    with _samples_table_lock(home), IsolateService(db) as isolates:
        if isolates.get(isolate_id) is None:
            return {"deleted": False, "isolate_id": isolate_id}
        links = isolate_links(home, isolate_id)
        blocked = {key: value for key, value in links.items() if value}
        if blocked:
            detail = ", ".join(f"{key}={value}" for key, value in blocked.items())
            raise ValueError(
                f"isolate {isolate_id!r} has linked data ({detail}); "
                "remove or archive those records first"
            )
        deleted = isolates.delete(isolate_id)
    return {"deleted": deleted, "isolate_id": isolate_id}


def delete_specimen(
    home: Path, specimen_id: str, *, force: bool = False
) -> dict[str, Any]:
    """删除样本（v1.10.27）：默认仅空样本；force 先解除关联再删。

    同步清理 ``samples.tsv`` 中该样本的 ``specimen`` 单元格（关联菌株的测序
    数据行），不删除任何菌株/测序数据/分析结果。
    """
    from bacmap.store.specimens import SpecimenService, validate_specimen_id

    if not validate_specimen_id(specimen_id):
        raise ValueError(f"invalid specimen id: {specimen_id!r}")

    with _samples_table_lock(home):
        tsv, header, rows = _load_table(home)
        db = home / "data" / "bacmap.sqlite"
        with SpecimenService(db) as specimens:
            result = specimens.delete(specimen_id, force=force)
        if result["deleted"]:
            from bacmap.store.lab_results import LabResultService
            from bacmap.store.specimen_metadata import SpecimenMetadataService

            with SpecimenMetadataService(db) as metadata:
                metadata.delete(specimen_id)
            with LabResultService(db) as labs:
                labs.delete_by_subject("specimen", specimen_id)

        updated_rows = 0
        if result["deleted"] and "specimen" in header:
            spec_idx = header.index("specimen")
            for row in rows:
                if len(row) > spec_idx and row[spec_idx] == specimen_id:
                    row[spec_idx] = ""
                    updated_rows += 1
            if updated_rows:
                _save_table(tsv, header, rows)
    return {**result, "specimen_id": specimen_id, "updated_tsv_rows": updated_rows}


def assign_specimens(  # noqa: C901 — 关联写路径集中在一处，拆分收益低于可读性损失
    home: Path,
    assignments: dict[str, str],
    *,
    by: str = "dataset",
    origin: str = "import",
) -> dict[str, Any]:
    """把已有登记数据关联到样本（v1.10.27，导入/补录入口）。

    ``assignments``: ``{标识: specimen_id}``；``by="dataset"`` 时标识是
    samples.tsv 的 sample 列（library/dataset id），``by="isolate"`` 时是菌株 ID。
    同时更新 samples.tsv 的 specimen 列、isolates.specimen_id 与 specimens 表；
    返回 ``{"updated": n, "specimens": [...], "missing": [...]}``。
    """
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService, validate_specimen_id

    if by not in ("dataset", "isolate"):
        raise ValueError("by must be 'dataset' or 'isolate'")
    for specimen in assignments.values():
        if not validate_specimen_id(specimen):
            raise ValueError(f"invalid specimen id: {specimen!r}")

    with _samples_table_lock(home):
        tsv, header, rows = _load_table(home)
        if "specimen" not in header:
            header.append("specimen")
        spec_idx = header.index("specimen")
        id_idx = header.index("sample" if by == "dataset" else "isolate")
        iso_idx = header.index("isolate") if "isolate" in header else None

        updated = 0
        matched: set[str] = set()
        used_specimens: set[str] = set()
        for row in rows:
            key = row[id_idx] if len(row) > id_idx else ""
            target = assignments.get(key)
            if target is None:
                continue
            matched.add(key)
            if len(row) <= spec_idx:
                row.extend([""] * (spec_idx + 1 - len(row)))
            row[spec_idx] = target
            updated += 1
            used_specimens.add(target)

        with (
            IsolateService(home / "data" / "bacmap.sqlite") as svc,
            SpecimenService(home / "data" / "bacmap.sqlite") as specimens,
        ):
            for specimen in used_specimens:
                specimens.ensure(specimen, origin=origin)
            for row in rows:
                key = row[id_idx] if len(row) > id_idx else ""
                target = assignments.get(key)
                if target is None:
                    continue
                isolate = (
                    (row[iso_idx] if iso_idx is not None and len(row) > iso_idx else "")
                    or (key if by == "isolate" else "")
                )
                if isolate:
                    svc.ensure(isolate, specimen_id=target)
                    svc.set_specimen(isolate, target)
        if updated:
            _save_table(tsv, header, rows)
            # 结果索引也同步身份映射；否则样本/菌株页的物种与结果数会停留在旧关联。
            gom_db = home / "gom.sqlite"
            if gom_db.is_file():
                from bacmap.store.strain_index import StrainGenotypeIndex

                try:
                    with StrainGenotypeIndex(gom_db) as index:
                        for row in rows:
                            key = row[id_idx] if len(row) > id_idx else ""
                            target = assignments.get(key)
                            if target is None:
                                continue
                            isolate = (
                                (
                                    row[iso_idx]
                                    if iso_idx is not None and len(row) > iso_idx
                                    else ""
                                )
                                or (key if by == "isolate" else "")
                            )
                            if by == "dataset":
                                index.set_identity(
                                    sample_id=key,
                                    specimen_id=target,
                                    new_isolate_id=isolate,
                                )
                            else:
                                index.set_identity(
                                    isolate_id=key, specimen_id=target
                                )
                except Exception:  # 索引同步失败不应回滚已完成的关联
                    _logger.warning("strain index identity sync failed", exc_info=True)
    return {
        "updated": updated,
        "specimens": sorted(used_specimens),
        "missing": sorted(set(assignments) - matched),
        "by": by,
        "tsv": str(tsv),
    }



def backfill_same_name_specimens(home: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """未关联菌株 → 同名样本回填（v1.10.34，一次性命令）。

    对 ``specimen_id`` 为空的菌株：若同名 specimen 不存在则创建（origin=backfill），
    再把 ``isolates.specimen_id`` 与 ``samples.tsv`` 的 ``specimen`` 列同步为该编号。
    幂等：已关联菌株跳过；不会改动已有样本编号。
    """
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService, validate_specimen_id

    db = home / "data" / "bacmap.sqlite"
    if dry_run:
        with IsolateService(db) as svc:
            rows = svc.list(limit=1_000_000)
        pending = [str(r["isolate_id"]) for r in rows if not r["specimen_id"]]
        invalid = [i for i in pending if not validate_specimen_id(i)]
        targets = [i for i in pending if validate_specimen_id(i)]
        return {
            "dry_run": True,
            "candidates": len(targets),
            "created": 0,
            "linked": 0,
            "updated_tsv_rows": 0,
            "skipped_invalid": invalid,
        }

    created = 0
    linked = 0
    updated_tsv_rows = 0
    with _samples_table_lock(home):
        with IsolateService(db) as svc:
            rows = svc.list(limit=1_000_000)
        pending = [str(r["isolate_id"]) for r in rows if not r["specimen_id"]]
        invalid = [i for i in pending if not validate_specimen_id(i)]
        targets = [i for i in pending if validate_specimen_id(i)]
        # tsv 的 specimen 列应镜像 isolates.specimen_id（含本次新建与既有链接）。
        desired: dict[str, str] = {
            str(r["isolate_id"]): str(r["specimen_id"])
            for r in rows
            if r["specimen_id"]
        }
        desired.update({i: i for i in targets})
        if targets:
            with (
                IsolateService(db) as svc,
                SpecimenService(db) as specimens,
            ):
                for isolate_id in targets:
                    existed = specimens.exists(isolate_id)
                    specimens.ensure(
                        isolate_id,
                        origin="backfill",
                        note="same-name specimen backfill (v1.10.34)",
                    )
                    if not existed:
                        created += 1
                    if svc.set_specimen(isolate_id, isolate_id):
                        linked += 1

        if desired:
            tsv, header, tsv_rows = _load_table(home)
            if "isolate" in header:
                if "specimen" not in header:
                    header.append("specimen")
                spec_idx = header.index("specimen")
                iso_idx = header.index("isolate")
                for row in tsv_rows:
                    isolate = row[iso_idx] if len(row) > iso_idx else ""
                    target = desired.get(isolate)
                    if not target:
                        continue
                    if len(row) <= spec_idx:
                        row.extend([""] * (spec_idx + 1 - len(row)))
                    if row[spec_idx] != target:
                        row[spec_idx] = target
                        updated_tsv_rows += 1
                if updated_tsv_rows:
                    _save_table(tsv, header, tsv_rows)
    return {
        "created": created,
        "linked": linked,
        "updated_tsv_rows": updated_tsv_rows,
        "skipped_invalid": invalid,
    }


def _scan_unpaired_longreads(
    fastq_dir: Path, pairs: list[tuple[Path, Path | None]]
) -> list[tuple[Path, str]]:
    """识别长读 FASTQ（读长≥1kb），返回 (path, platform) 列表。

    排除已配对（R1+R2 都有）的文件；单端 "R1"（无 R2）也参与探测——
    文件名尾部数字（如 ONT-001）会被 _MATE_PAT 误判为 mate 标记，
    但读长探测（≥1kb）能正确区分长读与真正的单端短读。
    """
    from bacmap.core.fastq_probe import classify, probe_file

    paired = set()
    for r1, r2 in pairs:
        if r2 is not None:
            paired.add(r1.resolve())
            paired.add(r2.resolve())
        else:
            # 单端（无 R2）：不排除，可能是长读（文件名误匹配 mate 模式）
            pass

    results: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for p in sorted(fastq_dir.rglob("*")):
        if not p.is_file() or p.resolve() in paired or p.resolve() in seen:
            continue
        if ".fastq" not in p.name.lower() and ".fq" not in p.name.lower():
            continue
        seen.add(p.resolve())
        try:
            probe = probe_file(p, sample_reads=200)
            if probe.median_len >= 1000:
                platform = classify(probe)
                if platform in ("nanopore", "pacbio_hifi"):
                    results.append((p, platform))
        except (OSError, ValueError):
            continue
    return results

_SAMPLE_SHEET_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _sheet_species(raw_species: str) -> str:
    from bacmap.core.pathogen_registry import resolve_species

    if not raw_species or raw_species.upper() in {"UNK", "未知"}:
        return "UNK"
    if len(raw_species) > 128:
        raise ValueError("species 单元格过长（上限 128 字符）")
    resolved = resolve_species(raw_species)
    if resolved is None:
        raise ValueError(
            f"无法识别物种：{raw_species!r}（推荐三字母码 SEN/SBO/SAL、"
            "SDY/SFL/SBY/SSO/SHI、ECO/VPA，或留空）"
        )
    return resolved


def _sheet_paths(home: Path, raw: dict[str, Any]) -> dict[str, str]:
    paths: dict[str, str] = {}
    for field in _MODALITY_FIELDS:
        raw_path = str(raw.get(field) or "").strip()
        if not raw_path:
            paths[field] = ""
            continue
        if len(raw_path) > 4096:
            raise ValueError(f"{field} 路径过长（上限 4096 字符）")
        _validate_tsv_cell(raw_path, f"{field} 路径")
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = home / path
        path = path.resolve()
        if not path.is_file():
            raise ValueError(f"{field} 文件不存在：{raw_path}")
        resolved_s = _validate_tsv_cell(str(path), f"{field} 路径")
        paths[field] = resolved_s
    if bool(paths["R1"]) != bool(paths["R2"]):
        raise ValueError("R1 与 R2 必须成对填写")
    if not any(paths.values()):
        raise ValueError("至少填写 R1+R2、longread 或 assembly 之一")
    return paths


def normalise_sample_sheet_row(home: Path, raw: dict[str, Any]) -> dict[str, str]:
    """校验并规范化一行测序数据登记表（Web XLSX 上传解析与任务登记共用）。

    路径可写绝对路径或相对 ``BACMAP_HOME`` 的路径，必须解析为存在的文件；
    物种空/UNK 保留 UNK，其余经 ``resolve_species`` 归一为三字母码；R1/R2 必须
    成对，且 R1+R2 / longread / assembly 至少填一项。非法输入抛 ValueError。
    """
    from bacmap.store.specimens import validate_specimen_id

    sid = str(raw.get("sample") or "").strip()
    if not _validate_sample_id(sid):
        raise ValueError(
            f"sample ID 非法：{sid!r}（仅允许 A-Z a-z 0-9 . _ -，且不能是 . 或 ..）"
        )
    if len(sid) > 128:
        raise ValueError(f"sample ID 过长：{sid[:32]!r}…（上限 128 字符）")
    species = _sheet_species(str(raw.get("species") or "").strip())
    paths = _sheet_paths(home, raw)
    isolate = str(raw.get("isolate") or "").strip() or sid
    if not _validate_sample_id(isolate) or len(isolate) > 128:
        raise ValueError(
            f"isolate 非法：{isolate!r}（仅允许 A-Z a-z 0-9 . _ -，上限 128 字符）"
        )
    platform = str(raw.get("platform") or "").strip() or "unknown"
    if len(platform) > 128:
        raise ValueError("platform 单元格过长（上限 128 字符）")
    specimen = str(raw.get("specimen") or "").strip()
    if specimen and not validate_specimen_id(specimen):
        raise ValueError(
            f"specimen 非法：{specimen!r}（仅允许 A-Z a-z 0-9 . _ -，上限 128 字符）"
        )
    for label, value in (
        ("isolate", isolate),
        ("platform", platform),
        ("specimen", specimen),
    ):
        if any(ch in value for ch in ("\t", "\r", "\n")):
            raise ValueError(f"{label} 不能包含制表符或换行")
    return {
        "sample": sid,
        "species": species,
        "R1": paths["R1"],
        "R2": paths["R2"],
        "longread": paths["longread"],
        "assembly": paths["assembly"],
        "isolate": isolate,
        "platform": platform,
        "specimen": specimen,
    }


def _specimen_owner(home: Path, specimen_id: str) -> str:
    """只读查询 data/bacmap.sqlite::specimens 的 owner_user_id（无记录返回空串）。"""
    if not specimen_id:
        return ""
    db = Path(home) / "data" / "bacmap.sqlite"
    if not db.is_file():
        return ""
    import sqlite3

    from bacmap.store._sqlite import sqlite_ro_uri

    with closing(
        sqlite3.connect(sqlite_ro_uri(db), uri=True, timeout=10.0)
    ) as conn:
        conn.execute("PRAGMA busy_timeout = 10000")
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'specimens'"
        ).fetchone()
        if has_table is None:
            return ""
        row = conn.execute(
            "SELECT owner_user_id FROM specimens WHERE specimen_id = ?",
            (specimen_id,),
        ).fetchone()
    return str(row[0] or "") if row is not None else ""


def _assert_owner_allowed(
    home: Path,
    dataset_id: str,
    isolate_id: str,
    owner_user_id: str,
    *,
    specimen_id: str = "",
) -> None:
    """写 samples.tsv 前校验样本、菌株与送检样本归属，禁止覆盖或挂接他人名下实体。"""
    if not owner_user_id:
        return
    from bacmap.store.catalog import owner_for_isolate, sample_owner

    current_sample_owner = sample_owner(home, dataset_id)
    if current_sample_owner and current_sample_owner != owner_user_id:
        raise ValueError(f"samples are assigned to another user: {dataset_id}")
    if isolate_id:
        current_iso_owner = owner_for_isolate(home, isolate_id)
        if current_iso_owner and current_iso_owner != owner_user_id:
            raise ValueError(f"samples are assigned to another user: {dataset_id}")
    if specimen_id:
        current_spec_owner = _specimen_owner(home, specimen_id)
        if current_spec_owner and current_spec_owner != owner_user_id:
            raise ValueError(
                f"specimen {specimen_id!r} belongs to another user: {dataset_id}"
            )


def _merge_sheet_row(
    home: Path,
    existing: list[str],
    header: list[str],
    record: dict[str, str],
    *,
    owner_user_id: str,
) -> None:
    """既有 samples.tsv 行的登记表合并（冲突/幂等由 ``_merge_registration`` 判定）。"""
    sid = record["sample"]
    _assert_owner_allowed(
        home,
        sid,
        record["isolate"],
        owner_user_id,
        specimen_id=record["specimen"],
    )
    _merge_registration(
        existing,
        header,
        dataset_id=sid,
        incoming={field: record.get(field, "") for field in _MODALITY_FIELDS},
        isolate=record["isolate"],
        platform=record["platform"],
        species=record.get("species", ""),
        home=home,
    )
    specimen = record["specimen"]
    if specimen and "specimen" in header:
        idx = header.index("specimen")
        if len(existing) <= idx:
            existing.extend([""] * (idx + 1 - len(existing)))
        if not existing[idx]:
            existing[idx] = specimen


def register_sample_sheet_rows(
    home: Path,
    rows: list[dict[str, Any]],
    *,
    owner_user_id: str = "",
) -> dict[str, Any]:
    """把 Web XLSX 登记表解析后的行合并进 samples.tsv（analyze 任务首步调用）。

    与目录登记共用同一冲突/幂等规则：同 ID 同内容复用、补充新模态允许、
    改已有文件内容报错；所有路径经 ``normalise_sample_sheet_row`` 解析为绝对
    路径并确认存在。写 samples.tsv 仍只发生在 analyze 工作流内（ADR-07）。
    """
    if not isinstance(rows, list) or not rows:
        raise ValueError("sample sheet has no rows")
    normalised: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, raw in enumerate(rows, start=2):
        if not isinstance(raw, dict):
            raise ValueError(f"sample sheet row {index}: expected object")
        try:
            record = normalise_sample_sheet_row(home, raw)
        except ValueError as exc:
            raise ValueError(f"sample sheet row {index}: {exc}") from exc
        sid = record["sample"]
        if sid in seen:
            raise ValueError(f"sample sheet row {index}: duplicate sample id {sid!r}")
        seen.add(sid)
        normalised.append(record)

    touched_rows: list[list[str]] = []
    with _samples_table_lock(home):
        tsv, header, table_rows = _load_table(home)
        samples: list[str] = []
        added = 0
        for record in normalised:
            sid = record["sample"]
            existing = _existing(table_rows, header, sid)
            if existing is None:
                _assert_owner_allowed(
                    home,
                    sid,
                    record["isolate"],
                    owner_user_id,
                    specimen_id=record["specimen"],
                )
                record["checksum"] = _record_checksum(record, home=home)
                new_row = [str(record.get(col, "")) for col in header]
                table_rows.append(new_row)
                touched_rows.append(new_row)
                added += 1
            else:
                _merge_sheet_row(
                    home, existing, header, record, owner_user_id=owner_user_id
                )
                touched_rows.append(existing)
            samples.append(sid)
        _save_table(tsv, header, table_rows)
    _ensure_isolates(home, touched_rows, header, owner_user_id=owner_user_id)
    return {
        "samples": samples,
        "added": added,
        "reused": len(samples) - added,
        "skipped": [],
        "samples_tsv": str(tsv),
    }


def register_sample_sheet_file(
    home: Path,
    sample_sheet_id: str,
    *,
    owner_user_id: str = "",
) -> dict[str, Any]:
    """读取服务端保存的 XLSX 解析结果（uploads/sample_sheets/<id>/rows.json）。"""
    if not isinstance(sample_sheet_id, str) or not _SAMPLE_SHEET_ID_RE.fullmatch(
        sample_sheet_id
    ):
        raise ValueError(f"invalid sample_sheet_id: {sample_sheet_id!r}")
    rows_path = home / "uploads" / "sample_sheets" / sample_sheet_id / "rows.json"
    if not rows_path.is_file():
        raise FileNotFoundError(f"sample sheet upload not found: {sample_sheet_id}")
    try:
        payload = json.loads(rows_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"sample sheet upload is unreadable: {exc}") from exc
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("sample sheet upload has no rows")
    return register_sample_sheet_rows(home, rows, owner_user_id=owner_user_id)


def register_fastas(
    home: Path, fasta_dir: Path, species: str = "", *, owner_user_id: str = ""
) -> dict[str, Any]:
    """组装 FASTA 目录登记（assembly 列）。species 省略时逐株 gside 自动识别；
    识别失败的文件跳过并在 ``skipped`` 中列明原因。

    同名冲突策略（v1.8）：同一 dataset id 仅当内容哈希一致时幂等复用；
    路径或内容不同立即报错，绝不静默分析旧文件。
    """
    files = scan_fasta_dir(fasta_dir)
    if not files:
        raise FileNotFoundError(f"目录内未找到组装 FASTA（.fna/.fasta/.fa）：{fasta_dir}")

    # Pre-check existing species outside the lock so slow gside detection does
    # not hold the samples.tsv lock.
    _, snap_header, snap_rows = _load_table(home)
    snap_sp_idx = snap_header.index("species") if "species" in snap_header else -1
    pre_calls: dict[Path, SpeciesCall] = {}
    for fa in files:
        sid, _iso, _plat = parse_dataset_name(fa.stem)
        if not _validate_sample_id(sid):
            continue
        snap_row = _existing(snap_rows, snap_header, sid)
        existing_sp = (
            snap_row[snap_sp_idx].strip()
            if snap_row is not None and 0 <= snap_sp_idx < len(snap_row)
            else ""
        )
        need_detect = snap_row is None or not existing_sp or existing_sp.upper() == _SPECIES_UNK
        fa_key = fa.resolve()
        if species:
            pre_calls[fa_key] = SpeciesCall(code=species, method="explicit")
        elif need_detect:
            pre_calls[fa_key] = detect_species_call(fa)

    samples: list[str] = []
    detected: dict[str, str] = {}
    methods: dict[str, str] = {}
    skipped: list[dict[str, str]] = []
    touched_rows: list[list[str]] = []
    added = 0
    with _samples_table_lock(home):
        tsv, header, rows = _load_table(home)
        for fa in files:
            sid, isolate, platform = parse_dataset_name(fa.stem)
            if not _validate_sample_id(sid):
                skipped.append(
                    {
                        "file": str(fa),
                        "reason": f"非法 dataset id {sid!r}（允许 A-Za-z0-9._-，且不得为 . / ..）",
                    }
                )
                continue
            _assert_owner_allowed(home, sid, isolate, owner_user_id)
            row = _existing(rows, header, sid)
            call = pre_calls.get(fa.resolve())
            if row is not None:
                _merge_registration(
                    row,
                    header,
                    dataset_id=sid,
                    incoming={"assembly": str(fa.resolve())},
                    isolate=isolate,
                    platform=platform,
                    species=call.code if call and call.code else "",
                    home=home,
                )
                touched_rows.append(row)
                if sid not in samples:
                    samples.append(sid)
                continue
            if call is None:
                call = (
                    SpeciesCall(code=species, method="explicit")
                    if species
                    else detect_species_call(fa)
                )
            if not call.code:
                reason = (
                    f"物种未识别（{call.summary()}）"
                    if call.attempts
                    else "物种未识别（gside 不可用）"
                )
                skipped.append({"file": str(fa), "reason": reason})
                continue
            code = call.code
            detected[sid] = code
            methods[sid] = call.method
            record = {
                "sample": sid,
                "species": code,
                "R1": "",
                "R2": "",
                "longread": "",
                "assembly": str(fa.resolve()),
                "isolate": isolate,
                "platform": platform,
                "checksum": "",
            }
            record["checksum"] = _record_checksum(record, home=home)
            new_row = [record.get(col, "") for col in header]
            rows.append(new_row)
            touched_rows.append(new_row)
            if sid not in samples:
                samples.append(sid)
            added += 1

        _save_table(tsv, header, rows)
    _ensure_isolates(home, touched_rows, header, owner_user_id=owner_user_id)
    return {
        "samples": samples,
        "added": added,
        "reused": len(samples) - added,
        "skipped": skipped,
        "detected": detected,
        "detected_methods": methods,
        "samples_tsv": str(tsv),
    }


def _match_hybrid_shortread_row(
    rows: list[list[str]],
    header: list[str],
    stem: str,
    sid: str,
    isolate: str,
) -> tuple[str, str, list[str] | None]:
    """按精确 ID 或去除常见长读后缀（_ont/_nanopore/_lr/_long/__ont 等）匹配已有短读行。"""
    row = _existing(rows, header, sid)
    if row is not None:
        return sid, isolate, row
    m_lr = _LONGREAD_SUFFIX_PAT.match(stem)
    if not m_lr:
        return sid, isolate, None
    base_sid = m_lr.group("base")
    if not _validate_sample_id(base_sid):
        return sid, isolate, None
    cand = _existing(rows, header, base_sid)
    r1_idx = header.index("R1") if "R1" in header else -1
    r2_idx = header.index("R2") if "R2" in header else -1
    if (
        cand is None
        or r1_idx < 0
        or r2_idx < 0
        or len(cand) <= max(r1_idx, r2_idx)
        or not cand[r1_idx].strip()
        or not cand[r2_idx].strip()
    ):
        return sid, isolate, None
    iso_idx = header.index("isolate") if "isolate" in header else -1
    eff_iso = (
        cand[iso_idx].strip()
        if iso_idx >= 0 and len(cand) > iso_idx and cand[iso_idx].strip()
        else base_sid
    )
    return base_sid, eff_iso, cand


def register_fastqs_dir(
    home: Path, fastq_dir: Path, species: str = "", *, owner_user_id: str = ""
) -> dict[str, Any]:
    """reads 目录登记（R1/R2 列 + 长读自动检测→longread 列）。

    短读配对→R1/R2；未配对且读长≥1kb→longread（PLAN #4 flye/unicycler 路径）。

    同名冲突策略同 ``register_fastas``：按 R1+R2 内容哈希判断。
    """
    pairs = scan_fastq_pairs(fastq_dir)
    # 长读检测放在早退之前：纯长读目录（无 R1/R2 配对）也合法
    longreads = _scan_unpaired_longreads(fastq_dir, pairs)
    if not pairs and not longreads:
        raise FileNotFoundError(
            f"目录内未识别到 FASTQ 配对（*_R1/_R2 或 *_1/_2）或长读文件：{fastq_dir}"
        )
    longread_paths = {p.resolve() for p, _ in longreads}
    samples: list[str] = []
    skipped: list[dict[str, str]] = []
    detected_platforms: dict[str, str] = {}
    touched_rows: list[list[str]] = []
    added = 0
    with _samples_table_lock(home):
        tsv, header, rows = _load_table(home)
        for r1, r2 in pairs:
            if r2 is None and r1.resolve() in longread_paths:
                continue
            m = _MATE_PAT.match(_strip_read_ext(r1.name))
            stem = m.group("prefix") if m else r1.stem
            sid, isolate, platform = parse_dataset_name(stem)
            if not _validate_sample_id(sid):
                skipped.append(
                    {
                        "file": str(r1),
                        "reason": f"非法 dataset id {sid!r}（允许 A-Za-z0-9._-，且不得为 . / ..）",
                    }
                )
                continue
            if r2 is None:
                skipped.append({"file": str(r1), "reason": "单端 reads（管线需双端配对）"})
                continue
            _assert_owner_allowed(home, sid, isolate, owner_user_id)
            row = _existing(rows, header, sid)
            if row is not None:
                _merge_registration(
                    row,
                    header,
                    dataset_id=sid,
                    incoming={"R1": str(r1.resolve()), "R2": str(r2.resolve())},
                    isolate=isolate,
                    platform=platform,
                    species=species,
                    home=home,
                )
                touched_rows.append(row)
                if sid not in samples:
                    samples.append(sid)
                continue
            record = {
                "sample": sid,
                "species": species or "UNK",
                "R1": str(r1.resolve()),
                "R2": str(r2.resolve()),
                "longread": "",
                "assembly": "",
                "isolate": isolate,
                "platform": platform,
                "checksum": "",
            }
            record["checksum"] = _record_checksum(record, home=home)
            new_row = [record.get(col, "") for col in header]
            rows.append(new_row)
            touched_rows.append(new_row)
            if sid not in samples:
                samples.append(sid)
            added += 1

        # 长读登记（PLAN #4：_scan_unpaired_longreads 已在上方调用）
        for lr_path, lr_platform in longreads:
            stem = _strip_read_ext(lr_path.name)
            sid, isolate, _ = parse_dataset_name(stem)
            if not _validate_sample_id(sid):
                skipped.append({"file": str(lr_path), "reason": f"非法 dataset id {sid!r}"})
                continue
            sid, isolate, row = _match_hybrid_shortread_row(
                rows, header, stem, sid, isolate
            )
            detected_platforms[sid] = lr_platform
            _assert_owner_allowed(home, sid, isolate, owner_user_id)
            if row is not None:
                # 已有短读记录 → 合并 longread（混合组装 unicycler 路径），同步
                # 复合 checksum 并校验内容冲突。
                _merge_registration(
                    row,
                    header,
                    dataset_id=sid,
                    incoming={"longread": str(lr_path.resolve())},
                    isolate=isolate,
                    platform=lr_platform,
                    species=species,
                    home=home,
                )
                touched_rows.append(row)
                if sid not in samples:
                    samples.append(sid)
                continue
            # 纯长读样本（flye 路径）
            record = {
                "sample": sid,
                "species": species or "UNK",
                "R1": "",
                "R2": "",
                "longread": str(lr_path.resolve()),
                "assembly": "",
                "isolate": isolate,
                "platform": lr_platform,
                "checksum": "",
            }
            record["checksum"] = _record_checksum(record, home=home)
            new_row = [record.get(col, "") for col in header]
            rows.append(new_row)
            touched_rows.append(new_row)
            if sid not in samples:
                samples.append(sid)
            added += 1

        _save_table(tsv, header, rows)
    _ensure_isolates(home, touched_rows, header, owner_user_id=owner_user_id)
    return {
        "samples": samples,
        "added": added,
        "reused": len(samples) - added,
        "skipped": skipped,
        "detected": {"longread_platforms": detected_platforms},
        "samples_tsv": str(tsv),
    }
