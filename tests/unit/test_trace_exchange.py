"""模式 A 跨实验室脱敏溯源交换包（cgMLST + SKA2 .skf）全链路与 CLI/Web/MCP 接口测试。"""

from __future__ import annotations

import asyncio
import json
import random
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.analysis.trace_bundle import (
    TraceBundleManifest,
    cgmlst_allele_distance,
    inspect_trace_bundle,
    sanitize_trace_tags,
    write_trace_bundle,
)
from bacmap.interfaces.cli import main as cli_main
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.mcp.server import build_server
from bacmap.interfaces.web.app import create_app
from bacmap.store.snv_index import SnvIndexStore
from bacmap.tasks.engine import dbos_engine as eng
from bacmap.tasks.engine import task_engine
from bacmap.tools.spec import DataClass
from bacmap.workflow.scripts import run_ska2_build
from bacmap.workflow.snv_surveillance import find_ska_binary, ingest_sample_snv
from bacmap.workflow.trace_exchange import (
    compare_trace_bundle,
    export_trace_bundle,
    inspect_exported_bundle,
    list_exported_bundles,
    resolve_exported_bundle,
)


def _mutate(seq: str, positions: list[int]) -> str:
    flip = {"A": "C", "C": "G", "G": "T", "T": "A"}
    chars = list(seq)
    for pos in positions:
        chars[pos] = flip[chars[pos]]
    return "".join(chars)


def _write_cgmlst_json(home: Path, sample_id: str, scheme: str, alleles: dict[str, int | None]) -> None:
    typing_dir = home / "results" / sample_id / "typing"
    typing_dir.mkdir(parents=True, exist_ok=True)
    # 写入真实 gmlst typing cgmlst --format json 契约格式
    allele_calls = {
        k: (
            {"call_type": "missing", "allele_id": "-"}
            if v is None
            else {"call_type": "exact", "allele_id": int(v)}
        )
        for k, v in alleles.items()
    }
    payload = {
        "schema_version": "1.0",
        "data": [
            {
                "sample_id": sample_id,
                "scheme": scheme,
                "st": "-",
                "allele_calls": allele_calls,
            }
        ],
    }
    (typing_dir / "cgmlst.json").write_text(json.dumps(payload), encoding="utf-8")


def _seed_real_ska_sample(
    home: Path,
    sample_id: str,
    seq: str,
    *,
    species: str = "Salmonella enterica",
    mlst_st: str = "11",
    comp: float = 98.0,
    cont: float = 0.5,
    run_id: str = "run-1",
    ingest: bool = True,
) -> dict[str, Any]:
    sdir = home / "results" / sample_id
    (sdir / "assembly").mkdir(parents=True, exist_ok=True)
    (sdir / "species").mkdir(parents=True, exist_ok=True)
    (sdir / "qc").mkdir(parents=True, exist_ok=True)
    (sdir / "snv").mkdir(parents=True, exist_ok=True)

    contigs = sdir / "assembly" / f"{sample_id}.fasta"
    contigs.write_text(f">{sample_id}_c1\n{seq}\n", encoding="utf-8")
    sp_json = sdir / "species" / "species_id.json"
    sp_json.write_text(
        json.dumps({"species": species, "confidence": "high"}),
        encoding="utf-8",
    )
    cm_json = sdir / "qc" / "checkm2.json"
    cm_json.write_text(
        json.dumps({"status": "ok", "source": "checkm2_qc", "completeness": comp, "contamination": cont}),
        encoding="utf-8",
    )
    out_status = sdir / "snv" / "ska_status.json"
    out_skf = sdir / "snv" / f"{sample_id}.skf"
    assert (
        run_ska2_build.run(
            sample=sample_id,
            contigs=contigs,
            species_json=sp_json,
            checkm2_json=cm_json,
            out_status=out_status,
            out_skf=out_skf,
        )
        == 0
    )
    st = json.loads(out_status.read_text(encoding="utf-8"))
    if ingest:
        ingest_sample_snv(
            home,
            sample_id=sample_id,
            run_id=run_id,
            summary_payload={"steps": {"mlst": {"st": mlst_st}, "snv": st}},
        )
    return st


