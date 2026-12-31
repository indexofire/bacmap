"""External-CLI tool handlers.

Covers bio_blast, bio_align, bio_samtools, bio_variant. These detect the
binary at call time and return a clear error JSON if missing — never raise.
All handlers return JSON strings. Errors are {"error": "..."}.
"""

from __future__ import annotations

import contextlib
import gzip
import inspect
import json
import math
import os
import re
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ._common import (
    _PIXI_ENV,
    _resolve_path,
    _run_cmd,
    _validate_input_file,
    _validate_output_file,
    _which_or_error,
    logger,
    tool_handler,
)

_DISALLOWED_CLI_FLAGS = frozenset(
    {
        "-o",
        "--output",
        "--output-file",
        "--unoutput",
        "--output-unselected",
        "--save-counts",
        "-T",
        "--reference",
        "-S",
        "--samples-file",
        "-f",
        "--fasta-ref",
        "-R",
        "--read-group-file",
        "-H",
        "-h",
        "--header-lines",
        "--region-file",
        "--regions-file",
        "--targets-file",
        "--annotations",
        "-a",
        "-U",
        "--uncompressed-out",
        "-M",
        "--mask-file",
        "-c",
        "--chain",
        "-m",
        "--mask",
        "-L",
        "--target-file",
        "-t",
        "--fai-reference",
        "--write-index",
        "-W",
        "-b",
        "--bam-list",
        "--file-list",
        "-G",
        "--read-groups",
        "--rename-chrs",
        "--rename-annots",
        "-N",
        "--qname-file",
        "-D",
        "--tag-file",
        "-X",
        "--customized-index",
        "-C",
        "--columns-file",
        "-v",
        "--vcf-list",
        "-I",
        "-d",
        "--split-prefix",
        "--junc-bed",
        "--alt",
        "--output-fmt-option",
        "--input-fmt-option",
    }
)
_DISALLOWED_LONG_FLAGS = frozenset(
    flag for flag in _DISALLOWED_CLI_FLAGS if flag.startswith("--")
)
_SAFE_LONG_EXACT = frozenset(
    {
        "--regions",
        "--targets",
        "--samples",
        "--header-line",
        "--output-type",
        "--output-fmt",
        "--read-group",
        "--bam",
        "--cram",
        "--count",
        "--mask-with",
        "--mask-overlap",
        "--no-header",
    }
)
_DISALLOWED_SHORT_LETTERS = frozenset("oTSfRHhaUMcmLtbGNDXCWvIdj")
_ALLOWED_BLAST_PROGRAMS = frozenset({"blastn", "blastp", "blastx", "tblastn", "tblastx"})
_URI_SCHEME_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://|(?:file|data):)", re.IGNORECASE)
_BCFTOOLS_AT_FILE_RE = re.compile(r"(?:^|[=!(,~\s])@")


def _looks_like_file_path(val: str) -> bool:
    """Return True if a CLI arg value looks like a filesystem path, URI, or existing file."""
    if not val:
        return False
    if _URI_SCHEME_RE.match(val) or "://" in val:
        return True
    if val.startswith(("/", "~", "./", "../", "^/", "^~", "^./", "^../")) or val in {
        ".",
        "..",
        "~",
    }:
        return True
    if ".." in val.replace("\\", "/").split("/"):
        return True
    candidate = val[1:] if val.startswith("^") else val
    if _URI_SCHEME_RE.match(candidate):
        return True
    if ":" in candidate:
        _prefix, _, suffix = candidate.partition(":")
        if suffix.startswith(("/", "~", "./", "../")) or _URI_SCHEME_RE.match(suffix):
            return True
    try:
        return os.path.exists(os.path.expanduser(candidate))
    except OSError:
        return False


def _check_safe_option_token(tok: str, label: str) -> tuple[bool, str]:
    """Validate an option token (``-x`` / ``--long[=val]``); return ``(expects_next_arg, err)``."""
    head, sep, eq_val = tok.partition("=")
    if head in _DISALLOWED_CLI_FLAGS:
        return False, f"Disallowed flag in {label}: {tok!r}"
    if head.startswith("--"):
        if (
            len(head) >= 3
            and head not in _SAFE_LONG_EXACT
            and any(dis.startswith(head) for dis in _DISALLOWED_LONG_FLAGS)
        ):
            return False, f"Disallowed flag prefix in {label}: {tok!r}"
    elif len(head) > 1 and any(ch in _DISALLOWED_SHORT_LETTERS for ch in head[1:]):
        return False, f"Disallowed flag in {label}: {tok!r}"
    if sep and _looks_like_file_path(eq_val):
        return False, f"Disallowed path value in {label}: {tok!r}"
    return not sep, ""


