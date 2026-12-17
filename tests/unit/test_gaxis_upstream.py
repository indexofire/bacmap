"""gaxis 上游适配器：环境开关、Profile 数据级别裁剪、命名前缀。"""

from __future__ import annotations

import asyncio

import pytest

from bacmap.interfaces.mcp.profiles import McpProfile, ProfileSpec
from bacmap.interfaces.mcp.server import build_server
from bacmap.tools.spec import DataClass


def _chart_tools(ceiling: DataClass) -> set[str]:
    server = build_server(profile=ProfileSpec(McpProfile.CLOUD, ceiling, "test"))
    tools = asyncio.run(server.list_tools())
    return {tool.name for tool in tools if tool.name.startswith("bacmap_chart_")}


def test_disabled_without_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BACMAP_GAXIS_URL", raising=False)
    assert _chart_tools(DataClass.D4) == set()
    # 公网端点默认拒绝；显式放行也只允许 D0-D1。
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://8.8.8.8/mcp")
    assert _chart_tools(DataClass.D4) == set()
    monkeypatch.setenv("BACMAP_GAXIS_ALLOW_REMOTE", "1")
    assert _chart_tools(DataClass.D4) == set()


def test_cloud_profile_hides_local_data_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
    names = _chart_tools(DataClass.D1)
    assert "bacmap_chart_health" in names
    assert "bacmap_chart_search_chart_assets" in names
    assert "bacmap_chart_plan_chart_from_brief" in names
    assert "bacmap_chart_render_chart_from_data" not in names
    assert "bacmap_chart_adapt_chart_code" not in names
    assert "bacmap_chart_describe_data_schema" not in names


def test_local_trusted_profile_exposes_every_gaxis_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
    names = _chart_tools(DataClass.D4)
    # Side-effecting / sandbox-executing / network gaxis tools are never exposed.
    assert names == {
        "bacmap_chart_describe_data_schema",
        "bacmap_chart_search_chart_assets",
        "bacmap_chart_get_chart_manifest",
        "bacmap_chart_list_figure_recipes",
        "bacmap_chart_plan_chart_from_brief",
        "bacmap_chart_health",
    }
    assert "bacmap_chart_render_chart_from_data" not in names
    assert "bacmap_chart_render_figure_recipe" not in names
    assert "bacmap_chart_ingest_paper" not in names
    assert "bacmap_chart_reproduce_chart_code" not in names
    assert "bacmap_chart_amr_summary" not in names


def test_registration_is_fail_open_for_a_broken_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad URL must not stop bacmap from starting; tools simply do not appear."""
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
    server = build_server(profile=ProfileSpec(McpProfile.CLOUD, DataClass.D1, "test"))
    names = {tool.name for tool in asyncio.run(server.list_tools())}
    assert "bacmap_capabilities" in names or "bacmap_create_plan" in names
    assert any(name.startswith("bacmap_chart_") for name in names)


def test_render_rejects_paths_outside_home(tmp_path, monkeypatch) -> None:
    import json

    from bacmap.interfaces.mcp.upstream import amr_figure

    home = tmp_path / "home"
    (home / "results" / "runs" / "run1").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(amr_figure, "BACMAP_HOME", str(home))
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("BACMAP_GAXIS_TOKEN", "t")
    out = json.loads(
        asyncio.run(amr_figure._render({"run_id": "run1", "out_dir": str(outside)}))
    )
    assert "error" in out and "inside BACMAP_HOME" in out["error"]
    out2 = json.loads(asyncio.run(amr_figure._render({"run_id": "../escape"})))
    assert "error" in out2 and "invalid run_id" in out2["error"]
    out3 = json.loads(
        asyncio.run(
            amr_figure._render(
                {"run_id": "run1", "tree_edges_path": str(outside / "edges.csv")}
            )
        )
    )
    assert "error" in out3 and "inside BACMAP_HOME" in out3["error"]


def test_tree_recipe_follows_metadata_variation(tmp_path) -> None:
    from bacmap.interfaces.mcp.upstream.amr_figure import _choose_tree_recipe, _select_tree_recipe

    path = tmp_path / "metadata.csv"
    path.write_text(
        "sample,species,serotype,st\nA,Species,NA,ST1\nB,Species,NA,ST2\n",
        encoding="utf-8",
    )
    assert _choose_tree_recipe(path) == "amr-tree-st-summary"
    path.write_text(
        "sample,species,source,st\nA,Species,human,ST1\nB,Species,swine,ST1\n",
        encoding="utf-8",
    )
    assert _choose_tree_recipe(path) == "amr-tree-source-summary"
    path.write_text(
        "sample,species,serotype,st\nA,Species,NA,NA\nB,Species,NA,NA\n",
        encoding="utf-8",
    )
    assert _choose_tree_recipe(path) == "amr-tree-metadata-summary"
    assert _select_tree_recipe(path, "species") == "amr-tree-metadata-summary"
    assert _select_tree_recipe(path, "none") == "amr-sample-tree-summary"
    with pytest.raises(ValueError):
        _select_tree_recipe(path, "source")
