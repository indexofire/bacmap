from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # Type-only: avoids the circular import with analysis.deterministic_verifier
    # (which imports parse_mlst from this module at load time). The runtime
    # import lives inside parse_cgmlst_profile(s).
    from .analysis.cgmlst_types import CgmlstProfile


_GENE_NAME_FIELDS = (
    "GENE",
    "Gene symbol",
    "Element symbol",
    "gene",
    "gene_name",
)


def gene_rows_names(rows: Any) -> list[str]:
    """Extract gene symbols from abricate/gspec/AMRFinder row shapes."""
    if isinstance(rows, dict):
        for key in ("hits", "rows", "results", "genes"):
            nested = rows.get(key)
            if isinstance(nested, list):
                return gene_rows_names(nested)
        return []
    if not isinstance(rows, list):
        return []
    out: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in _GENE_NAME_FIELDS:
            value = row.get(key)
            if value in (None, "") or isinstance(value, (bool, dict, list)):
                continue
            text = str(value).strip()
            if text:
                out.append(text)
                break
    return out


def summary_amr_genes(amr: Any) -> list[str]:
    """All AMR panel gene names from ``steps.amr`` (legacy keys + v1.10.72 panels)."""
    if not isinstance(amr, dict):
        return []
    from bacmap.core.analysis.database_panels import (
        PLASMID_PANEL_DATABASES,
        VIRULENCE_PANEL_DATABASES,
    )

    non_amr = frozenset(
        name.lower() for name in (*VIRULENCE_PANEL_DATABASES, *PLASMID_PANEL_DATABASES)
    )
    out: list[str] = []
    databases = amr.get("databases")
    if isinstance(databases, dict):
        for db_name, rows in databases.items():
            if str(db_name).strip().lower() in non_amr:
                continue
            out.extend(gene_rows_names(rows))
    for key in ("abricate_card", "amrfinderplus", "gspec_ncbi"):
        out.extend(gene_rows_names(amr.get(key)))
    return list(dict.fromkeys(out))


_AMR_SUCCESS_STATUSES = frozenset(
    {"ok", "completed", "complete", "ran", "success", "succeeded", "done", "passed"}
)


def _panel_result_state(value: Any) -> tuple[str, str]:
    """Classify one panel result entry as completed / failed / unknown."""
    if isinstance(value, str):
        status = value.strip().lower()
        if not status:
            return "unknown", ""
        return ("completed" if status in _AMR_SUCCESS_STATUSES else "failed"), status
    if isinstance(value, list):
        return "completed", ""
    if isinstance(value, dict):
        status = str(
            value.get("status") or value.get("state") or value.get("parse_status") or ""
        ).strip().lower()
        if status:
            if status in _AMR_SUCCESS_STATUSES:
                return "completed", status
            return "failed", status
        if value.get("error"):
            return "failed", "error"
        for key in ("hits", "rows", "genes", "results"):
            if key in value:
                return "completed", ""
        return "unknown", ""
    return "unknown", ""


def _record_panel_state(
    completed: set[str],
    failed: dict[str, str],
    unknown: set[str],
    name: str,
    outcome: str,
    status: str,
) -> None:
    if outcome == "completed":
        completed.add(name)
        failed.pop(name, None)
        unknown.discard(name)
    elif outcome == "failed":
        failed[name] = status or "failed"
        completed.discard(name)
        unknown.discard(name)
    elif name not in completed and name not in failed:
        unknown.add(name)


def _record_panel_mapping(
    completed: set[str],
    failed: dict[str, str],
    unknown: set[str],
    mapping: Any,
    *,
    excluded: frozenset[str] = frozenset(),
) -> None:
    if not isinstance(mapping, dict):
        return
    for panel, value in mapping.items():
        panel_name = str(panel)
        if excluded and panel_name.strip().lower() in excluded:
            continue
        outcome, status = _panel_result_state(value)
        _record_panel_state(completed, failed, unknown, panel_name, outcome, status)