def _parse_safe_args(raw: str, label: str = "extra_args") -> tuple[list[str] | None, str]:
    """Split CLI extra_args/flags via shlex and reject path/URI/output override flags."""
    if not raw or not str(raw).strip():
        return [], ""
    try:
        tokens = shlex.split(str(raw))
    except ValueError as exc:
        return None, f"Invalid {label}: {exc}"
    prev_was_option = False
    for idx, tok in enumerate(tokens):
        if tok == "--":
            return None, f"Disallowed option terminator in {label}: {tok!r}"
        lower_tok = tok.lower()
        if lower_tok.startswith("reference=") or ",reference=" in lower_tok:
            return None, f"Disallowed flag in {label}: {tok!r}"
        if "://" in tok or _URI_SCHEME_RE.match(tok):
            return None, f"Disallowed URI argument in {label}: {tok!r}"
        if _BCFTOOLS_AT_FILE_RE.search(tok):
            return None, f"Disallowed file reference ('@') in {label}: {tok!r}"
        if tok.startswith("-"):
            prev_was_option, opt_err = _check_safe_option_token(tok, label)
            if opt_err:
                return None, opt_err
        else:
            if idx == 0 or not prev_was_option:
                return None, f"Disallowed positional argument in {label}: {tok!r}"
            if _looks_like_file_path(tok):
                return None, f"Disallowed path argument in {label}: {tok!r}"
            prev_was_option = False
    return tokens, ""


def _validate_region(raw: object) -> tuple[str | None, str]:
    """Validate a samtools genomic region string (must not inject CLI options)."""
    if raw is None:
        return "", ""
    region = str(raw).strip()
    if not region:
        return "", ""
    if any(ord(ch) < 32 for ch in region):
        return None, "Invalid region: control characters are not allowed"
    if region.startswith("-") or any(part.startswith("-") for part in region.split()):
        return None, f"Invalid region (option-like token rejected): {region!r}"
    return region, ""


def _run_cmd_full(cmd: list[str], timeout: int = 3600) -> dict[str, Any]:
    """Invoke ``_run_cmd`` without 8 KB stdout truncation (compatible with 2-arg test stubs)."""
    sig = inspect.signature(_run_cmd)
    if "max_stdout" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    ):
        return _run_cmd(cmd, timeout=timeout, max_stdout=None)
    return _run_cmd(cmd, timeout=timeout)


def _decode_stderr(stderr: Any) -> str:
    if isinstance(stderr, bytes):
        return stderr.decode(errors="replace")
    return str(stderr or "")


@tool_handler
def blast(args: dict[str, Any], **kwargs: Any) -> str:
    mode = args.get("mode", "local")
    query = args.get("query", "")
    if not query:
        return json.dumps({"error": "Provide 'query'."})

    program = str(args.get("program") or "blastn")
    if program not in _ALLOWED_BLAST_PROGRAMS:
        return json.dumps(
            {
                "error": (
                    f"Unsupported BLAST program: {program!r}. "
                    f"Allowed: {', '.join(sorted(_ALLOWED_BLAST_PROGRAMS))}."
                )
            }
        )
    raw_evalue = args.get("expect")
    if raw_evalue is None:
        evalue = 10.0
    elif isinstance(raw_evalue, bool):
        return json.dumps({"error": "Invalid 'expect': must be a non-negative number."})
    else:
        try:
            evalue = float(raw_evalue)
        except (TypeError, ValueError):
            return json.dumps({"error": "Invalid 'expect': must be a non-negative number."})
        if not math.isfinite(evalue) or evalue < 0:
            return json.dumps({"error": "Invalid 'expect': must be a non-negative number."})

    raw_max_hits = args.get("max_hits")
    if raw_max_hits is None:
        max_hits = 10
    elif isinstance(raw_max_hits, bool):
        return json.dumps({"error": "Invalid 'max_hits': must be an integer >= 1."})
    else:
        try:
            max_hits = int(raw_max_hits)
        except (TypeError, ValueError):
            return json.dumps({"error": "Invalid 'max_hits': must be an integer >= 1."})
        if max_hits < 1:
            return json.dumps({"error": "Invalid 'max_hits': must be an integer >= 1."})

    out_file = args.get("output_file")

    if mode == "remote":
        # ADR-16 / C2：序列数据（D3）不得离开本地网络；NCBI BLAST 会把
        # query 序列直接发往公网端点，因此 fail-closed 拒绝并提供本地替代。
        return json.dumps(
            {
                "error": (
                    "remote BLAST is disabled: sequence data (D3) must not leave the "
                    "local network (ADR-16). Use mode='local' with a local subject "
                    "FASTA database, or run NCBI BLAST manually on a networked workstation."
                )
            }
        )
    if mode == "local":
        return _blast_local(
            query,
            args.get("query_is_file", False),
            program,
            args.get("database", ""),
            evalue,
            max_hits,
            out_file,
        )
    return json.dumps({"error": f"Unknown mode: {mode}"})


