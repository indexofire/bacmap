"""Wave 5 Batch 5D regression tests: Research Stats, Figures, Reporting, Phylo & Refs."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from bacmap.research import (
    claims,
    dag,
    discovery,
    figure_checks,
    generic,
    hotspot_report,
    models,
    phylo,
    power,
    reference_format,
    reference_lookup,
    references,
    regression,
    report_dag,
    reporting,
    stats,
)
from bacmap.research import (
    config as research_config,
)
from bacmap.research.dagstore import DagStore
from bacmap.research.hotspots import HotspotStore
from bacmap.research.store import ResearchObjectStore, ResearchStore

# ---------------------------------------------------------------------------
# W5-S4-1 (P0): SVG XSS / UTF-16 DTD / SMIL / element.tail / multiline url()
# ---------------------------------------------------------------------------


def test_w5_s4_1_figure_checks_blocks_utf16_dtd_smil_tail_and_multiline_url() -> None:
    utf16_dtd = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE svg [<!ENTITY x "hi">]>'
        '<svg xmlns="http://www.w3.org/2000/svg"><text>&x;</text></svg>'
    ).encode("utf-16")
    assert figure_checks._svg_problems(utf16_dtd)

    smil_xss = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b'<a><set attributeName="href" to="javascript:void(0)"/></a></svg>'
    )
    assert figure_checks._svg_problems(smil_xss)

    style_tail = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b"<style><g/>@import url(https://evil.example/x.css);</style></svg>"
    )
    assert figure_checks._svg_problems(style_tail)

    multiline_url = (
        b'<svg xmlns="http://www.w3.org/2000/svg">'
        b'<style>rect { fill: url("https://evil.example/\nx"); }</style></svg>'
    )
    assert figure_checks._svg_problems(multiline_url)


# ---------------------------------------------------------------------------
# W5-S4-2 (P0): validate_package_spec rejects remote/VCS URLs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil.example/pkg.tar.gz",
        "pkg@https://evil.example/a.whl",
        "git+https://evil.example/repo.git",
        "file:///tmp/pkg.whl",
    ],
)
def test_w5_s4_2_validate_package_spec_rejects_remote_and_vcs_urls(bad: str) -> None:
    with pytest.raises(ValueError):
        research_config.validate_package_spec(bad)


# ---------------------------------------------------------------------------
# W5-S4-3 (P1): BEAST2 XML unique IDs, +G gammaShape in <state>, IQ-TREE -B 0
# ---------------------------------------------------------------------------


def test_w5_s4_3_beast2_xml_unique_ids_gamma_state_and_iqtree_bootstrap_zero(
    tmp_path: Path,
) -> None:
    aln = tmp_path / "aln.fa"
    aln.write_text(">t1\nACGTACGT\n>t2\nACGTTCGT\n>t3\nACCTACGT\n>t4\nACGTACCT\n")
    prof = phylo.profile_alignment(aln)
    plan = phylo.recommend_plan(prof, goal="bayesian")
    out = tmp_path / "beast.xml"
    phylo.render_beast2_xml(plan, prof, out)
    root = ET.fromstring(out.read_text(encoding="utf-8"))  # noqa: S314 — test checks locally rendered XML
    ids = [el.attrib["id"] for el in root.iter() if "id" in el.attrib]
    assert len(ids) == len(set(ids)), f"duplicate XML ids: {ids}"
    state_el = root.find(".//state")
    assert state_el is not None
    state_ids = {el.attrib.get("id") for el in state_el}
    assert "gammaShape.s:alignment" in state_ids

    # Also IQ-TREE2 command must omit -B when bootstrap == 0
    ml_plan = phylo.recommend_plan(prof, goal="ml").model_copy(update={"bootstrap": 0})
    cmd = phylo.render_iqtree_command(ml_plan, aln, "out")
    assert "-B" not in cmd


# ---------------------------------------------------------------------------
# W5-S4-4 (P1): report_dag._verified_svg_payload validates SVG & allows XML prolog
# ---------------------------------------------------------------------------


def test_w5_s4_4_report_dag_verified_svg_blocks_xss_and_accepts_xml_prolog(
    tmp_path: Path,
) -> None:
    store = DagStore(tmp_path)
    store.ensure_run("t1", "h1", 2)
    bad_id = store.put_artifact(
        type_="Figure",
        value={
            "format": "svg",
            "data": '<svg xmlns="http://www.w3.org/2000/svg"><script>x</script></svg>',
        },
        task_id="t1",
        node_id="n1",
        data_class=2,
    )
    ok_id = store.put_artifact(
        type_="Figure",
        value={
            "format": "svg",
            "data": '<?xml version="1.0" encoding="UTF-8"?>\n<svg xmlns="http://www.w3.org/2000/svg"/>',
        },
        task_id="t1",
        node_id="n2",
        data_class=2,
    )
    arts = {str(r["artifact_id"]): r for r in store.list_artifacts("t1")}
    with pytest.raises(ValueError):
        report_dag._verified_svg_payload(
            store, artifacts=arts, figure_artifact_id=bad_id, task_id="t1", text_payload={}
        )
    loaded = report_dag._verified_svg_payload(
        store, artifacts=arts, figure_artifact_id=ok_id, task_id="t1", text_payload={}
    )
    assert loaded["format"] == "svg"


# ---------------------------------------------------------------------------
# W5-S4-5 (P1): build_submission_package confines artifacts to session subdir
# ---------------------------------------------------------------------------


def test_w5_s4_5_submission_package_confines_session_artifacts_and_reports_missing(
    tmp_path: Path,
) -> None:
    home = tmp_path
    with ResearchObjectStore(home) as objs:
        study = objs.create_study("Q", "SAL", 2, "alice")
    with ResearchStore(home) as rs:
        sess = rs.create_session(
            session_id="rs-d2",
            run_id="r1",
            gene="blaCTX-M",
            test_name="CRO",
            profile=next(iter(models.ResearchProfile)),
            status=models.SessionStatus.COMPLETE_TEST,
            data_class=2,
            created_by="alice",
            study_id=study.study_id,
        )
        other_dir = home / "research" / "rs-d4"
        other_dir.mkdir(parents=True, exist_ok=True)
        secret = other_dir / "secret.md"
        secret.write_text("PATIENT SECRET", encoding="utf-8")
        rs.put_artifact(
            models.Artifact(
                session_id=sess.session_id,
                kind=models.ArtifactKind.REPORT,
                path=str(secret),
                sha256=hashlib.sha256(secret.read_bytes()).hexdigest(),
                created_at="2026-01-01T00:00:00Z",
            )
        )
        rs.put_artifact(
            models.Artifact(
                session_id=sess.session_id,
                kind=models.ArtifactKind.FIGURE,
                path=str(home / "research" / sess.session_id / "missing.svg"),
                sha256="0" * 64,
                created_at="2026-01-01T00:00:00Z",
            )
        )

    out_dir = tmp_path / "pkg"
    pkg = reporting.build_submission_package(home, study.study_id, out_dir)
    assert not (out_dir / "artifacts" / sess.session_id / "secret.md").exists()
    assert any(sess.session_id in b for b in pkg.blockers)


# ---------------------------------------------------------------------------
# W5-S4-6 (P1): reference_lookup fail-closed corrupt config, URL & year checks
# ---------------------------------------------------------------------------


def test_w5_s4_6_reference_lookup_fails_closed_and_sanitizes_url_and_year(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.toml").write_text(
        '[llm.data_policy]\ncloud_max_data_class = "D0"\n<<<BAD>>>\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")
    assert reference_lookup.literature_online_available(home=tmp_path) is False

    meta = reference_lookup._crossref_metadata(
        {
            "message": {
                "title": ["Test Paper"],
                "URL": "javascript:void(0)\nER  -",
                "issued": {"date-parts": [[True]]},
            }
        },
        "10.1000/test",
    )
    assert meta["url"] == "https://doi.org/10.1000/test"
    assert meta["year"] is None

    # ReferenceService.add_reference must also reject non-http(s) URLs
    svc = references.ReferenceService(tmp_path)
    with pytest.raises(ValueError, match="url"):
        svc.add_reference(title="Bad URL", url="javascript:alert(1)")


# ---------------------------------------------------------------------------
# W5-S4-7 (P1): reference_format.to_bibtex escapes { } in doi/url/year/note
# ---------------------------------------------------------------------------


def test_w5_s4_7_to_bibtex_prevents_brace_entry_injection() -> None:
    bib = reference_format.to_bibtex(
        {
            "title": "Legit",
            "authors": "Smith J",
            "year": "2025},author={Evil",
            "doi": "10.1000/abc},author={Injected",
            "url": "https://example.com/a}} @article{fake,title={evil}",
            "reference_id": "ref-1},title={bad",
        }
    )
    assert bib.count("@article{") == 1
    assert "author = {Injected}" not in bib


# ---------------------------------------------------------------------------
# W5-S4-8 (P1): power.py zero-cell ResearchError, ratio=inf, partial n1/n2
# ---------------------------------------------------------------------------


def test_w5_s4_8_power_handles_zero_cell_inf_ratio_and_partial_n() -> None:
    st = stats.associate_counts(10, 0, 1, 15)
    with pytest.raises(models.ResearchError):
        power.power_from_stat(st)

    with pytest.raises(ValueError, match="ratio"):
        power.sample_size_two_proportions(p1=0.6, p2=0.2, ratio=float("inf"))

    with pytest.raises(ValueError, match="n1 and n2"):
        power.compute(p1=0.6, p2=0.2, n1=10)


# ---------------------------------------------------------------------------
# W5-S4-9 (P1): regression.py constant outcomes, max_iter=0, sparse non-events, NaN
# ---------------------------------------------------------------------------


def test_w5_s4_9_regression_rejects_constant_outcomes_bad_iter_and_nonfinite_smd() -> None:
    with pytest.raises(ValueError, match="both 0 and 1"):
        regression.fit_logistic([[0.0], [1.0], [0.0], [1.0]], [0, 0, 0, 0], ["x"])

    with pytest.raises(ValueError, match="max_iter"):
        regression.fit_logistic([[0.0], [1.0], [0.0], [1.0]], [0, 1, 0, 1], ["x"], max_iter=0)

    # Sparse non-events (e.g., 12 events, 2 non-events) must also warn
    rows = [[float(i)] for i in range(14)]
    outcomes = [1] * 12 + [0, 0]
    res = regression.fit_logistic(rows, outcomes, ["x"])
    assert any("10" in w for w in res.warnings)

    with pytest.raises(ValueError, match="finite"):
        regression.standardized_mean_difference([1.0, float("inf")], [1.0, 2.0])


# ---------------------------------------------------------------------------
# W5-S4-10 (P1): ClaimType.ASSOCIATION transmission gate & study ref data_class
# ---------------------------------------------------------------------------


def test_w5_s4_10_association_claim_blocks_transmission_and_checks_study_refs(
    tmp_path: Path,
) -> None:
    claim = models.Claim(
        claim_id="clm-1",
        study_id="st-1",
        claim_type=models.ClaimType.ASSOCIATION,
        wording="Strain A was transmitted to patient B",
        evidence_level=models.EvidenceLevel.E2,
    )
    with pytest.raises(ValueError, match="transmission"):
        claims.validate_claim(claim, "approve")

    with ResearchObjectStore(tmp_path) as objs:
        s_d2 = objs.create_study("Q2", "SAL", 2, "alice")
        s_d4 = objs.create_study("Q4", "SAL", 4, "alice")
    c2 = models.Claim(
        claim_id="clm-2",
        study_id=s_d2.study_id,
        claim_type=models.ClaimType.OBSERVATION,
        wording="Observed ST11",
        evidence={"study_id": s_d4.study_id},
    )
    assert claims.claim_max_data_class(tmp_path, c2) == 4


# ---------------------------------------------------------------------------
# W5-S4-11 (P2): generic.py rejects unknown multiple_testing & dedups index features
# ---------------------------------------------------------------------------


def test_w5_s4_11_generic_dedups_index_exposures_and_rejects_unknown_multiple_testing(
    tmp_path: Path,
) -> None:
    feats = generic._normalise_features(
        [
            {"kind": "serotype", "value": "O157"},
            {"kind": "serotype", "name": "serotype", "value": "O157"},
        ],
        kind="exposure",
    )
    assert len(feats) == 1
    assert feats[0]["name"] == "serotype"

    with pytest.raises(models.ResearchError, match="multiple_testing"):
        generic.analyze_association(
            tmp_path,
            {
                "run_id": "r1",
                "exposures": ["blaKPC"],
                "outcomes": ["MEM"],
                "multiple_testing": "bonferroni",
            },
            request=None,
        )


# ---------------------------------------------------------------------------
# W5-S4-12 (P2): Markdown/TSV escaping & hotspot_report empty sha256 verification
# ---------------------------------------------------------------------------


def test_w5_s4_12_markdown_cell_escaping_and_empty_sha256_rejected(tmp_path: Path) -> None:
    assert "\r" not in hotspot_report.markdown_cell("a\rb")
    truncated = hotspot_report.markdown_cell("a" * 159 + "|b", limit=160)
    assert not truncated.endswith("\\…")

    md = reporting.checklist_markdown(
        reporting.Checklist(
            study_id="st-1",
            met=1,
            partial=0,
            missing=0,
            items=[
                reporting.ChecklistItem(
                    item_id="1",
                    section="Intro",
                    requirement="Req",
                    status="met",
                    evidence=["pipe|break\nline2"],
                )
            ],
        )
    )
    assert "pipe\\|break line2" in md

    with HotspotStore(tmp_path) as hs:
        spot = hs.create_hotspot("Test", "Q", [], "alice")
        rpt_file = tmp_path / "research" / "hotspots" / spot.hotspot_id / "r1.md"
        rpt_file.parent.mkdir(parents=True, exist_ok=True)
        rpt_file.write_text("# report\n", encoding="utf-8")
        hs.add_report(
            report_id="rep-1",
            hotspot_id=spot.hotspot_id,
            queryer_id="q-1",
            background="",
            sha256="",
            path=str(rpt_file),
            summary={},
            actor="alice",
        )
    with pytest.raises(ValueError, match="sha256"):
        hotspot_report.read_hotspot_report(tmp_path, spot.hotspot_id, "rep-1")


# ---------------------------------------------------------------------------
# W5-S4-13 (P2 extras): dag.parallel_waves dup nodes, stats/discovery finite OR
# ---------------------------------------------------------------------------


def test_w5_s4_13_parallel_waves_dup_check_and_finite_or_guards() -> None:
    bad_dag = dag.ResearchDag(
        nodes=[
            dag.DagNode(id="n1", op="op.a"),
            dag.DagNode(id="n1", op="op.b"),
        ],
    )
    with pytest.raises(dag.DagValidationError):
        dag.parallel_waves(bad_dag)

    assert stats.e_value_odds_ratio(float("nan")) is None
    assert stats.e_value_odds_ratio(float("inf")) is None
    assert discovery.score_candidate(1.0, float("inf"), 50) == 0.0
    assert discovery.score_candidate(0.01, float("nan"), 50) == 0.0
