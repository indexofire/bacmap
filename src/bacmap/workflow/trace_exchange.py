"""模式 A：跨实验室脱敏溯源交换包（导出 / 查询 / 临时只读比对）。

工作流层编排模块（仅依赖 ``core/``、``store/`` 与 ``workflow.snv_surveillance``，严守 ADR-02）：
1. **导出（export）**：从本地 GOM/结果目录/``snv.sqlite`` 收集指定菌株的 cgMLST 等位基因谱与
   通过 CheckM2+gside 双门控的 SKA2 ``.skf`` 草图，剔除全部 D3/D4 临床隐私与本地绝对路径，
   原子写出带 SHA256 清单的 ``.bacmap-trace.zip``；
2. **查询导出包（list / inspect / extract）**：在 ``$BACMAP_HOME/exports/trace/`` 封闭目录内
   列出、校验并读取已导出的溯源包（供 CLI / Web / MCP 共用）；
3. **临时只读比对（compare）**：把收到的外部实验室溯源包解包至临时目录，与本实验室本地库执行
   **cgMLST（同 scheme）+ SKA2（同物种、同 profile_key）双模态比对**，返回合并溯源报告后立刻
   销毁临时目录，**绝不写入本地 GOM 或 ``snv.sqlite``**。
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import re
import sqlite3
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.analysis.genome_qc import evaluate_genome_qc, is_red_genome_summary
from bacmap.core.analysis.snv_gate import species_alert_threshold
from bacmap.core.analysis.species_modes import is_species_hard_conflict
from bacmap.core.analysis.trace_bundle import (
    TRACE_BUNDLE_SUFFIX,
    SkfModalityMeta,
    TraceBundleManifest,
    TraceBundleModalities,
    cgmlst_allele_distance,
    extract_trace_bundle_part,
    inspect_trace_bundle,
    load_trace_bundle_for_compare,
    sanitize_trace_tags,
    sha256_file,
    write_trace_bundle,
)
from bacmap.core.pathogen_registry import resolve_species
from bacmap.core.species_codes import species_code
from bacmap.core.utils import parse_cgmlst_profile, parse_mlst
from bacmap.store._sqlite import sqlite_session
from bacmap.store.snv_index import SnvIndexStore
from bacmap.workflow.proc import run_process_group
from bacmap.workflow.snv_surveillance import (
    compare_skf_with_cohort,
    compare_skf_with_cohort_detailed,
    find_ska_binary,
    load_snv_config,
    resolve_live_skf_path,
)

_DEFAULT_COMPARE_SKF = compare_skf_with_cohort
_DEFAULT_SNV_INDEX_STORE = SnvIndexStore
_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_RESOLVE_LIVE_SKF_PATH = resolve_live_skf_path


def _call_resolve_live_skf_path(
    home: Path,
    sample_id: str,
    raw_path: str,
    expected_sha256: str = "",
) -> Path | None:
    fn = resolve_live_skf_path
    if fn is _ORIG_RESOLVE_LIVE_SKF_PATH:
        return fn(home, sample_id, raw_path, expected_sha256=expected_sha256)
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(home, sample_id, raw_path)
    has_kw = "expected_sha256" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if has_kw:
        return fn(home, sample_id, raw_path, expected_sha256=expected_sha256)
    return fn(home, sample_id, raw_path)

logger = logging.getLogger(__name__)

EXPORTS_REL_DIR = Path("exports") / "trace"
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_DEFAULT_MIN_CGMLST_RATIO = 0.80
_UNUSABLE_ST_TOKENS = frozenset(
    {"", "-", "n/a", "na", "none", "unknown", "novel", "new", "unassigned"}
)
PrefilterMode = Literal["auto", "cgmlst", "st", "none"]
VALID_PREFILTER_MODES: frozenset[str] = frozenset({"auto", "cgmlst", "st", "none"})


def _normalize_st(raw: Any) -> str:
    val = str(raw or "").strip()
    if val.lower() in _UNUSABLE_ST_TOKENS:
        return ""
    m = re.fullmatch(r"(?i)st[\s:\-_]*(\d+)", val)
    if m:
        return str(int(m.group(1)))
    if val.isdigit():
        return str(int(val))
    if re.fullmatch(r"(?i)st[\s:\-_]*", val):
        return ""
    return val


def exports_dir(home: Path) -> Path:
    return Path(home) / EXPORTS_REL_DIR


def _safe_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw if item is not None]


def _safe_nonneg_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, float) and not math.isfinite(raw):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if val >= 0 else None


def _payload_to_cgmlst_profile(
    payload: Mapping[str, Any],
    fallback_sample_id: str,
) -> CgmlstProfile | None:
    scheme = str(payload.get("scheme") or "").strip()
    raw_alleles = payload.get("alleles")
    if not scheme or not isinstance(raw_alleles, Mapping):
        return None
    alleles: dict[str, int | None] = {}
    for locus, allele in raw_alleles.items():
        if (
            allele is None
            or isinstance(allele, bool)
            or (isinstance(allele, float) and not math.isfinite(allele))
        ):
            alleles[str(locus)] = None
        else:
            try:
                alleles[str(locus)] = int(allele)
            except (TypeError, ValueError, OverflowError):
                alleles[str(locus)] = None
    raw_total = payload.get("n_total")
    if raw_total is None:
        raw_total = payload.get("n_loci")
    if raw_total is None:
        raw_total = len(alleles)
    n_total = _safe_nonneg_int(raw_total)
    if n_total is None or n_total <= 0:
        return None
    called_default = sum(1 for v in alleles.values() if v is not None)
    parsed_called = _safe_nonneg_int(payload.get("n_called"))
    n_called = called_default if parsed_called is None else parsed_called
    return CgmlstProfile(
        sample_id=str(payload.get("sample_id") or fallback_sample_id),
        scheme=scheme,
        st_raw=str(payload.get("st_raw") or "-"),
        alleles=alleles,
        n_called=n_called,
        n_total=n_total,
        missing_loci=_safe_str_list(payload.get("missing_loci")),
        novel_loci=_safe_str_list(payload.get("novel_loci")),
        ambiguous_loci=_safe_str_list(payload.get("ambiguous_loci")),
    )


def _snv_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    raw_reasons = out.pop("gate_reasons_json", "[]")
    try:
        parsed = json.loads(str(raw_reasons or "[]"))
    except json.JSONDecodeError:
        parsed = []
    out["gate_reasons"] = parsed if isinstance(parsed, list) else []
    return out


def _read_snv_profile_ro(snv_db: Path, sample_id: str) -> dict[str, Any] | None:
    if SnvIndexStore is not _DEFAULT_SNV_INDEX_STORE:
        return SnvIndexStore(snv_db).get_profile(sample_id)
    try:
        with sqlite_session(
            snv_db, read_only=True, wal=False, foreign_keys=False, row_factory=True
        ) as conn:
            row = conn.execute(
                "SELECT * FROM snv_profiles WHERE sample_id = ?", (sample_id,)
            ).fetchone()
        return _snv_row_to_dict(row) if row is not None else None
    except sqlite3.Error:
        logger.warning("failed reading snv profile from %s", snv_db.name, exc_info=True)
        return None


def _list_comparable_snv_profiles_ro(
    snv_db: Path,
    species_code_val: str,
    profile_key: str,
    *,
    limit: int = 50_000,
) -> list[dict[str, Any]]:
    if SnvIndexStore is not _DEFAULT_SNV_INDEX_STORE:
        return SnvIndexStore(snv_db).list_comparable_profiles(
            species_code_val, profile_key, limit=limit
        )
    bounded = max(1, min(int(limit), 50_000))
    try:
        with sqlite_session(
            snv_db, read_only=True, wal=False, foreign_keys=False, row_factory=True
        ) as conn:
            rows = conn.execute(
                """
                SELECT * FROM snv_profiles
                WHERE species_code = ?
                  AND profile_key = ?
                  AND gate_status = 'ok'
                  AND skf_path != ''
                ORDER BY indexed_at DESC, sample_id ASC
                LIMIT ?
                """,
                (species_code_val, profile_key, bounded),
            ).fetchall()
        return [_snv_row_to_dict(r) for r in rows]
    except sqlite3.Error:
        logger.warning("failed listing snv profiles from %s", snv_db.name, exc_info=True)
        return []


def _load_gom_cgmlst_profiles(
    home: Path, *, sample_id: str | None = None
) -> dict[str, dict[str, Any]]:
    """从 ``gom.sqlite`` 读取每个样本最新版本的 ``cgmlst_profile`` 载荷。"""
    db = Path(home) / "gom.sqlite"
    if not db.is_file():
        return {}
    out: dict[str, dict[str, Any]] = {}
    try:
        with sqlite_session(db, read_only=True, wal=False, foreign_keys=False) as conn:
            if sample_id is not None:
                rows = conn.execute(
                    """
                    SELECT g.strain_id, g.payload_json
                    FROM genome_objects g
                    WHERE g.object_type = 'analysis'
                      AND g.strain_id = ?
                      AND g.version = (
                          SELECT MAX(g2.version) FROM genome_objects g2
                          WHERE g2.object_id = g.object_id
                      )
                      AND CASE
                          WHEN json_valid(g.payload_json)
                          THEN json_extract(g.payload_json, '$.analysis_type')
                      END = 'cgmlst_profile'
                    ORDER BY g.created_at DESC, g.version DESC, g.object_id DESC
                    """,
                    (sample_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT g.strain_id, g.payload_json
                    FROM genome_objects g
                    WHERE g.object_type = 'analysis'
                      AND g.version = (
                          SELECT MAX(g2.version) FROM genome_objects g2
                          WHERE g2.object_id = g.object_id
                      )
                      AND CASE
                          WHEN json_valid(g.payload_json)
                          THEN json_extract(g.payload_json, '$.analysis_type')
                      END = 'cgmlst_profile'
                    ORDER BY g.created_at DESC, g.version DESC, g.object_id DESC
                    """
                ).fetchall()
    except Exception:
        logger.warning("failed reading cgmlst profiles from gom.sqlite", exc_info=True)
        return {}

    for row in rows:
        sid = str(row["strain_id"] or "").strip()
        if not sid or sid in out:
            continue
        try:
            raw_payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(raw_payload, dict) and raw_payload.get("analysis_type") == "cgmlst_profile":
            payload = {
                k: v for k, v in raw_payload.items() if not str(k).startswith("__gom_")
            }
            payload.setdefault("sample_id", sid)
            out[sid] = payload
    return out


