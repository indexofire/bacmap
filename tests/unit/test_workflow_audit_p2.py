"""Regression tests for workflow rules/scripts audit fixes (batch P1/P2)."""

from __future__ import annotations

import importlib.util
import json
import runpy
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from bacmap.workflow import runner as wf_runner

_SCRIPTS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "bacmap"
    / "workflow"
    / "scripts"
)


def _load_script(name: str, module_name: str | None = None):
    spec = importlib.util.spec_from_file_location(
        module_name or f"_wf_audit_{name}", _SCRIPTS / f"{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _deploy_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "home") -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
    monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
    wf_runner.deploy()
    return home


def _write_samples(home: Path, rows: list[str]) -> None:
    path = home / "workflows" / "bacmap" / "config" / "samples.tsv"
    path.write_text(
        "sample\tspecies\tR1\tR2\tassembly\n" + "\n".join(rows) + "\n",
        encoding="utf-8",
    )


def _reads_row(home: Path, sid: str, species: str) -> str:
    d = home / "gs" / sid
    d.mkdir(parents=True, exist_ok=True)
    for suffix in ("R1", "R2"):
        (d / f"{sid}_{suffix}.fastq.gz").write_bytes(b"")
    return (
        f"{sid}\t{species}\tgs/{sid}/{sid}_R1.fastq.gz\t"
        f"gs/{sid}/{sid}_R2.fastq.gz\t"
    )


def _fasta_row(home: Path, sid: str, species: str) -> str:
    d = home / "gs" / sid
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.fasta").write_text(">c1\nACGTACGTACGT\n", encoding="utf-8")
    return f"{sid}\t{species}\t\t\tgs/{sid}/{sid}.fasta"


def _dry(home: Path, targets: list[str] | None = None, *, cores: int = 1):
    runner = wf_runner.WorkflowRunner(deployed_dir=home / "workflows" / "bacmap")
    return runner.dry_run(targets, cores=cores)


class TestKraken2DeclaredSpeciesMatching:
    _BRACKEN = (
        "name\tfraction_total_reads\tnew_est_reads\n"
        "Vibrio parahaemolyticus\t0.95\t950\n"
    )

    def test_codes_labels_display_names_match(self):
        mod = _load_script("kraken2_report")
        for declared in (
            "VPA",
            "V_parahaemolyticus",
            "Vibrio parahaemolyticus",
            "副溶血性弧菌",
        ):
            payload = mod.build_result("", self._BRACKEN, declared)
            assert payload["result"]["declared_abundance_pct"] == 95.0
            assert payload["result"]["confidence"] == "high"
            assert payload["result"]["species"] == "Vibrio parahaemolyticus"
            assert "off_target_species" not in payload["result"]["flags"]

    def test_underscore_label_matches_bracken_space_name(self):
        mod = _load_script("kraken2_report")
        bracken = (
            "name\tfraction_total_reads\tnew_est_reads\n"
            "Listeria monocytogenes\t0.92\t920\n"
        )
        payload = mod.build_result("", bracken, "LMO")
        assert payload["result"]["confidence"] == "high"
        assert payload["result"]["declared_abundance_pct"] == 92.0

    def test_wrong_species_is_off_target(self):
        mod = _load_script("kraken2_report")
        payload = mod.build_result("", self._BRACKEN, "Salmonella")
        assert payload["result"]["species"] == "Off-target"
        assert payload["result"]["confidence"] == "low"
        assert "off_target_species" in payload["result"]["flags"]


class TestToolSelectionPathSharedResolution:
    def test_relative_legacy_key_resolves_against_project_root(self, tmp_path, monkeypatch):
        from bacmap.workflow.selection_path import resolve_tool_selection_path

        monkeypatch.delenv("BACMAP_TOOL_SELECTION", raising=False)
        monkeypatch.delenv("BACMAP_DB_SELECTION", raising=False)
        home = tmp_path / "home"
        path = resolve_tool_selection_path(
            {"db_selection": "config/legacy.yaml"}, home
        )
        assert path == home / "config" / "legacy.yaml"

    def test_precedence_env_and_defaults(self, tmp_path, monkeypatch):
        from bacmap.workflow.selection_path import resolve_tool_selection_path

        home = tmp_path / "home"
        (home / "config").mkdir(parents=True)
        monkeypatch.delenv("BACMAP_TOOL_SELECTION", raising=False)
        monkeypatch.delenv("BACMAP_DB_SELECTION", raising=False)
        assert resolve_tool_selection_path({}, home) == home / "config" / "tool_selection.yaml"
        legacy = home / "config" / "db_selection.yaml"
        legacy.write_text("schema: bacmap.db_selection/1\n", encoding="utf-8")
        assert resolve_tool_selection_path({}, home) == legacy
        env_path = tmp_path / "env_sel.yaml"
        assert resolve_tool_selection_path(
            {}, home, env={"BACMAP_DB_SELECTION": str(env_path)}
        ) == env_path
        assert resolve_tool_selection_path(
            {"tool_selection": str(tmp_path / "cfg.yaml"), "db_selection": "ignored"},
            home,
            env={"BACMAP_TOOL_SELECTION": str(env_path)},
        ) == tmp_path / "cfg.yaml"

    def test_preflight_script_uses_shared_relative_legacy_selector(
        self, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        cfg_dir = home / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "legacy.yaml").write_text(
            "schema: bacmap.tool_selection/1\n"
            "species:\n"
            "  VPA:\n"
            "    gspec:\n"
            "      mode: replace\n"
            "      databases: [vpa_ok]\n",
            encoding="utf-8",
        )
        captured: dict[str, Any] = {}

        from bacmap.core.pipeline import resources as resources_mod

        def _fake_preflight(
            home_arg, samples, *, annotation=True, selection=None, config=None, env=None
        ):
            captured["home"] = home_arg
            captured["selection"] = selection
            captured["samples"] = samples
            return SimpleNamespace(ok=True, as_dict=lambda: {"ok": True})

        monkeypatch.setattr(resources_mod, "preflight_resources", _fake_preflight)
        out = tmp_path / "preflight.json"
        fake_snakemake = SimpleNamespace(
            config={"tool_selection": "", "db_selection": "config/legacy.yaml"},
            params=SimpleNamespace(
                home=str(home), workdir=str(tmp_path / "wd"), samples="S1"
            ),
            output=[str(out)],
        )
        script = _SCRIPTS / "preflight_databases.py"
        runpy.run_path(str(script), init_globals={"snakemake": fake_snakemake})
        selection = captured["selection"]
        assert captured["samples"] == ["S1"]
        assert selection.species["VPA"].gspec.databases == ["vpa_ok"]
        assert json.loads(out.read_text(encoding="utf-8"))["ok"] is True


class TestGspecAndDecTypingTimeouts:
    def test_gspec_screen_timeout_recorded(self, tmp_path, monkeypatch):
        mod = _load_script("run_gspec_typing")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")

        def _timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, timeout=5)

        monkeypatch.setattr(mod.subprocess, "run", _timeout)
        out = tmp_path / "typing.json"
        assert mod.run(
            tmp_path / "c.fasta", out, tmp_path / "wd", databases=["lmo_sero"], timeout=5
        ) != 0
        data = json.loads(out.read_text(encoding="utf-8"))
        entry = data["databases"]["lmo_sero"]
        assert entry["status"] == "failed"
        assert entry["stage"] == "screen"
        assert "timeout" in entry["error"]

    def test_gspec_typing_timeout_unlinks_temp_tsv(self, tmp_path, monkeypatch):
        mod = _load_script("run_gspec_typing")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")
        temp_tsv = tmp_path / "derived.tsv"

        def _fake_screen(cmd, **kwargs):
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.write_text(
                json.dumps({"schema": "gspec.report/1", "tool": {"name": "gspec"}, "files": []}),
                encoding="utf-8",
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def _fake_derive(screen_json):
            temp_tsv.write_text("#FILE\tGENE\n", encoding="utf-8")
            return temp_tsv

        def _fake_run(cmd, **kwargs):
            if "screen" in cmd:
                return _fake_screen(cmd, **kwargs)
            raise subprocess.TimeoutExpired(cmd, timeout=7)

        monkeypatch.setattr(mod, "_derive_typing_tsv", _fake_derive)
        monkeypatch.setattr(mod.subprocess, "run", _fake_run)
        out = tmp_path / "typing.json"
        assert mod.run(
            tmp_path / "c.fasta", out, tmp_path / "wd", databases=["ecoh"], timeout=7
        ) != 0
        data = json.loads(out.read_text(encoding="utf-8"))
        entry = data["databases"]["ecoh"]
        assert entry["status"] == "failed"
        assert entry["stage"] == "typing"
        assert "timeout" in entry["error"]
        assert not temp_tsv.exists()

    def test_gspec_oserror_recorded(self, tmp_path, monkeypatch):
        mod = _load_script("run_gspec_typing")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")

        def _oserror(cmd, **kwargs):
            raise FileNotFoundError("gspec disappeared")

        monkeypatch.setattr(mod.subprocess, "run", _oserror)
        out = tmp_path / "typing.json"
        mod.run(tmp_path / "c.fasta", out, tmp_path / "wd", databases=["ecoh"], timeout=5)
        entry = json.loads(out.read_text(encoding="utf-8"))["databases"]["ecoh"]
        assert entry["status"] == "failed"
        assert entry["stage"] == "screen"
        assert "FileNotFoundError" in entry["error"]

    def test_dec_screen_and_typing_timeouts_recorded(self, tmp_path, monkeypatch):
        mod = _load_script("run_dec_typing")
        monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/gspec")

        def _screen_timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, timeout=4)

        monkeypatch.setattr(mod.subprocess, "run", _screen_timeout)
        out = tmp_path / "pathotype.json"
        assert mod.run(
            tmp_path / "c.fasta", out, tmp_path / "wd", db="eco_dec", timeout=4
        ) != 0
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["status"] == "failed"
        assert data["stage"] == "screen"
        assert "timeout" in data["error"]

        def _typing_timeout(cmd, **kwargs):
            if "screen" in cmd:
                screen = Path(cmd[cmd.index("-o") + 1])
                screen.write_text("#FILE\tGENE\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise subprocess.TimeoutExpired(cmd, timeout=4)

        monkeypatch.setattr(mod.subprocess, "run", _typing_timeout)
        out2 = tmp_path / "pathotype2.json"
        assert mod.run(
            tmp_path / "c.fasta", out2, tmp_path / "wd", db="eco_dec", timeout=4
        ) != 0
        data2 = json.loads(out2.read_text(encoding="utf-8"))
        assert data2["status"] == "failed"
        assert data2["stage"] == "typing"
        assert "timeout" in data2["error"]


def _fake_gmlst(tmp_path: Path, *, body: str) -> Path:
    script = tmp_path / "fake_gmlst.py"
    script.write_text(
        "#!/usr/bin/env python3\n" + textwrap.dedent(body),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class TestGmlstTypingAdapter:
    def test_mlst_failure_records_error_and_exits_nonzero(self, tmp_path, monkeypatch):
        mod = _load_script("run_gmlst_typing")
        fake = _fake_gmlst(
            tmp_path,
            body="""
import sys
print("database cache missing", file=sys.stderr)
sys.exit(3)
""",
        )
        monkeypatch.setenv("GMLST_BIN", str(fake))
        out = tmp_path / "mlst.json"
        rc = mod.run_mlst(
            ["contigs.fasta"], out, sample_id="S1", scheme="senterica_1"
        )
        assert rc != 0
        row = json.loads(out.read_text(encoding="utf-8"))["data"][0]
        assert row["status"] == "FAILED"
        assert row["stage"] == "typing"
        assert "database cache missing" in row["error"]
        assert row["returncode"] == 3

    def test_no_scheme_and_disabled_tgmlst_write_no_scheme_stub(self, tmp_path):
        mod = _load_script("run_gmlst_typing")
        out = tmp_path / "mlst.json"
        assert mod.run_mlst([], out, sample_id="S1", scheme="") == 0
        row = json.loads(out.read_text(encoding="utf-8"))["data"][0]
        assert row["status"] == "NO_SCHEME"
        out2 = tmp_path / "tgmlst.json"
        assert mod.run_tgmlst(
            [], out2, sample_id="S1", enabled=False, threads=2
        ) == 0
        row2 = json.loads(out2.read_text(encoding="utf-8"))["data"][0]
        assert row2["status"] == "NO_SCHEME"

    def test_cgmlst_batch_failure_records_error_for_each_sample(
        self, tmp_path, monkeypatch
    ):
        mod = _load_script("run_gmlst_typing")
        fake = _fake_gmlst(
            tmp_path,
            body="""
import sys
print("scheme download failed", file=sys.stderr)
sys.exit(2)
""",
        )
        monkeypatch.setenv("GMLST_BIN", str(fake))
        out = tmp_path / "batch" / "out.json"
        rc = mod.run_cgmlst_batch(
            ["a.fasta", "b.fasta"],
            out,
            scheme="senterica_2",
            samples=["S1", "S2"],
            threads=2,
            max_workers=2,
            candidate_cap=100,
        )
        assert rc != 0
        rows = json.loads(out.read_text(encoding="utf-8"))["data"]
        assert [r["sample_id"] for r in rows] == ["S1", "S2"]
        assert all(r["status"] == "FAILED" for r in rows)
        assert all(r["stage"] == "typing" for r in rows)
        assert all("scheme download failed" in r["error"] for r in rows)
        assert all(r["returncode"] == 2 for r in rows)

    def test_cgmlst_batch_uses_unique_tmpdir_and_cleans_up(self, tmp_path, monkeypatch):
        mod = _load_script("run_gmlst_typing")
        log = tmp_path / "tmpdirs.log"
        fake = _fake_gmlst(
            tmp_path,
            body="""
import json, os, pathlib, sys, time
tmp = os.environ["GMLST_TMPDIR"]
with open(os.environ["FAKE_GMLST_LOG"], "a", encoding="utf-8") as fh:
    fh.write(tmp + "\\n")
time.sleep(0.15)
out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
out.write_text(json.dumps({"schema_version": "gmlst-typing-v1", "data": [{"sample_id": "S1", "scheme": "senterica_2", "st": 1, "allele_calls": {}}]}), encoding="utf-8")
""",
        )
        monkeypatch.setenv("GMLST_BIN", str(fake))
        monkeypatch.setenv("FAKE_GMLST_LOG", str(log))
        outputs = [tmp_path / "batch" / f"out{i}.json" for i in range(2)]

        def _one(out: Path) -> int:
            return mod.run_cgmlst_batch(
                ["a.fasta"],
                out,
                scheme="senterica_2",
                samples=["S1"],
                threads=1,
                max_workers=1,
                candidate_cap=100,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_one, outputs))
        assert results == [0, 0]
        tmpdirs = log.read_text(encoding="utf-8").splitlines()
        assert len(tmpdirs) == 2
        assert len(set(tmpdirs)) == 2
        assert all(not Path(path).exists() for path in tmpdirs)


class TestSnpAndCgmlstMatrixSummaryFixes:
    def test_snp_matrix_filters_mixed_alt_indel(self, tmp_path):
        mod = _load_script("generate_snp_matrix")
        vcf = tmp_path / "in.vcf"
        vcf.write_text(
            "\n".join(
                [
                    "##fileformat=VCFv4.2",
                    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\tS2",
                    "chr\t1\t.\tA\tA,AT\t50\t.\t.\tGT\t2\t1",
                    "chr\t2\t.\tA\tT\t50\t.\t.\tGT\t1\t0",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        samples, variants = mod.read_vcf(str(vcf), 30.0)
        assert samples == ["S1", "S2"]
        assert len(variants) == 1
        _, matrix = mod.build_snp_matrix(samples, variants)
        assert [len(seq) for seq in matrix] == [1, 1]
        assert matrix == [["T"], ["A"]]

    def test_cgmlst_profiles_exclude_failed_stubs_first_and_last(self, tmp_path):
        from bacmap.workflow.cgmlst_profiles import build_cgmlst_profiles

        no_scheme = tmp_path / "f1.json"
        no_scheme.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": "F1",
                            "scheme": "-",
                            "st": None,
                            "status": "NO_SCHEME",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        valid = tmp_path / "s1.json"
        valid.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": "S1",
                            "scheme": "senterica_2",
                            "st": None,
                            "allele_calls": {
                                "L1": {"allele_id": 1, "call_type": "exact"},
                                "L2": {"allele_id": 2, "call_type": "exact"},
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        failed = tmp_path / "f2.json"
        failed.write_text(
            json.dumps(
                {
                    "schema_version": "gmlst-typing-v1",
                    "data": [
                        {
                            "sample_id": "F2",
                            "scheme": "senterica_2",
                            "st": None,
                            "status": "FAILED",
                            "stage": "typing",
                            "error": "gmlst crashed",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        corrupt = tmp_path / "bad.json"
        corrupt.write_text("not json", encoding="utf-8")

        tsv, meta = build_cgmlst_profiles(
            [
                ("F1", no_scheme),
                ("S1", valid),
                ("F2", failed),
                ("BAD", corrupt),
            ],
            allow_degraded=True,
        )
        lines = tsv.strip().splitlines()
        assert lines[0] == "File\tScheme\tST\tL1\tL2"
        assert len(lines) == 2
        assert lines[1].startswith("S1\tsenterica_2\tN/A")
        assert [item["sample_id"] for item in meta["failed_samples"]] == [
            "F1",
            "F2",
            "BAD",
        ]
        by_id = {item["sample_id"]: item for item in meta["failed_samples"]}
        assert by_id["F1"]["status"] == "NO_SCHEME"
        assert by_id["F2"]["error"] == "gmlst crashed"
        assert "invalid or empty" in by_id["BAD"]["error"]
        assert meta["n_failed_samples"] == 3

        with pytest.raises(ValueError, match=r"no valid cgMLST profiles"):
            build_cgmlst_profiles([("F1", no_scheme)])

    def test_cgmlst_summary_reports_failed_samples_and_cpe_thresholds(
        self, tmp_path, monkeypatch
    ):
        mod = _load_script("generate_cgmlst_summary")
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
        meta = tmp_path / "profiles.meta.json"
        meta.write_text(
            json.dumps(
                {
                    "failed_samples": [
                        {"sample_id": "F1", "status": "FAILED", "error": "boom"}
                    ]
                }
            ),
            encoding="utf-8",
        )
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "cgmlst:\n  thresholds:\n    CPE:\n      outbreak_allele_dist: 5\n",
            encoding="utf-8",
        )
        out = tmp_path / "cgmlst_summary.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "generate_cgmlst_summary.py",
                str(tree),
                str(matrix),
                str(profiles),
                str(out),
                "--group",
                "cpe",
                "--config-file",
                str(cfg),
                "--profiles-meta",
                str(meta),
            ],
        )
        assert mod.main() == 0
        summary = json.loads(out.read_text(encoding="utf-8"))
        assert summary["thresholds_applied"] == {"outbreak_allele_dist": 5}
        assert summary["n_failed_samples"] == 1
        assert summary["failed_samples"][0]["sample_id"] == "F1"

    def test_cgmlst_summary_invalid_config_warns(self, tmp_path, monkeypatch, capsys):
        mod = _load_script("generate_cgmlst_summary")
        tree = tmp_path / "core.treefile"
        tree.write_text("(A:1,B:1);", encoding="utf-8")
        matrix = tmp_path / "distance_matrix.json"
        matrix.write_text(
            json.dumps({"labels": ["A", "B"], "matrix": [[0, 1], [1, 0]]}),
            encoding="utf-8",
        )
        profiles = tmp_path / "profiles.tsv"
        profiles.write_text(
            "File\tScheme\tST\tL1\nA\ts1\t-\t1\nB\ts1\t-\t2\n", encoding="utf-8"
        )
        cfg = tmp_path / "bad.yaml"
        cfg.write_text("cgmlst: [unclosed\n", encoding="utf-8")
        out = tmp_path / "summary.json"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "generate_cgmlst_summary.py",
                str(tree),
                str(matrix),
                str(profiles),
                str(out),
                "--group",
                "salmonella",
                "--config-file",
                str(cfg),
            ],
        )
        assert mod.main() == 0
        assert "WARNING" in capsys.readouterr().err
        summary = json.loads(out.read_text(encoding="utf-8"))
        assert summary["thresholds_applied"] == {}


class TestJointVariantCallingListArgs:
    def test_uses_list_arguments_and_cleans_intermediates(self, tmp_path, monkeypatch):
        from bacmap.workflow import snp_pipeline

        calls: list[tuple[list[str], dict[str, Any]]] = []

        def _fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(snp_pipeline.subprocess, "run", _fake_run)
        monkeypatch.setattr(
            snp_pipeline.shutil, "which", lambda name, path=None: "/bin/bcftools"
        )
        ref = tmp_path / "ref dir" / "ref.fa"
        bams = [tmp_path / "bam dir" / "S1 bam.bam", tmp_path / "bam dir" / "S2 bam.bam"]
        out_dir = tmp_path / "out dir"
        vcfgz = out_dir / "joint.vcf.gz"
        snp_pipeline.run_joint_variant_calling(
            ref=str(ref),
            samples=["S1", "S2"],
            bams=[str(bam) for bam in bams],
            out_dir=out_dir,
            vcfgz=vcfgz,
            pixi_bin="/pixi bin",
        )
        assert len(calls) == 5
        for cmd, kwargs in calls:
            assert isinstance(cmd, list)
            assert kwargs.get("shell") in (None, False)
            assert cmd[0] == "/bin/bcftools"
        assert str(ref) in calls[0][0]
        assert [str(bam) for bam in bams] == calls[0][0][-2:]
        rename = out_dir / "joint.vcf.gz.rename.tsv"
        assert rename.is_file()
        assert rename.read_text(encoding="utf-8").splitlines() == [
            f"{bams[0]}\tS1",
            f"{bams[1]}\tS2",
        ]
        assert str(vcfgz) in calls[-1][0]
        assert list(out_dir.glob("joint.*.bcf")) == []
        assert not (out_dir / "joint.mpileup.bcf").exists()

    def test_empty_group_rejected(self, tmp_path):
        from bacmap.workflow.snp_pipeline import run_joint_variant_calling

        with pytest.raises(ValueError, match="at least one reads sample"):
            run_joint_variant_calling(
                ref="ref.fa",
                samples=[],
                bams=[],
                out_dir=tmp_path,
                vcfgz=tmp_path / "joint.vcf.gz",
                pixi_bin="/bin",
            )


class TestWorkflowDryRunFixes:
    def test_phylo_tree_uses_thread_budget_and_iqtree_memory(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        cfg = home / "workflows" / "bacmap" / "config" / "config.yaml"
        cfg.write_text(
            cfg.read_text(encoding="utf-8").replace("threads: 12", "threads: 3"),
            encoding="utf-8",
        )
        _write_samples(
            home,
            [_reads_row(home, "S1", "Salmonella"), _reads_row(home, "S2", "Salmonella")],
        )
        target = str(home / "results" / "snp" / "salmonella" / "snp_summary.json")
        proc = _dry(home, [target], cores=8)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "-nt AUTO" not in proc.stdout
        assert "-nt 3" in proc.stdout
        assert "mem_mb=4096" in proc.stdout

    def test_cgmlst_cohort_target_exists_with_default_config(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch)
        cfg = home / "workflows" / "bacmap" / "config" / "config.yaml"
        assert "run_cgmlst_cohort: false" in cfg.read_text(encoding="utf-8")
        _write_samples(
            home,
            [
                _fasta_row(home, "A1", "Salmonella"),
                _fasta_row(home, "A2", "Salmonella"),
            ],
        )
        target = str(home / "results" / "cgmlst" / "salmonella" / "cgmlst_summary.json")
        proc = _dry(home, [target])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "cgmlst_summary" in proc.stdout
        assert "cgmlst_cohort_profiles" in proc.stdout

    def test_cpe_snp_group_not_activated_and_fasta_group_rejected(
        self, tmp_path, monkeypatch
    ):
        home = _deploy_home(tmp_path, monkeypatch)
        _write_samples(
            home,
            [_reads_row(home, "C1", "CPE"), _reads_row(home, "C2", "CPE")],
        )
        proc = _dry(home)
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert "snp_calling" not in proc.stdout
        assert "joint_variant_calling" not in proc.stdout

        home2 = _deploy_home(tmp_path, monkeypatch, name="home fasta")
        _write_samples(
            home2,
            [_fasta_row(home2, "F1", "Salmonella"), _fasta_row(home2, "F2", "Salmonella")],
        )
        target = str(home2 / "results" / "snp" / "salmonella" / "snp_summary.json")
        proc2 = _dry(home2, [target])
        assert proc2.returncode != 0
        combined = proc2.stdout + proc2.stderr
        assert "no active reads samples" in combined
        assert "bcftools mpileup" not in proc2.stdout

    def test_shell_quotes_space_paths_dry_run(self, tmp_path, monkeypatch):
        home = _deploy_home(tmp_path, monkeypatch, name="bacmap home with space")
        monkeypatch.setenv("BACMAP_ANNOTATION_ENABLED", "0")
        db_path = tmp_path / "amr db with space" / "amrfinder"
        monkeypatch.setenv("BACMAP_AMRFINDER_DB", str(db_path))
        _write_samples(home, [_fasta_row(home, "S1", "Salmonella")])
        target = str(home / "results" / "S1" / "report" / "S1_summary.json")
        proc = _dry(home, [target])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        assert f"-d '{db_path}'" in proc.stdout
        assert f"'{home}/results/S1/assembly/S1.fasta'" in proc.stdout
