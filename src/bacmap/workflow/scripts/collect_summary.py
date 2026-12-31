"""Snakemake script: collect all analysis results into a summary JSON."""
import contextlib
import json
import os
import re
import tempfile
from pathlib import Path

from bacmap.core.utils import parse_mlst

sample = snakemake.wildcards.sample
summary = {"sample": sample, "steps": {}}

# “无结果”占位符：报告按物种决定是否展示抗原式，这些值一律视为缺失。
_NA_VALUES = {"", "N/A", "n/a", "-", "None", "none"}


def _meaningful(value):
    return str(value or "").strip() not in _NA_VALUES


def _phase(value):
    """H 相：``-`` 是合法的单相标记，只有空/N/A 视为缺失。"""
    text = str(value or "").strip()
    return "" if text in {"", "N/A", "n/a", "None", "none"} else text


def _locus_id(value):
    """位点名 → 抗原位点 ID：``OL10V1`` → ``OL10``；``KL4`` 保持 ``KL4``。"""
    text = str(value or "").strip()
    return re.sub(r"V\d+$", "", text) if text else ""



def opt_input(name):
    """可选步骤产物：该物种不适用时，report 的依赖里根本没有这个输入。"""
    try:
        return getattr(snakemake.input, name)
    except AttributeError:
        return None

def read_file(path, default="N/A"):
    if not path:
        return default
    p = Path(path)
    try:
        if p.is_file() and p.stat().st_size > 0:
            return p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default
    return default

def read_json(path, default=None):
    if not path:
        return default
    p = Path(path)
    try:
        if p.is_file() and p.stat().st_size > 0:
            return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return default
    return default


def _row_diagnostics(payload):
    """First data row's failure fields preserved into summary consumers."""
    if not isinstance(payload, dict):
        return {}
    rows = payload.get("data")
    row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
    out = {}
    for key in ("status", "stage", "error", "returncode"):
        if row.get(key) not in (None, ""):
            out[key] = row.get(key)
    return out

def parse_tsv(path, default=None):
    if not path:
        return default
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        return default
    lines = [ln for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln]
    if len(lines) < 2:
        return default
    headers = lines[0].split("\t")
    rows = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) < len(headers):
            fields.extend([""] * (len(headers) - len(fields)))
        rows.append(dict(zip(headers, fields, strict=False)))
    return rows

def parse_gspec_screen_status(path):
    """v1.10.19：gspec screen JSON 报告 → (hits, status_dict)。

    0 字节、JSON 损坏或 gspec.error/1 错误包不再静默当成 0 命中，而是把失败状态
    写入 panel_status 以便下游审计与报告识别。
    """
    from bacmap.core.utils import parse_gspec_report

    if not path:
        return [], {"status": "missing"}
    p = Path(path)
    if not p.is_file():
        return [], {"status": "failed", "error": "panel output file missing"}
    if p.stat().st_size == 0:
        return [], {"status": "failed", "error": "panel output file is empty (0 bytes)"}
    try:
        raw_text = p.read_text(encoding="utf-8", errors="replace")
        loaded = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        return [], {"status": "failed", "error": f"malformed panel JSON: {exc}"}
    if isinstance(loaded, dict) and str(loaded.get("schema") or "").startswith("gspec.error"):
        err_msg = str(loaded.get("message") or loaded.get("error") or loaded.get("code") or "gspec error")
        return [], {"status": "failed", "error": err_msg[:300]}
    try:
        hits = parse_gspec_report(raw_text)
    except Exception as exc:
        return [], {"status": "failed", "error": f"panel parse error: {exc}"}
    return hits, {"status": "ok", "count": len(hits)}


def parse_gspec_screen(path):
    hits, _status = parse_gspec_screen_status(path)
    return hits

qc_path = getattr(snakemake.input, "qc_json", None)
qc = read_json(qc_path, {}) if qc_path else {}  # assembly 直入样本无 fastp 产物
if not isinstance(qc, dict):
    qc = {}
