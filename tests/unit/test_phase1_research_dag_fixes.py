"""Regression tests for review 16 phase 1 fixes (research DAG/reporting/phylo/figures).

These tests cover the pieces owned by the research-layer batch; the executor
itself (``tasks/engine/dag_engine.py``) is separately owned and tracked for the
cache-key/checkpoint follow-ups.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import zlib
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from bacmap.research import figure_checks, figure_template, phylo, render, report_dag
from bacmap.research.dag import ResearchDag, dag_problems
from bacmap.research.dagstore import ArtifactCorruptionError, DagStore
from bacmap.research.models import StatResult
from bacmap.research.numeric_audit import audit_numbers
from bacmap.research.operators import get_operator, unregister
from bacmap.research.operators.builtin import (
    MAX_SCRIPT_RESULT_BYTES,
    render_env_dockerfile,
)
from bacmap.research.operators.spec import (
    OperatorContext,
    OperatorError,
    PortType,
    SandboxRequest,
    SandboxResult,
    operator,
)

# ---------------------------------------------------------------------------
# Shared fixtures/helpers
# ---------------------------------------------------------------------------

TABLE = {
    "gene_pos_resistant": 30,
    "gene_pos_susceptible": 5,
    "gene_neg_resistant": 10,
    "gene_neg_susceptible": 55,
}


def _stat(**overrides: Any) -> StatResult:
    base = StatResult(
        session_id="",
        table=dict(TABLE),
        odds_ratio=5.0,
        ci_low=1.8,
        ci_high=13.9,
        p_value=0.002,
        n=100,
        diagnostics=[],
    )
    return base.model_copy(update=overrides)


def _table_input(stat: StatResult | None = None) -> dict[str, Any]:
    return {
        "run_id": "run-1",
        "gene": "blaCTX-M-15",
        "test_name": "meropenem",
        "stat": (stat or _stat()).model_dump(mode="json"),
    }


def _operator_ctx(
    home: Path,
    *,
    params: dict[str, Any],
    inputs: dict[str, Any] | None = None,
    input_artifacts: dict[str, str] | None = None,
    runner: Any = None,
    data_class: int | None = None,
    task_id: str = "t1",
    node_id: str = "n1",
) -> OperatorContext:
    return OperatorContext(
        home=home,
        task_id=task_id,
        node_id=node_id,
        params=params,
        inputs=inputs or {},
        input_artifacts=input_artifacts or {},
        workdir=home / "work",
        runner=runner,
        data_class=data_class,
    )


# ---------------------------------------------------------------------------
# P1: DAG data classes / artifact metadata
# ---------------------------------------------------------------------------


class _Phase1Params(BaseModel):
    pass


def test_dag_validation_rejects_cross_level_edge() -> None:
    @operator(
        name="test.phase1_high",
        version="1.0",
        doc="D3 output",
        inputs={},
        outputs={"out": PortType.TABLE},
        params=_Phase1Params,
        data_class=3,
    )
    def _high(ctx: OperatorContext) -> dict[str, Any]:
        return {"out": {}}

    @operator(
        name="test.phase1_low",
        version="1.0",
        doc="D2 input",
        inputs={"in": PortType.TABLE},
        outputs={"out": PortType.TABLE},
        params=_Phase1Params,
        data_class=2,
    )
    def _low(ctx: OperatorContext) -> dict[str, Any]:
        return {"out": {}}

    try:
        dag = ResearchDag.model_validate(
            {
                "schema": "bacmap.research.dag/1",
                "data_class": 3,
                "nodes": [
                    {"id": "hi", "op": "test.phase1_high@1.0", "params": {}},
                    {
                        "id": "lo",
                        "op": "test.phase1_low@1.0",
                        "params": {},
                        "inputs": {"in": "hi.out"},
                    },
                ],
            }
        )
        problems = dag_problems(dag)
        assert any(
            "node lo.in" in problem
            and "D3" in problem
            and "D2" in problem
            for problem in problems
        )
    finally:
        unregister("test.phase1_high@1.0")
        unregister("test.phase1_low@1.0")


def test_artifact_data_class_uses_max_level_not_first_writer(tmp_path: Path) -> None:
    with DagStore(tmp_path) as store:
        low_first = store.put_artifact(
            type_="Table", value={"same": 1}, task_id="t-low", node_id="n", data_class=2
        )
        assert store.artifact_data_class(low_first) == 2
        high_second = store.put_artifact(
            type_="Table", value={"same": 1}, task_id="t-high", node_id="n", data_class=3
        )
        assert high_second == low_first
        assert store.artifact_data_class(low_first) == 3
        metadata = store.artifact_metadata(low_first)
        assert metadata is not None and metadata["data_class"] == 3

        high_first = store.put_artifact(
            type_="Table", value={"other": 2}, task_id="t-high", node_id="n", data_class=4
        )
        low_second = store.put_artifact(
            type_="Table", value={"other": 2}, task_id="t-low", node_id="n", data_class=1
        )
        assert low_second == high_first
        assert store.artifact_data_class(high_first) == 4


def test_figure_forest_source_carries_plan_data_class(tmp_path: Path) -> None:
    op = get_operator("figure.forest@1.0")
    table = _table_input()
    direct = op.fn(
        _operator_ctx(
            tmp_path,
            params={},
            inputs={"table": table},
            data_class=3,
        )
    )
    assert direct["figure"]["source"]["data_class"] == 3

    with DagStore(tmp_path) as store:
        store.ensure_run("t3", "hash-3", 3)
        table_id = store.put_artifact(
            type_="Table", value=table, task_id="t3", node_id="assoc", data_class=3
        )
    ledger = op.fn(
        _operator_ctx(
            tmp_path,
            params={},
            inputs={"table": table},
            input_artifacts={"table": table_id},
            task_id="t3",
        )
    )
    assert ledger["figure"]["source"]["data_class"] == 3


# ---------------------------------------------------------------------------
# P1/P2: figure quality gate (PNG + SVG + formats + DPI floor)
# ---------------------------------------------------------------------------


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (
        len(body).to_bytes(4, "big")
        + kind
        + body
        + (zlib.crc32(kind + body) & 0xFFFFFFFF).to_bytes(4, "big")
    )


def _png_bytes(
    *,
    width: int = 8,
    height: int = 6,
    bit_depth: int = 8,
    color_type: int = 2,
    phys: bytes | None = None,
) -> bytes:
    ppm = round(300 / 0.0254)
    if phys is None:
        phys = ppm.to_bytes(4, "big") * 2 + b"\x01"
    ihdr = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + bytes([bit_depth, color_type, 0, 0, 0])
    )
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if phys != b"":
        parts.append(_chunk(b"pHYs", phys))
    parts.extend([_chunk(b"IDAT", zlib.compress(b"")), _chunk(b"IEND", b"")])
    return b"".join(parts)


def _file(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


@pytest.mark.parametrize(
    "phys",
    [
        round(300 / 0.0254).to_bytes(4, "big") * 2 + b"\x00",  # unit=0
        round(300 / 0.0254).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + b"\x01",  # y axis too low
        (0).to_bytes(4, "big")
        + round(300 / 0.0254).to_bytes(4, "big")
        + b"\x01",  # x=0
    ],
)
def test_png_quality_gate_rejects_invalid_phys_axes(tmp_path: Path, phys: bytes) -> None:
    problems = figure_checks.validate_output(
        _file(tmp_path, "bad-phys.png", _png_bytes(phys=phys)), min_dpi=300
    )
    assert problems


@pytest.mark.parametrize(
    ("bit_depth", "color_type"),
    [(0, 2), (16, 3), (4, 2), (8, 9)],
)
def test_png_quality_gate_rejects_invalid_depth_color_combo(
    tmp_path: Path, bit_depth: int, color_type: int
) -> None:
    problems = figure_checks.validate_output(
        _file(
            tmp_path,
            "bad-color.png",
            _png_bytes(bit_depth=bit_depth, color_type=color_type),
        ),
        min_dpi=300,
    )
    assert problems


def test_png_quality_gate_rejects_huge_dimensions_and_enforces_floor(
    tmp_path: Path,
) -> None:
    huge = figure_checks.validate_output(
        _file(tmp_path, "huge.png", _png_bytes(width=200_000, height=6)),
        min_dpi=300,
    )
    assert any("尺寸" in problem for problem in huge)
    low = figure_checks.validate_output(
        _file(tmp_path, "low.png", _png_bytes(width=8, height=6)), min_dpi=1
    )
    # 300 dpi payload passes even when the caller tries to lower the floor...
    assert low == []
    low_dpi = _png_bytes(
        phys=(round(72 / 0.0254).to_bytes(4, "big") * 2 + b"\x01")
    )
    problems = figure_checks.validate_output(
        _file(tmp_path, "72.png", low_dpi), min_dpi=1
    )
    assert any("300" in problem and "72" in problem for problem in problems)


@pytest.mark.parametrize(
    "svg",
    [
        "<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
        "<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>",
        "<svg xmlns='http://www.w3.org/2000/svg'><foreignObject><div/></foreignObject></svg>",
        "<svg xmlns='http://www.w3.org/2000/svg'><image href='https://evil/x.png'/></svg>",
        (
            "<svg xmlns='http://www.w3.org/2000/svg'"
            " xmlns:xlink='http://www.w3.org/1999/xlink'>"
            "<image xlink:href='https://evil/x.png'/></svg>"
        ),
        (
            "<svg xmlns='http://www.w3.org/2000/svg'><rect"
            " fill='url(https://evil/pattern)'/></svg>"
        ),
        "<svg xmlns='http://www.w3.org/2000/svg'><style>@import 'https://evil/x.css';</style></svg>",
        "<svg><rect/></svg>",
        "<html xmlns='http://www.w3.org/1999/xhtml'/>",
    ],
)
def test_svg_quality_gate_rejects_active_or_wrong_namespace(
    tmp_path: Path, svg: str
) -> None:
    problems = figure_checks.validate_output(
        _file(tmp_path, "bad.svg", svg.encode()), min_dpi=300
    )
    assert problems


def test_svg_quality_gate_accepts_internal_fragment_and_rejects_unknown_format(
    tmp_path: Path,
) -> None:
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg'>"
        "<defs><marker id='arrow'></marker></defs>"
        "<line marker-end='url(#arrow)'/></svg>"
    )
    assert (
        figure_checks.validate_output(_file(tmp_path, "ok.svg", svg.encode()), min_dpi=300)
        == []
    )
    problems = figure_checks.validate_output(
        _file(tmp_path, "bad.tiff", b"II*\x00"), min_dpi=300
    )
    assert any("不支持的图片格式" in problem for problem in problems)
    template = figure_template.render_template()
    assert "max(300" in template


# ---------------------------------------------------------------------------
# P1: script.python result.json containment/FIFO/size safety + env digest
# ---------------------------------------------------------------------------


def _script_ctx(
    tmp_path: Path, runner: Any, *, inputs: dict[str, Any] | None = None
) -> OperatorContext:
    return _operator_ctx(
        tmp_path,
        params={"code": "print('x')", "objective": "", "image": "img"},
        inputs=inputs or {},
        runner=runner,
        data_class=3,
    )


def test_script_python_rejects_symlink_fifo_oversize_and_nan(tmp_path: Path) -> None:
    op = get_operator("script.python@1.0")

    def _symlink(request: SandboxRequest) -> SandboxResult:
        target = request.workspace.parent / "outside.json"
        target.write_text('{"secret": true}', encoding="utf-8")
        (request.workspace / "result.json").symlink_to(target)
        return SandboxResult(returncode=0, backend="fake")

    with pytest.raises(OperatorError) as exc:
        op.fn(_script_ctx(tmp_path, _symlink))
    assert exc.value.code == "invalid_result"

    def _fifo(request: SandboxRequest) -> SandboxResult:
        os.mkfifo(request.workspace / "result.json")
        return SandboxResult(returncode=0, backend="fake")

    with pytest.raises(OperatorError) as exc:
        op.fn(_script_ctx(tmp_path, _fifo))
    assert exc.value.code == "invalid_result"

    def _oversize(request: SandboxRequest) -> SandboxResult:
        (request.workspace / "result.json").write_bytes(
            b"{" + b" " * (MAX_SCRIPT_RESULT_BYTES + 10) + b"}"
        )
        return SandboxResult(returncode=0, backend="fake")

    with pytest.raises(OperatorError) as exc:
        op.fn(_script_ctx(tmp_path, _oversize))
    assert exc.value.code == "invalid_result"
    assert "exceeds" in exc.value.message

    def _nan(request: SandboxRequest) -> SandboxResult:
        (request.workspace / "result.json").write_text('{"x": NaN}', encoding="utf-8")
        return SandboxResult(returncode=0, backend="fake")

    with pytest.raises(OperatorError) as exc:
        op.fn(_script_ctx(tmp_path, _nan))
    assert exc.value.code == "invalid_result"


def test_script_python_uses_env_digest_and_rejects_bare_tag(tmp_path: Path) -> None:
    op = get_operator("script.python@1.0")
    digest = "sha256:" + "a" * 64
    pinned = f"bacmap-env:abc@{digest}"
    seen: list[SandboxRequest] = []

    def _runner(request: SandboxRequest) -> SandboxResult:
        seen.append(request)
        (request.workspace / "result.json").write_text('{"ok": true}', encoding="utf-8")
        return SandboxResult(returncode=0, backend="fake")

    out = op.fn(
        _script_ctx(
            tmp_path,
            _runner,
            inputs={
                "env": {
                    "image": pinned,
                    "tag": "bacmap-env:abc",
                    "digest": digest,
                }
            },
        )
    )
    assert seen and seen[0].image == pinned
    assert out["log"]["env_digest"] == digest

    called: list[int] = []

    def _should_not_run(request: SandboxRequest) -> SandboxResult:
        called.append(1)
        return SandboxResult(returncode=0, backend="fake")

    with pytest.raises(OperatorError) as exc:
        op.fn(
            _script_ctx(
                tmp_path,
                _should_not_run,
                inputs={"env": {"image": "python:3.12-slim", "digest": ""}},
            )
        )
    assert exc.value.code == "invalid_env"
    assert called == []


# ---------------------------------------------------------------------------
# P1: English IMRAD direction / non-estimable / localized missing values
# ---------------------------------------------------------------------------


def test_imrad_direction_and_significance_are_consistent() -> None:
    susceptibility = _stat(odds_ratio=0.2, ci_low=0.05, ci_high=0.8, p_value=0.03)
    rendered = report_dag.render_imrad_manuscript(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=susceptibility,
        table_artifact="sha256:aaaa",
        figure_artifact="sha256:bbbb",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    md = rendered["markdown"]
    assert "associated with meropenem susceptibility" in md
    assert "statistically significantly associated with meropenem resistance" not in md
    assert rendered["claims"][-1]["wording"] == (
        "carriage was significantly associated with susceptibility"
    )
    assert audit_numbers(md, rendered["slots"]) == []
    assert rendered["slots"]["interpretation"] == {
        "estimable": True,
        "significant": True,
        "direction": "susceptibility",
    }

    resistance = _stat(odds_ratio=5.0, ci_low=1.8, ci_high=13.9, p_value=0.002)
    rendered_r = report_dag.render_imrad_manuscript(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=resistance,
        table_artifact="sha256:aaaa",
        figure_artifact="sha256:bbbb",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert "statistically significantly associated with meropenem resistance" in (
        rendered_r["markdown"]
    )
    assert rendered_r["claims"][-1]["wording"] == (
        "carriage was significantly associated with resistance"
    )

    not_sig = _stat(odds_ratio=2.0, ci_low=0.5, ci_high=8.0, p_value=0.4)
    rendered_ns = report_dag.render_imrad_manuscript(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=not_sig,
        table_artifact="sha256:aaaa",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert "no statistically significant association between blaCTX-M-15 carriage" in (
        rendered_ns["markdown"]
    )
    assert rendered_ns["claims"][-1]["wording"] == (
        "no statistically significant association was observed"
    )


@pytest.mark.parametrize(
    "stat",
    [
        _stat(odds_ratio=None, ci_low=None, ci_high=None, p_value=None),
        _stat(odds_ratio=5.0, p_value=None),
        _stat(odds_ratio=5.0, p_value=0.01, n=0),
    ],
)
def test_imrad_non_estimable_localizes_missing_and_avoids_claims(
    stat: StatResult,
) -> None:
    rendered = report_dag.render_imrad_manuscript(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=stat,
        table_artifact="sha256:aaaa",
        figure_artifact="sha256:bbbb",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    md = rendered["markdown"]
    claims_json = json.dumps(rendered["claims"], ensure_ascii=False)
    assert "无法估计" not in md
    assert "无法估计" not in claims_json
    if stat.odds_ratio is None or stat.p_value is None:
        assert "not estimable" in md
    assert "insufficient to estimate an association" in md
    assert "do not provide a baseline for genomic resistance prediction" in md or (
        "do not establish a baseline for genomic resistance prediction" in md
    )
    assert rendered["slots"]["interpretation"]["estimable"] is False
    assert audit_numbers(md, rendered["slots"]) == []


def test_verdict_shared_between_chinese_and_english() -> None:
    susceptibility = _stat(odds_ratio=0.2, ci_low=0.05, ci_high=0.8, p_value=0.03)
    assert "负关联" in render.verdict_zh(susceptibility)
    assert render.verdict_en(susceptibility) == (
        "carriage was significantly associated with susceptibility"
    )
    zh = report_dag.render_surveillance_report(
        run_id="run-1",
        gene="blaCTX-M-15",
        drug="meropenem",
        stat=susceptibility,
        table_artifact="sha256:aaaa",
        generated_at="2026-01-01T00:00:00+00:00",
    )
    assert "负关联" in zh["markdown"]


# ---------------------------------------------------------------------------
# P1/P2: phylo dates validation, profile binding, IQ-TREE/BEAST2 support matrix
# ---------------------------------------------------------------------------


@pytest.fixture
def alignment(tmp_path: Path) -> Path:
    path = tmp_path / "aln.fasta"
    path.write_text(
        ">t1\nACGTACGTACGT\n"
        ">t2\nACGTACGTACGA\n"
        ">t3\nACGTTCGTACGT\n"
        ">t4\nACGTACGTTCGT\n",
        encoding="utf-8",
    )
    return path


def _dates_file(tmp_path: Path, lines: list[str], name: str = "dates.tsv") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


_ALL_DATES = [
    "t1\t2020-01-01",
    "t2\t2021-01-01",
    "t3\t2022-01-01",
    "t4\t2024-01-01",
]


def test_phylo_dates_reject_bad_inputs(alignment: Path, tmp_path: Path) -> None:
    cases = [
        (["t1\t2020-01-01", "t1\t2021-01-01"], "duplicate"),
        (["t1\t2020-01-01", "t2\t"], "empty date"),
        (["t1\t2024-9-1"], "ISO"),
        (["t1\t2020-01-01\textra"], "exactly taxon and date"),
        (["t5\t2020-01-01", *_ALL_DATES], "unknown"),
        (["t1\t2020-01-01", "t2\t2021-01-01"], "cover all"),
    ]
    for idx, (lines, match) in enumerate(cases):
        path = _dates_file(tmp_path, lines, f"bad-{idx}.tsv")
        with pytest.raises(phylo.PhyloError, match=match):
            phylo.profile_alignment(alignment, dates=path)


def test_phylo_dates_leading_comment_and_profile_hash_binding(
    alignment: Path, tmp_path: Path
) -> None:
    first = _dates_file(
        tmp_path,
        ["  # leading-space comment", *_ALL_DATES],
        "first.tsv",
    )
    profile_one = phylo.profile_alignment(alignment, dates=first)
    assert profile_one.has_dates
    assert profile_one.date_min == "2020-01-01"
    assert profile_one.date_max == "2024-01-01"
    assert profile_one.dates["t2"] == "2021-01-01"
    assert profile_one.dates_sha256

    middle_changed = _dates_file(
        tmp_path,
        [
            "t1\t2020-01-01",
            "t2\t2021-06-01",
            "t3\t2022-06-01",
            "t4\t2024-01-01",
        ],
        "middle.tsv",
    )
    profile_two = phylo.profile_alignment(alignment, dates=middle_changed)
    assert profile_two.date_min == profile_one.date_min
    assert profile_two.date_max == profile_one.date_max
    assert profile_two.dates_sha256 != profile_one.dates_sha256
    assert profile_two.sha256() != profile_one.sha256()

    plan = phylo.recommend_plan(profile_one, "ml")
    issues = phylo.validate_plan(plan, profile_two)
    assert any("different alignment profile" in issue for issue in issues)
    with pytest.raises(phylo.PhyloError, match="invalid plan"):
        phylo.render_iqtree_command(
            plan, alignment, "run", profile=profile_two
        )


def test_iqtree_command_validates_and_renders_rate_heterogeneity(
    alignment: Path,
) -> None:
    profile = phylo.profile_alignment(alignment)
    plan = phylo.recommend_plan(profile, "ml")
    cmd = phylo.render_iqtree_command(plan, alignment, "run", profile=profile)
    model = cmd[cmd.index("-m") + 1]
    assert model == "MFP+G"

    plus_i = plan.model_copy(update={"rate_heterogeneity": ["+I"]})
    assert phylo.validate_plan(plus_i, profile) == []
    cmd_i = phylo.render_iqtree_command(plus_i, alignment, "run", profile=profile)
    assert cmd_i[cmd_i.index("-m") + 1] == "MFP+I"
    both = plan.model_copy(update={"rate_heterogeneity": ["+G", "+I"]})
    cmd_both = phylo.render_iqtree_command(both, alignment, "run", profile=profile)
    assert cmd_both[cmd_both.index("-m") + 1] == "MFP+I+G"

    partition_plan = plan.model_copy(update={"partitions": "by_gene"})
    assert any("partitions" in issue for issue in phylo.validate_plan(partition_plan, profile))
    with pytest.raises(phylo.UnsupportedPlanError, match="partitions"):
        phylo.render_iqtree_command(partition_plan, alignment, "run", profile=profile)

    bad_bootstrap = plan.model_copy(update={"bootstrap": 100_001})
    assert any("bootstrap" in issue for issue in phylo.validate_plan(bad_bootstrap, profile))
    with pytest.raises(phylo.PhyloError, match="bootstrap"):
        phylo.render_iqtree_command(bad_bootstrap, alignment, "run", profile=profile)

    bad_hash = plan.model_copy(update={"profile_sha256": "0" * 64})
    with pytest.raises(phylo.PhyloError, match="different alignment profile"):
        phylo.render_iqtree_command(bad_hash, alignment, "run", profile=profile)

    bad_outgroup = plan.model_copy(update={"outgroup": "nope"})
    with pytest.raises(phylo.PhyloError, match="outgroup"):
        phylo.render_iqtree_command(bad_outgroup, alignment, "run")
    with pytest.raises(phylo.PhyloError, match="outgroup"):
        phylo.render_iqtree_command(bad_outgroup, alignment, "run", profile=profile)

    ml_clock = plan.model_copy(update={"clock_model": "strict"})
    assert any("clock_model" in issue for issue in phylo.validate_plan(ml_clock, profile))


def test_beast2_xml_explicit_metadata_and_dated_rejection(
    alignment: Path, tmp_path: Path
) -> None:
    profile = phylo.profile_alignment(alignment)
    plan = phylo.recommend_plan(profile, "bayesian")
    out = tmp_path / "beast.xml"
    result = phylo.render_beast2_xml(plan, profile, out)
    xml = out.read_text(encoding="utf-8")
    assert f"seed={plan.seed}" in xml
    assert f"burn_in={plan.burn_in}" in xml
    assert "frequency_model=uniform-fixed-0.25" in xml
    assert 'estimate="false" name="freqs"' in xml
    assert result["seed"] == plan.seed
    assert result["burn_in"] == plan.burn_in

    dated_profile = phylo.profile_alignment(
        alignment, dates=_dates_file(tmp_path, _ALL_DATES)
    )
    dated_plan = phylo.recommend_plan(dated_profile, "bayesian")
    assert any(
        "date" in issue.lower()
        for issue in phylo.validate_plan(dated_plan, dated_profile)
    )
    with pytest.raises(phylo.UnsupportedPlanError, match="tip dates"):
        phylo.render_beast2_xml(dated_plan, dated_profile, tmp_path / "dated.xml")

    for update, match in [
        ({"rate_heterogeneity": ["+I"]}, "rate"),
        ({"partitions": "by_gene"}, "unpartitioned"),
        ({"substitution_model": "MFP"}, "substitution model"),
        ({"outgroup": "t1"}, "outgroup"),
    ]:
        bad = plan.model_copy(update=update)
        assert phylo.validate_plan(bad, profile)
        with pytest.raises(phylo.UnsupportedPlanError, match=match):
            phylo.render_beast2_xml(bad, profile, tmp_path / "bad.xml")


# ---------------------------------------------------------------------------
# P2: artifact readback integrity / containment / strict JSON
# ---------------------------------------------------------------------------


def test_artifact_load_rejects_tamper_delete_and_escape(tmp_path: Path) -> None:
    with DagStore(tmp_path) as store:
        aid = store.put_artifact(
            type_="Table", value={"a": 1}, task_id="t1", node_id="n1", data_class=2
        )
        metadata = store.artifact_metadata(aid)
        assert metadata is not None
        artifact_path = tmp_path / str(metadata["path"])
        artifact_path.write_bytes(b'{"type":"Table","value":{"a":2}}')
        with pytest.raises(ArtifactCorruptionError, match="hash mismatch"):
            store.load_artifact(aid)

        artifact_path.write_bytes(b"")
        with pytest.raises(ArtifactCorruptionError, match="hash mismatch"):
            store.load_artifact(aid)

        artifact_path.unlink()
        with pytest.raises(ArtifactCorruptionError, match="missing"):
            store.load_artifact(aid)
        db_path = store.db

    outside = tmp_path / "outside.json"
    outside.write_bytes(artifact_path.read_bytes() if artifact_path.exists() else b"{}")
    with sqlite3.connect(db_path) as conn:
        for bad_path in (str(outside), "../outside.json"):
            conn.execute(
                "UPDATE dag_artifacts SET path = ? WHERE artifact_id = ?",
                (bad_path, aid),
            )
            conn.commit()
            with DagStore(tmp_path) as store, pytest.raises(ArtifactCorruptionError):
                store.load_artifact(aid)


def test_artifact_load_rejects_symlink_and_non_finite_json(tmp_path: Path) -> None:
    with DagStore(tmp_path) as store:
        aid = store.put_artifact(
            type_="Table", value={"a": 1}, task_id="t1", node_id="n1", data_class=2
        )
        metadata = store.artifact_metadata(aid)
        assert metadata is not None
        artifact_path = tmp_path / str(metadata["path"])
        outside = tmp_path / "outside.json"
        outside.write_bytes(artifact_path.read_bytes())
        artifact_path.unlink()
        artifact_path.symlink_to(outside)
        with pytest.raises(ArtifactCorruptionError, match="symlink"):
            store.load_artifact(aid)
        artifact_path.unlink()
        db_path = store.db

    payload = b'{"type":"Table","value":NaN}'
    digest = hashlib.sha256(payload).hexdigest()
    nan_id = f"sha256:{digest}"
    nan_path = tmp_path / "artifacts" / digest[:2] / f"{digest}.json"
    nan_path.parent.mkdir(parents=True, exist_ok=True)
    nan_path.write_bytes(payload)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO dag_artifacts (artifact_id, type, sha256, path, producer_task,"
            " producer_node, data_class, size_bytes, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                nan_id,
                "Table",
                digest,
                str(nan_path.relative_to(tmp_path)),
                "t1",
                "n1",
                2,
                len(payload),
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    with DagStore(tmp_path) as store:
        with pytest.raises(ArtifactCorruptionError, match="strict JSON"):
            store.load_artifact(nan_id)
        with pytest.raises(ValueError):
            store.put_artifact(
                type_="Table", value=float("nan"), task_id="t1", node_id="n1"
            )


# ---------------------------------------------------------------------------
# P2: deterministic DAG export selection helper
# ---------------------------------------------------------------------------


def _svg_payload(name: str) -> dict[str, Any]:
    return {
        "format": "svg",
        "figure_id": name,
        "data": f"<svg xmlns='http://www.w3.org/2000/svg'><title>{name}</title></svg>",
    }


def _text_payload(
    template: str, title: str, evidence: list[str]
) -> dict[str, Any]:
    return {
        "format": "markdown",
        "template": template,
        "markdown": f"# {title}\n\n![Figure 1](figure.svg)\n",
        "slots": {},
        "claims": [
            {"claim_type": "association", "wording": title, "evidence": evidence}
        ],
    }


def test_export_selection_follows_node_edge_and_claims(tmp_path: Path) -> None:
    dag = ResearchDag.model_validate(
        {
            "schema": "bacmap.research.dag/1",
            "nodes": [
                {"id": "forestA", "op": "figure.forest@1.0", "params": {}},
                {"id": "forestB", "op": "figure.forest@1.0", "params": {}},
                {
                    "id": "report",
                    "op": "text.report@1.0",
                    "params": {},
                    "inputs": {"figure": "forestA.figure"},
                },
                {
                    "id": "manuscript",
                    "op": "text.manuscript@1.0",
                    "params": {},
                    "inputs": {"figure": "forestB.figure"},
                },
            ],
        }
    )
    with DagStore(tmp_path) as store:
        store.ensure_run("t1", "hash", 2)
        fig_a = store.put_artifact(
            type_="Figure", value=_svg_payload("figA"), task_id="t1", node_id="forestA"
        )
        fig_b = store.put_artifact(
            type_="Figure", value=_svg_payload("figB"), task_id="t1", node_id="forestB"
        )
        text_report = store.put_artifact(
            type_="Text",
            value=_text_payload("surveillance-zh", "report A", [fig_a]),
            task_id="t1",
            node_id="report",
        )
        text_manuscript = store.put_artifact(
            type_="Text",
            value=_text_payload("imrad-en", "manuscript B", [fig_b]),
            task_id="t1",
            node_id="manuscript",
        )
        # Insert rows in an order that deliberately differs from DAG order.
        for node_id, op, outputs in [
            ("forestB", "figure.forest@1.0", {"figure": fig_b}),
            ("manuscript", "text.manuscript@1.0", {"text": text_manuscript}),
            ("forestA", "figure.forest@1.0", {"figure": fig_a}),
            ("report", "text.report@1.0", {"text": text_report}),
        ]:
            store.mark_running("t1", node_id, op)
            store.mark_succeeded("t1", node_id, outputs)

        with pytest.raises(ValueError, match="multiple terminal Text"):
            report_dag.select_export_selection(store, "t1", dag=dag)

        selected_report = report_dag.select_export_selection(
            store, "t1", node_id="report", dag=dag
        )
        assert selected_report["text_artifact"] == text_report
        assert selected_report["figure_artifact"] == fig_a
        assert selected_report["figure"]["figure_id"] == "figA"
        assert selected_report["filename"] == "report.md"

        selected_manuscript = report_dag.select_export_selection(
            store, "t1", node_id="manuscript", dag=dag
        )
        assert selected_manuscript["text_artifact"] == text_manuscript
        assert selected_manuscript["figure_artifact"] == fig_b
        assert selected_manuscript["filename"] == "manuscript.md"

    # Wrong figure format and claim-edge mismatch must fail loudly.
    with DagStore(tmp_path) as store:
        store.ensure_run("t2", "hash2", 2)
        fig_png = store.put_artifact(
            type_="Figure",
            value={"format": "png", "figure_id": "png1", "data": "not svg"},
            task_id="t2",
            node_id="forestP",
        )
        text_bad = store.put_artifact(
            type_="Text",
            value=_text_payload("surveillance-zh", "bad fmt", [fig_png]),
            task_id="t2",
            node_id="report",
        )
        for node_id, op, outputs in [
            ("forestP", "figure.forest@1.0", {"figure": fig_png}),
            ("report", "text.report@1.0", {"text": text_bad}),
        ]:
            store.mark_running("t2", node_id, op)
            store.mark_succeeded("t2", node_id, outputs)
        single = ResearchDag.model_validate(
            {
                "schema": "bacmap.research.dag/1",
                "nodes": [
                    {"id": "forestP", "op": "figure.forest@1.0", "params": {}},
                    {
                        "id": "report",
                        "op": "text.report@1.0",
                        "params": {},
                        "inputs": {"figure": "forestP.figure"},
                    },
                ],
            }
        )
        with pytest.raises(ValueError, match="expected 'svg'"):
            report_dag.select_export_selection(store, "t2", dag=single)

    with DagStore(tmp_path) as store:
        store.ensure_run("t3", "hash3", 2)
        fig_edge = store.put_artifact(
            type_="Figure",
            value=_svg_payload("edge"),
            task_id="t3",
            node_id="forest",
        )
        fig_other = store.put_artifact(
            type_="Figure",
            value=_svg_payload("other"),
            task_id="t3",
            node_id="forest2",
        )
        text_mismatch = store.put_artifact(
            type_="Text",
            value=_text_payload("surveillance-zh", "mismatch", [fig_other]),
            task_id="t3",
            node_id="report",
        )
        for node_id, op, outputs in [
            ("forest", "figure.forest@1.0", {"figure": fig_edge}),
            ("forest2", "figure.forest@1.0", {"figure": fig_other}),
            ("report", "text.report@1.0", {"text": text_mismatch}),
        ]:
            store.mark_running("t3", node_id, op)
            store.mark_succeeded("t3", node_id, outputs)
        mismatch_dag = ResearchDag.model_validate(
            {
                "schema": "bacmap.research.dag/1",
                "nodes": [
                    {"id": "forest", "op": "figure.forest@1.0", "params": {}},
                    {
                        "id": "report",
                        "op": "text.report@1.0",
                        "params": {},
                        "inputs": {"figure": "forest.figure"},
                    },
                ],
            }
        )
        with pytest.raises(ValueError, match="not bound"):
            report_dag.select_export_selection(store, "t3", dag=mismatch_dag)


# ---------------------------------------------------------------------------
# P2: env.build tag namespace / digest binding / mirrors / Dockerfile validation
# ---------------------------------------------------------------------------


class _BuildRunner:
    def __init__(self, image_id: str = "sha256:" + "b" * 64) -> None:
        self.image_id = image_id
        self.requests: list[SandboxRequest] = []

    def __call__(self, request: SandboxRequest) -> SandboxResult:
        self.requests.append(request)
        return SandboxResult(
            returncode=0,
            stdout="ok",
            stderr="",
            backend="build",
            image_id=self.image_id,
        )


def _env_params(**overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "base": "python:3.12-slim",
        "apt": [],
        "pip": [],
        "script": "",
        "tag": "",
    }
    params.update(overrides)
    return params


def _write_env_config(tmp_path: Path, *, mirrors: str, proxy: str = "") -> None:
    (tmp_path / "config.toml").write_text(
        "[research.env]\n"
        "allow_network = true\n"
        f"mirrors = {mirrors}\n"
        + (f"proxy = {proxy}\n" if proxy else ""),
        encoding="utf-8",
    )


def test_env_build_validates_tag_namespace_and_digest_binding(tmp_path: Path) -> None:
    _write_env_config(tmp_path, mirrors="['https://pypi.internal/simple']")
    op = get_operator("env.build@1.0")
    runner = _BuildRunner()

    for bad_tag, codes in [
        ("latest", {"invalid_params", "invalid_tag"}),
        ("evil/image:latest", {"invalid_params", "invalid_tag"}),
        ("bacmap-env:latest", {"invalid_tag"}),
    ]:
        with pytest.raises(OperatorError) as exc:
            op.fn(_operator_ctx(tmp_path, params=_env_params(tag=bad_tag), runner=runner))
        assert exc.value.code in codes

    params = _env_params(pip=["lifelines==0.30.0"])
    dockerfile = render_env_dockerfile(
        params, pypi="https://pypi.internal/simple"
    )
    digest = hashlib.sha256(dockerfile.encode()).hexdigest()[:12]
    tag = f"bacmap-env:{digest}-tool"
    out = op.fn(
        _operator_ctx(tmp_path, params={**params, "tag": tag}, runner=runner)
    )
    env = out["env"]
    assert env["tag"] == tag
    assert env["image"] == f"{tag}@sha256:{'b' * 64}"
    assert env["digest"] == "sha256:" + "b" * 64
    assert runner.requests and runner.requests[-1].tag == tag


def test_env_build_validates_mirrors_dockerfile_fields_and_network(tmp_path: Path) -> None:
    op = get_operator("env.build@1.0")
    runner = _BuildRunner()

    bad_configs = [
        ("['https://ok.internal/simple', 'ftp://bad']", ""),
        ("['not a url']", ""),
        ("['https://ok.internal/simple']", "'socks5://proxy:1080'"),
    ]
    for idx, (mirrors, proxy) in enumerate(bad_configs):
        home = tmp_path / f"badcfg-{idx}"
        home.mkdir()
        _write_env_config(home, mirrors=mirrors, proxy=proxy)
        with pytest.raises(OperatorError) as exc:
            op.fn(_operator_ctx(home, params=_env_params(), runner=runner))
        assert exc.value.code == "invalid_mirror"

    _write_env_config(tmp_path, mirrors="['https://pypi.internal/simple']")
    for params in [
        _env_params(base="python:3.12-slim\nRUN evil"),
        _env_params(apt=["curl; rm -rf /"]),
        _env_params(pip=["numpy && evil"]),
    ]:
        with pytest.raises(OperatorError) as exc:
            op.fn(_operator_ctx(tmp_path, params=params, runner=runner))
        assert exc.value.code == "invalid_params"
        with pytest.raises(ValueError):
            render_env_dockerfile(params)

    # network disabled still refuses (existing contract)
    home = tmp_path / "off"
    home.mkdir()
    with pytest.raises(OperatorError) as exc:
        op.fn(_operator_ctx(home, params=_env_params(), runner=runner))
    assert exc.value.code == "network_disabled"
