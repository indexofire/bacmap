"""通用筛查面板（v1.10.72）：分类、默认值、选择模型与运行参数。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bacmap.core.analysis.database_panels import (
    AMR_PANEL_DATABASES,
    DEFAULT_PANELS,
    PANEL_DATABASES,
    PANEL_GROUPS,
    groups_from_databases,
    panel_category,
)
from bacmap.core.analysis.routing import report_inputs
from bacmap.core.tool_selection import (
    PanelSelection,
    ToolSelection,
    load_selection_data,
    selection_to_yaml,
)
from bacmap.core.utils import load_screen_hits


class TestPanelCatalog:
    def test_groups_are_disjoint_and_flat(self):
        flat = [db for values in PANEL_GROUPS.values() for db in values]
        assert len(flat) == len(set(flat))
        assert tuple(flat) == PANEL_DATABASES
        assert set(AMR_PANEL_DATABASES) == {
            "card",
            "argannot",
            "bacmet2",
            "ncbi",
            "megares",
            "resfinder",
        }

    def test_category(self):
        assert panel_category("vfdb") == "virulence"
        assert panel_category("resfinder") == "amr"
        assert panel_category("plasmidfinder") == "plasmid"
        assert panel_category("sen_sero") is None

    def test_groups_from_flat_list_keeps_fixed_order(self):
        groups = groups_from_databases(["resfinder", "vfdb", "plasmidfinder", "card"])
        assert groups["virulence"] == ["vfdb"]
        assert groups["amr"] == ["card", "resfinder"]
        assert groups["plasmid"] == ["plasmidfinder"]


class TestPanelSelection:
    def test_default_panels(self):
        selection = ToolSelection()
        assert selection.panel_groups() == {
            key: list(value) for key, value in DEFAULT_PANELS.items()
        }
        assert selection.effective_panel_databases() == [
            "vfdb",
            "card",
            "plasmidfinder",
        ]

    def test_overrides_and_yaml_roundtrip(self):
        selection = load_selection_data(
            {
                "schema": "bacmap.tool_selection/1",
                "panels": {
                    "virulence": ["vfdb", "victors"],
                    "amr": ["argannot", "resfinder"],
                    "plasmid": [],
                },
            }
        )
        assert selection.effective_panel_databases() == [
            "vfdb",
            "victors",
            "argannot",
            "resfinder",
        ]
        text = selection_to_yaml(selection)
        assert "panels:" in text
        again = load_selection_data(__import__("yaml").safe_load(text))
        assert again.panel_groups() == selection.panel_groups()

    def test_non_panel_database_rejected(self):
        with pytest.raises(ValueError):
            PanelSelection(amr=["vfdb"])


class TestReportRouting:
    def test_default_panel_inputs(self):
        files = report_inputs("S1", "SAL", "/w")
        assert files["panel_vfdb"] == "/w/S1/gspec/panels/vfdb.json"
        assert files["panel_card"] == "/w/S1/gspec/panels/card.json"
        assert files["panel_plasmidfinder"] == "/w/S1/gspec/panels/plasmidfinder.json"
        assert "vfdb" not in files
        assert "card" not in files
        assert "plasmidfinder" not in files

    def test_selected_panel_inputs(self):
        selection = ToolSelection(
            panels=PanelSelection(
                virulence=["victors"],
                amr=["resfinder"],
                plasmid=[],
            )
        )
        files = report_inputs("S1", "SAL", "/w", selection=selection)
        assert files["panel_victors"] == "/w/S1/gspec/panels/victors.json"
        assert files["panel_resfinder"] == "/w/S1/gspec/panels/resfinder.json"
        assert "panel_vfdb" not in files


class TestAnalyzePanelParams:
    def test_panel_list_validated_and_deduped(self):
        from bacmap.tasks.params import AnalyzeParams

        params = AnalyzeParams(
            samples=["S1"],
            panel_databases=["vfdb", "vfdb", "victors"],
        )
        assert params.panel_databases == ["vfdb", "victors"]

    def test_unknown_panel_rejected(self):
        from bacmap.tasks.params import AnalyzeParams

        with pytest.raises(ValueError):
            AnalyzeParams(samples=["S1"], panel_databases=["sen_sero"])


class TestScreenPathFallback:
    def _report(self) -> str:
        return json.dumps(
            {
                "schema": "gspec.report/1",
                "files": [
                    {
                        "file": "x.fa",
                        "hits": [
                            {
                                "gene": "blaCTX-M-15",
                                "sequence": "contig_1",
                                "start": 1,
                                "end": 100,
                                "%identity": 100,
                                "%coverage": 100,
                                "database": "resfinder",
                                "product": "beta-lactamase",
                            }
                        ],
                    }
                ],
            }
        )

    def test_new_panel_path_preferred(self, tmp_path: Path):
        path = tmp_path / "gspec" / "panels" / "resfinder.json"
        path.parent.mkdir(parents=True)
        path.write_text(self._report(), encoding="utf-8")
        rows = load_screen_hits(tmp_path, "resfinder")
        assert [row["GENE"] for row in rows] == ["blaCTX-M-15"]

    def test_legacy_fixed_path_still_read(self, tmp_path: Path):
        path = tmp_path / "gspec" / "card.json"
        path.parent.mkdir(parents=True)
        path.write_text(self._report(), encoding="utf-8")
        rows = load_screen_hits(tmp_path, "card")
        assert [row["GENE"] for row in rows] == ["blaCTX-M-15"]


def test_web_payload_rejects_unknown_panel_database():
    from fastapi import HTTPException

    from bacmap.interfaces.web.payloads import submit_task_payload

    _, params = submit_task_payload("analyze", "S1", None, ["vfdb", "victors"])
    assert params["panel_databases"] == ["vfdb", "victors"]
    with pytest.raises(HTTPException):
        submit_task_payload("analyze", "S1", None, ["sen_sero"])