_qc_summary = qc.get("summary")
_qc_before = _qc_summary.get("before_filtering", {}) if isinstance(_qc_summary, dict) else {}
summary["steps"]["qc"] = {
    "after_filtering": qc.get("filtering_result", {}) if isinstance(qc.get("filtering_result"), dict) else {},
    "before_filtering": _qc_before if isinstance(_qc_before, dict) else {},
}

asm_text = read_file(snakemake.input.assembly_stats, "")
summary["steps"]["assembly"] = asm_text

quast_text = read_file(snakemake.input.quast, "")
if quast_text:
    summary["steps"]["assembly_quast"] = quast_text

# v1.10.28：逐 contig 长度/GC（seqkit）→ Nx 曲线、长度与 GC 分布。
_contig_stats_path = opt_input("contig_stats")
if _contig_stats_path:
    from bacmap.core.analysis.assembly_qc import from_seqkit_tsv

    contig_metrics = from_seqkit_tsv(_contig_stats_path)
    if contig_metrics:
        summary["steps"]["assembly_contig_stats"] = contig_metrics

species_id = read_json(snakemake.input.species_id, {})
if not isinstance(species_id, dict):
    species_id = {}
summary["steps"]["species"] = species_id

# 可选组装质量/分类验证（gside validate: CheckM2 + GTDB-Tk）。只有显式
# taxonomy_validation 时 report_summary 才依赖并传入该文件；prelim 不含它。
_validation_path = opt_input("taxonomy_validation")
if _validation_path:
    _validation = read_json(_validation_path, {})
    if isinstance(_validation, dict):
        summary["steps"]["taxonomy_validation"] = _validation

_checkm2_path = opt_input("checkm2")
_checkm2_payload = None
if _checkm2_path:
    _checkm2 = read_json(_checkm2_path, {})
    if isinstance(_checkm2, dict):
        summary["steps"]["checkm2"] = _checkm2
        _checkm2_payload = _checkm2

# 三档红/黄/绿 CheckM2 基因组质控结论（优先取含完整度/污染度指标的源；
# checkm2 仅 skipped_tool/failed 时回退 taxonomy_validation，避免掩盖红灯）
_tax_val_payload = summary["steps"].get("taxonomy_validation")
_qc_source = _checkm2_payload
_qc_default_source = "checkm2_qc"
if isinstance(_tax_val_payload, dict) and _tax_val_payload:
    from bacmap.core.analysis.snv_gate import extract_checkm2_metrics as _extract_cm2

    if _checkm2_payload is None or (
        _extract_cm2(_checkm2_payload) is None
        and _extract_cm2(_tax_val_payload) is not None
    ):
        _qc_source = _tax_val_payload
        _qc_default_source = "taxonomy_validation"
if isinstance(_qc_source, dict) and _qc_source:
    from bacmap.core.analysis.genome_qc import GenomeQcConfig, evaluate_genome_qc

    _gqc_cfg = GenomeQcConfig.from_workflow_config(getattr(snakemake, "config", None))
    _gqc_verdict = evaluate_genome_qc(
        _qc_source, _gqc_cfg, default_source=_qc_default_source
    )
    _gqc_dict = _gqc_verdict.model_dump(mode="json")
    summary["genome_qc"] = _gqc_dict
    summary["steps"]["genome_qc"] = _gqc_dict
    if _gqc_verdict.blocks_downstream:
        summary["qc_blocked"] = True

_snv_path = opt_input("snv")
if _snv_path:
    _snv = read_json(_snv_path, {})
    if isinstance(_snv, dict):
        summary["steps"]["snv"] = _snv

