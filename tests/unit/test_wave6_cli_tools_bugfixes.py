"""Wave 6 Batch 6C regression tests: CLI Commands & Bio Tools."""

from __future__ import annotations

import json
import subprocess
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

from bacmap.interfaces.cli import (
    approval,
    config_cmd,
    evidence,
    research,
    selection,
    specimens,
    update_cmd,
    users,
)
from bacmap.tools import pipeline, seq, services, tool_catalog

# ---------------------------------------------------------------------------
# W6-S4-1 (P0): bio_seq_ops, bio_fastq_qc, bio_seq_convert enforce path confinement
# ---------------------------------------------------------------------------


def test_w6_s4_1_seq_tools_enforce_input_and_output_path_confinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    in_ok = allowed / "a.fasta"
    in_ok.write_text(">s1\nACGTACGT\n", encoding="utf-8")
    in_out = outside / "secret.fasta"
    in_out.write_text(">s1\nACGTACGT\n", encoding="utf-8")
    fq_ok = allowed / "r.fastq"
    fq_ok.write_text("@r1\nACGT\n+\nIIII\n", encoding="utf-8")
    monkeypatch.setenv("BACMAP_ALLOWED_ROOTS", str(allowed))

    # seq_ops input outside allowed roots must be denied
    r1 = json.loads(seq.seq_ops({"operation": "gc_content", "file": str(in_out)}))
    assert "error" in r1 and "denied" in r1["error"].lower()

    # seq_ops kmer_count output_file outside allowed roots must be denied
    r2 = json.loads(
        seq.seq_ops(
            {
                "operation": "kmer_count",
                "sequence": "ACGTACGT",
                "k": 3,
                "output_file": str(outside / "kmers.tsv"),
            }
        )
    )
    assert "error" in r2 and "denied" in r2["error"].lower()
    assert not (outside / "kmers.tsv").exists()

    # fastq_qc input & report_file outside allowed roots must be denied
    r3 = json.loads(
        seq.fastq_qc(
            {"files": [str(fq_ok)], "report_file": str(outside / "qc.md")}
        )
    )
    assert "error" in r3 and "denied" in r3["error"].lower()
    assert not (outside / "qc.md").exists()

    # seq_convert input & output outside allowed roots must be denied
    r4 = json.loads(
        seq.seq_convert(
            {
                "input_file": str(in_ok),
                "output_file": str(outside / "out.fasta"),
                "output_format": "fasta",
            }
        )
    )
    assert "error" in r4 and "denied" in r4["error"].lower()
    assert not (outside / "out.fasta").exists()