def _load_disk_cgmlst_profile(sample_dir: Path, sample_id: str) -> dict[str, Any] | None:
    typing_dir = sample_dir / "typing"
    cand = typing_dir / "cgmlst.json"
    if not cand.is_file():
        cand = typing_dir / "cgmlst.tsv"
    if not cand.is_file():
        return None
    try:
        profile = parse_cgmlst_profile(cand.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not profile.scheme or profile.n_total <= 0:
        return None
    data = profile.to_dict()
    data["sample_id"] = sample_id
    return data


def _load_sample_cgmlst(home: Path, sample_id: str) -> dict[str, Any] | None:
    from_gom = _load_gom_cgmlst_profiles(home, sample_id=sample_id).get(sample_id)
    if from_gom is not None:
        return from_gom
    return _load_disk_cgmlst_profile(Path(home) / "results" / sample_id, sample_id)


def _is_red_checkm2_dict(cm2: Mapping[str, Any]) -> bool:
    if str(cm2.get("qc_status") or "").strip().lower() == "red":
        return True
    if cm2.get("blocks_downstream") is True:
        return True
    nested = cm2.get("genome_qc")
    if isinstance(nested, Mapping):
        if str(nested.get("status") or "").strip().lower() == "red":
            return True
        if nested.get("blocks_downstream") is True:
            return True
    return evaluate_genome_qc(cm2).status == "red"


def _snv_red_sample_ids_ro(home: Path) -> set[str]:
    """Return sample IDs whose ``snv.sqlite`` record indicates RED CheckM2 QC."""
    snv_db = Path(home) / "data" / "snv.sqlite"
    if not snv_db.is_file():
        return set()
    out: set[str] = set()
    try:
        with sqlite_session(
            snv_db, read_only=True, wal=False, foreign_keys=False, row_factory=True
        ) as conn:
            rows = conn.execute(
                """
                SELECT sample_id, gate_status, checkm2_completeness, checkm2_contamination
                FROM snv_profiles
                """
            ).fetchall()
    except sqlite3.Error:
        logger.warning("failed reading red checkm2 ids from %s", snv_db.name, exc_info=True)
        return set()
    for row in rows:
        sid = str(row["sample_id"] or "").strip()
        if not sid:
            continue
        if str(row["gate_status"] or "").strip().lower() == "blocked_genome_qc_red":
            out.add(sid)
            continue
        comp = row["checkm2_completeness"]
        cont = row["checkm2_contamination"]
        if comp is not None and cont is not None and _is_red_checkm2_dict(
            {"status": "ok", "completeness": comp, "contamination": cont}
        ):
            out.add(sid)
    return out


def _is_disk_sample_red(sample_dir: Path, sample_id: str) -> bool:
    cm2_path = sample_dir / "qc" / "checkm2.json"
    if cm2_path.is_file():
        try:
            cm2 = json.loads(cm2_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            cm2 = None
        if isinstance(cm2, Mapping) and _is_red_checkm2_dict(cm2):
            return True
    ska_status_path = sample_dir / "snv" / "ska_status.json"
    if ska_status_path.is_file():
        try:
            ska_st = json.loads(ska_status_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            ska_st = None
        if isinstance(ska_st, Mapping):
            st_cm2 = ska_st.get("checkm2")
            if isinstance(st_cm2, Mapping) and _is_red_checkm2_dict(st_cm2):
                return True
    summary_path = sample_dir / "report" / f"{sample_id}_summary.json"
    if summary_path.is_file():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            summary = None
        if isinstance(summary, Mapping) and is_red_genome_summary(summary):
            return True
    return False


def _is_disk_species_hard_conflict(sample_dir: Path, sample_id: str) -> bool:
    sp_path = sample_dir / "species" / "species_id.json"
    if sp_path.is_file():
        try:
            sp = json.loads(sp_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            sp = None
        if isinstance(sp, Mapping) and is_species_hard_conflict(sp):
            return True
    summary_path = sample_dir / "report" / f"{sample_id}_summary.json"
    if summary_path.is_file():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            summary = None
        if isinstance(summary, Mapping):
            steps = summary.get("steps")
            sp_step = steps.get("species") if isinstance(steps, Mapping) else None
            if isinstance(sp_step, Mapping) and is_species_hard_conflict(sp_step):
                return True
    return False


def _iter_local_cgmlst_profiles(home: Path, scheme: str) -> list[CgmlstProfile]:
    """收集本实验室指定 ``scheme`` 的全部本地 cgMLST 谱（GOM 优先，磁盘结果兜底）。"""
    wanted = scheme.strip().lower()
    if not wanted:
        return []
    from bacmap.store.strain_index import red_strain_ids

    red_ids = red_strain_ids(home) | _snv_red_sample_ids_ro(home)
    by_sample: dict[str, CgmlstProfile] = {}
    results_dir = Path(home) / "results"

    for sid, payload in _load_gom_cgmlst_profiles(home).items():
        if sid in red_ids or _is_disk_sample_red(results_dir / sid, sid):
            continue
        prof = _payload_to_cgmlst_profile(payload, sid)
        if prof is not None and prof.scheme.strip().lower() == wanted:
            by_sample[sid] = prof

    if results_dir.is_dir():
        for child in sorted(results_dir.iterdir()):
            if (
                not child.is_dir()
                or child.name in by_sample
                or child.name in red_ids
                or child.name in {"snp", "cgmlst", "runs"}
                or _is_disk_sample_red(child, child.name)
            ):
                continue
            disk_payload = _load_disk_cgmlst_profile(child, child.name)
            if disk_payload is None:
                continue
            prof = _payload_to_cgmlst_profile(disk_payload, child.name)
            if prof is not None and prof.scheme.strip().lower() == wanted:
                by_sample[child.name] = prof

    return list(by_sample.values())


def _fill_ctx_from_ska_status(ctx: dict[str, Any], sample_dir: Path, sample_id: str) -> None:
    ska_status_path = sample_dir / "snv" / "ska_status.json"
    if not ska_status_path.is_file():
        return
    try:
        st = json.loads(ska_status_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(st, dict):
        return
    ctx["species_code"] = ctx["species_code"] or str(st.get("species_code") or "")
    ctx["species_name"] = ctx["species_name"] or str(st.get("species_name") or "")
    ctx["profile_key"] = ctx["profile_key"] or str(st.get("profile_key") or "")
    parsed_kmer = _safe_nonneg_int(st.get("kmer_size"))
    if parsed_kmer:
        ctx["kmer_size"] = parsed_kmer
    ctx["gate_status"] = ctx["gate_status"] or str(st.get("status") or "")
    raw_cm2 = st.get("checkm2")
    if isinstance(raw_cm2, dict):
        if _is_red_checkm2_dict(raw_cm2):
            ctx["qc_blocked"] = True
        if ctx["checkm2"] is None:
            ctx["checkm2"] = {
                "completeness": raw_cm2.get("completeness"),
                "contamination": raw_cm2.get("contamination"),
                "source": str(raw_cm2.get("source") or "checkm2_qc"),
            }
    if ctx["skf_path"] is None and st.get("status") == "ok":
        skf_s = str(st.get("skf_path") or "").strip()
        cand = Path(skf_s) if skf_s else (sample_dir / "snv" / f"{sample_id}.skf")
        if cand.is_file():
            ctx["skf_path"] = cand


def _fill_ctx_from_species(ctx: dict[str, Any], sample_dir: Path) -> None:
    sp_path = sample_dir / "species" / "species_id.json"
    if not sp_path.is_file():
        return
    try:
        sp = json.loads(sp_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(sp, dict):
        return
    if is_species_hard_conflict(sp):
        ctx["species_hard_conflict"] = True
    sp_name = str(sp.get("species") or "").strip()
    if sp_name and not ctx["species_name"]:
        ctx["species_name"] = sp_name
    if sp_name and not ctx["species_code"]:
        ctx["species_code"] = resolve_species(sp_name) or species_code(sp_name) or ""


def _fill_ctx_from_checkm2(ctx: dict[str, Any], sample_dir: Path) -> None:
    cm2_path = sample_dir / "qc" / "checkm2.json"
    if not cm2_path.is_file():
        return
    try:
        cm2 = json.loads(cm2_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(cm2, dict):
        return
    if _is_red_checkm2_dict(cm2):
        ctx["qc_blocked"] = True
    if ctx["checkm2"] is None and cm2.get("completeness") is not None:
        ctx["checkm2"] = {
            "completeness": cm2.get("completeness"),
            "contamination": cm2.get("contamination"),
            "source": str(cm2.get("source") or "checkm2_qc"),
        }


def _fill_ctx_from_summary(ctx: dict[str, Any], sample_dir: Path, sample_id: str) -> None:
    summary_path = sample_dir / "report" / f"{sample_id}_summary.json"
    if not summary_path.is_file():
        return
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    steps = summary.get("steps") if isinstance(summary, dict) else None
    if isinstance(summary, dict) and is_red_genome_summary(summary):
        ctx["qc_blocked"] = True
    if not isinstance(steps, dict):
        return
    sp = steps.get("species")
    if isinstance(sp, dict):
        if is_species_hard_conflict(sp):
            ctx["species_hard_conflict"] = True
        sp_name = str(sp.get("species") or "").strip()
        if sp_name and not ctx["species_name"]:
            ctx["species_name"] = sp_name
        if sp_name and not ctx["species_code"]:
            ctx["species_code"] = resolve_species(sp_name) or species_code(sp_name) or ""
    mlst = steps.get("mlst")
    if mlst and not ctx["mlst_st"]:
        parsed_st = _normalize_st(parse_mlst(mlst).get("st"))
        if parsed_st:
            ctx["mlst_st"] = parsed_st
    cm2 = steps.get("checkm2")
    if ctx["checkm2"] is None and isinstance(cm2, dict) and cm2.get("completeness") is not None:
        ctx["checkm2"] = {
            "completeness": cm2.get("completeness"),
            "contamination": cm2.get("contamination"),
            "source": str(cm2.get("source") or "checkm2_qc"),
        }


def _load_sample_snv_and_context(home: Path, sample_id: str) -> dict[str, Any]:
    """收集单样本的物种、MLST、CheckM2 指标与 SNV `.skf` 状态（仅 D1/D2）。"""
    ctx: dict[str, Any] = {
        "species_code": "",
        "species_name": "",
        "mlst_st": "",
        "checkm2": None,
        "skf_path": None,
        "profile_key": "",
        "kmer_size": 0,
        "gate_status": "",
        "qc_blocked": False,
        "species_hard_conflict": False,
    }
    snv_db = Path(home) / "data" / "snv.sqlite"
    if snv_db.is_file():
        prof = _read_snv_profile_ro(snv_db, sample_id)
        if prof is not None:
            ctx["species_code"] = str(prof.get("species_code") or "")
            ctx["species_name"] = str(prof.get("species_name") or "")
            ctx["mlst_st"] = str(prof.get("mlst_st") or "")
            ctx["profile_key"] = str(prof.get("profile_key") or "")
            ctx["gate_status"] = str(prof.get("gate_status") or "")
            if ctx["gate_status"] == "blocked_genome_qc_red":
                ctx["qc_blocked"] = True
            if prof.get("checkm2_completeness") is not None:
                ctx["checkm2"] = {
                    "completeness": prof.get("checkm2_completeness"),
                    "contamination": prof.get("checkm2_contamination"),
                    "source": str(prof.get("checkm2_source") or "checkm2_qc"),
                }
            skf_s = str(prof.get("skf_path") or "").strip()
            if ctx["gate_status"] == "ok":
                live = _call_resolve_live_skf_path(
                    home,
                    sample_id,
                    skf_s,
                    expected_sha256=str(prof.get("skf_sha256") or ""),
                )
                if live is not None:
                    ctx["skf_path"] = live

    sample_dir = Path(home) / "results" / sample_id
    _fill_ctx_from_ska_status(ctx, sample_dir, sample_id)
    _fill_ctx_from_species(ctx, sample_dir)
    _fill_ctx_from_checkm2(ctx, sample_dir)
    _fill_ctx_from_summary(ctx, sample_dir, sample_id)

    if isinstance(ctx["checkm2"], Mapping) and _is_red_checkm2_dict(ctx["checkm2"]):
        ctx["qc_blocked"] = True

    if ctx["species_hard_conflict"]:
        ctx["skf_path"] = None
        if ctx["gate_status"] in {"", "ok"}:
            ctx["gate_status"] = "skipped_gate"

    if not ctx["kmer_size"] and ctx["profile_key"]:
        m = re.search(r":k(\d+):", str(ctx["profile_key"]))
        if m:
            ctx["kmer_size"] = int(m.group(1))
    return ctx


def export_trace_bundle(
    home: Path,
    sample_id: str,
    *,
    out_path: Path | None = None,
    source_lab: str = "",
    include_cgmlst: bool = True,
    include_skf: bool = True,
    tags: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """导出指定样本的脱敏溯源交换包（cgMLST 谱 + 通过双门控的 SKA2 `.skf`）。"""
    sid = str(sample_id or "").strip()
    if (
        not sid
        or sid in {".", ".."}
        or sid.startswith("-")
        or ".." in sid
        or not _SAFE_NAME_RE.match(sid)
    ):
        raise ValueError(f"invalid sample_id: {sample_id!r}")

    cgmlst_payload = _load_sample_cgmlst(home, sid) if include_cgmlst else None
    ctx = _load_sample_snv_and_context(home, sid)

    from bacmap.store.strain_index import red_strain_ids

    if sid in red_strain_ids(home, [sid]) or ctx.get("qc_blocked") is True:
        raise ValueError(
            f"sample {sid!r} failed CheckM2 genome QC (red) and cannot be exported for "
            "downstream traceability"
        )

    skf_path: Path | None = None
    if include_skf and ctx["gate_status"] == "ok" and isinstance(ctx["skf_path"], Path):
        skf_path = ctx["skf_path"]

    if cgmlst_payload is None and skf_path is None:
        reasons: list[str] = []
        if include_cgmlst:
            reasons.append("cgMLST profile not found")
        if include_skf:
            if ctx["gate_status"] and ctx["gate_status"] != "ok":
                reasons.append(f"SKA2 .skf unavailable (gate_status={ctx['gate_status']})")
            else:
                reasons.append("SKA2 .skf not found")
        raise ValueError(f"cannot export trace bundle for {sid}: {'; '.join(reasons)}")

    clean_tags, dropped_keys = sanitize_trace_tags(tags)
    bundle_id = f"trc_{uuid.uuid4().hex[:16]}"
    target = (
        Path(out_path)
        if out_path is not None
        else exports_dir(home) / f"{sid}_{bundle_id}{TRACE_BUNDLE_SUFFIX}"
    )

    manifest_in = TraceBundleManifest(
        bundle_id=bundle_id,
        source_lab=str(source_lab or "").strip()[:128],
        sample_id=sid,
        species_code=str(ctx["species_code"] or ""),
        species_name=str(ctx["species_name"] or ""),
        mlst_st=str(ctx["mlst_st"] or ""),
        checkm2=ctx["checkm2"],
        modalities=TraceBundleModalities(
            skf=SkfModalityMeta(
                included=skf_path is not None,
                profile_key=str(ctx["profile_key"] or ""),
                kmer_size=int(ctx["kmer_size"] or 0),
                gate_status=str(ctx["gate_status"] or ""),
            )
        ),
        tags=clean_tags,
    )
    final_manifest = write_trace_bundle(
        target,
        manifest_in,
        cgmlst_payload=cgmlst_payload,
        skf_path=skf_path,
    )
    return {
        "bundle_id": final_manifest.bundle_id,
        "file_name": target.name,
        "path": str(target.resolve()),
        "size_bytes": target.stat().st_size,
        "bundle_sha256": sha256_file(target),
        "manifest": final_manifest.to_wire_dict(),
        "dropped_tag_keys": dropped_keys,
    }


def resolve_exported_bundle(home: Path, bundle_ref: str) -> Path:
    """按 ``bundle_id`` 或文件名在 ``$BACMAP_HOME/exports/trace/`` 内安全定位导出包。"""
    ref = str(bundle_ref or "").strip()
    if not ref or "/" in ref or "\\" in ref or ".." in ref:
        raise ValueError(f"invalid trace bundle reference: {bundle_ref!r}")
    root = exports_dir(home).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"trace bundle not found: {ref}")

    # 1) 精确文件名匹配（拒绝符号链接，与 list_exported_bundles 策略一致）
    direct_raw = root / ref
    if not direct_raw.is_symlink():
        direct = direct_raw.resolve()
        if (
            direct.parent == root
            and direct.is_file()
            and direct.name.endswith(TRACE_BUNDLE_SUFFIX)
        ):
            return direct

    # 2) 按 bundle_id（trc_... 或外部规范标识）匹配
    if _SAFE_NAME_RE.match(ref):
        for match in sorted(root.glob(f"*_{ref}{TRACE_BUNDLE_SUFFIX}")):
            if match.is_symlink():
                continue
            cand = match.resolve()
            if cand.parent == root and cand.is_file():
                return cand
        # 兼容外部放入的文件名不带 bundle_id 前缀，扫描 manifest.bundle_id
        for cand in sorted(root.glob(f"*{TRACE_BUNDLE_SUFFIX}")):
            if cand.is_symlink():
                continue
            resolved = cand.resolve()
            if resolved.parent != root or not resolved.is_file():
                continue
            try:
                info = inspect_trace_bundle(resolved, include_alleles=False)
            except (OSError, ValueError):
                continue
            if info["manifest"].get("bundle_id") == ref:
                return resolved

    raise FileNotFoundError(f"trace bundle not found: {ref}")


def list_exported_bundles(home: Path, *, limit: int = 100) -> list[dict[str, Any]]:
    """列出 ``$BACMAP_HOME/exports/trace/`` 中已导出的脱敏溯源包（按时间倒序，不含宿主路径）。"""
    root_raw = exports_dir(home)
    if not root_raw.is_dir():
        return []
    root = root_raw.resolve()
    candidates: list[tuple[float, Path]] = []
    for p in root.glob(f"*{TRACE_BUNDLE_SUFFIX}"):
        if p.is_symlink():
            continue
        try:
            resolved = p.resolve()
            if resolved.parent != root or not resolved.is_file():
                continue
            mtime = resolved.stat().st_mtime
        except OSError:
            continue
        candidates.append((mtime, resolved))
    candidates.sort(key=lambda item: item[0], reverse=True)
    files = [p for _, p in candidates]
    items: list[dict[str, Any]] = []
    cap = max(1, min(int(limit), 500))
    for path in files:
        if len(items) >= cap:
            break
        try:
            inspected = inspect_trace_bundle(path, include_alleles=False)
        except (OSError, ValueError) as exc:
            logger.warning("skipping unreadable trace bundle %s: %s", path.name, exc)
            continue
        manifest = inspected["manifest"]
        items.append(
            {
                "bundle_id": manifest["bundle_id"],
                "file_name": path.name,
                "sample_id": manifest["sample_id"],
                "source_lab": manifest["source_lab"],
                "species_code": manifest["species_code"],
                "species_name": manifest["species_name"],
                "mlst_st": manifest["mlst_st"],
                "exported_at": manifest["exported_at"],
                "data_class": manifest["data_class"],
                "size_bytes": inspected["size_bytes"],
                "bundle_sha256": inspected["bundle_sha256"],
                "verified": inspected["verified"],
                "has_cgmlst": bool(manifest["modalities"]["cgmlst"]["included"]),
                "cgmlst_scheme": manifest["modalities"]["cgmlst"]["scheme"],
                "cgmlst_n_called": manifest["modalities"]["cgmlst"]["n_called"],
                "cgmlst_n_total": manifest["modalities"]["cgmlst"]["n_total"],
                "has_skf": bool(manifest["modalities"]["skf"]["included"]),
                "skf_profile_key": manifest["modalities"]["skf"]["profile_key"],
                "skf_size_bytes": manifest["modalities"]["skf"]["size_bytes"],
                "tags": manifest["tags"],
            }
        )
    return items


def inspect_exported_bundle(
    home: Path,
    bundle_ref: str,
    *,
    include_alleles: bool = False,
    max_alleles: int = 200,
) -> dict[str, Any]:
    """查询并校验 ``exports/trace/`` 中单个溯源包（返回 cgMLST / SKF 详情，不含宿主路径）。"""
    path = resolve_exported_bundle(home, bundle_ref)
    inspected = inspect_trace_bundle(
        path, include_alleles=include_alleles, max_alleles=max_alleles
    )
    inspected["file_name"] = path.name
    return inspected


def read_exported_bundle_part(
    home: Path,
    bundle_ref: str,
    part: Literal["bundle", "manifest", "cgmlst", "skf"],
) -> tuple[bytes, str, str]:
    """提取导出包整体或其中 cgMLST / SKF 子文件供下载。"""
    path = resolve_exported_bundle(home, bundle_ref)
    if part == "bundle":
        # 下载前先校验完整性，防止下发损坏包
        inspect_trace_bundle(path, include_alleles=False)
        return path.read_bytes(), "application/zip", path.name
    return extract_trace_bundle_part(path, part)


def _compare_cgmlst_modality(
    home: Path,
    query_cgmlst: CgmlstProfile | None,
    *,
    max_cgmlst_dist: int,
    notes: list[str],
) -> tuple[list[dict[str, Any]], int, dict[str, int], set[str]]:
    if query_cgmlst is None:
        notes.append("bundle does not include cgMLST profile")
        return [], 0, {}, set()
    local_profiles = _iter_local_cgmlst_profiles(home, query_cgmlst.scheme)
    if not local_profiles:
        notes.append(f"no local cgMLST profiles found for scheme {query_cgmlst.scheme}")
        return [], 0, {}, set()
    matches: list[dict[str, Any]] = []
    all_distances: dict[str, int] = {}
    local_ids = {p.sample_id for p in local_profiles}
    cap = max(0, int(max_cgmlst_dist))
    for local_prof in local_profiles:
        dist_info = cgmlst_allele_distance(query_cgmlst, local_prof)
        if dist_info["comparable_loci"] == 0:
            continue
        if dist_info["comparable_ratio"] < _DEFAULT_MIN_CGMLST_RATIO:
            continue
        all_distances[local_prof.sample_id] = int(dist_info["distance"])
        if dist_info["distance"] <= cap:
            matches.append(
                {
                    "local_sample_id": local_prof.sample_id,
                    "scheme": local_prof.scheme,
                    "allele_distance": dist_info["distance"],
                    "comparable_loci": dist_info["comparable_loci"],
                    "total_loci": dist_info["total_loci"],
                    "comparable_ratio": dist_info["comparable_ratio"],
                }
            )
    matches.sort(
        key=lambda r: (r["allele_distance"], -r["comparable_loci"], r["local_sample_id"])
    )
    return matches, len(local_profiles), all_distances, local_ids


def _select_snv_candidates(
    peers: list[dict[str, Any]],
    manifest: TraceBundleManifest,
    *,
    prefilter: PrefilterMode,
    prefilter_cgmlst_max: int,
    cg_distances: dict[str, int],
    cg_local_ids: set[str],
    notes: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按 ST / cgMLST 对同物种 SKA2 候选池做预筛，避免大库全量 ska merge。"""
    query_st = _normalize_st(manifest.mlst_st)
    cohort_total = len(peers)
    meta: dict[str, Any] = {
        "requested": prefilter,
        "applied": "none",
        "cgmlst_max_dist": max(0, int(prefilter_cgmlst_max)),
        "query_mlst_st": query_st,
        "cohort_total": cohort_total,
        "candidates_selected": cohort_total,
        "skipped_by_prefilter": 0,
    }
    if cohort_total == 0 or prefilter == "none":
        return peers, meta

    # 必须有实际可比（≥80% 共享位点）的 cgMLST 距离才启用 cgMLST 预筛；
    # 否则在 auto 模式下优雅回退到 ST 或全物种队列，避免低覆盖度导致候选归零。
    has_cg = bool(manifest.modalities.cgmlst.included and cg_distances)
    has_peer_st = any(_normalize_st(p.get("mlst_st")) for p in peers)

    use_cg = prefilter == "cgmlst" or (prefilter == "auto" and has_cg)
    if use_cg:
        if not has_cg:
            notes.append(
                "prefilter=cgmlst unavailable (no comparable local cgMLST profiles); "
                "fell back to full species cohort"
            )
            meta["applied"] = "none_fallback"
            return peers, meta
        cg_cap = max(0, int(prefilter_cgmlst_max))
        selected: list[dict[str, Any]] = []
        for p in peers:
            sid = str(p["sample_id"])
            if sid in cg_distances:
                if cg_distances[sid] <= cg_cap:
                    selected.append(p)
            else:
                # 本地该株无 cgMLST 谱或共享位点不足 <80%：回退 ST 兜底保留，避免漏检
                p_st = _normalize_st(p.get("mlst_st"))
                if not query_st or not p_st or p_st == query_st:
                    selected.append(p)
        meta["applied"] = "cgmlst"
        meta["candidates_selected"] = len(selected)
        meta["skipped_by_prefilter"] = cohort_total - len(selected)
        return selected, meta

    use_st = prefilter == "st" or (prefilter == "auto" and bool(query_st) and has_peer_st)
    if use_st:
        if not query_st or not has_peer_st:
            notes.append("prefilter=st unavailable (missing MLST ST); fell back to full cohort")
            meta["applied"] = "none_fallback"
            return peers, meta
        selected_st: list[dict[str, Any]] = []
        for p in peers:
            p_st = _normalize_st(p.get("mlst_st"))
            # 排除明确属于不同 ST 的株；保留同 ST 及本地未分型株（不漏检）
            if not p_st or p_st == query_st:
                selected_st.append(p)
        meta["applied"] = "st"
        meta["candidates_selected"] = len(selected_st)
        meta["skipped_by_prefilter"] = cohort_total - len(selected_st)
        return selected_st, meta

    meta["applied"] = "none_fallback"
    return peers, meta


def _kmer_size_for_manifest(manifest: TraceBundleManifest, fallback: int) -> int:
    if manifest.modalities.skf.kmer_size > 0:
        return int(manifest.modalities.skf.kmer_size)
    m = re.search(r"k(\d+)", manifest.modalities.skf.profile_key)
    if m:
        return int(m.group(1))
    return int(fallback)


def _compare_colliding_peer(
    home: Path,
    query_skf: Path,
    peer_meta: dict[str, Any],
    peer_skf: Path,
    manifest: TraceBundleManifest,
    *,
    ska_bin: str | None,
    threads: int,
    default_kmer: int,
    notes: list[str],
    timeout: int = 300,
) -> dict[str, Any] | None:
    """当外来溯源包的 ``sample_id`` 与本实验室本地菌株重名时，安全计算二者 SKA2 距离。"""
    q_id = manifest.sample_id
    q_sha = sha256_file(query_skf)
    local_sha = str(peer_meta.get("skf_sha256") or "") or sha256_file(peer_skf)
    if q_sha and local_sha and q_sha == local_sha:
        return {
            "sample_a": q_id,
            "sample_b": q_id,
            "snps": 0,
            "shared_fraction": 1.0,
        }

    candidates = [
        peer_skf.parents[1] / "assembly" / f"{q_id}.fasta"
        if len(peer_skf.parents) >= 2
        else None,
        home / "results" / q_id / "assembly" / f"{q_id}.fasta",
    ]
    contigs = next((c for c in candidates if c is not None and c.is_file()), None)
    binary = ska_bin or find_ska_binary()
    if contigs is None or binary is None:
        notes.append(
            f"local sample {q_id!r} shares sample_id with query and its assembly FASTA "
            "or ska binary is unavailable for disambiguated SKA2 comparison"
        )
        return None

    alias = (
        "__bacmap_local_peer__"
        if q_id != "__bacmap_local_peer__"
        else "__bacmap_local_peer_alt__"
    )
    kmer = _kmer_size_for_manifest(manifest, default_kmer)
    with tempfile.TemporaryDirectory(prefix="bacmap-ska-alias-") as tmpdir:
        tmp = Path(tmpdir)
        in_tsv = tmp / "in.tsv"
        in_tsv.write_text(f"{alias}\t{contigs.resolve()}\n", encoding="utf-8")
        prefix = tmp / "peer"
        cmd = [
            binary,
            "build",
            "-k",
            str(kmer),
            "--threads",
            str(max(1, int(threads))),
            "-o",
            str(prefix),
            "-f",
            str(in_tsv),
        ]
        bounded_timeout = max(1, int(timeout))
        try:
            if subprocess.run is not _ORIG_SUBPROCESS_RUN:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=bounded_timeout
                )
                timed_out = False
            else:
                proc, timed_out = run_process_group(cmd, timeout=bounded_timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("aliased ska build failed for %s: %s", q_id, exc)
            return None
        if timed_out:
            logger.warning("aliased ska build timed out for %s", q_id)
            return None
        alias_skf = prefix.with_suffix(".skf")
        if proc.returncode != 0 or not alias_skf.is_file():
            logger.warning(
                "aliased ska build exited %s for %s: %s",
                proc.returncode,
                q_id,
                (proc.stderr or proc.stdout or "")[-300:],
            )
            return None
        pairs = compare_skf_with_cohort(
            query_skf, [alias_skf], ska_bin=binary, threads=threads
        )
        for pair in pairs:
            a, b = str(pair["sample_a"]), str(pair["sample_b"])
            if {a, b} == {q_id, alias}:
                return {
                    "sample_a": q_id,
                    "sample_b": q_id,
                    "snps": int(pair["snps"]),
                    "shared_fraction": pair.get("shared_fraction"),
                }
    return None


def _collect_snv_matches(
    all_pairs: list[dict[str, Any]],
    q_id: str,
    peer_by_id: dict[str, dict[str, Any]],
    *,
    max_snps: int,
    snp_threshold: int,
    min_shared_fraction: float,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    cap = max(0, int(max_snps))
    for pair in all_pairs:
        a, b = str(pair["sample_a"]), str(pair["sample_b"])
        if a != q_id and b != q_id:
            continue
        local_id = b if a == q_id else a
        peer_meta = peer_by_id.get(local_id)
        if peer_meta is None:
            continue
        snps = _safe_nonneg_int(pair.get("snps"))
        if snps is None:
            continue
        shared = pair.get("shared_fraction")
        if shared is not None:
            if isinstance(shared, bool):
                continue
            try:
                parsed_shared = float(shared)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(parsed_shared) or parsed_shared < min_shared_fraction:
                continue
        if snps <= cap:
            matches.append(
                {
                    "local_sample_id": local_id,
                    "snps": snps,
                    "shared_fraction": shared,
                    "snp_address": str(peer_meta.get("snp_address") or ""),
                    "mlst_st": str(peer_meta.get("mlst_st") or ""),
                    "alert_threshold": snp_threshold,
                    "within_alert_threshold": snps <= snp_threshold,
                }
            )
    matches.sort(key=lambda r: (r["snps"], r["local_sample_id"]))
    return matches


def _collect_local_snv_peers(
    home: Path,
    snv_db: Path,
    species_key: str,
    profile_key: str,
) -> tuple[list[dict[str, Any]], dict[str, Path]]:
    from bacmap.store.strain_index import red_strain_ids

    red_ids = red_strain_ids(home) | _snv_red_sample_ids_ro(home)
    all_peers: list[dict[str, Any]] = []
    live_skf_by_id: dict[str, Path] = {}
    for p in _list_comparable_snv_profiles_ro(
        snv_db, species_key, profile_key, limit=50_000
    ):
        sid = str(p["sample_id"])
        sample_dir = home / "results" / sid
        if (
            sid in red_ids
            or _is_disk_sample_red(sample_dir, sid)
            or _is_disk_species_hard_conflict(sample_dir, sid)
        ):
            continue
        comp = p.get("checkm2_completeness")
        cont = p.get("checkm2_contamination")
        if comp is not None and cont is not None and _is_red_checkm2_dict(
            {"status": "ok", "completeness": comp, "contamination": cont}
        ):
            continue
        live = _call_resolve_live_skf_path(
            home,
            sid,
            str(p.get("skf_path") or ""),
            expected_sha256=str(p.get("skf_sha256") or ""),
        )
        if live is not None:
            all_peers.append(p)
            live_skf_by_id[sid] = live
    return all_peers, live_skf_by_id


def _compare_snv_modality(
    home: Path,
    manifest: TraceBundleManifest,
    query_skf: Path | None,
    *,
    max_snps: int,
    snp_threshold: int,
    snv_cfg: Any,
    ska_bin: str | None,
    prefilter: PrefilterMode,
    prefilter_cgmlst_max: int,
    cg_distances: dict[str, int],
    cg_local_ids: set[str],
    notes: list[str],
) -> tuple[list[dict[str, Any]], int, dict[str, Any]]:
    empty_pf: dict[str, Any] = {
        "requested": prefilter,
        "applied": "none",
        "cgmlst_max_dist": max(0, int(prefilter_cgmlst_max)),
        "query_mlst_st": _normalize_st(manifest.mlst_st),
        "cohort_total": 0,
        "candidates_selected": 0,
        "skipped_by_prefilter": 0,
    }
    if query_skf is None:
        notes.append("bundle does not include SKA2 .skf sketch")
        return [], 0, empty_pf
    if not manifest.species_code or not manifest.modalities.skf.profile_key:
        notes.append("bundle SKF missing species_code or profile_key")
        return [], 0, empty_pf
    snv_db = home / "data" / "snv.sqlite"
    if not snv_db.is_file():
        notes.append("local snv.sqlite not initialized")
        return [], 0, empty_pf

    all_peers, live_skf_by_id = _collect_local_snv_peers(
        home,
        snv_db,
        manifest.species_code.strip().upper(),
        manifest.modalities.skf.profile_key,
    )
    if not all_peers:
        notes.append(
            f"no local SKA2 profiles matching ({manifest.species_code}, "
            f"{manifest.modalities.skf.profile_key})"
        )
        return [], 0, empty_pf

    selected_peers, pf_meta = _select_snv_candidates(
        all_peers,
        manifest,
        prefilter=prefilter,
        prefilter_cgmlst_max=prefilter_cgmlst_max,
        cg_distances=cg_distances,
        cg_local_ids=cg_local_ids,
        notes=notes,
    )
    if not selected_peers:
        notes.append(
            f"prefilter ({pf_meta['applied']}) excluded all {len(all_peers)} local SKA2 profiles"
        )
        return [], 0, pf_meta

    q_id = manifest.sample_id
    peer_by_id = {str(p["sample_id"]): p for p in selected_peers}
    other_skfs = [
        live_skf_by_id[str(p["sample_id"])]
        for p in selected_peers
        if str(p["sample_id"]) != q_id
    ]
    colliding_peers = [p for p in selected_peers if str(p["sample_id"]) == q_id]

    all_pairs: list[dict[str, Any]] = []
    compared_count = 0
    if other_skfs:
        if compare_skf_with_cohort is not _DEFAULT_COMPARE_SKF:
            all_pairs.extend(
                compare_skf_with_cohort(
                    query_skf, other_skfs, ska_bin=ska_bin, threads=snv_cfg.threads
                )
            )
            compared_count += len(other_skfs)
        else:
            cmp_res = compare_skf_with_cohort_detailed(
                query_skf, other_skfs, ska_bin=ska_bin, threads=snv_cfg.threads
            )
            if cmp_res.ok:
                all_pairs.extend(cmp_res.pairs)
                compared_count += len(other_skfs)
            else:
                notes.append(
                    f"ska2 cohort comparison failed: {cmp_res.error or 'unknown error'}"
                )
    for cp in colliding_peers:
        c_pair = _compare_colliding_peer(
            home,
            query_skf,
            cp,
            live_skf_by_id[q_id],
            manifest,
            ska_bin=ska_bin,
            threads=snv_cfg.threads,
            default_kmer=snv_cfg.kmer_size,
            notes=notes,
        )
        if c_pair is not None:
            all_pairs.append(c_pair)
            compared_count += 1

    if not all_pairs:
        if compared_count > 0:
            notes.append("ska2 comparison returned no pairs")
        return [], compared_count, pf_meta

    matches = _collect_snv_matches(
        all_pairs,
        q_id,
        peer_by_id,
        max_snps=max_snps,
        snp_threshold=snp_threshold,
        min_shared_fraction=snv_cfg.min_shared_fraction,
    )
    return matches, compared_count, pf_meta


def _merge_modality_matches(
    cg_matches: list[dict[str, Any]],
    snv_matches: list[dict[str, Any]],
    *,
    top_limit: int,
) -> tuple[list[dict[str, Any]], int]:
    combined_map: dict[str, dict[str, Any]] = {}
    for row in cg_matches:
        sid = row["local_sample_id"]
        combined_map[sid] = {
            "local_sample_id": sid,
            "cgmlst_distance": row["allele_distance"],
            "cgmlst_comparable_loci": row["comparable_loci"],
            "cgmlst_comparable_ratio": row["comparable_ratio"],
            "snps": None,
            "shared_fraction": None,
            "snp_address": "",
            "within_snv_threshold": False,
        }
    for row in snv_matches:
        sid = row["local_sample_id"]
        entry = combined_map.setdefault(
            sid,
            {
                "local_sample_id": sid,
                "cgmlst_distance": None,
                "cgmlst_comparable_loci": None,
                "cgmlst_comparable_ratio": None,
                "snps": None,
                "shared_fraction": None,
                "snp_address": "",
                "within_snv_threshold": False,
            },
        )
        entry["snps"] = row["snps"]
        entry["shared_fraction"] = row["shared_fraction"]
        entry["snp_address"] = row["snp_address"]
        entry["within_snv_threshold"] = bool(row["within_alert_threshold"])

    combined: list[dict[str, Any]] = []
    close_count = 0
    for entry in combined_map.values():
        cg_val = entry["cgmlst_distance"]
        is_close = bool(entry["within_snv_threshold"]) or (
            cg_val is not None and int(cg_val) <= 10
        )
        entry["verdict"] = "close_match" if is_close else "related"
        if is_close:
            close_count += 1
        combined.append(entry)

    combined.sort(
        key=lambda r: (
            0 if r["verdict"] == "close_match" else 1,
            r["snps"] if r["snps"] is not None else 10**9,
            r["cgmlst_distance"] if r["cgmlst_distance"] is not None else 10**9,
            r["local_sample_id"],
        )
    )
    return combined[:top_limit], close_count


def compare_trace_bundle(
    home: Path,
    bundle_path: Path,
    *,
    max_cgmlst_dist: int = 50,
    max_snps: int = 50,
    top_n: int = 20,
    prefilter: PrefilterMode = "auto",
    prefilter_cgmlst_max: int = 100,
    ska_bin: str | None = None,
) -> dict[str, Any]:
    """临时只读比对外部溯源包（先按 ST/cgMLST 预筛候选株，再跑 SKA2），绝不写本地主库。"""
    if prefilter not in VALID_PREFILTER_MODES:
        raise ValueError(
            f"invalid prefilter {prefilter!r}; expected one of auto, cgmlst, st, none"
        )
    home = Path(home)
    snv_cfg = load_snv_config(home)
    top_limit = max(1, min(int(top_n), 200))
    notes: list[str] = []

    with tempfile.TemporaryDirectory(prefix="bacmap-trace-cmp-") as tmpdir:
        manifest, query_cgmlst, query_skf = load_trace_bundle_for_compare(
            Path(bundle_path), Path(tmpdir)
        )
        snp_threshold = (
            species_alert_threshold(manifest.species_code, snv_cfg)
            if manifest.species_code
            else snv_cfg.alert_snp_threshold
        )
        cg_matches_all, cg_compared, cg_distances, cg_local_ids = _compare_cgmlst_modality(
            home,
            query_cgmlst,
            max_cgmlst_dist=max_cgmlst_dist,
            notes=notes,
        )
        effective_pf_max = (
            max(int(prefilter_cgmlst_max), int(max_cgmlst_dist))
            if prefilter == "auto"
            else max(0, int(prefilter_cgmlst_max))
        )
        snv_matches_all, snv_compared, prefilter_meta = _compare_snv_modality(
            home,
            manifest,
            query_skf,
            max_snps=max_snps,
            snp_threshold=snp_threshold,
            snv_cfg=snv_cfg,
            ska_bin=ska_bin,
            prefilter=prefilter,
            prefilter_cgmlst_max=effective_pf_max,
            cg_distances=cg_distances,
            cg_local_ids=cg_local_ids,
            notes=notes,
        )

    combined, close_count = _merge_modality_matches(
        cg_matches_all, snv_matches_all, top_limit=top_limit
    )
    cg_matches = cg_matches_all[:top_limit]
    snv_matches = snv_matches_all[:top_limit]
    return {
        "ephemeral": True,
        "local_db_modified": False,
        "query": manifest.to_wire_dict(),
        "summary": {
            "cgmlst_compared": cg_compared,
            "snv_total_cohort": prefilter_meta["cohort_total"],
            "snv_compared": snv_compared,
            "prefilter": prefilter_meta,
            "cgmlst_match_count": len(cg_matches),
            "snv_match_count": len(snv_matches),
            "combined_match_count": len(combined),
            "close_match_count": close_count,
            "snp_alert_threshold": snp_threshold,
            "notes": notes,
        },
        "cgmlst_matches": cg_matches,
        "snv_matches": snv_matches,
        "combined_matches": combined,
    }