_mlst_path = opt_input("mlst")
mlst_text = read_file(_mlst_path, "") if _mlst_path else "N/A"
# v1.10.26：MLST 结果统一为 JSON（gmlst --format json）；旧运行目录的 TSV
# 文本仍由 parse_mlst 兼容。summary 内嵌归一结构供视图/报告/校验直接消费。
summary["steps"]["mlst"] = parse_mlst(mlst_text) if mlst_text != "N/A" else {
    "st": "N/A",
    "scheme": "",
    "alleles": {},
}
if _mlst_path and mlst_text.startswith("{"):
    for _key, _value in _row_diagnostics(read_json(_mlst_path, {})).items():
        summary["steps"]["mlst"].setdefault(_key, _value)

tgmlst_path = opt_input("tgmlst")
if tgmlst_path:
    tgmlst_text = read_file(tgmlst_path, "")
    if tgmlst_text and tgmlst_text != "N/A":
        # v1.10.26：tgMLST 与 MLST 同为 gmlst-typing-v1 JSON。
        summary["steps"]["gmlst_tgmlst"] = parse_mlst(tgmlst_text)
        for _key, _value in _row_diagnostics(read_json(tgmlst_path, {})).items():
            summary["steps"]["gmlst_tgmlst"].setdefault(_key, _value)

# Per-sample cgMLST typing profile (default target closure since v1.10.x audit).
_cgmlst_path = opt_input("cgmlst")
if _cgmlst_path:
    from bacmap.core.utils import parse_cgmlst_profiles as _parse_cgmlst_profiles

    _cgmlst_raw = read_json(_cgmlst_path, None)
    if isinstance(_cgmlst_raw, dict):
        _cgmlst_profiles = _parse_cgmlst_profiles(_cgmlst_raw)
    else:
        _cgmlst_text = read_file(_cgmlst_path, "")
        _cgmlst_profiles = _parse_cgmlst_profiles(_cgmlst_text) if _cgmlst_text else []
        _cgmlst_raw = {}
    _cgmlst_step = {"status": "NO_SCHEME"}
    if _cgmlst_profiles:
        _profile = _cgmlst_profiles[0]
        _cgmlst_step = {
            "sample_id": _profile.sample_id,
            "scheme": _profile.scheme,
            "st": _profile.st_raw,
            "alleles": {
                locus: (allele if isinstance(allele, int) else str(allele))
                for locus, allele in _profile.alleles.items()
                if isinstance(allele, int)
            },
            "n_called": _profile.n_called,
            "n_total": _profile.n_total,
        }
    for _key, _value in _row_diagnostics(_cgmlst_raw).items():
        _cgmlst_step[_key] = _value
    summary["steps"]["cgmlst"] = _cgmlst_step

# SISTR 已移除；仅历史 workflow 配置可能仍传入 sistr 文件，保留读取兼容。
sistr_path = opt_input("sistr")
sistr = read_json(sistr_path, []) if sistr_path else []
if isinstance(sistr, list) and sistr:
    sistr = sistr[0]
if not isinstance(sistr, dict):
    sistr = {}
summary["steps"]["serotype"] = {
    "sistr": sistr.get("serovar", "N/A"),
    "serogroup": sistr.get("serogroup", "N/A"),
    "o_antigen": sistr.get("o_antigen", "N/A"),
    "h1": sistr.get("h1", "N/A"),
    "h2": sistr.get("h2", "N/A"),
}
# 沙门菌抗原式 O:H1:H2（O 必须有；H 相 ``-`` 是合法的单相标记）。
_st = summary["steps"]["serotype"]
_h1 = _phase(_st["h1"])
_h2 = _phase(_st["h2"])
if _meaningful(_st["o_antigen"]) and (_h1 or _h2):
    _st["antigen_formula"] = f"{_st['o_antigen']}:{_h1 or '-'}:{_h2 or '-'}"
    _st["antigen_kind"] = "O:H1:H2"
