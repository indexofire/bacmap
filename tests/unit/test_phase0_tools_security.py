"""Regression tests for the P0/P1/P2 tool-platform boundary findings."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, ClassVar

import pytest

from bacmap import tools
from bacmap.core.analysis import failure_diagnostics as fd
from bacmap.interfaces.mcp import server as mcp_server
from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.mcp.upstream import amr_figure, gaxis
from bacmap.tools import _common, services, tool_catalog
from bacmap.tools import models as tool_models
from bacmap.tools import pipeline as tools_pipeline
from bacmap.tools import registry as tool_registry
from bacmap.tools import seq as tools_seq
from bacmap.tools.spec import DataClass, Effect

CLOUD_D1 = ProfileSpec(McpProfile.CLOUD, DataClass.D1, "test-cloud")
TRUSTED = ProfileSpec(McpProfile.LOCAL_TRUSTED, DataClass.D4, "test-trusted")


def _parse(raw: str) -> dict[str, Any]:
    payload = json.loads(raw)
    assert isinstance(payload, dict)
    return payload


def _tool_names(profile: ProfileSpec, **kwargs: Any) -> set[str]:
    server = mcp_server.build_server(profile=profile, **kwargs)
    return {tool.name for tool in asyncio.run(server.list_tools())}


class TestDiagnoseLogBoundary:
    @pytest.fixture
    def log_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        root = tmp_path / "workflow_logs"
        root.mkdir()
        monkeypatch.setattr(fd, "WORKFLOW_LOG_DIR", root)
        monkeypatch.setattr(tools_pipeline, "_DEPLOYED_WORKFLOWS_DIR", tmp_path / "deployed")
        return root

    def test_data_class_and_mcp_exposure(self, log_root: Path) -> None:
        spec = tool_registry.get("bio_diagnose")
        assert spec.output_data_class == DataClass.D2
        assert "bio_diagnose" not in _tool_names(CLOUD_D1)
        assert "bio_diagnose" in _tool_names(TRUSTED)

    def test_mcp_call_still_works(self, log_root: Path) -> None:
        server = mcp_server.build_server(profile=TRUSTED)
        result = asyncio.run(
            server.call_tool(
                "bio_diagnose",
                {"params": {"stderr_text": "Error locking directory workflow"}},
            )
        )
        payload = json.loads(result.content[0].text)
        assert payload["error_type"] == "lock"

    def test_rejects_arbitrary_paths_symlinks_and_special_files(
        self, log_root: Path, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside.secret"
        outside.write_text("Error: SECRET_TOKEN_VALUE\n")
        raw = tools_pipeline.diagnose_failure({"log_path": str(outside)})
        assert "error" in _parse(raw)
        assert "SECRET_TOKEN_VALUE" not in raw

        link = log_root / "escape.snakemake.log"
        link.symlink_to(outside)
        raw_link = tools_pipeline.diagnose_failure({"log_path": str(link)})
        assert "error" in _parse(raw_link)
        assert "SECRET_TOKEN_VALUE" not in raw_link

        raw_dev = tools_pipeline.diagnose_failure({"log_path": "/dev/zero"})
        assert "error" in _parse(raw_dev)

        fifo = log_root / "pipe.snakemake.log"
        os.mkfifo(fifo)
        raw_fifo = tools_pipeline.diagnose_failure({"log_path": str(fifo)})
        assert "error" in _parse(raw_fifo)

    def test_default_resolves_latest_log_and_redacts_details(
        self, log_root: Path, tmp_path: Path
    ) -> None:
        old = log_root / "2024-01-01T000000Z.snakemake.log"
        old.write_text("Error: command not found\n")
        newest = log_root / "2025-12-31T235959Z.snakemake.log"
        newest.write_text(
            "Error: Missing input files for rule asm: "
            f"{tmp_path}/SECRET_SAMPLE_ID.fasta\n"
        )
        raw = tools_pipeline.diagnose_failure({})
        payload = _parse(raw)
        assert payload["error_type"] == "missing_input"
        assert "SECRET_SAMPLE_ID" not in raw
        assert str(tmp_path) not in raw

        # Passing a server log directory selects the latest file, not read_text(dir).
        raw_dir = tools_pipeline.diagnose_failure({"log_path": str(log_root)})
        assert _parse(raw_dir)["error_type"] == "missing_input"

    def test_oversized_log_and_stderr_are_rejected(
        self, log_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log = log_root / "2025-01-01T000000Z.snakemake.log"
        log.write_text("Error: command not found\n" * 50)
        monkeypatch.setattr(fd, "MAX_LOG_BYTES", 64)
        raw = tools_pipeline.diagnose_failure({"log_path": str(log)})
        assert "error" in _parse(raw)
        assert "exceeds" in _parse(raw)["error"]

        monkeypatch.setattr(tools_pipeline, "MAX_DIAGNOSE_STDERR_CHARS", 10)
        raw_text = tools_pipeline.diagnose_failure({"stderr_text": "x" * 11})
        assert "error" in _parse(raw_text)


class TestD0PathRedaction:
    def test_list_reference_genomes_has_no_host_absolute_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        wf = home / "workflows" / "bacmap"
        (wf / "config").mkdir(parents=True)
        (wf / "config" / "reference_accessions.yaml").write_text(
            "genomes:\n  sal: \n    out: sal.fa\n    organism: Salmonella\n"
            "    accessions: [NC_1]\n    version: NC_1\n",
            encoding="utf-8",
        )
        genomes = home / "data" / "reference" / "genomes"
        genomes.mkdir(parents=True)
        (genomes / "sal.fa").write_text(">x\nACGT\n", encoding="utf-8")
        refs = home / "refs"
        refs.mkdir()
        (refs / "manifest.json").write_text('{"databases": []}', encoding="utf-8")
        monkeypatch.setattr(services, "_BACMAP_HOME", home)
        monkeypatch.setattr(services, "_DEPLOYED_WORKFLOWS_DIR", wf)
        monkeypatch.setattr(services, "_DATA_DIR", home / "data")
        monkeypatch.setattr(services, "_REFS_DIR", refs)

        raw = services.list_reference_genomes({})
        payload = _parse(raw)
        assert payload["manifest"].startswith("$BACMAP_HOME/")
        assert payload["genomes_dir"].startswith("$BACMAP_HOME/")
        assert payload["genomes"][0]["out"].startswith("$BACMAP_HOME/")
        assert str(home) not in raw
        assert str(tmp_path) not in raw
        assert "fetch_reference_genomes.py" in payload["fetch_command"]

    def test_tool_selection_ignores_datadir_and_redacts_selection_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        missing = tmp_path / "created_should_not_exist" / "nested"
        captured: dict[str, Any] = {}

        def fake_payload(**kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {
                "schema": "bacmap.tool_selection_options/1",
                "selection_path": str(home / "config" / "tool_selection.yaml"),
            }

        monkeypatch.setattr(tool_catalog, "_config", types.SimpleNamespace(BACMAP_HOME=home))
        monkeypatch.setattr(tool_catalog, "options_payload", fake_payload)
        raw = tool_catalog.tool_selection_options(
            {"tool": "gmlst", "species": "VPA", "datadir": str(missing)}
        )
        payload = _parse(raw)
        assert "datadir" not in captured
        assert payload["selection_path"] == "$BACMAP_HOME/config/tool_selection.yaml"
        assert str(tmp_path) not in raw
        assert not missing.exists()
        assert "datadir" not in tool_models.BioToolSelectionOptionsInput.model_json_schema()[
            "properties"
        ]

    def test_fetch_gspec_catalog_never_creates_missing_datadir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing = tmp_path / "absent" / "datadir"
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> Any:
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout="{}", stderr="")

        monkeypatch.setattr(tool_catalog.shutil, "which", lambda name: "/usr/bin/gspec")
        monkeypatch.setattr(tool_catalog.subprocess, "run", fake_run)
        assert tool_catalog.fetch_gspec_catalog(datadir=str(missing)) == {}
        assert calls == []
        assert not missing.exists()

        existing = tmp_path / "existing"
        existing.mkdir()
        assert tool_catalog.fetch_gspec_catalog(datadir=str(existing)) == {}
        assert calls and calls[0][-2:] == ["--datadir", str(existing.resolve())]


class TestGaxisExposition:
    SAFE_D1: ClassVar[set[str]] = {
        "health",
        "search_chart_assets",
        "get_chart_manifest",
        "list_figure_recipes",
        "plan_chart_from_brief",
    }

    @pytest.fixture(autouse=True)
    def _gaxis_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
        monkeypatch.setenv("BACMAP_GAXIS_TOKEN", "test")

    def test_mcp_never_exposes_side_effecting_or_network_specs(self) -> None:
        cloud = {
            name.removeprefix("bacmap_chart_")
            for name in _tool_names(CLOUD_D1)
            if name.startswith("bacmap_chart_")
        }
        assert cloud == self.SAFE_D1
        trusted = {
            name.removeprefix("bacmap_chart_")
            for name in _tool_names(TRUSTED)
            if name.startswith("bacmap_chart_")
        }
        assert trusted == self.SAFE_D1 | {"describe_data_schema"}
        read_only = {
            name.removeprefix("bacmap_chart_")
            for name in _tool_names(TRUSTED, home=Path("/tmp"))
            if name.startswith("bacmap_chart_")
        }
        assert "render_chart_from_data" not in read_only
        assert "ingest_paper" not in read_only
        assert "reproduce_chart_code" not in read_only
        assert "compose_panels" not in read_only

    def test_direct_call_rejects_unsafe_spec(self) -> None:
        upstream = gaxis.GaxisUpstream(url="http://127.0.0.1:1/mcp", max_data_class="D4")
        for name in (
            "ingest_paper",
            "reproduce_chart_code",
            "render_chart_from_data",
            "render_figure_recipe",
            "compose_panels",
            "adapt_chart_code",
        ):
            spec = next(spec for spec in gaxis.TOOL_SPECS if spec.name == name)
            assert not upstream.allows(spec)
        out = _parse(asyncio.run(upstream.call("bacmap_chart_ingest_paper", {"source": "x"})))
        assert "error" in out
        assert "not exposed" in out["error"]
        visible = {spec.name for spec in upstream.visible_specs()}
        assert visible == self.SAFE_D1 | {"describe_data_schema"}

    def test_gaxis_input_schema_constraints_preserved(self) -> None:
        by_name = {spec.name: spec for spec in gaxis.TOOL_SPECS}
        plan_model = gaxis._input_model(by_name["plan_chart_from_brief"])
        plan_schema = plan_model.model_json_schema()
        assert plan_schema["properties"]["k"]["minimum"] == 1
        assert plan_schema["properties"]["k"]["maximum"] == 50
        assert plan_schema["properties"]["backend"]["anyOf"][0]["enum"] == ["python", "r"]
        with pytest.raises(Exception):
            plan_model.model_validate({"brief": "x", "k": 100})

        ingest_model = gaxis._input_model(by_name["ingest_paper"])
        validated = ingest_model.model_validate(
            {"source": "10.1/x", "reproduce": True, "min_quality": 0.5}
        )
        assert validated.model_dump(exclude_none=True)["reproduce"] is True
        with pytest.raises(Exception):
            ingest_model.model_validate({"source": "x", "min_quality": 2.0})

        render_model = gaxis._input_model(by_name["render_chart_from_data"])
        render = render_model.model_validate(
            {
                "data_path": "/tmp/table.csv",
                "width_mm": 120.5,
                "chart_type": "bar",
                "annotations": ["a", "b"],
            }
        )
        assert render.model_dump(exclude_none=True)["width_mm"] == 120.5
        with pytest.raises(Exception):
            render_model.model_validate({"data_path": "x", "chart_type": "invalid"})

        server = mcp_server.build_server(profile=TRUSTED)
        tools_by_name = {t.name: t for t in asyncio.run(server.list_tools())}
        schema = tools_by_name["bacmap_chart_plan_chart_from_brief"].input_schema
        inner = schema["$defs"]["plan_chart_from_briefInput"]["properties"]
        assert inner["k"]["minimum"] == 1 and inner["k"]["maximum"] == 50
        assert inner["backend"]["anyOf"][0]["enum"] == ["python", "r"]

    def test_chat_tooling_filters_unsafe_gaxis_specs(self) -> None:
        from bacmap.agent.llm.chat import _GaxisChatTooling

        actor = types.SimpleNamespace(username="admin", role="admin", can_read_all=True)
        tooling = _GaxisChatTooling(Path("/tmp/home"), None, actor, DataClass.D4, [])
        names = {tool.name for tool in tooling.tools()}
        assert "bacmap_chart_health" in names
        assert "bacmap_chart_search_chart_assets" in names
        assert "bacmap_chart_render_chart_from_data" not in names
        assert "bacmap_chart_render_figure_recipe" not in names
        assert "bacmap_chart_ingest_paper" not in names
        assert "bacmap_chart_reproduce_chart_code" not in names


class TestBiopythonNoRuntimeInstall:
    def test_missing_biopython_fails_explicitly_without_pip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "Bio", None)
        monkeypatch.setattr(_common, "_BIOPYTHON_AVAILABLE", None)
        monkeypatch.setattr(
            _common.subprocess,
            "run",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("subprocess must not run")),
        )
        assert _common._ensure_biopython() is False

        fa = tmp_path / "x.fa"
        fa.write_text(">x\nACGT\n", encoding="utf-8")
        payload = _parse(tools_seq.seq_stats({"file": str(fa)}))
        assert "error" in payload
        assert "Biopython" in payload["error"]
        assert "pixi install" in payload["error"]
        assert "pip install" not in payload["error"]


class TestAmrFigureBoundaries:
    @pytest.fixture
    def amr_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
        monkeypatch.setenv("BACMAP_GAXIS_TOKEN", "test")
        home = tmp_path / "home"
        run = home / "results" / "runs" / "run1"
        amr = run / "sampleA" / "amr"
        amr.mkdir(parents=True)
        (amr / "amrfinderplus.tsv").write_text(
            "Element symbol\tClass\nblaCTX-M-15\tBETA-LACTAM\n",
            encoding="utf-8",
        )
        return home

    @pytest.mark.parametrize(
        "relative",
        [
            "results/runs/run1",
            "workflows/bacmap",
            "config",
            "data",
            "research",
        ],
    )
    def test_out_dir_rejects_protected_subtrees(
        self, amr_home: Path, relative: str
    ) -> None:
        target = amr_home / relative
        before = set(target.rglob("*")) if target.exists() else set()
        raw = asyncio.run(
            amr_figure._render(
                {"run_id": "run1", "out_dir": str(target)}, home=amr_home
            )
        )
        payload = _parse(raw)
        assert "error" in payload
        assert "results/figures" in payload["error"]
        if target.exists():
            assert set(target.rglob("*")) == before
        else:
            assert not target.exists()

    def test_tree_timeout_returns_error_and_cleans_output(
        self, amr_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        tree = amr_home / "results" / "runs" / "run1" / "cgmlst" / "grp" / "core.treefile"
        tree.parent.mkdir(parents=True)
        tree.write_text("(a,b);\n", encoding="utf-8")

        def timeout_run(*args: Any, **kwargs: Any) -> Any:
            raise subprocess.TimeoutExpired(cmd="gaxis", timeout=120)

        monkeypatch.setattr(amr_figure.shutil, "which", lambda name: "/usr/bin/gaxis")
        monkeypatch.setattr(amr_figure.subprocess, "run", timeout_run)
        raw = asyncio.run(amr_figure._render({"run_id": "run1"}, home=amr_home))
        payload = _parse(raw)
        assert "error" in payload
        assert "tree conversion failed" in payload["error"]
        assert not (amr_home / "results" / "figures" / "run1").exists()

    def test_gaxis_failure_cleans_partial_output(
        self, amr_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class FailingClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> FailingClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def render_figure_recipe(self, request: Any) -> Any:
                raise RuntimeError("upstream exploded")

        monkeypatch.setattr(amr_figure, "GaxisClient", FailingClient)
        final = amr_home / "results" / "figures" / "custom"
        raw = asyncio.run(
            amr_figure._render(
                {"run_id": "run1", "out_dir": str(final)}, home=amr_home
            )
        )
        payload = _parse(raw)
        assert "error" in payload
        assert "gaxis upstream failed" in payload["error"]
        assert not final.exists()

    def test_allowed_out_dir_succeeds(
        self, amr_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class FakeClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> FakeClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def render_figure_recipe(self, request: Any) -> Any:
                out = Path(request.out_dir)
                out.mkdir(parents=True, exist_ok=True)
                (out / "figure.png").write_bytes(b"png")
                return types.SimpleNamespace(
                    figure_id="fig1",
                    kind="figure",
                    analysis_run_id=None,
                    outputs=[types.SimpleNamespace(path=str(out / "figure.png"))],
                    panels=[],
                    lint=types.SimpleNamespace(ok=True),
                )

        monkeypatch.setattr(amr_figure, "GaxisClient", FakeClient)
        raw = asyncio.run(amr_figure._render({"run_id": "run1"}, home=amr_home))
        payload = _parse(raw)
        assert payload["figure_id"] == "fig1"
        assert payload["out_dir"] == str((amr_home / "results" / "figures" / "run1").resolve())
        assert (amr_home / "results" / "figures" / "run1" / "figure" / "figure.png").is_file()


class TestRetiredHandlersAndSchema:
    def test_retired_write_handlers_not_exported(self) -> None:
        assert not hasattr(tools, "add_metadata")
        assert not hasattr(tools, "add_lab_result")
        assert "add_metadata" not in tools.__all__
        assert "add_lab_result" not in tools.__all__
        names = {spec.name for spec in tool_registry.list_specs()}
        assert "bio_add_metadata" not in names
        assert "bio_add_lab_result" not in names

    def test_seq_convert_schema_enum_matches_handler_formats(self) -> None:
        spec = tool_registry.get("bio_seq_convert")
        schema = spec.input_json_schema()
        enum = schema["properties"]["output_format"]["enum"]
        assert "gff" not in enum
        assert "GFF" not in spec.description
        assert set(enum) <= set(tools_seq._BIO_FORMAT_MAP)
        assert spec.effect == Effect.WRITE
