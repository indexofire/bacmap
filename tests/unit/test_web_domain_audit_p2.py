"""Web 域路由审计回归（Batch P2）：权限、路径、并发与审计 actor。"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.web import create_app
from bacmap.interfaces.web.agent_embed import load_agent_embeds
from bacmap.interfaces.web.databases import DatabaseInstallService
from bacmap.interfaces.web.hotspot_watch import HotspotWatcher
from bacmap.interfaces.web.markdown import render_markdown
from bacmap.research.hotspots import HotspotService
from bacmap.research.service import ResearchObjectService
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.lab_results import LabResultService
from bacmap.store.migrations import migrate
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.spec import TASKS_MIGRATIONS


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _login(client: TestClient, username: str, password: str) -> None:
    response = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "next": "/console/"},
    )
    assert response.status_code == 200, response.text


def _csrf(client: TestClient) -> dict[str, str]:
    return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}


@pytest.fixture
def accounts_env(tmp_path: Path, monkeypatch):
    from bacmap.tasks.engine import task_engine

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr(
        task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"]
    )
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("admin", "admin-pass", Role.ADMIN)
        users.create("analyst", "analyst-pass", Role.ANALYST)
        users.create("rina", "researcher-pass", Role.RESEARCHER)
        users.create("alice", "alice-pass", Role.USER)
        users.create("bob", "bob-pass", Role.USER)
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService

    with SpecimenService(db) as specimens:
        specimens.ensure("SP-A", owner_user_id="alice")
        specimens.ensure("SP-B", owner_user_id="bob")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-A", specimen_id="SP-A", owner_user_id="alice")
        isolates.ensure("ISO-B", specimen_id="SP-B", owner_user_id="bob")
    with LabResultService(db) as labs:
        lab_a = labs.add(
            "ISO-A",
            "mic",
            "meropenem",
            "0.25",
            subject_type="isolate",
            subject_id="ISO-A",
            interpretation="R",
        )
    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    yield tmp_path, engine, client, lab_a
    eng.shutdown_dbos()


@pytest.fixture
def plain_web(tmp_path: Path, monkeypatch):
    from bacmap.tasks.engine import task_engine

    monkeypatch.setattr(
        task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"]
    )
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    home = tmp_path / "home"
    home.mkdir()
    engine = eng.DbosTaskEngine(home)
    client = TestClient(create_app(engine))
    yield home, client
    eng.shutdown_dbos()


def test_agent_embed_skips_malformed_web_and_entries(tmp_path: Path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('web = "bad"\n', encoding="utf-8")
    assert load_agent_embeds(cfg) == []

    cfg.write_text('[web]\nagent_embed = "bad"\n', encoding="utf-8")
    assert load_agent_embeds(cfg) == []

    cfg.write_text(
        '[web]\nagent_embed = ["bad", 3, { name = "ok", url = "http://127.0.0.1:8" }]\n',
        encoding="utf-8",
    )
    embeds = load_agent_embeds(cfg)
    assert [embed.name for embed in embeds] == ["ok"]


def test_markdown_rejects_backslash_and_control_links():
    html = render_markdown("[click](/\\evil.example/x) [ctl](/\x07evil.example)")
    assert "evil.example" not in html
    assert "<a " not in html
    ok = render_markdown("[inner](/research/sessions)")
    assert '<a href="/research/sessions"' in ok


def test_database_install_reinstall_race_preserves_new_active(tmp_path: Path):
    counter = tmp_path / "count"
    stop = tmp_path / "stop"
    script = tmp_path / "gspec"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys, time\n"
        f"counter = pathlib.Path({str(counter)!r})\n"
        f"stop = pathlib.Path({str(stop)!r})\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "if n >= 2:\n"
        "    deadline = time.time() + 10\n"
        "    while not stop.exists() and time.time() < deadline:\n"
        "        time.sleep(0.02)\n"
        "print('done', sys.argv[-1])\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    service = DatabaseInstallService(tmp_path, gspec=str(script))
    entered = threading.Event()
    release = threading.Event()
    original = DatabaseInstallService._finish
    calls = {"n": 0}

    def blocking_finish(self, job, state, message, returncode=None):
        original(self, job, state, message, returncode)
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(5)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(DatabaseInstallService, "_finish", blocking_finish)
    try:
        service.start("card")
        assert entered.wait(5)
        # 第一轮已经终态但旧线程还在 _run 收尾；同名重装应可启动。
        second = service.start("card")
        assert second["state"] == "queued"
        release.set()
        # 给旧线程执行 finally 的机会；它不得清掉新任务的 active 槽。
        time.sleep(0.1)
        with pytest.raises(RuntimeError, match="another database install is running"):
            service.start("vfdb")
        stop.write_text("go", encoding="utf-8")
        deadline = time.time() + 5
        while time.time() < deadline:
            job = service.job("card") or {}
            if job.get("state") == "succeeded":
                break
            time.sleep(0.02)
        assert (service.job("card") or {}).get("state") == "succeeded"
    finally:
        stop.write_text("go", encoding="utf-8")
        release.set()
        monkeypatch.undo()


def test_gvixb_denies_user_and_allows_researcher(accounts_env):
    _home, _engine, client, _lab = accounts_env
    _login(client, "alice", "alice-pass")
    assert client.get("/gvixb/runs/run-x/genome/S1").status_code == 403
    assert client.get("/gvixb/samples/S1/annotation").status_code == 403
    assert client.get("/api/v1/gvixb/runs/run-x/manifest").status_code == 403

    _login(client, "rina", "researcher-pass")
    assert client.get("/gvixb/runs/run-x/genome/S1").status_code in (400, 404)
    assert client.get("/gvixb/samples/S1/annotation").status_code in (404, 409)
    assert client.get("/api/v1/gvixb/runs/run-x/manifest").status_code in (400, 404)


def test_import_approve_claims_before_submit_and_reverts_on_error(
    accounts_env, monkeypatch
):
    home, engine, client, _lab = accounts_env
    _login(client, "alice", "alice-pass")
    proposed = client.post(
        "/api/v1/wetlab/proposals",
        headers=_csrf(client),
        json={
            "params": {
                "kind": "specimen_metadata",
                "specimen_id": "SP-A",
                "data": {"province": "广东"},
                "home": "/tmp/evil",
                "callback_url": "http://127.0.0.1:9999/cb",
            }
        },
    )
    assert proposed.status_code == 200, proposed.text
    job_id = proposed.json()["job_id"]
    stored = client.get(f"/api/v1/imports/{job_id}").json()
    assert "home" not in stored["payload"][0]
    assert "callback_url" not in stored["payload"][0]

    _login(client, "analyst", "analyst-pass")
    original = engine.submit
    reject_attempts: list[object] = []

    def racing_submit(task_type, params, submitted_by, *, task_id=None):
        with ImportJobService(home / "data" / "bacmap.sqlite") as svc:
            reject_attempts.append(
                svc.mark_reviewed(
                    job_id, status="rejected", reviewed_by="bob"
                )
            )
        return original(task_type, params, submitted_by, task_id=task_id)

    monkeypatch.setattr(engine, "submit", racing_submit)
    approved = client.post(
        f"/api/v1/imports/{job_id}/approve", headers=_csrf(client), json={}
    )
    assert approved.status_code == 200, approved.text
    assert reject_attempts == [None]

    # 提交失败：claim 回滚为 pending_review，可重新审核且不产生写任务。
    _login(client, "alice", "alice-pass")
    second = client.post(
        "/api/v1/wetlab/proposals",
        headers=_csrf(client),
        json={
            "params": {
                "kind": "specimen_metadata",
                "specimen_id": "SP-A",
                "data": {"province": "广西"},
            }
        },
    ).json()
    _login(client, "analyst", "analyst-pass")
    calls = {"n": 0}

    def flaky_submit(task_type, params, submitted_by, *, task_id=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("submit failed")
        return original(task_type, params, submitted_by, task_id=task_id)

    monkeypatch.setattr(engine, "submit", flaky_submit)
    failed = client.post(
        f"/api/v1/imports/{second['job_id']}/approve",
        headers=_csrf(client),
        json={},
    )
    assert failed.status_code == 400
    pending = client.get(f"/api/v1/imports/{second['job_id']}").json()
    assert pending["status"] == "pending_review"
    assert pending["task_id"] == ""
    retried = client.post(
        f"/api/v1/imports/{second['job_id']}/approve",
        headers=_csrf(client),
        json={},
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "submitted"


def test_lab_result_update_validates_new_subject_ownership_and_existence(
    accounts_env,
):
    _home, _engine, client, lab_a = accounts_env
    _login(client, "alice", "alice-pass")
    forbidden = client.post(
        "/api/v1/wetlab/proposals",
        headers=_csrf(client),
        json={
            "params": {
                "kind": "lab_result_update",
                "result_id": lab_a.id,
                "subject_type": "isolate",
                "subject_id": "ISO-B",
            }
        },
    )
    assert forbidden.status_code == 404
    missing = client.post(
        "/api/v1/wetlab/proposals",
        headers=_csrf(client),
        json={
            "params": {
                "kind": "lab_result_update",
                "result_id": lab_a.id,
                "subject_type": "isolate",
                "subject_id": "ISO-MISSING",
            }
        },
    )
    assert missing.status_code == 404
    own = client.post(
        "/api/v1/wetlab/proposals",
        headers=_csrf(client),
        json={
            "params": {
                "kind": "lab_result_update",
                "result_id": lab_a.id,
                "subject_type": "specimen",
                "subject_id": "SP-A",
            }
        },
    )
    assert own.status_code == 200, own.text

    _login(client, "analyst", "analyst-pass")
    bad_update = client.post(
        f"/api/v1/wetlab/lab/{lab_a.id}",
        headers=_csrf(client),
        json={"subject_id": "ISO-MISSING"},
    )
    assert bad_update.status_code == 404


def test_hotspot_watcher_resolves_isolate_and_record_strain_id(tmp_path: Path):
    home = tmp_path
    migrate(home / "tasks.sqlite", TASKS_MIGRATIONS)
    index = StrainGenotypeIndex(home / "gom.sqlite")
    index.upsert(
        strain_id="S1",
        species="Klebsiella pneumoniae",
        specimen_id="SP1",
        isolate_id="ISO1",
        amr_genes=[{"gene": "blaNDM-1"}],
    )
    index.upsert(
        strain_id="S2",
        species="Klebsiella pneumoniae",
        specimen_id="SP2",
        isolate_id="ISO2",
        amr_genes=[{"gene": "blaNDM-2"}],
    )
    service = HotspotService(home)
    hotspot = service.create_hotspot("浙江热点", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "q",
        {"all": [{"field": "province", "op": "eq", "value": "浙江"}]},
        actor="t",
    )
    assert service.get_hotspot(hotspot.hotspot_id)["match_total"] == 0
    with StrainMetadataService(home / "data" / "bacmap.sqlite") as metadata:
        metadata.upsert("S2", {"province": "浙江"})

    with sqlite3.connect(home / "tasks.sqlite") as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step)"
            " VALUES ('T2','record','succeeded',?, 't','now','now','T2','record')",
            (
                json.dumps(
                    {
                        "kind": "metadata",
                        "strain_id": "ISO2",
                        "sample_id": "S2",
                    }
                ),
            ),
        )
    EventLog(home / "tasks.sqlite").append(
        EventType.TASK_STATE, task_id="T2", payload={"state": "succeeded"}
    )
    watcher = HotspotWatcher(home)
    watcher.scan_once(0)
    detail = service.get_hotspot(hotspot.hotspot_id)
    assert detail["match_total"] == 1
    assert detail["matches"][0]["subject_id"] == "S2"


def test_research_paths_restricted_and_dates_content_not_echoed(plain_web):
    home, client = plain_web
    outside = home.parent / "outside.fasta"
    outside.write_text(">secret\nACGT\n", encoding="utf-8")
    alignment = home / "alignment.fasta"
    alignment.write_text(">t1\nACGT\n>t2\nACGA\n", encoding="utf-8")
    bad_dates = home / "dates.tsv"
    bad_dates.write_text("t1\t2020-01-01\nSECRET_RAW_LINE\n", encoding="utf-8")
    link = home / "link.fasta"
    link.symlink_to(outside)

    for path in (str(outside), str(link), "/etc/passwd"):
        response = client.post(
            "/research/phylo",
            data={"alignment": path, "action": "profile"},
        )
        assert response.status_code == 200
        assert "must be inside the bacmap home directory" in response.text
        assert "SECRET" not in response.text
        assert "root:" not in response.text

    malformed = client.post(
        "/research/phylo",
        data={
            "alignment": str(alignment),
            "dates": str(bad_dates),
            "action": "profile",
        },
    )
    assert malformed.status_code == 200
    assert "SECRET_RAW_LINE" not in malformed.text
    assert "dates" in malformed.text

    stats_outside = client.post(
        "/research/stats",
        data={
            "data_path": str(outside),
            "outcome": "y",
            "predictors": "x",
        },
    )
    assert stats_outside.status_code == 200
    assert "must be inside the bacmap home directory" in stats_outside.text


def test_research_draft_upload_is_bounded_and_actor_is_principal(
    accounts_env, monkeypatch
):
    home, _engine, client, _lab = accounts_env
    _login(client, "rina", "researcher-pass")
    csrf = client.cookies.get("bacmap_csrf", "")
    monkeypatch.setattr(
        "bacmap.interfaces.web.research.MAX_DRAFT_BYTES", 32
    )
    oversized = client.post(
        "/research/session-x/drafts",
        files={"file": ("draft.svg", b"x" * 33, "image/svg+xml")},
        data={"note": "too big", "csrf": csrf},
    )
    assert oversized.status_code == 413
    created = client.post(
        "/research/studies",
        data={
            "question": "web actor provenance",
            "pathogen_scope": "KPN",
            "data_class": "2",
            "csrf": csrf,
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    study_id = created.headers["location"].rsplit("/", 1)[-1]
    study = ResearchObjectService(home).get_study(study_id)
    assert study.created_by == "rina"

    claim = client.post(
        f"/research/studies/{study_id}/claims",
        data={
            "claim_type": "association",
            "wording": "actor check",
            "evidence_level": "E2",
            "evidence": "{}",
            "csrf": csrf,
        },
        follow_redirects=False,
    )
    assert claim.status_code == 303, claim.text
    from bacmap.research.store import ResearchObjectStore

    with ResearchObjectStore(home) as store:
        claims = store.list_claims(study_id)
    assert claims and claims[0].created_by == "rina"