def _record_legacy_panels(
    completed: set[str],
    failed: dict[str, str],
    unknown: set[str],
    amr: dict[str, Any],
) -> None:
    for key in ("abricate_card", "amrfinderplus", "gspec_ncbi"):
        value = amr.get(key)
        if isinstance(value, list):
            outcome = "completed" if value else "unknown"
            _record_panel_state(completed, failed, unknown, key, outcome, "")
        elif value is not None:
            outcome, status = _panel_result_state(value)
            _record_panel_state(completed, failed, unknown, key, outcome, status)


def summary_amr_panel_state(amr: Any) -> dict[str, Any]:
    """Per-panel completion/failure provenance for ``steps.amr``.

    Legacy bare empty lists (``abricate_card: []``) are *not* treated as proof
    of a completed panel; an empty gene list only verifies when at least one
    panel explicitly completed and no panel failed.
    """
    from bacmap.core.analysis.database_panels import (
        PLASMID_PANEL_DATABASES,
        VIRULENCE_PANEL_DATABASES,
    )

    non_amr = frozenset(
        name.lower() for name in (*VIRULENCE_PANEL_DATABASES, *PLASMID_PANEL_DATABASES)
    )
    state: dict[str, Any] = {"completed": [], "failed": {}, "unknown": []}
    if not isinstance(amr, dict):
        return state
    completed: set[str] = set()
    failed: dict[str, str] = {}
    unknown: set[str] = set()
    _record_panel_mapping(
        completed, failed, unknown, amr.get("databases"), excluded=non_amr
    )
    _record_legacy_panels(completed, failed, unknown, amr)
    for mapping_key in ("panel_status", "panel_states", "database_status"):
        _record_panel_mapping(
            completed, failed, unknown, amr.get(mapping_key), excluded=non_amr
        )
    top_status = amr.get("status")
    if isinstance(top_status, (str, dict)):
        outcome, status = _panel_result_state(top_status)
        _record_panel_state(completed, failed, unknown, "amr", outcome, status)
    if amr.get("errors"):
        failed.setdefault("errors", "error")
    return {
        "completed": sorted(completed),
        "failed": dict(sorted(failed.items())),
        "unknown": sorted(unknown),
    }


def summary_virulence_genes(virulence_step: Any, amr: Any = None) -> list[str]:
    """Virulence gene names from ``steps.virulence`` and legacy ``steps.amr`` keys."""
    out: list[str] = []
    if isinstance(virulence_step, dict):
        databases = virulence_step.get("databases")
        if isinstance(databases, dict):
            for rows in databases.values():
                out.extend(gene_rows_names(rows))
        out.extend(gene_rows_names(virulence_step.get("vfdb")))
    if isinstance(amr, dict):
        for key in ("abricate_vfdb", "victors"):
            out.extend(gene_rows_names(amr.get(key)))
        databases = amr.get("vfdb_databases")
        if isinstance(databases, dict):
            for rows in databases.values():
                out.extend(gene_rows_names(rows))
    return list(dict.fromkeys(out))


def summary_plasmid_genes(plasmid_step: Any) -> list[str]:
    """Plasmid replicon names from ``steps.plasmid`` (legacy + panel DBs)."""
    if not isinstance(plasmid_step, dict):
        return []
    out: list[str] = []
    out.extend(gene_rows_names(plasmid_step.get("plasmidfinder")))
    databases = plasmid_step.get("databases")
    if isinstance(databases, dict):
        for rows in databases.values():
            out.extend(gene_rows_names(rows))
    return list(dict.fromkeys(out))


def sha256_text(text: str) -> str:
    """文本的 sha256 十六进制摘要（跨模块共享的唯一实现）。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    """文件内容的 sha256（分块读取，大文件安全）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


_MLST_META_COLUMNS = frozenset({"file", "scheme", "st"})


def is_exact_mlst_allele(value: Any) -> bool:
    """True only for an exact integer MLST allele value (not ``~7``/``3?``)."""
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, str):
        text = value.strip()
        return bool(text) and text.isascii() and text.isdigit()
    return False


def _exact_allele_text(value: Any) -> str | None:
    if not is_exact_mlst_allele(value):
        return None
    if isinstance(value, int):
        return str(value)
    return value.strip()