# gspec 分型（registry 驱动；lmo_sero 等带 typing scheme 的库给出表型）
from bacmap.core.analysis.gspec_typing import (  # noqa: E402
    ecoh_serotype_summary as _ecoh_serotype_summary,
)
from bacmap.core.analysis.gspec_typing import (  # noqa: E402
    shigella_serotype_summary as _shigella_serotype_summary,
)
from bacmap.core.analysis.gspec_typing import (  # noqa: E402
    summarize as summarize_gspec_typing,
)
from bacmap.core.analysis.gspec_typing import (  # noqa: E402
    virulence_marks as _virulence_marks,
)

_gspec_path = opt_input("gspec_typing")
gspec_raw = read_json(_gspec_path, {}) if _gspec_path else {}
gspec_tp = summarize_gspec_typing(gspec_raw)
if isinstance(gspec_raw, dict) and isinstance(gspec_raw.get("databases"), dict):
    for _db, _entry in gspec_tp["databases"].items():
        _raw_db = gspec_raw["databases"].get(_db)
        if isinstance(_raw_db, dict):
            for _key in ("stage", "returncode", "reason"):
                if _raw_db.get(_key) not in (None, ""):
                    _entry.setdefault(_key, _raw_db[_key])
summary["steps"]["gspec_typing"] = {
    "status": gspec_tp["status"],
    "databases": gspec_tp["databases"],
}
if isinstance(gspec_raw, dict):
    for _key in ("stage", "error", "returncode", "reason"):
        if gspec_raw.get(_key) not in (None, ""):
            summary["steps"]["gspec_typing"][_key] = gspec_raw[_key]
# 血清群（如 L. monocytogenes Doumith serogroup）并入 serotype 段，注明来源 scheme
if gspec_tp["serogroup"]:
    summary["steps"]["serotype"]["serogroup"] = gspec_tp["serogroup"]
    summary["steps"]["serotype"]["serogroup_scheme"] = gspec_tp["serogroup_scheme"]

# v1.10.72：通用面板（毒力/耐药/质粒）由管理员默认值 + 用户本次选择决定；
# 每个库的产物是 gspec/panels/<db>.json。旧运行目录的固定三库路径仍可读取。
from bacmap.core.analysis.database_panels import (  # noqa: E402
    AMR_PANEL_DATABASES,
    PANEL_DATABASES,
    PLASMID_PANEL_DATABASES,
    VIRULENCE_PANEL_DATABASES,
)

_LEGACY_PANEL_INPUTS = {
    "vfdb": "vfdb",
    "card": "card",
    "plasmidfinder": "plasmidfinder",
}


def _panel_input(database):
    path = opt_input(f"panel_{database}")
    legacy_name = _LEGACY_PANEL_INPUTS.get(database)
    if path is None and legacy_name:
        path = opt_input(legacy_name)
    return path


_panel_hits = {}
_panel_status = {}
for _database in PANEL_DATABASES:
    _path = _panel_input(_database)
    if _path:
        _hits, _st = parse_gspec_screen_status(_path)
        _panel_hits[_database] = _hits
        _panel_status[_database] = _st

summary["steps"]["panels"] = {
    "databases": {
        database: {
            "count": len(rows),
            "hits": rows,
            "status": _panel_status.get(database, {}).get("status", "ok"),
            **(
                {"error": _panel_status[database]["error"]}
                if _panel_status.get(database, {}).get("error")
                else {}
            ),
        }
        for database, rows in _panel_hits.items()
    },
    "panel_status": _panel_status,
}
_amrfinder_path = opt_input("amrfinderplus")
summary["steps"]["amr"] = {
    # 兼容旧键名：card/vfdb 仍是 CARD 与 VFDB 的命中行。
    "abricate_vfdb": _panel_hits.get("vfdb", []),
    "abricate_card": _panel_hits.get("card", []),
    "victors": _panel_hits.get("victors", []),
    "amrfinderplus": parse_tsv(_amrfinder_path, []) if _amrfinder_path else [],
    "panel_status": _panel_status,
    "databases": {
        database: _panel_hits[database]
        for database in AMR_PANEL_DATABASES
        if database in _panel_hits
    },
}
summary["steps"]["virulence"] = {
    "databases": {
        database: _panel_hits[database]
        for database in VIRULENCE_PANEL_DATABASES
        if database in _panel_hits
    },
}
summary["steps"]["plasmid"] = {
    "plasmidfinder": _panel_hits.get("plasmidfinder", []),
    "databases": {
        database: _panel_hits[database]
        for database in PLASMID_PANEL_DATABASES
        if database in _panel_hits
    },
}

