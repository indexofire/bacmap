"""DbosTaskEngine 回环测试（monkeypatch 管线执行，不跑真实 snakemake）。"""

from __future__ import annotations

import contextlib
import json
import time
from datetime import UTC, datetime

import pytest

import bacmap.tasks.engine.dbos_engine as eng
from bacmap.tasks.spec import Approval, TaskState, TaskType


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    """v1.10.24：任务状态测试对本地 [debug] enabled 配置免疫（debug 下
    status() 对 awaiting_approval 自动审批，状态断言随环境漂移）。"""
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


class _Proc:
    def __init__(self, rc: int) -> None:
        self.returncode = rc


class _NoopArbiter:
    """测试用仲裁器：直通，不探测内存/不访问管理端点。"""

    @contextlib.contextmanager
    def heavy_step(self):
        yield


def _sal_summary() -> dict:
    return {
        "sample": "SAM-001",
        "steps": {
            "species": {"verdict": "Salmonella"},
            "mlst": (
                "FILE\tSCHEME\tST\taroC\tdnaN\themD\thisD\tpurE\tsucA\tthrA\n"
                "contigs\tsalmonella_2\t19\t2\t7\t12\t9\t5\t9\t3"
            ),
            "serotype": {"sistr": "Typhimurium"},
            "amr": {"abricate_card": [{"GENE": "blaCTX-M-15"}]},
            "dec": {},
        },
    }


@pytest.fixture
def engine(tmp_path, monkeypatch):
    rep = tmp_path / "results" / "SAM-001" / "report"
    rep.mkdir(parents=True)
    (rep / "SAM-001_summary.json").write_text(json.dumps(_sal_summary()), encoding="utf-8")
    monkeypatch.setattr(eng, "_run_snakemake", lambda params: _Proc(0))
    monkeypatch.setattr(eng, "_step_create_run", lambda params: {"run_id": "test-run-1"})
    monkeypatch.setattr(eng, "_step_finish_run", lambda run_id, params: None)
    monkeypatch.setattr(eng, "_memory_arbiter", lambda: _NoopArbiter())
    e = eng.DbosTaskEngine(tmp_path)
    yield e
    eng.shutdown_dbos()


def _wait(e: eng.DbosTaskEngine, tid: str, timeout_s: float = 30.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        st = e.status(tid)
        if st.state != TaskState.RUNNING:
            return st
        time.sleep(0.2)
    return e.status(tid)


class TestResolveTaskId:
    """短前缀解析：task list 显示 12 位截断 ID，show/approve/cancel 必须能直接用（git 短 SHA 式）。"""

    @staticmethod
    def _insert(e: eng.DbosTaskEngine, tid: str) -> None:
        now = datetime.now(UTC).isoformat()
        with e._conn() as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (tid, "analyze", "succeeded", "{}", "t", now, now),
            )

    def test_exact_full_id(self, engine):
        self._insert(engine, "a" * 32)
        assert engine.resolve_task_id("a" * 32) == "a" * 32

    def test_unique_prefix(self, engine):
        full = "abc123" + "0" * 26
        self._insert(engine, full)
        assert engine.resolve_task_id("abc123") == full

    def test_ambiguous_prefix(self, engine):
        self._insert(engine, "ffff1111" + "0" * 24)
        self._insert(engine, "ffff2222" + "0" * 24)
        with pytest.raises(ValueError, match="matches 2"):
            engine.resolve_task_id("ffff")

    def test_not_found(self, engine):
        with pytest.raises(KeyError):
            engine.resolve_task_id("deadbeef")

    def test_like_wildcards_rejected(self, engine):
        # %/_ 未过滤时会被 LIKE 当通配符，把非法输入变成"前缀命中"。
        self._insert(engine, "a" * 32)
        with pytest.raises(KeyError):
            engine.resolve_task_id("a%")
        with pytest.raises(KeyError):
            engine.resolve_task_id("________")


