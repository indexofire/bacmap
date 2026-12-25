"""Wave 6 Batch 6A regression tests: Core Domain, Application Plans, Store & Task Helpers."""

from __future__ import annotations

import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from bacmap.application.errors import Conflict
from bacmap.application.plans import PlanService
from bacmap.core.analysis.assembly_qc import _number, from_fasta, from_seqkit_tsv
from bacmap.core.analysis.cgmlst_projection import (
    CgmlstThresholds,
    Verdict,
    load_thresholds_from_config,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.analysis.database_panels import panel_databases
from bacmap.core.pathogen_registry import load_registry
from bacmap.core.pipeline.definitions import (
    PipelineDefinition,
    PipelineEdge,
    PipelineNode,
    scan_custom_modules,
    validate_pipeline,
)
from bacmap.core.pipeline.resources import _gmlst_env_sh_cache_dir
from bacmap.core.species_codes import code_map
from bacmap.core.utils import _classify_cgmlst_allele, parse_cgmlst_profiles
from bacmap.store.knowledge import KnowledgeStore
from bacmap.store.sample_summary import read_summary, sample_steps, summary_fields
from bacmap.tasks.engine import _runtime, dag_runner
from bacmap.tasks.params import (
    AnalyzeParams,
    ResearchParams,
    parse_engine_params,
)
from bacmap.tasks.spec import TaskId, TaskType

# ---------------------------------------------------------------------------
# W6-S5-1 (P0): species_code() overrides on 3+ tokens & PathogenRegistry.resolve()
# ---------------------------------------------------------------------------


def test_w6_s5_1_species_code_overrides_and_registry_no_blind_3letter_collision() -> None:
    reg = load_registry()
    assert reg.resolve("Shigella boydii serotype 2") == "SBY"
    assert reg.resolve("Enterococcus faecium ST17") == "EFM"
    assert reg.resolve("Corynebacterium diphtheriae gravis") == "CDP"
    assert reg.resolve("E. coli") == "ECO"
    assert reg.resolve("Escherichia coli O157:H7") == "ECO"
    assert reg.resolve("Vibrio parahaemolyticus") == "VPA"
    # Unregistered clinical species must NOT collide onto unrelated pathogens!
    assert reg.resolve("Acinetobacter baylyi") is None
    assert reg.resolve("Staphylococcus auricularis") is None
    assert reg.resolve("Vibrio chagasii") is None
    assert reg.resolve("Campylobacter concisus") is None

    # Strict subset of INTENTIONAL_MERGES must not raise false collision,
    # while an unexpected species sharing VCH still raises ValueError.
    assert code_map(["Vibrio_cholerae", "Vibrio_cholerae_O1"]) == {
        "VCH": ["Vibrio_cholerae", "Vibrio_cholerae_O1"]
    }
    with pytest.raises(ValueError, match="collision"):
        code_map(["Vibrio_cholerae", "Vibrio_chagasii"])


# ---------------------------------------------------------------------------
# W6-S5-2 (P0): _runtime._system_db_inconsistent handles #/?/% paths & locks
# ---------------------------------------------------------------------------


def test_w6_s5_2_system_db_inconsistent_handles_hash_paths_and_transient_locks(
    tmp_path: Path,
) -> None:
    db_hash = tmp_path / "home#1?test" / "dbos.sqlite"
    db_hash.parent.mkdir(parents=True)
    with sqlite3.connect(db_hash) as con:
        con.execute("CREATE TABLE dbos_migrations (version INTEGER)")
        con.execute("INSERT INTO dbos_migrations VALUES (1)")
    assert _runtime._system_db_inconsistent(db_hash) is False

    # Transient exclusive lock on a healthy DB must NOT classify as corrupt!
    db_lock = tmp_path / "locked" / "dbos.sqlite"
    db_lock.parent.mkdir(parents=True)
    with sqlite3.connect(db_lock) as con:
        con.execute("CREATE TABLE dbos_migrations (version INTEGER)")
        con.execute("INSERT INTO dbos_migrations VALUES (1)")
    holder = sqlite3.connect(db_lock, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        assert _runtime._system_db_inconsistent(db_lock) is False
    finally:
        holder.execute("ROLLBACK")
        holder.close()


# ---------------------------------------------------------------------------
# W6-S5-3 (P1): PlanService.confirm verifies fingerprints & blocks concurrent CONFIRMED
# ---------------------------------------------------------------------------


def test_w6_s5_3_plan_confirm_rechecks_inputs_and_prevents_concurrent_confirmed_submit(
    tmp_path: Path,
) -> None:
    fasta_dir = tmp_path / "fastas"
    fasta_dir.mkdir()
    fa = fasta_dir / "S1.fasta"
    fa.write_text(">c1\nACGT\n", encoding="utf-8")

    submitted: list[TaskId] = []
    entered = threading.Event()
    release = threading.Event()

    class _StubEngine:
        def submit(
            self,
            _ttype: TaskType,
            _params: dict[str, Any],
            _actor: str,
            *,
            task_id: TaskId | None = None,
        ) -> TaskId:
            assert task_id is not None
            submitted.append(task_id)
            entered.set()
            release.wait(timeout=2.0)
            return task_id

    svc = PlanService(_StubEngine(), tmp_path / "tasks.sqlite")  # type: ignore[arg-type]
    plan = svc.create([AnalyzeParams(fasta_dir=str(fasta_dir))], "test", "alice")

    # Case 1: Tampered input when resuming from CONFIRMED must raise Conflict
    with sqlite3.connect(tmp_path / "tasks.sqlite") as con:
        con.execute(
            "UPDATE plans SET state = 'confirmed', confirmed_by = 'alice' WHERE plan_id = ?",
            (plan.plan_id,),
        )
    fa.write_text(">c1\nTTTTGGGG\n", encoding="utf-8")
    with pytest.raises(Conflict, match="changed"):
        svc.confirm(plan.plan_id, 1, plan.plan_hash, "alice")

    # Case 2: Concurrent caller arriving while plan is CONFIRMED & actively submitting
    plan2 = svc.create([AnalyzeParams(fasta_dir=str(fasta_dir))], "test2", "alice")
    errors: list[Exception] = []

    def _caller1() -> None:
        svc.confirm(plan2.plan_id, 1, plan2.plan_hash, "alice")

    t1 = threading.Thread(target=_caller1)
    t1.start()
    assert entered.wait(timeout=2.0)
    try:
        svc.confirm(plan2.plan_id, 1, plan2.plan_hash, "bob")
    except Conflict as exc:
        errors.append(exc)
    finally:
        release.set()
        t1.join(timeout=3.0)
    assert len(submitted) == 1, f"concurrent second submit occurred: {submitted}"


# ---------------------------------------------------------------------------
# W6-S5-4 (P1): cgmlst_projection duplicate sample_id & CgmlstThresholds equality
# ---------------------------------------------------------------------------


def test_w6_s5_4_cgmlst_projection_duplicate_sample_id_and_thresholds_eq(
    tmp_path: Path,
) -> None:
    p = CgmlstProfile("Q", "senterica_2", "-", {f"L{i}": 1 for i in range(10)}, n_called=10, n_total=10)
    r_empty = CgmlstProfile("DUP", "senterica_2", "-", {f"L{i}": None for i in range(10)}, n_called=0, n_total=10)
    r_far = CgmlstProfile("DUP", "senterica_2", "-", {f"L{i}": 99 for i in range(10)}, n_called=10, n_total=10)
    res = project_sample(p, [r_empty, r_far], CgmlstThresholds(2, 5), "Salmonella")
    assert res.verdict == Verdict.UNRELATED

    assert CgmlstThresholds(10, 50, min_comparable_loci=5) != CgmlstThresholds(
        10, 50, min_comparable_loci=500
    )
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "cgmlst:\n  thresholds:\n    SAL:\n      outbreak_allele_dist: -1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=">= 0"):
        load_thresholds_from_config(cfg_file, "salmonella")


# ---------------------------------------------------------------------------
# W6-S5-5 (P1): _gmlst_env_sh_cache_dir handles multi-line env.sh with comments
# ---------------------------------------------------------------------------


def test_w6_s5_5_gmlst_env_sh_cache_dir_multiline_and_precedence(tmp_path: Path) -> None:
    env_sh = tmp_path / ".config" / "gmlst" / "env.sh"
    env_sh.parent.mkdir(parents=True)
    env_sh.write_text("# gmlst cache\nexport GMLST_CACHE_DIR=/opt/gmlst-xdg\n", encoding="utf-8")
    legacy = tmp_path / ".gmlst" / "env.sh"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("export GMLST_CACHE_DIR=/opt/gmlst-legacy\n", encoding="utf-8")
    assert _gmlst_env_sh_cache_dir(tmp_path) == Path("/opt/gmlst-xdg")


# ---------------------------------------------------------------------------
# W6-S5-6 (P1): scan_custom_modules skips bad YAML & None params stay unset
# ---------------------------------------------------------------------------


def test_w6_s5_6_custom_module_validation_isolation_and_none_param_omission(
    tmp_path: Path,
) -> None:
    rules_dir = tmp_path / "custom_rules"
    rules_dir.mkdir()
    (rules_dir / "bad.smk").write_text("# bad\n", encoding="utf-8")
    (rules_dir / "bad.module.yaml").write_text(
        "id: custom:bad\ninputs:\n  - name: x\n    port_type: not_a_valid_port\n",
        encoding="utf-8",
    )
    (rules_dir / "good.smk").write_text("# good\n", encoding="utf-8")
    (rules_dir / "good.module.yaml").write_text(
        "id: custom:good\nlabel: Good\n",
        encoding="utf-8",
    )
    mods = scan_custom_modules(rules_dir)
    assert [m.id for m in mods] == ["custom:good"]

    defn = PipelineDefinition(
        name="p-none",
        nodes=[
            PipelineNode(id="n_in", module="input_samples"),
            PipelineNode(id="n_qc", module="qc", params={"kraken2_prefilter": None}),
            PipelineNode(id="n_asm", module="assembly"),
            PipelineNode(id="n_sp", module="species", params={"species_escalation": None}),
            PipelineNode(id="n_rep", module="report"),
        ],
        edges=[
            PipelineEdge(source="n_in", source_port="reads", target="n_qc", target_port="reads"),
            PipelineEdge(source="n_qc", source_port="clean_reads", target="n_asm", target_port="clean_reads"),
            PipelineEdge(source="n_asm", source_port="contigs", target="n_sp", target_port="contigs"),
            PipelineEdge(source="n_sp", source_port="species_id", target="n_rep", target_port="artifacts"),
        ],
    )
    val = validate_pipeline(defn)
    assert val.valid is True
    assert "kraken2_prefilter" not in val.compiled_config
    assert "species_escalation" not in val.compiled_config


# ---------------------------------------------------------------------------
# W6-S5-7 (P1): KnowledgeStore.approve rejects empty/whitespace approver
# ---------------------------------------------------------------------------


def test_w6_s5_7_knowledge_store_approve_rejects_blank_approver(tmp_path: Path) -> None:
    store = KnowledgeStore(tmp_path / "knowledge.sqlite")
    eid = store.import_candidate(
        {"title": "Paper", "identifier": "PMID:12345678"}, imported_by="agent"
    )
    with pytest.raises(ValueError, match="approver"):
        store.approve(eid, "   ")
    assert "12345678" not in store.known_citations()
    # Real reviewer can still approve
    store.approve(eid, "dr_alice")
    assert "12345678" in store.known_citations()


# ---------------------------------------------------------------------------
# W6-S5-8 (P1): dag_runner._build passes env to podman inspect & handles timeout
# ---------------------------------------------------------------------------


def test_w6_s5_8_dag_runner_build_passes_env_and_handles_inspect_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.research.operators.spec import SandboxRequest

    monkeypatch.setattr(dag_runner.shutil, "which", lambda _n: "/usr/bin/podman")
    seen_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> Any:
        seen_calls.append((list(cmd), kwargs.get("env")))
        if cmd[:3] == ["podman", "image", "inspect"]:
            raise subprocess.TimeoutExpired(cmd, 60)

        class _Proc:
            returncode = 0
            stdout = "built"
            stderr = ""

        return _Proc()

    monkeypatch.setattr(dag_runner.subprocess, "run", _fake_run)
    req = SandboxRequest(
        kind="build",
        workspace=tmp_path,
        dockerfile="FROM alpine\n",
        tag="bacmap-env:test",
        env={"CONTAINERS_STORAGE_CONF": "/custom/storage.conf"},
    )
    res = dag_runner.run_sandbox(req)
    assert len(seen_calls) == 2
    assert seen_calls[1][1] is not None
    assert seen_calls[1][1].get("CONTAINERS_STORAGE_CONF") == "/custom/storage.conf"
    assert res.returncode != 0


# ---------------------------------------------------------------------------
# W6-S5-9 (P1): assembly_qc._number, from_seqkit_tsv, from_fasta bare '>'
# ---------------------------------------------------------------------------


def test_w6_s5_9_assembly_qc_finite_numbers_and_bare_fasta_header(tmp_path: Path) -> None:
    assert _number("inf", int) is None
    assert _number("NaN", float) is None
    assert _number("inf", float) is None

    tsv = tmp_path / "seqkit.tsv"
    tsv.write_text("#name\tlength\tGC\nc1\tinf\t50.0\nc2\t1000\t52.0\n", encoding="utf-8")
    parsed = from_seqkit_tsv(tsv)
    assert parsed["count"] == 1
    assert parsed["total_length"] == 1000

    fa = tmp_path / "bare.fa"
    fa.write_text(">\nACGTACGT\n", encoding="utf-8")
    fa_stats = from_fasta(fa)
    assert fa_stats["count"] == 1
    assert fa_stats["total_length"] == 8


# ---------------------------------------------------------------------------
# W6-S5-10 (P1): tasks/params.py NaN alpha, empty advstats data_path, bool/inf cores
# ---------------------------------------------------------------------------


def test_w6_s5_10_task_params_rejects_nan_alpha_empty_advstats_and_bad_cores() -> None:
    with pytest.raises(ValidationError):
        ResearchParams(
            analysis="session",
            run_id="r1",
            gene="blaKPC",
            test_name="fisher",
            alpha=float("nan"),
        )
    with pytest.raises(ValidationError):
        ResearchParams(
            analysis="advstats",
            method="mixed_logistic",
            outcome="y",
            group="g",
            predictors=["x"],
            data_path="",
        )
    with pytest.raises(ValueError, match="cores"):
        parse_engine_params(TaskType.ANALYZE, {"samples": ["S1"], "cores": float("inf")})
    with pytest.raises(ValueError, match="cores"):
        parse_engine_params(TaskType.ANALYZE, {"samples": ["S1"], "cores": True})


# ---------------------------------------------------------------------------
# W6-S5-11 (P2): core/utils.py cgMLST CRLF, non-dict JSON calls, negative alleles
# ---------------------------------------------------------------------------


def test_w6_s5_11_cgmlst_parsing_crlf_null_calls_and_negative_alleles() -> None:
    profs = parse_cgmlst_profiles("File\tScheme\tST\tL1\tL2\r\nS1\tsenterica_2\t-\t1\t2\r\n")
    assert list(profs[0].alleles.keys()) == ["L1", "L2"]

    profs2 = parse_cgmlst_profiles(
        {
            "data": [
                {
                    "sample_id": "S1",
                    "scheme": "senterica_2",
                    "st": "-",
                    "allele_calls": {
                        "L1": {"call_type": "exact", "allele_id": 1},
                        "L2": None,
                    },
                }
            ]
        }
    )
    assert profs2[0].n_total == 2
    assert profs2[0].missing_loci == ["L2"]
    assert _classify_cgmlst_allele("-1") == (None, "missing")


# ---------------------------------------------------------------------------
# W6-S5-12 (P2): panel_databases({}), sample_summary v1.10.72 AMR & non-dict JSON
# ---------------------------------------------------------------------------


def test_w6_s5_12_panel_databases_empty_dict_and_sample_summary_robustness(
    tmp_path: Path,
) -> None:
    assert panel_databases({}) == []

    res_dir = tmp_path / "results"
    (res_dir / "S1" / "gspec" / "panels").mkdir(parents=True)
    (res_dir / "S1" / "gspec" / "panels" / "card.json").write_text("{}", encoding="utf-8")
    assert sample_steps(res_dir, "S1")["amr"] is True

    (res_dir / "S1" / "report").mkdir(parents=True)
    (res_dir / "S1" / "report" / "S1_summary.json").write_text("[]", encoding="utf-8")
    assert read_summary(res_dir, "S1") is None
    assert summary_fields({"steps": None}) == {"species": "N/A", "mlst_st": "N/A", "serotype": "N/A"}
    assert summary_fields({"steps": {"species": {"species": None}}})["species"] == "N/A"
