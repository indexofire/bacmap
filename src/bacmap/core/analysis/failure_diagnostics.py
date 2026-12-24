"""Pipeline failure diagnostics — parse Snakemake errors and suggest fixes.

Usage:
    from bacmap.core.analysis.failure_diagnostics import diagnose
    result = diagnose(stderr_text)
    print(result.summary)
    print(result.suggested_fix)
"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bacmap.config import DEPLOYED_WORKFLOWS_DIR, WORKFLOW_LOG_DIR

MAX_LOG_BYTES = 2 * 1024 * 1024


class LogAccessError(ValueError):
    """A requested diagnostic input is outside the server-controlled log roots."""


@dataclass
class Diagnosis:
    error_type: str = "unknown"
    rule_name: str = ""
    details: str = ""
    suggested_fix: str = ""
    severity: str = "medium"
    recovery_commands: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        parts = [f"[{self.error_type}]"]
        if self.rule_name:
            parts.append(f"rule={self.rule_name}")
        if self.details:
            parts.append(self.details[:120])
        return " | ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": self.error_type,
            "rule_name": self.rule_name,
            "details": self.details,
            "suggested_fix": self.suggested_fix,
            "severity": self.severity,
            "recovery_commands": self.recovery_commands,
            "summary": self.summary,
        }


_PATTERNS: list[tuple[str, re.Pattern[str], str, str, list[str]]] = [
    (
        "sandbox_unavailable",
        re.compile(r"no apptainer|no podman|沙箱(?:启动)?失败|sandbox unavailable", re.I),
        "找不到可用的沙箱后端（Apptainer/Podman）",
        "安装 Apptainer 或 Podman 后重试；直通模式仅用于受控开发",
        ["pixi global install podman"],
    ),
    (
        "lock",
        re.compile(r"Directory cannot be locked|Error locking directory|lock.*exist", re.I),
        "Snakemake 工作目录被锁定，可能由前一次中断的运行留下",
        "解锁工作目录后重试（路径按 BACMAP_HOME 解析，ADR-03）",
        ['snakemake --unlock -d "$BACMAP_HOME/workflows/bacmap"'],
    ),
    (
        "missing_input",
        re.compile(r"MissingInputException|Missing input files", re.I),
        "缺少输入文件，可能 FASTQ 路径错误或文件未下载",
        "检查 samples.tsv 中的路径，确保 FASTQ 文件存在",
        [
            'cat "$BACMAP_HOME/workflows/bacmap/config/samples.tsv"',
            'ls "$BACMAP_HOME/gs"',
        ],
    ),
    (
        "oom",
        re.compile(
            r"ChildIOException|signal 9|SIGKILL|out of memory"
            r"|Cannot allocate memory|MemoryError",
            re.I,
        ),
        "内存不足（OOM），组装或比对步骤消耗过多 RAM",
        "降低 config.yaml 的 cores/threads 后重试（避免与本地模型争内存）",
        ["bacmap task submit --type analyze --samples <ID>"],
    ),
    (
        "missing_tool",
        re.compile(
            r"command not found|No such file or directory.*\.pixi"
            r"|not installed|executable not found",
            re.I,
        ),
        "生信工具未安装或不在 PATH 中",
        "运行 pixi install 安装工具链",
        ["pixi install", "which fastp shovill blastn gspec bakta quast.py"],
    ),
    (
        "missing_db",
        re.compile(
            r"Database.*error|No volumes were created|database.*not found"
            r"|\.nhr|\.phr.*not found",
            re.I,
        ),
        "BLAST 数据库索引缺失或损坏",
        "重建数据库索引",
        ["makeblastdb -in data/reference/<db>.fasta -dbtype nucl -out data/reference/<db>"],
    ),
    (
        "timeout",
        re.compile(r"TimeoutExpired|timed out", re.I),
        "管线执行超时（可能卡在 I/O 或死锁）",
        "检查是否有僵尸进程，或增加超时时间",
        [
            "ps aux | grep -E 'bwa|samtools|blast' | grep -v grep",
            'snakemake --unlock -d "$BACMAP_HOME/workflows/bacmap"',
        ],
    ),
    (
        "disk_full",
        re.compile(r"No space left on device|disk full|ENOSPC", re.I),
        "磁盘空间不足",
        "清理临时文件或更换更大磁盘",
        ["df -h", 'rm -rf "$BACMAP_HOME/workflows/bacmap/.snakemake/tmp"/*'],
    ),
    (
        "permission",
        re.compile(r"Permission denied|Operation not permitted", re.I),
        "文件权限不足",
        "检查文件/目录权限",
        ["ls -la <path>", 'chmod -R u+rwX "$BACMAP_HOME/results"'],
    ),
    (
        "snakemake_v8",
        re.compile(r"TypeError.*snakefile|AttributeError.*dag|version.*8.*incompatible", re.I),
        "Snakemake 版本不兼容（本仓库锁定 9.27.*，见 ADR-05）",
        "运行 pixi install 按 pixi.lock 恢复锁定版本",
        ["pixi install"],
    ),
]

_RULE_RE = re.compile(r"(?:Error in rule|rule)\s+(\w+)[:\s]", re.I)
_EXIT_RE = re.compile(r"non-zero exit status (\d+)")
_FILE_RE = re.compile(r"(?:Missing|Could not find|No such file).*?(/[^\s,]+)", re.I)


def diagnose(stderr: str) -> Diagnosis:
    """Parse Snakemake stderr and return a structured diagnosis."""
    if not stderr or not stderr.strip():
        return Diagnosis(
            error_type="empty",
            details="No stderr output captured",
            suggested_fix="Check .snakemake/log/ manually",
            severity="low",
        )

    result = Diagnosis()

    for err_type, pattern, details, fix, commands in _PATTERNS:
        m = pattern.search(stderr)
        if m:
            result.error_type = err_type
            result.details = details
            result.suggested_fix = fix
            result.recovery_commands = commands
            break

    rule_m = _RULE_RE.search(stderr)
    if rule_m:
        result.rule_name = rule_m.group(1)

    exit_m = _EXIT_RE.search(stderr)
    if exit_m:
        result.details = f"{result.details}; exit code {exit_m.group(1)}".strip("; ")

    file_m = _FILE_RE.search(stderr)
    if file_m and result.error_type == "missing_input":
        result.details = f"{result.details}; missing file: {file_m.group(1)}"

    if result.error_type in ("oom", "disk_full"):
        result.severity = "critical"
    elif result.error_type in ("lock", "missing_tool", "missing_db"):
        result.severity = "high"
    elif result.error_type == "unknown":
        last_lines = stderr.strip().split("\n")[-3:]
        tail = "; ".join(ln.strip() for ln in last_lines if ln.strip())[:300]
        result.details = f"{result.details}; {tail}" if result.details else tail

    return result


_ABS_PATH_RE = re.compile(r"(?<![\w$])/(?:[^\s,;|]+)")
_UNKNOWN_LOG_DETAILS = "Unrecognized Snakemake error (inspect the workflow log locally)"


def redact_diagnosis_paths(text: str) -> str:
    """Remove absolute host paths from a diagnosis detail string."""
    return _ABS_PATH_RE.sub("<path>", text)


def _workflow_log_roots(extra_root: Path | None = None) -> list[Path]:
    roots: list[Path] = []
    candidates = [Path(WORKFLOW_LOG_DIR), Path(DEPLOYED_WORKFLOWS_DIR) / ".snakemake" / "log"]
    if extra_root is not None:
        candidates.append(Path(extra_root) / ".snakemake" / "log")
    for raw in candidates:
        try:
            resolved = raw.expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _is_safe_log_file(path: Path) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or path.is_symlink():
        return False
    return st.st_size <= MAX_LOG_BYTES


def _latest_log_in(directory: Path) -> Path | None:
    try:
        if not directory.is_dir():
            return None
        candidates = [
            p
            for p in directory.glob("*.snakemake.log")
            if _is_safe_log_file(p)
        ]
    except OSError:
        return None
    if not candidates:
        return None
    try:
        return max(candidates, key=lambda p: (p.stat().st_mtime_ns, p.name))
    except OSError:
        return candidates[-1]


def _resolve_log_file(
    log_path: str | None, *, extra_root: Path | None = None
) -> Path | None:
    """Resolve a caller path to a regular log file under a server log root.

    ``None``/empty selects the latest Snakemake log across the configured
    server roots. An explicit directory under a root selects the latest log
    inside it. Anything outside the roots, symlinks, non-regular files, and
    oversized files are rejected with ``LogAccessError``.
    """
    roots = _workflow_log_roots(extra_root)
    raw_text = str(log_path).strip() if log_path is not None else ""
    if not raw_text:
        # Default reads only the configured workflow log root; the deployed
        # workflow's legacy .snakemake/log remains reachable by explicit path.
        if not roots:
            return None
        return _latest_log_in(roots[0])

    try:
        raw = Path(raw_text).expanduser()
        resolved = raw.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise LogAccessError("log_path is not a valid workflow log path") from exc
    allowed_root: Path | None = None
    for root in roots:
        if resolved == root or resolved.is_relative_to(root):
            allowed_root = root
            break
    if allowed_root is None:
        raise LogAccessError(
            "log_path must point to a Snakemake log inside the server "
            "workflow log directory"
        )
    if not resolved.exists():
        return None
    if resolved.is_dir():
        return _latest_log_in(resolved)
    if raw.is_symlink():
        raise LogAccessError("log_path must not be a symlink")
    try:
        st = resolved.stat()
    except OSError as exc:
        raise LogAccessError(f"cannot access workflow log: {type(exc).__name__}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise LogAccessError("log_path must be a regular file")
    if st.st_size > MAX_LOG_BYTES:
        raise LogAccessError(f"workflow log exceeds {MAX_LOG_BYTES} bytes")
    return resolved


def _read_log_text(path: Path) -> str:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_LOG_BYTES + 1)
    except OSError as exc:
        raise LogAccessError(f"cannot read workflow log: {type(exc).__name__}") from exc
    if len(data) > MAX_LOG_BYTES:
        raise LogAccessError(f"workflow log exceeds {MAX_LOG_BYTES} bytes")
    return data.decode("utf-8", errors="replace")


def diagnose_from_log(
    log_path: str | None = None, *, extra_root: Path | None = None
) -> Diagnosis:
    """Diagnose the latest (or a named) server-controlled Snakemake log.

    Inputs are confined to the configured ``WORKFLOW_LOG_DIR`` (and the
    deployed workflow's ``.snakemake/log``) with regular-file/size checks.
    """
    p = _resolve_log_file(log_path, extra_root=extra_root)
    if p is None:
        return Diagnosis(
            error_type="no_log",
            details="No Snakemake log file found",
            severity="low",
        )

    text = _read_log_text(p)
    error_lines = [
        ln
        for ln in text.split("\n")
        if (
            any(kw in ln.lower() for kw in ("error", "exception", "failed", "traceback"))
            or any(pattern.search(ln) for _, pattern, _, _, _ in _PATTERNS)
            or _EXIT_RE.search(ln)
        )
    ]

    if not error_lines:
        return Diagnosis(
            error_type="no_error",
            details="Log file exists but no errors found",
            severity="low",
        )

    result = diagnose("\n".join(error_lines))
    if result.error_type == "unknown":
        result.details = _UNKNOWN_LOG_DETAILS
    else:
        result.details = redact_diagnosis_paths(result.details)
    return result