dec_serotype = _ecoh_serotype_summary(gspec_tp["databases"].get("ecoh")) or {}
_shigella_gspec = _shigella_serotype_summary(gspec_tp["databases"].get("shi_sero"))
pathotype_path = opt_input("pathotype")
_dec_applicable = (
    pathotype_path is not None
    or dec_serotype != {}
    or _shigella_gspec is not None
)

if _dec_applicable:
    # ecoh O/H 能力状态/表型已由 gspec typing.json 归一（dec_serotype）。
    # DEC 致病型：gspec `eco_dec` 的 typing 结果（v1.4.18，判定外部化）
    from bacmap.core.analysis.dec_pathotype import (
        summarize as summarize_dec_pathotype,
    )

    pathotype_raw = read_json(pathotype_path, {}) if pathotype_path else {}
    dec_pt = summarize_dec_pathotype(pathotype_raw)
    # gside 标记名小写（"ipah"）；大小写不敏感匹配，且容忍 marker 非 dict/非 list 形态。
    _markers = species_id.get("detected_markers", [])
    _marker_genes = {
        (str(m.get("gene", "")) if isinstance(m, dict) else str(m)).lower()
        for m in (_markers if isinstance(_markers, list) else [])
    }
    ipah = "ipaH_positive" if "ipah" in _marker_genes else "ipaH_negative"
    summary["steps"]["dec"] = {
        "ecoh_serotype": dec_serotype.get("serotype", "N/A"),
        "o_type": dec_serotype.get("o_type", "-"),
        "h_type": dec_serotype.get("h_type", "-"),
        "interpretation": dec_serotype.get("interpretation", ""),
        "pathotype": dec_pt["pathotype"],
        "pathotype_scheme": dec_pt["pathotype_scheme"],
        "pathotype_confidence": dec_pt["pathotype_confidence"],
        "pathotype_genes": dec_pt["pathotype_genes"],
        "pathotype_runner_up": dec_pt["pathotype_runner_up"],
        "pathotype_schemes": dec_pt["pathotype_schemes"],
        "ipaH": ipah,
    }
    if pathotype_path is None:
        summary["steps"]["dec"]["pathotype"] = "N/A"
        summary["steps"]["dec"]["pathotype_status"] = "not_applicable"
    else:
        _pt_status = (
            str(pathotype_raw.get("status") or "")
            if isinstance(pathotype_raw, dict)
            else ""
        )
        summary["steps"]["dec"]["pathotype_status"] = _pt_status or "unknown"
        if isinstance(pathotype_raw, dict):
            for _key in ("stage", "error", "returncode", "db"):
                if pathotype_raw.get(_key) not in (None, ""):
                    summary["steps"]["dec"][f"pathotype_{_key}"] = pathotype_raw[_key]

    # 志贺菌血清型：gspec shi_sero（marker-set 库）判定。
    shigella_serotype = _shigella_gspec or {}
    if not isinstance(shigella_serotype, dict):
        shigella_serotype = {}
    _shi_status = str(shigella_serotype.get("status", "N/A"))
    _shi_genes = shigella_serotype.get("genes")
    summary["steps"]["dec"]["shigella_serotype"] = shigella_serotype.get(
        "serotype", "N/A"
    )
    summary["steps"]["dec"]["shigella_species"] = shigella_serotype.get(
        "species", "N/A"
    )
    summary["steps"]["dec"]["shigella_status"] = _shi_status
    if _shigella_gspec is not None:
        summary["steps"]["dec"]["shigella_method"] = shigella_serotype.get(
            "method", "gspec shi_sero"
        )
        if isinstance(_shi_genes, list):
            summary["steps"]["dec"]["shigella_ipab"] = (
                "ipaB" if "ipaB" in _shi_genes else ""
            )

    ecoh_serotype_val = dec_serotype.get("serotype", "-:-")
    shigella_serotype_val = str(shigella_serotype.get("serotype") or "Undetermined")
    shigella_ran = _shi_status == "ran"
    _shigella_fallback = {"N/A", "Undetermined", "Not Shigella/EIEC"}

    if shigella_ran and shigella_serotype_val not in _shigella_fallback:
        primary_serotype = shigella_serotype_val
        serotype_method = str(
            shigella_serotype.get("method") or "gspec shi_sero"
        )
    elif _meaningful(ecoh_serotype_val) and ecoh_serotype_val != "-:-":
        primary_serotype = ecoh_serotype_val
        serotype_method = "ecoh_serotyper (DEC/EIEC)"
    else:
        primary_serotype = "N/A"
        serotype_method = "N/A"

    summary["steps"]["dec"]["primary_serotype"] = primary_serotype
    summary["steps"]["dec"]["serotype_method"] = serotype_method
    # E. coli 抗原式是 O:H（无 H1/H2 分相），与沙门菌格式不同。
    _o_type = str(dec_serotype.get("o_type") or "")
    _h_type = str(dec_serotype.get("h_type") or "")
    if _meaningful(_o_type) and _meaningful(_h_type):
        summary["steps"]["serotype"]["antigen_formula"] = f"{_o_type}:{_h_type}"
        summary["steps"]["serotype"]["antigen_kind"] = "O:H"
    # 统一入口：前端/报告优先读 steps.serotype.value；沙门菌仍保留 sistr 字段。
    summary["steps"]["serotype"]["value"] = primary_serotype
    summary["steps"]["serotype"]["method"] = serotype_method
