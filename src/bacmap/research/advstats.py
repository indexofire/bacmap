"""高级统计外部化（ADR-22：bacmap 只编排与归一，模型在固定容器内拟合）。

混合效应 logistic、IPTW、倾向评分匹配、KM/log-rank、Cox —— 这些方法**不在
bacmap 内实现**（不引入 statsmodels/lme4 依赖），而是从类型化 ``AnalysisSpec``
确定性渲染 R 脚本，在固定镜像（``docker://bacmap-stats:r45``）的沙箱里执行，
再把容器输出的 JSON 归一为研究结论字段。脚本由 bacmap 渲染而非 agent 编写：
计划确认（人工）即授权，无需挖掘门；spec/脚本/输出全部留 hash。

R 包：lme4（glmer）、survival（survfit/survdiff/coxph）、MatchIt（匹配）、
WeightIt+survey（IPTW）、jsonlite（输出）。输出统一 schema
``bacmap.advstats_result/1``::

    {"method": ..., "n": ..., "n_used": ..., "estimates": [ {"name", "log_hr"?,
    "odds_ratio"/"hazard_ratio"/"effect", "ci_low", "ci_high", "p_value"} ...],
     "diagnostics": {...}}

边界（如实）：列名/数据合法性在容器内由 R 报错并原样回传（bacmap 不猜数据）；
匹配输出加权前后最大 |SMD|，IPTW 输出 WeightIt 拟合摘要与权重诊断，本模块只归一不判定。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import stat
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ADVSTATS_RESULT_SCHEMA = "bacmap.advstats_result/1"
DEFAULT_IMAGE = "docker://bacmap-stats:r45"

Method = Literal["mixed_logistic", "iptw", "matching", "survival_km", "cox"]

_METHOD_TITLES: dict[str, str] = {
    "mixed_logistic": "Mixed-effects logistic regression (lme4 glmer)",
    "iptw": "Inverse-probability-of-treatment weighting (WeightIt + survey)",
    "matching": "Propensity-score matching (MatchIt, 1:1 nearest)",
    "survival_km": "Kaplan-Meier + log-rank (survival)",
    "cox": "Cox proportional hazards (survival coxph)",
}

_IDENTIFIER_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._")
_R_RESERVED = frozenset(
    {
        "if",
        "else",
        "repeat",
        "while",
        "function",
        "for",
        "next",
        "break",
        "TRUE",
        "FALSE",
        "NULL",
        "Inf",
        "NaN",
        "NA",
        "NA_integer_",
        "NA_real_",
        "NA_complex_",
        "NA_character_",
        "in",
        "...",
    }
)


def _valid_identifier(name: str) -> bool:
    if not name or name in _R_RESERVED or not set(name) <= _IDENTIFIER_CHARS:
        return False
    if name[0] == "_" or name[0].isdigit():
        return False
    if name[0] == "." and (len(name) == 1 or name[1].isdigit()):
        return False
    return not (name.startswith("..") and all(ch == "." or ch.isdigit() for ch in name))


def _r_string(value: str) -> str:
    """Encode a Python string as an R double-quoted literal (defense in depth)."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


