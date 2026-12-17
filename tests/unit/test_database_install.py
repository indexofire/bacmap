"""Web 数据库安装任务（v1.10.72）：后台 gspec fetch 状态机。"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from bacmap.interfaces.web.databases import DatabaseInstallService


def _script(tmp_path: Path, body: str, name: str = "gspec") -> Path:
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _wait(
    service: DatabaseInstallService, name: str, timeout: float = 5.0, tool: str = "gspec"
) -> dict:
    deadline = time.time() + timeout
    job = service.job(name, tool) or {}
    while time.time() < deadline:
        job = service.job(name, tool) or {}
        if job.get("state") in {"succeeded", "failed"}:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job did not finish: {job}")


def test_install_success_and_output(tmp_path: Path):
    gspec = _script(
        tmp_path,
        """
import sys
print("fetching", sys.argv[-1])
print('{"schema":"gspec.fetch/1","status":"installed"}')
""",
    )
    service = DatabaseInstallService(tmp_path, gspec=str(gspec))
    started = service.start("resfinder")
    assert started["name"] == "resfinder"
    job = _wait(service, "resfinder")
    assert job["state"] == "succeeded"
    assert job["returncode"] is None
    assert "fetching resfinder" in job["output"]
    assert service.jobs()[0]["state"] == "succeeded"


def test_install_failure_carries_message(tmp_path: Path):
    gspec = _script(
        tmp_path,
        """
import sys
print("network unavailable", file=sys.stderr)
raise SystemExit(7)
""",
    )
    service = DatabaseInstallService(tmp_path, gspec=str(gspec))
    service.start("megares")
    job = _wait(service, "megares")
    assert job["state"] == "failed"
    assert job["returncode"] == 7
    assert "network unavailable" in job["message"]


def test_single_concurrent_install(tmp_path: Path):
    gspec = _script(
        tmp_path,
        """
import time
time.sleep(1.0)
""",
    )
    service = DatabaseInstallService(tmp_path, gspec=str(gspec))
    service.start("card")
    deadline = time.time() + 2
    while time.time() < deadline:
        if (service.job("card") or {}).get("state") == "running":
            break
        time.sleep(0.02)
    with pytest.raises(RuntimeError):
        service.start("vfdb")
    _wait(service, "card")


def test_gside_and_gmlst_commands(tmp_path: Path):
    gside = _script(
        tmp_path,
        """
import sys
print("ARGS", " ".join(sys.argv[1:]))
""",
        "gside",
    )
    gmlst = _script(
        tmp_path,
        """
import sys
print("ARGS", " ".join(sys.argv[1:]))
""",
        "gmlst",
    )
    service = DatabaseInstallService(tmp_path, gside=str(gside), gmlst=str(gmlst))
    service.start("marker", "gside")
    job = _wait(service, "marker", 5, "gside")
    assert job["tool"] == "gside"
    assert job["action"] == "install"
    assert "db setup --tier marker" in job["output"]
    service.start("ecoli_1", "gmlst")
    job = _wait(service, "ecoli_1", 5, "gmlst")
    assert job["tool"] == "gmlst"
    assert "scheme download -f json ecoli_1" in job["output"]


def test_update_commands_and_job_metadata(tmp_path: Path):
    gspec = _script(
        tmp_path,
        """
import sys
print("ARGS", " ".join(sys.argv[1:]))
""",
        "gspec",
    )
    gside = _script(
        tmp_path,
        """
import sys
print("ARGS", " ".join(sys.argv[1:]))
""",
        "gside",
    )
    gmlst = _script(
        tmp_path,
        """
import sys
print("ARGS", " ".join(sys.argv[1:]))
""",
        "gmlst",
    )
    service = DatabaseInstallService(
        tmp_path, gspec=str(gspec), gside=str(gside), gmlst=str(gmlst)
    )
    service.start("card", action="update")
    job = _wait(service, "card")
    assert job["action"] == "update"
    assert job["state"] == "succeeded"
    assert "db fetch -d card --force" in job["output"]
    assert "updated gspec:card" in job["message"]

    service.start("marker", "gside", action="update")
    job = _wait(service, "marker", 5, "gside")
    assert job["action"] == "update"
    assert job["state"] == "succeeded"
    assert "db setup --tier marker" in job["output"]
    assert "updated gside:marker" in job["message"]

    service.start("ecoli_1", "gmlst", action="update")
    job = _wait(service, "ecoli_1", 5, "gmlst")
    assert job["action"] == "update"
    assert job["state"] == "succeeded"
    assert "scheme update -s ecoli_1 --format json" in job["output"]
    assert "updated gmlst:ecoli_1" in job["message"]