class TestDbosTaskEngine:
    def test_analyze_roundtrip_succeeded(self, engine):
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
        st = _wait(engine, tid)
        assert st.state == TaskState.SUCCEEDED
        # v1.5.2：current_step 随 DBOS 步骤推进（此前提交后永远停在任务类型名）；
        # 本夹具替换了运行记录步骤，最后真实执行的带进度步骤是管线本身。
        assert st.current_step == "pipeline"

    def test_progress_fields_exposed_in_list_and_get(self, engine):
        """v1.10.64：Web 列表/详情要显示「已运行 / 预计剩余」——进度字段必须出库。

        回归：此前只有 ``status()``/CLI/TUI 能拿到 progress_pct/eta_seconds，
        ``list_tasks()``/``get_task()`` 的行里没有，Web 端只能显示创建时间。
        """
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
        _wait(engine, tid)
        listed = next(r for r in engine.list_tasks(10) if r["task_id"] == tid)
        detail = engine.get_task(tid)
        for row in (listed, detail):
            assert "progress_pct" in row
            assert "elapsed_seconds" in row
            assert "eta_seconds" in row
            assert "estimated" in row
        # 终态任务进度固定 100，已运行时长非负
        assert detail["progress_pct"] == 100
        assert (detail["elapsed_seconds"] or 0) >= 0

    def test_cancel_terminal_task_is_rejected(self, engine):
        """终态任务不得被 cancel 改写（回归：曾无条件置 CANCELLED）。"""
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
        assert _wait(engine, tid).state == TaskState.SUCCEEDED
        with pytest.raises(ValueError, match="non-terminal"):
            engine.cancel(tid)
        assert engine.status(tid).state == TaskState.SUCCEEDED

    def test_analyze_failed_run(self, engine, monkeypatch):
        monkeypatch.setattr(eng, "_run_snakemake", lambda p: _Proc(1))
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
        st = _wait(engine, tid)
        assert st.state == TaskState.FAILED

    def test_list_tasks_reconciles_terminal_state(self, engine, monkeypatch):
        """列表读取（TUI/Web/CLI 口径）就应看到终态，而不是卡在 running。"""
        monkeypatch.setattr(eng, "_run_snakemake", lambda p: _Proc(1))
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
        # 刻意不调用 status()：仅靠 list_tasks 对账
        state = None
        deadline = time.time() + 30.0
        while time.time() < deadline:
            state = next(r for r in engine.list_tasks() if r["task_id"] == tid)["state"]
            if state != TaskState.RUNNING.value:
                break
            time.sleep(0.05)
        assert state == TaskState.FAILED.value

    def test_step_exception_recorded_as_message(self, engine, monkeypatch):
        """步骤内异常应落成 FAILED + 可读 message（不再只留 DBOS 堆栈）。"""

        def boom(params):
            raise FileNotFoundError("snakemake: 部署目录缺失")

        monkeypatch.setattr(eng, "_run_snakemake", boom)
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
        st = _wait(engine, tid)
        assert st.state == TaskState.FAILED
        assert "FileNotFoundError" in (st.message or "")

    def test_mine_failure_message_carries_stderr(self, engine, monkeypatch):
        """mine 脚本非零退出 → FAILED 且 message 带 stderr（原为永远 running）。"""
        from bacmap.agent.sandbox import SandboxResult

        monkeypatch.setattr(
            eng,
            "_run_sandbox",
            lambda spec: SandboxResult(
                returncode=1, stdout="", stderr="AttributeError: boom", backend="direct"
            ),
        )
        tid = engine.submit(TaskType.MINE, {"script": "print(1)"}, "tester")
        state = None
        message = ""
        deadline = time.time() + 30.0
        while time.time() < deadline:
            row = next(r for r in engine.list_tasks() if r["task_id"] == tid)
            state, message = row["state"], row["message"] or ""
            if state != TaskState.RUNNING.value:
                break
            time.sleep(0.05)
        assert state == TaskState.FAILED.value
        assert "boom" in message

    def test_gate_review_awaits_approval_then_approves(self, engine):
        tid = engine.submit(
            TaskType.ANALYZE,
            {
                "samples": ["SAM-001"],
                "interpretation_text": "该菌株为 E. coli，未检出 blaCTX-M-15。",
            },
            "tester",
        )
        st = _wait(engine, tid)
        assert st.state == TaskState.AWAITING_APPROVAL
        engine.approve(
            tid,
            Approval(
                approver="reviewer", decision="approve", signature="sig", at=datetime.now(UTC)
            ),
        )
        assert engine.status(tid).state == TaskState.SUCCEEDED

    def test_unsupported_task_type_rejected(self, engine):
        with pytest.raises(NotImplementedError):
            engine.submit("bogus", {}, "tester")  # type: ignore[arg-type]

    def test_status_unknown_task_raises(self, engine):
        with pytest.raises(KeyError):
            engine.status("no-such-task")


