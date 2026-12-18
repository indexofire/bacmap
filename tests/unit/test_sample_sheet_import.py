"""Web XLSX 测序数据登记表：模板下载、上传校验、任务内登记（v1.10.97）。"""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.web import create_app
from bacmap.tasks.params import AnalyzeParams
from bacmap.workflow.samples_registry import (
    register_sample_sheet_file,
    register_sample_sheet_rows,
)


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


def _xlsx(rows: list[list[object]], headers: list[str] | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "samples"
    ws.append(
        headers
        or [
            "sample",
            "species",
            "R1",
            "R2",
            "longread",
            "assembly",
            "isolate",
            "platform",
            "specimen",
        ]
    )
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _reads(home: Path, name: str) -> Path:
    path = home / "reads" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@read\nACGT\n+\nIIII\n", encoding="utf-8")
    return path.resolve()


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    from bacmap.tasks.engine import task_engine

    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    engine = eng.DbosTaskEngine(tmp_path)
    yield engine, TestClient(create_app(engine)), tmp_path
    eng.shutdown_dbos()


def _post_sheet(
    client: TestClient,
    data: bytes,
    *,
    filename: str = "samples.xlsx",
    panels: str | None = None,
    headers: dict[str, str] | None = None,
):
    form = (
        {"panel_databases": panels, "panel_databases_set": "true"}
        if panels is not None
        else {}
    )
    return client.post(
        "/api/v1/sample-sheet/import",
        files={
            "file": (
                filename,
                data,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        data=form,
        headers=headers or {},
    )


def test_template_download_has_standard_columns_and_instructions(env):
    _engine, client, _home = env
    response = client.get("/api/v1/sample-sheet/template.xlsx")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "bacmap_samples_template.xlsx" in response.headers["content-disposition"]
    wb = load_workbook(io.BytesIO(response.content), read_only=True)
    try:
        assert wb.sheetnames[0] == "samples"
        assert "填写说明" in wb.sheetnames
        headers = [cell.value for cell in next(wb["samples"].iter_rows(max_row=1))]
        assert headers == [
            "sample",
            "species",
            "R1",
            "R2",
            "longread",
            "assembly",
            "isolate",
            "platform",
            "specimen",
        ]
        text = "\n".join(
            str(cell[0] or "") for cell in wb["填写说明"].iter_rows(values_only=True)
        )
        assert "SEN=肠道沙门菌" in text and "SBO=邦戈尔沙门菌" in text
        assert "SDY" in text and "SFL" in text and "SBY" in text and "SSO" in text
        assert "/data/run42/1_R1.fq.gz" in text or "绝对路径" in text
    finally:
        wb.close()


def test_upload_xlsx_creates_analyze_task_and_registers_in_workflow_step(env):
    _engine, client, home = env
    r1 = _reads(home, "1_R1.fq.gz")
    r2 = _reads(home, "1_R2.fq.gz")
    data = _xlsx(
        [["1", "Salmonella_enterica", str(r1), str(r2), "", "", "", "ilm", ""]]
    )
    response = _post_sheet(client, data, panels="vfdb,card")
    assert response.status_code == 200, response.text
    task = response.json()
    assert task["task_type"] == "analyze" and task["state"] == "running"
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        raw = conn.execute(
            "SELECT params_json FROM tasks WHERE task_id = ?", (task["task_id"],)
        ).fetchone()[0]
    params = json.loads(raw)
    upload_id = params["sample_sheet_id"]
    assert len(upload_id) == 32
    assert params["panel_databases"] == ["vfdb", "card"]
    upload_dir = home / "uploads" / "sample_sheets" / upload_id
    assert (upload_dir / "original.xlsx").is_file()
    assert (upload_dir / "rows.json").is_file()
    # 上传动作本身不写 samples.tsv；登记在任务工作流首步发生。
    assert not (home / "workflows" / "bacmap" / "config" / "samples.tsv").exists()
    # 显式空 panel_databases 表示关闭全部通用面板（与手动提交字段语义一致）。
    empty_panels = _post_sheet(client, data, panels="")
    assert empty_panels.status_code == 200, empty_panels.text
    with sqlite3.connect(home / "tasks.sqlite") as conn:
        raw_empty = conn.execute(
            "SELECT params_json FROM tasks WHERE task_id = ?",
            (empty_panels.json()["task_id"],),
        ).fetchone()[0]
    assert json.loads(raw_empty)["panel_databases"] == []

    step = {
        "home": str(home),
        "task_id": task["task_id"],
        "sample_sheet_id": upload_id,
        "owner_user_id": "",
    }
    reg = eng._step_register_inputs(step)
    assert reg["samples"] == ["1"]
    lines = (home / "workflows/bacmap/config/samples.tsv").read_text(
        encoding="utf-8"
    ).splitlines()
    header = lines[0].split("\t")
    row = dict(zip(header, lines[1].split("\t"), strict=False))
    assert row["sample"] == "1"
    assert row["species"] == "SEN"  # Salmonella_enterica → SEN（肠道沙门菌）
    assert row["R1"] == str(r1) and row["R2"] == str(r2)
    assert row["isolate"] == "1" and row["platform"] == "ilm"
    assert len(row["checksum"]) == 64
    # 同一上传 ID 再次执行登记步骤保持幂等（DBOS 重放/重试）
    again = register_sample_sheet_file(home, upload_id)
    assert again["samples"] == ["1"] and again["reused"] == 1


def test_upload_rejects_bad_rows_and_unknown_species_before_creating_task(env):
    _engine, client, home = env
    r1 = _reads(home, "x_R1.fq.gz")
    # R1 缺少配对的 R2
    bad_pair = _xlsx([["x", "SAL", str(r1), "", "", "", "", "", ""]])
    response = _post_sheet(client, bad_pair)
    assert response.status_code == 400
    assert "成对" in response.text
    # 未知物种（SEN 现已对应 Salmonella enterica；此处用无法解析的物种名）
    r2 = _reads(home, "x_R2.fq.gz")
    bad_species = _xlsx([["x", "NoSuch_species", str(r1), str(r2), "", "", "", "", ""]])
    response = _post_sheet(client, bad_species)
    assert response.status_code == 400
    assert "无法识别物种" in response.text and "SEN" in response.text
    # 非 xlsx 扩展名
    response = _post_sheet(client, b"whatever", filename="samples.csv")
    assert response.status_code == 400
    assert not (home / "uploads" / "sample_sheets").exists() or not any(
        (home / "uploads" / "sample_sheets").iterdir()
    )
    assert not list((home / "tasks.sqlite").parent.glob("uploads/sample_sheets/*"))


def test_register_sample_sheet_rows_idempotent_and_conflict_checked(tmp_path: Path):
    home = tmp_path / "home"
    r1 = _reads(home, "a_R1.fq.gz")
    r2 = _reads(home, "a_R2.fq.gz")
    other = _reads(home, "b_R1.fq.gz")
    other.write_text("@read\nTTTT\n+\nIIII\n", encoding="utf-8")
    rows = [
        {
            "sample": "a",
            "species": "Salmonella enterica",
            "R1": str(r1),
            "R2": str(r2),
            "longread": "",
            "assembly": "",
            "isolate": "",
            "platform": "",
            "specimen": "SP-1",
        }
    ]
    first = register_sample_sheet_rows(home, rows)
    second = register_sample_sheet_rows(home, rows)
    assert first["samples"] == second["samples"] == ["a"]
    assert first["added"] == 1 and second["reused"] == 1
    lines = (
        home / "workflows" / "bacmap" / "config" / "samples.tsv"
    ).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # 表头 + 一行，重复上传不重复追加
    changed = [{**rows[0], "R1": str(other)}]
    with pytest.raises(ValueError, match="collision"):
        register_sample_sheet_rows(home, changed)


def test_analyze_params_accept_sample_sheet_id_exclusively():
    sheet_id = "a" * 32
    params = AnalyzeParams(sample_sheet_id=sheet_id)
    assert params.sample_sheet_id == sheet_id
    with pytest.raises(ValueError, match="exactly one"):
        AnalyzeParams(samples=["S1"], sample_sheet_id=sheet_id)
    with pytest.raises(ValueError, match="exactly one"):
        AnalyzeParams()
    with pytest.raises(ValueError):
        AnalyzeParams(sample_sheet_id="not-a-sheet-id")
    with pytest.raises(ValueError, match="species only"):
        AnalyzeParams(sample_sheet_id=sheet_id, species="SAL")


def test_user_role_upload_enforces_csrf_and_target_ownership(tmp_path: Path, monkeypatch):
    """Role.USER 上传：CSRF 必需；他人/无主的 library、isolate、specimen 一律 403。"""
    from bacmap.store.isolates import IsolateService
    from bacmap.store.specimens import SpecimenService
    from bacmap.store.users import Role, UserService
    from bacmap.tasks.engine import task_engine

    monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
    monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("alice", "alice-pass", Role.USER)
        users.create("bob", "bob-pass", Role.USER)
    with SpecimenService(db) as specimens:
        specimens.ensure("SP-BOB", owner_user_id="bob")
    with IsolateService(db) as isolates:
        isolates.ensure("ISO-BOB", specimen_id="SP-BOB", owner_user_id="bob")
    r1 = _reads(tmp_path, "bob_R1.fq.gz")
    r2 = _reads(tmp_path, "bob_R2.fq.gz")
    tsv = tmp_path / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform"
        "\tchecksum\tspecimen\n"
        f"LIB-BOB\tSAL\t{r1}\t{r2}\t\t\tISO-BOB\tilm\t\tSP-BOB\n",
        encoding="utf-8",
    )
    engine = eng.DbosTaskEngine(tmp_path)
    client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
    try:
        login = client.post(
            "/api/v1/auth/login",
            json={"username": "alice", "password": "alice-pass", "next": "/console/"},
        )
        assert login.status_code == 200, login.text
        csrf = {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}
        own_r1 = _reads(tmp_path, "a_R1.fq.gz")
        own_r2 = _reads(tmp_path, "a_R2.fq.gz")
        good = _xlsx(
            [["A1", "SAL", str(own_r1), str(own_r2), "", "", "ISO-NEW", "ilm", "SP-NEW"]]
        )
        no_csrf = _post_sheet(client, good)
        assert no_csrf.status_code == 403
        cases = [
            (["LIB-BOB", "SAL", str(r1), str(r2), "", "", "ISO-BOB", "ilm", "SP-BOB"], "LIB-BOB"),
            (["A2", "SAL", str(own_r1), str(own_r2), "", "", "ISO-BOB", "ilm", ""], "ISO-BOB"),
            (["A3", "SAL", str(own_r1), str(own_r2), "", "", "A3", "ilm", "SP-BOB"], "SP-BOB"),
        ]
        for row, target in cases:
            denied = _post_sheet(client, _xlsx([row]), headers=csrf)
            assert denied.status_code == 403, denied.text
            assert target in denied.text
        allowed = _post_sheet(client, good, headers=csrf)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["submitted_by"] == "alice"
        # 上传只落 uploads/sample_sheets 与任务；samples.tsv 仍只有 Bob 的那一行。
        assert len(tsv.read_text(encoding="utf-8").splitlines()) == 2
    finally:
        client.close()
        eng.shutdown_dbos()
