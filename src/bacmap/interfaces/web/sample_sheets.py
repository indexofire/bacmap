"""Web XLSX 测序数据登记表（v1.10.97）。

流程：任务页下载 XLSX 模板填写 → 上传到任务页 → 服务端解析并校验字段 →
保存为 ``uploads/sample_sheets/<upload_id>/`` → 创建带 ``sample_sheet_id`` 的
``analyze`` 任务。**上传本身不写 samples.tsv**：真正的登记表合并发生在
``analyze_workflow`` 首步 ``_step_register_inputs``（ADR-07 写操作只经任务层）。

支持标准列 ``sample/species/R1/R2/longread/assembly/isolate/platform/specimen``；
路径可写绝对路径或相对 ``BACMAP_HOME`` 的路径；物种接受三字母码（如
``SEN``=肠道沙门菌、``SBO``=邦戈尔沙门菌、``SAL``=沙门菌属、``SDY/SFL/SBY/SSO``=
4 个志贺菌群、``ECO`` 等）、gside 当前标签（如 ``Salmonella_enterica``）或显示名，
留空为 ``UNK``。``species`` 在登记时归一为三字母码。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import uuid
import zipfile
import zlib
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from bacmap.interfaces.web.auth import require_csrf
from bacmap.interfaces.web.rbac import (
    Permission,
    actor,
    has_permission,
    require_permission,
)
from bacmap.store.users import Role
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine
from bacmap.workflow.samples_registry import list_libraries, normalise_sample_sheet_row

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_ZIP_ENTRIES = 256
MAX_ZIP_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ROWS = 1000
TEMPLATE_FILENAME = "bacmap_samples_template.xlsx"
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_PATH_FIELDS = ("R1", "R2", "longread", "assembly")
_READ_SUFFIXES = (".fastq.gz", ".fq.gz", ".fastq.bz2", ".fq.bz2", ".fastq", ".fq")
_ASSEMBLY_SUFFIXES = (".fasta.gz", ".fna.gz", ".fa.gz", ".fasta", ".fna", ".fa")
_PROTECTED_DIRS = frozenset(
    {
        "data",
        "config",
        "imports",
        "uploads",
        "research",
        "results",
        "runs",
        "workspaces",
        "workflows",
    }
)
_PROTECTED_FILES = frozenset(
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
_PROTECTED_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db"})
_COLUMNS = (
    "sample",
    "species",
    "R1",
    "R2",
    "longread",
    "assembly",
    "isolate",
    "platform",
    "specimen",
)


def _norm_header(value: Any) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[\s_\-()（）:：/]+", "", text)


_HEADER_ALIASES: dict[str, str] = {
    "sample": "sample",
    "sampleid": "sample",
    "测序数据id": "sample",
    "测序数据编号": "sample",
    "数据集id": "sample",
    "文库id": "sample",
    "library": "sample",
    "libraryid": "sample",
    "species": "species",
    "speciesname": "species",
    "物种": "species",
    "物种名": "species",
    "物种名称": "species",
    "物种代码": "species",
    "物种编码": "species",
    "r1": "R1",
    "r1文件": "R1",
    "r1file": "R1",
    "r1路径": "R1",
    "read1": "R1",
    "r2": "R2",
    "r2文件": "R2",
    "r2file": "R2",
    "r2路径": "R2",
    "read2": "R2",
    "longread": "longread",
    "longreadfile": "longread",
    "长读": "longread",
    "长读文件": "longread",
    "长读路径": "longread",
    "longread文件": "longread",
    "assembly": "assembly",
    "assemblyfile": "assembly",
    "组装文件": "assembly",
    "组装路径": "assembly",
    "组装fasta": "assembly",
    "组装fasta文件": "assembly",
    "fasta": "assembly",
    "isolate": "isolate",
    "isolateid": "isolate",
    "菌株id": "isolate",
    "菌株编号": "isolate",
    "platform": "platform",
    "平台": "platform",
    "测序平台": "platform",
    "specimen": "specimen",
    "specimenid": "specimen",
    "样本编号": "specimen",
}


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _row_record(values: list[Any], mapping: dict[str, int]) -> dict[str, str]:
    """当前行 → 标准列字典（缺失列/缺失单元格为空串）。"""
    record: dict[str, str] = {}
    for col in _COLUMNS:
        idx = mapping.get(col)
        record[col] = (
            _cell_text(values[idx])
            if idx is not None and idx < len(values)
            else ""
        )
    return record


def _has_allowed_sequence_suffix(field: str, name: str) -> bool:
    lower = name.lower()
    allowed = _ASSEMBLY_SUFFIXES if field == "assembly" else _READ_SUFFIXES
    return any(lower.endswith(ext) for ext in allowed)


def _validate_confined_lexical(root: Path, raw_path: Path, field: str) -> None:
    """Enforce root confinement & symlink absence before calling ``resolve()``.

    Rejects out-of-root paths purely from lexical normalization so restricted
    users cannot probe host paths/symlinks outside ``root``, and rejects in-root
    symlinks before inspecting symlink targets.
    """
    try:
        lexical = Path(os.path.abspath(raw_path)).relative_to(root)
    except ValueError as exc:
        raise ValueError(f"{field} 路径超出允许目录范围") from exc
    if ".." in raw_path.parts:
        raise ValueError(f"{field} 路径超出允许目录范围")
    if lexical.parts and lexical.parts[0] in _PROTECTED_DIRS:
        raise ValueError(f"{field} 路径位于受保护的 bacmap 目录内")
    probe = root
    for idx, part in enumerate(lexical.parts):
        probe = probe / part
        try:
            is_link = probe.is_symlink()
        except OSError as exc:
            raise ValueError(f"{field} 路径无效") from exc
        if is_link:
            if idx == len(lexical.parts) - 1:
                raise ValueError(f"{field} 路径不允许使用符号链接")
            raise ValueError(f"{field} 路径不允许穿越符号链接")


def _validate_confined_path(root: Path, raw_path: Path, target: Path, field: str) -> None:
    _validate_confined_lexical(root, raw_path, field)
    if target != root and root not in target.parents:
        raise ValueError(f"{field} 路径超出允许目录范围")
    relative = target.relative_to(root) if target != root else Path(".")
    if relative.parts and relative.parts[0] in _PROTECTED_DIRS:
        raise ValueError(f"{field} 路径位于受保护的 bacmap 目录内")


def _validate_row_paths(
    home: Path, cells: dict[str, str], *, restrict_paths: bool
) -> None:
    """在触盘判存在前校验文件后缀、敏感目录/文件及普通用户的根目录隔离。

    ``restrict_paths=True``（无 ``DATA_READ_ALL`` 权限的 ``Role.USER``）：
    必须在 ``resolve()`` / ``is_file()`` 之前拦截越界路径与符号链接，避免借错误消息
    探测宿主机任意路径或符号链接目标（existence/target oracle）或读取受保护文件。
    """
    root = home.resolve()
    for field in _PATH_FIELDS:
        raw = (cells.get(field) or "").strip()
        if not raw:
            continue
        if len(raw) > 4096:
            raise ValueError(f"{field} 路径过长（上限 4096 字符）")
        if "\x00" in raw:
            raise ValueError(f"{field} 路径无效")
        raw_path = Path(raw).expanduser()
        if not raw_path.is_absolute():
            raw_path = root / raw_path
        if restrict_paths:
            _validate_confined_lexical(root, raw_path, field)
        if not _has_allowed_sequence_suffix(field, raw_path.name):
            raise ValueError(f"{field} 文件格式不支持（需 FASTQ/FASTA 序列文件）")
        try:
            target = raw_path.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"{field} 路径无效") from exc
        if restrict_paths:
            _validate_confined_path(root, raw_path, target, field)
        if target.name in _PROTECTED_FILES or target.suffix.lower() in _PROTECTED_SUFFIXES:
            raise ValueError(f"{field} 不能引用受保护的系统文件")
        if not _has_allowed_sequence_suffix(field, target.name):
            raise ValueError(f"{field} 文件格式不支持（需 FASTQ/FASTA 序列文件）")


def _resolve_sheet_path(root: Path, raw: str) -> str | None:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = root / p
    try:
        return str(p.resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def denied_owned_paths(
    home: Path, rows: list[dict[str, str]], username: str
) -> list[str]:
    """Role.USER 上传校验：禁止引用已登记在他人/无主样本上的测序文件路径。"""
    from bacmap.store.catalog import sample_owners

    registered: dict[str, set[str]] = {}
    root = home.resolve()
    for lib in list_libraries(home):
        lib_id = (lib.get("sample") or "").strip()
        if not lib_id:
            continue
        for field in _PATH_FIELDS:
            raw = (lib.get(field) or "").strip()
            if not raw:
                continue
            key = _resolve_sheet_path(root, raw)
            if key is None:
                continue
            registered.setdefault(key, set()).add(lib_id)
    if not registered:
        return []

    hits: list[tuple[str, str, set[str]]] = []
    matched_libs: set[str] = set()
    for row in rows:
        for field in _PATH_FIELDS:
            raw = (row.get(field) or "").strip()
            if not raw:
                continue
            key = _resolve_sheet_path(root, raw)
            if key is None:
                continue
            libs = registered.get(key)
            if not libs:
                continue
            hits.append((field, key, libs))
            matched_libs.update(libs)
    if not matched_libs:
        return []

    owners = sample_owners(home, sorted(matched_libs))
    denied: set[str] = set()
    for field, key, libs in hits:
        if any(owners.get(existing_lib, "") != username for existing_lib in libs):
            denied.add(f"{field}:{Path(key).name}")
    return sorted(denied)


def _id_chunks(values: list[str], size: int = 500) -> list[list[str]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


def _fetch_isolate_owners(
    conn: Any, iso_ids: list[str]
) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for chunk in _id_chunks(iso_ids):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT isolate_id, specimen_id, owner_user_id FROM isolates"  # noqa: S608 — IN placeholders match chunk length
            f" WHERE isolate_id IN ({marks})",
            tuple(chunk),
        ).fetchall():
            out[str(row["isolate_id"])] = (
                str(row["specimen_id"] or ""),
                str(row["owner_user_id"] or ""),
            )
    return out


def _fetch_specimen_owners(conn: Any, spec_ids: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for chunk in _id_chunks(spec_ids):
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT specimen_id, owner_user_id FROM specimens"  # noqa: S608 — IN placeholders match chunk length
            f" WHERE specimen_id IN ({marks})",
            tuple(chunk),
        ).fetchall():
            out[str(row["specimen_id"])] = str(row["owner_user_id"] or "")
    return out


def _denied_db_targets(
    home: Path,
    db: Path,
    iso_ids: list[str],
    spec_ids: list[str],
    username: str,
    *,
    tsv_iso_ids: set[str] | frozenset[str] = frozenset(),
    tsv_spec_ids: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    from bacmap.store._sqlite import connect_sqlite
    from bacmap.store.catalog import IdentityConflictError, isolate_tsv_specimen

    iso_rows: dict[str, tuple[str, str]] = {}
    spec_rows: dict[str, str] = {}
    iso_effective_spec: dict[str, str] = {}
    needed_specs: set[str] = set(spec_ids)

    if db.is_file():
        with contextlib.closing(
            connect_sqlite(
                db,
                timeout=10.0,
                wal=False,
                foreign_keys=False,
                read_only=True,
            )
        ) as conn:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                    " AND name IN ('isolates', 'specimens')"
                ).fetchall()
            }
            if "isolates" in tables and iso_ids:
                iso_rows = _fetch_isolate_owners(conn, iso_ids)
            existing_isos = [
                iso_id
                for iso_id in iso_ids
                if iso_id in iso_rows or iso_id in tsv_iso_ids
            ]
            for iso_id in existing_isos:
                db_spec, _iso_owner = iso_rows.get(iso_id, ("", ""))
                tsv_spec = isolate_tsv_specimen(home, iso_id)
                if tsv_spec and db_spec and tsv_spec != db_spec:
                    raise IdentityConflictError(
                        f"conflicting specimen link for isolate {iso_id!r}: "
                        f"samples.tsv={tsv_spec!r}, isolates={db_spec!r}"
                    )
                eff_spec = tsv_spec or db_spec
                if eff_spec:
                    iso_effective_spec[iso_id] = eff_spec
                    needed_specs.add(eff_spec)
            if "specimens" in tables and needed_specs:
                spec_rows = _fetch_specimen_owners(conn, sorted(needed_specs))
    else:
        existing_isos = [iso_id for iso_id in iso_ids if iso_id in tsv_iso_ids]
        for iso_id in existing_isos:
            tsv_spec = isolate_tsv_specimen(home, iso_id)
            if tsv_spec:
                iso_effective_spec[iso_id] = tsv_spec

    denied: set[str] = set()
    for iso_id in existing_isos:
        iso_owner = iso_rows[iso_id][1] if iso_id in iso_rows else ""
        eff_spec = iso_effective_spec.get(iso_id, "")
        spec_owner = spec_rows.get(eff_spec, "") if eff_spec else ""
        if (spec_owner or iso_owner) != username:
            denied.add(f"isolate:{iso_id}")
    for spec_id in spec_ids:
        if (spec_id in spec_rows or spec_id in tsv_spec_ids) and spec_rows.get(
            spec_id, ""
        ) != username:
            denied.add(f"specimen:{spec_id}")
    return denied


def denied_owned_targets(
    home: Path, rows: list[dict[str, str]], username: str
) -> list[str]:
    """Role.USER 上传校验：已存在的 library/isolate/specimen 必须归当前用户。

    对齐 ``/api/v1/tasks`` 的归属策略：无主（空 owner）历史数据对普通用户同样
    不可认领/提交；既包括 ``data/bacmap.sqlite`` 已有记录，也包括 ``samples.tsv``
    中已登记但尚未落身份表的 isolate/specimen；尚不存在的 ID 视为新建，允许。
    批量查库避免每行打开 SQLite。
    """
    from bacmap.store.catalog import identity_index, sample_owners

    lib_ids = sorted({v for row in rows if (v := row.get("sample", ""))})
    iso_ids = sorted({v for row in rows if (v := row.get("isolate", ""))})
    spec_ids = sorted({v for row in rows if (v := row.get("specimen", ""))})

    tsv_index = identity_index(home)
    tsv_iso_ids = {
        info["isolate_id"] for info in tsv_index.values() if info.get("isolate_id")
    }
    tsv_spec_ids = {
        info["specimen_id"] for info in tsv_index.values() if info.get("specimen_id")
    }

    denied: set[str] = set()
    existing_libs = [lib_id for lib_id in lib_ids if lib_id in tsv_index]
    if existing_libs:
        lib_owners = sample_owners(home, existing_libs)
        for lib_id in existing_libs:
            if lib_owners.get(lib_id, "") != username:
                denied.add(f"library:{lib_id}")

    db = Path(home) / "data" / "bacmap.sqlite"
    if iso_ids or spec_ids:
        denied.update(
            _denied_db_targets(
                home,
                db,
                iso_ids,
                spec_ids,
                username,
                tsv_iso_ids=tsv_iso_ids,
                tsv_spec_ids=tsv_spec_ids,
            )
        )
    return sorted(denied)


def build_template_xlsx() -> bytes:
    """生成带标准列与中文填写说明的 XLSX 模板。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "samples"
    ws.append(list(_COLUMNS))
    header_fill = PatternFill("solid", fgColor="1F4E3D")
    header_font = Font(bold=True, color="FFFFFF")
    for idx in range(1, len(_COLUMNS) + 1):
        cell = ws.cell(row=1, column=idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(vertical="center")
    examples = [
        [
            "RUN42-1",
            "SEN",
            "/data/run42/1_R1.fq.gz",
            "/data/run42/1_R2.fq.gz",
            "",
            "",
            "RUN42-1",
            "ilm",
            "",
        ],
        [
            "RUN42-100",
            "SEN",
            "/data/run42/100_R1.fq.gz",
            "/data/run42/100_R2.fq.gz",
            "",
            "",
            "RUN42-100",
            "ilm",
            "",
        ],
    ]
    for row in examples:
        ws.append(row)
    widths = {
        "sample": 22,
        "species": 16,
        "R1": 34,
        "R2": 34,
        "longread": 30,
        "assembly": 30,
        "isolate": 18,
        "platform": 12,
        "specimen": 18,
    }
    for idx, col in enumerate(_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = widths[col]
    ws.freeze_panes = "A2"

    instructions = wb.create_sheet("填写说明")
    lines = [
        "bacmap 测序数据登记表填写说明",
        (
            "1. 每行记录一份测序数据（library）；sample 为测序数据 ID，仅允许 "
            "A-Z a-z 0-9 . _ -，不可重复，且不能是 . 或 ..。"
        ),
        (
            "2. species 推荐填三字母码：属级 SAL=沙门菌属、SHI=志贺菌属；种级 "
            "SEN=肠道沙门菌、SBO=邦戈尔沙门菌；志贺菌 4 群 SDY=痢疾、SFL=福氏、"
            "SBY=鲍氏、SSO=宋内（鲍氏按规则本为 SBO，与邦戈尔沙门菌冲突，故用 SBY）；"
            "其他如 ECO、VPA。也可填 gside 标签/名称（如 Salmonella_enterica、"
            "Salmonella enterica、Shigella_flexneri）；不知道可留空（登记为 UNK）。"
        ),
        (
            "3. R1/R2 为双端 FASTQ 文件路径，必须成对填写（支持 .fq/.fastq，可带 "
            ".gz/.bz2）；longread 为单文件长读 FASTQ；assembly 为组装 FASTA"
            "（.fna/.fasta/.fa）。"
        ),
        (
            "4. 每行至少填写 R1+R2、longread、assembly 三者之一；reads 与 "
            "assembly 同时存在时 reads 优先。"
        ),
        (
            "5. 路径可写绝对路径（推荐，如 /data/run42/1_R1.fq.gz），或相对于 "
            "$BACMAP_HOME 的路径（如 gs/RUN42-1/RUN42-1_R1.fq.gz）。路径必须在本机存在。"
        ),
        (
            "6. isolate 可留空（默认等于 sample）；platform 可填 ilm / ont / "
            "pacbio 等，留空为 unknown；specimen 可选。"
        ),
        (
            "7. 同一 sample 已登记时：相同路径或相同内容可幂等复用；可补充此前为空的 "
            "longread/assembly；修改已有文件路径/内容会被拒绝。"
        ),
        (
            "8. 示例两行（RUN42-1 / RUN42-100）仅作格式参考，请改成你的真实 ID 与"
            "文件路径；上传时路径不存在会被拒绝。"
        ),
        (
            "9. 上传后会创建一个 analyze 任务，由任务工作流首步把登记表合并进 "
            "samples.tsv 并开始分析；上传动作本身不直接写 samples.tsv。"
        ),
        "10. 不需要 checksum 列：服务端登记时计算输入文件校验和。",
    ]
    for i, line in enumerate(lines, start=1):
        cell = instructions.cell(row=i, column=1, value=line)
        if i == 1:
            cell.font = Font(bold=True, size=13)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    instructions.column_dimensions["A"].width = 120
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _data_sheet(wb: Any) -> Any:
    if not wb.worksheets:
        raise ValueError("登记表不包含工作表")
    instructions = {_norm_header(name) for name in ("填写说明", "说明", "instructions")}
    for item in wb.worksheets:
        if _norm_header(item.title) not in instructions:
            return item
    return wb.worksheets[0]


def _find_header(rows_iter: Any) -> tuple[list[Any], int]:
    max_scan = MAX_ROWS * 10
    for line_no, raw in enumerate(rows_iter, start=1):
        if line_no > max_scan:
            raise ValueError("登记表空行过多，未能找到表头")
        values = list(raw)
        if any(_cell_text(v) for v in values):
            return values, line_no
    raise ValueError("登记表为空")


def _column_mapping(header_values: list[Any]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, value in enumerate(header_values):
        canonical = _HEADER_ALIASES.get(_norm_header(value))
        if canonical is None:
            continue
        if canonical in mapping:
            raise ValueError(f"登记表表头重复列：{canonical}")
        mapping[canonical] = idx
    if "sample" not in mapping:
        raise ValueError("登记表缺少 sample 列")
    return mapping


def _read_zip_member_bounded(
    archive: zipfile.ZipFile, info: zipfile.ZipInfo, total_read: int
) -> int:
    member_read = 0
    try:
        with archive.open(info, "r") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                member_read += len(chunk)
                total_read += len(chunk)
                if member_read > MAX_ZIP_MEMBER_BYTES:
                    raise ValueError("XLSX 解压后单文件内容过大")
                if total_read > MAX_ZIP_TOTAL_BYTES:
                    raise ValueError("XLSX 解压后总大小超出限制")
    except ValueError:
        raise
    except (RuntimeError, zipfile.BadZipFile, zlib.error, OSError) as exc:
        raise ValueError(f"无法读取 XLSX 文件：{type(exc).__name__}") from exc
    return total_read


def _validate_xlsx_archive(data: bytes) -> None:
    """Reject malformed, encrypted, traversal, or bomb XLSX archives pre-load."""
    try:
        archive = zipfile.ZipFile(BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("无法读取 XLSX 文件：无效的 ZIP 压缩包") from exc
    total_read = 0
    with archive:
        infos = archive.infolist()
        if not infos:
            raise ValueError("无法读取 XLSX 文件：压缩包为空")
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(
                f"无法读取 XLSX 文件：压缩包条目过多（上限 {MAX_ZIP_ENTRIES}）"
            )
        for info in infos:
            name = info.filename
            if info.flag_bits & 0x1:
                raise ValueError("不支持加密的 XLSX 文件")
            if name.startswith("/") or "\\" in name or ".." in Path(name).parts:
                raise ValueError("无法读取 XLSX 文件：包含非法归档路径")
            if info.is_dir():
                continue
            file_type = stat.S_IFMT(info.external_attr >> 16)
            if file_type not in (0, stat.S_IFREG):
                raise ValueError("无法读取 XLSX 文件：包含非常规归档条目")
            if info.file_size > MAX_ZIP_MEMBER_BYTES:
                raise ValueError("XLSX 解压后单文件内容过大")
            if total_read + info.file_size > MAX_ZIP_TOTAL_BYTES:
                raise ValueError("XLSX 解压后总大小超出限制")
            total_read = _read_zip_member_bounded(archive, info, total_read)


def parse_sample_sheet_bytes(
    data: bytes, home: Path, *, restrict_paths: bool = False
) -> list[dict[str, str]]:
    """解析并校验 XLSX 登记表 → 规范化行；任何字段错误抛 ValueError（带行号）。"""
    from openpyxl import load_workbook

    _validate_xlsx_archive(data)
    try:
        wb = load_workbook(
            BytesIO(data), read_only=True, data_only=True, keep_links=False
        )
    except Exception as exc:
        raise ValueError(f"无法读取 XLSX 文件：{type(exc).__name__}") from exc
    try:
        sheet = _data_sheet(wb)
        rows_iter = sheet.iter_rows(values_only=True)
        header_values, header_line = _find_header(rows_iter)
        mapping = _column_mapping(header_values)
        out: list[dict[str, str]] = []
        errors: list[str] = []
        seen: set[str] = set()
        max_scan = MAX_ROWS * 10
        for scanned, raw in enumerate(rows_iter, start=1):
            if scanned > max_scan:
                raise ValueError(f"登记表总行数超过上限（{max_scan} 行）")
            line_no = header_line + scanned
            values = list(raw)
            if not any(_cell_text(v) for v in values):
                continue
            if len(out) + len(errors) >= MAX_ROWS:
                raise ValueError(f"登记表最多支持 {MAX_ROWS} 行")
            cells = _row_record(values, mapping)
            sid = cells["sample"]
            try:
                if sid in seen:
                    raise ValueError(f"sample ID 重复：{sid!r}")
                _validate_row_paths(home, cells, restrict_paths=restrict_paths)
                parsed = normalise_sample_sheet_row(home, cells)
                seen.add(parsed["sample"])
                out.append(parsed)
            except ValueError as exc:
                errors.append(f"第 {line_no} 行（{sid or '空 sample'}）：{exc}")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"无法解析 XLSX 工作表：{type(exc).__name__}") from exc
    finally:
        wb.close()
    if errors:
        shown = "；".join(errors[:20])
        suffix = f"；另有 {len(errors) - 20} 条错误" if len(errors) > 20 else ""
        raise ValueError(f"登记表校验失败：{shown}{suffix}")
    if not out:
        raise ValueError("登记表没有数据行")
    return out


def save_sample_sheet_upload(
    home: Path,
    *,
    upload_id: str,
    filename: str,
    file_bytes: bytes,
    rows: list[dict[str, str]],
    uploaded_by: str,
) -> Path:
    """把原始 XLSX 与解析结果保存到 home/uploads/sample_sheets/<id>/（0600）。"""
    root = Path(home) / "uploads" / "sample_sheets" / upload_id
    root.mkdir(parents=True, mode=0o700, exist_ok=False)
    try:
        original = root / "original.xlsx"
        original.write_bytes(file_bytes)
        rows_path = root / "rows.json"
        rows_path.write_text(
            json.dumps(
                {
                    "schema": "bacmap.sample_sheet/1",
                    "filename": filename,
                    "uploaded_by": uploaded_by,
                    "rows": rows,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        meta = {
            "upload_id": upload_id,
            "filename": filename,
            "sha256": hashlib.sha256(file_bytes).hexdigest(),
            "uploaded_by": uploaded_by,
            "uploaded_at": datetime.now(UTC).isoformat(),
            "row_count": len(rows),
        }
        (root / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
        for item in (original, rows_path, root / "meta.json"):
            with contextlib.suppress(OSError):
                item.chmod(0o600)
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def _read_upload(file: UploadFile) -> tuple[str, bytes]:
    filename = Path(file.filename or "").name
    if not filename or Path(filename).suffix.lower() != ".xlsx":
        raise HTTPException(400, "仅支持 .xlsx 格式的测序数据登记表")
    if len(filename) > 512:
        raise HTTPException(400, "文件名过长（上限 512 字符）")
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "登记表过大（上限 5 MB）")
    return filename, data


def _parse_opt_bool(raw: str | None, field: str) -> bool | None:
    if raw is None or not str(raw).strip():
        return None
    token = str(raw).strip().lower()
    if token in {"1", "true", "yes", "on"}:
        return True
    if token in {"0", "false", "no", "off"}:
        return False
    raise HTTPException(400, f"非法布尔参数 {field}: {raw!r}")


def _create_sample_sheet_task(
    engine: DbosTaskEngine,
    request: Request,
    principal: Any,
    panels: list[str] | None,
    filename: str,
    data: bytes,
    rows: list[dict[str, str]],
    *,
    species_mode: str | None = None,
    species_escalation: bool | None = None,
    species_mode_max: str | None = None,
    species_db: list[str] | str | None = None,
    taxonomy_validation: bool | None = None,
    pipeline: str | None = None,
) -> dict[str, Any]:
    from bacmap.interfaces.web.payloads import (
        ensure_safe_species_db_selectors,
        submit_task_payload,
    )

    home = Path(engine.home)
    upload_id = uuid.uuid4().hex
    tt, params = submit_task_payload(
        "analyze",
        "",
        None,
        panels,
        sample_sheet_id=upload_id,
        species_mode=species_mode,
        species_escalation=species_escalation,
        species_mode_max=species_mode_max,
        species_db=species_db,
        taxonomy_validation=taxonomy_validation,
        pipeline=pipeline,
    )
    allow_species_db_paths = principal is None or has_permission(
        principal, Permission.DATA_READ_ALL
    )
    ensure_safe_species_db_selectors(
        params.get("species_db") or (), allow_paths=allow_species_db_paths
    )
    if params.get("pipeline"):
        from bacmap.store.pipelines import resolve_pipeline

        try:
            _pdef, pval = resolve_pipeline(
                home, str(params["pipeline"]), allow_file_path=False
            )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(400, f"未知或无效分析流程模板: {exc}") from exc
        if not pval.valid:
            raise HTTPException(
                400, f"分析流程模板校验失败: {'; '.join(pval.errors)}"
            )
        params["pipeline"] = _pdef.name
    owner = principal.username if principal is not None else ""
    if principal is not None and principal.role is Role.USER:
        from bacmap.store.catalog import IdentityConflictError

        try:
            denied = denied_owned_targets(home, rows, principal.username)
        except IdentityConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if denied:
            raise HTTPException(
                403, "targets are not assigned to you: " + ", ".join(denied[:10])
            )
        try:
            denied_paths = denied_owned_paths(home, rows, principal.username)
        except IdentityConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if denied_paths:
            raise HTTPException(
                403,
                "input file paths belong to data not assigned to you: "
                + ", ".join(denied_paths[:10]),
            )
    if owner:
        params["owner_user_id"] = owner
    root = save_sample_sheet_upload(
        home,
        upload_id=upload_id,
        filename=filename,
        file_bytes=data,
        rows=rows,
        uploaded_by=owner,
    )
    try:
        tid = engine.submit(tt, params, actor(request, "web"))
    except (ValueError, NotImplementedError) as exc:
        shutil.rmtree(root, ignore_errors=True)
        raise HTTPException(400, str(exc)) from exc
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return engine.get_task(tid)


def build_sample_sheet_routes(app: APIRouter, engine: DbosTaskEngine) -> None:
    """注册 XLSX 模板下载 + 登记表上传并创建 analyze 任务的路由。"""

    @app.get("/sample-sheet/template.xlsx")
    def sample_sheet_template(request: Request) -> Response:
        require_permission(request, Permission.TASK_SUBMIT)
        return Response(
            content=build_template_xlsx(),
            media_type=_XLSX_MIME,
            headers={
                "Content-Disposition": f'attachment; filename="{TEMPLATE_FILENAME}"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/sample-sheet/import")
    def import_sample_sheet(
        request: Request,
        file: UploadFile = File(...),  # noqa: B008 — FastAPI 依赖注入签名
        panel_databases: str | None = Form(None),
        panel_databases_set: bool = Form(False),
        pipeline: str | None = Form(None),
        species_mode: str | None = Form(None),
        species_escalation: str | None = Form(None),
        species_mode_max: str | None = Form(None),
        species_db: str | None = Form(None),
        taxonomy_validation: str | None = Form(None),
    ) -> dict[str, Any]:
        require_csrf(request)
        principal = require_permission(request, Permission.TASK_SUBMIT)
        filename, data = _read_upload(file)
        home = Path(engine.home)
        restrict_paths = principal is not None and not has_permission(
            principal, Permission.DATA_READ_ALL
        )
        try:
            rows = parse_sample_sheet_bytes(data, home, restrict_paths=restrict_paths)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        # FastAPI 把空表单字段规范为 None，无法与"未提供"区分；显式标志
        # 表示表单选择了面板（空串 = 关闭全部通用面板，且不回落管理员默认）。
        panels: list[str] | None = None
        if panel_databases_set or panel_databases:
            raw_panels = panel_databases or ""
            panels = [item.strip() for item in raw_panels.split(",") if item.strip()]
        return _create_sample_sheet_task(
            engine,
            request,
            principal,
            panels,
            filename,
            data,
            rows,
            species_mode=species_mode.strip() if species_mode and species_mode.strip() else None,
            species_escalation=_parse_opt_bool(species_escalation, "species_escalation"),
            species_mode_max=(
                species_mode_max.strip()
                if species_mode_max and species_mode_max.strip()
                else None
            ),
            species_db=species_db.strip() if species_db and species_db.strip() else None,
            taxonomy_validation=_parse_opt_bool(taxonomy_validation, "taxonomy_validation"),
            pipeline=pipeline.strip() if pipeline and pipeline.strip() else None,
        )