class TestFastqResolution:
    """_fastqs 应以 samples.tsv 登记为准（gs/ 约定作回退）——修复前：只认 gs/ 硬编码，
    登记在别处的样本 input_files 为空，C4 证据链不完整。"""

    def _make_home(self, tmp_path, registered: dict[str, tuple[str, str]] | None):
        wf = tmp_path / "workflows" / "bacmap"
        (wf / "config").mkdir(parents=True, exist_ok=True)
        gs = tmp_path / "gs"
        if registered is not None:
            lines = ["sample\tspecies\tR1\tR2"]
            for s, (r1, r2) in registered.items():
                lines.append(f"{s}\tX\t{r1}\t{r2}")
            (wf / "config" / "samples.tsv").write_text("\n".join(lines), encoding="utf-8")
        else:
            (gs / "SAM-GS").mkdir(parents=True, exist_ok=True)
            for r in ("R1", "R2"):
                (gs / "SAM-GS" / f"SAM-GS_{r}.fastq.gz").write_bytes(b"x")
        return tmp_path

    def test_registered_path_wins(self, tmp_path):
        alt = tmp_path / "alt"
        alt.mkdir()
        (alt / "SAM-ALT_R1.fastq.gz").write_bytes(b"x")
        (alt / "SAM-ALT_R2.fastq.gz").write_bytes(b"x")
        # 相对路径基准是 BACMAP_HOME（与 Snakefile PROJECT_ROOT 一致，v1.9.2 修正）
        home = self._make_home(tmp_path, {"SAM-ALT": ("alt/SAM-ALT_R1.fastq.gz",
                                                      "alt/SAM-ALT_R2.fastq.gz")})
        got = eng._fastqs(home, ["SAM-ALT"])
        assert [p.name for p in got] == ["SAM-ALT_R1.fastq.gz", "SAM-ALT_R2.fastq.gz"]

    def test_gs_fallback_when_unregistered(self, tmp_path):
        home = self._make_home(tmp_path, registered={})
        gs = home / "gs" / "SAM-GS"
        gs.mkdir(parents=True)
        for r in ("R1", "R2"):
            (gs / f"SAM-GS_{r}.fastq.gz").write_bytes(b"x")
        got = eng._fastqs(home, ["SAM-GS"])
        assert [p.name for p in got] == ["SAM-GS_R1.fastq.gz", "SAM-GS_R2.fastq.gz"]

    def test_no_samples_tsv_still_works(self, tmp_path):
        gs = tmp_path / "gs" / "SAM-ONLY"
        gs.mkdir(parents=True)
        for r in ("R1", "R2"):
            (gs / f"SAM-ONLY_{r}.fastq.gz").write_bytes(b"x")
        got = eng._fastqs(tmp_path, ["SAM-ONLY"])
        assert len(got) == 2