else:
    # 非 DEC/志贺菌物种：整段不适用（不跑 gspec eco_dec / ecoh / shi_sero）
    summary["steps"]["dec"] = {
        "status": "not_applicable",
        "reason": "DEC 致病型 / 志贺菌血清型仅适用于大肠埃希菌与志贺菌",
    }

# v1.10.24：沙门菌血清型经 gspec sen_sero（serotype/2 schema）。
# _salmonella_gspec 来自 gspec typing 的 databases.sen_sero.schemes。
_salmonella_gspec_entry = gspec_tp["databases"].get("sen_sero")
if isinstance(_salmonella_gspec_entry, dict) and _salmonella_gspec_entry.get("schemes"):
    _sal_schemes = _salmonella_gspec_entry["schemes"]
    _sal_serotype = str(_sal_schemes.get("serotype", "") or "").strip()
    if _sal_serotype:
        summary["steps"]["serotype"]["value"] = _sal_serotype
        summary["steps"]["serotype"]["method"] = "gspec sen_sero"
    else:
        summary["steps"]["serotype"]["value"] = "N/A"
        summary["steps"]["serotype"]["method"] = "gspec sen_sero"
        summary["steps"]["serotype"]["sistr_status"] = str(
            _salmonella_gspec_entry.get("status", "unknown")
        )
elif "value" not in summary["steps"]["serotype"]:
    # 旧 summary 可能只有 sistr 字段；新运行没有 SISTR 产物，方法保持 N/A。
    _legacy_serotype = str(summary["steps"]["serotype"].get("sistr", "N/A"))
    summary["steps"]["serotype"]["value"] = _legacy_serotype
    summary["steps"]["serotype"]["method"] = (
        "sistr" if _legacy_serotype not in ("", "N/A") else "N/A"
    )

