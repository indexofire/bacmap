"""Wave 8 Batch 8D regression tests: Web Routes, Imports, Databases, Trace, Chat & Research API.

Strict Red -> Fix -> Green tests covering 11 confirmed defects (W8-S1-1..W8-S1-11).
"""

from __future__ import annotations

import sys
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from bacmap.agent.chat.config import ExternalAgentConfig, WebChatConfig
from bacmap.agent.chat.service import ChatOrchestrator
from bacmap.agent.chat.types import ChatActor
from bacmap.interfaces.cli import wetlab
from bacmap.interfaces.views import list_gom_objects
from bacmap.interfaces.web.app import create_app
from bacmap.interfaces.web.databases import DatabaseInstallService
from bacmap.research.hotspots import HotspotService, QueryValidationError
from bacmap.research.packages import ResearchPackageService
from bacmap.research.service import ResearchObjectService
from bacmap.store.genome_object_service import (
    GenomeObject,
    GenomeObjectService,
    ObjectType,
)
from bacmap.store.isolates import IsolateService
from bacmap.store.specimens import SpecimenService
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tools.spec import DataClass


def _csrf(client: TestClient) -> dict[str, str]:
    return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}


def _login(client: TestClient, username: str, password: str) -> None:
    res = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password, "next": "/console/"},
    )
    assert res.status_code == 200, res.text


def test_w8_s1_1_wetlab_xlsx_zip_bomb_and_row_cap(tmp_path: Path) -> None:
    """_workbook_rows must reject zip-bomb XLSX archives and cap sheets/rows/columns."""
    bomb = tmp_path / "bomb.xlsx"
    # Highly compressed entry claiming >100 MiB uncompressed
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"0" * (105 * 1024 * 1024))
    with pytest.raises(ValueError, match=r"uncompressed|limit|bomb|large|ratio"):
        wetlab._workbook_rows(bomb)

    # CSV row cap
    big_csv = tmp_path / "big.csv"
    lines = ["菌株编号,省份"] + [f"S{i},广东" for i in range(wetlab._MAX_IMPORT_DATA_ROWS + 5)]
    big_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"too many|limit|exceeds"):
        wetlab._csv_rows(big_csv, ",")


def test_w8_s1_2_wetlab_upload_no_cross_tenant_oracle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Role.USER probing another user's multi-isolate specimen vs nonexistent ID must get identical 404."""
    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("alice", "alice-pass", Role.USER)
        users.create("bob", "bob-pass", Role.USER)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-BOB-MULTI", owner_user_id="bob")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-BOB-1", specimen_id="SP-BOB-MULTI", owner_user_id="bob")
        isolates.ensure("ISO-BOB-2", specimen_id="SP-BOB-MULTI", owner_user_id="bob")

    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        _login(client, "alice", "alice-pass")
        headers = _csrf(client)
        r_bob_spec = client.post(
            "/api/v1/imports",
            headers=headers,
            files={"file": ("p1.tsv", "菌株编号\t省份\nSP-BOB-MULTI\t广东\n".encode(), "text/tab-separated-values")},
        )
        r_bob_iso = client.post(
            "/api/v1/imports",
            headers=headers,
            files={"file": ("p2.tsv", "菌株编号\t省份\nISO-BOB-1\t广东\n".encode(), "text/tab-separated-values")},
        )
        r_nonexist = client.post(
            "/api/v1/imports",
            headers=headers,
            files={"file": ("p3.tsv", "菌株编号\t省份\nNO-SUCH-ID\t广东\n".encode(), "text/tab-separated-values")},
        )
        # All three must be indistinguishable (403) and must NOT leak "2 isolates"
        assert r_bob_spec.status_code == 403, r_bob_spec.text
        assert r_bob_iso.status_code == 403, r_bob_iso.text
        assert r_nonexist.status_code == 403, r_nonexist.text
        assert "2 isolates" not in r_bob_spec.text
    finally:
        client.close()
        eng.shutdown_dbos()