class TestMapWorkflowOutcome:
    """DBOS 工作流原始状态 → 任务终态映射（纯函数，status() 的可单测核心）。"""

    def test_unfinished_returns_none(self):
        assert eng._map_workflow_outcome("PENDING", {}, None) is None
        assert eng._map_workflow_outcome("RUNNING", {}, None) is None

    def test_success_maps_result_status_and_message(self):
        state, msg = eng._map_workflow_outcome(
            "SUCCESS", {"status": "AWAITING_APPROVAL", "message": "gate pending"}, None
        )
        assert state is TaskState.AWAITING_APPROVAL
        assert msg == "gate pending"

    def test_success_without_message_falls_back_to_gates_json(self):
        state, msg = eng._map_workflow_outcome(
            "SUCCESS", {"gates": {"S1": {"verdict": "pass"}}}, None
        )
        assert state is TaskState.SUCCEEDED
        assert "pass" in msg

    def test_cancelled_keeps_stored_message(self):
        state, msg = eng._map_workflow_outcome("CANCELLED", {}, "original")
        assert state is TaskState.CANCELLED
        assert msg is None  # None → SQL COALESCE 保持库中原值

    def test_success_with_cancelled_status_maps_cancelled(self):
        state, _ = eng._map_workflow_outcome("SUCCESS", {"status": "CANCELLED"}, None)
        assert state is TaskState.CANCELLED

    def test_error_uses_fallback_then_status_hint(self):
        state, msg = eng._map_workflow_outcome("ERROR", {}, None)
        assert (state, msg) == (TaskState.FAILED, "workflow ERROR")
        _state, msg2 = eng._map_workflow_outcome("ERROR", {}, "kept")
        assert msg2 == "kept"


class TestEngineStateMachineHardening:
    """深度审计循环 4：approve 状态守卫（防 V11③ 引擎层绕过）/ analyze REJECT 不得静默
    SUCCEEDED / status 条件更新（防 approve 后被降级回 awaiting）。"""

    def _insert_task(self, e, tid: str, state: str, task_type: str = "curate") -> None:
        import sqlite3

        now = datetime.now(UTC).isoformat()
        with sqlite3.connect(e.db) as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
                " created_at, updated_at, workflow_id, current_step)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (tid, task_type, state, "{}", "t", now, now, "", "curate"),
            )

    def _approval(self) -> Approval:
        return Approval(
            approver="auditor",
            decision="approve",
            signature="sig-x",
            comment="",
            at=datetime.now(UTC),
        )

    def test_approve_running_task_rejected(self, engine):
        self._insert_task(engine, "t-running", "running")
        with pytest.raises(ValueError, match="awaiting_approval"):
            engine.approve("t-running", self._approval())

    def test_approve_failed_curate_does_not_publish(self, engine):
        """审计场景：门拒绝的 curate 任务（FAILED、候选已暂存）——approve 不得绕过发布门。"""
        self._insert_task(engine, "t-failed", "failed", task_type="curate")
        with pytest.raises(ValueError):
            engine.approve("t-failed", self._approval())

    def test_double_approve_rejected(self, engine):
        self._insert_task(engine, "t-done", "succeeded")
        with pytest.raises(ValueError):
            engine.approve("t-done", self._approval())

    def test_analyze_reject_needs_review_not_succeeded(self, engine):
        """summary 缺失 → 门 reject：修复前任务静默 SUCCEEDED（绿色任务藏红色门）。"""
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-NOSUM"]}, "t")
        st = _wait(engine, tid)
        assert st.state == TaskState.AWAITING_APPROVAL
        assert "reject" in (st.message or "")

    def test_status_transition_guard_helper(self, engine):
        self._insert_task(engine, "t-guard", "running")
        assert engine._transition_from_running("t-guard", "awaiting_approval", "{}") is True
        assert engine._transition_from_running("t-guard", "awaiting_approval", "{}") is False
        assert engine.status("t-guard").state == TaskState.AWAITING_APPROVAL


