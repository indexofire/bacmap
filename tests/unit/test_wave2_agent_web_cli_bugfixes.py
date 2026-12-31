"""Wave 2 Batch 2B-2 确认缺陷复现与回归测试（agent / interfaces / web / cli / frontend 9 项实测问题）。"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.agent.chat.agui import (
    AgUiEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
)
from bacmap.agent.chat.config import WebChatConfig
from bacmap.agent.chat.service import ChatOrchestrator
from bacmap.agent.chat.types import ChatActor, ChatRunContext
from bacmap.agent.llm.chat import _PlanTooling, _SideEventBuffer
from bacmap.application.plans import PlanService
from bacmap.core.pipeline.definitions import BUILTIN_PIPELINES, pipeline_to_yaml
from bacmap.interfaces.cli import update_cmd
from bacmap.interfaces.cli.main import build_parser
from bacmap.interfaces.mcp.profiles import resolve_profile
from bacmap.interfaces.web.app import create_app
from bacmap.interfaces.web.chat import _sse_with_keepalive
from bacmap.research import phylo
from bacmap.store.chat import ChatStore
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tasks.params import AnalyzeParams
from bacmap.tools.spec import DataClass


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_tagged_checkout(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True)
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "README.md").write_text("v0.1.0\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "tag", "v0.1.0")
    _git(seed, "push", "-q", "origin", "HEAD", "--tags")
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    _git(checkout, "checkout", "-q", "v0.1.0")
    return checkout


class _FastChatBackend:
    async def run_stream(self, ctx: ChatRunContext) -> AsyncIterator[AgUiEvent]:
        yield RunStartedEvent(thread_id=ctx.thread_id, run_id=ctx.run_id)
        yield TextMessageContentEvent(message_id="m1", delta="ok")
        yield RunFinishedEvent(thread_id=ctx.thread_id, run_id=ctx.run_id)


class TestWave2AgentWebCliBugfixes:
    def test_phylo_submit_rejects_forged_profile_json_outside_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outside = tmp_path / "outside.fasta"
        outside.write_text(
            ">T1\nACGTACGTACGT\n>T2\nACGTACGTACGA\n>T3\nACGTACGTACGC\n>T4\nACGTACGTACGG\n",
            encoding="utf-8",
        )
        home = tmp_path / "home"
        home.mkdir()
        dummy = home / "dummy.fasta"
        dummy.write_text(">A\nACGT\n", encoding="utf-8")
        prof = phylo.profile_alignment(str(outside))
        plan = phylo.recommend_plan(prof, "bayesian")

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            resp = client.post(
                "/research/phylo",
                data={
                    "alignment": str(dummy),
                    "profile_json": json.dumps(prof.model_dump(mode="json", by_alias=True)),
                    "plan_json": json.dumps(plan.model_dump(mode="json", by_alias=True)),
                    "action": "xml",
                },
            )
            assert list((home / "research" / "phylo").glob("*.xml")) == []
            assert "must be inside the bacmap home directory" in resp.text or (
                "does not match alignment path" in resp.text
            )
        finally:
            eng.shutdown_dbos()

    def test_mcp_profiles_honor_global_ai_max_data_class(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BACMAP_DEBUG", raising=False)
        monkeypatch.delenv("BACMAP_DEBUG_ALLOW_CLOUD_D4", raising=False)

        (tmp_path / "config.toml").write_text(
            '[mcp]\nallow_local_trusted = true\n\n'
            '[llm.data_policy]\ncloud_max_data_class = "D2"\nai_max_data_class = "D2"\n',
            encoding="utf-8",
        )
        assert resolve_profile("local-trusted", tmp_path, "stdio").max_data_class == DataClass.D2

        (tmp_path / "config.toml").write_text(
            '[llm.data_policy]\ncloud_max_data_class = "D2"\nai_max_data_class = "D0"\n',
            encoding="utf-8",
        )
        assert resolve_profile("cloud", tmp_path, "stdio").max_data_class == DataClass.D0

    def test_web_chat_plan_tooling_blocks_host_yaml_pipeline_and_user_host_dirs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        outside_dir = tmp_path / "secret_dir"
        outside_dir.mkdir()
        (outside_dir / "s1.fasta").write_text(">c1\nACGT\n", encoding="utf-8")
        outside_yaml = tmp_path / "evil.yaml"
        outside_yaml.write_text(
            pipeline_to_yaml(BUILTIN_PIPELINES["fast-surveillance"]), encoding="utf-8"
        )

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            user_actor = ChatActor(
                user_id="u1",
                username="alice",
                role="user",
                can_read_all=False,
                can_confirm_plans=False,
                is_admin=False,
                internal_role="",
            )
            tooling = _PlanTooling(
                PlanService(engine, engine.db),
                engine,
                user_actor,
                _SideEventBuffer(),
            )
            r1 = json.loads(
                tooling.create_plan(
                    [AnalyzeParams(samples=["S1"], pipeline=str(outside_yaml))], "t"
                )
            )
            assert "error" in r1 and "plan_id" not in r1

            r2 = json.loads(
                tooling.create_plan([AnalyzeParams(fasta_dir=str(outside_dir))], "t")
            )
            assert "error" in r2 and "plan_id" not in r2

            # Role.USER also cannot plan analyze for another user's sample
            r3 = json.loads(tooling.create_plan([AnalyzeParams(samples=["FOREIGN1"])], "t"))
            assert "error" in r3 and "plan_id" not in r3
        finally:
            eng.shutdown_dbos()

    def test_agui_active_run_token_prevents_triple_release_lock_drop(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "chat_home"
        home.mkdir()
        db = home / "data" / "bacmap.sqlite"
        with ChatStore(db) as store:
            sess = store.create_session("u1", title="t", backend_id="builtin")
        actor = ChatActor(
            user_id="u1",
            username="alice",
            role="admin",
            can_read_all=True,
            can_confirm_plans=True,
            is_admin=True,
            internal_role="",
        )
        orch = ChatOrchestrator(
            home,
            engine=None,
            chat_config=WebChatConfig(mode="builtin"),
            builtin_backend_factory=_FastChatBackend,
        )

        async def _scenario() -> bool:
            key1 = orch.claim_active_run(sess.session_id)
            sse1 = _sse_with_keepalive(
                orch.stream_run(sess.session_id, "hi", actor, _claimed_key=key1),
                release_cb=lambda: orch.release_active_run(key1),
            )
            await sse1.__anext__()
            await asyncio.sleep(0.05)
            key2 = orch.claim_active_run(sess.session_id)
            try:
                async for _ in sse1:
                    pass
                return orch.is_session_active(sess.session_id)
            finally:
                orch.release_active_run(key2)

        assert asyncio.run(_scenario()) is True

    def test_bacmap_update_runs_post_checkout_migrations_even_if_pre_pending_zero(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        calls: list[list[str]] = []

        def fake_subproc(
            cmd: list[str], **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([{"db": "tasks.sqlite", "from": 1, "to": 2, "changed": True}]),
                stderr="",
            )

        monkeypatch.setattr(update_cmd.subprocess, "run", fake_subproc)
        args = build_parser().parse_args(["update", "--home", str(home), "--no-restart"])
        applied = update_cmd._update_databases(
            home,
            [{"db": "tasks.sqlite", "current": 1, "latest": 1, "pending": 0}],
            args,
            code_updated=True,
            repo=repo,
        )
        assert calls, "expected post-checkout subprocess migration invocation"
        assert applied and applied[0]["to"] == 2

    def test_bacmap_update_unknown_tag_system_exit_and_json_stdout_valid(
        self, tmp_path: Path
    ) -> None:
        checkout = _init_tagged_checkout(tmp_path)
        home = tmp_path / "home"
        home.mkdir()

        plan = update_cmd.plan_update(checkout, home, requested="v9.9.9-missing")
        args = build_parser().parse_args(
            [
                "update",
                "--repo",
                str(checkout),
                "--home",
                str(home),
                "--tag",
                "v9.9.9-missing",
                "--skip-deps",
                "--no-restart",
            ]
        )
        with pytest.raises(SystemExit):
            update_cmd._apply_release(checkout, plan, args)

        args_json = build_parser().parse_args(
            [
                "update",
                "--repo",
                str(checkout),
                "--home",
                str(home),
                "--skip-deps",
                "--no-restart",
                "--json",
            ]
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            update_cmd.run_update(args_json)
        parsed = json.loads(buf.getvalue())
        assert parsed["action"] == "none"

    def test_curate_preview_closes_metadata_service_connection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import sqlite3

        from bacmap.store import _sqlite as sqlite_mod

        home = tmp_path / "curate_home"
        home.mkdir()
        meta_db = home / "data" / "bacmap.sqlite"
        with StrainMetadataService(meta_db):
            pass

        # Seed one strain summary missing metadata so preview reads meta_db.
        rep_dir = home / "results" / "S_PREV_01" / "report"
        rep_dir.mkdir(parents=True)
        (rep_dir / "S_PREV_01_summary.json").write_text(
            json.dumps(
                {
                    "sample_id": "S_PREV_01",
                    "species": "Salmonella enterica",
                    "species_code": "SEN",
                    "assembly_qc": {"total_length": 4800000, "num_contigs": 40},
                }
            ),
            encoding="utf-8",
        )

        rw_opened: list[object] = []
        rw_closed: list[object] = []
        orig_init = StrainMetadataService.__init__
        orig_close = StrainMetadataService.close

        def tracked_init(self: Any, *a: Any, **kw: Any) -> None:
            orig_init(self, *a, **kw)
            rw_opened.append(self)

        def tracked_close(self: Any) -> None:
            rw_closed.append(self)
            orig_close(self)

        ro_conns: list[tuple[sqlite3.Connection, bool]] = []
        orig_connect = sqlite_mod.connect_sqlite
        meta_resolved = meta_db.resolve()

        def tracked_connect(path: Path, **kw: Any) -> sqlite3.Connection:
            conn = orig_connect(path, **kw)
            if Path(path).resolve() == meta_resolved:
                ro_conns.append((conn, bool(kw.get("read_only"))))
            return conn

        monkeypatch.setattr(StrainMetadataService, "__init__", tracked_init)
        monkeypatch.setattr(StrainMetadataService, "close", tracked_close)
        monkeypatch.setattr(sqlite_mod, "connect_sqlite", tracked_connect)
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(create_app(engine), base_url="http://127.0.0.1:8800")
            resp = client.post("/api/v1/curate/preview", json={"scope": {}})
            assert resp.status_code == 200
            assert len(rw_closed) == len(rw_opened)
            assert len(ro_conns) >= 1
            for conn, was_ro in ro_conns:
                assert was_ro is True
                with pytest.raises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
        finally:
            eng.shutdown_dbos()

    def test_cohort_builder_post_unknown_study_returns_404(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "study_home"
        home.mkdir()
        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)
        engine = eng.DbosTaskEngine(home)
        try:
            client = TestClient(
                create_app(engine), base_url="http://127.0.0.1:8800", raise_server_exceptions=True
            )
            resp = client.post(
                "/research/studies/nonexistent-study/cohorts/builder",
                data={"action": "preview"},
            )
            assert resp.status_code == 404
        finally:
            eng.shutdown_dbos()

    def test_dag_view_vue_guards_timers_against_unmount(self) -> None:
        vue_src = (
            Path(__file__).resolve().parents[2]
            / "frontend"
            / "src"
            / "views"
            / "DagView.vue"
        ).read_text(encoding="utf-8")
        assert "let unmounted = false" in vue_src
        assert "unmounted = true" in vue_src
        assert "if (unmounted) return" in vue_src
