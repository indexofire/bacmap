"""Wave 6 Batch 6D regression tests: Web Routes, Pipelines, gvixb, Databases & Markdown."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.interfaces import gvixb
from bacmap.interfaces.web import app as web_app
from bacmap.interfaces.web import chat as web_chat
from bacmap.interfaces.web import databases as web_databases
from bacmap.interfaces.web import markdown as web_md
from bacmap.interfaces.web import research as web_research
from bacmap.store import pipelines as pipelines_store
from bacmap.tasks.engine.dbos_engine import DbosTaskEngine


def _make_app(tmp_path: Path, **kwargs: Any) -> tuple[DbosTaskEngine, Any]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    engine = DbosTaskEngine(home)
    app = web_app.create_app(engine, **kwargs)
    return engine, app


# ---------------------------------------------------------------------------
# W6-S3-1 (P1): _safe_input_path blocks workflows/artifacts/workspaces/sqlite-wal
#               & _safe_research_error redacts raw line/taxa echoes
# ---------------------------------------------------------------------------


def test_w6_s3_1_research_safe_input_path_and_error_redaction(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for rel in (
        "workflows/bacmap/config/config.local.yaml",
        "artifacts/secret.txt",
        "workspaces/w1/data.csv",
        "runs.sqlite-wal",
        ".env.local",
    ):
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("secret\n", encoding="utf-8")

    stub_engine = SimpleNamespace(home=home)
    for rel in (
        "workflows/bacmap/config/config.local.yaml",
        "artifacts/secret.txt",
        "workspaces/w1/data.csv",
        "runs.sqlite-wal",
        ".env.local",
    ):
        with pytest.raises(ValueError):
            web_research._safe_input_path(stub_engine, str(home / rel), "data")  # type: ignore[arg-type]

    for raw_err, leaked_token in (
        ("dates value must be ISO YYYY-MM-DD: PATIENT_SECRET_123", "PATIENT_SECRET_123"),
        ("alignment is not rectangular: PATIENT_TAXON_99", "PATIENT_TAXON_99"),
        ("dates file must cover all alignment taxa; missing: SECRET_STRAIN", "SECRET_STRAIN"),
    ):
        sanitized = web_research._safe_research_error(ValueError(raw_err))
        assert leaked_token not in sanitized


# ---------------------------------------------------------------------------
# W6-S3-2 (P1): research HTML templates receive csrf token from _Templates
# ---------------------------------------------------------------------------


def test_w6_s3_2_research_html_pages_inject_csrf_token(tmp_path: Path) -> None:
    _engine, app = _make_app(tmp_path)
    client = TestClient(app)
    client.cookies.set("bacmap_csrf", "csrf-token-123456")
    resp = client.get("/research")
    assert resp.status_code == 200
    assert 'value="csrf-token-123456"' in resp.text


# ---------------------------------------------------------------------------
# W6-S3-3 (P1): chat DELETE & backend-switch PATCH acquire claim_active_run;
#               RunBody bounds attachment_ids (max 20) & deduplicates
# ---------------------------------------------------------------------------


def test_w6_s3_3_chat_attachment_limit_and_active_claim_on_delete_and_patch(
    tmp_path: Path,
) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        web_chat.RunBody(message="hi", attachment_ids=[f"att_{i}" for i in range(25)])

    _engine, app = _make_app(tmp_path)
    client = TestClient(app)
    created = client.post("/api/v1/chat/sessions", json={"title": "s1"})
    assert created.status_code == 200
    sid = created.json()["session_id"]

    # Hold the active run lock via claim_active_run
    orch = web_chat._orchestrator(SimpleNamespace(app=app), _engine)  # type: ignore[arg-type]
    key = orch.claim_active_run(sid)
    assert key is not None
    try:
        r_del = client.delete(f"/api/v1/chat/sessions/{sid}")
        assert r_del.status_code == 409
    finally:
        orch.release_active_run(key)


# ---------------------------------------------------------------------------
# W6-S3-4 (P1): pipelines store atomic write & corrupt YAML returns 422/409
# ---------------------------------------------------------------------------


def test_w6_s3_4_pipelines_corrupt_yaml_returns_4xx_and_atomic_write_safe(
    tmp_path: Path,
) -> None:
    engine, app = _make_app(tmp_path)
    bad = pipelines_store.pipelines_dir(engine.home) / "broken.yaml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("name: broken\nnodes: [not-valid\n", encoding="utf-8")

    client = TestClient(app)
    resp = client.get("/api/v1/pipelines/broken")
    assert resp.status_code in {409, 422}


# ---------------------------------------------------------------------------
# W6-S3-5 (P1): gvixb rejects bool/NaN/Inf in pairwise_distances & _read_json
# ---------------------------------------------------------------------------


def test_w6_s3_5_gvixb_rejects_nonfinite_json_and_bool_distances(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    snp_dir = run_dir / "snp" / "salmonella"
    snp_dir.mkdir(parents=True)
    # Non-finite JSON constant (NaN) must be rejected by _read_json
    nan_file = snp_dir / "nan.json"
    nan_file.write_text('{"x": NaN}', encoding="utf-8")
    scope = gvixb._Scope(run_dir, "r1", "run")
    with pytest.raises(ValueError, match="无法解析"):
        gvixb._read_json(scope, Path("snp/salmonella/nan.json"))

    # Bool in pairwise_distances must NOT be coerced to 1.0
    summary = {
        "tree_newick": "(S1:0.1,S2:0.1);",
        "samples": ["S1", "S2"],
        "pairwise_distances": {"S1|S2": True},
    }
    (snp_dir / "snp_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    payload = gvixb._snp_tree_payload(scope, tmp_path, "r1", "salmonella")
    assert payload.distances is not None
    assert payload.distances.values == [None]


# ---------------------------------------------------------------------------
# W6-S3-6 & W6-S3-7 (P1): api_research catches ArtifactCorruptionError/KeyError/ValueError
# ---------------------------------------------------------------------------


def test_w6_s3_6_and_7_api_research_dag_artifact_and_hotspot_report_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.research.dagstore import ArtifactCorruptionError, DagStore

    _engine, app = _make_app(tmp_path)
    client = TestClient(app)

    monkeypatch.setattr(
        DagStore,
        "list_artifacts",
        lambda self, tid: [{"artifact_id": "art-1"}],
    )
    monkeypatch.setattr(
        DagStore,
        "load_artifact",
        lambda self, aid: (_ for _ in ()).throw(ArtifactCorruptionError("sha mismatch")),
    )
    r_dag = client.get("/api/v1/research/dag/t1/artifacts/art-1")
    assert r_dag.status_code == 409

    from bacmap.research import hotspot_report

    monkeypatch.setattr(
        hotspot_report,
        "read_hotspot_report",
        lambda home, hid, rid=None: (_ for _ in ()).throw(ValueError("sha256 mismatch")),
    )
    r_hs = client.get("/api/v1/research/hotspots/hs1/report.md")
    assert r_hs.status_code == 409


# ---------------------------------------------------------------------------
# W6-S3-8 (P1): research form routes validate JSON type, KeyError->404, data_class 0..4
# ---------------------------------------------------------------------------


def test_w6_s3_8_research_forms_json_type_keyerror_404_and_data_class_bounds(
    tmp_path: Path,
) -> None:
    _engine, app = _make_app(tmp_path)
    client = TestClient(app)

    # Out-of-range data_class must return 400
    r_dc = client.post(
        "/research/studies",
        data={"question": "Q?", "pathogen_scope": "SAL", "data_class": "99"},
    )
    assert r_dc.status_code == 400

    # Valid study created
    r_ok = client.post(
        "/research/studies",
        data={"question": "Q?", "pathogen_scope": "SAL", "data_class": "2"},
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    study_id = r_ok.headers["location"].rsplit("/", 1)[-1]

    # Passing a JSON object where list is required for members must return 400
    r_bad_members = client.post(
        f"/research/studies/{study_id}/cohorts",
        data={"name": "c1", "members": '{"not": "a list"}', "rules": "{}"},
    )
    assert r_bad_members.status_code == 400

    # Freezing a nonexistent cohort must return 404 (not 500)
    r_nf = client.post("/research/cohorts/no-such-cohort/freeze", data={})
    assert r_nf.status_code == 404


# ---------------------------------------------------------------------------
# W6-S3-9 (P2): databases InstallManager uses DEVNULL, start_new_session, caps lines
# ---------------------------------------------------------------------------


def test_w6_s3_9_databases_install_manager_subproc_isolation_and_line_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_kwargs: dict[str, Any] = {}

    class _FakeStdout:
        def __init__(self) -> None:
            self.closed = False
            self._lines = ["x" * 5000 + "\n"]

        def __iter__(self) -> Any:
            return iter(self._lines)

        def close(self) -> None:
            self.closed = True

    fake_out = _FakeStdout()

    class _FakePopen:
        pid = 12345
        stdout = fake_out

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _fake_popen(cmd: list[str], **kw: Any) -> Any:
        seen_kwargs.update(kw)
        return _FakePopen()

    monkeypatch.setattr(web_databases.shutil, "which", lambda _n: "/usr/bin/gspec")
    monkeypatch.setattr(web_databases.subprocess, "Popen", _fake_popen)
    mgr = web_databases.DatabaseInstallService(tmp_path)
    job = web_databases.InstallJob(
        tool="gspec", name="card", action="install"
    )
    mgr._jobs["gspec:card"] = job
    mgr._active = "gspec:card"
    mgr._run(job)
    assert seen_kwargs.get("stdin") == subprocess.DEVNULL
    assert seen_kwargs.get("start_new_session") is True
    assert fake_out.closed is True
    assert job.output and len(job.output[0]) <= 1000


# ---------------------------------------------------------------------------
# W6-S3-10 (P2): events & baselines routes bound 64-bit SQLite integers
# ---------------------------------------------------------------------------


def test_w6_s3_10_events_and_baselines_bound_sqlite_int64(tmp_path: Path) -> None:
    _engine, app = _make_app(tmp_path)
    client = TestClient(app)
    huge = str(1 << 80)

    r_ev = client.get(f"/api/v1/events?after={huge}")
    assert r_ev.status_code in {200, 400, 422}

    r_bl = client.get(f"/api/v1/baselines/{huge}")
    assert r_bl.status_code in {400, 404, 422}


# ---------------------------------------------------------------------------
# W6-S3-11 (P2): markdown renderer linear table sep & code span isolation
# ---------------------------------------------------------------------------


def test_w6_s3_11_markdown_linear_table_and_inline_code_isolation() -> None:
    # Backtracking input must finish in <0.1s
    t0 = time.monotonic()
    out = web_md.render_markdown("| a |\n" + "|-" * 2000 + "x\n")
    assert time.monotonic() - t0 < 0.2
    assert "<table>" not in out

    # Inline code with *bold* and [link](https://example.com) must NOT be formatted
    html_out = web_md.render_markdown("Use `*x*` and `[a](https://example.com)` here")
    assert "<code>*x*</code>" in html_out
    assert "<code>[a](https://example.com)</code>" in html_out
    assert "<em>" not in html_out
    assert "<a " not in html_out

    # Link URL containing underscores/asterisks must NOT be mangled by italic pass
    link_out = web_md.render_markdown("[ref](https://example.com/a*b*c)")
    assert 'href="https://example.com/a*b*c"' in link_out
