"""Web curate 候选预览与审批视图（v1.10.101）。

契约：
- ``POST /api/v1/curate/preview`` 是只读计算（不建任务、不写 baseline_candidates），
  返回的视图与同一 scope 的 curate 任务持久化候选经 ``GET /tasks/{id}/baseline-candidate``
  取回的视图逐字段一致（所见即所签）；
- 角色门与提交 curate 任务一致（Role.USER 403）；scope 经 ``CurateParams`` 校验；
- 预览为 ``metadata_ok`` 排除项附带 ``missing`` 提示，审批视图不附带（候选已冻结）；
- ``CurateScope`` 接受 ``representative_dataset``（CLI/计划路径此前被 extra=forbid 拒绝）；
- ``_map_workflow_outcome`` 兼容单数 ``gate``（curate 待审批任务的 message 不再是 ``{}``）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.interfaces.web import create_app
from bacmap.store import baseline
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService
from bacmap.tasks.params import CurateParams
from bacmap.tasks.spec import TaskState, TaskType


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    """鉴权测试对本地 [debug] enabled 配置免疫（debug 下 Web 免鉴权）。"""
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


@pytest.fixture
def curate_home(tmp_path: Path) -> Path:
    """三株：SAM-001 合格；SAM-BAD 物种不受支持；SAM-NOMETA 缺元数据。无 GOM/runs（legacy 绑定）。"""
    for strain, summary in (
        ("SAM-001", _sal_summary("SAM-001")),
        ("SAM-BAD", _sal_summary("SAM-BAD", species="Listeria")),
        ("SAM-NOMETA", _sal_summary("SAM-NOMETA")),
    ):
        rep = tmp_path / "results" / strain / "report"
        rep.mkdir(parents=True)
        (rep / f"{strain}_summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    with StrainMetadataService(tmp_path / "data" / "bacmap.sqlite") as meta:
        meta.upsert(
            "SAM-001",
            {"isolation_date": "2025-06-01", "province": "Guangdong", "sample_source": "food"},
        )
        meta.upsert(
            "SAM-BAD",
            {"isolation_date": "2025-06-02", "province": "Guangdong", "sample_source": "food"},
        )  # 元数据齐全：只因物种不受支持而排除
        meta.upsert("SAM-NOMETA", {"province": "Guangdong"})  # 缺日期与来源
    return tmp_path


@pytest.fixture
def env(curate_home):
    engine = eng.DbosTaskEngine(curate_home)
    yield engine, TestClient(create_app(engine))
    eng.shutdown_dbos()


def _comparable(view: dict) -> dict:
    """去掉预览独有/天然不同的字段后比较：computed_in_ms、excluded[].missing、
    gate.evaluated_at（实时评估 vs 持久化时刻）与 gate.manifest_sha256（仅持久化时绑定）。"""
    out = json.loads(json.dumps(view))
    out.pop("computed_in_ms", None)
    out["gate"].pop("evaluated_at", None)
    out["gate"].pop("manifest_sha256", None)
    for item in out.get("excluded", []):
        item.pop("missing", None)
    return out


class TestPreviewMatchesPersistedCandidate:
    def test_same_scope_same_view(self, env, curate_home):
        engine, c = env
        preview = c.post("/api/v1/curate/preview", json={"scope": {}})
        assert preview.status_code == 200, preview.text
        view = preview.json()
        assert view["schema"] == "bacmap.curate_candidate_view/1"
        assert view["n_strains"] == 1 and view["n_excluded"] == 2 and view["n_scanned"] == 3
        assert [s["strain_id"] for s in view["strains"]] == ["SAM-001"]
        assert view["strains"][0]["isolation_date"] == "2025-06-01"
        reasons = {e["strain_id"]: e["reason"] for e in view["excluded"]}
        assert reasons == {"SAM-BAD": "analysis_ok", "SAM-NOMETA": "metadata_ok"}
        assert view["gate"]["gate"] == "baseline_release" and view["gate"]["verdict"] == "pass"
        assert isinstance(view["computed_in_ms"], int)
        # 预览不建任务、不写候选库
        assert engine.list_tasks() == []
        assert not (curate_home / "baseline.sqlite").exists()
        # 无本机绝对路径泄漏
        assert str(curate_home) not in preview.text

        tid = engine.submit(TaskType.CURATE, {"scope": {}}, "curator")
        deadline = time.time() + 30
        while time.time() < deadline and engine.status(tid).state is TaskState.RUNNING:
            time.sleep(0.2)
        assert engine.status(tid).state is TaskState.AWAITING_APPROVAL
        stored = c.get(f"/api/v1/tasks/{tid}/baseline-candidate")
        assert stored.status_code == 200, stored.text
        assert _comparable(stored.json()) == _comparable(view)
        assert stored.json()["computed_in_ms"] is None
        assert all("missing" not in e for e in stored.json()["excluded"])

    def test_pathogen_scope_filters(self, env):
        _, c = env
        view = c.post("/api/v1/curate/preview", json={"scope": {"pathogen": "Salmonella"}}).json()
        assert view["n_excluded"] == 1  # SAM-BAD（Listeria）被范围过滤掉
        assert view["scope"] == {"pathogen": "Salmonella"}

    def test_scope_string_json_accepted(self, env):
        _, c = env
        r = c.post("/api/v1/curate/preview", json={"scope": '{"pathogen": "Salmonella"}'})
        assert r.status_code == 200 and r.json()["scope"] == {"pathogen": "Salmonella"}


class TestPreviewHintsAndValidation:
    def test_missing_metadata_hints(self, env):
        _, c = env
        view = c.post("/api/v1/curate/preview", json={"scope": {}}).json()
        by_id = {e["strain_id"]: e for e in view["excluded"]}
        assert by_id["SAM-NOMETA"]["missing"] == ["isolation_date", "sample_source"]
        assert "missing" not in by_id["SAM-BAD"]
        # city 可替代 province
        assert baseline.metadata_db_path(env[0].home).name == "bacmap.sqlite"

    def test_no_metadata_db_gives_full_missing_without_creating_db(self, tmp_path):
        for strain in ("SAM-X",):
            rep = tmp_path / "results" / strain / "report"
            rep.mkdir(parents=True)
            (rep / f"{strain}_summary.json").write_text(json.dumps(_sal_summary(strain)))
        engine = eng.DbosTaskEngine(tmp_path)
        try:
            c = TestClient(create_app(engine))
            view = c.post("/api/v1/curate/preview", json={}).json()
            assert view["excluded"][0]["missing"] == [
                "isolation_date",
                "province",
                "sample_source",
            ]
        finally:
            eng.shutdown_dbos()

    def test_bad_scope_rejected(self, env):
        _, c = env
        bad_id = c.post("/api/v1/curate/preview", json={"scope": {"strains": ["bad id!"]}})
        assert bad_id.status_code == 400
        not_object = c.post("/api/v1/curate/preview", json={"scope": "[]"})
        assert not_object.status_code == 400
        unknown = c.post("/api/v1/curate/preview", json={"scope": {"nope": 1}})
        assert unknown.status_code == 400
        bad_rep = c.post(
            "/api/v1/curate/preview",
            json={"scope": {"representative_dataset": {"ISO": ""}}},
        )
        assert bad_rep.status_code == 400


class TestTaskCandidateEndpoint:
    def test_404_for_non_curate_and_unknown(self, env):
        engine, c = env
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "cli")
        assert c.get(f"/api/v1/tasks/{tid}/baseline-candidate").status_code == 404
        assert c.get("/api/v1/tasks/nope/baseline-candidate").status_code == 404

    def test_curate_task_without_candidate_is_404(self, env, monkeypatch):
        """候选尚未写入（任务刚开始）或写入失败时 404，而不是 500。"""
        engine, c = env
        monkeypatch.setattr(baseline, "save_candidate", lambda *a, **k: None)
        tid = engine.submit(TaskType.CURATE, {"scope": {}}, "curator")
        deadline = time.time() + 30
        while time.time() < deadline and engine.status(tid).state is TaskState.RUNNING:
            time.sleep(0.2)
        assert engine.status(tid).state is TaskState.AWAITING_APPROVAL
        assert c.get(f"/api/v1/tasks/{tid}/baseline-candidate").status_code == 404


class TestPreviewRoleGate:
    @pytest.fixture
    def accounts(self, curate_home, monkeypatch):
        from bacmap.tasks.engine import task_engine

        monkeypatch.setenv("BACMAP_WEB_AUTH", "accounts")
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: p["task_id"])
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        with UserService(curate_home / "data" / "bacmap.sqlite") as users:
            users.create("alice", "alice-pass", Role.USER)
            users.create("analyst", "analyst-pass", Role.ANALYST)
        engine = eng.DbosTaskEngine(curate_home)
        client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
        yield engine, client
        eng.shutdown_dbos()

    def _login(self, client: TestClient, username: str, password: str) -> dict[str, str]:
        r = client.post(
            "/api/v1/auth/login",
            json={"username": username, "password": password, "next": "/console/"},
        )
        assert r.status_code == 200, r.text
        return {"x-csrf-token": client.cookies.get("bacmap_csrf", "")}

    def test_user_forbidden_analyst_allowed(self, accounts):
        _, client = accounts
        headers = self._login(client, "alice", "alice-pass")
        r = client.post("/api/v1/curate/preview", json={"scope": {}}, headers=headers)
        assert r.status_code == 403
        headers = self._login(client, "analyst", "analyst-pass")
        r = client.post("/api/v1/curate/preview", json={"scope": {}}, headers=headers)
        assert r.status_code == 200 and r.json()["n_strains"] == 1

    def test_requires_csrf_in_accounts_mode(self, accounts):
        _, client = accounts
        self._login(client, "analyst", "analyst-pass")
        assert client.post("/api/v1/curate/preview", json={"scope": {}}).status_code == 403


class TestPathogenMatches:
    """scope.pathogen 匹配：下拉给的是空格形显示名，结果里是下划线 gside 标签。"""

    def test_normalises_underscores_and_case(self):
        assert baseline.pathogen_matches("Vibrio parahaemolyticus", "Vibrio_parahaemolyticus")
        assert baseline.pathogen_matches("salmonella", "Salmonella_enterica")

    def test_legacy_genus_only_verdict_matches_narrower_scope(self):
        assert baseline.pathogen_matches("Salmonella_enterica", "Salmonella")
        assert baseline.pathogen_matches("Salmonella enterica", "Salmonella")

    def test_different_species_of_same_genus_do_not_match(self):
        assert not baseline.pathogen_matches("Shigella boydii", "Shigella_flexneri")
        assert not baseline.pathogen_matches("Campylobacter coli", "Campylobacter_jejuni")

    def test_build_candidate_uses_it(self, curate_home):
        rep = curate_home / "results" / "SAM-VP" / "report"
        rep.mkdir(parents=True)
        (rep / "SAM-VP_summary.json").write_text(
            json.dumps(_sal_summary("SAM-VP", species="Vibrio_parahaemolyticus"))
        )
        c = baseline.build_candidate(curate_home, {"pathogen": "Vibrio parahaemolyticus"})
        assert [e["strain_id"] for e in c["excluded"]] == ["SAM-VP"]  # 进入范围；无元数据被排除


class TestCurateScopeRepresentativeDataset:
    def test_accepts_and_normalises(self):
        params = CurateParams.model_validate(
            {"scope": {"representative_dataset": {" ISO-1 ": " DS-1 "}}}
        )
        assert params.scope.representative_dataset == {"ISO-1": "DS-1"}

    def test_rejects_empty_values(self):
        with pytest.raises(ValidationError):
            CurateParams.model_validate({"scope": {"representative_dataset": {"ISO-1": ""}}})


class TestOutcomeGateFallback:
    def test_singular_gate_surfaces_in_message(self):
        gate = {"gate": "baseline_release", "verdict": "pass", "details": {"n_strains": 1}}
        state, message = eng._map_workflow_outcome(
            "SUCCESS", {"status": "AWAITING_APPROVAL", "gate": gate}, None
        )
        assert state is TaskState.AWAITING_APPROVAL
        assert json.loads(message or "{}") == gate

    def test_plural_gates_still_win(self):
        gates = {"SAM-001": {"gate": "analysis_claims", "verdict": "pass"}}
        _, message = eng._map_workflow_outcome(
            "SUCCESS", {"status": "AWAITING_APPROVAL", "gate": {"gate": "x"}, "gates": gates}, None
        )
        assert json.loads(message or "{}") == gates