class AnalysisSpec(BaseModel):
    """一种高级统计方法的类型化规格（列名须为 R 合法标识符）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    method: Method
    data_path: str = Field(description="CSV/TSV 绝对路径（沙箱内只读挂载）")
    outcome: str = Field(default="", description="0/1 结局列（mixed_logistic/iptw）")
    treatment: str = Field(default="", description="0/1 处理列（iptw/matching）")
    predictors: list[str] = Field(
        default_factory=list, description="固定效应/协变量列"
    )
    confounders: list[str] = Field(
        default_factory=list, description="倾向模型混杂列（iptw/matching）"
    )
    group: str = Field(default="", description="随机效应分组列（mixed_logistic）")
    time: str = Field(default="", description="生存时间列（survival_km/cox）")
    event: str = Field(default="", description="事件指示列（survival_km/cox）")
    alpha: float = Field(default=0.05, gt=0, lt=0.5)

    @field_validator("data_path")
    @classmethod
    def _safe_data_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("data_path must be absolute (sandbox guest path)")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("data_path contains control characters")
        if '"' in value or "\\" in value:
            raise ValueError("data_path contains unsafe quote/backslash characters")
        return value

    @field_validator("predictors", "confounders")
    @classmethod
    def _no_duplicates(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate column names")
        return v

    @model_validator(mode="after")
    def _identifiers_ok(self) -> AnalysisSpec:
        for name in (
            self.outcome,
            self.treatment,
            self.group,
            self.time,
            self.event,
            *self.predictors,
            *self.confounders,
        ):
            if name and not _valid_identifier(name):
                raise ValueError(f"not a valid R column name: {name!r}")
        return self

    @model_validator(mode="after")
    def _method_columns_ok(self) -> AnalysisSpec:
        allowed_by_method: dict[str, set[str]] = {
            "mixed_logistic": {"outcome", "group", "predictors"},
            "iptw": {"treatment", "outcome", "confounders"},
            "matching": {"treatment", "outcome", "confounders"},
            "survival_km": {"time", "event", "treatment", "group"},
            "cox": {"time", "event", "predictors"},
        }
        allowed = allowed_by_method[self.method]
        field_values: dict[str, list[str]] = {
            "outcome": [self.outcome] if self.outcome else [],
            "treatment": [self.treatment] if self.treatment else [],
            "group": [self.group] if self.group else [],
            "time": [self.time] if self.time else [],
            "event": [self.event] if self.event else [],
            "predictors": list(self.predictors),
            "confounders": list(self.confounders),
        }
        unused = [
            name
            for name, values in field_values.items()
            if values and name not in allowed
        ]
        if unused:
            raise ValueError(
                f"{self.method} does not use field(s): {', '.join(unused)}"
            )
        if self.method == "survival_km" and self.treatment and self.group:
            raise ValueError(
                "survival_km accepts only one of treatment or group"
            )
        seen: dict[str, str] = {}
        for role, values in field_values.items():
            for name in values:
                if name in seen:
                    raise ValueError(
                        f"column {name!r} cannot be used in multiple roles "
                        f"({seen[name]} and {role})"
                    )
                seen[name] = role

        required: dict[str, tuple[tuple[str, bool], ...]] = {
            "mixed_logistic": (
                ("outcome", bool(self.outcome)),
                ("group", bool(self.group)),
            ),
            "iptw": (
                ("treatment", bool(self.treatment)),
                ("outcome", bool(self.outcome)),
                ("confounders", bool(self.confounders)),
            ),
            "matching": (
                ("treatment", bool(self.treatment)),
                ("outcome", bool(self.outcome)),
                ("confounders", bool(self.confounders)),
            ),
            "survival_km": (
                ("time", bool(self.time)),
                ("event", bool(self.event)),
            ),
        }
        if self.method in required:
            missing = [label for label, ok in required[self.method] if not ok]
            if missing:
                raise ValueError(
                    f"{self.method} requires: {', '.join(missing)}"
                )
        if self.method == "cox":
            missing_cox = [
                label
                for label, value in (("time", self.time), ("event", self.event))
                if not value
            ]
            if missing_cox:
                raise ValueError(
                    f"cox requires: {', '.join(missing_cox)}"
                )
            if not self.predictors:
                raise ValueError("cox requires at least one predictor")
        return self


def _data_frame_snippet(spec: AnalysisSpec) -> str:
    delimiter = r"\t" if spec.data_path.lower().endswith((".tsv", ".tab")) else ","
    return (
        f"df <- read.delim({_r_string(spec.data_path)}, sep=\"{delimiter}\", "
        "stringsAsFactors=FALSE, check.names=FALSE)\n"
        'writeLines(sprintf("rows %d", nrow(df)), stderr())\n'
    )


_HEADER = """# Rendered deterministically by bacmap (bacmap.research.advstats).
# Container: bacmap-stats (R + lme4/survival/MatchIt/WeightIt/survey/jsonlite).
# Do not edit by hand; regenerate from the plan spec.
suppressPackageStartupMessages({{
  library(jsonlite)
}})
alpha <- {alpha}
z_alpha <- qnorm(1 - alpha / 2)
fail <- function(msg) {{ writeLines(msg, stderr()); quit(save="no", status=1) }}
emit <- function(payload) {{
  payload$method <- "{method}"
  payload$schema <- "{schema}"
  write(toJSON(payload, auto_unbox=TRUE, digits=8, na="null"), "/workspace/result.json")
}}
"""


def render_r_script(spec: AnalysisSpec) -> str:
    """从类型化规格确定性渲染 R 脚本（同一 spec 恒得同一脚本）。"""
    if not spec.data_path.startswith("/"):
        raise ValueError("data_path must be absolute (sandbox guest path)")
    parts: list[str] = [
        _HEADER.format(
            method=spec.method,
            schema=ADVSTATS_RESULT_SCHEMA,
            alpha=repr(float(spec.alpha)),
        ),
        _data_frame_snippet(spec),
    ]
    parts.append(_METHOD_SCRIPTS[spec.method](spec))
    return "".join(parts)


def _mixed_logistic(spec: AnalysisSpec) -> str:
    # 结局在左，固定效应在右；随机截距按分组列
    rhs = " + ".join(spec.predictors) if spec.predictors else "1"
    return f"""