def _has_multiple_hits(call: dict[str, Any]) -> bool:
    if bool(call.get("multiple_hits")):
        return True
    allele_ids = call.get("allele_ids")
    return (
        isinstance(allele_ids, list)
        and len({str(a) for a in allele_ids if a not in (None, "")}) > 1
    )


def _mlst_from_native(payload: dict[str, Any]) -> dict[str, Any]:
    """gmlst ``typing mlst --format json`` → 归一结构。

    Preserves every locus call, its raw ``call_type`` and the missing-loci
    list. Only ``exact`` calls carrying an integer allele id are exposed as
    present alleles; ``closest``/``partial``/``novel``/``missing`` calls stay
    in ``alleles`` as ``None`` and in ``missing_loci`` so downstream gates can
    never mistake a partial profile for a complete one.
    """
    rows = payload.get("data")
    row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
    raw_calls = row.get("allele_calls")
    calls: dict[str, Any] = raw_calls if isinstance(raw_calls, dict) else {}
    alleles: dict[str, str | None] = {}
    call_types: dict[str, str] = {}
    missing_loci: list[str] = []
    for locus, call in calls.items():
        key = str(locus).lower()
        if not isinstance(call, dict):
            alleles[key] = None
            call_types[key] = ""
            missing_loci.append(key)
            continue
        if _has_multiple_hits(call):
            call_types[key] = "ambiguous"
            alleles[key] = None
            missing_loci.append(key)
            continue
        call_type = str(call.get("call_type") or "").strip().lower()
        call_types[key] = call_type
        allele_id = call.get("allele_id")
        # Legacy payloads omitted call_type: accept an exact integer allele.
        # Any explicit non-exact call_type is never present, even with a
        # numeric allele_id (gmlst emits the closest allele for "closest").
        present = call_type in {"", "exact"} and is_exact_mlst_allele(allele_id)
        if present:
            alleles[key] = _exact_allele_text(allele_id)
        else:
            alleles[key] = None
            missing_loci.append(key)
    result: dict[str, Any] = {
        "st": "N/A" if row.get("st") in (None, "") else str(row.get("st")),
        "scheme": str(row.get("scheme") or ""),
        "alleles": alleles,
        "call_types": call_types,
        "missing_loci": missing_loci,
    }
    for key in ("score", "status"):
        if row.get(key) is not None:
            result[key] = row[key]
    return result


def _mlst_from_tsv(text: str) -> dict[str, Any]:
    """旧版 ``gmlst typing mlst`` TSV（header + 数据行）→ 归一结构。"""
    lines = [ln for ln in text.strip("\r\n").splitlines() if ln.strip()]
    if len(lines) < 2:
        return {"st": "N/A", "scheme": "", "alleles": {}}
    header = lines[0].split("\t")
    data = lines[1].split("\t")
    result: dict[str, Any] = {"st": "N/A", "scheme": "", "alleles": {}}
    for i, col in enumerate(header):
        key = col.strip().lower()
        if not key:
            continue
        value = data[i] if i < len(data) else ""
        if key == "st":
            result["st"] = value
        elif key == "scheme":
            result["scheme"] = value
        elif key == "file":
            continue
        else:
            result["alleles"][key] = value
    return result


