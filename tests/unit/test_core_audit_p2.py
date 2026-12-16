"""Regression tests for remaining core-domain audit findings (P0/P1/P2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.core.analysis.assembly_qc import from_fasta, from_seqkit_tsv, summarize
from bacmap.core.analysis.cgmlst_projection import (
    CgmlstThresholds,
    Verdict,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.analysis.dec_pathotype import summarize as summarize_pathotype
from bacmap.core.annotation_parse import merge_annotation
from bacmap.core.engine.hits import Hit
from bacmap.core.engine.utils import merge_intervals
from bacmap.core.pipeline.resources import preflight_resources
from bacmap.core.tool_selection import (
    GspecSelection,
    SampleSelection,
    SpeciesSelection,
    ToolSelection,
)
from bacmap.core.tool_selection_validate import (
    GmlstScheme,
    build_options,
    scheme_matches_species,
)
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.core.verify.nli_reflector import extract_facts

_SALMONELLA_ALLELES = {
    "aroC": "10",
    "dnaN": "7",
    "hemD": "12",
    "hisD": "9",
    "purE": "5",
    "sucA": "9",
    "thrA": "2",
}


def _profile(
    sample_id: str,
    alleles: dict[str, int | None],
    *,
    scheme: str = "synthetic_10",
) -> CgmlstProfile:
    return CgmlstProfile(
        sample_id=sample_id,
        scheme=scheme,
        st_raw="-",
        alleles=dict(alleles),
        n_called=sum(1 for value in alleles.values() if value is not None),
        n_total=len(alleles),
    )


# ---------------------------------------------------------------------------
# Tool selection
# ---------------------------------------------------------------------------


def test_sample_gspec_override_honors_mode_and_extends_species_effective():
    selection = ToolSelection(
        species={
            "VPA": SpeciesSelection(
                gspec=GspecSelection(mode="replace", databases=["vpa_ok"])
            )
        },
        samples={
            "S1": SampleSelection(
                gspec=GspecSelection(mode="extend", databases=["vpa_pai"])
            ),
            "S2": SampleSelection(gspec=GspecSelection(databases=["vpa_pai"])),
            "S3": SampleSelection(
                gspec=GspecSelection(mode="replace", databases=["vpa_pai"])
            ),
        },
    )
    assert selection.effective_gspec_databases("VPA") == ["vpa_ok"]
    assert selection.effective_gspec_databases("VPA", sample="S1") == [
        "vpa_ok",
        "vpa_pai",
    ]
    # Default mode is extend: an override without an explicit mode extends too.
    assert selection.effective_gspec_databases("VPA", sample="S2") == [
        "vpa_ok",
        "vpa_pai",
    ]
    assert selection.effective_gspec_databases("VPA", sample="S3") == ["vpa_pai"]


def test_sample_gspec_override_inherits_replace_default():
    selection = ToolSelection.model_validate(
        {
            "defaults": {"gspec": {"mode": "replace"}},
            "species": {"VPA": {"gspec": {"databases": ["vpa_vf", "vpa_ok"]}}},
            "samples": {"S1": {"gspec": {"databases": ["vpa_pai"]}}},
        }
    )
    assert selection.effective_gspec_databases("VPA") == ["vpa_vf", "vpa_ok"]
    assert selection.effective_gspec_databases("VPA", sample="S1") == ["vpa_pai"]


# ---------------------------------------------------------------------------
# Deterministic verifier / NLI facts
# ---------------------------------------------------------------------------


def test_verifier_uses_current_salmonella_mlst_scheme_loci():
    verifier = DeterministicVerifier()
    full = verifier.verify_all(
        {
            "steps": {
                "species": {"species": "Salmonella"},
                "mlst": {
                    "st": "19",
                    "scheme": "senterica_1",
                    "alleles": dict(_SALMONELLA_ALLELES),
                },
                "serotype": {"sistr_status": "not_applicable"},
                "amr": {},
            }
        }
    )
    mlst = next(check for check in full.checks if check.name == "mlst")
    assert mlst.passed is True

    partial = verifier.verify_all(
        {
            "steps": {
                "species": {"species": "Salmonella"},
                "mlst": {
                    "st": "19",
                    "scheme": "senterica_1",
                    "alleles": {"aroC": "10", "dnaN": "7"},
                },
                "serotype": {"sistr_status": "not_applicable"},
                "amr": {},
            }
        }
    )
    partial_mlst = next(check for check in partial.checks if check.name == "mlst")
    assert partial_mlst.passed is False
    assert "hemD" in partial_mlst.details["missing_loci"]

    empty = verifier.verify_all(
        {
            "steps": {
                "species": {"species": "Salmonella"},
                "mlst": {
                    "st": "19",
                    "scheme": "senterica_1",
                    "alleles": {},
                },
                "serotype": {"sistr_status": "not_applicable"},
                "amr": {},
            }
        }
    )
    empty_mlst = next(check for check in empty.checks if check.name == "mlst")
    assert empty_mlst.passed is False


def test_verifier_and_nli_read_amrfinderplus_and_nondefault_panels():
    summary = {
        "steps": {
            "species": {"species": "Salmonella"},
            "mlst": {
                "st": "19",
                "scheme": "senterica_1",
                "alleles": dict(_SALMONELLA_ALLELES),
            },
            "serotype": {"sistr_status": "not_applicable"},
            "amr": {
                "databases": {"resfinder": [{"GENE": "blaNDM-1"}]},
                "amrfinderplus": [{"Gene symbol": "mcr-1.1"}],
            },
            "virulence": {"databases": {"victors": [{"GENE": "vgrG"}]}},
            "plasmid": {"databases": {"plasmidfinder": [{"GENE": "IncFIB"}]}},
        }
    }
    result = DeterministicVerifier().verify_all(summary)
    assert result.passed is True
    assert result.needs_human_review is True
    amr = next(check for check in result.checks if check.name == "amr")
    assert set(amr.details["critical_genes"]) == {"blaNDM-1", "mcr-1.1"}

    facts = extract_facts(summary, "S1")
    assert facts.mlst_st == "19"
    assert set(facts.amr_genes) == {"blaNDM-1", "mcr-1.1"}
    assert facts.virulence_genes == ("vgrG",)
    assert facts.plasmids == ("IncFIB",)


# ---------------------------------------------------------------------------
# cgMLST projection
# ---------------------------------------------------------------------------


def test_projection_zero_comparable_loci_is_undetermined():
    query = _profile("Q", {"L1": 1, "L2": 2})
    refs = [_profile("R1", {"L1": None, "L2": None})]
    thresholds = CgmlstThresholds(outbreak_allele_dist=10, related_allele_dist=50)
    result = project_sample(query, refs, thresholds, species="Salmonella")
    assert result.verdict is Verdict.UNDETERMINED
    assert result.n_comparable_loci == 0
    assert any("comparable" in caveat for caveat in result.caveats)


def test_projection_top_n_zero_still_reports_nearest_comparable_and_verdict():
    alleles = {f"L{i}": i for i in range(1, 11)}
    query = _profile("Q", alleles)
    refs = [_profile("R1", alleles)]
    thresholds = CgmlstThresholds(outbreak_allele_dist=10, related_allele_dist=50)
    result = project_sample(
        query, refs, thresholds, species="Salmonella", top_n=0
    )
    assert result.nearest == []
    assert result.n_comparable_loci == 10
    assert result.verdict is Verdict.OUTBREAK


def test_projection_scheme_mismatch_is_marked_and_filtered():
    alleles = {f"L{i}": i for i in range(1, 11)}
    query = _profile("Q", alleles, scheme="scheme_a")
    thresholds = CgmlstThresholds(outbreak_allele_dist=1, related_allele_dist=5)

    mismatch = project_sample(
        query,
        [_profile("R_other", alleles, scheme="scheme_b")],
        thresholds,
        species="Salmonella",
    )
    assert mismatch.verdict is Verdict.UNDETERMINED
    assert mismatch.n_comparable_loci == 0
    assert any("scheme" in caveat for caveat in mismatch.caveats)

    mixed_alleles = dict(alleles)
    mixed_alleles["L1"] = 999
    mixed = project_sample(
        query,
        [
            _profile("R_other", alleles, scheme="scheme_b"),
            _profile("R_same", mixed_alleles, scheme="scheme_a"),
        ],
        thresholds,
        species="Salmonella",
    )
    assert [match.sample_id for match in mixed.nearest] == ["R_same"]
    assert mixed.n_comparable_loci == 10
    assert mixed.verdict is Verdict.OUTBREAK


# ---------------------------------------------------------------------------
# Assembly QC / interval merging
# ---------------------------------------------------------------------------


def test_assembly_qc_source_provenance(tmp_path: Path):
    tsv = tmp_path / "contig_stats.tsv"
    tsv.write_text("#name\tlength\tGC\nc1\t100\tnan\n", encoding="utf-8")
    assert from_seqkit_tsv(tsv)["source"] == "seqkit fx2tab"
    assert summarize([("c1", 100, 50.0)])["source"] == "seqkit fx2tab"
    assert summarize([("c1", 100, 50.0)], source="custom")["source"] == "custom"

    fasta = tmp_path / "S1.fasta"
    fasta.write_text(">c1\nACGT\n", encoding="utf-8")
    assert from_fasta(fasta)["source"] == "fasta fallback"


def test_merge_intervals_handles_paf_origin_and_half_open_coordinates():
    # 0-based half-open PAF alignment [0, 100): 100/1000 = 10.0%, not 10.1%.
    paf = Hit.from_paf_line(
        "q1\t1000\t0\t100\t+\tt1\t1000\t0\t100\t90\t100\t60\tNM:i:10"
    )
    coverage, identity = merge_intervals([paf], subject_length=1000)
    assert coverage == 10.0
    assert identity == 90.0
    assert merge_intervals([paf], subject_length=0) == (100.0, 90.0)

    # Manually built origin PAF-style hit also works.
    manual = Hit(
        subject_start=0,
        subject_end=100,
        alignment_length=100,
        identity=99.0,
        backend="minimap2",
    )
    assert merge_intervals([manual], subject_length=1000) == (10.0, 99.0)


# ---------------------------------------------------------------------------
# Scheme matching / DEC mutable default / annotation attachment
# ---------------------------------------------------------------------------


def test_negated_organism_scheme_excluded_from_options_and_preflight_filter():
    negated = GmlstScheme(
        name="campylobacter_1",
        organism="Campylobacter non-jejuni/coli",
        scheme_type="mlst",
    )
    matching = GmlstScheme(
        name="campylobacter_10",
        organism="Campylobacter jejuni/coli",
        scheme_type="mlst",
    )
    labels = ["Campylobacter_jejuni"]
    assert scheme_matches_species(negated, labels) is False
    assert scheme_matches_species(matching, labels) is True

    doc = build_options(
        ToolSelection(),
        gmlst_catalog={"campylobacter_1": negated, "campylobacter_10": matching},
        species="CJE",
    )
    row = next(item for item in doc.species if item.code == "CJE")
    names = {scheme.name for scheme in row.gmlst.schemes}
    assert "campylobacter_1" not in names
    assert "campylobacter_10" in names


def test_dec_pathotype_empty_summaries_do_not_share_mutable_values():
    first = summarize_pathotype({"status": "skipped"})
    second = summarize_pathotype(None)
    first["pathotype_genes"].append("stx1a")
    first["pathotype_schemes"]["gb4789_6"] = "EHEC"
    assert second["pathotype_genes"] == []
    assert second["pathotype_schemes"] == {}
    assert summarize_pathotype({})["pathotype_genes"] == []


def test_annotation_eggnog_attachment_priority_and_no_prefix_heuristic():
    bakta = {
        "stats": {"cds": {"count": 2}},
        "features": [
            {
                "type": "cds",
                "contig": "c1",
                "start": 1,
                "stop": 30,
                "strand": "+",
                "gene": "geneA",
                "locus": "ACC_0001",
                "product": "protein A",
            },
            {
                "type": "cds",
                "contig": "c1",
                "start": 40,
                "stop": 70,
                "strand": "+",
                "gene": "gyrA",
                "locus": "ACC_0002",
                "product": "DNA gyrase",
            },
        ],
    }
    eggnog_rows = [
        {"query": "ACC_0001", "Description": "locus-row"},
        {"query": "geneA", "Description": "gene-row"},
        {"query": "ACC", "Description": "prefix-row"},
    ]
    merged = merge_annotation(bakta, eggnog_rows, sample="S1")
    by_gene = {feature["gene"]: feature for feature in merged["features"]}
    assert by_gene["geneA"]["eggnog"]["description"] == "locus-row"
    assert "eggnog" not in by_gene["gyrA"]


# ---------------------------------------------------------------------------
# Resource preflight
# ---------------------------------------------------------------------------


def test_preflight_unknown_sample_id_fails_instead_of_skipping(tmp_path: Path):
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform"
        "\tchecksum\tspecimen\n"
        "CPE1\tCPE\t\t\t\t/home/cpe.fna\tCPE1\tunknown\t\t\n",
        encoding="utf-8",
    )
    report = preflight_resources(
        home, ["TYPO"], annotation=False, config={}, env={}
    )
    assert report.ok is False
    assert "TYPO" in report.warning
    assert "TYPO" in report.failure_message()
    assert any(item.name == "sample:TYPO" for item in report.missing)

    mixed = preflight_resources(
        home, ["CPE1", "TYPO"], annotation=False, config={}, env={}
    )
    assert mixed.ok is False
    assert [item.name for item in mixed.missing] == ["sample:TYPO"]

    missing_tsv = preflight_resources(
        tmp_path / "empty", ["S1"], annotation=False, config={}, env={}
    )
    assert missing_tsv.ok is True
    assert "skipped" in missing_tsv.warning


def test_write_selection_rejects_unsafe_names_without_creating_file(tmp_path: Path):
    from bacmap.core.tool_selection import SelectionError, write_selection

    selection = ToolSelection(
        samples={
            "S1": SampleSelection(
                gspec=GspecSelection(databases=["vpa_ok;touch /tmp/pwn"])
            )
        }
    )
    target = tmp_path / "tool_selection.yaml"
    with pytest.raises(SelectionError, match="unsafe database"):
        write_selection(selection, target)
    assert not target.exists()