suppressPackageStartupMessages({{ library(lme4) }})
fit <- glmer({spec.outcome} ~ {rhs} + (1 | {spec.group}),
             data = df, family = binomial())
if (!is.null(fit@optinfo$conv$lme4$messages)) {{
  emit(list(ok=FALSE, error=paste(fit@optinfo$conv$lme4$messages, collapse="; ")))
  quit(save="no", status=1)
}}
co <- as.data.frame(summary(fit)$coefficients)
nms <- rownames(co)
estimates <- lapply(seq_len(nrow(co)), function(i) list(
  name=nms[i], log_odds=unname(co[i,1]), se=unname(co[i,2]),
  odds_ratio=exp(unname(co[i,1])),
  ci_low=exp(unname(co[i,1]) - z_alpha*unname(co[i,2])),
  ci_high=exp(unname(co[i,1]) + z_alpha*unname(co[i,2])),
  p_value=unname(co[i, ncol(co)])))
vc <- as.data.frame(VarCorr(fit))
emit(list(ok=TRUE, n=nrow(df), n_used=nobs(fit), estimates=estimates,
          diagnostics=list(random_group="{spec.group}",
                           random_variance=unname(vc$vcov[1]),
                           groups=unname(ngrps(fit)[1]))))
"""


def _iptw(spec: AnalysisSpec) -> str:
    conf = " + ".join(spec.confounders)
    return f"""
if (!all(df${spec.treatment} %in% c(0,1))) fail("treatment column must be 0/1")
if (!all(df${spec.outcome} %in% c(0,1))) fail("outcome column must be 0/1")
suppressPackageStartupMessages({{ library(WeightIt); library(survey) }})
w1 <- weightit({spec.treatment} ~ {conf}, data=df, method="ps", estimand="ATE")
des <- svydesign(ids=~1, weights=w1$weights, data=df)
fit <- svyglm({spec.outcome} ~ {spec.treatment}, design=des, family=quasibinomial())
co <- summary(fit)$coefficients
if (is.null(dim(co)) || nrow(co) < 2) fail("treatment coefficient not estimable")
tr <- rownames(co)[2]
df_iptw <- degf(des)
if (is.na(df_iptw) || df_iptw <= 0) fail("insufficient degrees of freedom")
tcrit <- qt(1 - alpha / 2, df_iptw)
est_iptw <- unname(co[2,1])
se_iptw <- unname(co[2,2])
ests <- list(list(
  name=tr, odds_ratio=exp(est_iptw),
  ci_low=exp(est_iptw - tcrit*se_iptw),
  ci_high=exp(est_iptw + tcrit*se_iptw),
  p_value=unname(2*pt(-abs(est_iptw/se_iptw), df_iptw))))