def test_w8_s1_3_database_install_manager_enforces_streaming_timeout(tmp_path: Path) -> None:
    """Hanging child holding stdout open must be killed on timeout and release _active slot."""
    helper = tmp_path / "hang.py"
    helper.write_text(
        "import sys, time\nprint('started', flush=True)\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "fake-gspec"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {helper}\n", encoding="utf-8")
    wrapper.chmod(0o755)

    mgr = DatabaseInstallService(
        tmp_path,
        gspec=str(wrapper),
        timeout_seconds=0.4,
    )
    mgr.start("card", action="install", tool="gspec")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        cur = mgr.job("card", tool="gspec")
        if cur and cur["state"] in ("failed", "succeeded"):
            break
        time.sleep(0.05)
    cur = mgr.job("card", tool="gspec")
    assert cur is not None
    assert cur["state"] == "failed"
    assert "timed out" in str(cur["message"])
    assert cur["returncode"] == 124
    assert mgr._active == ""


def test_w8_s1_4_trace_compare_bounds_and_url_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /trace/compare enforces bounds matching TraceCompareBody and /trace/exports quotes bundle_id."""
    monkeypatch.setenv("BACMAP_WEB_AUTH", "disabled")
    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        # Invalid query param top_n=999999 must be rejected with 422 before reading upload
        r = client.post(
            "/api/v1/trace/compare?top_n=999999",
            files={"file": ("x.zip", b"not-a-zip", "application/zip")},
        )
        assert r.status_code == 422

        # list_exported_bundles with special chars in bundle_id gets percent-encoded in download_urls
        monkeypatch.setattr(
            "bacmap.interfaces.web.trace.list_exported_bundles",
            lambda _home, limit=100: [
                {
                    "bundle_id": "lab a/b#1",
                    "has_cgmlst": True,
                    "has_skf": True,
                }
            ],
        )
        res = client.get("/api/v1/trace/exports")
        assert res.status_code == 200
        urls = res.json()["items"][0]["download_urls"]
        assert "lab%20a%2Fb%231" in urls["bundle"]
    finally:
        client.close()
        eng.shutdown_dbos()


def test_w8_s1_5_chat_default_backend_respects_actor_permissions(tmp_path: Path) -> None:
    """When global default_backend is an external backend, Role.USER must fall back to builtin."""
    cfg = WebChatConfig(
        mode="both",
        default_backend="ext_admin",
        external=[
            ExternalAgentConfig(
                id="ext_admin",
                name="Admin Agent",
                protocol="opencode",
                command=["echo"],
                enabled=True,
                allowed_roles=["admin"],
            )
        ],
    )
    orch = ChatOrchestrator(tmp_path, MagicMock(), cfg, check_builtin_availability=False)
    user_actor = ChatActor(
        user_id="alice",
        username="alice",
        role="user",
        can_read_all=False,
        can_confirm_plans=False,
        is_admin=False,
    )
    admin_actor = ChatActor(
        user_id="root",
        username="root",
        role="admin",
        can_read_all=True,
        can_confirm_plans=True,
        is_admin=True,
    )

    assert orch.default_backend_id(user_actor) == "builtin"
    assert orch.effective_backend_id(None, "", actor=user_actor) == "builtin"
    assert orch.capabilities_payload(user_actor)["default_backend"] == "builtin"
    assert orch.default_backend_id(admin_actor) == "ext_admin"


def test_w8_s1_6_list_gom_objects_sorts_across_pages_accurately(tmp_path: Path) -> None:
    """list_gom_objects must sort across the full dataset in SQL, not just top-N slice."""
    db = tmp_path / "gom.sqlite"
    svc = GenomeObjectService(db)
    try:
        for i in range(15):
            # Insert in reverse strain_id order so ascending sort must pick from the end
            strain = f"S{14 - i:02d}"
            svc.create(
                GenomeObject(
                    object_id=f"obj-{i:02d}",
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    created_at=datetime.now(UTC),
                    payload={"sample": strain},
                    created_by="test",
                    organism="Salmonella",
                    strain_id=strain,
                    pipeline_version="1.0.0",
                    tool_versions={"gside": "0.2.6"},
                )
            )
    finally:
        svc.close()

    page1 = list_gom_objects(tmp_path, limit=3, offset=0, sort="strain_id", order="asc")
    assert [r["strain_id"] for r in page1] == ["S00", "S01", "S02"]
    page2 = list_gom_objects(tmp_path, limit=3, offset=3, sort="strain_id", order="asc")
    assert [r["strain_id"] for r in page2] == ["S03", "S04", "S05"]


def test_w8_s1_7_research_session_context_uses_verified_read_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_session_context must read manifest/report/manuscript via service.read_artifact (SHA256 + confinement)."""
    from bacmap.interfaces.web import research as web_research

    src = Path(web_research.__file__).read_text(encoding="utf-8")
    start = src.index("def _session_context(")
    end = src.index("def build_research_routes(", start)
    block = src[start:end]
    assert "service.read_artifact(" in block
    assert "Path(manifest_artifact.path).read_text" not in block
    assert "Path(artifact.path)" not in block