def parse_mlst(value: Any) -> dict[str, Any]:
    """MLST 结果 → ``{"st", "scheme", "alleles"}``（三形态兼容，v1.10.26）。

    结果产物统一为 JSON（``typing/mlst.json``，gmlst ``--format json``）；
    这里同时接受：

    - 已归一的 dict（summary ``steps.mlst``）；
    - gmlst 原生 JSON（dict 或 JSON 文本，``{"schema_version","data":[...]}``）；
    - 旧版 TSV 文本（header + 数据行；FILE/SCHEME/ST 为元列，兼容旧运行目录）。
    """
    if isinstance(value, dict):
        if isinstance(value.get("data"), list):
            return _mlst_from_native(value)
        raw_alleles = value.get("alleles")
        alleles: dict[str, str | None] = {}
        if isinstance(raw_alleles, dict):
            for locus, allele in raw_alleles.items():
                key = str(locus).lower()
                if key not in _MLST_META_COLUMNS:
                    if allele is None:
                        alleles[key] = None
                    elif isinstance(allele, str):
                        alleles[key] = allele
                    else:
                        alleles[key] = str(allele)
        st = value.get("st")
        result: dict[str, Any] = {
            "st": "N/A" if st in (None, "") else str(st),
            "scheme": str(value.get("scheme") or ""),
            "alleles": alleles,
        }
        raw_call_types = value.get("call_types")
        if isinstance(raw_call_types, dict):
            result["call_types"] = {
                str(locus).lower(): str(call_type).strip().lower()
                for locus, call_type in raw_call_types.items()
            }
        missing_loci = value.get("missing_loci")
        if isinstance(missing_loci, list):
            result["missing_loci"] = [str(locus).lower() for locus in missing_loci]
        for key in ("score", "status"):
            if value.get(key) is not None:
                result[key] = value[key]
        return result
    if not isinstance(value, str) or not value.strip() or value.strip() == "N/A":
        return {"st": "N/A", "scheme": "", "alleles": {}}
    text = value.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return {"st": "N/A", "scheme": "", "alleles": {}}
        return parse_mlst(payload) if isinstance(payload, dict) else {
            "st": "N/A",
            "scheme": "",
            "alleles": {},
        }
    return _mlst_from_tsv(text)


def parse_db_header(sseqid: str) -> tuple[str, str, str, str]:
    """Parse a 'db~~~gene~~~accession~~~product' FASTA/BLAST header.

    Returns (gene, accession, product, reserved); missing fields are "".
    Single implementation shared by gene_scanner and the KMA backend.
    """
    fields = sseqid.split("~~~")
    if len(fields) >= 4:
        return fields[1].strip(), fields[2].strip(), fields[3].strip(), ""
    if len(fields) >= 3:
        return fields[1].strip(), fields[2].strip(), "", ""
    if len(fields) >= 2:
        return fields[1].strip(), "", "", ""
    return sseqid.strip(), "", "", ""


def parse_abricate_tsv(tsv_text: str) -> list[dict[str, str]]:
    """Parse abricate-format TSV into list of dicts."""
    if not tsv_text:
        return []
    lines = tsv_text.strip().splitlines()
    if len(lines) < 2:
        return []
    header = [h.lstrip("#") for h in lines[0].split("\t")]
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        parts = line.split("\t")
        if len(parts) < len(header):
            parts += [""] * (len(header) - len(parts))
        rows.append(dict(zip(header, parts, strict=False)))  # 行超长时截断多余列
    return rows


@dataclass(frozen=True)
class GspecReportParseResult:
    """Typed outcome of parsing a ``gspec.report/1`` document."""

    status: str = "ok"
    rows: list[dict[str, str]] = field(default_factory=list)
    error: str = ""
    schema: str = ""
    code: str = ""


