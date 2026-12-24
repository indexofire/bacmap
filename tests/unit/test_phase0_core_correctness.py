"""Phase-0 core correctness regressions (P0/P1/P2).

Covers shared species canonicalization, serotype applicability/scheme
validation, gmlst JSON call_type semantics, NLI contradiction accounting,
cgMLST comparability/serotype thresholds, and pipeline parsing/resource fixes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bacmap.core.analysis.cgmlst_projection import (
    CgmlstThresholds,
    Verdict,
    load_thresholds_from_config,
    project_sample,
)
from bacmap.core.analysis.cgmlst_types import CgmlstProfile
from bacmap.core.analysis.species_canon import (
    ECOLI,
    UNKNOWN,
    VPARA,
    canonical_from_verdict,
    collapse_binomial,
)
from bacmap.core.annotation_parse import merge_annotation, parse_bakta
from bacmap.core.engine.hits import Hit
from bacmap.core.engine.utils import classify_allele, merge_intervals
from bacmap.core.pathogen_registry import load_registry
from bacmap.core.pipeline.resources import (
    _amrfinder_db,
    preflight_resources,
    resolve_amrfinder_db,
)
from bacmap.core.utils import (
    GspecReportError,
    load_screen_hits,
    parse_cgmlst_profile,
    parse_gspec_report,
    parse_mlst,
)
from bacmap.core.verify.deterministic_verifier import DeterministicVerifier
from bacmap.core.verify.nli_reflector import (
    StrainFacts,
    extract_facts,
    reflect,
)
from bacmap.core.verify.nli_reflector import (
    Verdict as NliVerdict,
)

_SALMONELLA_ALLELES = {
    "aroC": "10",
    "dnaN": "7",
    "hemD": "12",
    "hisD": "9",
    "purE": "5",
    "sucA": "9",
    "thrA": "2",
}


# ---------------------------------------------------------------------------
# P0: species canonicalization
# ---------------------------------------------------------------------------


def test_registry_labels_display_names_and_spaced_binomials_are_canonical():
    registry = load_registry()
    for code, spec in registry.pathogens.items():
        canonical = canonical_from_verdict(code)
        assert canonical != UNKNOWN, code
        assert canonical_from_verdict(canonical) == canonical, code
        for label in spec.gside_labels:
            assert canonical_from_verdict(label) == canonical, (code, label)
            assert canonical_from_verdict(label.replace("_", " ")) == canonical, (
                code,
                label,
            )
        assert canonical_from_verdict(spec.display_name) == canonical, code


def test_specific_ncbi_binomials_map_consistently():
    assert canonical_from_verdict("Escherichia coli") == ECOLI
    assert canonical_from_verdict("Escherichia_coli") == ECOLI
    assert canonical_from_verdict("E. coli") == ECOLI
    assert canonical_from_verdict("E.coli") == ECOLI
    assert canonical_from_verdict("Klebsiella pneumoniae") == "Klebsiella pneumoniae"
    assert canonical_from_verdict("Klebsiella_pneumoniae") == "Klebsiella pneumoniae"
    assert canonical_from_verdict("Listeria monocytogenes") == "Listeria monocytogenes"
    assert canonical_from_verdict("Vibrio parahaemolyticus") == VPARA
    assert canonical_from_verdict("V. parahaemolyticus") == VPARA
    assert canonical_from_verdict("Mycoplasmoides_pneumoniae") == "Mycoplasmoides pneumoniae"
    assert canonical_from_verdict("Mycoplasma_pneumoniae") == "Mycoplasmoides pneumoniae"
    assert collapse_binomial("Escherichia coli") == ECOLI
    assert collapse_binomial("Klebsiella_pneumoniae") == "Klebsiella pneumoniae"


def test_unregistered_and_placeholder_strings_are_rejected():
    for value in (
        "Fake_species",
        "Salmonella_fake",
        "Listeria",
        "Unknown",
        "pending_gside",
        "ambiguous",
    ):
        assert canonical_from_verdict(value) == UNKNOWN, value


def test_verifier_gate_baseline_accept_spaced_registered_species(monkeypatch):
    from bacmap.store.baseline import strain_checks
    from bacmap.tasks import gates

    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)
    verifier = DeterministicVerifier()
    assert verifier.verify_species("Escherichia coli").passed is True
    assert verifier.verify_species("Klebsiella pneumoniae").passed is True
    assert verifier.verify_species("Fake_species").passed is False

    summary = {
        "steps": {
            "species": {"species": "Escherichia coli"},
            "mlst": {
                "st": "19",
                "scheme": "ecoli_1",
                "alleles": {
                    "adk": "1",
                    "fumC": "2",
                    "gyrB": "3",
                    "icd": "4",
                    "mdh": "5",
                    "purA": "6",
                    "recA": "7",
                },
            },
            "serotype": {"value": "O157:H7"},
            "amr": {"databases": {"card": []}},
        }
    }
    assert verifier.verify_all(summary).passed is True
    gate = gates.evaluate_analysis_claims("该株为大肠埃希菌。", summary, "S1")
    assert gate.verdict.value == "pass"
    assert strain_checks(summary, {})["analysis_ok"] is True
    assert strain_checks({"steps": {"species": {"species": "Fake_species"}}}, {})[
        "analysis_ok"
    ] is False


# ---------------------------------------------------------------------------
# P0: serotype applicability and scheme-specific serogroups
# ---------------------------------------------------------------------------


def _summary_with_serotype(
    species: str, serotype: dict[str, Any], *, scheme: str = "lmonocytogenes_1"
) -> dict[str, Any]:
    allele_names = ("adk", "fumC", "gyrB", "icd", "mdh", "purA", "recA")
    return {
        "steps": {
            "species": {"species": species},
            "mlst": {
                "st": "19",
                "scheme": scheme,
                "alleles": {name: str(i + 1) for i, name in enumerate(allele_names)},
            },
            "serotype": serotype,
            "amr": {"databases": {"card": []}},
        }
    }


def _serotype_check(summary: dict[str, Any]):
    result = DeterministicVerifier().verify_all(summary)
    return next(check for check in result.checks if check.name == "serotype")


def test_non_serotype_species_na_value_is_not_applicable():
    for species in ("Listeria_monocytogenes", "Klebsiella pneumoniae"):
        check = _serotype_check(
            _summary_with_serotype(species, {"value": "N/A"})
        )
        assert check.passed is True, check.message
        assert check.details.get("applicable") is False


def test_lmo_doumith_serogroup_scheme_accepts_iia_and_ivb_only():
    iia = _serotype_check(
        _summary_with_serotype(
            "Listeria monocytogenes",
            {
                "value": "N/A",
                "serogroup": "IIa",
                "serogroup_scheme": "doumith_serogroup",
            },
        )
    )
    assert iia.passed is True and iia.details.get("applicable") is False
    ivb = _serotype_check(
        _summary_with_serotype(
            "Listeria monocytogenes",
            {"value": "N/A", "serogroup": "IVb", "serogroup_scheme": "doumith_serogroup"},
        )
    )
    assert ivb.passed is True
    bad = _serotype_check(
        _summary_with_serotype(
            "Listeria monocytogenes",
            {"value": "N/A", "serogroup": "IIx", "serogroup_scheme": "doumith_serogroup"},
        )
    )
    assert bad.passed is False
    assert "Unknown serogroup" in bad.message


def test_applicable_species_serotype_states_and_scheme_validation():
    vpa = _serotype_check(
        _summary_with_serotype(
            "Vibrio parahaemolyticus",
            {"value": "O3:K6", "method": "gspec vpa_ok"},
            scheme="vparahaemolyticus_1",
        )
    )
    assert vpa.passed is True and vpa.details.get("applicable") is True

    sal = _serotype_check(
        _summary_with_serotype(
            "Salmonella",
            {"value": "Typhimurium", "serogroup": "B"},
            scheme="senterica_1",
        )
    )
    assert sal.passed is True and sal.details.get("applicable") is True

    sal_bad_group = _serotype_check(
        _summary_with_serotype(
            "Salmonella",
            {"value": "Typhimurium", "serogroup": "IIa"},
            scheme="senterica_1",
        )
    )
    assert sal_bad_group.passed is False
    assert "Unknown serogroup" in sal_bad_group.message

    eco = _serotype_check(
        _summary_with_serotype("Escherichia coli", {"value": "O157:H7"}, scheme="ecoli_1")
    )
    assert eco.passed is True and eco.details.get("applicable") is True

    shi = _serotype_check(
        _summary_with_serotype(
            "Shigella flexneri", {"value": "S. flexneri 3a"}, scheme="ecoli_1"
        )
    )
    assert shi.passed is True and shi.details.get("applicable") is True

    failed = _serotype_check(
        _summary_with_serotype(
            "Salmonella",
            {"value": "N/A", "sistr_status": "failed"},
            scheme="senterica_1",
        )
    )
    assert failed.passed is False
    assert failed.details.get("state") == "failed"
    assert "failed" in failed.message.lower()

    missing = _serotype_check(
        _summary_with_serotype(
            "Escherichia coli", {"value": "N/A"}, scheme="ecoli_1"
        )
    )
    assert missing.passed is False
    assert missing.details.get("state") == "missing"


def test_verify_serotype_scheme_specific_groups():
    verifier = DeterministicVerifier()
    assert verifier.verify_serotype("Typhimurium", "O4", scheme="sistr").passed is True
    assert verifier.verify_serotype("Typhimurium", "IIa", scheme="sistr").passed is False
    assert (
        verifier.verify_serotype(
            "Listeria", "IIa", scheme="doumith_serogroup"
        ).passed
        is True
    )
    assert (
        verifier.verify_serotype(
            "Listeria", "B", scheme="doumith_serogroup"
        ).passed
        is False
    )


# ---------------------------------------------------------------------------
# P1: gmlst JSON adapter
# ---------------------------------------------------------------------------


def _native_mlst(allele_calls: dict[str, dict[str, Any]], scheme: str = "senterica_1"):
    return {
        "schema_version": "gmlst-typing-v1",
        "data": [
            {
                "sample_id": "S1",
                "scheme": scheme,
                "st": 11,
                "allele_calls": allele_calls,
            }
        ],
    }


def test_mlst_native_preserves_call_type_and_missing_loci():
    payload = _native_mlst(
        {
            "aroC": {"allele_id": "10", "call_type": "exact"},
            "dnaN": {"allele_id": "7", "call_type": "closest"},
            "hemD": {"allele_id": "12", "call_type": "partial"},
            "hisD": {"allele_id": "9", "call_type": "exact"},
            "purE": {"allele_id": None, "call_type": "missing"},
        }
    )
    parsed = parse_mlst(payload)
    assert parsed["call_types"]["aroc"] == "exact"
    assert parsed["call_types"]["dnan"] == "closest"
    assert parsed["call_types"]["hemd"] == "partial"
    assert parsed["alleles"]["aroc"] == "10"
    assert parsed["alleles"]["dnan"] is None
    assert parsed["alleles"]["hemd"] is None
    assert parsed["alleles"]["pure"] is None
    assert set(parsed["missing_loci"]) == {"dnan", "hemd", "pure"}


def test_mlst_partial_closest_missing_and_empty_unknown_scheme_fail():
    verifier = DeterministicVerifier()
    base_steps = {
        "species": {"species": "Salmonella"},
        "serotype": {"value": "Typhimurium", "serogroup": "B"},
        "amr": {"databases": {"card": []}},
    }
    for bad_call in (
        {"allele_id": "2", "call_type": "partial"},
        {"allele_id": "3", "call_type": "closest"},
        {"allele_id": None, "call_type": "missing"},
    ):
        calls = {
            locus: {"allele_id": value, "call_type": "exact"}
            for locus, value in _SALMONELLA_ALLELES.items()
        }
        calls["dnaN"] = bad_call
        summary = {"steps": {**base_steps, "mlst": _native_mlst(calls)}}
        result = verifier.verify_all(summary)
        mlst = next(check for check in result.checks if check.name == "mlst")
        assert mlst.passed is False, bad_call
        assert "dnaN" in mlst.details["missing_loci"]

    empty = verifier.verify_all(
        {
            "steps": {
                **base_steps,
                "mlst": _native_mlst({}, scheme="brand_new_scheme"),
            }
        }
    )
    assert next(c for c in empty.checks if c.name == "mlst").passed is False

    one_locus = _native_mlst(
        {"aroC": {"allele_id": "10", "call_type": "exact"}},
        scheme="brand_new_scheme",
    )
    # An unknown scheme is validated against its non-empty actual locus set;
    # a known 7-locus scheme still rejects a single-locus profile.
    assert (
        next(
            c
            for c in verifier.verify_all({"steps": {**base_steps, "mlst": one_locus}}).checks
            if c.name == "mlst"
        ).passed
        is True
    )
    known = verifier.verify_all(
        {
            "steps": {
                **base_steps,
                "mlst": _native_mlst(
                    {"aroC": {"allele_id": "10", "call_type": "exact"}}
                ),
            }
        }
    )
    assert next(c for c in known.checks if c.name == "mlst").passed is False


def test_legacy_tsv_non_exact_markers_are_not_present():
    tsv = (
        "FILE\tSCHEME\tST\taroC\tdnaN\themD\thisD\tpurE\tsucA\tthrA\n"
        "sample\tsenterica_1\t19\t~7\t3?\t12\t9\t5\t9\t2"
    )
    result = DeterministicVerifier().verify_all(
        {
            "steps": {
                "species": {"species": "Salmonella"},
                "mlst": tsv,
                "serotype": {"value": "Typhimurium", "serogroup": "B"},
                "amr": {"databases": {"card": []}},
            }
        }
    )
    mlst = next(check for check in result.checks if check.name == "mlst")
    assert mlst.passed is False
    assert mlst.details["missing_loci"] == ["aroC", "dnaN"]


def test_cgmlst_json_closest_and_other_call_types():
    payload = {
        "schema_version": "gmlst-typing-v1",
        "data": [
            {
                "sample_id": "S1",
                "scheme": "senterica_2",
                "st": None,
                "allele_calls": {
                    "A": {"allele_id": "5", "call_type": "exact"},
                    "B": {"allele_id": "7", "call_type": "closest"},
                    "C": {"allele_id": "8", "call_type": "novel"},
                    "D": {"allele_id": "3", "call_type": "partial"},
                    "E": {"allele_id": None, "call_type": "missing"},
                },
            }
        ],
    }
    profile = parse_cgmlst_profile(json.dumps(payload))
    assert profile.alleles == {"A": 5, "B": None, "C": None, "D": None, "E": None}
    assert profile.n_called == 1
    assert profile.n_total == 5
    assert profile.novel_loci == ["B", "C"]
    assert profile.missing_loci == ["D", "E"]


# ---------------------------------------------------------------------------
# P1: NLI contradiction accounting and species vocabulary
# ---------------------------------------------------------------------------


def _facts(
    *,
    species: str = "Salmonella",
    amr_genes: tuple[str, ...] = (),
    virulence_genes: tuple[str, ...] = (),
    plasmids: tuple[str, ...] = (),
) -> StrainFacts:
    return StrainFacts(
        sample_id="S1",
        species=species,
        mlst_st="19",
        serotype="Typhimurium",
        amr_genes=amr_genes,
        virulence_genes=virulence_genes,
        plasmids=plasmids,
    )


def test_nli_backfilled_contradictions_trigger_review():
    for facts, text in (
        (
            _facts(virulence_genes=("tdh",)),
            "未检出 tdh，该株为沙门菌，血清型 Typhimurium",
        ),
        (_facts(plasmids=("IncFIB",)), "未检出 IncFIB"),
        (_facts(amr_genes=("marA",)), "未检出 marA"),
    ):
        result = reflect(text, facts)
        assert result.contradicted_count >= 1, text
        assert result.needs_human_review is True, text
        assert any(
            verdict.verdict is NliVerdict.CONTRADICTED for verdict in result.verdicts
        )


def test_nli_corroboration_still_does_not_dilute_contradiction():
    genes = tuple(f"g{i:03d}" for i in range(20))
    facts = StrainFacts("S1", "Salmonella", "19", "Typhimurium", genes, (), ())
    result = reflect("该株为沙门菌，ST34。" + " ".join(genes), facts)
    assert result.contradicted_count == 1
    assert result.corroborated_count == 20
    assert result.needs_human_review is True


def test_nli_species_full_names_and_canonical_tokens_align():
    salmonella = _facts(species="Salmonella")
    ecoli_steps = {
        "steps": {
            "species": {"species": "Escherichia_coli"},
            "amr": {},
        }
    }
    facts = extract_facts(ecoli_steps, "S1")
    assert facts.species == ECOLI

    for text in ("该株为 Escherichia coli。", "该株为 E. coli。", "该株为大肠埃希菌。"):
        result = reflect(text, facts)
        assert result.contradicted_count == 0, text
        assert result.verifiable_count == 1, text

    wrong = reflect("该株为 Escherichia coli。", salmonella)
    assert wrong.verifiable_count == 1
    assert wrong.contradicted_count == 1
    assert wrong.needs_human_review is True

    # Manual facts strings also go through the same canonical comparison.
    manual = _facts(species="Escherichia coli")
    assert reflect("该株为 E. coli。", manual).contradicted_count == 0

    vpa_facts = _facts(species="Vibrio parahaemolyticus")
    for text in ("该株为 Vibrio parahaemolyticus。", "该株为 V. parahaemolyticus。"):
        result = reflect(text, vpa_facts)
        assert result.verifiable_count == 1
        assert result.contradicted_count == 0
    assert reflect("该株为 Vibrio parahaemolyticus。", salmonella).contradicted_count == 1
    assert reflect("该株为 Shigella。", salmonella).contradicted_count == 1
    assert reflect("该株为 Salmonella enterica。", salmonella).contradicted_count == 0


# ---------------------------------------------------------------------------
# P1: cgMLST comparability minimum + serotype-specific thresholds
# ---------------------------------------------------------------------------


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


def test_projection_low_comparable_loci_is_undetermined_with_caveat():
    query = _profile("Q", {"l1": 1, "l2": 2})
    refs = [_profile("R1", {"l1": 1})]
    thresholds = CgmlstThresholds(outbreak_allele_dist=10, related_allele_dist=50)
    result = project_sample(query, refs, thresholds, species="Salmonella")
    assert result.verdict is Verdict.UNDETERMINED
    assert result.n_comparable_loci == 1
    assert any("comparable" in caveat for caveat in result.caveats)
    assert result.min_comparable_loci == thresholds.min_comparable_loci
    assert result.min_comparable_ratio == thresholds.min_comparable_ratio


def test_projection_comparable_boundary_ratio():
    query_alleles = {f"L{i}": 1 for i in range(1, 11)}
    query = _profile("Q", query_alleles)
    thresholds = CgmlstThresholds(outbreak_allele_dist=10, related_allele_dist=50)

    # 5 comparable out of 10 total (ratio 0.5, min loci 5) -> pass threshold.
    five_called = {f"L{i}": (1 if i <= 5 else None) for i in range(1, 11)}
    at_boundary = project_sample(
        query, [_profile("R5", five_called)], thresholds, species="Salmonella"
    )
    assert at_boundary.n_comparable_loci == 5
    assert at_boundary.verdict is Verdict.OUTBREAK

    # 4 comparable (ratio 0.4, min loci 4) -> below both minima.
    four_called = {f"L{i}": (1 if i <= 4 else None) for i in range(1, 11)}
    below = project_sample(
        query, [_profile("R4", four_called)], thresholds, species="Salmonella"
    )
    assert below.n_comparable_loci == 4
    assert below.verdict is Verdict.UNDETERMINED
    assert any("comparable" in caveat for caveat in below.caveats)


def _distance_pair(distance: int, *, scheme: str = "synthetic_25"):
    query = _profile("Q", {f"L{i}": 1 for i in range(1, 26)}, scheme=scheme)
    ref_alleles: dict[str, int | None] = {}
    for i in range(1, 26):
        ref_alleles[f"L{i}"] = 2 if i <= distance else 1
    return query, [_profile("R", ref_alleles, scheme=scheme)]


def test_ecoli_serotype_specific_thresholds_loaded_and_applied():
    config = Path(__file__).resolve().parents[1] / "fixtures" / "workflow_config.yaml"
    thresholds = load_thresholds_from_config(config, "E. coli")
    assert thresholds.serotype_specific["O157:H7"] == 16
    assert thresholds.serotype_specific["O26:H11"] == 8

    query, refs = _distance_pair(10)
    matched = project_sample(
        query, refs, thresholds, species="E. coli", serotype="O157:H7"
    )
    assert matched.verdict is Verdict.OUTBREAK
    assert matched.threshold_key == "ECO:O157:H7"
    assert matched.threshold_used is not None
    assert matched.threshold_used.outbreak_allele_dist == 16

    for distance, expected in ((16, Verdict.OUTBREAK), (17, Verdict.RELATED)):
        query, refs = _distance_pair(distance)
        result = project_sample(
            query, refs, thresholds, species="E. coli", serotype="O157:H7"
        )
        assert result.verdict is expected, distance

    for serotype, cases in (
        ("O26:H11", ((6, Verdict.OUTBREAK), (8, Verdict.OUTBREAK), (9, Verdict.RELATED))),
        ("O103:H2", ((5, Verdict.OUTBREAK), (6, Verdict.RELATED))),
        ("O80:H2", ((9, Verdict.OUTBREAK), (10, Verdict.RELATED))),
    ):
        for distance, expected in cases:
            query, refs = _distance_pair(distance)
            result = project_sample(
                query, refs, thresholds, species="E. coli", serotype=serotype
            )
            assert result.verdict is expected, (serotype, distance)

    query, refs = _distance_pair(6)
    fallback = project_sample(
        query, refs, thresholds, species="E. coli", serotype="O111:H8"
    )
    assert fallback.verdict is Verdict.RELATED
    assert fallback.threshold_key == "ECO"
    assert any("serotype" in caveat for caveat in fallback.caveats)


# ---------------------------------------------------------------------------
# P2: gspec report parsing + empty AMR gate
# ---------------------------------------------------------------------------


def test_gspec_report_failures_are_not_empty_negative_results():
    with pytest.raises(GspecReportError):
        parse_gspec_report("not json")
    with pytest.raises(GspecReportError):
        parse_gspec_report('{"schema": "gspec.error/1", "code": "X", "message": "boom"}')
    with pytest.raises(GspecReportError):
        parse_gspec_report('{"schema": "gspec.report/1", "files": null}')
    with pytest.raises(GspecReportError):
        parse_gspec_report('{"files": []}')
    assert parse_gspec_report('{"schema": "gspec.report/1", "files": []}') == []
    assert (
        parse_gspec_report('{"schema": "gspec.report/1", "files": [{"hits": []}]}')
        == []
    )


def test_load_screen_hits_distinguishes_invalid_and_valid_empty(tmp_path: Path):
    gspec_dir = tmp_path / "gspec"
    gspec_dir.mkdir()
    (gspec_dir / "card.json").write_text('{"schema": "gspec.report/1", "files": []}')
    amr_dir = tmp_path / "amr"
    amr_dir.mkdir()
    (amr_dir / "abricate_card.tsv").write_text(
        "#FILE\tGENE\nf\tstale-gene\n"
    )
    assert load_screen_hits(tmp_path, "card") == []

    (gspec_dir / "card.json").write_text('{"schema": "gspec.report/1", "files": null}')
    assert load_screen_hits(tmp_path, "card") == [
        {"FILE": "f", "GENE": "stale-gene"}
    ]

    (amr_dir / "abricate_card.tsv").unlink()
    with pytest.raises(GspecReportError):
        load_screen_hits(tmp_path, "card")


def test_verify_amr_empty_requires_completed_panel_status():
    verifier = DeterministicVerifier()

    def summary(amr: dict[str, Any]) -> dict[str, Any]:
        return {
            "steps": {
                "species": {"species": "Salmonella"},
                "mlst": {
                    "st": "19",
                    "scheme": "senterica_1",
                    "alleles": dict(_SALMONELLA_ALLELES),
                },
                "serotype": {"value": "Typhimurium", "serogroup": "B"},
                "amr": amr,
            }
        }

    no_status = verifier.verify_all(summary({}))
    assert next(c for c in no_status.checks if c.name == "amr").passed is False

    failed = verifier.verify_all(summary({"databases": {"card": {"status": "failed"}}}))
    amr_failed = next(c for c in failed.checks if c.name == "amr")
    assert amr_failed.passed is False
    assert "failed" in amr_failed.message.lower()

    completed = verifier.verify_all(
        summary({"databases": {"card": {"status": "completed", "hits": []}}})
    )
    assert completed.passed is True
    amr_ok = next(c for c in completed.checks if c.name == "amr")
    assert amr_ok.passed is True

    legacy_shape = verifier.verify_all(summary({"databases": {"card": []}}))
    assert legacy_shape.passed is True


# ---------------------------------------------------------------------------
# P2: AMRFinder DB resolver + preflight path resolution
# ---------------------------------------------------------------------------


def test_amrfinder_db_natural_version_and_completeness(tmp_path: Path):
    base = tmp_path / "amrfinderplus"
    base.mkdir()
    (base / "AMR_CDS.fa").write_text(">direct\nACGT\n")
    for version in ("2024.9", "2024.10", "2024.11"):
        directory = base / version
        directory.mkdir()
        if version != "2024.11":
            (directory / "AMR_CDS.fa").write_text(f">{version}\nACGT\n")
    chosen = resolve_amrfinder_db(base)
    assert chosen is not None and chosen.name == "2024.10"
    assert _amrfinder_db(base) == chosen

    empty_base = tmp_path / "empty"
    empty_base.mkdir()
    broken = empty_base / "2025.1"
    broken.mkdir()
    assert resolve_amrfinder_db(empty_base) is None

    direct_base = tmp_path / "direct"
    direct_base.mkdir()
    (direct_base / "AMR_CDS.fa").write_text(">direct\nACGT\n")
    (direct_base / "broken").mkdir()
    assert resolve_amrfinder_db(direct_base) == direct_base


def _populate_preflight_resources(root: Path) -> None:
    registry = load_registry()
    from bacmap.core.analysis.database_panels import PANEL_DATABASES

    names = set(PANEL_DATABASES)
    for screens in registry.gspec_screens().values():
        names.update(screens)
    for name in names:
        directory = root / "gspec" / "db" / name
        directory.mkdir(parents=True)
        (directory / "records.jsonl").write_text("")
    for scheme in ("cperfringens_1", "cperfringens_2"):
        directory = root / "gmlst" / "pubmlst" / scheme
        directory.mkdir(parents=True)
        (directory / ".meta.json").write_text("{}")


def test_preflight_respects_xdg_and_bacmap_refs_dir(tmp_path: Path):
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform"
        "\tchecksum\tspecimen\n"
        "CPE1\tCPE\t\t\t\t/home/cpe.fna\tCPE1\tunknown\t\t\n",
        encoding="utf-8",
    )
    xdg = tmp_path / "xdg"
    _populate_preflight_resources(xdg)
    amr = home / "data" / "db" / "amrfinderplus" / "2024.10"
    amr.mkdir(parents=True)
    (amr / "AMR_CDS.fa").write_text(">x\nACGT\n")

    env = {"HOME": str(tmp_path / "fakehome"), "XDG_DATA_HOME": str(xdg)}
    report = preflight_resources(home, ["CPE1"], annotation=False, config={}, env=env)
    assert report.ok is True, report.failure_message()
    checked = {item.name: item for item in report.checked}
    assert checked["gspec:vfdb"].path == str(xdg / "gspec" / "db" / "vfdb")
    assert checked["gmlst:cperfringens_2"].path == str(
        xdg / "gmlst" / "pubmlst" / "cperfringens_2"
    )
    assert checked["amrfinderplus_db"].path == str(amr)

    custom_refs = tmp_path / "custom_refs"
    (custom_refs / "bakta" / "db-light").mkdir(parents=True)
    (custom_refs / "bakta" / "db-light" / "bakta.db").write_text("ok")
    (custom_refs / "eggnog").mkdir(parents=True)
    (custom_refs / "eggnog" / "eggnog.db").write_text("ok")
    (custom_refs / "eggnog" / "eggnog_proteins.dmnd").write_text("ok")
    env_refs = {**env, "BACMAP_REFS_DIR": str(custom_refs)}
    report_refs = preflight_resources(
        home, ["CPE1"], annotation=True, config={}, env=env_refs
    )
    ref_checks = {item.name: item for item in report_refs.checked}
    assert ref_checks["bakta_db"].present is True
    assert ref_checks["bakta_db"].path == str(custom_refs / "bakta" / "db-light")
    assert ref_checks["eggnog_data"].present is True


def test_preflight_gmlst_legacy_only_when_default_root_empty(tmp_path: Path):
    home = tmp_path / "home"
    cfg = home / "workflows" / "bacmap" / "config"
    cfg.mkdir(parents=True)
    (cfg / "samples.tsv").write_text(
        "sample\tspecies\tR1\tR2\tlongread\tassembly\tisolate\tplatform"
        "\tchecksum\tspecimen\n"
        "CPE1\tCPE\t\t\t\t/home/cpe.fna\tCPE1\tunknown\t\t\n",
        encoding="utf-8",
    )
    fake_home = tmp_path / "fakehome"
    xdg = tmp_path / "xdg"
    gspec_root = tmp_path / "gspecroot"
    _populate_preflight_resources(gspec_root)
    # Populate gmlst only in the legacy location.
    for scheme in ("cperfringens_1", "cperfringens_2"):
        legacy_scheme = fake_home / ".cache" / "gmlst" / "pubmlst" / scheme
        legacy_scheme.mkdir(parents=True)
        (legacy_scheme / ".meta.json").write_text("{}")
    # Reuse gspec DB under XDG and AMR under home.
    (xdg / "gspec" / "db").mkdir(parents=True, exist_ok=True)
    for source in (gspec_root / "gspec" / "db").iterdir():
        target = xdg / "gspec" / "db" / source.name
        target.mkdir(parents=True, exist_ok=True)
        (target / "records.jsonl").write_text("")
    amr = home / "data" / "db" / "amrfinderplus" / "2024.10"
    amr.mkdir(parents=True)
    (amr / "AMR_CDS.fa").write_text(">x\nACGT\n")
    env = {"HOME": str(fake_home), "XDG_DATA_HOME": str(xdg)}
    report = preflight_resources(home, ["CPE1"], annotation=False, config={}, env=env)
    assert report.ok is True, report.failure_message()
    checked = {item.name: item for item in report.checked}
    assert checked["gmlst:cperfringens_2"].present is True

    # Once the shared XDG root is non-empty, legacy roots are not consulted.
    (xdg / "gmlst" / "pubmlst" / "other").mkdir(parents=True)
    report_nonempty = preflight_resources(
        home, ["CPE1"], annotation=False, config={}, env=env
    )
    checked_nonempty = {item.name: item for item in report_nonempty.checked}
    assert checked_nonempty["gmlst:cperfringens_2"].present is False


# ---------------------------------------------------------------------------
# P2: Bakta annotation units / identity / provenance / status
# ---------------------------------------------------------------------------


def test_bakta_units_identity_provenance_and_error_status():
    v5 = {
        "version": "5.1.0",
        "stats": {
            "coding_density": 0.874417893170167,
            "cds": {"count": 1},
        },
        "features": [
            {
                "type": "cds",
                "gene": "gyrA",
                "locus": "S1_0001",
                "product": "DNA gyrase subunit A",
                "contig": "c1",
                "start": 1,
                "stop": 100,
                "strand": "+",
            }
        ],
    }
    v6 = {
        "version": "6.0.0",
        "stats": {
            "coding_ratio": 0.874417893170167,
        },
        "features": v5["features"],
    }
    p5, p6 = parse_bakta(v5), parse_bakta(v6)
    assert p5["stats"]["coding_density"] == p6["stats"]["coding_density"] == 87.44
    assert p5["features"][0]["identity"] is None

    merged = merge_annotation(v6, [], sample="S1")
    assert merged["status"] == "ok"
    assert merged["bakta_version"] == "6.0.0"
    assert merged["provenance"]["bakta_version"] == "6.0.0"
    assert merged["features"][0]["identity"] is None

    malformed = merge_annotation({}, [], sample="S1")
    assert malformed["status"] != "ok"
    assert malformed.get("reason") and malformed.get("error")

    empty = merge_annotation({"stats": {"cds": {"count": 0}}, "features": []}, [], sample="S1")
    assert empty["status"] != "ok"
    assert empty.get("reason")


# ---------------------------------------------------------------------------
# P2: engine interval weighting / allele thresholds
# ---------------------------------------------------------------------------


def test_merge_intervals_overlapping_hsp_identity_not_double_weighted():
    h1 = Hit(
        subject_start=1,
        subject_end=100,
        alignment_length=100,
        identity=99.0,
    )
    h2 = Hit(
        subject_start=51,
        subject_end=150,
        alignment_length=100,
        identity=90.0,
    )
    coverage, identity = merge_intervals([h1, h2], subject_length=1000)
    assert coverage == 15.0
    # Union: 100 bp @ 99% + 50 bp @ 90% = 96.0%.
    assert identity == 96.0


def test_classify_allele_custom_thresholds_and_invalid_config():
    assert classify_allele(100.0, 99.92, min_coverage=99.95) != ("exact", 90)
    assert classify_allele(100.0, 100.0, min_identity=100.0) == ("exact", 90)
    with pytest.raises(ValueError):
        classify_allele(100.0, 100.0, min_identity=100.01)
    with pytest.raises(ValueError):
        classify_allele(100.0, 100.0, min_coverage=100.01)