balance_summary <- paste(capture.output(summary(w1)), collapse="\\n")
w_valid <- w1$weights[!is.na(w1$weights)]
eff_n <- if (length(w_valid) > 0 && sum(w_valid^2) > 0) sum(w_valid)^2/sum(w_valid^2) else NA_real_
max_w <- if (length(w_valid) > 0) max(w_valid) else NA_real_
emit(list(ok=TRUE, n=nrow(df), n_used=sum(!is.na(w1$weights)), estimates=ests,
          diagnostics=list(estimand="ATE", method="ps",
                           effective_n=eff_n,
                           max_weight=max_w,
                           df=df_iptw,
                           reference_distribution="t",
                           balance_summary=balance_summary)))
"""


def _matching(spec: AnalysisSpec) -> str:
    conf = " + ".join(spec.confounders)
    return f"""
if (!all(df${spec.treatment} %in% c(0,1))) fail("treatment column must be 0/1")
if (!all(df${spec.outcome} %in% c(0,1))) fail("outcome column must be 0/1")
suppressPackageStartupMessages({{ library(MatchIt) }})
m <- matchit({spec.treatment} ~ {conf}, data=df, method="nearest", ratio=1)
md <- match.data(m)
suppressPackageStartupMessages({{ library(survey) }})
des <- svydesign(ids=~subclass, weights=md$weights, data=md)
fit <- svyglm({spec.outcome} ~ {spec.treatment}, design=des, family=quasibinomial())
co <- summary(fit)$coefficients
if (is.null(dim(co)) || nrow(co) < 2) fail("treatment coefficient not estimable")
s <- summary(m)
pick <- function(tab) {{
  vals <- tab[rownames(tab) != "distance", "Std. Mean Diff."]
  vals <- vals[!is.na(vals)]
  if (length(vals) == 0) NA_real_ else max(abs(vals))
}}
smd_before <- pick(s$sum.all)
smd_after <- pick(s$sum.matched)
ests <- list(list(
  name=rownames(co)[2], odds_ratio=exp(unname(co[2,1])),
  ci_low=exp(unname(co[2,1]) - z_alpha*unname(co[2,2])),
  ci_high=exp(unname(co[2,1]) + z_alpha*unname(co[2,2])),
  p_value=unname(2*pnorm(-abs(unname(co[2,1])/unname(co[2,2]))))))
emit(list(ok=TRUE, n=nrow(df), n_used=nrow(md), estimates=ests,
          diagnostics=list(method="nearest 1:1",
                           matched_pairs=length(unique(md$subclass)),
                           subclasses=length(unique(md$subclass)),
                           matched_treated=sum(md${spec.treatment}==1),
                           matched_control=sum(md${spec.treatment}==0),
                           max_abs_smd_before=smd_before,
                           max_abs_smd_after=smd_after,
                           cluster="subclass")))
"""


def _survival_km(spec: AnalysisSpec) -> str:
    group = spec.treatment or spec.group
    header = (
        "sf_survmedian <- function(sf) {\n"
        "  m <- summary(sf)$table\n"
        "  if (is.null(dim(m))) {\n"
        "    val <- if ('median' %in% names(m)) as.numeric(unname(m['median'])) else NA_real_\n"
        "    return(as.list(setNames(val, 'all')))\n"
        "  }\n"
        "  vals <- as.numeric(m[, 'median'])\n"
        "  rn <- rownames(m)\n"
        "  if (is.null(rn) || all(rn == '')) rn <- rep('all', length(vals))\n"
        "  as.list(setNames(vals, rn))\n"
        "}\n"
        "suppressPackageStartupMessages({ library(survival) })\n"
    )
    if not group:
        return header + f"""
sf <- survfit(Surv({spec.time}, {spec.event}) ~ 1, data=df)
emit(list(ok=TRUE, n=nrow(df), n_used=sum(sf$n), estimates=list(),
          diagnostics=list(median=sf_survmedian(sf))))