class GspecReportError(ValueError):
    """Raised when a gspec JSON report is malformed or an error envelope."""

    def __init__(self, message: str, *, code: str = "", schema: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.schema = schema


_KNOWN_GSPEC_REPORT_SCHEMAS = frozenset({"gspec.report/1", "gspec.screen/1"})


def parse_gspec_report_result(json_text: str) -> GspecReportParseResult:
    """Parse a gspec screen report into rows + explicit typed status.

    Empty input is an empty result; malformed JSON, non-report schemas,
    ``gspec.error/1`` envelopes and malformed ``files``/``hits`` structures
    return ``status="error"`` (never an empty list that looks like a negative
    screen).
    """
    if not json_text or not json_text.strip():
        return GspecReportParseResult(status="ok", rows=[])
    try:
        report = json.loads(json_text)
    except json.JSONDecodeError as exc:
        return GspecReportParseResult(
            status="error",
            error=f"invalid gspec report JSON: {exc}",
            code="INVALID_JSON",
        )
    if not isinstance(report, dict):
        return GspecReportParseResult(
            status="error",
            error="gspec report root must be a JSON object",
            code="INVALID_ROOT",
        )
    schema = str(report.get("schema") or "")
    if schema == "gspec.error/1":
        code = str(report.get("code") or "")
        message = str(report.get("message") or report.get("error") or "gspec error")
        return GspecReportParseResult(
            status="error",
            error=f"gspec error envelope ({code or 'unknown'}): {message}",
            schema=schema,
            code=code or "GSPEC_ERROR",
        )
    if schema not in _KNOWN_GSPEC_REPORT_SCHEMAS:
        return GspecReportParseResult(
            status="error",
            error=f"unsupported or missing gspec report schema: {schema!r}",
            schema=schema,
            code="UNSUPPORTED_SCHEMA",
        )
    files_raw = report.get("files")
    if not isinstance(files_raw, list):
        return GspecReportParseResult(
            status="error",
            error="malformed gspec report: 'files' must be a list",
            schema=schema,
            code="MALFORMED_FILES",
        )
    rows: list[dict[str, str]] = []
    for f in files_raw:
        if not isinstance(f, dict):
            return GspecReportParseResult(
                status="error",
                error="malformed gspec report: file entry must be an object",
                schema=schema,
                code="MALFORMED_FILE_ENTRY",
            )
        hits_raw = f.get("hits")
        if hits_raw is None:
            continue
        if not isinstance(hits_raw, list):
            return GspecReportParseResult(
                status="error",
                error="malformed gspec report: file 'hits' must be a list or null",
                schema=schema,
                code="MALFORMED_HITS",
            )
        for hit in hits_raw:
            if not isinstance(hit, dict):
                return GspecReportParseResult(
                    status="error",
                    error="malformed gspec report: hit entry must be an object",
                    schema=schema,
                    code="MALFORMED_HIT",
                )
            def _hit_str(val: Any) -> str:
                return "" if val is None else str(val)

            file_val = hit.get("file")
            if file_val is None:
                file_val = f.get("file")
            rows.append(
                {
                    "#FILE": _hit_str(file_val),
                    "SEQUENCE": _hit_str(hit.get("sequence")),
                    "START": _hit_str(hit.get("start")),
                    "END": _hit_str(hit.get("end")),
                    "STRAND": _hit_str(hit.get("strand")),
                    "GENE": _hit_str(hit.get("gene")),
                    "COVERAGE": _hit_str(hit.get("coverage")),
                    "COVERAGE_MAP": _hit_str(hit.get("coverage_map")),
                    "GAPS": _hit_str(hit.get("gaps")),
                    "%COVERAGE": _hit_str(hit.get("coverage_pct")),
                    "%IDENTITY": _hit_str(hit.get("identity_pct")),
                    "DATABASE": _hit_str(hit.get("database")),
                    "ACCESSION": _hit_str(hit.get("accession")),
                    "PRODUCT": _hit_str(hit.get("product")),
                    "RESISTANCE": _hit_str(hit.get("resistance")),
                }
            )
    return GspecReportParseResult(status="ok", rows=rows, schema=schema)


def parse_gspec_report(json_text: str) -> list[dict[str, str]]:
    """Parse a ``gspec screen --format json`` report into abricate-shaped rows.

    v1.10.19：screen 规则以 JSON 为主输出（保留 schema/工具版本/参数等
    provenance）。为使报告、collect_summary 与 NLI 事实提取等既有消费方
    零改动，这里把 hits 映射回 abricate 列名（GENE / %IDENTITY / …），
    数值统一转字符串（下游本就按字符串渲染/转义）。
    旧运行目录的 TSV 由 ``load_screen_hits`` 回退处理。

    Raises:
        GspecReportError: malformed report / unsupported schema / error
            envelope / malformed ``files`` structure (never silently empty).
    """
    result = parse_gspec_report_result(json_text)
    if result.status != "ok":
        raise GspecReportError(result.error, code=result.code, schema=result.schema)
    return result.rows


_SAFE_SCREEN_KIND_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def _confined_screen_file(path: Path, resolved_root: Path, kind: str) -> Path | None:
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"screen hit path escapes sample_dir: {kind!r}")
    return resolved if resolved.is_file() else None