class TestAnalyzeAutoReport:
    """§2 注①：analyze 任务末尾的模板化分析报告应自动生成（不再只是按需工具）。"""

    def test_report_generated_at_end_of_analyze(self, engine, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            eng, "_generate_report_for", lambda s, *a: (calls.append(s), {"sample_id": s})[1]
        )
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "t")
        st = _wait(engine, tid)
        assert calls == ["SAM-001"]
        assert st.state in (TaskState.SUCCEEDED, TaskState.AWAITING_APPROVAL)


class TestMemoryArbiterWiring:
    """ADR-17：analyze 的内存密集步骤必须经资源仲裁（此前仲裁器未接线）。"""

    def test_analyze_wraps_run_in_heavy_step(self, tmp_path, monkeypatch):
        rep = tmp_path / "results" / "SAM-001" / "report"
        rep.mkdir(parents=True)
        (rep / "SAM-001_summary.json").write_text(json.dumps(_sal_summary()), encoding="utf-8")
        events: list[str] = []

        class _Recorder:
            @contextlib.contextmanager
            def heavy_step(self):
                events.append("enter")
                try:
                    yield
                finally:
                    events.append("exit")

        monkeypatch.setattr(eng, "_memory_arbiter", lambda: _Recorder())
        monkeypatch.setattr(eng, "_run_snakemake", lambda params: _Proc(0))
        monkeypatch.setattr(eng, "_step_create_run", lambda params: {"run_id": "r1"})
        monkeypatch.setattr(eng, "_step_finish_run", lambda run_id, params: None)
        e = eng.DbosTaskEngine(tmp_path)
        try:
            tid = e.submit(TaskType.ANALYZE, {"samples": ["SAM-001"]}, "tester")
            _wait(e, tid)
        finally:
            eng.shutdown_dbos()
        assert events.count("enter") >= 1
        assert events.count("enter") == events.count("exit")

    def test_memory_arbiter_disabled_when_not_colocated(self, tmp_path, monkeypatch):
        import bacmap.config as cfgmod

        monkeypatch.setattr(cfgmod, "BACMAP_HOME", tmp_path)
        (tmp_path / "config.toml").write_text("[llm.resources]\nco_located = false\n")
        arb = eng._memory_arbiter()
        assert arb._enabled is False

    def test_memory_arbiter_admin_url_from_endpoint(self, tmp_path, monkeypatch):
        import bacmap.config as cfgmod

        monkeypatch.setattr(cfgmod, "BACMAP_HOME", tmp_path)
        (tmp_path / "config.toml").write_text(
            """
[llm.endpoints.strata]
base_url = "http://127.0.0.1:9999/v1"
model = "m"
admin_url = "http://127.0.0.1:9999"

[llm.resources]
co_located = true
min_free_ram_gb_for_heavy_steps = 12
""",
            encoding="utf-8",
        )
        arb = eng._memory_arbiter()
        assert arb._enabled is True
        assert arb._admin_url == "http://127.0.0.1:9999"
        assert arb._min_free_gb == 12


class TestGateEventsPersisted:
    """§4.2/ADR-07：每次门评估写入 GOM events（event_type = "gate.<name>"）。"""

    def test_analyze_records_analysis_claims_gate_event(self, engine, tmp_path):
        from bacmap.store.genome_object_service import GenomeObjectService, ObjectType

        tid = engine.submit(
            TaskType.ANALYZE,
            {"samples": ["SAM-001"], "interpretation_text": "该菌株为 Salmonella。"},
            "tester",
        )
        _wait(engine, tid)

        with GenomeObjectService(tmp_path / "gom.sqlite") as gos:
            objs = gos.list_by_type(ObjectType.ANALYSIS)
            assert objs, "analyze 应写入样本 GOM 分析对象"
            assert objs[0].payload.get("analysis_type") == "sample_analysis"
            events = gos.list_events(objs[0].object_id)
        gate_types = {e.event_type for e in events}
        assert "gate.analysis_claims" in gate_types
        gate_events = [e for e in events if e.event_type == "gate.analysis_claims"]
        assert gate_events[0].event_payload.get("verdict")


