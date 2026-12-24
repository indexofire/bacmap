"""Wave 4 Batch 4C regression tests: report HTML/CDN, theme CSS/zip bounds, gvixb, wetlab NaN & CAS.

Strict Red -> Fix -> Green tests covering 7 confirmed defects from Wave 4 Subagent 5.
"""

from __future__ import annotations

import gzip
import io
import json
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from bacmap.application.errors import ValidationFailed
from bacmap.application.theme_css import MAX_CSS_BYTES, validate_theme_css
from bacmap.application.themes import ThemeService
from bacmap.interfaces import gvixb
from bacmap.interfaces.web.auth import Principal
from bacmap.interfaces.web.imports import build_import_routes
from bacmap.interfaces.web.wetlab import (
    DataBody,
    _validate_proposal_bounds,
    build_wetlab_routes,
)
from bacmap.store.import_jobs import ImportJobService
from bacmap.store.isolates import IsolateService
from bacmap.store.lab_results import LabResultService
from bacmap.store.library_metadata import LibraryMetadataService
from bacmap.store.specimen_metadata import SpecimenMetadataService
from bacmap.store.specimens import SpecimenService
from bacmap.store.strain_metadata import StrainMetadataService
from bacmap.store.users import Role, UserService
from bacmap.tasks.engine.dbos_engine import _validate_record_cas
from bacmap.tasks.records import parse_record
from bacmap.tools._scripts import generate_report