def load_screen_hits(sample_dir: str | Path, kind: str) -> list[dict[str, str]]:
    """读取一个样本的 gspec screen 结果（JSON 优先，回退旧 TSV 布局）。

    ``kind`` 为 ``card`` / ``vfdb`` / ``plasmidfinder``；JSON 布局
    ``gspec/<kind>.json``（v1.10.19+），TSV 布局 ``amr/abricate_<kind>.tsv``
    （或 plasmid 的 ``plasmid/abricate_plasmidfinder.tsv``）供旧运行目录
    兼容。合法空报告返回 ``[]``（不回退旧 TSV）；非空但无效 JSON 若存在
    旧 TSV 则回退，否则抛出 :class:`GspecReportError`（不静默当阴性）。
    """
    db_kind = kind.strip() if isinstance(kind, str) else ""
    if not db_kind or ".." in db_kind or not _SAFE_SCREEN_KIND_RE.fullmatch(db_kind):
        raise ValueError(f"invalid screen hit database kind: {kind!r}")
    root = Path(sample_dir)
    resolved_root = root.resolve()
    json_error: GspecReportError | None = None
    # v1.10.72：通用面板写入 gspec/panels/<kind>.json；旧固定三库路径保留回退。
    for json_path in (
        root / "gspec" / "panels" / f"{db_kind}.json",
        root / "gspec" / f"{db_kind}.json",
    ):
        resolved_json = _confined_screen_file(json_path, resolved_root, kind)
        if resolved_json is None:
            continue
        try:
            text = resolved_json.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            json_error = GspecReportError(
                f"cannot read gspec report {json_path}: {exc}", code="IO_ERROR"
            )
            continue
        if not text.strip():
            continue
        try:
            return parse_gspec_report(text)
        except GspecReportError as exc:
            json_error = exc
            continue
    tsv_candidates = (
        [root / "plasmid" / "abricate_plasmidfinder.tsv"]
        if db_kind == "plasmidfinder"
        else [root / "amr" / f"abricate_{db_kind}.tsv"]
    )
    for tsv_path in tsv_candidates:
        resolved_tsv = _confined_screen_file(tsv_path, resolved_root, kind)
        if resolved_tsv is not None:
            try:
                return parse_abricate_tsv(resolved_tsv.read_text(encoding="utf-8"))
            except (OSError, UnicodeError) as exc:
                if json_error is not None:
                    raise json_error from exc
                raise
    if json_error is not None:
        raise json_error
    return []


def read_json_file(path: str | Path) -> Any | None:
    """Read and parse a JSON file; None if missing, empty, or invalid.

    返回类型标注为 ``Any``（诚实）：JSON 顶层可以是对象、数组或标量，调用方
    自行按预期形态校验——不要假定一定是 dict。
    """
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return None
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return None


def _classify_cgmlst_allele(value: str) -> tuple[int | None, str]:
    """Classify a raw cgMLST allele cell into a (number, category) pair.

    Categories: ``"called"``, ``"novel"``, ``"missing"``, ``"ambiguous"``.
    The 6 documented gmlst markers (see
    https://indexofire.github.io/gmlst/en/cgmlst_guide/) are handled as:

        ``23``   → (23, "called")        exact call
        ``23*``  → (23, "called")        multicopy same allele, ``*`` stripped
        ``~23``  → (None, "novel")       novel / closest allele
        ``15?``  → (None, "missing")     partial / insufficient coverage
        ``1,2``  → (None, "ambiguous")   conflicting multicopy / paralogs
        ``-``    → (None, "missing")     missing locus

    Empty cells and any unrecognised tokens fall back to ``missing`` so a
    malformed TSV never crashes the parser.
    """
    v = value.strip()
    if v == "-" or v == "":
        return (None, "missing")
    if v.startswith("~"):
        return (None, "novel")
    if "," in v:
        return (None, "ambiguous")
    if v.endswith("*"):
        body = v[:-1]
        try:
            parsed = int(body)
        except ValueError:
            return (None, "missing")
        return (parsed, "called") if parsed >= 0 else (None, "missing")
    if v.endswith("?"):
        return (None, "missing")
    try:
        parsed = int(v)
    except ValueError:
        return (None, "missing")
    return (parsed, "called") if parsed >= 0 else (None, "missing")


