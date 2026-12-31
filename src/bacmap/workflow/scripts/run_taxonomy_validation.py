"""组装质量/分类验证（ADR-20 薄适配层：调用 `gside validate`）。

`gside validate` 串行运行 CheckM2（完整度/污染）与 GTDB-Tk（分类），写出
``validation.json``。本脚本只做环境接线：
- 使用独立 ``taxonomy`` 环境的 ``bin``（``BACMAP_TAXONOMY_BIN`` 或
  ``GSIDE_PIXI_BIN``），让默认环境的 ``gside`` 能找到 ``checkm2`` / ``gtdbtk``；
- 对齐 ``CHECKM2_DB``/``CHECKM2DB`` 与 ``GTDBTK_DATA_PATH``/``GTDBDB``；
- 将 gside 的失败忠实返回（非零退出），不吞错、不生成空占位。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
from pathlib import Path

from bacmap.core.analysis.taxonomy_env import taxonomy_env, taxonomy_env_bin
from bacmap.workflow.proc import run_process_group


def _gside_binary(env: dict[str, str]) -> str | None:
    # Prefer gside from the isolated taxonomy env even when a Snakemake shell
    # prepended the default env bin to PATH; gside then finds checkm2/gtdbtk
    # through GSIDE_PIXI_BIN.
    tax_bin = taxonomy_env_bin(env)
    if tax_bin is not None:
        candidate = tax_bin / "gside"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("gside", path=env.get("PATH", ""))
    if found:
        return found
    sibling = Path(sys.executable).resolve().parent / "gside"
    return str(sibling) if sibling.is_file() and os.access(sibling, os.X_OK) else None


def _drop_output(out: Path) -> None:
    with contextlib.suppress(OSError):
        out.unlink(missing_ok=True)


def _validate_json_object(out: Path) -> str | None:
    """Return an error string if ``out`` is missing, empty, or not a JSON object."""
    if not out.is_file():
        return f"gside produced no {out.name} in {out.parent}"
    try:
        text = out.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"cannot read {out.name}: {exc}"
    if not text.strip():
        return f"gside produced empty {out.name}"
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return f"gside produced invalid JSON in {out.name}: {exc}"
    if not isinstance(parsed, dict):
        return f"gside {out.name} root must be a JSON object"
    return None


def run(
    contigs: Path,
    out: Path,
    *,
    threads: int,
    timeout: int,
) -> int:
    contigs = Path(contigs)
    out = Path(out)
    if not contigs.is_file():
        _drop_output(out)
        print(f"taxonomy validation failed: contigs not found: {contigs}", file=sys.stderr)
        return 2
    env = taxonomy_env()
    gside = _gside_binary(env)
    if gside is None:
        _drop_output(out)
        print("taxonomy validation failed: gside not found in PATH", file=sys.stderr)
        return 127
    if not str(env.get("CHECKM2DB") or "").strip():
        _drop_output(out)
        print(
            "taxonomy validation failed: set CHECKM2DB (or CHECKM2_DB) to the CheckM2 database directory",
            file=sys.stderr,
        )
        return 2
    if not str(env.get("GTDBTK_DATA_PATH") or "").strip():
        _drop_output(out)
        print(
            "taxonomy validation failed: set GTDBTK_DATA_PATH (or GTDBDB) to the GTDB-Tk data directory",
            file=sys.stderr,
        )
        return 2

    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        out.unlink(missing_ok=True)
    except OSError as exc:
        print(f"taxonomy validation failed: cannot replace {out}: {exc}", file=sys.stderr)
        return 2
    cmd = [
        gside,
        "validate",
        str(contigs),
        "--output-dir",
        str(out.parent),
        "--threads",
        str(max(1, int(threads))),
    ]
    try:
        proc, timed_out = run_process_group(
            cmd,
            timeout=max(1, int(timeout)),
            env=env,
        )
    except OSError as exc:
        _drop_output(out)
        print(f"taxonomy validation failed to run gside: {exc}", file=sys.stderr)
        return 1
    except BaseException:
        _drop_output(out)
        raise
    if timed_out:
        _drop_output(out)
        print(
            f"taxonomy validation timed out after {max(1, int(timeout))}s; process group terminated",
            file=sys.stderr,
        )
        return 124
    if proc.returncode != 0:
        # gside writes validation.json even for partial/error results before
        # exiting non-zero; remove it so a failed Snakemake job never leaves an
        # apparently valid output that a later retry could reuse.
        _drop_output(out)
        detail = (proc.stderr or proc.stdout or "").strip()[-2000:]
        print(
            f"taxonomy validation failed (gside exit {proc.returncode}): {detail}",
            file=sys.stderr,
        )
        return proc.returncode if proc.returncode > 0 else 1
    validation_err = _validate_json_object(out)
    if validation_err is not None:
        _drop_output(out)
        print(f"taxonomy validation failed: {validation_err}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run gside validate (CheckM2 + GTDB-Tk)")
    parser.add_argument("--contigs", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=7200)
    args = parser.parse_args()
    return run(
        Path(args.contigs),
        Path(args.out),
        threads=max(1, int(args.threads)),
        timeout=max(1, int(args.timeout)),
    )


if __name__ == "__main__":
    sys.exit(main())
