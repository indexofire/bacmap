"""Wave 5 Batch 5C regression tests: Core Analysis, Verify, Config & Workflow Scripts."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from bacmap.core.analysis.gspec_typing import ecoh_serotype_summary
from bacmap.core.annotation_parse import parse_bakta
from bacmap.core.engine.read_mapper import ReadMapper, _sniff_read_type
from bacmap.core.fastq_probe import detect_directory
from bacmap.core.pathogen_registry import load_registry
from bacmap.core.summary_schema import SummaryView
from bacmap.core.tool_selection_validate import GmlstScheme, scheme_matches_species
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.core.verify.nli_reflector import extract_facts, reflect
from bacmap.core.verify.nli_types import StrainFacts
from bacmap.workflow.config_validation import ConfigError, validate_workflow_config
from bacmap.workflow.progress import parse_gspec_typing, parse_mlst, parse_screen
from bacmap.workflow.scripts.gside_species import _is_identified
from bacmap.workflow.scripts.run_recombination import _gubbins_version
from bacmap.workflow.scripts.verify_reference_accessions import verify as verify_accessions

# ---------------------------------------------------------------------------
# W5-S3-1 (P0): DeterministicVerifier detects CARD-named critical AMR genes
# ---------------------------------------------------------------------------


def test_w5_s3_1_deterministic_verifier_flags_card_named_carbapenemases_and_esbls() -> None:
    res = DeterministicVerifier().verify_amr_genes(
        ["NDM-1", "KPC-2", "OXA-48", "VIM-1", "IMP-4", "CTX-M-15"]
    )
    assert res.details.get("critical_resistance") is True
    assert set(res.details.get("critical_genes", [])) == {
        "NDM-1",
        "KPC-2",
        "OXA-48",
        "VIM-1",
        "IMP-4",
        "CTX-M-15",
    }
    # Ensure non-beta-lactamase genes like impA / vimA are NOT false positives
    benign = DeterministicVerifier().verify_amr_genes(["impA", "vimA", "tet(A)"])
    assert benign.details.get("critical_resistance") is not True


# ---------------------------------------------------------------------------
# W5-S3-2 (P1): nli_reflector O:H/O:K serotypes & N/A serotype stripping
# ---------------------------------------------------------------------------


def test_w5_s3_2_nli_reflector_handles_colon_serotypes_and_strips_na_placeholder() -> None:
    facts = StrainFacts("S1", "E. coli", "11", "O157:H7", (), (), ())
    res = reflect("The isolate is E. coli serotype O157:H7.", facts)
    assert res.contradicted_count == 0
    assert res.needs_human_review is False

    facts_vp = StrainFacts("S2", "Vibrio parahaemolyticus", "3", "O3:K6", (), (), ())
    res_vp = reflect("该菌株血清型为 O3:K6。", facts_vp)
    assert res_vp.contradicted_count == 0
    assert res_vp.needs_human_review is False

    na_facts = extract_facts(
        {"steps": {"species": {"species": "E. coli"}, "serotype": {"value": "N/A"}}},
        "S1",
    )
    assert na_facts.serotype == ""


# ---------------------------------------------------------------------------
# W5-S3-3 (P1): nli_reflector CARD hallucinations & mixed neutral+negated backfill
# ---------------------------------------------------------------------------


def test_w5_s3_3_nli_reflector_catches_card_hallucinations_and_mixed_negated_backfill() -> None:
    facts = StrainFacts("S1", "E. coli", "11", "", (), ("invA",), ())
    r1 = reflect("The isolate carries NDM-1, KPC-2, and CTX-M-15.", facts)
    assert r1.contradicted_count == 3
    assert r1.needs_human_review is True

    r2 = reflect("关于 invA，该菌株未检出 invA。", facts)
    assert r2.contradicted_count == 1
    assert r2.needs_human_review is True


# ---------------------------------------------------------------------------
# W5-S3-4 (P1): gside_species._is_identified rejects Mixed/Unknown & non-verdicts
# ---------------------------------------------------------------------------


def test_w5_s3_4_gside_is_identified_rejects_mixed_unknown_and_non_verdicts() -> None:
    assert _is_identified("Mixed/Unknown") is False
    assert _is_identified("Unclassified bacterium") is False
    assert _is_identified("not_salmonella") is False
    assert _is_identified("No hit") is False
    assert _is_identified("Bacillus subtilis") is True
    assert _is_identified("Salmonella_enterica") is True


# ---------------------------------------------------------------------------
# W5-S3-5 (P1): workflow/progress.py parses real gmlst/gspec artifact schemas
# ---------------------------------------------------------------------------


def test_w5_s3_5_workflow_progress_parses_real_gmlst_and_gspec_schemas(
    tmp_path: Path,
) -> None:
    p1 = tmp_path / "mlst.json"
    p1.write_text(
        json.dumps(
            {
                "schema_version": "gmlst-typing-v1",
                "data": [{"sample_id": "S1", "scheme": "senterica_1", "st": "11"}],
            }
        ),
        encoding="utf-8",
    )
    assert parse_mlst(p1) == {"st": "11", "scheme": "senterica_1"}

    p2 = tmp_path / "vfdb.json"
    p2.write_text(
        json.dumps(
            {
                "schema": "gspec.report/1",
                "files": [{"file": "S1.fa", "hits": [{"gene": "invA"}, {"gene": "spvB"}]}],
            }
        ),
        encoding="utf-8",
    )
    assert parse_screen(p2) == {"hits": 2}

    p3 = tmp_path / "typing.json"
    p3.write_text(
        json.dumps(
            {
                "status": "ran",
                "databases": {
                    "sen_sero": {
                        "status": "ran",
                        "schemes": {"serotype": "Typhimurium"},
                        "genes": ["fliC"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert parse_gspec_typing(p3).get("serotype") == "Typhimurium"


# ---------------------------------------------------------------------------
# W5-S3-6 (P1): SummaryView.from_payload inf/nan & GOM envelope unwrapping
# ---------------------------------------------------------------------------


def test_w5_s3_6_summary_view_handles_inf_nan_and_gom_envelope_fields() -> None:
    view = SummaryView.from_payload(
        {"steps": {"assembly": {"contigs": "inf", "gc_pct": "nan", "genome_size": "-inf"}}}
    )
    assert view.contig_count is None
    assert view.gc_percent is None
    assert view.genome_size is None

    env = {
        "summary": {
            "sample": "S1",
            "species": "Salmonella enterica",
            "serotype": "Typhimurium",
            "mlst": {"st": "11"},
        }
    }
    v2 = SummaryView.from_payload(env)
    assert v2.species_name == "Salmonella enterica"
    assert v2.serotype == "Typhimurium"
    assert v2.mlst_st == "11"


# ---------------------------------------------------------------------------
# W5-S3-7 (P1): scheme_matches_species works for multi-label species VCH/MPN/SHI
# ---------------------------------------------------------------------------


def test_w5_s3_7_scheme_matches_species_handles_multi_label_species() -> None:
    reg = load_registry()
    vch = GmlstScheme(name="vcholerae", organism="Vibrio cholerae", scheme_type="mlst")
    mpn = GmlstScheme(name="mpneumoniae", organism="Mycoplasma pneumoniae", scheme_type="mlst")
    shi = GmlstScheme(name="shigella", organism="Shigella", scheme_type="mlst")
    assert scheme_matches_species(vch, list(reg.pathogens["VCH"].gside_labels)) is True
    assert scheme_matches_species(mpn, list(reg.pathogens["MPN"].gside_labels)) is True
    assert scheme_matches_species(shi, list(reg.pathogens["SHI"].gside_labels)) is True


# ---------------------------------------------------------------------------
# W5-S3-8 (P1): DeterministicVerifier.verify_mlst rejects negative/zero/unicode STs
# ---------------------------------------------------------------------------


def test_w5_s3_8_verify_mlst_rejects_negative_zero_and_unicode_digit_sts() -> None:
    alleles = {loc: "1" for loc in ("aroC", "dnaN", "hemD", "hisD", "purE", "sucA", "thrA")}
    verifier = DeterministicVerifier()
    for bad in ("-1", "---42", "0", "\xb2"):
        assert verifier.verify_mlst(bad, alleles).passed is False


# ---------------------------------------------------------------------------
# W5-S3-9 (P2): workflow/config_validation._number rejects float("inf")
# ---------------------------------------------------------------------------


def test_w5_s3_9_workflow_config_validation_rejects_infinity() -> None:
    with pytest.raises(ConfigError):
        validate_workflow_config({"tools": {"spades": {"cov_cutoff": float("inf")}}})
    with pytest.raises(ConfigError):
        validate_workflow_config({"tools": {"blastn": {"evalue": float("-inf")}}})


# ---------------------------------------------------------------------------
# W5-S3-10 (P2): fastq_probe handles uppercase .FASTQ.GZ
# ---------------------------------------------------------------------------


def test_w5_s3_10_fastq_probe_handles_uppercase_gz_extension(tmp_path: Path) -> None:
    gz_path = tmp_path / "SAMPLE.FASTQ.GZ"
    with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
        for i in range(60):
            fh.write(f"@r{i}\n" + "A" * 150 + "\n+\n" + "I" * 150 + "\n")
    assert detect_directory(tmp_path)["platform"] == "illumina"


# ---------------------------------------------------------------------------
# W5-S3-11 (P2): read_mapper._sniff_read_type fallback & gzipped/uppercase FASTA
# ---------------------------------------------------------------------------


def test_w5_s3_11_read_mapper_handles_truncated_gz_and_gzipped_fasta(tmp_path: Path) -> None:
    raw = gzip.compress(b"@r1\n" + b"A" * 200 + b"\n+\n" + b"I" * 200 + b"\n")
    bad = tmp_path / "trunc.fastq.gz"
    bad.write_bytes(raw[: len(raw) // 2])
    assert _sniff_read_type([str(bad)]) == "short"

    assert ReadMapper._select([str(tmp_path / "CONTIGS.FASTA.GZ")]) == "minimap2"


# ---------------------------------------------------------------------------
# W5-S3-12 (P2): ecoh_serotype_summary combines o_type/h_type when oh_serotype absent
# ---------------------------------------------------------------------------


def test_w5_s3_12_ecoh_serotype_summary_combines_o_and_h_types() -> None:
    out = ecoh_serotype_summary({"status": "ran", "schemes": {"o_type": "O157", "h_type": "H7"}})
    assert out is not None
    assert out["serotype"] == "O157:H7"


# ---------------------------------------------------------------------------
# W5-S3-13 (P2 extras): gubbins whitespace stdout, bakta non-finite, empty organism
# ---------------------------------------------------------------------------


def test_w5_s3_13_recombination_bakta_and_accession_verify_edge_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeProc:
        stdout = "\n   \n"
        stderr = "gubbins 3.3.0\n"

    import bacmap.workflow.scripts.run_recombination as rec_mod

    monkeypatch.setattr(rec_mod.subprocess, "run", lambda *a, **k: _FakeProc())
    assert _gubbins_version("run_gubbins.py") == "gubbins 3.3.0"

    parsed = parse_bakta(
        {
            "stats": {"coding_density": float("nan")},
            "features": [
                {
                    "type": "cds",
                    "gene": "invA",
                    "product": "invasion protein",
                    "identity": float("inf"),
                }
            ],
        }
    )
    assert parsed["stats"]["coding_density"] is None
    assert parsed["features"][0]["identity"] is None

    import bacmap.workflow.scripts.verify_reference_accessions as acc_mod

    monkeypatch.setattr(acc_mod, "_title", lambda *_a, **_k: "Anything")
    res = verify_accessions(
        {"genomes": {"g1": {"organism": "", "accessions": ["NC_000001.1"]}}},
        email=None,
        timeout=5,
    )
    assert res[0]["status"] == "mismatch"
