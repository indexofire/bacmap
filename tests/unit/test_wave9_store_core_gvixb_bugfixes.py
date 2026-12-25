"""Wave 9 Batch 9B — Store, Core, Reports & Gvixb regression tests (W9-S4-1..W9-S4-12)."""

from __future__ import annotations

import gzip
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# W9-S4-1 (P1): gvixb._screen_rows_or_none checks gspec/panels/{kind}.json
#               and legacy plasmid/abricate_plasmidfinder.tsv via _read_text
# ---------------------------------------------------------------------------


def test_w9_s4_1_gvixb_screen_rows_reads_panels_and_legacy_plasmid(tmp_path: Path) -> None:
    from bacmap.interfaces import gvixb

    run_root = tmp_path / "run"
    panels_dir = run_root / "S1" / "gspec" / "panels"
    panels_dir.mkdir(parents=True)
    (panels_dir / "card.json").write_text(
        json.dumps(
            {
                "schema": "gspec.report/1",
                "files": [
                    {
                        "file": "S1.fasta",
                        "hits": [
                            {
                                "sequence": "c1",
                                "start": 10,
                                "end": 100,
                                "strand": "+",
                                "gene": "blaTEM-1",
                                "identity_pct": 99.5,
                                "coverage_pct": 100.0,
                                "database": "card",
                            }
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    plasmid_dir = run_root / "S1" / "plasmid"
    plasmid_dir.mkdir(parents=True)
    (plasmid_dir / "abricate_plasmidfinder.tsv").write_text(
        "#FILE\tSEQUENCE\tSTART\tEND\tSTRAND\tGENE\tCOVERAGE\tCOVERAGE_MAP\tGAPS\t%COVERAGE\t%IDENTITY\tDATABASE\tACCESSION\tPRODUCT\tRESISTANCE\n"
        "x\tc1\t1\t200\t+\tIncFII\t1-200/200\t===\t0/0\t100.0\t99.0\tplasmidfinder\tACC1\tIncFII\t\n",
        encoding="utf-8",
    )

    scope = gvixb._Scope(root=run_root, run_id="r1", kind="run")
    card_rows = gvixb._screen_rows_or_none(scope, "S1", "card")
    assert card_rows is not None and len(card_rows) == 1
    assert card_rows[0]["GENE"] == "blaTEM-1"

    plasmid_rows = gvixb._screen_rows_or_none(scope, "S1", "plasmidfinder")
    assert plasmid_rows is not None and len(plasmid_rows) == 1
    assert plasmid_rows[0]["GENE"] == "IncFII"


# ---------------------------------------------------------------------------
# W9-S4-2 (P1): store/runs.resolve_config deep-merges config.yaml +
#               config.local.yaml + nested overrides
# ---------------------------------------------------------------------------


def test_w9_s4_2_resolve_config_merges_config_local_and_nested_dicts(tmp_path: Path) -> None:
    from bacmap.store.runs import resolve_config

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.yaml").write_text(
        "threads: 4\ntools:\n  annotation:\n    enabled: true\n    bakta:\n      min_contig_length: 1\n",
        encoding="utf-8",
    )
    (cfg_dir / "config.local.yaml").write_text(
        "threads: 12\ntools:\n  annotation:\n    bakta:\n      db: /opt/bakta\n",
        encoding="utf-8",
    )
    merged = resolve_config(
        tmp_path,
        overrides={"tools": {"annotation": {"bakta": {"skip_plot": False}}}},
    )
    assert merged["threads"] == 12
    assert merged["tools"]["annotation"]["enabled"] is True
    assert merged["tools"]["annotation"]["bakta"]["min_contig_length"] == 1
    assert merged["tools"]["annotation"]["bakta"]["db"] == "/opt/bakta"
    assert merged["tools"]["annotation"]["bakta"]["skip_plot"] is False


# ---------------------------------------------------------------------------
# W9-S4-3 (P1): snv_gate.parse_ska_distance_tsv fails closed (shared_fraction=0.0)
#               when shared/mismatch column is present but NaN
# ---------------------------------------------------------------------------


def test_w9_s4_3_ska_distance_nan_shared_fails_closed() -> None:
    from bacmap.core.analysis.snv_gate import parse_ska_distance_tsv

    tsv = (
        "Sample 1\tSample 2\tDistance\tMismatches\tMatches\n"
        "S1\tS2\t0\tNaN\tNaN\n"
    )
    rows = parse_ska_distance_tsv(tsv)
    assert len(rows) == 1
    assert rows[0]["shared_fraction"] == 0.0


# ---------------------------------------------------------------------------
# W9-S4-4 (P1): summary_amr_panel_state excludes virulence & plasmid panels
# ---------------------------------------------------------------------------


def test_w9_s4_4_summary_amr_panel_state_excludes_non_amr_panels() -> None:
    from bacmap.core.utils import summary_amr_panel_state

    amr = {
        "databases": {
            "vfdb": {"status": "ok", "hits": []},
            "victors": {"status": "ok", "hits": []},
            "plasmidfinder": {"status": "ok", "hits": []},
            "card": {"status": "failed", "error": "missing"},
        }
    }
    state = summary_amr_panel_state(amr)
    assert "vfdb" not in state["completed"]
    assert "victors" not in state["completed"]
    assert "plasmidfinder" not in state["completed"]
    assert state["completed"] == []
    assert "card" in state["failed"]


# ---------------------------------------------------------------------------
# W9-S4-5 (P1): generate_report forwards serotype into project_sample
# ---------------------------------------------------------------------------


def test_w9_s4_5_generate_report_forwards_serotype_to_project_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.core.analysis.cgmlst_types import CgmlstProfile
    from bacmap.tools._scripts import generate_report as gr

    captured: dict[str, Any] = {}

    def _fake_project(
        profile: Any, reference: Any, thresholds: Any, *, species: str = "", serotype: str = "", top_n: int = 10
    ) -> Any:
        captured["species"] = species
        captured["serotype"] = serotype
        return None

    monkeypatch.setattr(
        gr,
        "_load_reference_profiles",
        lambda _scheme: [
            CgmlstProfile(
                sample_id="R1",
                scheme="senterica_2",
                st_raw="1",
                alleles={"l1": 1},
                n_called=1,
                n_total=1,
            )
        ],
    )
    monkeypatch.setattr(gr, "load_thresholds_from_config", lambda _p, _s: {"close": 5, "possible": 15, "min_comparable_ratio": 0.8})
    monkeypatch.setattr(gr, "project_sample", _fake_project)
    monkeypatch.setattr(gr, "RESULTS_DIR", tmp_path)

    typing_dir = tmp_path / "S1" / "typing"
    typing_dir.mkdir(parents=True)
    (typing_dir / "cgmlst.tsv").write_text(
        "FILE\tSCHEME\tST\tl1\nS1\tsenterica_2\t1\t1\n",
        encoding="utf-8",
    )
    summary = {
        "steps": {
            "species": {"verdict": "Salmonella enterica"},
            "serotype": {"serotype": "Typhimurium"},
        }
    }
    gr._render_cgmlst_section("S1", summary)
    assert captured.get("serotype") == "Typhimurium"


# ---------------------------------------------------------------------------
# W9-S4-6 (P1): gvixb MST filters D4 metadata keys via allowlist
# ---------------------------------------------------------------------------


def test_w9_s4_6_gvixb_mst_strips_d4_metadata_keys() -> None:
    from bacmap.interfaces import gvixb

    node = gvixb._mst_node(
        {
            "id": "n1",
            "label": "S1",
            "meta": {
                "ST": "11",
                "province": "Zhejiang",
                "patient_name": "Alice Zhang",
                "hospital": "Secret Hospital",
                "phone": "13800138000",
            },
            "members": [
                {
                    "id": "S1",
                    "meta": {
                        "ST": "11",
                        "patient_name": "Alice Zhang",
                        "symptoms": "diarrhea",
                    },
                }
            ],
            "meta_breakdown": {
                "ST": {"11": 1},
                "patient_name": {"Alice Zhang": 1},
            },
        },
        {},
    )
    assert "patient_name" not in node.meta
    assert "hospital" not in node.meta
    assert "phone" not in node.meta
    assert node.meta.get("ST") == "11"
    assert node.meta.get("province") == "Zhejiang"
    assert node.members is not None
    assert "patient_name" not in node.members[0].meta
    assert "symptoms" not in node.members[0].meta
    assert node.meta_breakdown is not None
    assert "patient_name" not in node.meta_breakdown
    assert node.meta_breakdown.get("ST") == {"11": 1}


# ---------------------------------------------------------------------------
# W9-S4-7 (P1): gvixb._read_fasta enforces running caps on .gz FASTA &
#               _gff_annotation computes include_sequence from effective lengths
# ---------------------------------------------------------------------------


def test_w9_s4_7_gvixb_fasta_gz_running_cap_and_effective_sequence_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.interfaces import gvixb

    # Test running uncompressed cap on .fasta.gz without allocating huge memory.
    monkeypatch.setattr(gvixb, "_MAX_FASTA_BYTES", 200)
    monkeypatch.setattr(gvixb, "_MAX_ASSEMBLY_BP", 150)
    gz_path = tmp_path / "big.fasta.gz"
    with gzip.open(gz_path, "wt", encoding="ascii") as fh:
        fh.write(">c1\n")
        fh.write("ACGT" * 60 + "\n")  # 240 bp > 150 bp / 200 bytes
    with pytest.raises(ValueError, match="安全上限"):
        gvixb._read_fasta(gz_path)

    # _gff_annotation must compute include_sequence from resolved effective lengths
    # even when GFF3 omits ##sequence-region headers.
    run_root = tmp_path / "run"
    ann_dir = run_root / "S1" / "annotation" / "bakta"
    ann_dir.mkdir(parents=True)
    (ann_dir / "S1.gff3").write_text(
        "##gff-version 3\n"
        "c1\tBakta\tCDS\t1\t50\t.\t+\t0\tID=g1;locus_tag=L1;product=test\n",
        encoding="utf-8",
    )
    scope = gvixb._Scope(root=run_root, run_id="r1", kind="run")
    contig = gvixb.Contig(
        id="c1",
        name="c1",
        length=100,
        gc=50.0,
        track=gvixb.Track(window=1000, step=1000, pos=[50], gc=[50.0], skew=[0.0]),
        sequence="A" * 100,
    )
    monkeypatch.setattr(gvixb, "_MAX_SEQUENCE_PAYLOAD_BP", 50)
    _map, replicons, _feats = gvixb._gff_annotation(scope, "S1", [contig])
    assert len(replicons) == 1
    assert replicons[0].sequence is None


# ---------------------------------------------------------------------------
# W9-S4-8 (P1): generate_report & trace_bundle use unique temp names &
#               trace_bundle checks skf size before read_bytes()
# ---------------------------------------------------------------------------


def test_w9_s4_8_unique_temp_filenames_and_skf_stat_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect

    from bacmap.core.analysis import trace_bundle
    from bacmap.tools._scripts import generate_report as gr

    src_gr = inspect.getsource(gr._atomic_write_text) + inspect.getsource(gr.generate_html)
    assert "token_hex" in src_gr or "mkstemp" in src_gr

    src_tb = inspect.getsource(trace_bundle.write_trace_bundle)
    assert "token_hex" in src_tb or "mkstemp" in src_tb

    skf = tmp_path / "huge.skf"
    skf.write_bytes(b"X" * 128)
    monkeypatch.setattr(trace_bundle, "MAX_BUNDLE_UNCOMPRESSED_BYTES", 64)
    called_read_bytes = False
    orig_read_bytes = Path.read_bytes

    def _guarded_read_bytes(self: Path) -> bytes:
        nonlocal called_read_bytes
        if self == skf:
            called_read_bytes = True
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _guarded_read_bytes)
    with pytest.raises(ValueError, match="size limit"):
        trace_bundle.write_trace_bundle(
            tmp_path / "out.bacmap-trace.zip",
            trace_bundle.TraceBundleManifest(
                bundle_id="trc_0123456789abcdef",
                sample_id="S1",
                species_code="SAL",
                modalities=trace_bundle.TraceBundleModalities(
                    skf=trace_bundle.SkfModalityMeta(included=True, gate_status="ok")
                ),
            ),
            skf_path=skf,
        )
    assert not called_read_bytes


# ---------------------------------------------------------------------------
# W9-S4-9 (P2): store/pipelines hardening + PipelineNode allow_inf_nan=False
# ---------------------------------------------------------------------------


def test_w9_s4_9_pipelines_corrupt_default_symlink_and_nan_coords(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from bacmap.core.pipeline.definitions import PipelineNode
    from bacmap.store import pipelines

    pdir = pipelines.pipelines_dir(tmp_path)
    pdir.mkdir(parents=True)
    # Non-dict JSON in default.json must not crash.
    (pdir / "default.json").write_text('["not-a-dict"]', encoding="utf-8")
    assert pipelines.get_default_pipeline_name(tmp_path) == pipelines.DEFAULT_BUILTIN_PIPELINE

    # Corrupt default custom YAML falls back cleanly to default builtin.
    (pdir / "broken.yaml").write_text("name: broken\nnodes: [not-valid\n", encoding="utf-8")
    (pdir / "default.json").write_text('{"default": "broken"}', encoding="utf-8")
    defn = pipelines.get_default_pipeline(tmp_path)
    assert defn.name == pipelines.DEFAULT_BUILTIN_PIPELINE

    # Symlink & uppercase-mismatch filename skipped by list_pipelines().
    outside = tmp_path / "outside.yaml"
    outside.write_text(
        pipelines.pipeline_to_yaml(
            pipelines.BUILTIN_PIPELINES[pipelines.DEFAULT_BUILTIN_PIPELINE]
        ),
        encoding="utf-8",
    )
    (pdir / "sym_leak.yaml").symlink_to(outside)
    (pdir / "UpperCase.yaml").write_text(
        pipelines.pipeline_to_yaml(
            pipelines.BUILTIN_PIPELINES[pipelines.DEFAULT_BUILTIN_PIPELINE]
        ),
        encoding="utf-8",
    )
    names = {row["name"] for row in pipelines.list_pipelines(tmp_path)}
    assert "sym_leak" not in names
    assert "uppercase" not in names

    with pytest.raises(ValidationError):
        PipelineNode(id="n1", module="qc", x=float("nan"), y=0.0)


# ---------------------------------------------------------------------------
# W9-S4-10 (P2): generate_report handles None/non-numeric metrics gracefully
# ---------------------------------------------------------------------------


def test_w9_s4_10_generate_report_handles_none_metrics_and_distances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bacmap.core.verify import nli_reflector
    from bacmap.tools._scripts import generate_report as gr

    out_snp = tmp_path / "snp.html"
    gr.generate_cohort_html(
        {
            "tree_newick": "",
            "n_snp_sites": None,
            "n_samples": 2,
            "missing_rate": None,
            "samples": ["A", "B"],
            "pairwise_distances": {"A|B": None},
        },
        out_snp,
    )
    assert out_snp.is_file()

    out_cg = tmp_path / "cg.html"
    gr.generate_cgmlst_cohort_html(
        {
            "tree_newick": "",
            "scheme": "senterica_2",
            "n_loci": None,
            "n_samples": 2,
            "missing_rate": None,
            "samples": ["A", "B"],
            "allele_distances": {"A|B": None, "B|C": "bad"},
        },
        out_cg,
    )
    assert out_cg.is_file()

    monkeypatch.setattr(
        nli_reflector,
        "latest_review_flag",
        lambda _db, _sid: {
            "interpretation_text": "AI summary",
            "contradiction_rate": None,
            "needs_human_review": False,
            "contradicted_claims": [],
        },
    )
    html_ai = gr._render_nli_section("S1")
    assert "AI 解读" in html_ai


# ---------------------------------------------------------------------------
# W9-S4-11 (P2): nli_reflector.latest_review_flag works on paths with # and ?
# ---------------------------------------------------------------------------


def test_w9_s4_11_nli_reflector_handles_hash_and_question_in_db_path(tmp_path: Path) -> None:
    from bacmap.core.verify.nli_reflector import latest_review_flag

    weird_dir = tmp_path / "lab#1?v=2"
    weird_dir.mkdir(parents=True)
    db = weird_dir / "gom.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE genome_objects (object_id TEXT, object_type TEXT, strain_id TEXT, version INTEGER)"
        )
        conn.execute(
            "CREATE TABLE events (object_id TEXT, event_type TEXT, timestamp TEXT, event_payload TEXT)"
        )
        conn.execute("INSERT INTO genome_objects VALUES ('obj1', 'analysis', 'S1', 1)")
        conn.execute(
            "INSERT INTO events VALUES ('obj1', 'nli_reflected', '2026-01-01T00:00:00+00:00', ?)",
            (json.dumps({"needs_review": False, "contradiction_rate": 0.0}),),
        )
    flag = latest_review_flag(db, "S1")
    assert flag is not None
    assert flag["needs_review"] is False


# ---------------------------------------------------------------------------
# W9-S4-12 (P2): fastq_probe catches truncated gzip EOFError/zlib.error and
#                strips CRLF (\r\n) from read lengths
# ---------------------------------------------------------------------------


def test_w9_s4_12_fastq_probe_crlf_and_truncated_gz(tmp_path: Path) -> None:
    from bacmap.core.fastq_probe import detect_directory, probe_file

    crlf_fq = tmp_path / "reads_crlf.fastq"
    crlf_fq.write_bytes(b"@r1\r\nACGTACGTAC\r\n+\r\nIIIIIIIIII\r\n")
    probe = probe_file(crlf_fq, sample_reads=10)
    assert probe.median_len == 10  # not 11 with '\r'

    # Truncated gzip beside a valid fastq must not crash detect_directory().
    good_gz = tmp_path / "good.fastq.gz"
    raw_valid = gzip.compress(b"@r1\n" + (b"A" * 150) + b"\n+\n" + (b"I" * 150) + b"\n")
    good_gz.write_bytes(raw_valid)
    trunc_gz = tmp_path / "truncated.fastq.gz"
    trunc_gz.write_bytes(raw_valid[:-6])  # triggers EOFError/zlib.error

    result = detect_directory(tmp_path, sample_reads=10)
    assert result["n_files"] >= 1
