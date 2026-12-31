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
    assert "db setup -d marker" in job["output"]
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
    assert "db setup -d marker" in job["output"]
    assert "updated gside:marker" in job["message"]

    service.start("ecoli_1", "gmlst", action="update")
    job = _wait(service, "ecoli_1", 5, "gmlst")
    assert job["action"] == "update"
    assert job["state"] == "succeeded"
    assert "scheme update -s ecoli_1 --format json" in job["output"]
    assert "updated gmlst:ecoli_1" in job["message"]


def test_gspec_json_error_humanized_and_dismiss_failed(tmp_path: Path):
    gspec_fail = _script(
        tmp_path,
        """
import json, sys
print(json.dumps({
    "schema": "gspec.error/1",
    "code": "DOWNLOAD_FAILED",
    "message": "failed to download https://phidias.us/victors/downloads/gen_downloads.php: "
               "<urlopen error [SSL: UNEXPECTED_EOF_WHILE_READING] EOF>",
}), file=sys.stderr)
raise SystemExit(4)
""",
        "gspec_fail",
    )
    service = DatabaseInstallService(tmp_path, gspec=str(gspec_fail))
    service.start("victors")
    job = _wait(service, "victors")
    assert job["state"] == "failed"
    assert not job["message"].startswith("{")
    assert "下载失败" in job["message"]
    assert "TLS" in job["message"]

    assert service.dismiss_failed(name="victors", tool="gspec") == 1
    assert service.job("victors") is None
    assert service.dismiss_failed() == 0


def test_api_dismiss_failed_installs_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from fastapi.testclient import TestClient

    from bacmap.interfaces.web.app import create_app
    from bacmap.tasks.engine.dbos_engine import DbosTaskEngine, shutdown_dbos

    gspec_fail = _script(
        tmp_path,
        """
import sys
print('{"schema":"gspec.error/1","code":"DOWNLOAD_FAILED","message":"boom"}', file=sys.stderr)
raise SystemExit(4)
""",
        "gspec_fail_api",
    )
    monkeypatch.setattr(
        "bacmap.interfaces.web.databases.shutil.which",
        lambda name: str(gspec_fail) if name == "gspec" else None,
    )
    monkeypatch.setattr(
        "bacmap.tools.tool_catalog.fetch_gspec_catalog",
        lambda **_kw: {},
    )
    engine = DbosTaskEngine(tmp_path / "home")
    try:
        client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
        r_start = client.post("/api/v1/selection/databases/victors/install")
        assert r_start.status_code == 202
        deadline = time.time() + 5.0
        while time.time() < deadline:
            jobs = client.get("/api/v1/selection/installs").json()["installs"]
            if jobs and jobs[0]["state"] == "failed":
                assert "下载失败" in jobs[0]["message"]
                break
            time.sleep(0.05)
        else:
            raise AssertionError("victors job did not fail in time")

        r_dismiss = client.post("/api/v1/selection/installs/dismiss-failed")
        assert r_dismiss.status_code == 200
        body = r_dismiss.json()
        assert body["dismissed"] == 1
        assert body["installs"] == []
    finally:
        shutdown_dbos()