class TestSubmitHardening:
    """提交健壮性：workflow_id 确定性映射、current_step 正确、样本校验、启动失败回滚。"""

    def test_workflow_id_equals_task_id_and_step(self, engine):
        tid = engine.submit(TaskType.MINE, {"script": "pass"}, "tester")
        with engine._conn() as conn:
            row = conn.execute(
                "SELECT workflow_id, current_step FROM tasks WHERE task_id = ?", (tid,)
            ).fetchone()
        assert row["workflow_id"] == tid
        assert row["current_step"] == "mine"

    def test_invalid_sample_id_rejected(self, engine):
        with pytest.raises(ValueError):
            engine.submit(TaskType.ANALYZE, {"samples": ["../evil"]}, "tester")

    def test_start_failure_marks_task_failed(self, engine, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("start failed")

        monkeypatch.setattr(eng.DBOS, "start_workflow", boom)
        with pytest.raises(RuntimeError):
            engine.submit(TaskType.CURATE, {}, "tester")
        with engine._conn() as conn:
            n = conn.execute("SELECT COUNT(*) AS c FROM tasks WHERE state='failed'").fetchone()["c"]
        assert n >= 1


class TestCountStates:
    """count_states 统计全部任务，不受 list_tasks 的 limit 截断（概览页口径）。"""

    def test_counts_exceed_list_limit(self, engine):
        for i in range(55):
            _insert_task_helper(engine, f"t-done-{i}", "succeeded")
        for i in range(5):
            _insert_task_helper(engine, f"t-run-{i}", "running")
        counts = engine.count_states()
        assert counts.get("succeeded") == 55
        assert counts.get("running") == 5
        assert sum(counts.values()) == 60
        assert len(engine.list_tasks()) == 50  # 列表默认截断，计数不截断


class TestRunSnakemakeDeploys:
    """`_run_snakemake` 必须先 deploy()。

    真实 TUI 会话暴露：全新 BACMAP_HOME 下 `<home>/workflows/bacmap` 不存在，而旧代码
    直接把它当 cwd（还跳过了内容哈希检查）→ `FileNotFoundError`。
    """

    def test_uses_deploy_result_as_cwd(self, tmp_path, monkeypatch):
        import bacmap.workflow.runner as wf_runner

        deployed = tmp_path / "deployed"
        deployed.mkdir()
        seen: dict[str, object] = {}

        class _Stub:
            def __init__(self, deployed_dir=None, timeout=0):
                seen["deployed_dir"] = deployed_dir

            def run(self, targets, cores=8, config_overrides=None, env_overrides=None):
                seen["targets"] = targets
                seen["overrides"] = config_overrides
                seen["env"] = env_overrides
                return _Proc(0)

        monkeypatch.setattr(wf_runner, "deploy", lambda force=False: deployed)
        monkeypatch.setattr(wf_runner, "WorkflowRunner", _Stub)
        eng._run_snakemake({"home": str(tmp_path), "samples": ["S1"]})
        assert seen["deployed_dir"] == deployed  # 部署目录，而非 home/workflows/bacmap


def _insert_task_helper(e, tid: str, state: str) -> None:
    import sqlite3

    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(e.db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at, workflow_id, current_step)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (tid, "curate", state, "{}", "t", now, now, "", "curate"),
        )


class TestWorkflowPreparationErrors:
    """准备阶段异常（目录不存在等）必须落成可读的 FAILED，而不是裸 workflow ERROR。"""

    def test_analyze_bad_fasta_dir_reports_reason(self, engine, tmp_path):
        tid = engine.submit(
            TaskType.ANALYZE, {"fasta_dir": str(tmp_path / "missing")}, "cli"
        )
        st = _wait(engine, tid)
        assert st.state == TaskState.FAILED
        assert "输入登记失败" in (st.message or "")

    def test_mine_bad_input_path_reports_reason(self, engine, tmp_path):
        tid = engine.submit(
            TaskType.MINE,
            {"script": "pass", "input_paths": [str(tmp_path / "missing")]},
            "analyst",
        )
        st = _wait(engine, tid)
        assert st.state == TaskState.FAILED
        assert "沙箱准备失败" in (st.message or "")