class TestTraceBundleCore:
    def test_sanitize_tags_drops_pii_and_keeps_whitelisted_fields(self) -> None:
        clean, dropped = sanitize_trace_tags(
            {
                "year": "2026",
                "region": "Shanghai",
                "source_type": "food",
                "patient_name": "Alice",
                "hospital_no": "H-9981",
                "phone": "13800000000",
            }
        )
        assert clean == {"year": "2026", "region": "Shanghai", "source_type": "food"}
        assert set(dropped) == {"patient_name", "hospital_no", "phone"}

    def test_cgmlst_allele_distance_hiercc_ignores_missing(self) -> None:
        q = CgmlstProfile(
            sample_id="Q",
            scheme="senterica_2",
            st_raw="-",
            alleles={"L1": 1, "L2": 2, "L3": 3, "L4": None, "L5": 5},
            n_called=4,
            n_total=5,
        )
        t = CgmlstProfile(
            sample_id="T",
            scheme="senterica_2",
            st_raw="-",
            alleles={"L1": 1, "L2": 9, "L3": 3, "L4": 4, "L5": None},
            n_called=4,
            n_total=5,
        )
        res = cgmlst_allele_distance(q, t)
        # Comparable: L1(==), L2(!=), L3(==) -> 1 mismatch across 3 comparable loci
        assert res["distance"] == 1
        assert res["comparable_loci"] == 3
        assert res["total_loci"] == 5
        assert res["comparable_ratio"] == pytest.approx(0.6)

    def test_zip_security_and_sha256_tamper_detection(self, tmp_path: Path) -> None:
        # 1) Zip-slip rejected
        evil_zip = tmp_path / "evil.bacmap-trace.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../escape.txt", b"boom")
        with pytest.raises(ValueError, match="unsafe zip member"):
            inspect_trace_bundle(evil_zip)

        # 2) Unexpected member rejected
        extra_zip = tmp_path / "extra.bacmap-trace.zip"
        with zipfile.ZipFile(extra_zip, "w") as zf:
            zf.writestr("manifest.json", "{}")
            zf.writestr("random.bin", b"123")
        with pytest.raises(ValueError, match="unexpected member"):
            inspect_trace_bundle(extra_zip)

        # 3) Tampered cgmlst_profile.json fails SHA256 check
        good_zip = tmp_path / "good.bacmap-trace.zip"
        manifest = TraceBundleManifest(bundle_id="trc_0123456789ab", sample_id="S1")
        write_trace_bundle(
            good_zip,
            manifest,
            cgmlst_payload={"scheme": "senterica_2", "alleles": {"L1": 1, "L2": 2}},
        )
        tampered = tmp_path / "tampered.bacmap-trace.zip"
        with zipfile.ZipFile(good_zip, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "cgmlst_profile.json":
                    data = data.replace(b'"L1":1', b'"L1":9')
                zout.writestr(item, data)
        with pytest.raises(ValueError, match="sha256 mismatch"):
            inspect_trace_bundle(tampered)


class TestTwoLabRealSka2AndCgmlstExchange:
    def test_two_lab_export_verify_and_ephemeral_dual_modality_compare(
        self, tmp_path: Path
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(20261224)
        base_seq = "".join(rng.choices("ACGT", k=25000))
        base_alleles = {f"LOC_{i:02d}": i + 1 for i in range(1, 21)}

        # === Lab A ===
        home_a = tmp_path / "lab_a"
        home_a.mkdir()
        _seed_real_ska_sample(home_a, "LABA_01", base_seq, comp=98.5, cont=0.4)
        _write_cgmlst_json(home_a, "LABA_01", "senterica_2", base_alleles)

        # Contaminated isolate in Lab A: CheckM2 fails gate -> MUST NOT export .skf,
        # but cgMLST-only bundle still exports with data_class="D1".
        _seed_real_ska_sample(home_a, "LABA_CONTAM", base_seq, comp=99.0, cont=19.0)
        _write_cgmlst_json(home_a, "LABA_CONTAM", "senterica_2", base_alleles)

        exported_a = export_trace_bundle(
            home_a,
            "LABA_01",
            source_lab="LAB-A",
            tags={"year": "2026", "region": "Shanghai", "patient_name": "SHOULD_DROP"},
        )
        assert exported_a["dropped_tag_keys"] == ["patient_name"]
        assert exported_a["manifest"]["data_class"] == "D2"
        assert exported_a["manifest"]["modalities"]["cgmlst"]["included"] is True
        assert exported_a["manifest"]["modalities"]["skf"]["included"] is True
        assert "patient_name" not in json.dumps(exported_a["manifest"])

        exported_contam = export_trace_bundle(home_a, "LABA_CONTAM", source_lab="LAB-A")
        assert exported_contam["manifest"]["modalities"]["skf"]["included"] is False
        assert exported_contam["manifest"]["modalities"]["cgmlst"]["included"] is True
        assert exported_contam["manifest"]["data_class"] == "D1"

        # === Lab B ===
        home_b = tmp_path / "lab_b"
        home_b.mkdir()
        # 1) Close outbreak match: 3 SNPs + 2 cgMLST alleles
        close_seq = _mutate(base_seq, [2500, 9500, 17500])
        close_alleles = {**base_alleles, "LOC_01": 99, "LOC_02": 99}
        _seed_real_ska_sample(home_b, "LABB_CLOSE", close_seq, run_id="b1")
        _write_cgmlst_json(home_b, "LABB_CLOSE", "senterica_2", close_alleles)

        # 2) Related match: 30 SNPs + 12 cgMLST alleles
        rel_seq = _mutate(base_seq, [500 + i * 700 for i in range(30)])
        rel_alleles = {
            k: (v + 100 if int(k.split("_")[1]) <= 12 else v)
            for k, v in base_alleles.items()
        }
        _seed_real_ska_sample(home_b, "LABB_RELATED", rel_seq, run_id="b2")
        _write_cgmlst_json(home_b, "LABB_RELATED", "senterica_2", rel_alleles)

        # 3) Distant isolate: 90 SNPs (> max_snps=50) + 18 cgMLST alleles
        dist_seq = _mutate(base_seq, [200 + i * 250 for i in range(90)])
        dist_alleles = {
            k: (v + 200 if int(k.split("_")[1]) <= 18 else v)
            for k, v in base_alleles.items()
        }
        _seed_real_ska_sample(home_b, "LABB_DISTANT", dist_seq, run_id="b3")
        _write_cgmlst_json(home_b, "LABB_DISTANT", "senterica_2", dist_alleles)

        # Lab B performs ephemeral read-only comparison of Lab A's bundle!
        bundle_file = Path(exported_a["path"])
        cmp_res = compare_trace_bundle(home_b, bundle_file, max_cgmlst_dist=15, max_snps=50)
        assert cmp_res["ephemeral"] is True
        assert cmp_res["local_db_modified"] is False
        assert cmp_res["summary"]["cgmlst_compared"] == 3
        assert cmp_res["summary"]["snv_compared"] == 3
        assert cmp_res["summary"]["close_match_count"] == 1

        by_local = {m["local_sample_id"]: m for m in cmp_res["combined_matches"]}
        assert set(by_local.keys()) == {"LABB_CLOSE", "LABB_RELATED"}
        assert by_local["LABB_CLOSE"]["snps"] == 3
        assert by_local["LABB_CLOSE"]["cgmlst_distance"] == 2
        assert by_local["LABB_CLOSE"]["verdict"] == "close_match"
        assert by_local["LABB_CLOSE"]["within_snv_threshold"] is True
        assert by_local["LABB_RELATED"]["snps"] == 30
        assert by_local["LABB_RELATED"]["cgmlst_distance"] == 12
        assert by_local["LABB_RELATED"]["verdict"] == "related"

        # Crucial guarantee: Lab B's main DB was NEVER polluted by Lab A's strain!
        store_b = SnvIndexStore(home_b / "data" / "snv.sqlite")
        assert store_b.get_profile("LABA_01") is None

    def test_prefilter_narrows_ska2_candidates_by_cgmlst_and_mlst_st(
        self, tmp_path: Path
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(20261225)
        base_seq = "".join(rng.choices("ACGT", k=20000))
        base_alleles = {f"LOC_{i:02d}": i + 1 for i in range(1, 21)}

        # === Lab A ===
        home_a = tmp_path / "pf_lab_a"
        home_a.mkdir()
        _seed_real_ska_sample(home_a, "QA_ST11", base_seq, mlst_st="11")
        _write_cgmlst_json(home_a, "QA_ST11", "senterica_2", base_alleles)

        bundle_both = Path(export_trace_bundle(home_a, "QA_ST11", source_lab="LAB-A")["path"])
        bundle_skf_only = Path(
            export_trace_bundle(
                home_a, "QA_ST11", source_lab="LAB-A", include_cgmlst=False
            )["path"]
        )

        # === Lab B ===
        home_b = tmp_path / "pf_lab_b"
        home_b.mkdir()
        # B1: close cgMLST (2 alleles) + ST11 + 2 SNPs
        _seed_real_ska_sample(
            home_b, "B_CLOSE_ST11", _mutate(base_seq, [2000, 9000]), mlst_st="11", run_id="b1"
        )
        _write_cgmlst_json(
            home_b, "B_CLOSE_ST11", "senterica_2", {**base_alleles, "LOC_01": 99, "LOC_02": 99}
        )
        # B2: far cgMLST (18 alleles) + different ST34 + 4 SNPs (intentionally close seq to prove
        # prefilter skips it when cgMLST/ST prefilter is active, while prefilter='none' finds it!)
        _seed_real_ska_sample(
            home_b,
            "B_FARCG_ST34",
            _mutate(base_seq, [1000, 3000, 5000, 7000]),
            mlst_st="34",
            run_id="b2",
        )
        _write_cgmlst_json(
            home_b,
            "B_FARCG_ST34",
            "senterica_2",
            {k: (v + 500 if int(k.split("_")[1]) <= 18 else v) for k, v in base_alleles.items()},
        )
        # B3: missing cgMLST in Lab B, same ST11 + 3 SNPs -> retained as fallback under cgmlst/st!
        _seed_real_ska_sample(
            home_b,
            "B_NOCG_ST11",
            _mutate(base_seq, [4000, 8000, 12000]),
            mlst_st="11",
            run_id="b3",
        )
        # B4: missing cgMLST AND missing ST -> retained under ST prefilter (never silently drops untyped)
        _seed_real_ska_sample(
            home_b,
            "B_UNTYPED",
            _mutate(base_seq, [6000, 14000, 15000, 16000, 17000]),
            mlst_st="",
            run_id="b4",
        )

        # 1) auto with cgMLST + SKF and tight prefilter_cgmlst_max=10 -> skips B_FARCG_ST34!
        res_cg = compare_trace_bundle(
            home_b,
            bundle_both,
            max_cgmlst_dist=10,
            max_snps=50,
            prefilter="auto",
            prefilter_cgmlst_max=10,
        )
        pf_cg = res_cg["summary"]["prefilter"]
        assert pf_cg["applied"] == "cgmlst"
        assert pf_cg["cohort_total"] == 4
        assert pf_cg["candidates_selected"] == 3
        assert pf_cg["skipped_by_prefilter"] == 1
        assert {m["local_sample_id"] for m in res_cg["snv_matches"]} == {
            "B_CLOSE_ST11",
            "B_NOCG_ST11",
            "B_UNTYPED",
        }

        # 2) auto with SKF-only bundle (no cgMLST) -> automatically falls back to MLST ST=11!
        res_st = compare_trace_bundle(
            home_b, bundle_skf_only, max_snps=50, prefilter="auto"
        )
        pf_st = res_st["summary"]["prefilter"]
        assert pf_st["applied"] == "st"
        assert pf_st["query_mlst_st"] == "11"
        assert pf_st["cohort_total"] == 4
        assert pf_st["candidates_selected"] == 3
        assert pf_st["skipped_by_prefilter"] == 1
        assert "B_FARCG_ST34" not in {m["local_sample_id"] for m in res_st["snv_matches"]}

        # 3) prefilter="none" compares all 4 local profiles including B_FARCG_ST34.
        res_none = compare_trace_bundle(
            home_b, bundle_skf_only, max_snps=50, prefilter="none"
        )
        assert res_none["summary"]["prefilter"]["applied"] == "none"
        assert res_none["summary"]["prefilter"]["candidates_selected"] == 4
        assert "B_FARCG_ST34" in {m["local_sample_id"] for m in res_none["snv_matches"]}


class TestTraceCliWebAndMcpInterfaces:
    def test_cli_trace_export_list_show_compare(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(77)
        base_seq = "".join(rng.choices("ACGT", k=20000))
        alleles = {f"L{i}": i for i in range(1, 11)}

        home_a = tmp_path / "cli_a"
        home_a.mkdir()
        _seed_real_ska_sample(home_a, "CLI_A1", base_seq)
        _write_cgmlst_json(home_a, "CLI_A1", "senterica_2", alleles)

        home_b = tmp_path / "cli_b"
        home_b.mkdir()
        _seed_real_ska_sample(home_b, "CLI_B1", _mutate(base_seq, [4000, 12000]))
        _write_cgmlst_json(home_b, "CLI_B1", "senterica_2", {**alleles, "L1": 88})

        # `bacmap trace` without subcommand prints help without raising SystemExit.
        cli_main.main(["trace"])
        assert "export" in capsys.readouterr().out

        # Export from Lab A
        cli_main.main(
            [
                "trace",
                "export",
                "CLI_A1",
                "--home",
                str(home_a),
                "--lab",
                "LAB-CLI-A",
                "--tag",
                "year=2026",
                "--json",
            ]
        )
        exp_out = json.loads(capsys.readouterr().out)
        bid = exp_out["bundle_id"]

        # List exports in Lab A
        cli_main.main(["trace", "list", "--home", str(home_a), "--json"])
        ls_out = json.loads(capsys.readouterr().out)
        assert ls_out["total"] == 1
        assert ls_out["items"][0]["bundle_id"] == bid
        assert ls_out["items"][0]["has_cgmlst"] is True
        assert ls_out["items"][0]["has_skf"] is True

        # Show exported bundle with alleles
        cli_main.main(
            ["trace", "show", bid, "--home", str(home_a), "--alleles", "--json"]
        )
        show_out = json.loads(capsys.readouterr().out)
        assert show_out["verified"] is True
        assert show_out["cgmlst"]["alleles"]["L1"] == 1
        assert show_out["skf"]["kmer_size"] == 31

        # Compare Lab A bundle against Lab B via CLI (with explicit prefilter option)
        cli_main.main(
            [
                "trace",
                "compare",
                exp_out["path"],
                "--home",
                str(home_b),
                "--prefilter",
                "auto",
                "--prefilter-cgmlst-max",
                "50",
                "--json",
            ]
        )
        cmp_out = json.loads(capsys.readouterr().out)
        assert cmp_out["local_db_modified"] is False
        assert cmp_out["summary"]["prefilter"]["applied"] == "cgmlst"
        assert cmp_out["combined_matches"][0]["local_sample_id"] == "CLI_B1"
        assert cmp_out["combined_matches"][0]["snps"] == 2
        assert cmp_out["combined_matches"][0]["cgmlst_distance"] == 1

    def test_web_api_trace_export_query_download_and_multipart_compare(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(88)
        base_seq = "".join(rng.choices("ACGT", k=20000))
        alleles = {f"L{i}": i for i in range(1, 11)}

        home_a = tmp_path / "web_a"
        home_a.mkdir()
        _seed_real_ska_sample(home_a, "WEB_A1", base_seq)
        _write_cgmlst_json(home_a, "WEB_A1", "senterica_2", alleles)

        home_b = tmp_path / "web_b"
        home_b.mkdir()
        _seed_real_ska_sample(home_b, "WEB_B1", _mutate(base_seq, [5000]))
        _write_cgmlst_json(home_b, "WEB_B1", "senterica_2", alleles)

        monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
        monkeypatch.setattr(task_engine.DBOS, "cancel_workflow", lambda wid: None)

        engine_a = eng.DbosTaskEngine(home_a)
        try:
            client_a = TestClient(create_app(engine_a), base_url="http://127.0.0.1:8800")

            # Export via Web API
            r_exp = client_a.post(
                "/api/v1/trace/export/WEB_A1",
                json={"source_lab": "LAB-WEB-A", "tags": {"region": "East", "phone": "secret"}},
            )
            assert r_exp.status_code == 200, r_exp.text
            exp_body = r_exp.json()
            bid = exp_body["bundle_id"]
            assert "path" not in exp_body  # Never leak host paths via Web API
            assert exp_body["dropped_tag_keys"] == ["phone"]
            assert exp_body["download_urls"]["cgmlst"] is not None
            assert exp_body["download_urls"]["skf"] is not None

            # List & inspect exports
            r_ls = client_a.get("/api/v1/trace/exports")
            assert r_ls.status_code == 200
            assert r_ls.json()["total"] == 1

            r_show = client_a.get(f"/api/v1/trace/exports/{bid}?include_alleles=true")
            assert r_show.status_code == 200
            show_body = r_show.json()
            assert show_body["verified"] is True
            assert show_body["cgmlst"]["alleles"]["L1"] == 1
            assert show_body["skf"]["size_bytes"] > 0

            # Download bundle, cgmlst JSON, and skf binary
            r_zip = client_a.get(f"/api/v1/trace/exports/{bid}/download?part=bundle")
            assert r_zip.status_code == 200
            assert r_zip.headers["x-content-type-options"] == "nosniff"
            bundle_bytes = r_zip.content

            r_cg = client_a.get(f"/api/v1/trace/exports/{bid}/download?part=cgmlst")
            assert r_cg.status_code == 200
            assert r_cg.json()["scheme"] == "senterica_2"

            r_skf = client_a.get(f"/api/v1/trace/exports/{bid}/download?part=skf")
            assert r_skf.status_code == 200
            assert len(r_skf.content) == show_body["skf"]["size_bytes"]

            # Missing bundle -> 404; traversal -> 400/404
            assert client_a.get("/api/v1/trace/exports/trc_0000000000000000").status_code == 404
            assert client_a.get("/api/v1/trace/exports/..%2Fsecret").status_code in {400, 404}
        finally:
            eng.shutdown_dbos()

        # Upload Lab A's downloaded bundle to Lab B's Web API for ephemeral comparison
        engine_b = eng.DbosTaskEngine(home_b)
        try:
            client_b = TestClient(create_app(engine_b), base_url="http://127.0.0.1:8800")
            r_cmp = client_b.post(
                "/api/v1/trace/compare?prefilter=auto&prefilter_cgmlst_max=50",
                files={"file": ("WEB_A1.bacmap-trace.zip", bundle_bytes, "application/zip")},
            )
            assert r_cmp.status_code == 200, r_cmp.text
            cmp_body = r_cmp.json()
            assert cmp_body["ephemeral"] is True
            assert cmp_body["local_db_modified"] is False
            assert cmp_body["summary"]["prefilter"]["applied"] == "cgmlst"
            assert cmp_body["combined_matches"][0]["local_sample_id"] == "WEB_B1"
            assert cmp_body["combined_matches"][0]["snps"] == 1
            assert cmp_body["combined_matches"][0]["cgmlst_distance"] == 0
        finally:
            eng.shutdown_dbos()

    def test_mcp_trace_tools_enforce_d2_profile_and_query_exports(
        self, tmp_path: Path
    ) -> None:
        if find_ska_binary() is None:
            pytest.skip("ska2 binary not installed in this environment")

        rng = random.Random(55)
        base_seq = "".join(rng.choices("ACGT", k=20000))
        alleles = {f"L{i}": i for i in range(1, 11)}

        home = tmp_path / "mcp_lab"
        home.mkdir()
        _seed_real_ska_sample(home, "MCP_01", base_seq, run_id="r1")
        _seed_real_ska_sample(home, "MCP_02", _mutate(base_seq, [6000, 14000]), run_id="r2")
        _write_cgmlst_json(home, "MCP_01", "senterica_2", alleles)
        _write_cgmlst_json(home, "MCP_02", "senterica_2", {**alleles, "L2": 77})
        exported = export_trace_bundle(home, "MCP_01", source_lab="LAB-MCP")
        bid = exported["bundle_id"]

        # 1) Default cloud D1 profile MUST NOT expose trace tools (ADR-16).
        cloud_d1 = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "mcp:cloud")
        srv_d1 = build_server(profile=cloud_d1, home=home)
        names_d1 = {t.name for t in asyncio.run(srv_d1.list_tools())}
        assert "bacmap_trace_list_exports" not in names_d1
        assert "bacmap_trace_inspect_export" not in names_d1
        assert "bacmap_trace_compare_export" not in names_d1
        assert "bacmap_trace_snv_alerts" not in names_d1

        # 2) Local-trusted (or D2) profile exposes all 5 read/compute trace tools even in read-only mode.
        trusted = ProfileSpec(McpProfile.LOCAL_TRUSTED, DataClass.D4, "mcp:local")
        srv = build_server(profile=trusted, home=home)
        names = {t.name for t in asyncio.run(srv.list_tools())}
        for tool_name in (
            "bacmap_trace_list_exports",
            "bacmap_trace_inspect_export",
            "bacmap_trace_compare_export",
            "bacmap_trace_snv_alerts",
            "bacmap_trace_snv_neighbors",
        ):
            assert tool_name in names

        def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
            res = asyncio.run(srv.call_tool(name, args))
            return json.loads(res.content[0].text)

        listed = _call("bacmap_trace_list_exports", {"limit": 10})
        assert listed["total"] == 1
        assert listed["items"][0]["bundle_id"] == bid
        assert "path" not in listed["items"][0]

        inspected = _call(
            "bacmap_trace_inspect_export",
            {"bundle_id": bid, "include_alleles": True, "max_alleles": 5},
        )
        assert inspected["verified"] is True
        assert len(inspected["cgmlst"]["alleles"]) == 5
        assert inspected["cgmlst"]["alleles_truncated"] is True
        assert inspected["skf"]["kmer_size"] == 31

        # Traversal rejected cleanly
        bad = _call("bacmap_trace_inspect_export", {"bundle_id": "../secret"})
        assert "error" in bad

        # Ephemeral compare against local lab DB via MCP (including prefilter validation)
        compared = _call(
            "bacmap_trace_compare_export",
            {"bundle_id": bid, "prefilter": "auto", "prefilter_cgmlst_max": 50},
        )
        assert compared["ephemeral"] is True
        assert compared["local_db_modified"] is False
        assert compared["summary"]["prefilter"]["applied"] == "cgmlst"
        matched_ids = {m["local_sample_id"] for m in compared["combined_matches"]}
        assert "MCP_02" in matched_ids

        bad_pf = _call("bacmap_trace_compare_export", {"bundle_id": bid, "prefilter": "bogus"})
        assert "error" in bad_pf

        # SNV alerts & neighbors via MCP
        alerts = _call("bacmap_trace_snv_alerts", {"species_code": "SEN"})
        assert alerts["total"] == 1
        nb = _call("bacmap_trace_snv_neighbors", {"sample_id": "MCP_02"})
        assert nb["profile"]["sample_id"] == "MCP_02"
        assert nb["neighbors"][0]["neighbor_id"] == "MCP_01"
        assert nb["neighbors"][0]["snps"] == 2

        # Verify list/resolve helper confinement directly
        assert list_exported_bundles(home)[0]["bundle_id"] == bid
        assert inspect_exported_bundle(home, bid)["verified"] is True
        with pytest.raises(ValueError):
            resolve_exported_bundle(home, "../escape.zip")