"""
    return header + f"""
sf <- survfit(Surv({spec.time}, {spec.event}) ~ {group}, data=df)
sd <- survdiff(Surv({spec.time}, {spec.event}) ~ {group}, data=df)
if (length(sd$n) < 2) fail("survival_km requires at least 2 non-empty strata")
emit(list(ok=TRUE, n=nrow(df), n_used=sum(sf$n),
          estimates=list(list(name="log_rank_{group}",
                              chi_square=unname(sd$chisq), df=length(sd$n)-1,
                              p_value=unname(pchisq(sd$chisq, length(sd$n)-1,
                                                    lower.tail=FALSE)))),
          diagnostics=list(groups=paste(names(sf$strata), collapse=" | "),
                           median=sf_survmedian(sf))))
"""


def _cox(spec: AnalysisSpec) -> str:
    rhs = " + ".join(spec.predictors)
    return f"""
suppressPackageStartupMessages({{ library(survival) }})
fit <- coxph(Surv({spec.time}, {spec.event}) ~ {rhs}, data=df)
if (is.null(fit$coefficients) || any(is.na(fit$coefficients))) fail("no events or singular model")
ph <- cox.zph(fit)
co <- summary(fit)$coefficients
nms <- rownames(co)
ci <- confint(fit, level = 1 - alpha)
ests <- lapply(seq_len(nrow(co)), function(i) list(
  name=nms[i], hazard_ratio=exp(unname(co[i,1])),
  ci_low=exp(ci[i,1]), ci_high=exp(ci[i,2]),
  p_value=unname(co[i, ncol(co)])))
emit(list(ok=TRUE, n=nrow(df),
          n_used=fit$n,
          estimates=ests,
          diagnostics=list(events=fit$nevent,
                           ph_global_p=if (is.null(ph$table)) NA
                                       else unname(ph$table[nrow(ph$table), "p"]))))
"""


_METHOD_SCRIPTS = {
    "mixed_logistic": _mixed_logistic,
    "iptw": _iptw,
    "matching": _matching,
    "survival_km": _survival_km,
    "cox": _cox,
}


def method_title(method: str) -> str:
    return _METHOD_TITLES.get(method, method)


_NONFINITE_TOKENS = frozenset(
    {"inf", "+inf", "-inf", "infinity", "+infinity", "-infinity", "nan"}
)


def _has_nonfinite(value: Any, *, key: str = "") -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, str):
        # R's jsonlite::toJSON(..., na="null") serializes Inf/-Inf as JSON strings
        # "Inf"/"-Inf"; reject non-finite string tokens on non-label fields.
        return key != "name" and value.strip().lower() in _NONFINITE_TOKENS
    if isinstance(value, dict):
        return any(_has_nonfinite(v, key=str(k)) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_nonfinite(v, key=key) for v in value)
    return False


def _sanitize_json_value(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    return value


def _reject_nonfinite_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def summarize(payload: dict[str, Any]) -> dict[str, Any]:
    """容器 result.json → 规范化研究结论（不判定、不补造字段）。"""
    if not isinstance(payload, dict):
        payload = {}
    method = str(payload.get("method", "") or "")
    n_val = payload.get("n")
    n_used = payload.get("n_used")
    ok_value = payload.get("ok")
    ok = ok_value if isinstance(ok_value, bool) else False
    estimates = payload.get("estimates", []) or []
    diagnostics = payload.get("diagnostics", {}) or {}
    nonfinite_err = ""
    if ok and (
        _has_nonfinite(estimates)
        or _has_nonfinite(diagnostics)
        or _has_nonfinite(n_val)
        or _has_nonfinite(n_used)
    ):
        ok = False
        nonfinite_err = "non-finite numeric value in statistical output"
    out: dict[str, Any] = {
        "schema": ADVSTATS_RESULT_SCHEMA,
        "method": method,
        "title": method_title(method),
        "ok": ok,
        "n": n_val,
        "n_used": n_used if n_used is not None else n_val,
        "estimates": estimates,
        "diagnostics": diagnostics,
    }
    if not ok:
        error_value = nonfinite_err or payload.get("error")
        out["error"] = (
            str(error_value).strip()
            if error_value is not None and str(error_value).strip()
            else "container run failed"
        )
    return out


RESULT_FILENAME = "result.json"
MAX_RESULT_BYTES = 4 * 1024 * 1024


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a same-directory temp file + os.replace."""
    payload = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)


