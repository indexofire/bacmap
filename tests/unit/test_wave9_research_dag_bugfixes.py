"""Wave 9 Batch 9C — Research, Stats, DAG, Hotspots & Literature regression tests (W9-S3-1..W9-S3-12)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# W9-S3-1 (P1): numeric_audit closes 5 bypasses while preserving valid headings
#               and molecular identifiers
# ---------------------------------------------------------------------------


def test_w9_s3_1_numeric_audit_closes_bypasses_and_preserves_valid_tokens() -> None:
    from bacmap.research.numeric_audit import audit_numbers, numeric_tokens

    # Valid headings & identifiers must still pass.
    assert numeric_tokens("## 1 材料与方法\n### 1.1 数据来源\n结果 OR=2.50") == ["2.50"]
    assert audit_numbers("检出 blaCTX-M-15、aac(6')-Ib-cr、ST131、O157:H7", {}) == []

    # Bypass 1: heading with multiple numbers or trailing data must NOT mask the data number.
    assert "999" in numeric_tokens("## 1.2 检出 999 株")
    assert "999" in numeric_tokens("## 999 samples")

    # Bypass 2: fabricated number inside parentheses like OR(999) or n(5000) must be caught.
    assert "999" in audit_numbers("关联显著 OR(999)", {})
    assert "5000" in audit_numbers("样本量 n(5000)", {})

    # Bypass 3: hyphenated prose like "OR-999" or "p-0.001" vs real gene blaCTX-M-15:
    # trailing numbers attached to arbitrary words/symbols after digits or standalone must not slip.
    assert "999" in audit_numbers("结果 999%", {})
    assert "999" in audit_numbers("共999例", {})

    # Bypass 4: numbers with uncommon unit suffixes or followed by comma/semicolon/paren
    assert "42" in audit_numbers("间隔 42天", {})
    assert "88.5" in audit_numbers("敏感率 88.5%", {})

    # Bypass 5: scientific notation or decimal right after paren/bracket or unicode punctuation
    assert "1234" in audit_numbers("（1234）", {})


# ---------------------------------------------------------------------------
# W9-S3-2 (P1): figure_checks decodes CSS hex escapes before checking @import/url
# ---------------------------------------------------------------------------


def test_w9_s3_2_figure_checks_blocks_css_hex_escaped_import_and_url() -> None:
    from bacmap.research.figure_checks import _svg_problems

    svg_import = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b'<style>@\\69 mport "https://evil.example/a.css";</style>'
        b"</svg>"
    )
    problems_import = _svg_problems(svg_import)
    assert problems_import, "hex-escaped @import must be rejected"

    svg_url = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b'<rect style="fill: u\\72 l(https://evil.example/x.png)"/>'
        b"</svg>"
    )
    problems_url = _svg_problems(svg_url)
    assert problems_url, "hex-escaped url() must be rejected"


# ---------------------------------------------------------------------------
# W9-S3-3 (P1): cluster_note is D4 sensitive & session_effective_data_class
#               enforces _required_metadata_data_class
# ---------------------------------------------------------------------------


def test_w9_s3_3_cluster_note_is_d4_and_session_effective_class_checks_spec(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from bacmap.research.claims import session_effective_data_class
    from bacmap.research.service import _SENSITIVE_METADATA_FIELDS, _required_metadata_data_class

    assert "cluster_note" in _SENSITIVE_METADATA_FIELDS
    spec = {"exposures": [{"kind": "metadata", "name": "cluster_note"}]}
    assert _required_metadata_data_class(spec) == 4

    fake_session = SimpleNamespace(
        data_class=2,
        study_id="",
        cohort_id="",
        plan_id="",
        payload={"spec": spec},
    )
    assert session_effective_data_class(tmp_path, fake_session) == 4


# ---------------------------------------------------------------------------
# W9-S3-4 (P1): env.build delegates base/URL validation to research.config &
#               cleans stale build workdir before writing Dockerfile/setup.sh
# ---------------------------------------------------------------------------


def test_w9_s3_4_env_build_validates_base_url_and_cleans_stale_workdir(
    tmp_path: Path,
) -> None:
    from pydantic import ValidationError

    from bacmap.research.operators import get_operator
    from bacmap.research.operators.builtin import EnvBuildParams, render_env_dockerfile
    from bacmap.research.operators.spec import OperatorContext, SandboxRequest, SandboxResult

    # Empty or leading-dash base after stripping docker:// must be rejected.
    for bad_base in ("docker://", "docker://-evil", "-flag"):
        with pytest.raises(ValidationError):
            EnvBuildParams(base=bad_base)

    # Shell metacharacters in mirror/proxy URL must be rejected.
    with pytest.raises(ValueError):
        render_env_dockerfile(
            {"base": "python:3.12-slim"},
            pypi="https://pypi.internal/simple;rm",
        )

    # Stale setup.sh in workdir/build must be cleaned when script=""
    (tmp_path / "config.toml").write_text(
        "[research.env]\nallow_network = true\nmirrors = ['https://pypi.internal/simple']\n",
        encoding="utf-8",
    )
    build_dir = tmp_path / "work" / "build"
    build_dir.mkdir(parents=True)
    stale = build_dir / "setup.sh"
    stale.write_text("echo stale\n", encoding="utf-8")

    def _runner(_req: SandboxRequest) -> SandboxResult:
        return SandboxResult(returncode=0, stdout="ok", backend="fake", image_id="sha256:deadbeef")

    ctx = OperatorContext(
        home=tmp_path,
        task_id="t1",
        node_id="n1",
        params={"base": "python:3.12-slim", "apt": [], "pip": [], "script": "", "tag": ""},
        inputs={},
        input_artifacts={},
        workdir=tmp_path / "work",
        runner=_runner,
    )
    get_operator("env.build@1.0").fn(ctx)
    assert not stale.exists()


# ---------------------------------------------------------------------------
# W9-S3-5 (P1): DagStore.gc uses BEGIN IMMEDIATE + unlinks after commit, and
#               put_artifact reclaims stale producer_task without breaking active tasks
# ---------------------------------------------------------------------------


def test_w9_s3_5_dagstore_gc_transactional_and_reclaims_dead_producer(tmp_path: Path) -> None:
    import inspect

    from bacmap.research.dagstore import DagStore

    assert "BEGIN IMMEDIATE" in inspect.getsource(DagStore.gc)

    with DagStore(tmp_path) as store:
        # Task t_failed failed its node n1 after writing artifact -> stale producer.
        store.ensure_run("t_failed", "h1", 2)
        store.mark_running("t_failed", "n1", "op@1.0")
        aid = store.put_artifact(
            type_="Table", value={"k": 1}, task_id="t_failed", node_id="n1"
        )
        store.mark_failed("t_failed", "n1", "boom")

        # New task t_new produces identical content -> must reclaim producer_task.
        store.ensure_run("t_new", "h2", 2)
        store.mark_running("t_new", "n2", "op@1.0")
        aid2 = store.put_artifact(
            type_="Table", value={"k": 1}, task_id="t_new", node_id="n2"
        )
        assert aid2 == aid
        meta = store.artifact_metadata(aid)
        assert meta is not None
        assert meta["producer_task"] == "t_new"
        assert meta["producer_node"] == "n2"


# ---------------------------------------------------------------------------
# W9-S3-6 (P1): advstats guards nrow(co) < 2, survival_km n_used & <2 strata,
#               toJSON na="null", parse_result_text strict JSON, summarize finite
# ---------------------------------------------------------------------------


def test_w9_s3_6_advstats_r_guards_and_strict_json_parsing() -> None:
    from bacmap.research import advstats

    m_script = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="matching",
            data_path="/in.csv",
            treatment="tx",
            outcome="y",
            confounders=["age"],
        )
    )
    assert "nrow(co) < 2" in m_script
    assert 'na="null"' in m_script

    iptw_script = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="iptw",
            data_path="/in.csv",
            treatment="tx",
            outcome="y",
            confounders=["age"],
        )
    )
    assert "nrow(co) < 2" in iptw_script

    km_script = advstats.render_r_script(
        advstats.AnalysisSpec(
            method="survival_km",
            data_path="/in.csv",
            time="days",
            event="died",
            treatment="tx",
        )
    )
    assert "sum(sf$n)" in km_script
    assert "length(sd$n) < 2" in km_script

    # parse_result_text must reject NaN/Infinity JSON constants.
    payload, err = advstats.parse_result_text('{"ok": true, "n": 10, "estimates": [{"or": NaN}]}')
    assert payload is None
    assert "JSON" in err or "non-finite" in err.lower()

    # summarize() must flag non-finite estimate floats as ok=False.
    summary = advstats.summarize(
        {"ok": True, "method": "iptw", "n": 10, "estimates": [{"odds_ratio": float("inf")}]}
    )
    assert summary["ok"] is False
    assert "non-finite" in str(summary.get("error", "")).lower()


# ---------------------------------------------------------------------------
# W9-S3-7 (P1): dag_engine cache key uses canonical spec.ref & rejects cache
#               entries whose artifact data_class exceeds plan data_class
# ---------------------------------------------------------------------------


def test_w9_s3_7_dag_engine_cache_canonical_ref_and_data_class_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import BaseModel

    from bacmap.research.dagstore import DagStore
    from bacmap.research.operators.spec import PortType, operator
    from bacmap.tasks.engine import dag_engine

    class _P(BaseModel):
        v: int = 1

    calls: list[int] = []

    @operator(
        name="test.w9cache",
        version="1.0",
        doc="test",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_P,
        data_class=1,
        determinism="deterministic",
    )
    def _op(ctx: Any) -> dict[str, Any]:
        calls.append(1)
        return {"out": {"v": ctx.params["v"]}}

    with DagStore(tmp_path) as store:
        # Pre-seed a cache entry pointing to a D3 artifact for a D2 plan request.
        store.ensure_run("t_seed", "h", 3)
        aid = store.put_artifact(
            type_="Table", value={"v": 1}, task_id="t_seed", node_id="n0", data_class=3
        )
        import hashlib

        ck = hashlib.sha256(
            json.dumps(
                {
                    "op": "test.w9cache@1.0",
                    "params": {"v": 1},
                    "inputs": {},
                    "input_data_classes": {},
                    "data_class": 2,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        store.cache_put(ck, "test.w9cache@1.0", {"out": aid})

        store.ensure_run("t_d2", "h2", 2)
    res = dag_engine.execute_node(
        {
            "home": str(tmp_path),
            "task_id": "t_d2",
            "node_id": "n1",
            "op": "test.w9cache@1.0",
            "params": {"v": 1},
            "inputs": {},
            "data_class": 2,
        }
    )
    assert res["status"] == "succeeded"
    # Must NOT have hit the D3-contaminated cache entry!
    assert res.get("cache_hit") is not True
    assert len(calls) == 1

    # Unversioned op ref must hit the canonical spec.ref cache created for a clean D2 value.
    with DagStore(tmp_path) as store:
        store.ensure_run("t_d2_clean", "h3", 2)
        store.ensure_run("t_d2_alias", "h4", 2)
    res_clean = dag_engine.execute_node(
        {
            "home": str(tmp_path),
            "task_id": "t_d2_clean",
            "node_id": "n1",
            "op": "test.w9cache@1.0",
            "params": {"v": 2},
            "inputs": {},
            "data_class": 2,
        }
    )
    assert res_clean["status"] == "succeeded"
    assert res_clean.get("cache_hit") is False
    assert len(calls) == 2

    res2 = dag_engine.execute_node(
        {
            "home": str(tmp_path),
            "task_id": "t_d2_alias",
            "node_id": "n1",
            "op": "test.w9cache",
            "params": {"v": 2},
            "inputs": {},
            "data_class": 2,
        }
    )
    assert res2["status"] == "succeeded"
    assert res2.get("cache_hit") is True
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# W9-S3-8 (P1): SandboxRequest forwards cpu/mem_gb to SandboxSpec &
#               dag_runner._build uses bounded process-group execution
# ---------------------------------------------------------------------------


def test_w9_s3_8_sandbox_request_forwards_resources_and_build_uses_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    from bacmap.research.operators.spec import SandboxRequest
    from bacmap.tasks.engine import dag_runner

    req = SandboxRequest(
        kind="run",
        image="docker://python:3.12-slim",
        command=("python", "a.py"),
        workspace=tmp_path,
        cpu=2,
        mem_gb=4,
    )
    captured: dict[str, Any] = {}

    class _FakeExec:
        def __init__(self, timeout: int = 3600) -> None:
            self.timeout = timeout

        def run(self, spec: Any) -> Any:
            captured["spec"] = spec
            from bacmap.agent.sandbox import SandboxResult as AgentSandboxResult

            return AgentSandboxResult(returncode=0, stdout="", stderr="", backend="fake")

    import bacmap.agent.sandbox as sb_mod

    monkeypatch.setattr(sb_mod, "SandboxExecutor", _FakeExec)
    dag_runner._run(req)
    assert captured["spec"].cpu == 2.0
    assert captured["spec"].memory_mb == 4096

    build_src = inspect.getsource(dag_runner._build)
    assert "run_process_group" in build_src or "MAX_BUILD_OUTPUT" in build_src


# ---------------------------------------------------------------------------
# W9-S3-9 (P2): run_dag checks cancelled/failed before pausing at checkpoint
# ---------------------------------------------------------------------------


def test_w9_s3_9_run_dag_respects_cancel_before_checkpoint_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.research.dag import DagNode, ResearchDag
    from bacmap.store.migrations import migrate
    from bacmap.tasks.engine import dag_engine
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    db = tmp_path / "tasks.sqlite"
    migrate(db, TASKS_MIGRATIONS)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id, task_type, state, params_json, submitted_by,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (
                "t-chk",
                "research",
                "running",
                "{}",
                "u",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:00+00:00",
            ),
        )

    def _cancel_during_step(_payload: dict[str, Any]) -> dict[str, Any]:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE tasks SET state = 'cancelled' WHERE task_id = 't-chk'")
        return {"status": "succeeded", "outputs": {"out": "sha256:abc"}}

    monkeypatch.setattr(dag_engine, "_step_dag_operator", _cancel_during_step)
    plan = ResearchDag(
        nodes=[DagNode(id="n1", op="test.w9cache@1.0", params={})],
        checkpoints=["n1"],
        data_class=2,
    )
    out = dag_engine.run_dag(
        {
            "home": str(tmp_path),
            "task_id": "t-chk",
            "dag": plan.model_dump(mode="json"),
        }
    )
    assert out["status"] == "CANCELLED"


# ---------------------------------------------------------------------------
# W9-S3-10 (P2): hotspots mark_seen([], chunking), unread_counts active-only,
#                promote() atomic research_transaction
# ---------------------------------------------------------------------------


def test_w9_s3_10_hotspots_mark_seen_empty_unread_active_and_promote_tx(
    tmp_path: Path,
) -> None:
    import inspect

    from bacmap.research.hotspots import HotspotService, HotspotStatus, HotspotStore

    svc = HotspotService(tmp_path)
    h_active = svc.create_hotspot("Active hotspot", actor="u")
    h_archived = svc.create_hotspot("Archived hotspot", actor="u")
    dsl = {"all": [{"field": "species", "op": "eq", "value": "SAL"}]}
    q1 = svc.create_queryer(h_active.hotspot_id, name="q1", dsl=dsl, actor="u")
    q2 = svc.create_queryer(h_archived.hotspot_id, name="q2", dsl=dsl, actor="u")

    with HotspotStore(tmp_path) as store:
        store.add_matches(
            [
                {
                    "match_id": "m1",
                    "hotspot_id": h_active.hotspot_id,
                    "queryer_id": q1.queryer_id,
                    "queryer_version": 1,
                    "subject_type": "isolate",
                    "subject_id": "S1",
                },
                {
                    "match_id": "m2",
                    "hotspot_id": h_archived.hotspot_id,
                    "queryer_id": q2.queryer_id,
                    "queryer_version": 1,
                    "subject_type": "isolate",
                    "subject_id": "S2",
                },
            ]
        )
        # Empty match_ids=[] must mark 0 rows (not ALL rows!).
        assert store.mark_seen(h_active.hotspot_id, match_ids=[], user_id="u") == 0
        counts_before = store.unread_counts(user_id="u")
        assert counts_before.get(h_active.hotspot_id) == 1

    svc.update_hotspot(h_archived.hotspot_id, status=HotspotStatus.ARCHIVED, actor="u")
    with HotspotStore(tmp_path) as store:
        counts_after = store.unread_counts(user_id="u")
    assert h_archived.hotspot_id not in counts_after
    assert counts_after.get(h_active.hotspot_id) == 1

    assert "research_transaction(" in inspect.getsource(HotspotService.promote)


# ---------------------------------------------------------------------------
# W9-S3-11 (P2): claims wording gate uses ASCII word boundaries & catches
#                mediated/driven/transmit without false-positive on "because"
# ---------------------------------------------------------------------------


def test_w9_s3_11_claims_wording_word_boundaries_and_inflections() -> None:
    from bacmap.research.claims import _validate_wording
    from bacmap.research.models import Claim, ClaimType, EvidenceLevel

    def _claim(wording: str) -> Claim:
        return Claim(
            claim_id="c1",
            study_id="st1",
            claim_type=ClaimType.ASSOCIATION,
            evidence_level=EvidenceLevel.E2,
            wording=wording,
        )

    # "because" must NOT falsely trigger "cause".
    _validate_wording(_claim("Rate was higher because more isolates were sampled."))

    # Inflected forms must be caught.
    for bad in (
        "Resistance was mediated by blaKPC-2.",
        "This phenotype is driven by plasmid IncFII.",
        "Strains transmit between wards.",
    ):
        with pytest.raises(ValueError):
            _validate_wording(_claim(bad))


# ---------------------------------------------------------------------------
# W9-S3-12 (P2): reference_import RIS flushes on new TY without ER & BibTeX
#                _read_braced tracks quotes inside {...}
# ---------------------------------------------------------------------------


def test_w9_s3_12_reference_import_ris_without_er_and_bibtex_braced_quotes() -> None:
    from bacmap.research.reference_import import parse_bibtex, parse_ris

    ris = (
        "TY  - JOUR\n"
        "TI  - First Paper Title\n"
        "TY  - JOUR\n"
        "TI  - Second Paper Title\n"
        "ER  - \n"
    )
    parsed_ris = parse_ris(ris)
    assert len(parsed_ris) == 2
    assert parsed_ris[0]["title"] == "First Paper Title"
    assert parsed_ris[1]["title"] == "Second Paper Title"

    from bacmap.research.reference_import import _read_braced

    body, end_idx = _read_braced('{k1, title = "A title with } brace", year = {2025}}', 0, "{", "}")
    assert 'year = {2025}' in body
    assert end_idx == len('{k1, title = "A title with } brace", year = {2025}}')

    bib = '@article{k1, title = "A title with \\} brace", year = {2025}}'
    parsed_bib = parse_bibtex(bib)
    assert len(parsed_bib) == 1
    assert parsed_bib[0].get("_error") is None
    assert parsed_bib[0]["year"] == 2025