class TestRunScopedReads:
    """v1.9.3：入库/门/报告必须读本次运行的物理目录，不能跟"最新运行"别名。"""

    def test_load_summary_prefers_run_dir(self, tmp_path):
        from bacmap.store.results_layout import run_results_dir

        flat = tmp_path / "results" / "S1" / "report"
        flat.mkdir(parents=True)
        (flat / "S1_summary.json").write_text('{"sample": "flat"}')
        rd = run_results_dir(tmp_path, "t1")
        rep = rd / "S1" / "report"
        rep.mkdir(parents=True)
        (rep / "S1_summary.json").write_text('{"sample": "run"}')
        assert eng._load_summary(tmp_path, "S1", rd)["sample"] == "run"
        assert eng._load_summary(tmp_path, "S1")["sample"] == "flat"

    def test_existing_run_dir_without_summary_does_not_fall_back(self, tmp_path):
        """运行目录存在但缺 summary → 视为该次运行无结果，绝不读别次运行的别名。"""
        from bacmap.store.results_layout import run_results_dir

        flat = tmp_path / "results" / "S1" / "report"
        flat.mkdir(parents=True)
        (flat / "S1_summary.json").write_text('{"sample": "flat"}')
        rd = run_results_dir(tmp_path, "t1")
        (rd / "S1").mkdir(parents=True)
        assert eng._load_summary(tmp_path, "S1", rd) == {}

    def test_analyze_ingests_its_own_run_not_latest_alias(self, engine, tmp_path, monkeypatch):
        from bacmap.store.results_layout import run_results_dir

        stale = tmp_path / "results" / "S1" / "report"
        stale.mkdir(parents=True)
        (stale / "S1_summary.json").write_text(
            json.dumps({"sample": "S1", "steps": {"species": {"verdict": "Vibrio parahaemolyticus"}}})
        )

        def fake_run(params):
            rd = run_results_dir(tmp_path, params["task_id"])
            rep = rd / "S1" / "report"
            rep.mkdir(parents=True)
            summary = _sal_summary()
            summary["sample"] = "S1"
            (rep / "S1_summary.json").write_text(json.dumps(summary))
            return _Proc(0)

        monkeypatch.setattr(eng, "_run_snakemake", fake_run)
        monkeypatch.setattr(eng, "_generate_report_for", lambda s, *a: {"sample_id": s})
        tid = engine.submit(TaskType.ANALYZE, {"samples": ["S1"]}, "cli")
        st = _wait(engine, tid)
        assert st.state == TaskState.SUCCEEDED, st.message

        from bacmap.store.genome_object_service import GenomeObjectService

        with GenomeObjectService(tmp_path / "gom.sqlite") as gos:
            obj = gos.read("analysis:S1:test-run-1", 1)
        assert obj.payload["species_verdict"] == "Salmonella"