def test_w4_s5_1_report_html_escapes_gc_pai_verdict_distances_and_js_str(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report HTML renderers must escape top_contigs.gc, PAI verdict, cohort fields, and _js_str."""
    quast_html = generate_report._render_quast_section(
        "",
        {
            "top_contigs": [
                {"name": "c1", "length": 1000, "gc": "<img src=x onerror=alert(1)>"}
            ]
        },
    )
    assert "<img src=x" not in quast_html
    assert "&lt;img src=x" in quast_html

    monkeypatch.setattr(generate_report, "RESULTS_DIR", tmp_path)
    pai_file = tmp_path / "S1" / "gspec" / "vpa_pai_screen.json"
    pai_file.parent.mkdir(parents=True)
    pai_file.write_text(
        json.dumps(
            {
                "files": [
                    {
                        "loci": [
                            {
                                "label": "VPAI-1",
                                "coverage_pct": 100.0,
                                "identity_pct": 99.5,
                                "genes": [
                                    {
                                        "gene_id": "g1",
                                        "verdict": "</title><script>alert(1)</script>",
                                    }
                                ],
                            }
                        ]
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    pai_html = generate_report._render_pai_section("S1", {})
    assert "</title><script>" not in pai_html
    assert "&lt;/title&gt;&lt;script&gt;" in pai_html

    js_lit = generate_report._js_str("a<!--b</script><script>&")
    assert "<" not in js_lit
    assert ">" not in js_lit
    assert "&" not in js_lit
    assert "\\u003c" in js_lit

    out_cohort = tmp_path / "cohort.html"
    generate_report.generate_cohort_html(
        {
            "tree_newick": "(A:1,B:1);",
            "n_snp_sites": 10,
            "n_samples": "<b>2</b>",
            "missing_rate": 0.0,
            "samples": ["A", "B"],
            "pairwise_distances": {"A|B": 3},
        },
        out_cohort,
    )
    cohort_text = out_cohort.read_text(encoding="utf-8")
    assert "<b>2</b>" not in cohort_text
    assert "&lt;b&gt;2&lt;/b&gt;" in cohort_text


def test_w4_s5_2_cohort_reports_contain_no_external_cdn_tags(tmp_path: Path) -> None:
    """SNP and cgMLST cohort reports must be self-contained with zero external CDN tags (ADR-16)."""
    snp_out = tmp_path / "snp_cohort.html"
    generate_report.generate_cohort_html(
        {
            "tree_newick": "(S1:0.01,S2:0.02);",
            "n_snp_sites": 42,
            "n_samples": 2,
            "missing_rate": 0.01,
            "samples": ["S1", "S2"],
            "pairwise_distances": {"S1|S2": 5},
        },
        snp_out,
    )
    cg_out = tmp_path / "cgmlst_cohort.html"
    generate_report.generate_cgmlst_cohort_html(
        {
            "tree_newick": "(S1:1,S2:1);",
            "scheme": "salmonella",
            "n_loci": 3000,
            "n_samples": 2,
            "missing_rate": 0.0,
            "samples": ["S1", "S2"],
            "allele_distances": {"S1|S2": 2},
            "group": "salmonella",
            "organism": "Salmonella",
        },
        cg_out,
    )
    for path in (snp_out, cg_out):
        text = path.read_text(encoding="utf-8")
        assert "d3js.org" not in text
        assert "raw.githack.com" not in text
        assert 'src="http' not in text
        assert 'href="http' not in text
        assert 'class="fallback-tree"' in text


def test_w4_s5_3_theme_css_rejects_bad_property_names_padded_urls_src_and_error_tokens() -> None:
    """Theme CSS validator must block forbidden property names, padded URLs, src()/image(), and error tokens."""
    bad_cases = [
        ':root[data-theme="ocean"] { behavior: url(#x); }',
        ':root[data-theme="ocean"] { -moz-binding: none; }',
        ':root[data-theme="ocean"] { --u: " https://evil.example/a"; }',
        ':root[data-theme="ocean"] { background: src("https://evil.example/x.png"); }',
        ':root[data-theme="ocean"] { background: image("https://evil.example/x.png"); }',
        ':root[data-theme="ocean"] { background: -webkit-cross-fade("https://evil.example/a.png", "data:image/gif;base64,AA", 50%); }',
        ':root[data-theme="ocean"] { --a: "unclosed\n; color: red; }',
    ]
    for css in bad_cases:
        with pytest.raises(ValidationFailed):
            validate_theme_css(css, "ocean")


def test_w4_s5_b1_theme_install_enforces_streaming_byte_bound_against_spoofed_zip_header(
    tmp_path: Path,
) -> None:
    """ThemeService.install must enforce streaming decompression byte bounds even when ZipInfo.file_size is spoofed."""
    manifest = {
        "schema": "bacmap.theme/1",
        "id": "ocean",
        "name": "Ocean",
    }
    big_css = ':root[data-theme="ocean"] { color: #111; }\n' + ("/* " + ("a" * 1000) + " */\n") * (
        (MAX_CSS_BYTES // 1000) + 50
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("theme.json", json.dumps(manifest))
        z.writestr("theme.css", big_css)
    raw = bytearray(buf.getvalue())

    # Spoof the 4-byte uncompressed size field in BOTH local file header & central directory for theme.css
    with zipfile.ZipFile(io.BytesIO(raw), "r") as z:
        css_info = z.getinfo("theme.css")
        real_size = css_info.file_size
        local_off = css_info.header_offset
    assert real_size > MAX_CSS_BYTES
    # Local file header uncompressed size sits at offset + 22
    raw[local_off + 22 : local_off + 26] = struct.pack("<I", 100)
    # Central directory header for theme.css: locate signature PK\x01\x02 followed by filename theme.css
    cd_marker = b"PK\x01\x02"
    pos = raw.find(cd_marker)
    patched_cd = False
    while pos != -1:
        fname_len = struct.unpack("<H", raw[pos + 28 : pos + 30])[0]
        fname = raw[pos + 46 : pos + 46 + fname_len]
        if fname == b"theme.css":
            raw[pos + 24 : pos + 28] = struct.pack("<I", 100)
            patched_cd = True
            break
        pos = raw.find(cd_marker, pos + 4)
    assert patched_cd

    svc = ThemeService(tmp_path)
    # Spoofed-header zip must be cleanly rejected with ValidationFailed
    with pytest.raises(ValidationFailed):
        svc.install(bytes(raw))

    # Streaming _read_bounded enforces byte limit regardless of ZipInfo.file_size
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("theme.json", json.dumps(manifest))
        z.writestr("theme.css", ':root[data-theme="ocean"] { color: #111; }\n' + ("/* x */\n" * 600))
    with zipfile.ZipFile(io.BytesIO(buf2.getvalue()), "r") as z, pytest.raises(
        ValidationFailed, match=r"too large|size"
    ):
        ThemeService._read_bounded(z, "theme.css", 1024, "theme.css")

    # Symlink entry in theme zip must be rejected
    import stat as stat_mod

    buf3 = io.BytesIO()
    with zipfile.ZipFile(buf3, "w") as z:
        z.writestr("theme.json", json.dumps(manifest))
        info = zipfile.ZipInfo("theme.css")
        info.create_system = 3
        info.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
        z.writestr(info, "/etc/passwd")
    with pytest.raises(ValidationFailed, match=r"non-regular"):
        svc.install(buf3.getvalue())


def test_w4_s5_4_and_5_gvixb_malformed_inputs_raise_value_error_and_gz_annotation_status(
    tmp_path: Path,
) -> None:
    """gvixb must turn malformed FASTA/screen/MST inputs into ValueError and read annotation.json.gz."""
    # 1. Bare '>' FASTA header -> ValueError (not IndexError)
    bad_fa = tmp_path / "bad.fasta"
    bad_fa.write_text(">\nACGT\n", encoding="utf-8")
    with pytest.raises(ValueError):
        gvixb._read_fasta(bad_fa)

    # 2. _optional_int / _optional_float_value reject bool and non-finite floats
    assert gvixb._optional_int(True) is None
    assert gvixb._optional_int(float("inf")) is None
    assert gvixb._optional_float_value(True) is None
    assert gvixb._optional_float_value(float("nan")) is None

    # 3. Missing START in screen features -> ValueError (not KeyError)
    sample_root = tmp_path / "results" / "S1"
    (sample_root / "assembly").mkdir(parents=True)
    (sample_root / "amr").mkdir(parents=True)
    (sample_root / "annotation").mkdir(parents=True)
    (sample_root / "assembly" / "S1.fasta").write_text(">c1\nACGTACGTACGT\n", encoding="utf-8")
    scope = gvixb._Scope(sample_root, None, "latest")
    contigs = gvixb._read_fasta(sample_root / "assembly" / "S1.fasta")
    with (
        patch.object(
            gvixb,
            "_screen_rows",
            side_effect=lambda _s, _sid, kind: (
                [{"SEQUENCE": "c1", "END": "10"}] if kind == "card" else []
            ),
        ),
        pytest.raises(ValueError),
    ):
        gvixb._screen_features(scope, "S1", contigs)

    # 4. Cold-compacted annotation.json.gz -> annotation_status == "ok"
    with gzip.open(sample_root / "annotation" / "annotation.json.gz", "wt", encoding="utf-8") as fh:
        json.dump({"status": "ok"}, fh)
    asm_payload = gvixb._assembly_payload(scope, "S1")
    assert asm_payload.annotation_status == "ok"

    # 5. Malformed MST inputs -> ValueError (not KeyError/TypeError/ValidationError)
    run_root = tmp_path / "results" / "runs" / "task1"
    mst_dir = run_root / "cgmlst" / "sal"
    mst_dir.mkdir(parents=True)
    fake_engine: Any = SimpleNamespace(home=tmp_path)

    for bad_mst, bad_summary in (
        ({"nodes": [{"id": "n1"}], "edges": [{"source": "n1", "target": "n1"}]}, {}),
        ({"nodes": [{"id": "n1"}], "edges": [{"source": "n1", "target": "n1", "weight": -1}]}, {}),
        ({"nodes": [{"id": "n1", "meta": "not-a-dict"}], "edges": []}, {}),
        ({"nodes": [{"id": "n1"}], "edges": [{"source": "n1", "target": "n1", "weight": True}]}, {}),
    ):
        (mst_dir / "mst_payload.json").write_text(json.dumps(bad_mst), encoding="utf-8")
        (mst_dir / "cgmlst_summary.json").write_text(json.dumps(bad_summary), encoding="utf-8")
        with (
            patch.object(
                gvixb,
                "_run_scope",
                return_value=(gvixb._Scope(run_root, "run1", "run"), {"strain_ids": []}),
            ),
            pytest.raises(ValueError),
        ):
            gvixb.mst_payload(fake_engine, "run1", "sal")

    # Null samples in cgmlst_summary.json must degrade to [] instead of TypeError
    (mst_dir / "mst_payload.json").write_text(
        json.dumps({"nodes": [{"id": "n1"}], "edges": []}), encoding="utf-8"
    )
    (mst_dir / "cgmlst_summary.json").write_text(
        json.dumps({"samples": None}), encoding="utf-8"
    )
    with patch.object(
        gvixb,
        "_run_scope",
        return_value=(gvixb._Scope(run_root, "run1", "run"), {"strain_ids": []}),
    ):
        ok_mst = gvixb.mst_payload(fake_engine, "run1", "sal")
    assert ok_mst.samples == []


def test_w4_s5_6_wetlab_and_stores_reject_nan_and_infinity(tmp_path: Path) -> None:
    """Wetlab API, record models, and all 5 wetlab SQLite stores must reject NaN/Infinity."""
    with pytest.raises(ValueError):
        DataBody(data={"mic": float("nan")})
    with pytest.raises(ValueError):
        _validate_proposal_bounds({"x": float("inf")})
    with pytest.raises(ValueError):
        parse_record({"kind": "metadata", "strain_id": "S1", "extra": {"x": float("nan")}})

    db = tmp_path / "data" / "bacmap.sqlite"
    with SpecimenService(db) as sp:
        sp.ensure("SP1")
    with IsolateService(db) as iso:
        iso.ensure("ISO1", specimen_id="SP1")
    tsv = tmp_path / "workflows" / "bacmap" / "config" / "samples.tsv"
    tsv.parent.mkdir(parents=True, exist_ok=True)
    tsv.write_text("sample\tspecimen\tisolate\nLIB1\tSP1\tISO1\n", encoding="utf-8")

    with SpecimenMetadataService(db) as svc, pytest.raises(ValueError):
        svc.upsert("SP1", {"temp": float("nan")})
    with StrainMetadataService(db) as svc, pytest.raises(ValueError):
        svc.upsert("ISO1", {"extra_val": float("inf")})
    with LibraryMetadataService(db) as svc, pytest.raises(ValueError):
        svc.upsert("LIB1", {"depth": float("nan")})
    with LabResultService(db) as svc, pytest.raises(ValueError):
        svc.add("ISO1", "MIC", "meropenem", "4", extra={"val": float("nan")})
    with ImportJobService(db) as svc, pytest.raises(ValueError):
        svc.create(
            job_id="job_nan",
            filename="f.csv",
            file_sha256="a" * 64,
            file_path=None,
            created_by="alice",
            sheet_args={},
            summary={"bad": float("nan")},
            errors=[],
        )


def test_w4_s5_7_wetlab_proposals_specimen_assign_member_cas_and_multiple_lab_result_proposals(
    tmp_path: Path,
) -> None:
    """Multiple lab_result proposals on one target must succeed; lab_result & specimen_assign CAS must enforce existence & member versions."""
    db = tmp_path / "data" / "bacmap.sqlite"
    with UserService(db) as users:
        users.create("alice", "Pass12345!", role=Role.USER)
        users.create("bob", "Pass12345!", role=Role.ANALYST)
    with SpecimenService(db) as sp:
        sp.ensure("SP1", owner_user_id="alice")
        sp.ensure("SP2", owner_user_id="alice")
    with IsolateService(db) as iso:
        iso.ensure("ISO1", specimen_id="SP1", owner_user_id="alice")
        iso.ensure("ISO2", specimen_id="SP2", owner_user_id="alice")

    submitted_tasks: list[dict[str, Any]] = []

    class _FakeEngine:
        def __init__(self, home: Path) -> None:
            self.home = home
            self.db = home / "tasks.sqlite"

        def submit(
            self,
            task_type: Any,
            params: dict[str, Any],
            submitted_by: str,
            *,
            task_id: Any = None,
        ) -> str:
            submitted_tasks.append({"type": task_type, "params": dict(params), "by": submitted_by})
            return str(task_id or "task-1")

        def get_task(self, tid: Any) -> dict[str, Any]:
            return {"task_id": str(tid), "state": "pending"}

    engine: Any = _FakeEngine(tmp_path)
    app = FastAPI()
    router = APIRouter(prefix="/api/v1")
    build_wetlab_routes(router, engine)
    build_import_routes(router, engine)
    app.include_router(router)

    current_principal = [Principal(user_id="u_alice", username="alice", role=Role.USER, auth_method="session")]
    client = TestClient(app)

    def _p(*_args: Any, **_kw: Any) -> Principal:
        return current_principal[0]

    with (
        patch("bacmap.interfaces.web.wetlab.verify_csrf", return_value=True),
        patch("bacmap.interfaces.web.imports.verify_csrf", return_value=True),
        patch("bacmap.interfaces.web.wetlab.principal_of", side_effect=_p),
        patch("bacmap.interfaces.web.wetlab.require_permission", side_effect=_p),
        patch("bacmap.interfaces.web.imports.require_permission", side_effect=_p),
        patch("bacmap.interfaces.web.imports.actor", side_effect=lambda _r, _d="web": current_principal[0].username),
    ):
        # 1. Two distinct lab_result proposals on the same isolate ISO1 must BOTH succeed (no 409)
        r1 = client.post(
            "/api/v1/wetlab/proposals",
            json={
                "params": {
                    "kind": "lab_result",
                    "strain_id": "ISO1",
                    "category": "AST",
                    "test_name": "meropenem",
                    "result": "R",
                }
            },
        )
        assert r1.status_code == 200, r1.text
        r2 = client.post(
            "/api/v1/wetlab/proposals",
            json={
                "params": {
                    "kind": "lab_result",
                    "strain_id": "ISO1",
                    "category": "AST",
                    "test_name": "imipenem",
                    "result": "S",
                }
            },
        )
        assert r2.status_code == 200, r2.text
        lab_job_id = r1.json()["job_id"]

        # 2. SpecimenAssign proposal for SP1 <- [ISO2]: mutating ISO2 (member!) before approval must trigger 409!
        ra = client.post(
            "/api/v1/wetlab/proposals",
            json={
                "params": {
                    "kind": "specimen_assign",
                    "specimen_id": "SP1",
                    "isolates": ["ISO2"],
                    "datasets": [],
                }
            },
        )
        assert ra.status_code == 200, ra.text
        assign_job_id = ra.json()["job_id"]

        # Mutate ISO2 (member) while SP1 itself is untouched
        with StrainMetadataService(db) as sm:
            sm.upsert("ISO2", {"province": "ZJ"})

        current_principal[0] = Principal(user_id="u_bob", username="bob", role=Role.ANALYST, auth_method="session")
        r_approve_stale = client.post(f"/api/v1/imports/{assign_job_id}/approve")
        assert r_approve_stale.status_code == 409

        # Submit a fresh SpecimenAssign proposal and approve it -> must attach expected_member_targets!
        current_principal[0] = Principal(user_id="u_alice", username="alice", role=Role.USER, auth_method="session")
        with ImportJobService(db) as jsvc:
            jsvc.mark_reviewed(assign_job_id, status="rejected", reviewed_by="bob", note="stale")
        ra2 = client.post(
            "/api/v1/wetlab/proposals",
            json={
                "params": {
                    "kind": "specimen_assign",
                    "specimen_id": "SP1",
                    "isolates": ["ISO2"],
                    "datasets": [],
                }
            },
        )
        assert ra2.status_code == 200, ra2.text
        assign_job_2 = ra2.json()["job_id"]

        current_principal[0] = Principal(user_id="u_bob", username="bob", role=Role.ANALYST, auth_method="session")
        r_ok = client.post(f"/api/v1/imports/{assign_job_2}/approve")
        assert r_ok.status_code == 200, r_ok.text
        assign_params = submitted_tasks[-1]["params"]
        assert "expected_member_targets" in assign_params

        # Now mutate ISO2 AFTER approval -> _validate_record_cas must reject execution!
        with StrainMetadataService(db) as sm:
            sm.upsert("ISO2", {"province": "SH"})
        with pytest.raises(ValueError, match=r"changed since approval|member"):
            _validate_record_cas(tmp_path, assign_params)

        # 3. Approve lab_result proposal, then delete ISO1 before execution -> _validate_record_cas must reject!
        r_lab_ok = client.post(f"/api/v1/imports/{lab_job_id}/approve")
        assert r_lab_ok.status_code == 200, r_lab_ok.text
        lab_params = submitted_tasks[-1]["params"]
        with IsolateService(db) as iso:
            iso.delete("ISO1", force=True)
        with pytest.raises(ValueError, match=r"exist|changed"):
            _validate_record_cas(tmp_path, lab_params)
