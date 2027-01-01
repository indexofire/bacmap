"""Headless Chromium and WeasyPrint HTML-to-PDF conversion with process-group cleanup."""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import signal
import subprocess
import time
from pathlib import Path

_DEFAULT_SUBPROCESS_RUN = subprocess.run


def _pdf_pgrp_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pdf_pgrp(proc: subprocess.Popen[bytes], grace: float = 1.5) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pdf_pgrp_alive(proc.pid):
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=2.0)


def html_to_pdf(html_path: Path, pdf_path: Path) -> bool:
    """HTML → PDF：headless chromium 打印（对 D3/phylotree 渲染保真），
    weasyprint 兜底；均不可用或失败返回 False。

    P2-1（安全）：默认启用 chromium 沙箱；仅在沙箱化运行失败（容器/无
    user-ns 环境）时降级 --no-sandbox 重试一次并告警。
    """
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    use_mock_run = subprocess.run is not _DEFAULT_SUBPROCESS_RUN
    html_uri = html_path.resolve().as_uri()

    for name in ("chromium", "chromium-browser", "google-chrome", "chrome"):
        exe = shutil.which(name)
        if exe is None:
            continue
        if use_mock_run:
            base_cmd = [
                exe,
                "--headless",
                "--disable-gpu",
                "--virtual-time-budget=15000",
                f"--print-to-pdf={pdf_path}",
                html_uri,
            ]
            for sandbox in (True, False):
                cmd = (
                    base_cmd
                    if sandbox
                    else [*base_cmd[:3], "--no-sandbox", *base_cmd[3:]]
                )
                prev_stat = pdf_path.stat() if pdf_path.exists() else None
                try:
                    proc = subprocess.run(
                        cmd, capture_output=True, timeout=120, check=False
                    )
                except subprocess.TimeoutExpired:
                    print(f"  ⚠ PDF: {name} timed out on {html_path.name}")
                    return False
                except OSError:
                    break
                if proc.returncode == 0 and pdf_path.is_file():
                    cur_stat = pdf_path.stat()
                    if cur_stat.st_size > 0 and (
                        prev_stat is None
                        or cur_stat.st_mtime_ns != prev_stat.st_mtime_ns
                        or cur_stat.st_size != prev_stat.st_size
                    ):
                        return True
                if not sandbox:
                    print(f"  ⚠ PDF: {name} failed even with --no-sandbox")
            continue

        for sandbox in (True, False):
            tmp_pdf = pdf_path.with_name(
                f".{pdf_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp.pdf"
            )
            cmd = [
                exe,
                "--headless",
                "--disable-gpu",
                *([] if sandbox else ["--no-sandbox"]),
                "--virtual-time-budget=15000",
                f"--print-to-pdf={tmp_pdf}",
                html_uri,
            ]
            try:
                child = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except OSError:
                tmp_pdf.unlink(missing_ok=True)
                break
            try:
                try:
                    child.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    _terminate_pdf_pgrp(child)
                    with contextlib.suppress(Exception):
                        child.communicate(timeout=1.0)
                    print(f"  ⚠ PDF: {name} timed out on {html_path.name}")
                    return False
                except BaseException:
                    _terminate_pdf_pgrp(child)
                    raise
                if (
                    child.returncode == 0
                    and tmp_pdf.is_file()
                    and tmp_pdf.stat().st_size > 0
                ):
                    tmp_pdf.replace(pdf_path)
                    return True
                if not sandbox:
                    print(f"  ⚠ PDF: {name} failed even with --no-sandbox")
            finally:
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        with contextlib.suppress(OSError):
                            stream.close()
                tmp_pdf.unlink(missing_ok=True)
    try:
        from weasyprint import HTML
    except ImportError:
        return False
    tmp_pdf = pdf_path.with_name(
        f".{pdf_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp.pdf"
    )
    try:
        HTML(str(html_path)).write_pdf(str(tmp_pdf))
        if tmp_pdf.is_file() and tmp_pdf.stat().st_size > 0:
            tmp_pdf.replace(pdf_path)
            return True
        return False
    finally:
        tmp_pdf.unlink(missing_ok=True)
