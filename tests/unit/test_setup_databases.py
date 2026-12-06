"""Database setup profiles used by install.sh (planning only, no network)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "setup_databases.py"


def _load():
    spec = importlib.util.spec_from_file_location("_setup_databases", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_core_plan_has_gspec_and_amr(tmp_path, monkeypatch):
    monkeypatch.setenv("GSPEC_DATADIR", str(tmp_path / "gspec"))
    mod = _load()
    steps, summary = mod.build_plan("core", home=tmp_path)
    labels = [step.label for step in steps]
    assert any("gspec" in label for label in labels)
    assert any("AMRFinder" in label for label in labels)
    assert summary["species"] == []


def test_standard_plan_includes_selected_schemes_and_bakta(tmp_path, monkeypatch):
    monkeypatch.setenv("GSPEC_DATADIR", str(tmp_path / "gspec"))
    mod = _load()
    steps, summary = mod.build_plan("standard", species="SAL,ECO", home=tmp_path)
    assert "senterica_1" in summary["schemes"]
    assert "ecoli_1" in summary["schemes"]
    labels = [step.label for step in steps]
    assert any(label.startswith("gmlst scheme") for label in labels)
    assert any("Bakta" in label for label in labels)


def test_typing_mode_can_limit_schemes(tmp_path, monkeypatch):
    monkeypatch.setenv("GSPEC_DATADIR", str(tmp_path / "gspec"))
    mod = _load()
    _, summary = mod.build_plan(
        "standard", species="SAL", typing_mode="mlst", home=tmp_path
    )
    assert summary["schemes"] == ["senterica_1"]
    assert summary["typing_mode"] == "mlst"


def test_skip_plan_is_empty(tmp_path):
    mod = _load()
    steps, summary = mod.build_plan("skip", home=tmp_path)
    assert steps == []
    assert summary["profile"] == "skip"