def _check_result_entry(
    target: Path, *, workspace: Path | None = None
) -> str | None:
    """Verify result.json exists as a non-symlink regular file confined to workspace."""
    try:
        entry = target.lstat()
    except FileNotFoundError:
        return "result.json missing"
    except OSError as exc:
        return f"result.json unreadable: {exc}"
    if stat.S_ISLNK(entry.st_mode):
        return "result.json must be a regular file, not a symlink"
    if not stat.S_ISREG(entry.st_mode):
        return "result.json must be a regular file (FIFO/device/directory rejected)"
    if workspace is not None:
        try:
            workspace_root = workspace.resolve(strict=True)
            resolved = target.resolve(strict=True)
        except OSError as exc:
            return f"result.json cannot be resolved: {exc}"
        if not resolved.is_relative_to(workspace_root):
            return "result.json escapes the sandbox workspace"
    return None


def _read_bounded_result_text(
    path: Path,
    *,
    workspace: Path | None = None,
    max_bytes: int = MAX_RESULT_BYTES,
) -> tuple[str | None, str]:
    """Read result.json safely without following symlinks, blocking on FIFOs, or OOMing."""
    err = _check_result_entry(path, workspace=workspace)
    if err is not None:
        return None, err
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, f"result.json unreadable: {exc}"
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            return None, "result.json must be a regular file"
        if file_stat.st_size > max_bytes:
            return None, f"result.json exceeds {max_bytes} bytes"
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        return None, f"result.json unreadable: {exc}"
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > max_bytes:
        return None, f"result.json exceeds {max_bytes} bytes"
    try:
        return raw.decode("utf-8"), ""
    except UnicodeDecodeError as exc:
        return None, f"result.json unreadable: {exc}"


