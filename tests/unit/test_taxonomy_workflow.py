"""Snakemake 支持：物种鉴定多模式 + CheckM2/GTDB-Tk 组装验证。"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from bacmap.core.analysis.species_modes import (
    SPECIES_MODES,
    ladder_involves_gtdbtk,
    mode_involves_gtdbtk,
)
from bacmap.core.analysis.taxonomy_env import taxonomy_env, taxonomy_env_bin
from bacmap.core.pipeline.resources import preflight_resources
from bacmap.tasks.params import AnalyzeParams, engine_params
from bacmap.workflow.config_validation import ConfigError, validate_workflow_config

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "src" / "bacmap" / "workflow" / "scripts" / "run_taxonomy_validation.py"
_GFILE = _ROOT / "src" / "bacmap" / "workflow" / "scripts" / "gside_species.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTaskParams:
    def test_species_modes_and_taxonomy_validation_are_typed(self):
        for mode in SPECIES_MODES:
            task = AnalyzeParams(
                samples=["S1"],
                species_mode=mode,
                species_escalation=False,
                species_mode_max=mode,
                taxonomy_validation=True,
            )
            assert task.species_mode == mode
            assert task.taxonomy_validation is True
            assert engine_params(task)["species_mode"] == mode
            assert engine_params(task)["taxonomy_validation"] is True

        # 默认不改变既有计划参数字典（None 字段不注入引擎参数）。
        default = AnalyzeParams(samples=["S1"])
        assert "species_mode" not in engine_params(default)
        assert "taxonomy_validation" not in engine_params(default)
        with pytest.raises(ValueError):
            AnalyzeParams(samples=["S1"], species_mode="panel")  # type: ignore[arg-type]

    def test_workflow_config_validates_new_options(self):
        validate_workflow_config(
            {
                "species_mode": "sourmash",
                "species_mode_max": "all",
                "species_escalation": True,
                "species_threads": 2,
                "taxonomy_threads": 2,
                "taxonomy_validation": True,
                "resources": {"checkm2_mb": 8192, "gtdbtk_mb": 65536},
            }
        )
        with pytest.raises(ConfigError):
            validate_workflow_config({"taxonomy_validation": "true"})
        with pytest.raises(ConfigError):
            validate_workflow_config({"species_threads": 0})
        with pytest.raises(ConfigError):
            validate_workflow_config({"taxonomy_threads": 0})
        with pytest.raises(ConfigError):
            validate_workflow_config({"species_mode": "panel"})

    def test_ladder_gtdbtk_detection(self):
        assert not mode_involves_gtdbtk("marker")
        assert mode_involves_gtdbtk("gtdbtk")
        assert mode_involves_gtdbtk("all")
        assert mode_involves_gtdbtk("ani+gtdbtk")
        assert not ladder_involves_gtdbtk("marker", False, "all")
        assert ladder_involves_gtdbtk("marker", True, "all")
        assert not ladder_involves_gtdbtk("marker", True, "sourmash")
        assert ladder_involves_gtdbtk("sourmash", True, "all")


class TestGsideModes:
    def _command_for(self, monkeypatch, mode: str, *, threads: int = 4, metadata: str = ""):
        mod = _load(_GFILE, "_wf_gside_modes")
        seen: dict = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs.get("env")
            seen["timeout"] = kwargs.get("timeout")
            return SimpleNamespace(stdout=json.dumps({"verdict": {"species": "Salmonella"}}), returncode=0)

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        raw, err = mod._call_gside(
            "c.fasta", mode, threads=threads, timeout=120, ncbi_metadata=metadata
        )
        assert raw is not None and err is None
        return seen

    @pytest.mark.parametrize("mode", ["ani", "mash", "sourmash"])
    def test_ani_mash_sourmash_are_forwarded(self, monkeypatch, mode):
        seen = self._command_for(monkeypatch, mode)
        assert seen["cmd"] == ["gside", "scan", "c.fasta", "--mode", mode]
        assert seen["env"] is not None

    def test_threads_and_timeout_reach_gside(self, monkeypatch):
        seen = self._command_for(monkeypatch, "gtdbtk", threads=3, metadata="bac120.tsv.gz")
        cmd = seen["cmd"]
        assert cmd[:5] == ["gside", "scan", "c.fasta", "--mode", "gtdbtk"]
        assert cmd[cmd.index("--threads") + 1] == "3"
        assert cmd[cmd.index("--gtdbtk-ncbi-metadata") + 1] == "bac120.tsv.gz"
        assert seen["timeout"] == 120

    def test_main_forwards_threads_and_timeout_options(self, tmp_path, monkeypatch):
        mod = _load(_GFILE, "_wf_gside_modes_main")
        seen: dict = {}

        def fake(contigs, mode, db="", ncbi_metadata="", **kwargs):
            seen.update(mode=mode, db=db, ncbi=ncbi_metadata, **kwargs)
            return {"verdict": {"species": "Salmonella"}}, None

        monkeypatch.setattr(mod, "_call_gside", fake)
        out = tmp_path / "species_id.json"
        sys.argv = [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "ani",
            "--threads",
            "2",
            "--timeout",
            "45",
        ]
        assert mod.main() == 0
        assert seen == {
            "mode": "ani",
            "db": "",
            "ncbi": "",
            "threads": 2,
            "timeout": 45,
        }

    def test_gtdbtk_modes_require_metadata(self, monkeypatch):
        mod = _load(_GFILE, "_wf_gside_modes_guard")
        with pytest.raises(ValueError, match="gtdbtk-ncbi-metadata"):
            mod._call_gside("c.fasta", "all")


class TestTaxonomyEnv:
    def test_aliases_and_bin_are_injected(self, tmp_path, monkeypatch):
        tax_bin = tmp_path / "taxonomy-bin"
        tax_bin.mkdir()
        monkeypatch.setenv("BACMAP_TAXONOMY_BIN", str(tax_bin))
        monkeypatch.setenv("CHECKM2_DB", "/db/checkm2")
        monkeypatch.setenv("GTDBDB", "/db/gtdb")
        monkeypatch.delenv("CHECKM2DB", raising=False)
        monkeypatch.delenv("GTDBTK_DATA_PATH", raising=False)
        env = taxonomy_env()
        assert taxonomy_env_bin(env) == tax_bin
        assert env["CHECKM2DB"] == "/db/checkm2"
        assert env["GTDBTK_DATA_PATH"] == "/db/gtdb"
        assert env["GSIDE_PIXI_BIN"].split(os.pathsep)[0] == str(tax_bin)
        assert env["PATH"].split(os.pathsep)[0] == str(tax_bin)

    def test_existing_entries_are_reordered_to_taxonomy_first(self, tmp_path):
        tax_bin = tmp_path / "taxonomy-bin"
        tax_bin.mkdir()
        env = taxonomy_env(
            {
                "BACMAP_TAXONOMY_BIN": str(tax_bin),
                "PATH": f"/usr/bin:{tax_bin}:/bin",
                "GSIDE_PIXI_BIN": f"/other/gside-bin:{tax_bin}",
            }
        )
        assert env["PATH"].split(os.pathsep) == [str(tax_bin), "/usr/bin", "/bin"]
        assert env["GSIDE_PIXI_BIN"].split(os.pathsep) == [
            str(tax_bin),
            "/other/gside-bin",
        ]


class TestTaxonomyValidationScript:
    def _fake_gside(self, bin_dir: Path, record: Path) -> Path:
        bin_dir.mkdir(parents=True, exist_ok=True)
        gside = bin_dir / "gside"
        gside.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "out = Path(args[args.index('--output-dir') + 1])\n"
            "out.mkdir(parents=True, exist_ok=True)\n"
            "(out / 'validation.json').write_text(json.dumps({'schema': 'gside.validate/1', 'status': 'ok'}))\n"
            "Path(os.environ['FAKE_RECORD']).write_text(json.dumps({\n"
            "  'argv': args,\n"
            "  'checkm2': os.environ.get('CHECKM2DB'),\n"
            "  'gtdb': os.environ.get('GTDBTK_DATA_PATH'),\n"
            "  'gside_bin': os.environ.get('GSIDE_PIXI_BIN'),\n"
            "}))\n",
            encoding="utf-8",
        )
        gside.chmod(gside.stat().st_mode | stat.S_IXUSR)
        return gside

    def test_runs_gside_validate_with_aliases_and_threads(self, tmp_path, monkeypatch):
        mod = _load(_SCRIPT, "_wf_taxonomy_validate")
        tax_bin = tmp_path / "taxonomy-bin"
        self._fake_gside(tax_bin, tmp_path / "record.json")
        monkeypatch.setenv("BACMAP_TAXONOMY_BIN", str(tax_bin))
        monkeypatch.setenv("CHECKM2_DB", str(tmp_path / "checkm2"))
        monkeypatch.setenv("GTDBTK_DATA_PATH", str(tmp_path / "gtdb"))
        monkeypatch.delenv("CHECKM2DB", raising=False)
        monkeypatch.delenv("GTDBDB", raising=False)
        monkeypatch.setenv("FAKE_RECORD", str(tmp_path / "record.json"))
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGT\n")
        out = tmp_path / "taxonomy" / "validation.json"
        rc = mod.run(contigs, out, threads=3, timeout=77)
        assert rc == 0
        assert out.is_file()
        record = json.loads((tmp_path / "record.json").read_text())
        assert record["argv"][:2] == ["validate", str(contigs)]
        assert record["argv"][-2:] == ["--threads", "3"]
        assert record["checkm2"] == str(tmp_path / "checkm2")
        assert record["gtdb"] == str(tmp_path / "gtdb")
        assert str(tax_bin) in record["gside_bin"]

    def test_missing_database_env_fails_fast(self, tmp_path, monkeypatch):
        mod = _load(_SCRIPT, "_wf_taxonomy_validate_missing")
        monkeypatch.delenv("CHECKM2DB", raising=False)
        monkeypatch.delenv("CHECKM2_DB", raising=False)
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGT\n")
        assert mod.run(contigs, tmp_path / "out.json", threads=2, timeout=10) == 2

    def test_gside_nonzero_removes_partial_validation_json(
        self, tmp_path, monkeypatch, capsys
    ):
        mod = _load(_SCRIPT, "_wf_taxonomy_validate_fail")
        tax_bin = tmp_path / "taxonomy-bin"
        tax_bin.mkdir()
        gside = tax_bin / "gside"
        gside.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            "out = Path(sys.argv[sys.argv.index('--output-dir') + 1])\n"
            "out.mkdir(parents=True, exist_ok=True)\n"
            "(out / 'validation.json').write_text('{\"status\": \"partial\"}')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        gside.chmod(gside.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("BACMAP_TAXONOMY_BIN", str(tax_bin))
        monkeypatch.setenv("CHECKM2_DB", str(tmp_path / "checkm2"))
        monkeypatch.setenv("GTDBTK_DATA_PATH", str(tmp_path / "gtdb"))
        monkeypatch.delenv("CHECKM2DB", raising=False)
        monkeypatch.delenv("GTDBDB", raising=False)
        contigs = tmp_path / "S1.fasta"
        contigs.write_text(">c1\nACGT\n")
        out = tmp_path / "taxonomy" / "validation.json"
        assert mod.run(contigs, out, threads=2, timeout=10) == 1
        assert not out.exists()
        assert "gside exit 1" in capsys.readouterr().err


class TestPreflight:
    def _home(self, tmp_path: Path) -> Path:
        home = tmp_path / "home"
        cfg = home / "workflows" / "bacmap" / "config"
        cfg.mkdir(parents=True)
        (cfg / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform"
            "\tchecksum\tspecimen\n"
            "CPE1\tCPE\t\t\t\t/home/cpe.fna\tCPE1\tunknown\t\t\n",
            encoding="utf-8",
        )
        (cfg / "config.yaml").write_text("tools:\n  annotation:\n    enabled: false\n")
        return home

    def test_taxonomy_validation_missing_items_are_named(self, tmp_path):
        home = self._home(tmp_path)
        report = preflight_resources(
            home, ["CPE1"], annotation=False, config={},
            env={
                "GSPEC_DATADIR": str(tmp_path / "no-gspec"),
                "GMLST_CACHE_DIR": str(tmp_path / "no-gmlst"),
                "PATH": "",
                "CHECKM2_DB": "",
                "CHECKM2DB": "",
                "GTDBTK_DATA_PATH": "",
                "GTDBDB": "",
                "BACMAP_TAXONOMY_BIN": str(tmp_path / "missing-taxonomy-bin"),
            },
            taxonomy_validation=True,
            species_mode="marker",
            species_escalation=False,
            species_mode_max="all",
        )
        missing = {item.name for item in report.missing}
        assert {"checkm2_db", "gtdbtk_data", "taxonomy_tool:gside",
                "taxonomy_tool:checkm2", "taxonomy_tool:gtdbtk"} <= missing

    def test_taxonomy_validation_present_with_fake_tools_and_dbs(self, tmp_path):
        home = self._home(tmp_path)
        tax_bin = tmp_path / "tax-bin"
        tax_bin.mkdir()
        for name in ("gside", "checkm2", "gtdbtk"):
            p = tax_bin / name
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)
        c2 = tmp_path / "checkm2"
        c2.mkdir()
        gtdb = tmp_path / "gtdb"
        gtdb.mkdir()
        report = preflight_resources(
            home, ["CPE1"], annotation=False, config={},
            env={
                "GSPEC_DATADIR": str(tmp_path / "no-gspec"),
                "GMLST_CACHE_DIR": str(tmp_path / "no-gmlst"),
                "PATH": str(tax_bin),
                "CHECKM2_DB": str(c2),
                "GTDBTK_DATA_PATH": str(gtdb),
                "BACMAP_TAXONOMY_BIN": str(tax_bin),
            },
            taxonomy_validation=True,
            species_mode="marker",
            species_escalation=False,
            species_mode_max="all",
        )
        names = {item.name for item in report.checked}
        assert {"checkm2_db", "gtdbtk_data", "taxonomy_tool:gside",
                "taxonomy_tool:checkm2", "taxonomy_tool:gtdbtk"} <= names
        assert all(
            item.present
            for item in report.checked
            if item.name.startswith("taxonomy_") or item.name == "checkm2_db"
            or item.name == "gtdbtk_data"
        )

    def test_gtdbtk_species_mode_requires_gtdbtk(self, tmp_path):
        home = self._home(tmp_path)
        report = preflight_resources(
            home, ["CPE1"], annotation=False, config={},
            env={
                "GSPEC_DATADIR": str(tmp_path / "no-gspec"),
                "GMLST_CACHE_DIR": str(tmp_path / "no-gmlst"),
                "PATH": "",
                "GTDBTK_DATA_PATH": "",
                "GTDBDB": "",
                "BACMAP_TAXONOMY_BIN": str(tmp_path / "missing-taxonomy-bin"),
            },
            species_mode="gtdbtk",
            species_escalation=False,
        )
        missing = {item.name for item in report.missing}
        assert "gtdbtk_data" in missing
        assert "taxonomy_tool:gtdbtk" in missing
        assert "species_ncbi_metadata" in missing

    def test_gtdbtk_species_mode_checks_ncbi_metadata(self, tmp_path):
        home = self._home(tmp_path)
        tax_bin = tmp_path / "tax-bin"
        tax_bin.mkdir()
        for name in ("gside", "gtdbtk"):
            p = tax_bin / name
            p.write_text("#!/bin/sh\n")
            p.chmod(0o755)
        gtdb = tmp_path / "gtdb"
        gtdb.mkdir()
        env = {
            "GSPEC_DATADIR": str(tmp_path / "no-gspec"),
            "GMLST_CACHE_DIR": str(tmp_path / "no-gmlst"),
            "PATH": str(tax_bin),
            "GTDBTK_DATA_PATH": str(gtdb),
            "BACMAP_TAXONOMY_BIN": str(tax_bin),
        }
        # escalation from marker to all also reaches gtdbtk and needs metadata
        for kwargs in (
            {"species_mode": "gtdbtk", "species_escalation": False, "species_mode_max": "all"},
            {"species_mode": "marker", "species_escalation": True, "species_mode_max": "all"},
        ):
            report = preflight_resources(
                home, ["CPE1"], annotation=False, config={}, env=env, **kwargs
            )
            item = next(i for i in report.checked if i.name == "species_ncbi_metadata")
            assert not item.present
        metadata = home / "refs" / "gside" / "bac120_metadata.tsv.gz"
        metadata.parent.mkdir(parents=True)
        metadata.write_bytes(b"x")
        report = preflight_resources(
            home,
            ["CPE1"],
            annotation=False,
            config={},
            env=env,
            species_mode="gtdbtk",
            species_escalation=False,
        )
        item = next(i for i in report.checked if i.name == "species_ncbi_metadata")
        assert item.present and Path(item.path) == metadata


class TestWorkflowDag:
    def test_taxonomy_validate_and_species_mode_enter_dag(self, tmp_path, monkeypatch):
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        deployed = wf_runner.deploy()
        asm = home / "gs" / "ASM1"
        asm.mkdir(parents=True)
        (asm / "ASM1.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "ASM1\tSalmonella\t\t\t\tgs/ASM1/ASM1.fasta\n",
            encoding="utf-8",
        )
        cfg = deployed / "config" / "config.yaml"
        text = cfg.read_text(encoding="utf-8")
        text = text.replace('species_mode: "marker"', 'species_mode: "sourmash"')
        text = text.replace("taxonomy_validation: false", "taxonomy_validation: true")
        cfg.write_text(text, encoding="utf-8")
        r = wf_runner.WorkflowRunner(deployed_dir=deployed)
        proc = r.dry_run([str(home / "results" / "ASM1" / "report" / "ASM1_summary.json")])
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-1200:]
        out = proc.stdout + proc.stderr
        assert "taxonomy_validate" in out
        assert "run_taxonomy_validation.py" in out
        assert "--mode sourmash" in out
        assert "species_identify" in out

    def test_taxonomy_validate_absent_by_default_and_env_override_enters_dag(
        self, tmp_path, monkeypatch
    ):
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        monkeypatch.delenv("BACMAP_TAXONOMY_VALIDATION", raising=False)
        monkeypatch.delenv("BACMAP_SPECIES_ESCALATION", raising=False)
        deployed = wf_runner.deploy()
        asm = home / "gs" / "ASM2"
        asm.mkdir(parents=True)
        (asm / "ASM2.fasta").write_text(">c1\nACGTACGT\n", encoding="utf-8")
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "ASM2\tSalmonella\t\t\t\tgs/ASM2/ASM2.fasta\n",
            encoding="utf-8",
        )
        r = wf_runner.WorkflowRunner(deployed_dir=deployed)
        target = str(home / "results" / "ASM2" / "report" / "ASM2_summary.json")
        default = r.dry_run([target])
        out = default.stdout + default.stderr
        assert default.returncode == 0, out[-1200:]
        assert "rule taxonomy_validate" not in out
        assert "run_taxonomy_validation.py" not in out
        assert "--mode marker" in out

        # The engine passes explicit task booleans through environment variables
        # (Snakemake --config would turn booleans into non-empty strings).
        monkeypatch.setenv("BACMAP_TAXONOMY_VALIDATION", "1")
        requested = r.dry_run([target])
        out = requested.stdout + requested.stderr
        assert requested.returncode == 0, out[-1200:]
        assert "taxonomy_validate" in out
        assert "run_taxonomy_validation.py" in out


class TestEntryPoints:
    def test_cli_submit_forwards_species_and_validation_options(
        self, tmp_path, monkeypatch
    ):
        import bacmap.interfaces.cli.main as cli

        captured: dict = {}

        class _Engine:
            def submit(self, task_type, params, submitted_by):
                captured.update(type=task_type.value, params=params, by=submitted_by)
                return "t" * 32

        monkeypatch.setattr(cli, "_engine", lambda home: _Engine())
        cli.main(
            [
                "task",
                "submit",
                "--type",
                "analyze",
                "--home",
                str(tmp_path / "home"),
                "--samples",
                "S1",
                "--species-mode",
                "ani",
                "--species-escalation",
                "--species-mode-max",
                "gtdbtk",
                "--taxonomy-validation",
            ]
        )
        assert captured["params"] == {
            "samples": ["S1"],
            "species_mode": "ani",
            "species_escalation": True,
            "species_mode_max": "gtdbtk",
            "taxonomy_validation": True,
        }
        for argv in (
            ["--type", "curate", "--scope", "{}", "--species-mode", "ani"],
            ["--type", "analyze", "--samples", "S1", "--species-mode", "panel"],
        ):
            with pytest.raises(SystemExit):
                # invalid combinations fail before touching the engine
                cli.main(["task", "submit", "--home", str(tmp_path / "home"), *argv])

    def test_web_payload_accepts_options_only_for_analyze(self):
        from fastapi import HTTPException

        from bacmap.interfaces.web.payloads import submit_task_payload
        from bacmap.tasks.spec import TaskType

        tt, params = submit_task_payload(
            "analyze",
            "S1",
            species_mode="mash",
            species_escalation=True,
            species_mode_max="sourmash",
            taxonomy_validation=True,
        )
        assert tt is TaskType.ANALYZE
        assert params == {
            "samples": ["S1"],
            "species_mode": "mash",
            "species_escalation": True,
            "species_mode_max": "sourmash",
            "taxonomy_validation": True,
        }
        with pytest.raises(HTTPException) as exc:
            submit_task_payload("analyze", "S1", species_mode="legacy-panel")
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            submit_task_payload("curate", scope={}, taxonomy_validation=True)
        assert exc.value.status_code == 400

    def test_engine_forwards_task_options_to_snakemake(self, tmp_path, monkeypatch):
        import bacmap.tasks.engine.dbos_engine as eng
        from bacmap.workflow import runner as wf_runner

        home = tmp_path / "home"
        monkeypatch.setattr(wf_runner, "WORKFLOWS_DIR", home / "workflows")
        monkeypatch.setattr(wf_runner, "BACMAP_HOME", home)
        deployed = wf_runner.deploy()
        (deployed / "config" / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\n"
            "S1\tSAL\t\t\t\tgs/S1/S1.fasta\n",
            encoding="utf-8",
        )
        calls: list[dict] = []

        def fake_retry(
            runner,
            targets,
            cores,
            overrides,
            home_arg,
            task_id,
            params,
            env_overrides,
            *,
            link_alias=True,
        ):
            calls.append(
                {
                    "targets": list(targets),
                    "overrides": dict(overrides or {}),
                    "env": dict(env_overrides or {}),
                    "link_alias": link_alias,
                }
            )
            return SimpleNamespace(returncode=0, stderr="")

        monkeypatch.setattr(eng, "_run_targets_with_retry", fake_retry)
        result = eng._run_snakemake(
            {
                "home": str(home),
                "task_id": "tid-options",
                "samples": ["S1"],
                "species_mode": "ani",
                "species_escalation": True,
                "species_mode_max": "gtdbtk",
                "taxonomy_validation": True,
                "resource_profile": "low",
            }
        )
        assert result.returncode == 0
        assert len(calls) == 2
        for call in calls:
            assert call["overrides"]["species_mode"] == "ani"
            assert call["overrides"]["species_mode_max"] == "gtdbtk"
            assert call["env"]["BACMAP_SPECIES_ESCALATION"] == "1"
            assert call["env"]["BACMAP_TAXONOMY_VALIDATION"] == "1"
        request = json.loads(
            (home / "results" / "runs" / "tid-options" / ".bacmap_request.json").read_text()
        )
        assert request["species_mode"] == "ani"
        assert request["species_escalation"] is True
        assert request["species_mode_max"] == "gtdbtk"
        assert request["taxonomy_validation"] is True

    def test_task_drawer_exposes_species_and_validation_controls(self):
        drawer = (
            _ROOT
            / "frontend"
            / "src"
            / "components"
            / "TaskDrawer.vue"
        ).read_text(encoding="utf-8")
        api = (_ROOT / "frontend" / "src" / "api.ts").read_text(encoding="utf-8")
        for token in (
            "speciesMode",
            "speciesEscalation",
            "speciesModeMax",
            "taxonomyValidation",
            "task-species-mode",
            "task-taxonomy-validation",
            "payload.species_mode",
            "payload.taxonomy_validation",
        ):
            assert token in drawer, token
        for token in (
            "species_mode?: string",
            "species_escalation?: boolean",
            "species_mode_max?: string",
            "taxonomy_validation?: boolean",
        ):
            assert token in api, token