def test_w8_s1_8_cohort_builder_rejects_non_dict_rules_without_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /research/studies/{id}/cohort-builder with JSON array rules must not 500."""
    monkeypatch.setenv("BACMAP_WEB_AUTH", "disabled")
    objs = ResearchObjectService(tmp_path)
    study = objs.create_study(question="Q", pathogen_scope="SAL", actor="t")

    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        # Grab CSRF cookie
        client.get(f"/research/studies/{study.study_id}/cohorts/builder")
        csrf_val = client.cookies.get("bacmap_csrf", "")
        res = client.post(
            f"/research/studies/{study.study_id}/cohorts/builder",
            data={
                "name": "C1",
                "rules": "[]",
                "member": ["S1||R1"],
                "action": "preview",
                "csrf": csrf_val,
            },
        )
        assert res.status_code == 200
        assert "object" in res.text or "JSON" in res.text
    finally:
        client.close()
        eng.shutdown_dbos()


def test_w8_s1_9_package_detail_checks_d2_first_and_maps_integrity_to_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """package_detail must return 403 for D3/D4 before load_manifest and 409 for tampered manifests."""
    monkeypatch.setenv("BACMAP_WEB_AUTH", "disabled")
    objs = ResearchObjectService(tmp_path)
    study = objs.create_study(
        question="Q", pathogen_scope="SAL", data_class=DataClass.D1, actor="t"
    )
    pkgs = ResearchPackageService(tmp_path)
    rec = pkgs.build(study.study_id, actor="t", label="v1")

    # Tamper with manifest file so load_manifest raises sha256 mismatch ValueError
    manifest_file = pkgs._package_dir(rec) / "submission_manifest.json"
    manifest_file.write_text('{"tampered": true}\n', encoding="utf-8")

    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        r_detail = client.get(f"/research/packages/{rec.package_id}")
        assert r_detail.status_code == 409, r_detail.text
        r_zip = client.get(f"/research/packages/{rec.package_id}/download.zip")
        assert r_zip.status_code == 409, r_zip.text

        # Escalate study to D3 -> must return 403 BEFORE integrity check (even with tampered manifest!)
        import sqlite3

        with sqlite3.connect(tmp_path / "research.sqlite") as conn:
            conn.execute(
                "UPDATE studies SET data_class = 3 WHERE study_id = ?",
                (study.study_id,),
            )
        r_d3 = client.get(f"/research/packages/{rec.package_id}")
        assert r_d3.status_code == 403, r_d3.text
    finally:
        client.close()
        eng.shutdown_dbos()


def test_w8_s1_10_hotspot_update_rejects_whitespace_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """update_hotspot must reject whitespace-only title and PATCH route returns 400."""
    monkeypatch.setenv("BACMAP_WEB_AUTH", "disabled")
    svc = HotspotService(tmp_path)
    hs = svc.create_hotspot("Valid Title", actor="t")

    with pytest.raises(QueryValidationError):
        svc.update_hotspot(hs.hotspot_id, title="   ", actor="t")

    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        r = client.patch(
            f"/api/v1/research/hotspots/{hs.hotspot_id}",
            json={"title": "   "},
        )
        assert r.status_code == 400, r.text
    finally:
        client.close()
        eng.shutdown_dbos()


def test_w8_s1_11_create_task_ownership_checks_canonical_stripped_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Role.USER submitting analyze with whitespace-padded own sample ID must match owner cleanly."""
    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("alice", "alice-pass", Role.USER)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-A", owner_user_id="alice")
    with IsolateService(db) as isolates:
        isolates.ensure("S-ALICE", specimen_id="SP-A", owner_user_id="alice")

    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        _login(client, "alice", "alice-pass")
        # Leading/trailing whitespace in list element: submit_task_payload strips it,
        # so ownership check against canonical params["samples"] must succeed (200), not false-403!
        res = client.post(
            "/api/v1/tasks",
            headers=_csrf(client),
            json={"task_type": "analyze", "samples": ["  S-ALICE  "]},
        )
        assert res.status_code == 200, res.text
    finally:
        client.close()
        eng.shutdown_dbos()