# ---------------------------------------------------------------------------
# W6-S4-2 & W6-S4-3 (P1): update_cmd tag validation, downgrade delta,
#                         unknown_tag check exit, --repo validation, quiet --json
# ---------------------------------------------------------------------------


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='bacmap'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v1"], check=True)
    subprocess.run(["git", "-C", str(repo), "tag", "v1.0.0"], check=True)
    (repo / "a.txt").write_text("2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "v2"], check=True)
    subprocess.run(["git", "-C", str(repo), "tag", "v2.0.0"], check=True)


def test_w6_s4_2_and_3_update_cmd_tag_guard_downgrade_delta_and_repo_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()
    _init_git_repo(repo)

    # Arbitrary branch/flag-like ref must be rejected as unknown_tag!
    bad_plan = update_cmd.plan_update(repo, home, requested="--all", quiet=True)
    assert bad_plan["action"] == "unknown_tag"
    branch_plan = update_cmd.plan_update(repo, home, requested="HEAD", quiet=True)
    assert branch_plan["action"] == "unknown_tag"

    # Downgrade commit delta must report non-zero commits (HEAD vs older target)
    down_plan = update_cmd.plan_update(repo, home, requested="v1.0.0", quiet=True)
    assert down_plan["action"] == "downgrade"
    assert down_plan["behind"] == 1

    # --check --tag <unknown> must exit non-zero
    ns = Namespace(
        home=str(home),
        repo=str(repo),
        list=False,
        check=True,
        tag="v9.9.9",
        force=False,
        skip_deps=True,
        sync_deps=False,
        no_restart=True,
        dry_run=False,
        json=False,
    )
    with pytest.raises(SystemExit) as exc_info:
        update_cmd.run_update(ns)
    assert exc_info.value.code != 0
    out = capsys.readouterr().out
    assert "v9.9.9" in out

    # Non-checkout --repo must fail early with clean SystemExit
    not_repo = tmp_path / "empty"
    not_repo.mkdir()
    ns_bad_repo = Namespace(**{**vars(ns), "repo": str(not_repo), "tag": ""})
    with pytest.raises(SystemExit):
        update_cmd.run_update(ns_bad_repo)


# ---------------------------------------------------------------------------
# W6-S4-4 (P1): approval signature sanitizes task_id/object_hash/approver/stamp
# ---------------------------------------------------------------------------


def test_w6_s4_4_approval_signature_sanitizes_all_fields() -> None:
    sig = approval.make_approval_signature(
        task_id="t1;approver=admin\n",
        object_hash="abc;extra=1",
        approver="evil;at=2099\x1b[31m",
        timestamp="2026-01-01;note=injected",
        note="ok;semi",
    )
    assert "\n" not in sig
    assert "\x1b" not in sig
    parts = dict(item.split("=", 1) for item in sig.split(";")[1:])
    assert set(parts.keys()) == {"task_id", "object_sha256", "approver", "at", "note"}
    assert parts["approver"] == r"evil,at=2099\x1b[31m"


# ---------------------------------------------------------------------------
# W6-S4-5 (P1): query_lab_results applies test_name/interpretation/result with sample_id
# ---------------------------------------------------------------------------


def test_w6_s4_5_query_lab_results_honors_filters_with_sample_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.store.lab_results import LabResultService

    db = tmp_path / "bacmap.sqlite"
    with LabResultService(db) as svc:
        svc.add(
            strain_id="S1",
            category="AST",
            test_name="Meropenem",
            result="16",
            interpretation="R",
        )
        svc.add(
            strain_id="S1",
            category="AST",
            test_name="Amikacin",
            result="2",
            interpretation="S",
        )
    monkeypatch.setattr(services, "_DEFAULT_DB_PATH", db)
    out = json.loads(
        services.query_lab_results(
            {"sample_id": "S1", "test_name": "Meropenem", "interpretation": "R"}
        )
    )
    assert out["count"] == 1
    assert out["results"][0]["test_name"] == "Meropenem"


# ---------------------------------------------------------------------------
# W6-S4-6 (P1): _search_fulltext uses v1.10.72 AMR/virulence helpers & consistent count
# ---------------------------------------------------------------------------


def test_w6_s4_6_search_fulltext_reads_amrfinder_and_reports_page_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from bacmap.store.genome_object_service import (
        GenomeObject,
        GenomeObjectService,
        ObjectType,
    )

    gom_db = tmp_path / "gom.sqlite"
    with GenomeObjectService(gom_db) as gos:
        for idx in range(3):
            gos.create(
                GenomeObject(
                    object_id=f"obj-{idx}",
                    object_type=ObjectType.ANALYSIS,
                    version=1,
                    schema_version="1.0.0",
                    pipeline_version="1.0.0",
                    tool_versions={"amrfinder": "4.0"},
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                    created_by="test",
                    strain_id=f"S{idx}",
                    organism="Salmonella",
                    payload={
                        "amr": {
                            "amrfinderplus": [{"Gene symbol": "blaNDM-1"}],
                            "panels": {"vch_vf": [{"GENE": "ctxA"}]},
                        }
                    },
                )
            )
    monkeypatch.setattr(services, "_GOM_DB", gom_db)
    res = json.loads(services._search_fulltext("blaNDM-1", limit=2))
    assert res["count"] == 2
    assert res["total"] == 3
    assert len(res["results"]) == 2
    assert "blaNDM-1" in res["results"][0]["amr_genes"]
    assert any("blaNDM-1" in f for f in res["results"][0]["matched_fields"])


# ---------------------------------------------------------------------------
# W6-S4-7 (P1): selection CLI honors --selection, emits JSON on error,
#               and refuses non-interactive --json write without --yes
# ---------------------------------------------------------------------------


def test_w6_s4_7_selection_cli_honors_path_and_json_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    custom = tmp_path / "custom_sel.yaml"
    custom.write_text("species: {}\n", encoding="utf-8")
    ns_show = Namespace(
        home=str(tmp_path),
        selection=str(custom),
        species="",
        diff=False,
        json=True,
    )
    selection.run_selection_show(ns_show)
    shown = json.loads(capsys.readouterr().out)
    assert shown["selection_path"] == str(custom.resolve())

    # --json write without --yes or --dry-run must exit cleanly instead of prompting
    ns_write = Namespace(
        home=str(tmp_path),
        selection=str(custom),
        tool="gspec",
        species="SAL",
        mode="replace",
        databases="sen_sero",
        modes="",
        schemes="",
        from_json="",
        from_yaml="",
        dry_run=False,
        yes=False,
        json=True,
        gspec_bin="",
        gmlst_bin="",
    )
    with pytest.raises(SystemExit):
        selection.run_selection_select(ns_write)


# ---------------------------------------------------------------------------
# W6-S4-8 (P1): run_phylo_xml honors --alignment override
# ---------------------------------------------------------------------------


def test_w6_s4_8_run_phylo_xml_honors_alignment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aln = tmp_path / "override.fasta"
    aln.write_text(">a\nACGT\n>b\nACGA\n", encoding="utf-8")
    old_aln = tmp_path / "old.fasta"
    old_aln.write_text(">a\nACGT\n>b\nACGA\n", encoding="utf-8")
    prof_path = tmp_path / "profile.json"
    prof_obj = research.phylo.profile_alignment(old_aln)
    prof_path.write_text(prof_obj.model_dump_json(), encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    plan_path.write_text("{}", encoding="utf-8")

    seen_aln: list[str] = []
    monkeypatch.setattr(research, "_load_plan", lambda _p: object())

    def _fake_render(plan: Any, profile: Any, out: str, validate: bool = False) -> dict[str, Any]:
        seen_aln.append(profile.alignment)
        return {"xml": out, "xml_sha256": "abc", "validation": {"requested": False}}

    monkeypatch.setattr(research.phylo, "render_beast2_xml", _fake_render)
    ns = Namespace(
        profile=str(prof_path),
        plan=str(plan_path),
        alignment=str(aln),
        out=str(tmp_path / "out.xml"),
        validate=False,
        json=True,
    )
    research.run_phylo_xml(ns)
    assert seen_aln == [str(aln.resolve())]


# ---------------------------------------------------------------------------
# W6-S4-9 (P1): fastq_qc duplication_rate uses sequences, not IDs; ignores empty adapters
# ---------------------------------------------------------------------------


def test_w6_s4_9_fastq_qc_duplication_uses_sequence_and_skips_empty_adapter(
    tmp_path: Path,
) -> None:
    fq = tmp_path / "dup.fastq"
    fq.write_text(
        "@r1\nACGTACGTACGT\n+\nIIIIIIIIIIII\n"
        "@r2\nACGTACGTACGT\n+\nIIIIIIIIIIII\n"
        "@r3\nTTTTTTTTTTTT\n+\nIIIIIIIIIIII\n"
        "@r4\nTTTTTTTTTTTT\n+\nIIIIIIIIIIII\n",
        encoding="utf-8",
    )
    adapter = tmp_path / "adapters.fa"
    adapter.write_text(">empty\n\n>real\nGGGGGGGG\n", encoding="utf-8")
    out = json.loads(seq.fastq_qc({"files": [str(fq)], "adapter_file": str(adapter)}))
    assert out["files"][0]["duplication_rate"] == pytest.approx(0.5)
    assert "" not in out["adapter_contamination"]["adapters"]


# ---------------------------------------------------------------------------
# W6-S4-10 & W6-S4-11 (P2): CLI clean SystemExit errors, --json output, expanduser
# ---------------------------------------------------------------------------


def test_w6_s4_10_and_11_cli_error_handling_json_and_expanduser(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # research run_create invalid profile raises SystemExit (not ValueError)
    ns_create = Namespace(
        home=str(tmp_path),
        profile="nonexistent_profile",
        spec="",
        run_id="",
        gene="",
        test_name="fisher",
        analysis_type="contingency",
        run_ids="",
        study_id="",
        cohort_id="",
        plan_id="",
        note="",
        by="cli",
        json=False,
    )
    with pytest.raises(SystemExit):
        research.run_create(ns_create)

    # run_figure_template with --json and no --output emits valid JSON
    research.run_figure_template(Namespace(output="", json=True))
    tpl_json = json.loads(capsys.readouterr().out)
    assert tpl_json.get("script")

    # run_advstats_render with --json and no --output emits valid JSON
    research.run_advstats_render(
        Namespace(
            method="mixed_logistic",
            data="/data/cohort.csv",
            outcome="res",
            treatment="",
            predictors="x1",
            confounders="",
            group="ward",
            time="",
            event="",
            alpha=0.05,
            output="",
            json=True,
        )
    )
    adv_json = json.loads(capsys.readouterr().out)
    assert adv_json.get("script")

    # cli/evidence run_compact & run_expand convert ValueError to SystemExit
    with pytest.raises(SystemExit):
        evidence.run_compact(Namespace(home=str(tmp_path), run_id="../bad"))
    with pytest.raises(SystemExit):
        evidence.run_expand(Namespace(home=str(tmp_path), run_id="../bad"))

    # cli/users run_token converts ValueError (e.g. negative expires_days) to SystemExit
    from bacmap.store.users import UserService

    with UserService(tmp_path / "data" / "bacmap.sqlite") as usvc:
        usvc.create("alice", "StrongPass123!", role="admin")
    with pytest.raises(SystemExit):
        users.run_token(
            Namespace(
                home=str(tmp_path),
                username="alice",
                token_command="create",
                name="t",
                expires_days=-5,
                json=False,
            )
        )

    # cli/specimens run_assign converts invalid specimen ValueError to SystemExit
    with pytest.raises(SystemExit):
        specimens.run_assign(
            Namespace(
                home=str(tmp_path),
                specimen="../bad",
                dataset=["S1"],
                isolate=[],
                json=False,
            )
        )

    # cli/config_cmd _destination expands ~
    monkeypatch.setenv("HOME", str(tmp_path))
    dest = config_cmd._destination(Namespace(user=False, project=False, home="~/.bacmap"))
    assert dest == tmp_path / ".bacmap" / "config.toml"


# ---------------------------------------------------------------------------
# W6-S4-12 (P2): pipeline pathotype/sid guards, tool_catalog SelectionError,
#                inspect_dataset missing gom.sqlite with explicit dataset_id
# ---------------------------------------------------------------------------


def test_w6_s4_12_pipeline_catalog_and_inspect_dataset_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whitespace-only pathotype must not raise IndexError in get_sample_results
    res_dir = tmp_path / "results"
    rep = res_dir / "S1" / "report" / "S1_summary.json"
    rep.parent.mkdir(parents=True)
    rep.write_text(
        json.dumps({"steps": {"species": {"species": "E. coli"}, "dec_pathotype": "   \n  "}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(pipeline, "_RESULTS_DIR", res_dir)
    out = json.loads(pipeline.get_result({"sample_id": "S1"}))
    assert out["pathotype"] == "N/A"

    # list_samples skips invalid sample IDs in samples.tsv
    wf_dir = tmp_path / "wf"
    (wf_dir / "config").mkdir(parents=True)
    (wf_dir / "config" / "samples.tsv").write_text(
        "sample\tspecies\n../escape\tSAL\nS1\tSAL\n", encoding="utf-8"
    )
    monkeypatch.setattr(pipeline, "_DEPLOYED_WORKFLOWS_DIR", wf_dir)
    listed = json.loads(pipeline.list_samples({}))
    assert [s["sample_id"] for s in listed["samples"]] == ["S1"]

    # tool_catalog.tool_selection_options catches SelectionError from options_payload
    from bacmap.core.tool_selection import SelectionError

    monkeypatch.setattr(
        tool_catalog,
        "options_payload",
        lambda **_kw: (_ for _ in ()).throw(SelectionError("corrupt selection yaml")),
    )
    cat_out = json.loads(tool_catalog.tool_selection_options({}))
    assert "error" in cat_out and "corrupt selection yaml" in cat_out["error"]

    # inspect_dataset with explicit dataset_id when gom.sqlite is missing returns error
    monkeypatch.setattr(services, "_GOM_DB", tmp_path / "missing_gom.sqlite")
    ds_out = json.loads(services.inspect_dataset({"dataset_id": "ds_001"}))
    assert ds_out == {"error": "unknown dataset: ds_001"}