def _parse_blast_outfmt6(stdout: str) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for line in stdout.strip().split("\n"):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 12:
            hits.append(
                {
                    "query": parts[0],
                    "subject": parts[1],
                    "identity_pct": float(parts[2]),
                    "align_length": int(parts[3]),
                    "e_value": float(parts[10]),
                    "bit_score": float(parts[11]),
                }
            )
    return hits


def _ensure_blast_db(
    makedb: str, subj_path: str, program: str
) -> tuple[str | None, dict[str, Any] | None]:
    dbtype = "nucl" if program in ("blastn", "tblastn", "tblastx") else "prot"
    expected_db_files = (
        (".nhr", ".nin", ".nsq") if dbtype == "nucl" else (".phr", ".pin", ".psq")
    )
    db_prefix = subj_path + ".blastdb"
    existing_db_paths = [
        db_prefix + ext for ext in expected_db_files if os.path.exists(db_prefix + ext)
    ]
    needs_build = not existing_db_paths
    if not needs_build:
        try:
            subj_mtime = os.path.getmtime(subj_path)
            db_mtime = max(os.path.getmtime(p) for p in existing_db_paths)
            needs_build = subj_mtime > db_mtime
        except OSError:
            needs_build = True
    if needs_build:
        r = _run_cmd([makedb, "-in", subj_path, "-dbtype", dbtype, "-out", db_prefix])
        if r["returncode"] != 0:
            return None, {"error": "makeblastdb failed", "stderr": r["stderr"]}
    return db_prefix, None