def _cgmlst_header_indices(header: list[str]) -> tuple[int, int, int]:
    """Locate the File / Scheme / ST columns in a cgMLST header row.

    Returns ``(file_idx, scheme_idx, st_idx)``. Defaults to ``(0, 1, 2)`` which
    is the standard gmlst output order; columns are also matched case-insensitively
    so a lowercase header still resolves correctly.
    """
    file_idx, scheme_idx, st_idx = 0, 1, 2
    for i, col in enumerate(header):
        col_lower = col.lower()
        if col_lower == "file":
            file_idx = i
        elif col_lower == "scheme":
            scheme_idx = i
        elif col_lower == "st":
            st_idx = i
    return (file_idx, scheme_idx, st_idx)


def _cgmlst_call_from_json(call: dict[str, Any]) -> tuple[int | None, str]:
    """gmlst JSON 的单个位点调用 → (等位基因号, 类别)。

    优先用 ``call_type``（exact/closest/novel/partial/missing/ambiguous），
    无法判定时回退到等位基因标记语法（``23*``/``~23``/``15?``/``1,2``/``-``）。
    ``closest`` 携带的是最接近的参考等位基因，不是 exact call。
    """
    allele_id = call.get("allele_id")
    call_type = str(call.get("call_type") or "").strip().lower()
    if _has_multiple_hits(call):
        return None, "ambiguous"
    if call_type == "exact" and allele_id not in (None, ""):
        try:
            parsed_id = int(str(allele_id).rstrip("*"))
            return (parsed_id, "called") if parsed_id >= 0 else (None, "missing")
        except ValueError:
            marker = str(allele_id)
            return _classify_cgmlst_allele(marker)
    if call_type in {"novel", "new", "closest"}:
        return None, "novel"
    if call_type in {"partial", "missing"}:
        return None, "missing"
    if call_type == "ambiguous":
        return None, "ambiguous"
    if call_type:
        # Unknown explicit call_type: fail closed rather than treating a
        # numeric fallback allele as a called locus.
        return None, "missing"
    marker = str(allele_id) if allele_id not in (None, "") else "-"
    return _classify_cgmlst_allele(marker)


def _cgmlst_profiles_from_json(payload: dict[str, Any]) -> list[Any]:
    """gmlst ``typing cgmlst --format json`` → CgmlstProfile 列表。"""
    from .analysis.cgmlst_types import CgmlstProfile

    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    profiles: list[CgmlstProfile] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        calls = row.get("allele_calls")
        calls = calls if isinstance(calls, dict) else {}
        alleles: dict[str, int | None] = {}
        missing_loci: list[str] = []
        novel_loci: list[str] = []
        ambiguous_loci: list[str] = []
        n_called = 0
        for locus, call in calls.items():
            if not isinstance(call, dict):
                alleles[str(locus)] = None
                missing_loci.append(str(locus))
                continue
            allele, category = _cgmlst_call_from_json(call)
            alleles[str(locus)] = allele
            if category == "called":
                n_called += 1
            elif category == "novel":
                novel_loci.append(str(locus))
            elif category == "ambiguous":
                ambiguous_loci.append(str(locus))
            else:
                missing_loci.append(str(locus))
        st = row.get("st")
        profiles.append(
            CgmlstProfile(
                sample_id=str(row.get("sample_id") or ""),
                scheme=str(row.get("scheme") or ""),
                st_raw="N/A" if st in (None, "") else str(st),
                alleles=alleles,
                n_called=n_called,
                n_total=len(alleles),
                missing_loci=missing_loci,
                novel_loci=novel_loci,
                ambiguous_loci=ambiguous_loci,
            )
        )
    return profiles


