"""Regression tests for the workflow orchestration audit P1/P2/P3 fixes."""

from __future__ import annotations

import gzip
import importlib.util
import json
import os
import re
import runpy
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.workflow import runner as wf_runner
from bacmap.workflow import samples_registry as sr
from bacmap.workflow.config_validation import (
    ConfigError,
    validate_workflow_config,
)
from bacmap.workflow.proc import run_process_group

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "src" / "bacmap" / "workflow" / "scripts"
_RULES = _ROOT / "src" / "bacmap" / "workflow" / "rules"


def _load_script(name: str, module_name: str | None = None):
    spec = importlib.util.spec_from_file_location(
        module_name or f"_phase1_{name}", _SCRIPTS / f"{name}.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _deploy_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "home") -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
    wf_runner.deploy()
    return home


def _write_samples(home: Path, rows: list[str]) -> None:
    (home / "workflows" / "bacmap" / "config" / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tassembly\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )


def _make_fastq(path: Path, lengths: list[int]) -> None:
    lines: list[str] = []
    for i, length in enumerate(lengths):
        lines.extend([f"@r{i}", "A" * length, "+", "I" * length])
    data = "\n".join(lines) + "\n"
    if path.suffix == ".gz":
        path.write_bytes(gzip.compress(data.encode()))
    else:
        path.write_text(data, encoding="utf-8")


def _reads_row(home: Path, sid: str, species: str) -> str:
    d = home / "gs" / sid
    d.mkdir(parents=True, exist_ok=True)
    _make_fastq(d / f"{sid}_R1.fastq.gz", [150] * 60)
    _make_fastq(d / f"{sid}_R2.fastq.gz", [150] * 60)
    return (
        f"{sid}\t{species}\tgs/{sid}/{sid}_R1.fastq.gz\t"
        f"gs/{sid}/{sid}_R2.fastq.gz\t"
    )


def _fasta_row(home: Path, sid: str, species: str) -> str:
    d = home / "gs" / sid
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.fasta").write_text(">c1\nACGTACGTACGT\n", encoding="utf-8")
    return f"{sid}\t{species}\t\t\tgs/{sid}/{sid}.fasta"


def _dry(home: Path, targets: list[str] | None = None):
    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    return runner.dry_run(targets)


def _summary_target(home: Path, sid: str) -> str:
    return str(home / "results" / sid / "report" / f"{sid}_summary.json")


def _load_collect_summary(
    tmp_path: Path,
    *,
    gspec_typing: dict[str, Any],
    pathotype: dict[str, Any] | None,
    recombination: dict[str, Any] | None,
    cgmlst: dict[str, Any] | None,
) -> dict[str, Any]:
    rep = tmp_path / "results" / "S1" / "report"
    rep.mkdir(parents=True, exist_ok=True)
    out = rep / "S1_summary.json"
    missing = tmp_path / "missing"
    sid = tmp_path / "species.json"
    sid.write_text(json.dumps({"species": "Salmonella"}), encoding="utf-8")
    gspec_path = tmp_path / "gspec_typing.json"
    gspec_path.write_text(json.dumps(gspec_typing), encoding="utf-8")
    attrs: dict[str, Any] = {
        "assembly_stats": str(missing),
        "quast": str(missing),
        "contig_stats": str(missing),
        "species_id": str(sid),
        "mlst": str(missing),
        "gspec_typing": str(gspec_path),
        "amrfinderplus": str(missing),
        "annotation": str(missing),
    }
    if pathotype is not None:
        p = tmp_path / "pathotype.json"
        p.write_text(json.dumps(pathotype), encoding="utf-8")
        attrs["pathotype"] = str(p)
    if recombination is not None:
        p = tmp_path / "recombination.json"
        p.write_text(json.dumps(recombination), encoding="utf-8")
        attrs["recombination"] = str(p)
    if cgmlst is not None:
        p = tmp_path / "cgmlst.json"
        p.write_text(json.dumps(cgmlst), encoding="utf-8")
        attrs["cgmlst"] = str(p)
    snakemake = SimpleNamespace(
        wildcards=SimpleNamespace(sample="S1"),
        input=SimpleNamespace(**attrs),
        output=SimpleNamespace(summary=str(out)),
    )
    src = (_SCRIPTS / "collect_summary.py").read_text(encoding="utf-8")
    exec(  # noqa: S102
        compile(src, "collect_summary.py", "exec"),
        {"snakemake": snakemake, "__name__": "x"},
    )
    return json.loads(out.read_text(encoding="utf-8"))


class TestTargetClosure:
    def test_single_sample_default_includes_cgmlst(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        _write_samples(home, [_reads_row(home, "S1", "Salmonella")])
        proc = _dry(home, [_summary_target(home, "S1")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "typing_cgmlst_batch" in proc.stdout
        assert "typing_cgmlst" in proc.stdout
        assert "typing/cgmlst.json" in proc.stdout

    def test_recombination_target_included_when_plan_enabled(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch, name="home recomb")
        _write_samples(
            home,
            [
                _reads_row(home, "S1", "Salmonella"),
                _reads_row(home, "S2", "Salmonella"),
            ],
        )
        proc = _dry(home, [_summary_target(home, "S1")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "recombination_detect" in proc.stdout
        assert "recombination.json" in proc.stdout

    def test_selection_disabling_cgmlst_removes_target(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        (home / "config").mkdir(parents=True, exist_ok=True)
        (home / "config" / "tool_selection.yaml").write_text(
            "schema: bacmap.tool_selection/1\n"
            "species:\n"
            "  VPA:\n"
            "    gmlst:\n"
            "      mode: replace\n"
            "      modes: [mlst]\n"
            "      schemes:\n"
            "        mlst: vparahaemolyticus_1\n",
            encoding="utf-8",
        )
        _write_samples(home, [_fasta_row(home, "V1", "VPA")])
        proc = _dry(home, [_summary_target(home, "V1")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "typing_cgmlst_batch" not in proc.stdout
        assert "typing_mlst" in proc.stdout

    def test_unk_species_fails_fast(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        _write_samples(home, [_reads_row(home, "U1", "UNK")])
        proc = _dry(home, [_summary_target(home, "U1")])
        assert proc.returncode != 0
        combined = proc.stdout + proc.stderr
        assert "UNK" in combined and "物种未识别" in combined


class TestMemoryBudget:
    def test_rule_mem_requests_clipped_to_injected_budget(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        _write_samples(home, [_fasta_row(home, "A1", "Salmonella")])
        monkeypatch.setenv("BACMAP_SNAKEMAKE_MEM_MB", "2048")
        proc = _dry(home, [_summary_target(home, "A1")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        requests = [int(x) for x in re.findall(r"mem_mb=(\d+)", proc.stdout)]
        assert requests
        assert max(requests) <= 2048
        assert 2048 in requests

    def test_shovill_ram_aligned_to_budget(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        _write_samples(home, [_reads_row(home, "S1", "Salmonella")])
        monkeypatch.setenv("BACMAP_SNAKEMAKE_MEM_MB", "2048")
        proc = _dry(home, [_summary_target(home, "S1")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        shovill_lines = [
            line for line in proc.stdout.splitlines()
            if "shovill --R1" in line
        ]
        assert shovill_lines
        assert "--ram 2 " in shovill_lines[0]


class TestExternalFailurePropagation:
    def test_gspec_failed_status_exits_nonzero(self, tmp_path, monkeypatch):
        mod = _load_script("run_gspec_typing")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")

        def _timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, timeout=5)

        monkeypatch.setattr(mod.subprocess, "run", _timeout)
        out = tmp_path / "typing.json"
        rc = mod.run(
            tmp_path / "c.fasta", out, tmp_path / "wd",
            databases=["lmo_sero"], timeout=5,
        )
        assert rc != 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["status"] == "failed"
        entry = data["databases"]["lmo_sero"]
        assert entry["status"] == "failed"
        assert entry["stage"] == "screen"
        assert "timeout" in entry["error"]
        assert entry["returncode"] is None

    def test_dec_failure_keeps_stage_error_returncode(self, tmp_path, monkeypatch):
        mod = _load_script("run_dec_typing")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=3, stdout="", stderr="dec boom"),
        )
        out = tmp_path / "pathotype.json"
        rc = mod.run(tmp_path / "c.fasta", out, tmp_path / "wd", db="eco_dec", timeout=10)
        assert rc != 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["status"] == "failed"
        assert data["stage"] == "screen"
        assert data["returncode"] == 3
        assert "dec boom" in data["error"]

    def test_recombination_failure_cleans_stale_workdir(self, tmp_path, monkeypatch):
        mod = _load_script("run_recombination")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/run_gubbins.py")
        wd = tmp_path / "gubbins"
        wd.mkdir()
        stale = wd / "gubbins.recombination_predictions.gff"
        stale.write_text("old predictions", encoding="utf-8")

        def _run(cmd, **kwargs):
            if "--version" in cmd:
                return SimpleNamespace(returncode=0, stdout="gubbins 3.4", stderr="")
            return SimpleNamespace(returncode=2, stdout="", stderr="tree failed")

        monkeypatch.setattr(mod.subprocess, "run", _run)
        out = tmp_path / "recombination.json"
        rc = mod.run(tmp_path / "a.fasta", out, wd, threads=1, seed=1, timeout=10)
        assert rc != 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["status"] == "failed"
        assert data["stage"] == "run"
        assert data["returncode"] == 2
        assert "tree failed" in data["error"]
        assert data.get("recombination_predictions") is None
        assert data.get("final_tree") is None
        assert not stale.exists()

    def _cgmlst_module(self, monkeypatch):
        mod = _load_script("run_gmlst_typing")
        return mod

    def test_cgmlst_batch_rejects_invalid_json_missing_or_failed_rows(
        self, tmp_path, monkeypatch
    ):
        mod = _load_script("run_gmlst_typing")

        cases = {
            "invalid": lambda p: p.write_text("not json", encoding="utf-8"),
            "empty": lambda p: p.write_text("", encoding="utf-8"),
            "missing": lambda p: p.write_text(
                json.dumps(
                    {
                        "schema_version": "gmlst-typing-v1",
                        "data": [
                            {"sample_id": "S1", "scheme": "s", "st": 1,
                             "status": "PERFECT", "allele_calls": {}}
                        ],
                    }
                ),
                encoding="utf-8",
            ),
            "failed_row": lambda p: p.write_text(
                json.dumps(
                    {
                        "schema_version": "gmlst-typing-v1",
                        "data": [
                            {"sample_id": "S1", "scheme": "s", "st": 1,
                             "status": "PERFECT", "allele_calls": {}},
                            {"sample_id": "S2", "scheme": "s", "st": None,
                             "status": "FAILED", "error": "crash"},
                        ],
                    }
                ),
                encoding="utf-8",
            ),
        }
        for label, writer in cases.items():
            out = tmp_path / f"{label}.json"

            def _fake_run(cmd, *, env=None, writer=writer):
                target = Path(cmd[cmd.index("-o") + 1])
                writer(target)
                return 0, "", "", ""

            monkeypatch.setattr(mod, "_run", _fake_run)
            rc = mod.run_cgmlst_batch(
                ["a.fasta", "b.fasta"], out,
                scheme="senterica_2", samples=["S1", "S2"],
                threads=2, max_workers=2, candidate_cap=100,
            )
            assert rc != 0, label
            rows = json.loads(out.read_text(encoding="utf-8"))["data"]
            assert [r["sample_id"] for r in rows] == ["S1", "S2"], label
            assert all(r["status"] == "FAILED" for r in rows), label
            assert all("invalid cgmlst batch output" in r["error"] for r in rows), label

    def test_cgmlst_batch_accepts_valid_complete_output(self, tmp_path, monkeypatch):
        mod = _load_script("run_gmlst_typing")

        def _fake_run(cmd, *, env=None):
            target = Path(cmd[cmd.index("-o") + 1])
            target.write_text(
                json.dumps(
                    {
                        "schema_version": "gmlst-typing-v1",
                        "data": [
                            {"sample_id": "S1", "scheme": "s", "st": 1,
                             "status": "PERFECT", "allele_calls": {}},
                            {"sample_id": "S2", "scheme": "s", "st": 2,
                             "status": "PERFECT", "allele_calls": {}},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return 0, "", "", ""

        monkeypatch.setattr(mod, "_run", _fake_run)
        out = tmp_path / "ok.json"
        rc = mod.run_cgmlst_batch(
            ["a.fasta", "b.fasta"], out,
            scheme="senterica_2", samples=["S1", "S2"],
            threads=2, max_workers=2, candidate_cap=100,
        )
        assert rc == 0

    def test_mlst_invalid_output_fails(self, tmp_path, monkeypatch):
        mod = _load_script("run_gmlst_typing")

        def _fake_run(cmd, *, env=None):
            Path(cmd[cmd.index("-o") + 1]).write_text("not json", encoding="utf-8")
            return 0, "", "", ""

        monkeypatch.setattr(mod, "_run", _fake_run)
        out = tmp_path / "mlst.json"
        rc = mod.run_mlst(["a.fasta"], out, sample_id="S1", scheme="senterica_1")
        assert rc != 0
        row = json.loads(out.read_text())["data"][0]
        assert row["status"] == "FAILED" and row["stage"] == "typing"

    def test_collect_summary_preserves_failure_diagnostics(self, tmp_path):
        summary = _load_collect_summary(
            tmp_path,
            gspec_typing={
                "status": "failed",
                "databases": {
                    "sen_sero": {
                        "status": "failed",
                        "stage": "typing",
                        "error": "gspec boom",
                        "returncode": 4,
                    }
                },
            },
            pathotype={
                "status": "failed",
                "stage": "screen",
                "error": "dec boom",
                "returncode": 2,
            },
            recombination={
                "status": "failed",
                "stage": "run",
                "error": "gubbins boom",
                "returncode": 1,
            },
            cgmlst={
                "schema_version": "gmlst-typing-v1",
                "data": [
                    {
                        "sample_id": "S1",
                        "scheme": "senterica_2",
                        "st": None,
                        "status": "FAILED",
                        "stage": "typing",
                        "error": "gmlst boom",
                    }
                ],
            },
        )
        gspec = summary["steps"]["gspec_typing"]
        assert gspec["status"] == "failed"
        assert gspec["databases"]["sen_sero"]["stage"] == "typing"
        assert gspec["databases"]["sen_sero"]["returncode"] == 4
        dec = summary["steps"]["dec"]
        assert dec["pathotype_status"] == "failed"
        assert dec["pathotype_stage"] == "screen"
        assert dec["pathotype_error"] == "dec boom"
        assert dec["pathotype_returncode"] == 2
        assert summary["steps"]["recombination"]["status"] == "failed"
        assert summary["steps"]["recombination"]["stage"] == "run"
        assert summary["steps"]["cgmlst"]["status"] == "FAILED"
        assert summary["steps"]["cgmlst"]["stage"] == "typing"


class TestCgmlstGroupsAndThresholds:
    def test_group_excludes_samples_without_cgmlst_mode(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        (home / "config").mkdir(parents=True, exist_ok=True)
        (home / "config" / "tool_selection.yaml").write_text(
            "schema: bacmap.tool_selection/1\n"
            "species:\n"
            "  VPA:\n"
            "    gmlst:\n"
            "      mode: replace\n"
            "      modes: [mlst]\n"
            "      schemes:\n"
            "        mlst: vparahaemolyticus_1\n",
            encoding="utf-8",
        )
        local = home / "workflows" / "bacmap" / "config" / "config.local.yaml"
        local.write_text("cgmlst:\n  run_cgmlst_cohort: true\n", encoding="utf-8")
        _write_samples(
            home,
            [_fasta_row(home, "V1", "VPA"), _fasta_row(home, "V2", "VPA")],
        )
        proc = _dry(home)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "cgmlst_summary" not in proc.stdout
        assert "typing_cgmlst_batch" not in proc.stdout
        assert "excluding sample" in (proc.stdout + proc.stderr)

    def test_mixed_group_with_one_disabled_mode_drops_cohort(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch, name="home mixed")
        (home / "config").mkdir(parents=True, exist_ok=True)
        (home / "config" / "tool_selection.yaml").write_text(
            "schema: bacmap.tool_selection/1\n"
            "samples:\n"
            "  V1:\n"
            "    gmlst:\n"
            "      mode: replace\n"
            "      modes: [mlst]\n",
            encoding="utf-8",
        )
        local = home / "workflows" / "bacmap" / "config" / "config.local.yaml"
        local.write_text("cgmlst:\n  run_cgmlst_cohort: true\n", encoding="utf-8")
        _write_samples(
            home,
            [_fasta_row(home, "V1", "VPA"), _fasta_row(home, "V2", "VPA")],
        )
        proc = _dry(home)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "cgmlst_summary" not in proc.stdout
        assert "V1" in (proc.stdout + proc.stderr)
        assert "excluding sample" in (proc.stdout + proc.stderr)

    def test_rule_uses_merged_thresholds_snapshot(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch, name="home thresholds")
        local = home / "workflows" / "bacmap" / "config" / "config.local.yaml"
        local.write_text(
            "cgmlst:\n"
            "  run_cgmlst_cohort: true\n"
            "  thresholds:\n"
            "    SAL:\n"
            "      outbreak_allele_dist: 7\n",
            encoding="utf-8",
        )
        _write_samples(
            home,
            [_fasta_row(home, "S1", "Salmonella"), _fasta_row(home, "S2", "Salmonella")],
        )
        target = str(home / "results" / "cgmlst" / "salmonella" / "cgmlst_summary.json")
        proc = _dry(home, [target])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        lines = [
            line for line in proc.stdout.splitlines()
            if "generate_cgmlst_summary.py" in line and "Shell command:" in line
        ]
        assert lines
        assert "--thresholds-json" in lines[0]
        assert "outbreak_allele_dist" in lines[0] and "7" in lines[0]
        assert "config/config.yaml" not in lines[0]

    def _summary_inputs(self, tmp_path: Path):
        tree = tmp_path / "core.treefile"
        tree.write_text("(A:1,B:1);", encoding="utf-8")
        matrix = tmp_path / "distance_matrix.json"
        matrix.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-visual-matrix-v1",
                    "data": {"labels": ["A", "B"], "matrix": [[0, 4], [4, 0]]},
                }
            ),
            encoding="utf-8",
        )
        profiles = tmp_path / "profiles.tsv"
        profiles.write_text(
            "File\tScheme\tST\tL1\tL2\nA\ts1\t-\t1\t1\nB\ts1\t-\t1\t2\n",
            encoding="utf-8",
        )
        return tree, matrix, profiles

    def test_summary_script_thresholds_json_and_local_merge(self, tmp_path, monkeypatch):
        mod = _load_script("generate_cgmlst_summary")
        tree, matrix, profiles = self._summary_inputs(tmp_path)
        out = tmp_path / "summary.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "generate_cgmlst_summary.py",
                str(tree), str(matrix), str(profiles), str(out),
                "--group", "salmonella",
                "--thresholds-json",
                json.dumps({"SAL": {"outbreak_allele_dist": 3}}),
            ],
        )
        assert mod.main() == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["thresholds_applied"] == {"outbreak_allele_dist": 3}
        assert data["thresholds_source"] == "merged_config"
        assert len(data["thresholds_sha256"]) == 64

        cfg_dir = tmp_path / "cfg"
        cfg_dir.mkdir()
        cfg = cfg_dir / "config.yaml"
        cfg.write_text(
            "cgmlst:\n  thresholds:\n    SAL:\n      outbreak_allele_dist: 10\n",
            encoding="utf-8",
        )
        (cfg_dir / "config.local.yaml").write_text(
            "cgmlst:\n  thresholds:\n    SAL:\n      outbreak_allele_dist: 7\n",
            encoding="utf-8",
        )
        out2 = tmp_path / "summary2.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "generate_cgmlst_summary.py",
                str(tree), str(matrix), str(profiles), str(out2),
                "--group", "salmonella", "--config-file", str(cfg),
            ],
        )
        assert mod.main() == 0
        data2 = json.loads(out2.read_text(encoding="utf-8"))
        assert data2["thresholds_applied"] == {"outbreak_allele_dist": 7}
        assert data2["thresholds_source"] == "config_file"

        out3 = tmp_path / "summary3.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "generate_cgmlst_summary.py",
                str(tree), str(matrix), str(profiles), str(out3),
                "--group", "salmonella", "--thresholds-json", "{bad",
            ],
        )
        assert mod.main() != 0
        assert not out3.exists()

    def test_cgmlst_profiles_strict_by_default(self, tmp_path):
        from bacmap.workflow.cgmlst_profiles import build_cgmlst_profiles

        valid = tmp_path / "valid.json"
        valid.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": "S1",
                            "scheme": "s",
                            "st": None,
                            "allele_calls": {"L1": {"allele_id": 1}},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        failed = tmp_path / "failed.json"
        failed.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": "F1",
                            "scheme": "s",
                            "status": "FAILED",
                            "error": "boom",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            build_cgmlst_profiles([("S1", valid), ("F1", failed)])
        _tsv, degraded_meta = build_cgmlst_profiles(
            [("S1", valid), ("F1", failed)], allow_degraded=True
        )
        assert degraded_meta["degraded"] is True
        assert degraded_meta["n_profile_samples"] == 1
        # two valid + one failed: strict rejects, degraded accepts with meta flag
        valid2 = tmp_path / "valid2.json"
        valid2.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": "S2",
                            "scheme": "s",
                            "st": None,
                            "allele_calls": {"L1": {"allele_id": 2}},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="failed sample"):
            build_cgmlst_profiles([("S1", valid), ("S2", valid2), ("F1", failed)])
        _tsv, meta = build_cgmlst_profiles(
            [("S1", valid), ("S2", valid2), ("F1", failed)], allow_degraded=True
        )
        assert meta["degraded"] is True
        assert meta["n_profile_samples"] == 2
        assert meta["n_failed_samples"] == 1


class TestRunnerProcessGroupCleanup:
    def _spawn_script(self, tmp_path: Path) -> Path:
        script = tmp_path / "spawn_grandchild.py"
        script.write_text(
            textwrap.dedent(
                """
                import pathlib, subprocess, sys, time
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding="utf-8")
                time.sleep(30)
                """
            ),
            encoding="utf-8",
        )
        return script

    def _pid_alive(self, pid: int) -> bool:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            return False
        # field 3 after comm (which may contain spaces) — parse after ')'
        tail = stat.rsplit(")", 1)[-1].strip().split()
        state = tail[0] if tail else ""
        if state == "Z":
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    def test_run_process_group_kills_grandchild(self, tmp_path):
        script = self._spawn_script(tmp_path)
        pidfile = tmp_path / "child.pid"
        result, timed_out = run_process_group(
            [sys.executable, str(script), str(pidfile)],
            timeout=1.5,
            grace=0.5,
        )
        assert timed_out
        assert result.returncode != 0
        pid = int(pidfile.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 2.0
        while self._pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not self._pid_alive(pid)

    def test_runner_timeout_returns_failure_and_cleans_group(
        self, tmp_path, monkeypatch
    ):
        import stat

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "snakemake"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "pathlib.Path(os.environ['FAKE_CHILD_PID_FILE']).write_text(str(child.pid))\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        pidfile = tmp_path / "runner_child.pid"
        env = dict(os.environ)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["FAKE_CHILD_PID_FILE"] = str(pidfile)
        monkeypatch.setattr(wf_runner, "_env_with_src", lambda: dict(env))
        runner = wf_runner.WorkflowRunner(deployed_dir=tmp_path, timeout=1)
        result = runner.run(["dummy-target"])
        assert result.returncode != 0
        assert "timed out" in result.stderr
        pid = int(pidfile.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 2.0
        while self._pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not self._pid_alive(pid)


class TestLongreadRegistrationMerge:
    def _longread_body(self) -> str:
        return "".join(f"@r{i}\n{'A' * 1500}\n+\n{'I' * 1500}\n" for i in range(60))

    def test_hybrid_checksum_covers_all_modalities_and_is_idempotent(self, tmp_path):
        home = tmp_path / "home"
        d = tmp_path / "reads"
        d.mkdir()
        _make_fastq(d / "S1_R1.fastq.gz", [100])
        _make_fastq(d / "S1_R2.fastq.gz", [100])
        _make_fastq(d / "S1.fastq.gz", [1500] * 60)
        first = sr.register_fastqs_dir(home, d, "VPA")
        assert first["samples"] == ["S1"]
        _, header, rows = sr._load_table(home)
        record = dict(zip(header, rows[0], strict=True))
        expected = sr._checksum(
            [Path(record["R1"]), Path(record["R2"]), Path(record["longread"])]
        )
        assert record["checksum"] == expected
        assert record["longread"].endswith("S1.fastq.gz")
        assert record["platform"] == "nanopore"

        again = sr.register_fastqs_dir(home, d, "VPA")
        assert again["added"] == 0 and again["reused"] == 1
        _, _h, rows2 = sr._load_table(home)
        assert dict(zip(_h, rows2[0], strict=True))["checksum"] == expected

    def test_longread_only_then_short_pair_merges(self, tmp_path):
        home = tmp_path / "home"
        d1 = tmp_path / "lr"
        d1.mkdir()
        _make_fastq(d1 / "S2.fastq.gz", [1500] * 60)
        assert sr.register_fastqs_dir(home, d1, "VPA")["samples"] == ["S2"]
        d2 = tmp_path / "short"
        d2.mkdir()
        _make_fastq(d2 / "S2_R1.fastq.gz", [100])
        _make_fastq(d2 / "S2_R2.fastq.gz", [100])
        sr.register_fastqs_dir(home, d2, "VPA")
        _, header, rows = sr._load_table(home)
        record = dict(zip(header, rows[0], strict=True))
        assert record["R1"] and record["R2"] and record["longread"]
        expected = sr._checksum(
            [Path(record["R1"]), Path(record["R2"]), Path(record["longread"])]
        )
        assert record["checksum"] == expected

    def test_different_longread_raises_and_same_resolve_is_idempotent(self, tmp_path):
        home = tmp_path / "home"
        d1 = tmp_path / "a"
        d1.mkdir()
        _make_fastq(d1 / "S1_R1.fastq.gz", [100])
        _make_fastq(d1 / "S1_R2.fastq.gz", [100])
        _make_fastq(d1 / "S1.fastq.gz", [1500] * 60)
        sr.register_fastqs_dir(home, d1, "VPA")

        # Different longread content same ID → hard error.
        d2 = tmp_path / "b"
        d2.mkdir()
        _make_fastq(d2 / "S1_R1.fastq.gz", [100])
        _make_fastq(d2 / "S1_R2.fastq.gz", [100])
        (d2 / "S1.fastq.gz").write_bytes(
            gzip.compress(
                "".join(f"@r{i}\n{'G' * 1500}\n+\n{'I' * 1500}\n" for i in range(60)).encode()
            )
        )
        with pytest.raises(ValueError, match="dataset id collision"):
            sr.register_fastqs_dir(home, d2, "VPA")

        # Different longread filename resolving to the same physical file is ok.
        d3 = tmp_path / "c"
        d3.mkdir()
        (d3 / "S1_R1.fastq.gz").symlink_to(d1 / "S1_R1.fastq.gz")
        (d3 / "S1_R2.fastq.gz").symlink_to(d1 / "S1_R2.fastq.gz")
        (d3 / "S1.fastq.gz").symlink_to(d1 / "S1.fastq.gz")
        again = sr.register_fastqs_dir(home, d3, "VPA")
        assert again["added"] == 0


class TestVendorAtomic:
    def _fake_gmlst(self, tmp_path: Path) -> Path:
        script = tmp_path / "fake_gmlst.py"
        script.write_text(
            f"#!{sys.executable}\n"
            "import os, pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('gmlst 9.9'); raise SystemExit(0)\n"
            "mode = os.environ.get('FAKE_MODE', 'ok')\n"
            "if mode == 'fail':\n"
            "    print('net down', file=sys.stderr); raise SystemExit(2)\n"
            "scheme = sys.argv[sys.argv.index('-s') + 1]\n"
            "d = pathlib.Path(scheme); d.mkdir(parents=True, exist_ok=True)\n"
            "if mode == 'empty':\n"
            "    raise SystemExit(0)\n"
            "for i in range(2):\n"
            "    (d / f'L{i}.tfa').write_text('>x\\nACGT\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def _old_scheme(self, out: Path) -> Path:
        scheme = out / "senterica_2"
        scheme.mkdir(parents=True, exist_ok=True)
        (scheme / "old.tfa").write_text(">old\nAAAA\n", encoding="utf-8")
        (scheme / ".meta.json").write_text('{"old": true}', encoding="utf-8")
        return scheme

    def test_success_atomic_replaces_and_failure_preserves_old(self, tmp_path, monkeypatch):
        mod = _load_script("vendor_cgmlst_schemes")
        fake = self._fake_gmlst(tmp_path)
        out = tmp_path / "out"
        old = self._old_scheme(out)

        monkeypatch.setenv("FAKE_MODE", "fail")
        with pytest.raises(RuntimeError, match="download failed"):
            mod._download_scheme(str(fake), "senterica_2", old)
        assert (old / "old.tfa").is_file()
        assert json.loads((old / ".meta.json").read_text()) == {"old": True}
        assert not [p for p in out.iterdir() if p.name.startswith(".")]

        monkeypatch.setenv("FAKE_MODE", "empty")
        with pytest.raises(RuntimeError, match="no locus files"):
            mod._download_scheme(str(fake), "senterica_2", old)
        assert (old / "old.tfa").is_file()
        assert not [p for p in out.iterdir() if p.name.startswith(".")]

        monkeypatch.setenv("FAKE_MODE", "ok")
        meta = mod.vendor_scheme("senterica_2", out, str(fake))
        assert meta["locus_count"] == 2
        assert not (out / "senterica_2" / "old.tfa").exists()
        assert (out / "senterica_2" / "L0.tfa").is_file()
        assert json.loads((out / "senterica_2" / ".meta.json").read_text())["scheme"] == "senterica_2"
        assert not [p for p in out.iterdir() if p.name.startswith(".")]

    def test_timeout_preserves_old(self, tmp_path, monkeypatch):
        mod = _load_script("vendor_cgmlst_schemes")
        out = tmp_path / "out"
        old = self._old_scheme(out)

        def _timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=3600)

        monkeypatch.setattr(mod.subprocess, "run", _timeout)
        with pytest.raises(RuntimeError, match="timed out"):
            mod._download_scheme("gmlst", "senterica_2", old)
        assert (old / "old.tfa").is_file()
        assert json.loads((old / ".meta.json").read_text()) == {"old": True}
        assert not [p for p in out.iterdir() if p.name.startswith(".")]


class TestPreflightScript:
    def _home(self, tmp_path: Path) -> Path:
        home = tmp_path / "home"
        cfg = home / "workflows" / "bacmap" / "config"
        cfg.mkdir(parents=True)
        (cfg / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
        (cfg / "config.local.yaml").write_text("{}\n", encoding="utf-8")
        (cfg / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tassembly\nDEFAULT\tSAL\t\t\t/a/DEFAULT.fna\n",
            encoding="utf-8",
        )
        return home

    def _run(self, snakemake: SimpleNamespace) -> None:
        runpy.run_path(
            str(_SCRIPTS / "preflight_databases.py"),
            init_globals={"snakemake": snakemake},
        )

    def test_custom_samples_file_config_env_and_atomic_output(
        self, tmp_path, monkeypatch
    ):
        home = self._home(tmp_path)
        workdir = tmp_path / "work"
        workdir.mkdir()
        custom = tmp_path / "custom_samples.tsv"
        custom.write_text(
            "sample\tspecies\tR1\tR2\tassembly\nC1\tSAL\t\t\t/a/C1.fna\n",
            encoding="utf-8",
        )
        refs = tmp_path / "refs"
        (refs / "bakta" / "db-light").mkdir(parents=True)
        (refs / "bakta" / "db-light" / "bakta.db").write_text("x", encoding="utf-8")
        monkeypatch.setenv("BACMAP_REFS_DIR", str(refs))
        captured: dict[str, Any] = {}

        def _fake_preflight(home_arg, samples, *, annotation=True, selection=None, config=None, env=None):
            captured["home"] = Path(home_arg)
            captured["samples"] = samples
            captured["config"] = config
            captured["env"] = env
            captured["staged_text"] = (
                Path(home_arg) / "workflows" / "bacmap" / "config" / "samples.tsv"
            ).read_text(encoding="utf-8")
            return SimpleNamespace(ok=True, as_dict=lambda: {"ok": True})

        from bacmap.core.pipeline import resources as core_resources

        monkeypatch.setattr(core_resources, "preflight_resources", _fake_preflight)
        out = workdir / ".database_preflight.json"
        snakemake = SimpleNamespace(
            config={"project_root": str(home), "samples_file": str(custom)},
            params=SimpleNamespace(
                home=str(home),
                workdir=str(workdir),
                samples="C1",
                samples_file=str(custom),
            ),
            output=[str(out)],
        )
        self._run(snakemake)
        assert captured["samples"] == ["C1"]
        assert "C1" in captured["staged_text"]
        assert captured["config"]["project_root"] == str(home)
        assert captured["env"]["BACMAP_REFS_DIR"] == str(refs)
        assert captured["env"]["BACMAP_BAKTA_DB"] == str(refs / "bakta" / "db-light")
        assert captured["env"]["BACMAP_EGGNOG_DATA_DIR"] == str(refs / "eggnog")
        assert json.loads(out.read_text(encoding="utf-8")) == {"ok": True}
        assert not list(workdir.glob(".preflight-home-*"))
        assert not list(workdir.glob("*.tmp-*"))

    def test_failure_removes_stale_marker_and_writes_sidecar(
        self, tmp_path, monkeypatch
    ):
        home = self._home(tmp_path)
        workdir = tmp_path / "work"
        workdir.mkdir()
        out = workdir / ".database_preflight.json"
        out.write_text('{"ok": true}', encoding="utf-8")
        failure = SimpleNamespace(
            ok=False,
            as_dict=lambda: {"ok": False, "missing": ["bakta_db"]},
            failure_message=lambda: "missing bakta_db",
            checked=(),
            skipped=(),
            decisions=(),
        )
        from bacmap.core.pipeline import resources as core_resources

        monkeypatch.setattr(
            core_resources, "preflight_resources", lambda *a, **k: failure
        )
        snakemake = SimpleNamespace(
            config={"project_root": str(home)},
            params=SimpleNamespace(
                home=str(home), workdir=str(workdir), samples="SAL", samples_file=""
            ),
            output=[str(out)],
        )
        with pytest.raises(SystemExit):
            self._run(snakemake)
        assert not out.exists()
        sidecar = workdir / ".database_preflight.failed.json"
        assert sidecar.is_file()
        assert json.loads(sidecar.read_text(encoding="utf-8"))["ok"] is False

    def test_unk_species_in_samples_file_rejected(self, tmp_path, monkeypatch):
        home = self._home(tmp_path)
        cfg = home / "workflows" / "bacmap" / "config" / "samples.tsv"
        cfg.write_text(
            "sample\tspecies\tR1\tR2\tassembly\nU1\tUNK\t\t\t/a/U1.fna\n",
            encoding="utf-8",
        )
        workdir = tmp_path / "work"
        workdir.mkdir()
        called = []

        from bacmap.core.pipeline import resources as core_resources

        monkeypatch.setattr(
            core_resources,
            "preflight_resources",
            lambda *a, **k: called.append(True),
        )
        snakemake = SimpleNamespace(
            config={"project_root": str(home)},
            params=SimpleNamespace(
                home=str(home),
                workdir=str(workdir),
                samples="U1",
                samples_file=str(cfg),
            ),
            output=[str(workdir / ".database_preflight.json")],
        )
        with pytest.raises(SystemExit):
            self._run(snakemake)
        assert called == []

    def test_preflight_rule_declares_config_and_selection_inputs(self):
        text = (_RULES / "preflight.smk").read_text(encoding="utf-8")
        assert "input:" in text and "_preflight_inputs" in text
        assert "_CONFIG_TEMPLATE" in text and "_CONFIG_LOCAL" in text
        assert "_SAMPLES_FILE" in text and "TOOL_SELECTION_PATH" in text


class TestConfigValidationAndQuoting:
    def test_validator_rejects_bad_types_enums_and_thresholds(self):
        validate_workflow_config(
            {
                "threads": 4,
                "iqtree_seed": 42,
                "tools": {
                    "flye": {"ont_mode": "hq"},
                    "shovill": {"ram": 8},
                    "blastn": {"evalue": "1e-50"},
                },
                "cgmlst": {
                    "run_cgmlst_cohort": False,
                    "thresholds": {"SAL": {"outbreak_allele_dist": 10}},
                },
            }
        )
        with pytest.raises(ConfigError):
            validate_workflow_config({"threads": "abc"})
        with pytest.raises(ConfigError):
            validate_workflow_config({"tools": {"fastp": {"qualified_quality_phred": "20; rm"}}})
        with pytest.raises(ConfigError):
            validate_workflow_config({"tools": {"flye": {"ont_mode": "hq; rm"}}})
        with pytest.raises(ConfigError):
            validate_workflow_config({"tools": {"shovill": {"ram": 0}}})
        with pytest.raises(ConfigError):
            validate_workflow_config({"resources": {"eggnog_mb": "16384"}})
        with pytest.raises(ConfigError):
            validate_workflow_config({"cgmlst": {"thresholds": {"SAL": {"outbreak_allele_dist": "10; rm"}}}})

    def test_species_mode_accepts_only_canonical_modes(self):
        for mode in ("marker", "ani", "mash", "sourmash", "gtdbtk", "all"):
            validate_workflow_config({"species_mode": mode, "species_mode_max": mode})
        for mode in ("simple", "panel", "skani_gtdb", "mash_refseq", "standard"):
            with pytest.raises(ConfigError):
                validate_workflow_config({"species_mode": mode})
            with pytest.raises(ConfigError):
                validate_workflow_config({"species_mode_max": mode})

    def test_tax_scope_is_shell_quoted_and_invalid_enum_rejected(
        self, tmp_path, monkeypatch
    ):
        home = _deploy_home(tmp_path, monkeypatch)
        _write_samples(home, [_fasta_row(home, "A1", "Salmonella")])
        local = home / "workflows" / "bacmap" / "config" / "config.local.yaml"
        local.write_text(
            "tools:\n"
            "  annotation:\n"
            "    eggnog:\n"
            "      tax_scope: \"Bacteria; touch /tmp/pwn\"\n",
            encoding="utf-8",
        )
        proc = _dry(home, [_summary_target(home, "A1")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "--tax_scope 'Bacteria; touch /tmp/pwn'" in proc.stdout

        local.write_text(
            "tools:\n  flye:\n    ont_mode: \"hq; rm -rf /\"\n",
            encoding="utf-8",
        )
        proc2 = _dry(home, [_summary_target(home, "A1")])
        assert proc2.returncode != 0
        assert "invalid workflow config" in (proc2.stdout + proc2.stderr)


class TestSpeciesRoutingUnification:
    def test_declared_species_wins_over_gspec_runtime_verdict(self, tmp_path, monkeypatch):
        mod = _load_script("run_gspec_typing")
        species = tmp_path / "species_id.json"
        species.write_text(
            json.dumps({"species": "V_parahaemolyticus", "confidence": "high"}),
            encoding="utf-8",
        )
        selection = tmp_path / "tool_selection.yaml"
        selection.write_text(
            "schema: bacmap.tool_selection/1\n"
            "species:\n"
            "  SAL:\n"
            "    gspec:\n"
            "      mode: replace\n"
            "      databases: [sen_sero]\n"
            "  VPA:\n"
            "    gspec:\n"
            "      mode: replace\n"
            "      databases: [vpa_ok]\n",
            encoding="utf-8",
        )
        seen: list[str] = []
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")
        monkeypatch.setattr(mod, "_catalog", lambda datadir: {})

        def _screen_and_type(gspec, contigs, db, workdir, timeout, **kwargs):
            seen.append(db)
            return {"kind": "gene", "status": "ran", "schemes": {"serotype": "Typhimurium"}}

        monkeypatch.setattr(mod, "_screen_and_type", _screen_and_type)
        out = tmp_path / "typing.json"
        rc = mod.run(
            tmp_path / "c.fasta",
            out,
            tmp_path / "wd",
            databases=[],
            timeout=30,
            species_json=species,
            sample="S1",
            selection_path=selection,
            declared_species="SAL",
        )
        assert rc == 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert seen == ["sen_sero"]
        assert data["species"]["code"] == "SAL"
        assert data["species"]["source"] == "declared"
        assert data["species"]["verdict_code"] == "VPA"
