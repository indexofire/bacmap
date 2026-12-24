"""Wave 2 Batch 2A 确认缺陷复现与回归测试（core / store / research 18 项实测问题）。"""

from __future__ import annotations

import re
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import pytest

from bacmap.core.analysis import failure_diagnostics as fd
from bacmap.core.analysis.assembly_qc import from_seqkit_tsv, is_usable, summary_metrics
from bacmap.core.analysis.cgmlst_projection import (
    CgmlstThresholds,
    Verdict,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.pathogen_registry import resolve_species
from bacmap.core.verify.nli_reflector import StrainFacts, reflect
from bacmap.research.advstats import AnalysisSpec, render_r_script
from bacmap.research.hotspots import (
    HotspotService,
    QueryDSL,
    QuerySubject,
    _prefilter,
    evaluate_dsl,
)
from bacmap.research.numeric_audit import audit_numbers, numeric_tokens
from bacmap.research.operators import get_operator
from bacmap.research.operators.builtin import _validated_env_image
from bacmap.research.operators.spec import OperatorContext, SandboxResult
from bacmap.research.outbreak import OutbreakEvent, mine_categorical
from bacmap.research.packages import ResearchPackageService
from bacmap.research.reference_lookup import _normalize_optional_doi
from bacmap.research.service import ResearchObjectService, _required_metadata_data_class
from bacmap.store.isolates import IsolateService
from bacmap.store.schema import ensure_data_schema
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_index import StrainGenotypeIndex
from bacmap.store.wetlab_targets import target_owner, target_version


class TestWave2CoreAndStoreBugfixes:
    def test_strain_index_owner_sync_resolves_new_specimen_from_isolate(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        data_db = home / "data" / "bacmap.sqlite"
        ensure_data_schema(data_db)
        with SpecimenService(data_db) as sp, IsolateService(data_db) as iso:
            sp.ensure("SP-NEW", owner_user_id="bob")
            iso.ensure("ISO-1", owner_user_id="alice")
            iso.set_specimen("ISO-1", "SP-NEW")

        with StrainGenotypeIndex(home / "gom.sqlite") as idx:
            idx.upsert(
                strain_id="LIB-1",
                specimen_id="",
                isolate_id="ISO-1",
                owner_user_id="alice",
            )
            rows_bob, total_bob = idx.sample_page(owner_user_id="bob")
            assert total_bob == 1
            assert [r["sample_id"] for r in rows_bob] == ["LIB-1"]
            _rows_alice, total_alice = idx.sample_page(owner_user_id="alice")
            assert total_alice == 0

            # set_owner with both specimen_id and isolate_id must also update rows with NULL specimen_id
            with IsolateService(data_db) as iso:
                iso.ensure("ISO-2", owner_user_id="carol")
            idx.upsert(
                strain_id="LIB-2",
                specimen_id="",
                isolate_id="ISO-2",
                owner_user_id="alice",
            )
            updated = idx.set_owner("carol", specimen_id="SP-OTHER", isolate_id="ISO-2")
            assert updated == 1
            row2 = idx.get_sample("LIB-2")
            assert row2 is not None and row2["owner_user_id"] == "carol"

    def test_cgmlst_projection_sparse_reference_does_not_mask_real_outbreak(self) -> None:
        q_alleles: dict[str, int | None] = {f"L{i}": 1 for i in range(1, 11)}
        q = CgmlstProfile("Q", "senterica_2", "-", q_alleles, 10, 10)
        sparse = CgmlstProfile(
            "REF_SPARSE",
            "senterica_2",
            "-",
            {f"L{i}": None for i in range(1, 11)},
            0,
            10,
        )
        real_alleles = dict(q_alleles)
        real_alleles["L1"] = 2
        real = CgmlstProfile("REF_REAL", "senterica_2", "-", real_alleles, 10, 10)
        th = CgmlstThresholds(outbreak_allele_dist=10, related_allele_dist=50)
        res = project_sample(q, [sparse, real], th, species="Salmonella")
        assert res.verdict is Verdict.OUTBREAK
        assert res.nearest[0].sample_id == "REF_REAL"
        assert res.n_comparable_loci == 10

    def test_abbreviated_disambiguated_species_resolve_correctly(self) -> None:
        assert resolve_species("E. faecium") == "EFM"
        assert resolve_species("C. diphtheriae") == "CDP"
        assert resolve_species("S. boydii") == "SBY"

    def test_library_target_version_reflects_db_linked_specimen_owner_change(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        cfg = home / "workflows" / "bacmap" / "config"
        cfg.mkdir(parents=True)
        (cfg / "samples.tsv").write_text(
            "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tspecimen\n"
            "LIB-1\tSalmonella\t\t\t\tgs/LIB-1.fasta\tISO-1\t\n",
            encoding="utf-8",
        )
        data_db = home / "data" / "bacmap.sqlite"
        ensure_data_schema(data_db)
        with SpecimenService(data_db) as sp, IsolateService(data_db) as iso:
            sp.ensure("SP-1", owner_user_id="alice")
            iso.ensure("ISO-1", specimen_id="SP-1", owner_user_id="alice")

        v1 = target_version(home, "library", "LIB-1")
        assert target_owner(home, "library", "LIB-1") == "alice"
        with SpecimenService(data_db) as sp:
            sp.set_owner("SP-1", "bob")
        assert target_owner(home, "library", "LIB-1") == "bob"
        v2 = target_version(home, "library", "LIB-1")
        assert v2 != v1

    def test_assembly_qc_all_n_contig_nan_does_not_poison_gc_mean(
        self, tmp_path: Path
    ) -> None:
        tsv = tmp_path / "contig_stats.tsv"
        tsv.write_text(
            "#name\tlength\tGC\nc1\t4900000\t52.10\nc2_all_N\t500\tnan\n",
            encoding="utf-8",
        )
        stats = from_seqkit_tsv(tsv)
        assert stats["gc_mean"] == 52.1
        assert is_usable(stats) is True
        metrics = summary_metrics({"assembly_contig_stats": stats})
        assert metrics["genome_size"] == 4900500
        assert metrics["gc_pct"] == 52.1

    def test_strain_index_isolate_summary_preserves_comma_in_salmonella_serotype(
        self, tmp_path: Path
    ) -> None:
        with StrainGenotypeIndex(tmp_path / "gom.sqlite") as idx:
            idx.upsert(
                strain_id="S1",
                isolate_id="ISO-1",
                serotype="I 4,[5],12:i:-",
                mlst_st="34",
            )
            summary = idx.isolate_summary(["ISO-1"])
            assert summary["ISO-1"]["serotypes"] == ["I 4,[5],12:i:-"]
            assert summary["ISO-1"]["sts"] == ["34"]

    def test_diagnose_from_log_retains_lock_and_disk_full_patterns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fd, "WORKFLOW_LOG_DIR", tmp_path)
        lock_log = tmp_path / "lock.snakemake.log"
        lock_log.write_text("Building DAG...\nDirectory cannot be locked.\n", encoding="utf-8")
        assert fd.diagnose_from_log(str(lock_log)).error_type == "lock"

        disk_log = tmp_path / "disk.snakemake.log"
        disk_log.write_text(
            "Error in rule assemble:\n    No space left on device\n", encoding="utf-8"
        )
        assert fd.diagnose_from_log(str(disk_log)).error_type == "disk_full"

    def test_nli_reflector_respects_identifier_boundaries_for_short_genes(self) -> None:
        facts = StrainFacts("S1", "E. coli", "10", "O157:H7", ("cat",), ("est",), ())
        report = reflect(
            "The source of this E. coli isolate is not established; without catalysis.",
            facts,
        )
        assert report.contradicted_count == 0
        assert report.needs_human_review is False


class TestWave2ResearchAndDagBugfixes:
    def test_required_metadata_data_class_blocks_all_d4_fields_and_test_name_alias(self) -> None:
        for field in ("patient_gender", "symptoms", "diagnosis", "outcome", "submitting_lab"):
            assert (
                _required_metadata_data_class(
                    {"exposures": [{"kind": "metadata", "name": field, "value": "X"}]}
                )
                == 4
            ), f"expected D4 for {field}"
        assert (
            _required_metadata_data_class(
                {"exposures": [{"kind": "metadata", "test_name": "hospital", "value": "H1"}]}
            )
            == 4
        )

    def test_research_package_zip_excludes_unmanifested_symlinks(
        self, tmp_path: Path
    ) -> None:
        study = ResearchObjectService(tmp_path).create_study("Q", "KPN", 2, "t")
        secret = tmp_path / "secret_d4.txt"
        secret.write_text("PATIENT_PHI_SECRET", encoding="utf-8")
        svc = ResearchPackageService(tmp_path)
        record = svc.build(study.study_id, actor="web")
        (Path(record.path) / "leak.txt").symlink_to(secret)
        archive = svc.zip_path(record)
        with zipfile.ZipFile(archive) as zf:
            assert "leak.txt" not in zf.namelist()
            assert "submission_manifest.json" in zf.namelist()

    def test_advstats_mixed_logistic_loads_lme4_and_has_balanced_parens(self) -> None:
        spec = AnalysisSpec(
            method="mixed_logistic",
            data_path="/input/d.csv",
            outcome="y",
            predictors=["x"],
            group="ward",
        )
        script = render_r_script(spec)
        stripped = re.sub(r'"(?:\\.|[^"\\])*"', '""', re.sub(r"#.*", "", script))
        assert "library(lme4)" in script
        assert stripped.count("(") == stripped.count(")")

    def test_env_build_bare_podman_hex_accepted_by_script_python(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "config.toml").write_text(
            "[research.env]\nallow_network = true\nmirrors = ['https://pypi.internal/simple']\n",
            encoding="utf-8",
        )
        bare_hex = "a1b2c3d4" * 8
        ctx = OperatorContext(
            home=tmp_path,
            task_id="t1",
            node_id="env",
            params={"base": "python:3.12-slim", "apt": [], "pip": [], "script": "", "tag": ""},
            inputs={},
            input_artifacts={},
            workdir=tmp_path / "w",
            runner=lambda _req: SandboxResult(returncode=0, backend="build", image_id=bare_hex),
        )
        env = get_operator("env.build@1.0").fn(ctx)["env"]
        pinned, digest = _validated_env_image(env)
        assert digest == f"sha256:{bare_hex}"
        assert pinned.endswith(f"@{digest}")

    def test_numeric_audit_catches_numbers_before_sentence_period(self) -> None:
        text = "The odds ratio was 999. The p-value was 0.0001."
        assert numeric_tokens(text) == ["999", "0.0001"]
        assert audit_numbers(text, {"n": 42}) == ["999", "0.0001"]
        assert "1.2.3" not in numeric_tokens("Software version 1.2.3 was used.")

    def test_hotspot_contains_none_prefilter_retains_non_ascii_genes(self) -> None:
        dsl = QueryDSL.model_validate(
            {"all": [{"field": "amr_gene", "op": "contains_none", "value": ["blaKPC"]}]}
        )
        assert evaluate_dsl(QuerySubject(strain_id="S1", amr_genes=["blaTEM\u20131"]), dsl) is True
        where, params = _prefilter(dsl)
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE strain_genotype_index (strain_id TEXT)")
        conn.execute("CREATE TABLE strain_amr_genes (strain_id TEXT, gene_name TEXT)")
        conn.execute("INSERT INTO strain_genotype_index VALUES ('S1')")
        conn.execute("INSERT INTO strain_amr_genes VALUES ('S1', ?)", ("blaTEM\u20131",))
        rows = conn.execute(
            f"SELECT g.strain_id FROM strain_genotype_index g WHERE {where}",  # noqa: S608 — parameterized prefilter SQL under test
            params,
        ).fetchall()
        assert rows == [("S1",)]

    def test_hotspot_promote_preserves_dataset_id_for_plan_execution(
        self, tmp_path: Path, seed_research_home: Any
    ) -> None:
        seed_research_home(
            tmp_path,
            strains=[
                {
                    "strain_id": "S1",
                    "isolate_id": "ISO1",
                    "specimen_id": "SP1",
                    "species": "Klebsiella pneumoniae",
                    "amr_genes": [{"gene": "blaNDM-1", "database": "card"}],
                    "analysis_date": "2026-01-01",
                },
                {
                    "strain_id": "S2",
                    "isolate_id": "ISO2",
                    "specimen_id": "SP2",
                    "species": "Klebsiella pneumoniae",
                    "amr_genes": [{"gene": "blaCTX-M", "database": "card"}],
                    "analysis_date": "2026-01-02",
                },
            ],
            labs=[
                {
                    "strain_id": "S1",
                    "category": "ast",
                    "test_name": "meropenem",
                    "result": "16",
                    "interpretation": "R",
                },
                {
                    "strain_id": "S2",
                    "category": "ast",
                    "test_name": "meropenem",
                    "result": "0.25",
                    "interpretation": "S",
                },
            ],
        )
        hs = HotspotService(tmp_path)
        hotspot = hs.create_hotspot("KPN NDM/CTX", actor="tester")
        hs.create_queryer(
            hotspot.hotspot_id,
            "KPN",
            {"all": [{"field": "species", "op": "contains", "value": "Klebsiella"}]},
            actor="tester",
        )
        promoted = hs.promote(hotspot.hotspot_id, actor="tester")
        objects = ResearchObjectService(tmp_path)
        plan_id = promoted["plan"]["plan_id"]
        objects.freeze_plan(plan_id, actor="tester")
        view = objects.run_plan(plan_id, actor="tester")
        assert view.result is not None
        assert any(r.n == 2 for r in view.result.rows)

    def test_hotspot_numeric_exists_zero_and_nan_comparisons(self) -> None:
        subj = QuerySubject(strain_id="S1", n_card=0, gc_pct=52.3)
        assert (
            evaluate_dsl(
                subj,
                QueryDSL.model_validate(
                    {"all": [{"field": "n_card", "op": "exists", "value": True}]}
                ),
            )
            is True
        )
        assert (
            evaluate_dsl(
                subj,
                QueryDSL.model_validate(
                    {"all": [{"field": "gc_pct", "op": "eq", "value": "nan"}]}
                ),
            )
            is False
        )
        assert (
            evaluate_dsl(
                subj,
                QueryDSL.model_validate(
                    {"all": [{"field": "gc_pct", "op": "gte", "value": "nan"}]}
                ),
            )
            is False
        )

    def test_outbreak_zero_q_value_sorts_first_and_optional_doi_ignores_invalid(
        self,
    ) -> None:
        # 600 R in CatA vs 600 S in CatB yields p_value == 0.0 (float underflow) -> q_value == 0.0;
        # CatC has a moderate non-zero q_value (0 < q < 1) which must sort AFTER q == 0.0.
        events: list[OutbreakEvent] = []
        for i in range(600):
            events.append(OutbreakEvent(case_id=f"A{i}", source="CatA", phenotype="R"))
            events.append(OutbreakEvent(case_id=f"B{i}", source="CatB", phenotype="S"))
        for i in range(25):
            events.append(OutbreakEvent(case_id=f"CR{i}", source="CatC", phenotype="R"))
        for i in range(5):
            events.append(OutbreakEvent(case_id=f"CS{i}", source="CatC", phenotype="S"))
        res = mine_categorical(events, exposure="source", min_count=5)
        assocs = res["associations"]
        assert assocs[0]["q_value"] == 0.0
        assert assocs[0]["category"] in {"CatA", "CatB"}
        assert assocs[-1]["category"] == "CatC" and 0.0 < assocs[-1]["q_value"] < 1.0

        assert _normalize_optional_doi("not-a-valid-doi") == ""
        assert _normalize_optional_doi("10.1038/s41586-020-2649-2") == "10.1038/s41586-020-2649-2"
