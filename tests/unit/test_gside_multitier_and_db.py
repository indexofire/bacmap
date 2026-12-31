"""Tests for multi-tier gside combinations, explicit species_db selection,
multi-tier evidence surfacing, and cross-species hard-conflict downstream gates.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bacmap.core.analysis.snv_gate import SnvGateConfig, evaluate_snv_gate
from bacmap.core.analysis.species_modes import (
    dbs_for_species_mode,
    extract_species_diagnostics,
    is_species_hard_conflict,
    ladder_involves_gtdbtk,
    normalize_species_mode,
    parse_species_dbs,
    parse_species_mode,
    species_ladder,
)
from bacmap.core.pipeline.definitions import BUILTIN_PIPELINES, validate_pipeline
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.interfaces.views import sample_digest
from bacmap.interfaces.web.payloads import submit_task_payload
from bacmap.store.baseline import build_candidate, strain_checks
from bacmap.tasks.events import EventLog, EventType
from bacmap.tasks.params import AnalyzeParams, engine_params
from bacmap.workflow.config_validation import ConfigError, validate_workflow_config
from bacmap.workflow.snv_surveillance import ingest_sample_snv

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "src" / "bacmap" / "workflow" / "scripts"


def _load_gside_script():
    spec = importlib.util.spec_from_file_location(
        "_wf_gside_species_mt", _SCRIPTS / "gside_species.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _hard_conflict_species_payload() -> dict:
    return {
        "species": "Escherichia_coli",
        "confidence": "high",
        "method": "ani",
        "gside_mode": "marker+ani",
        "species_dbs": ["marker:cpin", "ani:default"],
        "escalated": False,
        "attempts": [{"mode": "marker+ani", "species": "Escherichia_coli", "confidence": "high", "error": None}],
        "gside_raw": {
            "version": "0.2.7",
            "mode": "marker+ani",
            "verdict": {
                "species": "Escherichia_coli",
                "confidence": "high",
                "basis": ["ani"],
                "supporting": ["ani"],
                "agreement": "1/2",
                "scope": "species",
                "alternatives": [],
                "ambiguity_reason": None,
            },
            "methods": {
                "marker": {
                    "method": "marker",
                    "species": "Salmonella_enterica",
                    "confidence": "high",
                    "database": "cpin",
                    "detected_markers": ["invA", "ttrC"],
                },
                "ani": {
                    "method": "ani",
                    "species": "Escherichia_coli",
                    "confidence": "high",
                    "database": "default",
                    "ani": 98.91,
                    "aligned_fraction": 0.92,
                },
            },
        },
    }


def _complex_species_payload() -> dict:
    return {
        "species": "Shigella_flexneri",
        "confidence": "high",
        "method": "ani",
        "gside_mode": "marker+ani",
        "escalated": False,
        "attempts": [{"mode": "marker+ani", "species": "Shigella_flexneri", "confidence": "high", "error": None}],
        "gside_raw": {
            "version": "0.2.7",
            "mode": "marker+ani",
            "verdict": {
                "species": "Shigella_flexneri",
                "confidence": "high",
                "basis": ["ani"],
                "supporting": ["ani"],
                "agreement": "1/2",
                "scope": "complex",
                "alternatives": [
                    {
                        "species": "Escherichia_coli",
                        "methods": ["marker"],
                        "confidence": "medium",
                    }
                ],
                "ambiguity_reason": (
                    "Escherichia coli and Shigella are phylogenetically one species; "
                    "confirm with ipaH and eco_dec/shi_sero"
                ),
            },
            "methods": {
                "marker": {
                    "method": "marker",
                    "species": "Escherichia_coli",
                    "confidence": "medium",
                    "database": "default",
                    "detected_markers": ["uidA"],
                },
                "ani": {
                    "method": "ani",
                    "species": "Shigella_flexneri",
                    "confidence": "high",
                    "database": "default",
                    "ani": 99.1,
                    "aligned_fraction": 0.89,
                },
            },
        },
    }


class TestSpeciesModeAndDbDomain:
    def test_parse_and_normalize_composite_modes(self):
        assert parse_species_mode("marker+ani") == ("marker", "ani")
        assert normalize_species_mode("marker + ani + sourmash") == "marker+ani+sourmash"
        assert normalize_species_mode("marker+ani+marker") == "marker+ani"
        assert normalize_species_mode("all") == "all"

    @pytest.mark.parametrize(
        "bad",
        ["", "all+ani", "marker+all", "all+all", "marker+", "+ani", "marker++ani", "bogus"],
    )
    def test_invalid_modes_rejected(self, bad):
        with pytest.raises(ValueError):
            parse_species_mode(bad)

    def test_composite_ladder_and_gtdbtk_detection(self):
        assert species_ladder("marker+ani", escalation=False, mode_max="all") == ["marker+ani"]
        assert species_ladder("marker+ani", escalation=True, mode_max="sourmash") == [
            "marker+ani",
            "mash",
            "sourmash",
        ]
        assert species_ladder("marker+ani", escalation=True, mode_max="ani") == ["marker+ani"]
        assert not ladder_involves_gtdbtk("marker+ani", escalation=False, mode_max="all")
        assert ladder_involves_gtdbtk("marker+gtdbtk", escalation=False, mode_max="all")
        assert ladder_involves_gtdbtk("marker+ani", escalation=True, mode_max="all")
        assert not ladder_involves_gtdbtk("marker+ani", escalation=True, mode_max="sourmash")

    def test_parse_and_filter_species_dbs(self):
        dbs = parse_species_dbs("marker:cpin, ani:default\nsourmash:/data/gtdb.rocksdb")
        assert dbs == ["marker:cpin", "ani:default", "sourmash:/data/gtdb.rocksdb"]
        assert dbs_for_species_mode(dbs, "marker+ani") == ["marker:cpin", "ani:default"]
        assert dbs_for_species_mode(dbs, "sourmash") == ["sourmash:/data/gtdb.rocksdb"]
        assert dbs_for_species_mode(dbs, "all") == dbs
        assert dbs_for_species_mode(["/data/custom"], "marker") == ["/data/custom"]

    @pytest.mark.parametrize("bad", ["-d", "marker:", "all:default", "marker:a\nb"])
    def test_invalid_species_dbs_rejected(self, bad):
        with pytest.raises(ValueError):
            parse_species_dbs([bad])

    def test_diagnostics_conflict_classification(self):
        hard = extract_species_diagnostics(_hard_conflict_species_payload())
        assert hard.conflict_level == "hard_conflict"
        assert hard.agreement == "1/2"
        assert hard.basis == ["ani"]
        assert len(hard.tier_results) == 2
        assert hard.species_dbs == ["marker:cpin", "ani:default"]
        assert hard.conflict_summary and "Salmonella_enterica" in hard.conflict_summary
        assert is_species_hard_conflict(_hard_conflict_species_payload()) is True

        comp = extract_species_diagnostics(_complex_species_payload())
        assert comp.conflict_level == "complex"
        assert comp.scope == "complex"
        assert len(comp.alternatives) == 1
        assert is_species_hard_conflict(_complex_species_payload()) is False

        # Genus-level vs species-level in same genus is refinement, NOT a conflict
        genus_refine = {
            "species": "Salmonella_enterica",
            "gside_raw": {
                "verdict": {"species": "Salmonella_enterica", "basis": ["ani"], "scope": "species"},
                "methods": {
                    "marker": {"species": "Salmonella", "confidence": "medium"},
                    "ani": {"species": "Salmonella_enterica", "confidence": "high", "ani": 99.0},
                },
            },
        }
        assert extract_species_diagnostics(genus_refine).conflict_level == "none"

        # Same-genus distinct species (S. enterica vs S. bongori) IS a hard conflict
        same_genus_diff = {
            "species": "Salmonella_enterica",
            "gside_raw": {
                "verdict": {"species": "Salmonella_enterica", "basis": ["ani"], "scope": "species"},
                "methods": {
                    "marker": {"species": "Salmonella_bongori", "confidence": "high"},
                    "ani": {"species": "Salmonella_enterica", "confidence": "high", "ani": 99.0},
                },
            },
        }
        assert extract_species_diagnostics(same_genus_diff).conflict_level == "hard_conflict"


class TestConfigPipelineParamsAndWebApi:
    def test_workflow_config_accepts_composite_mode_and_list_dbs(self):
        validate_workflow_config(
            {
                "species_mode": "marker+ani+sourmash",
                "species_mode_max": "all",
                "species_db": ["marker:cpin", "ani:default"],
            }
        )
        validate_workflow_config({"species_db": "marker:cpin,ani:default"})
        with pytest.raises(ConfigError):
            validate_workflow_config({"species_mode": "all+ani"})
        with pytest.raises(ConfigError):
            validate_workflow_config({"species_db": ["all:default"]})

    def test_pipeline_definition_compiles_multitier_and_dbs(self):
        defn = BUILTIN_PIPELINES["full"].model_copy(deep=True)
        for node in defn.nodes:
            if node.module == "species":
                node.params = {
                    "species_mode": "marker+ani",
                    "species_escalation": True,
                    "species_mode_max": "sourmash",
                    "species_db": ["marker:cpin", "ani:default"],
                }
        res = validate_pipeline(defn)
        assert res.valid, res.errors
        assert res.compiled_config["species_mode"] == "marker+ani"
        assert res.compiled_config["species_db"] == ["marker:cpin", "ani:default"]

        bad = BUILTIN_PIPELINES["full"].model_copy(deep=True)
        for node in bad.nodes:
            if node.module == "species":
                node.params = {"species_mode": "all+ani", "species_db": ["-evil"]}
        bad_res = validate_pipeline(bad)
        assert not bad_res.valid
        assert any("species_mode" in e for e in bad_res.errors)
        assert any("species_db" in e for e in bad_res.errors)

    def test_analyze_params_and_web_payloads(self):
        p = AnalyzeParams(
            samples=["S1"],
            species_mode="marker + ani",
            species_db=["marker:cpin", "ani:default"],
        )
        assert p.species_mode == "marker+ani"
        assert p.species_db == ["marker:cpin", "ani:default"]
        ep = engine_params(p)
        assert ep["species_mode"] == "marker+ani"
        assert ep["species_db"] == ["marker:cpin", "ani:default"]

        tt, params = submit_task_payload(
            "analyze",
            "S1",
            species_mode="marker+ani+sourmash",
            species_db="marker:cpin,ani:default",
        )
        assert tt.value == "analyze"
        assert params["species_mode"] == "marker+ani+sourmash"
        assert params["species_db"] == ["marker:cpin", "ani:default"]

    def test_selection_panels_exposes_gside_databases_without_host_paths(
        self, tmp_path, monkeypatch
    ):
        from bacmap.interfaces.web.app import create_app
        from bacmap.tasks.engine.dbos_engine import DbosTaskEngine

        monkeypatch.setattr(
            "bacmap.tools.tool_catalog.fetch_gside_catalog",
            lambda **_: {
                "layers": {"marker": {"description": "Marker panel"}},
                "modes": {
                    "marker": [
                        {
                            "name": "default",
                            "default": True,
                            "ready": True,
                            "path": "/secret/host/path",
                        },
                        {
                            "name": "cpin",
                            "default": False,
                            "ready": True,
                            "path": "/secret/host/cpin",
                        },
                    ]
                },
            },
        )
        eng = DbosTaskEngine(tmp_path)
        client = TestClient(create_app(eng, auth_token=None))
        resp = client.get("/api/v1/selection/panels")
        assert resp.status_code == 200
        body = resp.json()
        gside_dbs = body["gside_databases"]
        assert [row["selector"] for row in gside_dbs] == ["marker:default", "marker:cpin"]
        assert all("path" not in row for row in gside_dbs)


class TestGsideWorkflowAdapterAndEngine:
    def test_gside_species_script_handles_multitier_and_repeatable_dbs(
        self, tmp_path, monkeypatch
    ):
        mod = _load_gside_script()
        seen_cmds: list[list[str]] = []
        raw_conflict = _hard_conflict_species_payload()["gside_raw"]

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            return type(
                "P", (), {"stdout": json.dumps(raw_conflict), "returncode": 0, "stderr": ""}
            )()

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        out = tmp_path / "species_id.json"
        sys.argv = [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "marker+ani",
            "--db",
            "marker:cpin",
            "--db",
            "ani:default",
            "--db",
            "sourmash:/ignored/for/marker+ani",
        ]
        assert mod.main() == 0
        assert seen_cmds == [
            [
                "gside",
                "scan",
                "c.fasta",
                "--mode",
                "marker+ani",
                "-d",
                "marker:cpin",
                "-d",
                "ani:default",
            ]
        ]
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["conflict_level"] == "hard_conflict"
        assert data["agreement"] == "1/2"
        assert data["basis"] == ["ani"]
        assert len(data["tier_results"]) == 2
        assert data["species_dbs"] == [
            "marker:cpin",
            "ani:default",
            "sourmash:/ignored/for/marker+ani",
        ]

    def test_engine_pipeline_runtime_threads_species_db_env(self, tmp_path):
        from bacmap.tasks.engine.dbos_engine import _prepare_pipeline_runtime

        run_dir = tmp_path / "run1"
        run_dir.mkdir(parents=True)
        _manifest, _mods, env_over, meta = _prepare_pipeline_runtime(
            tmp_path,
            run_dir,
            {
                "samples": ["S1"],
                "species_mode": "marker+ani",
                "species_db": ["marker:cpin", "ani:default"],
            },
            {},
        )
        assert meta["species_mode"] == "marker+ani"
        assert meta["species_db"] == ["marker:cpin", "ani:default"]
        assert json.loads(env_over["BACMAP_SPECIES_DB"]) == ["marker:cpin", "ani:default"]

    def test_step_ingest_gom_emits_species_conflict_only_for_hard_conflict(
        self, tmp_path
    ):
        from bacmap.tasks.engine.dbos_engine import DbosTaskEngine, _step_ingest_gom

        DbosTaskEngine(tmp_path)  # initializes tasks.sqlite schema
        conflict_summary = {
            "sample": "S_CONF",
            "steps": {"species": _hard_conflict_species_payload()},
        }
        _step_ingest_gom(str(tmp_path), "S_CONF", "run-1", conflict_summary)
        # Idempotent on retry
        _step_ingest_gom(str(tmp_path), "S_CONF", "run-1", conflict_summary)

        complex_summary = {
            "sample": "S_COMP",
            "steps": {"species": _complex_species_payload()},
        }
        _step_ingest_gom(str(tmp_path), "S_COMP", "run-1", complex_summary)

        events = [
            ev
            for ev in EventLog(tmp_path / "tasks.sqlite").list(limit=100)
            if ev.type == EventType.SPECIES_CONFLICT
        ]
        assert len(events) == 1
        assert events[0].payload["sample_id"] == "S_CONF"
        assert events[0].payload["agreement"] == "1/2"


class TestDownstreamGatesForHardConflictVsComplex:
    def test_snv_gate_blocks_hard_conflict_but_allows_complex(self):
        good_checkm2 = {"completeness": 99.2, "contamination": 0.5}
        cfg = SnvGateConfig()

        v_hard = evaluate_snv_gate(_hard_conflict_species_payload(), good_checkm2, cfg)
        assert v_hard.passed is False
        assert v_hard.status == "skipped_gate"
        assert any("gside_species_conflict" in r for r in v_hard.reasons)

        v_complex = evaluate_snv_gate(_complex_species_payload(), good_checkm2, cfg)
        assert v_complex.passed is True
        assert v_complex.status == "passed"

    def test_ingest_sample_snv_defense_in_depth_blocks_hard_conflict(self, tmp_path):
        skf = tmp_path / "results" / "S_CONF" / "snv" / "S_CONF.skf"
        skf.parent.mkdir(parents=True)
        skf.write_bytes(b"fake-skf")
        summary = {
            "sample": "S_CONF",
            "steps": {
                "species": _hard_conflict_species_payload(),
                "snv": {
                    "status": "ok",
                    "species_code": "ECO",
                    "species_name": "Escherichia_coli",
                    "skf_path": str(skf),
                    "skf_sha256": "abc",
                    "profile_key": "ska2:k31",
                    "checkm2": {"completeness": 99.0, "contamination": 0.4},
                },
            },
        }
        res = ingest_sample_snv(
            tmp_path, sample_id="S_CONF", run_id="r1", summary_payload=summary
        )
        assert res["status"] == "skipped_gate"
        assert res["compared"] == 0
        assert res["alerts"] == []
        assert res["snp_address"] == ""

    def test_baseline_excludes_hard_conflict_and_allows_complex(self, tmp_path):
        meta = {
            "isolation_date": "2026-01-01",
            "province": "Shanghai",
            "sample_source": "food",
        }
        hard_summary = {
            "input_type": "assembly_only",
            "steps": {"species": _hard_conflict_species_payload()},
        }
        complex_summary = {
            "input_type": "assembly_only",
            "steps": {"species": _complex_species_payload()},
        }
        assert strain_checks(hard_summary, meta)["analysis_ok"] is False
        assert strain_checks(complex_summary, meta)["analysis_ok"] is True

        # End-to-end build_candidate exclusion reason
        from bacmap.store.strain_metadata import StrainMetadataService

        rep = tmp_path / "results" / "S_CONF" / "report"
        rep.mkdir(parents=True)
        (rep / "S_CONF_summary.json").write_text(
            json.dumps(hard_summary), encoding="utf-8"
        )
        meta_db = tmp_path / "data" / "bacmap.sqlite"
        meta_db.parent.mkdir(parents=True)
        with StrainMetadataService(meta_db) as svc:
            svc.upsert(
                "S_CONF",
                {
                    "isolation_date": "2026-01-01",
                    "province": "Shanghai",
                    "sample_source": "food",
                },
            )
        cand = build_candidate(tmp_path)
        assert cand["strains"] == []
        assert any(
            row["strain_id"] == "S_CONF" and "species_hard_conflict" in row["reason"]
            for row in cand["excluded"]
        )

    def test_deterministic_verifier_fails_hard_conflict_and_passes_complex(self):
        v = DeterministicVerifier()
        hard_res = v.verify_all({"steps": {"species": _hard_conflict_species_payload()}})
        sp_hard = next(c for c in hard_res.checks if c.name == "species")
        assert sp_hard.passed is False
        assert sp_hard.details["conflict_level"] == "hard_conflict"
        assert hard_res.needs_human_review is True

        comp_res = v.verify_all({"steps": {"species": _complex_species_payload()}})
        sp_comp = next(c for c in comp_res.checks if c.name == "species")
        assert sp_comp.passed is True
        assert sp_comp.details["conflict_level"] == "complex"


class TestViewsAndHtmlReport:
    def test_sample_digest_and_html_report_surface_multitier_evidence(self, tmp_path):
        sys.path.insert(0, str(_ROOT / "src" / "bacmap" / "tools" / "_scripts"))
        import generate_report as gr

        hard_summary = {
            "sample": "S_CONF",
            "steps": {"species": _hard_conflict_species_payload()},
        }
        digest = sample_digest(hard_summary)
        assert digest["species_conflict_level"] == "hard_conflict"
        assert digest["species_agreement"] == "1/2"
        assert digest["species_dbs"] == ["marker:cpin", "ani:default"]
        assert len(digest["species_tier_results"]) == 2

        out_hard = tmp_path / "S_CONF_report.html"
        gr.generate_html(
            "S_CONF", hard_summary, DeterministicVerifier().verify_all(hard_summary), out_hard
        )
        html_hard = out_hard.read_text(encoding="utf-8")
        assert 'name="bacmap-report" content="15"' in html_hard
        assert "多法物种冲突" in html_hard
        assert "多档位对照结果" in html_hard
        assert "marker:cpin, ani:default" in html_hard
        assert "Salmonella_enterica" in html_hard
        assert "Escherichia_coli" in html_hard

        comp_summary = {
            "sample": "S_COMP",
            "steps": {"species": _complex_species_payload()},
        }
        out_comp = tmp_path / "S_COMP_report.html"
        gr.generate_html(
            "S_COMP", comp_summary, DeterministicVerifier().verify_all(comp_summary), out_comp
        )
        html_comp = out_comp.read_text(encoding="utf-8")
        assert "近缘复合群歧义" in html_comp
        assert "复合群候选解释" in html_comp