def _write_temp_blast_query(query: str) -> str:
    """Write a raw sequence or FASTA string to a temporary FASTA file and return its path."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".fa", delete=False) as tf:
        stripped = query.lstrip()
        if stripped.startswith(">"):
            tf.write(stripped if stripped.endswith("\n") else f"{stripped}\n")
        else:
            tf.write(f">query\n{query}\n")
        return tf.name


def _blast_local(
    query: str,
    is_file: bool,
    program: str,
    subject: str,
    evalue: float,
    max_hits: int,
    out_file: str | None,
) -> str:
    if not subject:
        return json.dumps({"error": "Local BLAST needs 'database' (subject FASTA)."})
    blast_bin = _which_or_error(program)
    if not blast_bin:
        return json.dumps(
            {"error": f"{program} not found. Install blast+ (e.g. apt install ncbi-blast+)."}
        )
    makedb = _which_or_error("makeblastdb")
    if not makedb:
        return json.dumps({"error": "makeblastdb not found. Install blast+."})

    subj_resolved, subj_err = _validate_input_file(subject, not_found_label="Database")
    if subj_resolved is None:
        return json.dumps({"error": subj_err})
    out_resolved: Path | None = None
    if out_file:
        out_resolved, out_err = _validate_output_file(str(out_file), label="output_file")
        if out_resolved is None:
            return json.dumps({"error": out_err})

    db_prefix, db_err = _ensure_blast_db(makedb, str(subj_resolved), program)
    if db_prefix is None:
        return json.dumps(db_err)

    query_path: str | None = None
    if is_file:
        q_resolved, q_err = _validate_input_file(query, not_found_label="Query file")
        if q_resolved is None:
            return json.dumps({"error": q_err})
        query_path = str(q_resolved)
    tmp_path: str | None = None
    if not query_path:
        tmp_path = _write_temp_blast_query(query)
        query_path = tmp_path

    cmd = [
        blast_bin,
        "-query",
        query_path,
        "-db",
        db_prefix,
        "-evalue",
        str(evalue),
        "-max_target_seqs",
        str(max_hits),
        "-outfmt",
        "6",
    ]
    try:
        r = _run_cmd_full(cmd)
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError as exc:
                logger.warning("failed to remove temporary BLAST query %s: %s", tmp_path, exc)

    if r["returncode"] != 0:
        return json.dumps({"error": f"{program} failed", "stderr": r["stderr"]})

    hits = _parse_blast_outfmt6(r["stdout"])
    if out_resolved is not None:
        out_resolved.parent.mkdir(parents=True, exist_ok=True)
        out_resolved.write_text(r["stdout"], encoding="utf-8")

    return json.dumps(
        {
            "mode": "local",
            "program": program,
            "subject": subject,
            "hit_count": len(hits),
            "hits": hits[:50],
        },
        indent=2,
    )


# ---------------------------------------------------------------------------
# bio_align — BWA / minimap2 / STAR wrapper
# ---------------------------------------------------------------------------


@tool_handler
def align(args: dict[str, Any], **kwargs: Any) -> str:
    aligner = args.get("aligner", "")
    ref = args.get("reference", "")
    reads = args.get("reads", [])
    out_bam = args.get("output_bam", "")
    extra = str(args.get("extra_args") or "")

    if not ref or not reads:
        return json.dumps({"error": "Need 'reference' and 'reads'."})
    ref_resolved, ref_err = _validate_input_file(ref, not_found_label="Reference")
    if ref_resolved is None:
        return json.dumps({"error": ref_err})
    ref_path = str(ref_resolved)
    if not out_bam:
        return json.dumps({"error": "Need 'output_bam'."})
    out_bam_resolved, out_bam_err = _validate_output_file(out_bam, label="output_bam")
    if out_bam_resolved is None:
        return json.dumps({"error": out_bam_err})
    out_bam = str(out_bam_resolved)

    if aligner == "star":
        return json.dumps(
            {
                "error": "STAR alignment is complex (requires a genome index directory). "
                "Use the terminal tool to run STAR directly with appropriate --genomeDir.",
                "reference": ref_path,
                "reads": reads,
            }
        )

    read_args: list[str] = []
    for r_item in reads:
        r_resolved, r_err = _validate_input_file(str(r_item), not_found_label="Read file")
        if r_resolved is None:
            return json.dumps({"error": r_err})
        read_args.append(str(r_resolved))
    extra_tokens, extra_err = _parse_safe_args(str(extra), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})

    mode = aligner if aligner in ("bwa-mem", "bwa", "minimap2") else "auto"
    mapper_kwargs = {}
    if extra:
        mapper_kwargs["extra_args"] = extra
    if aligner == "minimap2" and args.get("preset"):
        mapper_kwargs["preset"] = args["preset"]
    if args.get("read_type"):
        mapper_kwargs["read_type"] = args["read_type"]

    try:
        from bacmap.core.engine import ReadMapper

        result = ReadMapper.map(
            reads=read_args,
            reference=ref_path,
            out_bam=out_bam,
            mode=mode,
            **mapper_kwargs,
        )
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        logger.exception("align failed")
        return json.dumps({"error": f"Alignment failed: {e}"})


# ---------------------------------------------------------------------------
# bio_samtools — wrapper for common samtools operations
# ---------------------------------------------------------------------------


def _samtools_build_cmd(
    op: str,
    args: dict[str, Any],
    inp_path: str,
    output_path: str | None,
    *,
    flags_tokens: list[str] | None = None,
    extra_tokens: list[str] | None = None,
    ref_path: str = "",
) -> list[str] | None:
    """按 operation 构造 samtools 命令行；需要但缺少必要参数时返回 None。"""
    region = args.get("region", "")
    cmd: list[str] = ["samtools"]

    if op == "sort":
        cmd += ["sort", "-@", str(os.cpu_count() or 4)]
        if extra_tokens:
            cmd += extra_tokens
        cmd += ["-o", output_path or "", inp_path]
    elif op == "index":
        cmd += ["index", inp_path]
    elif op == "view":
        cmd += ["view"]
        if flags_tokens:
            cmd += flags_tokens
        if extra_tokens:
            cmd += extra_tokens
        if output_path:
            cmd += ["-o", output_path]
        cmd += ["--", inp_path]
        if region:
            cmd.append(region)
    elif op == "depth":
        cmd += ["depth"]
        if region:
            cmd += ["-r", region]
        cmd += [inp_path]
    elif op in ("faidx", "fasta_index"):
        cmd += ["faidx", inp_path]
    else:  # flagstat / idxstats / mpileup（参数已前置校验）
        if op == "mpileup":
            eff_ref = ref_path or _resolve_path(args.get("reference", ""))
            cmd += ["mpileup", "-f", eff_ref, "-o", output_path or "", inp_path]
        else:
            cmd += [op, inp_path]  # flagstat / idxstats
    return cmd


def _validate_samtools_paths(
    op: str, args: dict[str, Any], inp: str
) -> tuple[tuple[str, str | None, str] | None, str]:
    inp_resolved, inp_err = _validate_input_file(inp, not_found_label="Input")
    if inp_resolved is None:
        return None, inp_err
    output = args.get("output")
    output_path: str | None = None
    if output:
        out_resolved, out_err = _validate_output_file(str(output), label="output")
        if out_resolved is None:
            return None, out_err
        output_path = str(out_resolved)
    if op in ("sort", "mpileup") and not output_path:
        return None, f"{op} needs 'output'."
    ref_path = ""
    if op == "mpileup":
        if not args.get("reference"):
            return None, "mpileup needs 'reference' FASTA."
        ref_resolved, ref_err = _validate_input_file(
            str(args.get("reference", "")), not_found_label="Reference"
        )
        if ref_resolved is None:
            return None, ref_err
        ref_path = str(ref_resolved)
    return (str(inp_resolved), output_path, ref_path), ""


@tool_handler
def samtools_op(args: dict[str, Any], **kwargs: Any) -> str:
    op = args.get("operation", "")
    inp = args.get("input", "")
    if not op or not inp:
        return json.dumps({"error": "Need 'operation' and 'input'."})
    if not _which_or_error("samtools"):
        return json.dumps(
            {"error": "samtools not found. Install: conda install -c bioconda samtools"}
        )
    paths, path_err = _validate_samtools_paths(op, args, inp)
    if paths is None:
        return json.dumps({"error": path_err})
    inp_path, output_path, ref_path = paths
    if op not in (
        "sort", "index", "view", "depth", "flagstat", "idxstats", "mpileup",
        "faidx", "fasta_index",
    ):
        return json.dumps({"error": f"Unknown operation: {op}"})

    flags_tokens, flags_err = _parse_safe_args(str(args.get("flags", "") or ""), "flags")
    if flags_tokens is None:
        return json.dumps({"error": flags_err})
    extra_tokens, extra_err = _parse_safe_args(str(args.get("extra_args", "") or ""), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})
    clean_region, region_err = _validate_region(args.get("region"))
    if clean_region is None:
        return json.dumps({"error": region_err})
    if clean_region != args.get("region", ""):
        args = {**args, "region": clean_region}

    cmd = (
        _samtools_build_cmd(
            op,
            args,
            inp_path,
            output_path,
            flags_tokens=flags_tokens,
            extra_tokens=extra_tokens,
            ref_path=ref_path,
        )
        or []
    )
    output = args.get("output")
    r = _run_cmd_full(cmd)
    if r["returncode"] != 0:
        return json.dumps({"error": f"samtools {op} failed", "stderr": r["stderr"]})

    result: dict[str, Any] = {
        "operation": op,
        "input": inp,
        "output": output,
        "returncode": r["returncode"],
    }
    if r["stdout"].strip():
        # Truncate large stdout
        lines = r["stdout"].strip().split("\n")
        result["stdout"] = "\n".join(lines[:100])
        result["stdout_lines"] = len(lines)
    if r["stderr"].strip():
        result["stderr_tail"] = r["stderr"].strip().split("\n")[-3:]
    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# bio_variant — variant calling / manipulation
# ---------------------------------------------------------------------------


@tool_handler
def variant(args: dict[str, Any], **kwargs: Any) -> str:
    op = args.get("operation", "")
    inp = args.get("input", "")
    if not op:
        return json.dumps({"error": "Need 'operation'."})

    if op == "mpileup_call":
        return _var_mpileup_call(inp, args)
    if op == "filter":
        return _var_filter(inp, args)
    if op == "query":
        return _var_query(inp, args)
    if op == "annotate":
        return _var_annotate(inp, args)
    if op == "consensus":
        return _var_consensus(inp, args)
    return json.dumps({"error": f"Unknown operation: {op}"})


def _ensure_mpileup_indexes(ref_path: str, inp_path: str) -> str | None:
    if not os.path.exists(ref_path + ".fai"):
        idx = subprocess.run(
            ["samtools", "faidx", ref_path],
            capture_output=True,
            timeout=120,
            env=_PIXI_ENV,
        )
        if idx.returncode != 0:
            return json.dumps(
                {
                    "error": "bcftools mpileup/call failed: samtools faidx failed",
                    "stderr": _decode_stderr(idx.stderr)[-2000:],
                }
            )
    if not os.path.exists(inp_path + ".bai"):
        idx = subprocess.run(
            ["samtools", "index", inp_path],
            capture_output=True,
            timeout=120,
            env=_PIXI_ENV,
        )
        if idx.returncode != 0:
            return json.dumps(
                {
                    "error": "bcftools mpileup/call failed: samtools index failed",
                    "stderr": _decode_stderr(idx.stderr)[-2000:],
                }
            )
    return None


def _run_mpileup_pipe(
    mpileup_cmd: list[str], call_cmd: list[str], out_resolved: Path
) -> str | None:
    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_out = tempfile.mkstemp(
        prefix=f".{out_resolved.name}.", dir=str(out_resolved.parent)
    )
    fd_owned = True
    try:
        with tempfile.TemporaryFile() as mpileup_err:
            p1 = subprocess.Popen(
                mpileup_cmd,
                stdout=subprocess.PIPE,
                stderr=mpileup_err,
                env=_PIXI_ENV,
            )
            if p1.stdout is None:  # pragma: no cover — stdout=PIPE 保证非空
                raise RuntimeError("mpileup stdout pipe not established")
            try:
                if out_resolved.is_dir():
                    raise IsADirectoryError(f"Output path is a directory: {out_resolved}")
                out_handle = os.fdopen(fd, "wb")
                fd_owned = False
                with out_handle as f:
                    p2 = subprocess.run(
                        call_cmd,
                        stdin=p1.stdout,
                        stdout=f,
                        stderr=subprocess.PIPE,
                        timeout=600,
                        env=_PIXI_ENV,
                    )
            except subprocess.TimeoutExpired:
                p1.kill()
                p1.wait()
                return json.dumps({"error": "bcftools call timed out (600s)"})
            except BaseException:
                p1.kill()
                p1.wait()
                raise
            finally:
                p1.stdout.close()

            if p2.returncode != 0 and hasattr(p1, "poll") and p1.poll() is None:
                if hasattr(p1, "terminate"):
                    p1.terminate()
                else:
                    p1.kill()
            wait_sig = inspect.signature(p1.wait)
            accepts_timeout = "timeout" in wait_sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in wait_sig.parameters.values()
            )
            try:
                rc1 = (
                    p1.wait(timeout=600 if p2.returncode == 0 else 5.0)
                    if accepts_timeout
                    else p1.wait()
                )
            except subprocess.TimeoutExpired:
                p1.kill()
                p1.wait()
                if p2.returncode == 0:
                    return json.dumps({"error": "bcftools mpileup timed out (600s)"})
                rc1 = -9
            mpileup_err.seek(0)
            err = mpileup_err.read().decode(errors="replace") + _decode_stderr(p2.stderr)

        if rc1 != 0 or p2.returncode != 0:
            return json.dumps({"error": "bcftools mpileup/call failed", "stderr": err[-2000:]})
        os.replace(tmp_out, str(out_resolved))
        tmp_out = ""
    finally:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp_out:
            with contextlib.suppress(OSError):
                os.unlink(tmp_out)
    return None


def _var_mpileup_call(inp: str, args: dict[str, Any]) -> str:
    if not _which_or_error("bcftools"):
        return json.dumps(
            {"error": "bcftools not found. Install: conda install -c bioconda bcftools"}
        )
    if not _which_or_error("samtools"):
        return json.dumps({"error": "samtools not found."})

    ref = args.get("reference", "")
    if not ref:
        return json.dumps({"error": "mpileup_call needs 'reference' FASTA."})
    output = args.get("output")
    if not output:
        return json.dumps({"error": "Need 'output' VCF path."})
    inp_resolved, inp_err = _validate_input_file(inp, not_found_label="BAM")
    if inp_resolved is None:
        return json.dumps({"error": inp_err})
    ref_resolved, ref_err = _validate_input_file(ref, not_found_label="Reference")
    if ref_resolved is None:
        return json.dumps({"error": ref_err})
    out_resolved, out_err = _validate_output_file(str(output), label="output")
    if out_resolved is None:
        if "is a directory" in out_err:
            out_resolved = Path(str(output)).expanduser().resolve()
        else:
            return json.dumps({"error": out_err})
    extra_tokens, extra_err = _parse_safe_args(str(args.get("extra_args", "") or ""), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})

    idx_err = _ensure_mpileup_indexes(str(ref_resolved), str(inp_resolved))
    if idx_err is not None:
        return idx_err

    mpileup_cmd = ["bcftools", "mpileup", "-f", str(ref_resolved), str(inp_resolved)]
    if extra_tokens:
        mpileup_cmd += extra_tokens
    pipe_err = _run_mpileup_pipe(mpileup_cmd, ["bcftools", "call", "-mv", "-Ov"], out_resolved)
    if pipe_err is not None:
        return pipe_err

    out_path = str(out_resolved)

    return json.dumps(
        {
            "operation": "mpileup_call",
            "input_bam": inp,
            "reference": ref,
            "output_vcf": out_path,
            "variant_count": _count_vcf_records(out_path),
        }
    )


def _var_filter(inp: str, args: dict[str, Any]) -> str:
    bcftools = _which_or_error("bcftools")
    if not bcftools:
        return json.dumps({"error": "bcftools not found."})
    inp_resolved, inp_err = _validate_input_file(inp, not_found_label="VCF")
    if inp_resolved is None:
        return json.dumps({"error": inp_err})
    inp_path = str(inp_resolved)
    output = args.get("output") or (inp_path + ".filtered.vcf")
    out_resolved, out_err = _validate_output_file(str(output), label="output")
    if out_resolved is None:
        return json.dumps({"error": out_err})
    out_path = str(out_resolved)
    expr = str(args.get("filter_expr") or "").strip()
    if not expr:
        return json.dumps({"error": "Need 'filter_expr' (e.g. 'QUAL>30 && DP>10')"})
    if _BCFTOOLS_AT_FILE_RE.search(expr):
        return json.dumps(
            {"error": f"Disallowed file reference ('@') in filter_expr: {expr!r}"}
        )
    extra_tokens, extra_err = _parse_safe_args(str(args.get("extra_args", "") or ""), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})

    cmd = ["bcftools", "filter", "-i", expr, "-o", out_path, inp_path]
    if extra_tokens:
        cmd += extra_tokens
    r = _run_cmd(cmd)
    if r["returncode"] != 0:
        return json.dumps({"error": "bcftools filter failed", "stderr": r["stderr"]})

    return json.dumps(
        {
            "operation": "filter",
            "input": inp,
            "output": out_path,
            "filter_expr": expr,
            "input_variants": _count_vcf_records(inp_path),
            "filtered_variants": _count_vcf_records(out_path),
        }
    )


def _var_query(inp: str, args: dict[str, Any]) -> str:
    bcftools = _which_or_error("bcftools")
    if not bcftools:
        return json.dumps({"error": "bcftools not found."})
    inp_resolved, inp_err = _validate_input_file(inp, not_found_label="VCF")
    if inp_resolved is None:
        return json.dumps({"error": inp_err})
    inp_path = str(inp_resolved)
    qfmt = args.get("query") or "%CHROM\\t%POS\\t%REF\\t%ALT\\t%QUAL\\n"
    extra_tokens, extra_err = _parse_safe_args(str(args.get("extra_args", "") or ""), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})

    cmd = ["bcftools", "query", "-f", qfmt, inp_path]
    if extra_tokens:
        cmd += extra_tokens
    r = _run_cmd_full(cmd)
    if r["returncode"] != 0:
        return json.dumps({"error": "bcftools query failed", "stderr": r["stderr"]})

    lines = r["stdout"].strip().split("\n") if r["stdout"].strip() else []
    return json.dumps(
        {
            "operation": "query",
            "input": inp,
            "format": qfmt,
            "record_count": len(lines),
            "results": lines[:200],
        }
    )


def _var_annotate(inp: str, args: dict[str, Any]) -> str:
    bcftools = _which_or_error("bcftools")
    if not bcftools:
        return json.dumps({"error": "bcftools not found."})
    inp_resolved, inp_err = _validate_input_file(inp, not_found_label="VCF")
    if inp_resolved is None:
        return json.dumps({"error": inp_err})
    inp_path = str(inp_resolved)
    output = args.get("output") or (inp_path + ".annotated.vcf")
    out_resolved, out_err = _validate_output_file(str(output), label="output")
    if out_resolved is None:
        return json.dumps({"error": out_err})
    out_path = str(out_resolved)
    extra_tokens, extra_err = _parse_safe_args(str(args.get("extra_args", "") or ""), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})

    cmd = ["bcftools", "annotate", "-o", out_path, inp_path]
    if extra_tokens:
        cmd += extra_tokens
    r = _run_cmd(cmd)
    if r["returncode"] != 0:
        return json.dumps({"error": "bcftools annotate failed", "stderr": r["stderr"]})

    return json.dumps(
        {
            "operation": "annotate",
            "input": inp,
            "output": out_path,
        }
    )


def _var_consensus(inp: str, args: dict[str, Any]) -> str:
    bcftools = _which_or_error("bcftools")
    if not bcftools:
        return json.dumps({"error": "bcftools not found."})
    ref = args.get("reference", "")
    if not ref:
        return json.dumps({"error": "consensus needs 'reference' FASTA."})
    output = args.get("output")
    if not output:
        return json.dumps({"error": "Need 'output' FASTA path."})
    inp_resolved, inp_err = _validate_input_file(inp, not_found_label="VCF")
    if inp_resolved is None:
        return json.dumps({"error": inp_err})
    inp_path = str(inp_resolved)
    ref_resolved, ref_err = _validate_input_file(ref, not_found_label="Reference")
    if ref_resolved is None:
        return json.dumps({"error": ref_err})
    ref_path = str(ref_resolved)
    out_resolved, out_err = _validate_output_file(str(output), label="output")
    if out_resolved is None:
        return json.dumps({"error": out_err})
    out_path = str(out_resolved)
    extra_tokens, extra_err = _parse_safe_args(str(args.get("extra_args", "") or ""), "extra_args")
    if extra_tokens is None:
        return json.dumps({"error": extra_err})

    # Index reference if needed
    if not os.path.exists(ref_path + ".fai"):
        idx = subprocess.run(
            ["samtools", "faidx", ref_path],
            capture_output=True,
            text=True,
            timeout=120,
            env=_PIXI_ENV,
        )
        if idx.returncode != 0:
            return json.dumps(
                {
                    "error": "bcftools consensus failed: samtools faidx failed",
                    "stderr": _decode_stderr(idx.stderr),
                }
            )

    cmd = ["bcftools", "consensus", "-f", ref_path, inp_path]
    if extra_tokens:
        cmd += extra_tokens
    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_out = tempfile.mkstemp(prefix=f".{out_resolved.name}.", dir=str(out_resolved.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            proc = subprocess.run(
                cmd,
                stdout=f,
                stderr=subprocess.PIPE,
                text=True,
                timeout=3600,
                env=_PIXI_ENV,
            )
        if proc.returncode != 0:
            return json.dumps(
                {"error": "bcftools consensus failed", "stderr": _decode_stderr(proc.stderr)}
            )
        os.replace(tmp_out, out_path)
        tmp_out = ""
    finally:
        if tmp_out:
            with contextlib.suppress(OSError):
                os.unlink(tmp_out)

    return json.dumps(
        {
            "operation": "consensus",
            "input_vcf": inp,
            "reference": ref,
            "output_fasta": out_path,
        }
    )


def _count_bcf_records(path: str) -> int:
    bcftools = _which_or_error("bcftools")
    if not bcftools:
        return 0
    try:
        proc = subprocess.run(
            [bcftools, "view", "-H", path],
            capture_output=True,
            text=True,
            timeout=120,
            env=_PIXI_ENV,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if proc.returncode != 0:
        return 0
    return sum(1 for ln in proc.stdout.splitlines() if ln.strip())


def _count_vcf_records(path: str) -> int:
    """Count non-header, non-empty lines in a plain, gzipped/bgzipped VCF, or BCF."""
    if not os.path.isfile(path):
        return 0
    try:
        with open(path, "rb") as raw:
            magic = raw.read(3)
    except OSError:
        return 0
    if magic.startswith(b"BCF"):
        return _count_bcf_records(path)
    if magic[:2] == b"\x1f\x8b":
        try:
            with gzip.open(path, "rb") as gz_raw:
                inner_magic = gz_raw.read(3)
        except OSError:
            return 0
        if inner_magic.startswith(b"BCF"):
            return _count_bcf_records(path)
        count = 0
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip() and not line.startswith("#"):
                    count += 1
        return count
    count = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                count += 1
    return count
