"""特征库发布历史：Web 端点与 CLI（v1.10.102）。

契约：
- ``GET /api/v1/baselines`` 返回新→旧的发布摘要（版本、时间、发布人、纳入/排除数、范围、
  父版本、来源任务），从未发布时 ``items=[]``、``latest=null``；
- ``GET /api/v1/baselines/{v}`` 返回摘要 + 与预览/审批页同形的候选视图 + 聚合统计；不存在 404；
- 两者都**不返回 ``signature``**（审批签名是凭证）与本机绝对路径；
- 特征库聚合全库菌株：``DATA_READ_ALL``（Role.USER 403）；
- CLI ``bacmap baseline list|show`` 与 Web 同源（同一 store 函数与 candidate_view）。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.cli.main import main
from bacmap.interfaces.web import create_app
from bacmap.store import baseline
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _sal_summary(strain: str, species: str = "Salmonella") -> dict:
    return {
        "sample": strain,
        "steps": {
            "species": {"verdict": species},
            "mlst": "FILE\tSCHEME\tST\taroC\ncontigs\tsalmonella_2\t19\t2",
            "serotype": {"sistr": "Typhimurium"},
            "qc": {"after_filtering": {"total_reads": 1000}},
            "dec": {},
        },
    }


def _seed_home(home: Path) -> None:
    for strain, summary in (
        ("SAM-001", _sal_summary("SAM-001")),
        ("SAM-002", _sal_summary("SAM-002")),
        ("SAM-BAD", _sal_summary("SAM-BAD", species="Listeria")),
    ):
        rep = home / "results" / strain / "report"
        rep.mkdir(parents=True)
        (rep / f"{strain}_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (home / "data").mkdir(parents=True, exist_ok=True)
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as meta:
        for strain in ("SAM-001", "SAM-002", "SAM-BAD"):
            meta.upsert(
                strain,
                {"isolation_date": "2025-06-01", "province": "Guangdong", "sample_source": "food"},
            )


def _publish(home: Path, *, count: int = 2) -> None:
    db = home / "baseline.sqlite"
    manifest = baseline.build_candidate(home)
    for i in range(count):
        baseline.publish(
            db, manifest, created_by=f"curator-{i + 1}", signature=f"secret-signature-{i + 1}"
        )


@pytest.fixture
def env(tmp_path: Path):
    _seed_home(tmp_path)
    _publish(tmp_path)
    engine = eng.DbosTaskEngine(tmp_path)
    yield tmp_path, engine, TestClient(create_app(engine))
    eng.shutdown_dbos()


class TestListAndDetail:
    def test_list_is_newest_first_without_signature(self, env):
        home, _, c = env
        r = c.get("/api/v1/baselines")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["latest"] == 2
        assert [item["version"] for item in body["items"]] == [2, 1]
        first = body["items"][0]
        assert first["created_by"] == "curator-2"
        assert first["n_strains"] == 2 and first["n_excluded"] == 1
        assert first["scope"] == {} and first["parent_version"] == 1
        assert first["source_task_id"] is None
        assert "signature" not in json.dumps(body)
        assert "manifest_json" not in json.dumps(body)
        assert str(home) not in r.text

    def test_detail_shares_candidate_view_and_stats(self, env):
        _, _, c = env
        r = c.get("/api/v1/baselines/1")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["release"]["version"] == 1 and body["release"]["parent_version"] is None
        view = body["view"]
        assert view["schema"] == "bacmap.curate_candidate_view/1"
        assert [s["strain_id"] for s in view["strains"]] == ["SAM-001", "SAM-002"]
        assert view["n_excluded"] == 1 and view["excluded"][0]["reason"] == "analysis_ok"
        assert view["gate"]["verdict"] == "pass"
        assert re.fullmatch(r"[0-9a-f]{64}", view["gate"]["manifest_sha256"])
        assert body["stats"]["n_strains"] == 2
        assert body["stats"]["by_species_year_region_source"]["Salmonella|2025|Guangdong|food"] == 2
        assert "signature" not in r.text

    def test_missing_version_404(self, env):
        _, _, c = env
        r = c.get("/api/v1/baselines/99")
        assert r.status_code == 404 and r.json()["code"] == "not_found"

    def test_empty_home_returns_empty_list(self, tmp_path):
        _seed_home(tmp_path)  # 有结果但从未发布
        engine = eng.DbosTaskEngine(tmp_path)
        try:
            c = TestClient(create_app(engine))
            body = c.get("/api/v1/baselines").json()
            assert body == {"items": [], "latest": None}
            assert c.get("/api/v1/baselines/1").status_code == 404
        finally:
            eng.shutdown_dbos()


class TestRoleGate:
    @pytest.fixture
    def accounts(self, tmp_path, monkeypatch):
        from bacmap.tasks.engine import task_engine

        monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        _seed_home(tmp_path)
        _publish(tmp_path, count=1)
        with UserService(tmp_path / "data" / "bacmap.sqlite") as users:
            users.create("alice", "alice-pass", Role.USER)
            users.create("analyst", "analyst-pass", Role.ANALYST)
        engine = eng.DbosTaskEngine(tmp_path)
        yield TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
        eng.shutdown_dbos()

    def _login(self, client: TestClient, username: str, password: str) -> None:
        r = client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password, "next": "/console/"},
        )
        assert r.status_code == 200, r.text

    def test_user_forbidden_analyst_allowed(self, accounts):
        self._login(accounts, "alice", "alice-pass")
        assert accounts.get("/api/v1/baselines").status_code == 403
        assert accounts.get("/api/v1/baselines/1").status_code == 403
        self._login(accounts, "analyst", "analyst-pass")
        assert accounts.get("/api/v1/baselines").status_code == 200
        assert accounts.get("/api/v1/baselines/1").status_code == 200


class TestCli:
    def test_list_json_and_table(self, env, monkeypatch, capsys):
        home, _, _ = env
        monkeypatch.setattr(sys, "argv", ["bacmap", "baseline", "list", "--home", str(home), "--json"])
        main()
        out = capsys.readouterr().out
        body = json.loads(out)
        assert [item["version"] for item in body["items"]] == [2, 1] and body["latest"] == 2
        assert "signature" not in out

        monkeypatch.setattr(sys, "argv", ["bacmap", "baseline", "list", "--home", str(home)])
        main()
        table = capsys.readouterr().out
        assert "v2" in table and "curator-2" in table and "secret-signature" not in table

    def test_show_json_and_missing(self, env, monkeypatch, capsys):
        home, _, _ = env
        monkeypatch.setattr(
            sys, "argv", ["bacmap", "baseline", "show", "1", "--home", str(home), "--json"]
        )
        main()
        body = json.loads(capsys.readouterr().out)
        assert body["release"]["version"] == 1
        assert [s["strain_id"] for s in body["view"]["strains"]] == ["SAM-001", "SAM-002"]
        assert body["stats"]["n_strains"] == 2

        monkeypatch.setattr(
            sys, "argv", ["bacmap", "baseline", "show", "99", "--home", str(home)]
        )
        with pytest.raises(SystemExit):
            main()

    def test_show_table(self, env, monkeypatch, capsys):
        home, _, _ = env
        monkeypatch.setattr(sys, "argv", ["bacmap", "baseline", "show", "2", "--home", str(home)])
        main()
        out = capsys.readouterr().out
        assert "v2" in out and "SAM-001" in out and "Salmonella|2025|Guangdong|food" in out

    def test_group_without_subcommand_prints_help(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["bacmap", "baseline"])
        main()
        captured = capsys.readouterr()
        assert captured.out.startswith("usage: ") and captured.err == ""