# VPA O/K 血清型（gspec `vpa_ok` cluster 库是权威来源；未选库/无表型时如实
# unavailable，不再由占位规则产出文件）。段仅在该样本物种声明了 vpa_ok 或
# 为 VPA 时写出，与旧契约一致。
_vpa_ok = gspec_tp["databases"].get("vpa_ok")
if isinstance(_vpa_ok, dict) and _vpa_ok.get("status") == "ran":
    _phenotypes = _vpa_ok.get("phenotypes") if isinstance(_vpa_ok.get("phenotypes"), dict) else {}
    _o = _phenotypes.get("o_group", {}) if isinstance(_phenotypes.get("o_group"), dict) else {}
    _k = _phenotypes.get("k_group", {}) if isinstance(_phenotypes.get("k_group"), dict) else {}
    _serotype = str(_vpa_ok.get("phenotype") or "")
    if not _serotype:
        _serotype = ":".join(
            part for part in (str(_o.get("phenotype") or ""), str(_k.get("phenotype") or "")) if part
        )
    if _serotype:
        _o_id = _locus_id(_o.get("winner_locus"))
        _k_id = _locus_id(_k.get("winner_locus"))
        # 抗原式按物种：VPA 用 O/K 位点（OL10:KL4），而不是沙门菌的 O:H1:H2。
        _formula = f"{_o_id}:{_k_id}" if _o_id and _k_id else _serotype
        summary["steps"]["vpa_serotype"] = {
            "predicted_serotype": _serotype,
            "o_locus": str(_o.get("phenotype") or "None"),
            "k_locus": str(_k.get("phenotype") or "None"),
            "o_locus_id": _o_id or "None",
            "k_locus_id": _k_id or "None",
            "antigen_formula": _formula,
            "o_confidence": str(_o.get("confidence") or "Unknown"),
            "k_confidence": str(_k.get("confidence") or "Unknown"),
            "source": "gspec:vpa_ok",
        }
        # v1.10.26：统一入口——VPA 的 O:K 同时写入 steps.serotype。此前只写
        # vpa_serotype 段，而 Web/报告/校验/检索都读 steps.serotype.value，
        # 结果界面显示 N/A、报告缺血清型（数据其实在库里）。
        summary["steps"]["serotype"]["value"] = _serotype
        summary["steps"]["serotype"]["method"] = "gspec vpa_ok"
        summary["steps"]["serotype"]["o_antigen"] = str(_o.get("phenotype") or "")
        summary["steps"]["serotype"]["k_antigen"] = str(_k.get("phenotype") or "")
        summary["steps"]["serotype"]["antigen_formula"] = _formula
        summary["steps"]["serotype"]["antigen_kind"] = "O:K"
# VPA 毒力标记（tdh/trh/tlh）按基因名扫 gspec 各库（官方 vpa_vf 或用户
# 显式选择的库；v1.4.41 前的私有 vpara_virulence 库同样命中）；
# O/K 血清型的 unavailable 语义按样本物种（registry 解析）判定。
from bacmap.core.pathogen_registry import resolve_species as _resolve_species  # noqa: E402

_sp_verdict = species_id.get("verdict")
_sp_label = (
    species_id.get("species")
    or (_sp_verdict.get("species") if isinstance(_sp_verdict, dict) else _sp_verdict)
    or ""
)
_sample_code = _resolve_species(str(_sp_label))
_vpa_virulence = _virulence_marks(gspec_tp["databases"])
if _vpa_virulence is None and _sample_code == "VPA":
    # 过渡措施（v1.10.26）：gspec 目录当前没有 vpa_vf 库（新版 gspec 将提供，
    # 届时主路径直接命中，不再走此分支）。VFDB 筛查同样覆盖 tdh/tlh/trh
    # （实测 100% identity），库筛查无命中时以其回退，避免"有结果却不显示"。
    from bacmap.core.analysis.gspec_typing import (
        virulence_marks_from_genes as _marks_from_genes,
    )

    _vf_genes = [
        h.get("GENE", "")
        for h in (summary["steps"].get("amr", {}) or {}).get("abricate_vfdb", [])
        if isinstance(h, dict)
    ]
    _vpa_virulence = _marks_from_genes(_vf_genes, source="vfdb")