def parse_cgmlst_profiles(value: Any) -> list[Any]:
    """Parse cgMLST typing results (JSON primary, legacy TSV fallback).

    Accepts:

    - gmlst native JSON (dict or JSON text, ``{"schema_version","data":[...]}``);
    - legacy ``gmlst typing cgmlst --format tsv`` text::

        File\\tScheme\\tST\\t<locus_1>\\t...\\t<locus_N>
        <sample>\\t<scheme>\\t<ST>\\t<allele_1>\\t...\\t<allele_N>

    All 6 gmlst allele markers are handled (see
    ``_classify_cgmlst_allele`` for the marker table).

    Empty / ``"N/A"`` / header-only input returns ``[]`` (matches the
    ``parse_mlst`` convention of returning defaults rather than raising).

    The fallback 3-column row ``File\\tScheme\\tST\\n<sample>\\t<scheme>\\tN/A``
    (emitted when the gmlst binary is unavailable) parses gracefully to a
    profile with ``n_total=0`` and all locus lists empty.
    """
    # Lazy import: analysis.deterministic_verifier imports parse_mlst from this
    # module at load time, so a top-level import here would create a cycle.
    from .analysis.cgmlst_types import CgmlstProfile

    if isinstance(value, dict):
        return _cgmlst_profiles_from_json(value)
    if not isinstance(value, str) or not value.strip() or value.strip() == "N/A":
        return []

    text = value.strip()
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return []
        return _cgmlst_profiles_from_json(payload) if isinstance(payload, dict) else []

    lines = text.strip().splitlines()
    if len(lines) < 2:
        return []

    header = lines[0].split("\t")
    file_idx, scheme_idx, st_idx = _cgmlst_header_indices(header)

    reserved = {file_idx, scheme_idx, st_idx}
    locus_cols = [(i, col) for i, col in enumerate(header) if i not in reserved]

    profiles: list[CgmlstProfile] = []
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("\t")

        sample_id = parts[file_idx] if file_idx < len(parts) else ""
        scheme = parts[scheme_idx] if scheme_idx < len(parts) else ""
        st_raw = parts[st_idx] if st_idx < len(parts) else ""

        alleles: dict[str, int | None] = {}
        missing_loci: list[str] = []
        novel_loci: list[str] = []
        ambiguous_loci: list[str] = []
        n_called = 0

        for col_idx, locus_name in locus_cols:
            raw = parts[col_idx] if col_idx < len(parts) else ""
            allele, category = _classify_cgmlst_allele(raw)
            alleles[locus_name] = allele
            if category == "called":
                n_called += 1
            elif category == "novel":
                novel_loci.append(locus_name)
            elif category == "ambiguous":
                ambiguous_loci.append(locus_name)
            else:
                missing_loci.append(locus_name)

        profiles.append(
            CgmlstProfile(
                sample_id=sample_id,
                scheme=scheme,
                st_raw=st_raw,
                alleles=alleles,
                n_called=n_called,
                n_total=len(locus_cols),
                missing_loci=missing_loci,
                novel_loci=novel_loci,
                ambiguous_loci=ambiguous_loci,
            )
        )

    return profiles


def parse_cgmlst_profile(value: Any) -> Any:
    """Parse a single-sample cgMLST result (JSON dict/text or legacy TSV).

    Expects exactly one data row. If two or more rows are present, raises
    ``ValueError`` directing the caller to ``parse_cgmlst_profiles`` rather
    than silently returning only the first profile.

    Empty / ``"N/A"`` / header-only input returns an empty ``CgmlstProfile``
    (``sample_id=""``, ``st_raw="N/A"``, ``n_called=0``, ``n_total=0``, all
    locus lists empty) — matches the ``parse_mlst`` convention.
    """
    # Lazy import — see parse_cgmlst_profiles for the cycle rationale.
    from .analysis.cgmlst_types import CgmlstProfile

    profiles = parse_cgmlst_profiles(value)
    if len(profiles) >= 2:
        raise ValueError(
            f"parse_cgmlst_profile received {len(profiles)} data rows; "
            "use parse_cgmlst_profiles for multi-sample input"
        )
    if not profiles:
        return CgmlstProfile(sample_id="", scheme="", st_raw="N/A")
    return profiles[0]
