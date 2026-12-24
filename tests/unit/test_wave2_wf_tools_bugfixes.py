"""Wave 2 Batch 2B-1 确认缺陷复现与回归测试（workflow / tools 8 项实测问题）。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.core.pipeline.definitions import BUILTIN_PIPELINES
from bacmap.store.datasets import DatasetRegistry
from bacmap.store.pipelines import build_runtime_manifest
from bacmap.tools import registry as tools_registry
from bacmap.tools import services as tools_services
from bacmap.tools.spec import DataClass
from bacmap.workflow import runner as wf_runner


def _load_script_module(rel_path: str, name: str) -> Any:
    path = Path(__file__).resolve().parents[2] / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWave2WorkflowAndToolsBugfixes:
    def test_cgmlst_batch_rule_passes_contigs_flag_accepted_by_script(
        self, tmp_path: Path
    ) -> None:
        smk_text = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "bacmap"
            / "workflow"
            / "rules"
            / "cgmlst.smk"
        ).read_text(encoding="utf-8")
        assert "--candidate-cap {params.candidate_cap:q} --contigs {input.contigs:q}" in smk_text

        script = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "bacmap"
            / "workflow"
            / "scripts"
            / "run_gmlst_typing.py"
        )
        fa1 = tmp_path / "S1.fasta"
        fa1.write_text(">c1\nACGTACGT\n", encoding="utf-8")
        # Extract the shell args pattern from cgmlst.smk: with --contigs, argparse must not fail with code 2
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--mode",
                "cgmlst_batch",
                "--output",
                str(tmp_path / "out.json"),
                "--scheme",
                "senterica_2",
                "--samples",
                "S1",
                "--max-workers",
                "1",
                "--candidate-cap",
                "100",
                "--contigs",
                str(fa1),
            ],
            capture_output=True,
            text=True,
        )
        assert "unrecognized arguments" not in proc.stderr

    def test_collect_summary_handles_omitted_amr_and_final_without_annotation(
        self, tmp_path: Path
    ) -> None:
        script_path = (
            Path(__file__).resolve().parents[2]
            / "src"
            / "bacmap"
            / "workflow"
            / "scripts"
            / "collect_summary.py"
        )
        sp_json = tmp_path / "species_id.json"
        sp_json.write_text(
            json.dumps({"species": "Salmonella enterica", "confidence": "high"}),
            encoding="utf-8",
        )
        missing = str(tmp_path / "missing")
        out_summary = tmp_path / "S1_summary.json"
        fake_snakemake = SimpleNamespace(
            wildcards=SimpleNamespace(sample="S1"),
            input=SimpleNamespace(
                qc_json=missing,
                assembly_stats=missing,
                quast=missing,
                mlst=missing,
                sistr=missing,
                contig_stats=missing,
                vfdb=missing,
                card=missing,
                plasmidfinder=missing,
                pathotype=missing,
                gspec_typing=missing,
                species_id=str(sp_json),
            ),
            output=SimpleNamespace(summary=str(out_summary)),
            params=SimpleNamespace(),
            rule="report_summary",
        )
        ns: dict[str, Any] = {"__file__": str(script_path), "snakemake": fake_snakemake}
        exec(  # noqa: S102 — Snakemake script execution harness (mirrors test_collect_summary.py)
            compile(script_path.read_text(encoding="utf-8"), str(script_path), "exec"), ns
        )
        summary = json.loads(out_summary.read_text(encoding="utf-8"))
        assert summary["steps"]["amr"]["amrfinderplus"] == []
        assert summary.get("prelim") is not True

    def test_snakefile_preserves_zero_padded_numeric_sample_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        deployed = wf_runner.deploy()
        asm_dir = home / "gs" / "00123"
        asm_dir.mkdir(parents=True)
        (asm_dir / "00123.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "00123\tSAL\t\t\t\tgs/00123/00123.fasta\n",
            encoding="utf-8",
        )
        runner = wf_runner.WorkflowRunner(deployed_dir=deployed)
        target = [str(home / "results" / "00123" / "report" / "00123_summary.json")]
        dr = runner.dry_run(target)
        out = dr.stdout + dr.stderr
        assert dr.returncode == 0, out[-1500:]
        assert "00123_summary.json" in out

    def test_bio_inspect_dataset_verify_is_readonly_and_classified_d4(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        d4_file = tmp_path / "patient_phi.csv"
        d4_file.write_text("id,patient\nS1,Alice\n", encoding="utf-8")
        gom_db = tmp_path / "gom.sqlite"
        with DatasetRegistry(gom_db) as reg:
            ds = reg.register(d4_file, registered_by="u", data_class="D4")
        d4_file.write_text("id,patient\nS1,Modified\n", encoding="utf-8")

        monkeypatch.setattr(tools_services, "_GOM_DB", gom_db)
        out = json.loads(
            tools_services.inspect_dataset({"dataset_id": ds.dataset_id, "verify": True})
        )
        assert out["status"] == "changed"
        # Read-only MCP tool MUST NOT mutate persistent gom.sqlite status
        with DatasetRegistry(gom_db) as reg:
            stored = reg.get(ds.dataset_id)
            assert stored is not None and stored.status == "registered"

        spec = tools_registry.get("bio_inspect_dataset")
        assert spec.output_data_class >= DataClass.D4

    def test_snv_smk_quotes_validation_path_and_honors_snv_ska_active(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "my workspace"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        deployed = wf_runner.deploy()
        asm_dir = home / "gs" / "S1"
        asm_dir.mkdir(parents=True)
        (asm_dir / "S1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "S1\tSAL\t\t\t\tgs/S1/S1.fasta\n",
            encoding="utf-8",
        )
        # Set snv.enabled=false in config.local.yaml, but enable snv_ska via pipeline manifest
        (deployed / "config" / "config.local.yaml").write_text(
            "taxonomy_validation: true\nsnv:\n  enabled: false\n",
            encoding="utf-8",
        )
        manifest = build_runtime_manifest(home, BUILTIN_PIPELINES["fast-surveillance"].name)
        m_path = tmp_path / "fast_manifest.json"
        m_path.write_text(json.dumps(manifest), encoding="utf-8")

        runner = wf_runner.WorkflowRunner(deployed_dir=deployed)
        dr_cm = runner.dry_run([str(home / "results" / "S1" / "qc" / "checkm2.json")])
        out_cm = dr_cm.stdout + dr_cm.stderr
        assert dr_cm.returncode == 0, out_cm[-1500:]
        assert f"--validation-json '{home}/results/S1/taxonomy/validation.json'" in out_cm

        dr_snv = runner.dry_run(
            [str(home / "results" / "S1" / "snv" / "ska_status.json")],
            env_overrides={"BACMAP_PIPELINE_MANIFEST": str(m_path)},
        )
        out_snv = dr_snv.stdout + dr_snv.stderr
        assert dr_snv.returncode == 0, out_snv[-1500:]
        assert "--enabled true" in out_snv

    def test_generate_snp_matrix_rejects_spanning_deletions_and_ref_n_only_sites(self) -> None:
        mod = _load_script_module(
            "src/bacmap/workflow/scripts/generate_snp_matrix.py",
            "wave2_generate_snp_matrix",
        )
        assert mod._is_single_base_snp("A", "G,*") is False
        assert mod._is_single_base_snp("A", ".") is False
        assert mod._is_single_base_snp("A", "G") is True

        v_missing = [["chr", "2", ".", "A", "T", "50", ".", ".", "GT", "0", "./."]]
        sites, _mat = mod.build_snp_matrix(["S1", "S2"], v_missing)
        assert sites == []

    def test_kraken2_report_matches_eco_and_rejects_unrelated_salinibacter(self) -> None:
        mod = _load_script_module(
            "src/bacmap/workflow/scripts/kraken2_report.py",
            "wave2_kraken2_report",
        )
        bracken_eco = "name\tfraction_total_reads\tnew_est_reads\nEscherichia coli\t0.99\t990\n"
        res_eco = mod.build_result("", bracken_eco, "ECO")
        assert res_eco["result"]["declared_abundance_pct"] == 99.0
        assert res_eco["result"]["confidence"] == "high"

        bracken_sal = "name\tfraction_total_reads\tnew_est_reads\nSalinibacter ruber\t0.95\t950\n"
        res_sal = mod.build_result("", bracken_sal, "SAL")
        assert res_sal["result"]["species"] == "Off-target"
        assert "off_target_species" in res_sal["result"]["flags"]

    def test_cohort_html_reports_quote_newick_js_and_escape_xss(
        self, tmp_path: Path
    ) -> None:
        mod = _load_script_module(
            "src/bacmap/tools/_scripts/generate_report.py",
            "wave2_generate_report",
        )
        block = mod._phylotree_block_html("c", "f", "(S1:0.1,S2:0.2);")
        assert 'tree("(S1:0.1,S2:0.2);")' in block

        out_snp = tmp_path / "cohort_snp.html"
        mod.generate_cohort_html(
            {
                "tree_newick": "</script><script>alert(1)</script>",
                "samples": ["S1"],
                "pairwise_distances": {},
            },
            out_snp,
        )
        snp_html = out_snp.read_text(encoding="utf-8")
        assert "<script>alert(1)</script>" not in snp_html

        assert "<script>" not in mod._thresholds_html({"<script>x</script>": 1})

        out_cg = tmp_path / "cohort_cg.html"
        mod.generate_cgmlst_cohort_html(
            {
                "tree_newick": "(S1:0.1,S2:0.2);",
                "scheme": "<img src=x onerror=alert(1)>",
                "group": "<script>g</script>",
                "organism": "<b>org</b>",
                "samples": ["S1"],
                "allele_distances": {},
            },
            out_cg,
        )
        cg_html = out_cg.read_text(encoding="utf-8")
        assert "<script>g</script>" not in cg_html
        assert "<img src=x onerror=alert(1)>" not in cg_html