if _vpa_virulence is not None:
    summary["steps"]["vpa_virulence"] = _vpa_virulence
if "vpa_serotype" not in summary["steps"] and _sample_code == "VPA":
    summary["steps"]["vpa_serotype"] = {
        "status": "unavailable",
        "reason": "gspec 尚无副溶血性弧菌血清型数据库",
    }

# Cohort recombination (Gubbins) result when this run's group enabled it.
_recomb_path = opt_input("recombination")
if _recomb_path:
    _recomb_raw = read_json(_recomb_path, {})
    if isinstance(_recomb_raw, dict):
        _recomb_step = {}
        for _key in (
            "tool", "version", "status", "stage", "error", "returncode",
            "n_recombinations", "recombination_predictions", "final_tree", "reason",
        ):
            if _recomb_raw.get(_key) not in (None, ""):
                _recomb_step[_key] = _recomb_raw[_key]
        summary["steps"]["recombination"] = _recomb_step

# v1.10.23 流式首屏：仅 prelim 规则/输出（.prelim.json）标记 prelim=True；
# 声明式流程主动关闭注释（如 fast-surveillance/qc-assembly-only）的最终 summary 不可误标 prelim。
_annotation_path = getattr(snakemake.input, "annotation", "")
annotation = read_json(_annotation_path, {}) if _annotation_path else {}
_is_prelim_output = (
    str(getattr(snakemake.output, "summary", "")).endswith(".prelim.json")
    or getattr(snakemake, "rule", "") == "report_summary_prelim"
)
if _is_prelim_output and not annotation:
    summary["prelim"] = True
if isinstance(annotation, dict) and isinstance(annotation.get("summary"), dict) and annotation["summary"]:
    ann_summary = annotation["summary"]
    top_genes = []
    _features = annotation.get("features", [])
    for feat in (_features if isinstance(_features, list) else [])[:20]:
        ident = feat.get("identity") if isinstance(feat, dict) else None
        if (
            isinstance(feat, dict)
            and feat.get("gene")
            and not feat.get("hypothetical")
            and "hypothetical" not in str(feat.get("product", "")).lower()
            and (
                ident is None
                or (isinstance(ident, (int, float)) and ident >= 80)
            )
        ):
            top_genes.append({
                "gene": feat["gene"],
                "product": feat.get("product", ""),
                "identity": ident,
                "source": feat.get("source", ""),
            })
    summary["steps"]["annotation"] = {
        "status": annotation.get("status", "ok") if annotation else "pending",
        "total_CDS": ann_summary.get("total_CDS", 0),
        "annotated_CDS": ann_summary.get("annotated_CDS", 0),
        "annotation_rate": ann_summary.get("annotation_rate", 0),
        "bakta": ann_summary.get("bakta", {}),
        "eggnog": ann_summary.get("eggnog", {}),
        "top_genes": top_genes,
    }


_out_summary = Path(snakemake.output.summary)
_out_summary.parent.mkdir(parents=True, exist_ok=True)
_fd, _tmp_summary = tempfile.mkstemp(
    prefix=f".{_out_summary.name}.", dir=str(_out_summary.parent)
)
try:
    with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
        _fh.write(json.dumps(summary, ensure_ascii=False, indent=2))
    os.replace(_tmp_summary, _out_summary)
except BaseException:
    with contextlib.suppress(OSError):
        os.unlink(_tmp_summary)
    raise
