"""gspec 分型编排（ADR-20：bacmap 只编排 + 适配）。

对样本生效的每个 gspec 库执行 screen（gene 库再 typing），把每库结果与状态
汇总为一个 JSON：

    {
      "status": "ran" | "skipped" | "empty",
      "species": {"verdict": "V_parahaemolyticus", "code": "VPA", "confidence": "high"},
      "databases": {
        "lmo_sero": {"kind": "gene", "status": "ran",
                        "schemes": {"doumith_serogroup": "IIa"},
                        "confidence": "high", "genes": [...]},
        "ecoh":       {"kind": "gene", "status": "no_scheme",
                        "error": "database 'ecoh' carries no typing scheme"},
        "vpa_ok":     {"kind": "cluster", "status": "ran",
                        "best_locus": "OL3", "type": "O3",
                        "phenotype": "O3:K6",
                        "phenotypes": {"o_group": {...}, "k_group": {...}}},
        "vpa_pai":    {"kind": "cluster", "status": "ran", "best_locus": "VPaI-5",
                        "loci_count": 8, "loci": [{"locus": "VPaI-5", ...}]}
      }
    }

库清单来源（v1.4.40）：
- 有 ``--species``（工作流路径）时，按 gside verdict → 物种码 → 用户
  ``tool_selection.yaml`` 的 gspec 段 → 生效库列表；低置信度/未识别不路由物种特异库。
- 无 ``--species`` 时沿用 ``--databases``（兼容旧调用/单测）。

状态语义（**绝不猜测**）：
- ``ran``        成功（gene 库有 typing scheme 并给出表型；cluster 库完成 screen）；
- ``no_scheme``  gene 库存在但未 build --typing（gspec 报 TYPING_NO_SCHEME）；
- ``unavailable`` 库未安装（gspec 报 DATABASE_NOT_FOUND）——能力未就绪，不是失败；
- ``skipped``    gspec 不在 PATH；
- ``failed``     screen/typing 执行失败（带 stage/error）。

``eco_dec`` 由 DEC 专用步骤处理，在此排除以避免重复执行；cluster 库的 typing
已在 screen 内完成，绝不再对 TSV 跑 ``gspec typing``。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

# 由 DEC 专用步骤承担的库（避免重复执行）：eco_dec 走 run_dec_typing.py。
from bacmap.core.analysis.database_panels import PANEL_DATABASES
from bacmap.workflow.proc import run_process_group

_ORIG_SUBPROCESS_RUN = subprocess.run

# eco_dec 走 DEC 专用步骤；通用毒力/耐药/质粒面板走 panel_screens.smk。
_HANDLED_ELSEWHERE = frozenset({"eco_dec", *PANEL_DATABASES})

_NO_SCHEME_CODES = frozenset({"TYPING_NO_SCHEME"})
_NO_DATA_CODES = frozenset({"TYPING_NO_DATA"})
_SAFE_DB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _validate_db_name(db: str) -> str | None:
    cleaned = str(db or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_DB_RE.fullmatch(cleaned)
    ):
        return f"invalid gspec database name: {db!r}"
    return None


def _phenotypes(payload: dict[str, Any]) -> dict[str, str]:
    files = payload.get("files")
    entry = files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    phenotypes = entry.get("phenotypes")
    if not isinstance(phenotypes, dict):
        return {}
    return {
        str(k): str((v or {}).get("phenotype") or "")
        for k, v in phenotypes.items()
        if isinstance(v, dict)
    }


def _first_confidence(payload: dict[str, Any]) -> str:
    files = payload.get("files")
    entry = files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    phenotypes = entry.get("phenotypes")
    if not isinstance(phenotypes, dict) or not phenotypes:
        return ""
    first = next(iter(phenotypes.values()))
    return str((first or {}).get("confidence") or "") if isinstance(first, dict) else ""


def _first_genes(payload: dict[str, Any]) -> list[str]:
    files = payload.get("files")
    entry = files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    genes = entry.get("genes")
    if isinstance(genes, list):
        return [str(g) for g in genes]
    # gspec ≥0.10 的 screen JSON 没有 genes 键：从 hits 的 gene 字段去重收集
    # （保持首次出现顺序），供毒力标记（tdh/trh/tlh）等判定使用。
    seen: list[str] = []
    for hit in entry.get("hits") or []:
        if isinstance(hit, dict):
            gene = str(hit.get("gene", "")).strip()
            if gene and gene not in seen:
                seen.append(gene)
    return seen


def _gspec_error(text: str | None) -> tuple[str, str] | None:
    """从 gspec 输出里取 ``gspec.error/1`` 的 (code, message)；非错误 → None。"""
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("schema") == "gspec.error/1":
            return str(payload.get("code", "")), str(payload.get("message", ""))
    return None


def _route(species_json: Path) -> tuple[str, str, str]:
    """gside verdict → (物种码, verdict, confidence)；低置信度归 UNK。

    ``UNK`` 仍会查用户覆盖层的 ``UNK`` 段：显式配置了 fallback 库时才跑，
    未配置则返回空列表（不会误用 species-specific 库）。
    """
    from bacmap.core.pathogen_registry import resolve_species
    from bacmap.core.species_codes import UNK

    try:
        payload = json.loads(species_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UNK, "", "low"
    if not isinstance(payload, dict):
        return UNK, "", "low"
    verdict = str(payload.get("species") or "")
    confidence = str(payload.get("confidence") or "low")
    # 兼容直接传入 gside 原始 JSON（物种/置信度嵌在 verdict 对象里）。
    raw_verdict = payload.get("verdict")
    if not verdict and isinstance(raw_verdict, dict):
        verdict = str(raw_verdict.get("species") or "")
        confidence = str(raw_verdict.get("confidence") or confidence)
    if verdict in {"", "Unknown", "Mixed/Unknown"} or confidence == "low":
        return UNK, verdict, confidence
    return resolve_species(verdict) or UNK, verdict, confidence


def _effective_databases(
    species_json: Path | None,
    selection_path: Path | None,
    sample: str,
    declared_species: str = "",
) -> tuple[list[str], dict[str, str], bool]:
    """Return (databases, species block, routed).

    ``routed=False`` means "no species verdict available, use --databases";
    ``routed=True`` with an empty list means "verdict available but no
    species-specific databases" (low confidence / unknown / user override).

    Workflow runs pass the declared (validated) samples.tsv species code as
    ``declared_species``: that is the same decision used by the DAG/routing
    and preflight, so gspec cannot silently route to a different species than
    MLST/cgMLST/report when gside's runtime verdict disagrees.
    """
    from bacmap.core.pathogen_registry import resolve_species
    from bacmap.core.species_codes import UNK
    from bacmap.core.tool_selection import load_selection

    declared_code = resolve_species(declared_species) if declared_species else None
    if species_json is None or not species_json.is_file():
        if declared_code and declared_code != UNK:
            species_block = {
                "verdict": "", "code": declared_code,
                "confidence": "", "source": "declared",
            }
            selection = load_selection(selection_path)
            return (
                selection.effective_gspec_databases(declared_code, sample=sample),
                species_block,
                True,
            )
        return [], {}, False
    code, verdict, confidence = _route(species_json)
    if declared_code and declared_code != UNK:
        effective_code = declared_code
        source = "declared"
    else:
        effective_code = code
        source = "verdict"
    species_block = {
        "verdict": verdict,
        "code": effective_code,
        "confidence": confidence,
        "source": source,
    }
    if declared_code and declared_code != UNK and code != declared_code:
        species_block["verdict_code"] = code
    selection = load_selection(selection_path)
    return (
        selection.effective_gspec_databases(effective_code, sample=sample),
        species_block,
        True,
    )


def _screen_tsv_genes(path: Path) -> list[str]:
    """从 gene 库的 screen 结果去重收集基因名（gspec ≥0.10 JSON 无 genes 键）。

    v1.10.21：screen 产物为 JSON（``<db>_screen.json``）；旧运行的 TSV 布局
    自动回退。派生给 ``gspec typing`` 的临时 TSV 也走本函数。
    """
    from bacmap.core.utils import parse_abricate_tsv, parse_gspec_report

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if path.suffix == ".json":
        try:
            rows = parse_gspec_report(text)
        except ValueError:
            if not text.lstrip().startswith("#"):
                return []
            rows = parse_abricate_tsv(text)
    else:
        rows = parse_abricate_tsv(text)
    seen: list[str] = []
    for row in rows:
        gene = str(row.get("GENE", "")).strip()
        if gene and gene not in seen:
            seen.append(gene)
    return seen


def _derive_typing_tsv(screen_json: Path) -> Path | None:
    """screen JSON 报告 → ``gspec typing`` 所需的表格（临时文件，调用方删）。

    ``gspec typing`` 只接受 abricate 形状表（FILE/%IDENTITY/%COVERAGE…），
    不认 ``gspec.report/1``——这里用共享解析层把 JSON 命中行写回 TSV。
    """
    import tempfile

    from bacmap.core.utils import parse_abricate_tsv, parse_gspec_report

    try:
        text = screen_json.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        rows = parse_gspec_report(text)
    except ValueError:
        # Legacy run directories may still carry an abricate-style TSV screen
        # product; anything else is malformed and must fail the stage.
        if not text.lstrip().startswith("#"):
            return None
        rows = parse_abricate_tsv(text)
    header = [
        "#FILE", "SEQUENCE", "START", "END", "STRAND", "GENE", "COVERAGE",
        "COVERAGE_MAP", "GAPS", "%COVERAGE", "%IDENTITY", "DATABASE",
        "ACCESSION", "PRODUCT", "RESISTANCE",
    ]
    fd, name = tempfile.mkstemp(suffix=".tsv", prefix=f"{screen_json.stem}_", text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\t".join(header) + "\n")
            for row in rows:
                fh.write(
                    "\t".join(
                        str(row.get(col, ""))
                        .replace("\t", " ")
                        .replace("\r", " ")
                        .replace("\n", " ")
                        for col in header
                    )
                    + "\n"
                )
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    return Path(name)


def _catalog(datadir: str) -> dict[str, Any]:
    from bacmap.tools.tool_catalog import fetch_gspec_catalog

    return fetch_gspec_catalog(datadir=datadir or None)


def _db_kind(catalog: dict[str, Any], db: str) -> str:
    entry = catalog.get(db)
    kind = str(getattr(entry, "kind", "") or "gene")
    # 复合分析库（如 cje_penner）在 screen 内完成 cluster 判定，按 cluster 处理。
    return "cluster" if kind in {"cluster", "composite"} else "gene"


def _safe_pct(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _cluster_result(document: dict[str, Any]) -> dict[str, Any]:
    files = document.get("files")
    entry: dict[str, Any] = (
        files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    )
    raw_best = entry.get("best")
    best: dict[str, Any] = raw_best if isinstance(raw_best, dict) else {}
    raw_phenotypes = entry.get("phenotypes")
    phenotypes: dict[str, dict[str, Any]] = {}
    if isinstance(raw_phenotypes, dict):
        for name, call in raw_phenotypes.items():
            if isinstance(call, dict):
                detail: dict[str, Any] = {
                    "phenotype": str(call.get("phenotype") or ""),
                    "confidence": str(call.get("confidence") or ""),
                }
                # v1.10.28：保留位点证据（如 VPA 的 OL10/KL4），供报告给出
                # 物种特异的抗原式（旧实现只有 O/H1/H2，副溶血显示为空 H）。
                if call.get("winner_locus"):
                    detail["winner_locus"] = str(call.get("winner_locus"))
                if call.get("winner_coverage_pct") is not None:
                    detail["winner_coverage_pct"] = _safe_pct(call.get("winner_coverage_pct"))
                if call.get("winner_identity_pct") is not None:
                    detail["winner_identity_pct"] = _safe_pct(call.get("winner_identity_pct"))
                if isinstance(call.get("notes"), list):
                    detail["notes"] = [str(note) for note in call["notes"]]
                phenotypes[str(name)] = detail
    phenotype = str(best.get("phenotype") or "")
    if not phenotype and phenotypes:
        serotype = phenotypes.get("serotype", {}).get("phenotype", "")
        if serotype:
            phenotype = serotype
        else:
            parts = [
                phenotypes.get(key, {}).get("phenotype", "")
                for key in ("o_group", "k_group")
            ]
            phenotype = ":".join(part for part in parts if part)
    loci = entry.get("loci")
    # 保留 gspec 给出的**全部**位点：PAI 等集合型库一个基因组可携带多个位点，
    # 只留 best 会把其余命中丢掉（v1.10.28，用户报告 VPaI 只剩一个）。
    loci_rows: list[dict[str, Any]] = []
    for item in loci if isinstance(loci, list) else []:
        if not isinstance(item, dict):
            continue
        genes = item.get("genes")
        calls = [g for g in genes if isinstance(g, dict)] if isinstance(genes, list) else []
        present = sum(1 for g in calls if g.get("verdict") == "present")
        partial = sum(1 for g in calls if g.get("verdict") == "partial")
        loci_rows.append(
            {
                "locus": str(item.get("locus") or ""),
                "label": str(item.get("label") or ""),
                "type": str(item.get("type") or ""),
                "coverage_pct": _safe_pct(item.get("coverage_pct")),
                "identity_pct": _safe_pct(item.get("identity_pct")),
                "genes_present": present,
                "genes_partial": partial,
                "genes_absent": max(0, len(calls) - present - partial),
            }
        )
    return {
        "kind": "cluster",
        "status": "ran",
        "best_locus": str(best.get("locus") or ""),
        "type": str(best.get("type") or ""),
        "phenotype": phenotype,
        "phenotypes": phenotypes,
        "loci_count": len(loci_rows) if isinstance(loci, list) else 0,
        "loci": loci_rows,
        "raw_schema": str(document.get("schema") or ""),
    }


def _run_error(exc: BaseException, timeout: int) -> str:
    """Render a subprocess timeout/OSError into a bounded diagnostic string."""
    if isinstance(exc, subprocess.TimeoutExpired):
        captured = exc.stderr or exc.stdout or ""
        if isinstance(captured, bytes):
            captured = captured.decode("utf-8", errors="replace")
        message = f"timeout after {timeout}s"
        tail = str(captured).strip()[-500:]
        return f"{message}: {tail}" if tail else message
    return f"{type(exc).__name__}: {exc}"[-500:]


def _timeout_error(proc: subprocess.CompletedProcess[str], timeout: int) -> str:
    captured = proc.stderr or proc.stdout or ""
    tail = str(captured).strip()[-500:]
    message = f"timeout after {timeout}s"
    return f"{message}: {tail}" if tail else message


def _run_cmd(
    cmd: list[str],
    *,
    timeout: int,
) -> tuple[subprocess.CompletedProcess[str], bool]:
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc, False
    return run_process_group(cmd, timeout=timeout)


def _screen_and_type(
    gspec: str,
    contigs: Path,
    db: str,
    workdir: Path,
    timeout: int,
    *,
    kind: str = "gene",
    threads: int = 1,
    datadir: str = "",
) -> dict[str, Any]:
    db_err = _validate_db_name(db)
    if db_err is not None:
        return {
            "kind": kind,
            "status": "failed",
            "stage": "screen",
            "error": db_err,
            "returncode": None,
        }
    workdir_resolved = workdir.resolve()
    screen_json = workdir_resolved / f"{db}_screen.json"
    if screen_json.is_symlink() or screen_json.resolve().parent != workdir_resolved:
        return {
            "kind": kind,
            "status": "failed",
            "stage": "screen",
            "error": f"unsafe screen output path outside workdir for database {db!r}",
            "returncode": None,
        }

    common = [gspec, "screen", str(contigs), "--db", db, "-t", str(threads)]
    if datadir:
        common += ["--datadir", datadir]

    if kind == "cluster":
        with contextlib.suppress(OSError):
            screen_json.unlink(missing_ok=True)
        try:
            sp, timed_out = _run_cmd(
                [*common, "--format", "json", "-o", str(screen_json)],
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            with contextlib.suppress(OSError):
                screen_json.unlink(missing_ok=True)
            return {"kind": "cluster", "status": "failed", "stage": "screen",
                    "error": _run_error(exc, timeout), "returncode": None}
        if timed_out:
            with contextlib.suppress(OSError):
                screen_json.unlink(missing_ok=True)
            return {"kind": "cluster", "status": "failed", "stage": "screen",
                    "error": _timeout_error(sp, timeout), "returncode": None}
        screen_err = _gspec_error(sp.stdout) or _gspec_error(sp.stderr)
        if sp.returncode != 0 or screen_err is not None or not screen_json.is_file():
            with contextlib.suppress(OSError):
                screen_json.unlink(missing_ok=True)
            code, message = screen_err or ("", "")
            if code == "DATABASE_NOT_FOUND":
                return {"kind": "cluster", "status": "unavailable",
                        "error": message or f"database {db} not installed",
                        "returncode": sp.returncode}
            detail = (message or sp.stderr or sp.stdout or "").strip()
            if not detail:
                detail = f"gspec screen exited with {sp.returncode}"
            return {"kind": "cluster", "status": "failed", "stage": "screen",
                    "error": detail[-500:], "returncode": sp.returncode}
        try:
            document = json.loads(screen_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"kind": "cluster", "status": "failed", "stage": "screen",
                    "error": f"invalid cluster JSON: {exc}",
                    "returncode": sp.returncode}
        if not isinstance(document, dict):
            return {"kind": "cluster", "status": "failed", "stage": "screen",
                    "error": "cluster JSON is not an object",
                    "returncode": sp.returncode}
        return _cluster_result(document)

    # v1.10.21：gene 库 screen 以 JSON 为结果产物（gspec.report/1，含工具
    # 版本/参数 provenance，供智能体与读取层消费）；`gspec typing` 只吃表格
    # （FILE/%IDENTITY/%COVERAGE），故从 JSON 派生 TSV 到临时文件喂给它，
    # 用完即删——结果目录不再残留机器难读的 TSV 中间产物。
    with contextlib.suppress(OSError):
        screen_json.unlink(missing_ok=True)
    try:
        sp, timed_out = _run_cmd(
            [*common, "--format", "json", "-o", str(screen_json)],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        with contextlib.suppress(OSError):
            screen_json.unlink(missing_ok=True)
        return {"kind": "gene", "status": "failed", "stage": "screen",
                "error": _run_error(exc, timeout), "returncode": None}
    if timed_out:
        with contextlib.suppress(OSError):
            screen_json.unlink(missing_ok=True)
        return {"kind": "gene", "status": "failed", "stage": "screen",
                "error": _timeout_error(sp, timeout), "returncode": None}
    screen_err = _gspec_error(sp.stdout) or _gspec_error(sp.stderr)
    if sp.returncode != 0 or screen_err is not None or not screen_json.is_file():
        with contextlib.suppress(OSError):
            screen_json.unlink(missing_ok=True)
        code, message = screen_err or ("", "")
        if code == "DATABASE_NOT_FOUND":
            return {"kind": "gene", "status": "unavailable",
                    "error": message or f"database {db} not installed",
                    "returncode": sp.returncode}
        detail = (message or sp.stderr or sp.stdout or "").strip()
        if not detail:
            detail = f"gspec screen exited with {sp.returncode}"
        return {"kind": "gene", "status": "failed", "stage": "screen",
                "error": detail[-500:], "returncode": sp.returncode}
    try:
        screen_doc = json.loads(screen_json.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        screen_doc = None
    if isinstance(screen_doc, dict):
        schema_tag = str(screen_doc.get("schema") or "").lower()
        files_raw = screen_doc.get("files")
        first_entry = (
            files_raw[0]
            if isinstance(files_raw, list) and files_raw and isinstance(files_raw[0], dict)
            else {}
        )
        has_cluster_keys = (
            (("best" in screen_doc or "loci" in screen_doc) and "hits" not in screen_doc)
            or (("best" in first_entry or "loci" in first_entry) and "hits" not in first_entry)
        )
        is_cluster_doc = (
            "cluster" in schema_tag
            or "composite" in schema_tag
            or has_cluster_keys
        )
        if is_cluster_doc:
            return _cluster_result(screen_doc)
    screen = _derive_typing_tsv(screen_json)
    if screen is None:
        return {"kind": "gene", "status": "failed", "stage": "screen",
                "error": f"cannot derive typing table from {screen_json.name}"}
    typing_cmd = [gspec, "typing", str(screen), "--format", "json"]
    if datadir:
        typing_cmd += ["--datadir", datadir]
    try:
        try:
            tp, tp_timed_out = _run_cmd(typing_cmd, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"kind": "gene", "status": "failed", "stage": "typing",
                    "error": _run_error(exc, timeout), "returncode": None}
        if tp_timed_out:
            return {"kind": "gene", "status": "failed", "stage": "typing",
                    "error": _timeout_error(tp, timeout), "returncode": None}
        payload: dict[str, Any] = {}
        if tp.stdout.strip():
            try:
                raw = json.loads(tp.stdout)
            except ValueError:
                raw = None
            if isinstance(raw, dict):
                payload = raw
        # gspec 0.5.4 的 `typing` 在无 scheme 时把 error JSON 放到 stderr（stdout 为空、
        # 退出码非 0）——必须先识别错误码再判失败，否则 TYPING_NO_SCHEME 会被误记成 failed。
        if payload.get("schema") == "gspec.error/1":
            err: tuple[str, str] | None = (
                str(payload.get("code", "")),
                str(payload.get("message", "")),
            )
        else:
            err = _gspec_error(tp.stderr)
        if err is not None:
            code, message = err
            if code in _NO_SCHEME_CODES:
                status = "no_scheme"
            elif code in _NO_DATA_CODES:
                status = "no_hits"
            elif code == "DATABASE_NOT_FOUND":
                status = "unavailable"
            else:
                status = "failed"
            out: dict[str, Any] = {
                "kind": "gene",
                "status": status,
                "error": message or code,
                "returncode": tp.returncode,
            }
            if status == "failed":
                out["stage"] = "typing"
            if status == "no_scheme":
                # 库可筛查（screen 已成功）、仅无表型 scheme —— 基因命中仍然有效
                # （如 vpa_vf 的 tdh/trh/tlh 存在性判定只依赖 screen）。
                out["genes"] = _screen_tsv_genes(screen_json)
            elif status == "no_hits":
                out["genes"] = []
            return out
        if tp.returncode != 0:
            return {"kind": "gene", "status": "failed", "stage": "typing",
                    "error": (tp.stderr or "").strip()[-500:] or
                    f"gspec typing exited with {tp.returncode}",
                    "returncode": tp.returncode}
        if not payload:
            return {"kind": "gene", "status": "failed", "stage": "typing",
                    "error": "non-JSON output", "returncode": tp.returncode}
        schemes = _phenotypes(payload)
        if not schemes:
            return {"kind": "gene", "status": "failed", "stage": "typing",
                    "error": "no phenotypes in typing result",
                    "returncode": tp.returncode}
        return {
            "kind": "gene",
            "status": "ran",
            "schemes": schemes,
            "confidence": _first_confidence(payload),
            "genes": _first_genes(payload),
            "raw": payload,
        }
    finally:
        screen.unlink(missing_ok=True)  # 派生表格用完即删（结果目录只留 JSON）


def _write_json_atomic(out: Path, data: dict[str, Any]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out.name}.", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp_name, out)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def run(
    contigs: Path,
    out: Path,
    workdir: Path,
    *,
    databases: list[str],
    timeout: int,
    species_json: Path | None = None,
    sample: str = "",
    selection_path: Path | None = None,
    threads: int = 1,
    datadir: str = "",
    declared_species: str = "",
) -> int:
    dbs, species_block, routed = _effective_databases(
        species_json, selection_path, sample, declared_species
    )
    if not routed:
        dbs = list(databases)
    dbs = [d for d in dbs if d and d not in _HANDLED_ELSEWHERE]

    gspec = shutil.which("gspec")
    payload: dict[str, Any] = {}
    if species_block:
        payload["species"] = species_block

    if not dbs:
        _write_json_atomic(out, {**payload, "status": "empty", "databases": {}})
        return 0
    if gspec is None:
        _write_json_atomic(
            out,
            {
                **payload,
                "status": "skipped",
                "reason": "gspec not found in PATH",
                "databases": {d: {"status": "skipped"} for d in dbs},
            },
        )
        return 0

    workdir.mkdir(parents=True, exist_ok=True)
    catalog = _catalog(datadir) if (routed or species_json is not None or datadir) else {}
    results = {
        db: _screen_and_type(
            gspec,
            contigs,
            db,
            workdir,
            timeout,
            kind=_db_kind(catalog, db),
            threads=threads,
            datadir=datadir,
        )
        for db in dbs
    }
    statuses = {str(r.get("status") or "") for r in results.values()}
    if "failed" in statuses:
        status = "failed"
    elif "ran" in statuses:
        status = "ran"
    elif statuses == {"no_hits"} or (
        "no_hits" in statuses and not (statuses - {"no_hits", "no_scheme"})
    ):
        status = "no_hits"
    elif statuses == {"no_scheme"}:
        status = "no_scheme"
    elif "unavailable" in statuses and not (
        statuses - {"unavailable", "no_scheme", "no_hits"}
    ):
        status = "unavailable"
    else:
        status = "empty"
    _write_json_atomic(out, {**payload, "status": status, "databases": results})
    return 1 if status == "failed" else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="gspec typing orchestration (registry-driven)")
    ap.add_argument("--contigs", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--databases", default="", help="逗号分隔的 gspec 库名（旧路径）")
    ap.add_argument("--species", default="", help="gside species_id.json（工作流路径）")
    ap.add_argument("--sample", default="", help="样本 ID（单样本覆盖）")
    ap.add_argument("--selection", default="", help="tool_selection.yaml 路径")
    ap.add_argument("--declared-species", default="", help="samples.tsv 声明的物种（与 DAG 路由一致）")
    ap.add_argument("--datadir", default="", help="gspec datadir")
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    return run(
        Path(args.contigs),
        Path(args.out),
        Path(args.workdir),
        databases=[d.strip() for d in args.databases.split(",") if d.strip()],
        timeout=args.timeout,
        species_json=Path(args.species) if args.species else None,
        sample=args.sample,
        selection_path=Path(args.selection) if args.selection else None,
        threads=args.threads,
        datadir=args.datadir,
        declared_species=args.declared_species,
    )


if __name__ == "__main__":
    sys.exit(main())