class TestPlanTaskKill:
    """cancel 进程终止的选组策略：只杀携带 runs/<task_id> 标记的 snakemake
    进程组，同机同名生信进程（其他任务/终端手跑）绝不受波及。"""

    _PS = (
        "  PID  PPID  PGID CMD\n"
        "  100     1   100 snakemake -s Snakefile results/runs/aaaa/S1/x --config workdir=results/runs/aaaa\n"
        "  101   100   100 diamond blastx --threads 8\n"
        "  200     1   200 snakemake -s Snakefile results/runs/bbbb/S2/x --config workdir=results/runs/bbbb\n"
        "  201   200   200 bakta --db /db x.fna\n"
        "  300     1   300 diamond blastx manual-run\n"
    )

    def test_scoped_to_target_pgroup(self):
        from bacmap.tasks.engine.task_engine import _plan_task_kill

        pgids, pids = _plan_task_kill(self._PS, "aaaa", own_pid=1, own_pgid=1)
        assert pgids == {100}
        # 同组子进程（diamond）随 killpg 一并终止，无需逐 PID 杀
        assert pids == set()

    def test_other_task_and_manual_procs_untouched(self):
        from bacmap.tasks.engine.task_engine import _plan_task_kill

        pgids, pids = _plan_task_kill(self._PS, "bbbb", own_pid=1, own_pgid=1)
        assert pgids == {200}
        assert pids == set()

    def test_no_match_returns_empty(self):
        from bacmap.tasks.engine.task_engine import _plan_task_kill

        pgids, pids = _plan_task_kill(self._PS, "zzzz", own_pid=1, own_pgid=1)
        assert pgids == set() and pids == set()

    def test_same_group_legacy_falls_back_to_descendants(self):
        # 升级前启动的 snakemake 与引擎同组：不能 killpg（会自杀），
        # 只能按 PID + 进程后代定点杀；同组的其他无关进程不受影响。
        from bacmap.tasks.engine.task_engine import _plan_task_kill

        out = (
            "  500     1   999 snakemake -s S results/runs/cccc/t --config workdir=results/runs/cccc\n"
            "  501   500   999 diamond blastx\n"
            "  502   501   999 sleep 1\n"
            "  600     1   999 diamond blastx other-task\n"
        )
        pgids, pids = _plan_task_kill(out, "cccc", own_pid=1, own_pgid=999)
        assert pgids == set()
        assert pids == {500, 501, 502}


class TestResumeDispatch:
    """resume 必须按任务类型分发工作流——此前硬编码 analyze_workflow，
    恢复 curate/research 等任务会拿非分析参数进 analyze 工作流崩溃。"""

    @staticmethod
    def _seed(e: eng.DbosTaskEngine, tid: str, task_type: str, params: dict) -> None:
        now = datetime.now(UTC).isoformat()
        with e._conn() as conn:
            conn.execute(
                "INSERT INTO tasks (task_id, task_type, state, params_json,"
                " submitted_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (tid, task_type, "paused", json.dumps(params), "t", now, now),
            )

    def test_resume_dispatches_research_workflow(self, engine, monkeypatch):
        from bacmap.tasks.engine.task_engine import DbosTaskEngine

        sentinels = {t: object() for t in TaskType}
        monkeypatch.setattr(
            DbosTaskEngine, "_workflows", staticmethod(lambda: sentinels)
        )
        started: list = []
        monkeypatch.setattr(
            "dbos.DBOS.start_workflow", lambda fn, params: started.append((fn, params))
        )
        monkeypatch.setattr("dbos.DBOS.delete_workflow", lambda *a, **k: None)
        self._seed(engine, "b" * 32, "research", {"goal": "x"})
        engine.resume("b" * 32)
        assert started and started[0][0] is sentinels[TaskType.RESEARCH]
        st = engine.status("b" * 32)
        assert st.state == TaskState.RUNNING
        assert st.current_step == "research"

    def test_resume_uses_stored_task_type_not_hardcoded_analyze(self, engine, monkeypatch):
        from bacmap.tasks.engine.task_engine import DbosTaskEngine

        sentinels = {t: object() for t in TaskType}
        monkeypatch.setattr(
            DbosTaskEngine, "_workflows", staticmethod(lambda: sentinels)
        )
        started: list = []
        monkeypatch.setattr(
            "dbos.DBOS.start_workflow", lambda fn, params: started.append(fn)
        )
        monkeypatch.setattr("dbos.DBOS.delete_workflow", lambda *a, **k: None)
        self._seed(engine, "c" * 32, "curate", {"organism": "Salmonella"})
        engine.resume("c" * 32)
        assert started == [sentinels[TaskType.CURATE]]