def parse_result_text(text: str) -> tuple[dict[str, Any] | None, str]:
    """Parse raw result.json text into (payload, error).

    Distinguishes a missing/invalid JSON artifact from a structured R failure
    payload (``{"ok": false, "error": "..."}``), which is returned as payload.
    """
    if not isinstance(text, str) or not text.strip():
        return None, "result.json is empty"
    try:
        data = json.loads(text, parse_constant=_reject_nonfinite_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"result.json is not valid JSON: {exc}"
    if not isinstance(data, dict):
        return None, "result.json must contain a JSON object"
    if not data:
        return None, "result.json is empty"
    return data, ""


def read_result_payload(path: Path | str) -> tuple[dict[str, Any] | None, str]:
    """Read and validate a sandbox result.json; never raises on bad JSON."""
    text, err = _read_bounded_result_text(Path(path))
    if text is None:
        return None, err
    return parse_result_text(text)


def summarize_run(
    payload: dict[str, Any] | None,
    *,
    method: str = "",
    returncode: int = 0,
    stderr: str = "",
    result_error: str = "",
    stderr_tail: int = 500,
) -> dict[str, Any]:
    """Normalize any run outcome (including missing/invalid result.json)."""
    tail = stderr.strip()[-stderr_tail:] if stderr else ""
    if payload is None:
        detail = result_error or "result.json is missing or invalid"
        if returncode != 0:
            message = f"statistics container exited with code {returncode}: {detail}"
        else:
            message = detail
        if tail:
            message = f"{message}; stderr: {tail}"
        return {
            "schema": ADVSTATS_RESULT_SCHEMA,
            "method": method,
            "title": method_title(method),
            "ok": False,
            "n": None,
            "n_used": None,
            "estimates": [],
            "diagnostics": {},
            "error": message,
            "returncode": returncode,
        }
    summary = summarize(payload)
    if not summary["method"] and method:
        summary["method"] = method
        summary["title"] = method_title(method)
    summary["returncode"] = returncode
    if not summary["ok"]:
        if summary.get("error") == "container run failed" and tail:
            summary["error"] = (
                f"container run failed (returncode {returncode}): {tail}"
            )
    elif returncode != 0:
        summary["ok"] = False
        summary["error"] = (
            f"statistics container exited with code {returncode} despite ok=true"
        )
    return summary


def artifact_hashes(
    *,
    spec: dict[str, Any],
    script: str,
    stderr: str,
    payload_text: str = "",
    image: str = "",
) -> dict[str, str]:
    """SHA-256 provenance for spec, rendered script, stderr, result and image."""
    return {
        "spec_sha256": hashlib.sha256(
            json.dumps(
                spec, sort_keys=True, ensure_ascii=False, default=str
            ).encode("utf-8")
        ).hexdigest(),
        "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "stderr_sha256": hashlib.sha256(stderr.encode("utf-8")).hexdigest(),
        "result_sha256": hashlib.sha256(payload_text.encode("utf-8")).hexdigest(),
        "image_sha256": hashlib.sha256(image.encode("utf-8")).hexdigest(),
    }


def prepare_result(
    *,
    workspace: Path | str,
    out_dir: Path | str,
    task_id: str,
    params: dict[str, Any],
    script: str,
    image: str,
    method: str = "",
    returncode: int = 0,
    stderr: str = "",
    result_error: str = "",
) -> dict[str, Any]:
    """Collect/normalize a sandbox run (success or failure) and persist artifacts.

    Reads ``workspace/result.json`` regardless of return code, preserves a
    structured ``ok=false`` error, records spec/script/stderr/result hashes, and
    writes ``advstats.R``, ``stderr.log`` and ``result.json`` into ``out_dir``.
    Callers must still write the ``research.advstats`` ledger entry (see
    :func:`ledger_entry`) on both success and failure paths.
    """
    workspace_path = Path(workspace)
    result_path = workspace_path / RESULT_FILENAME
    raw_text, read_error = _read_bounded_result_text(
        result_path, workspace=workspace_path
    )
    payload_text = raw_text or ""
    payload: dict[str, Any] | None
    if raw_text is not None:
        payload, read_error = parse_result_text(raw_text)
    else:
        payload = None
    if result_error:
        read_error = result_error
    summary = summarize_run(
        payload,
        method=method,
        returncode=returncode,
        stderr=stderr,
        result_error=read_error,
    )
    summary["task_id"] = task_id
    summary.update(
        artifact_hashes(
            spec=params,
            script=script,
            stderr=stderr,
            payload_text=payload_text,
            image=image,
        )
    )
    summary["image"] = image
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(out_path / "advstats.R", script)
    _atomic_write_text(out_path / "stderr.log", stderr)
    _atomic_write_text(
        out_path / RESULT_FILENAME,
        json.dumps(
            _sanitize_json_value(summary),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        + "\n",
    )
    return summary


def ledger_entry(
    summary: dict[str, Any], *, result_path: str | Path
) -> dict[str, Any]:
    """Build the ``research.advstats`` ledger payload for success or failure."""
    entry: dict[str, Any] = {
        "task_id": summary.get("task_id", ""),
        "method": summary.get("method", ""),
        "ok": bool(summary.get("ok", False)),
        "script_sha256": summary.get("script_sha256", ""),
        "spec_sha256": summary.get("spec_sha256", ""),
        "stderr_sha256": summary.get("stderr_sha256", ""),
        "result_sha256": summary.get("result_sha256", ""),
        "image": summary.get("image", ""),
        "returncode": summary.get("returncode"),
        "result": str(result_path),
    }
    if not entry["ok"] and summary.get("error"):
        entry["error"] = str(summary["error"])
    return entry
