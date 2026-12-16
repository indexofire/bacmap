"""Regression tests for the CLI / TUI / MCP / shared-view audit findings."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.markup import escape
from rich.text import Text
from textual.widgets import Input


@pytest.fixture(autouse=True)
def _no_debug_mode(monkeypatch):
    monkeypatch.setattr("bacmap.config.debug_mode", lambda: False)


# ---------------------------------------------------------------------------
# plan confirm: resolved prefix + wildcard rejection
# ---------------------------------------------------------------------------


class _PlanEngine:
    def __init__(self) -> None:
        self.submitted: list[tuple[str, str]] = []

    def submit(self, task_type, params, submitted_by, *, task_id=None):
        from bacmap.tasks.spec import TaskId

        self.submitted.append((str(task_id), submitted_by))
        return TaskId(str(task_id))


@pytest.fixture
def plan_env(tmp_path: Path, monkeypatch):
    import bacmap.interfaces.cli.main as cli
    from bacmap.application.plans import PlanService
    from bacmap.tasks.params import AnalyzeParams

    engine = _PlanEngine()
    monkeypatch.setattr(cli, "_engine", lambda home: engine)
    service = PlanService(engine, tmp_path / "tasks.sqlite")
    rec = service.create([AnalyzeParams(samples=["SAM-001"])], "r", "mcp-x")
    return tmp_path, engine, rec


def _cli_main(capsys, *argv: str) -> str:
    import bacmap.interfaces.cli.main as cli

    cli.main(list(argv))
    return capsys.readouterr().out


def test_plan_confirm_short_prefix_with_hash(plan_env, capsys):
    home, engine, rec = plan_env
    out = json.loads(
        _cli_main(
            capsys,
            "plan",
            "confirm",
            rec.plan_id[:6],
            "--version",
            "1",
            "--hash",
            rec.short_hash,
            "--home",
            str(home),
            "--json",
        )
    )
    assert out["state"] == "submitted" and out["plan_id"] == rec.plan_id
    assert len(engine.submitted) == 1


def test_plan_confirm_short_prefix_interactive(plan_env, monkeypatch, capsys):
    home, engine, rec = plan_env
    import rich.prompt

    monkeypatch.setattr(rich.prompt.Confirm, "ask", classmethod(lambda cls, *a, **k: True))
    out = _cli_main(capsys, "plan", "confirm", rec.plan_id[:6], "--home", str(home))
    assert rec.plan_id in out and len(engine.submitted) == 1


def test_plan_prefix_rejects_like_wildcards(plan_env):
    home, _engine, _rec = plan_env
    import bacmap.interfaces.cli.main as cli
    from bacmap.application.errors import NotFound
    from bacmap.application.plans import PlanService
    from bacmap.interfaces.cli.plans import _resolve_plan_id

    service = PlanService(_PlanEngine(), home / "tasks.sqlite")
    for raw in ("%", "_", "a%", "nope"):
        with pytest.raises(NotFound):
            _resolve_plan_id(service, raw)
    with pytest.raises(SystemExit) as exc:
        cli.main(["plan", "show", "%", "--home", str(home)])
    assert "[not_found]" in str(exc.value.code)


# ---------------------------------------------------------------------------
# TUI: short-ID approve, /result traversal, Rich markup escaping
# ---------------------------------------------------------------------------


class _TuiEngine:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.resolved: list[str] = []
        self.approved: list[tuple[str, object]] = []
        self.ambiguous = False

    def list_tasks(self, limit: int = 50) -> list[dict]:
        return []

    def resolve_task_id(self, prefix: str):
        from bacmap.tasks.spec import TaskId

        self.resolved.append(prefix)
        if self.ambiguous:
            raise ValueError("task id prefix 'abc' matches 2 tasks: aaaa, bbbb")
        return TaskId("abcdef1234567890abcdef1234567890")

    def approve(self, task_id, approval) -> None:
        self.approved.append((str(task_id), approval))


def _tui_run(coro):
    return asyncio.run(coro)


def test_tui_approve_resolves_short_task_id(tmp_path: Path):
    from bacmap.interfaces.tui.app import BacmapTUI

    engine = _TuiEngine(tmp_path)

    async def _run():
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            inp = app.query_one("#prompt", Input)
            inp.value = "/approve abcdef12 张三"
            inp.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert app._pending_approval is not None
            assert app._pending_approval["task_id"] == "abcdef12"
            await pilot.press("ctrl+y")
            await asyncio.sleep(0.3)
            await pilot.pause()
        assert engine.resolved == ["abcdef12"]
        assert engine.approved and engine.approved[0][0] == "abcdef1234567890abcdef1234567890"

    _tui_run(_run())


def test_tui_approve_surfaces_ambiguous_prefix(tmp_path: Path):
    from bacmap.interfaces.tui.app import BacmapTUI

    engine = _TuiEngine(tmp_path)
    engine.ambiguous = True

    async def _run():
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._pending_approval = {
                "task_id": "abc",
                "signature": "mark",
                "decision": "approve",
            }
            app.action_confirm_approval()
            await asyncio.sleep(0.3)
            await pilot.pause()
            text = "".join(str(w.render()) for w in app.query("#conversation Static"))
        assert engine.approved == []
        assert "签批失败" in text and "matches 2 tasks" in text

    _tui_run(_run())


def test_tui_result_rejects_path_traversal(tmp_path: Path):
    from bacmap.interfaces.tui.app import BacmapTUI

    home = tmp_path / "home"
    escape_dir = home / "escape"
    escape_dir.mkdir(parents=True)
    (escape_dir / "escape_summary.json").write_text(
        json.dumps(
            {
                "sample": "PWNED",
                "steps": {"species": {"verdict": "PWNED"}},
            }
        ),
        encoding="utf-8",
    )
    engine = _TuiEngine(home)

    async def _run():
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            app._slash_result("../escape")
            await asyncio.sleep(0.3)
            await pilot.pause()
            text = "".join(str(w.render()) for w in app.query("#conversation Static"))
        assert "无结果" in text
        assert "PWNED" not in text

    _tui_run(_run())


def test_tui_escapes_untrusted_markup(tmp_path: Path):
    from bacmap.interfaces.tui.app import BacmapTUI

    engine = _TuiEngine(tmp_path)

    async def _run():
        app = BacmapTUI(engine)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            captured: list[str] = []
            app._logline = lambda markup: captured.append(markup)
            app._tasks_seeded = True
            app._announce_task_failures(
                [
                    {
                        "task_id": "f" * 32,
                        "state": "failed",
                        "current_step": "[red]step",
                        "message": "bad [red]msg",
                    }
                ]
            )
            assert captured
            assert escape("[red]step") in captured[0]
            assert escape("[red]msg") in captured[0]
            table = app.query_one("#samples-table")
            app._render_samples(
                [
                    {
                        "sample_id": "[blue]S1",
                        "verdict": "[red]V",
                        "st": "[green]ST",
                    }
                ]
            )
            cells = table.get_row_at(0)
            assert all(isinstance(cell, Text) for cell in cells)
            assert [cell.plain for cell in cells] == ["[blue]S1", "[red]V", "[green]ST"]

    _tui_run(_run())


# ---------------------------------------------------------------------------
# MCP: explicit home for skill resources, malformed auto-confirm config
# ---------------------------------------------------------------------------


def test_build_server_read_only_uses_explicit_home_for_skills(tmp_path: Path):
    from bacmap.interfaces.mcp.server import build_server

    skill = tmp_path / "skills" / "custom-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: custom-skill\n---\n\n# custom\n", encoding="utf-8")
    server = build_server(engine=None, home=tmp_path)
    text = asyncio.run(server.read_resource("skill://bacmap/custom-skill/SKILL.md"))
    assert "custom" in str(text)


def test_launch_passes_home_to_build_server(tmp_path: Path, monkeypatch):
    from bacmap.interfaces.mcp import launch

    captured: dict[str, object] = {}

    class _Server:
        def run(self, transport: str) -> None:
            captured["transport"] = transport

    def fake_build(engine, profile, *, home=None):
        captured["engine"] = engine
        captured["home"] = home
        return _Server()

    monkeypatch.setattr("bacmap.interfaces.mcp.server.build_server", fake_build)
    launch.serve(
        home=tmp_path,
        profile_name="cloud",
        read_only=True,
        transport="stdio",
        host="127.0.0.1",
        port=0,
        uds="",
        token_env="X",
        engine_factory=lambda home: (_ for _ in ()).throw(AssertionError("must not build")),
    )
    assert captured["engine"] is None
    assert captured["home"] == tmp_path
    assert captured["transport"] == "stdio"


def test_malformed_auto_confirm_plans_does_not_crash(tmp_path: Path, monkeypatch):
    import bacmap.tasks.engine.dbos_engine as eng
    from bacmap.interfaces.mcp.server import build_server
    from bacmap.tasks.engine import task_engine

    (tmp_path / "config.toml").write_text('plans = "invalid"\n', encoding="utf-8")
    monkeypatch.setattr(task_engine.DBOS, "start_workflow", lambda wf, p: None)
    engine = eng.DbosTaskEngine(tmp_path)
    try:
        server = build_server(engine)
        res = asyncio.run(
            server.call_tool(
                "bacmap_create_plan",
                {"tasks": [{"task_type": "analyze", "samples": ["S1"]}]},
            )
        )
        out = json.loads(res.content[0].text)
        assert out["state"] == "awaiting_confirmation"
    finally:
        eng.shutdown_dbos()


def test_amr_figure_render_accepts_explicit_home(tmp_path: Path, monkeypatch):
    from bacmap.interfaces.mcp.upstream import amr_figure

    other = tmp_path / "other"
    (other / "results" / "runs").mkdir(parents=True)
    target = tmp_path / "target"
    (target / "results" / "runs" / "run1").mkdir(parents=True)
    monkeypatch.setattr(amr_figure, "BACMAP_HOME", str(other))
    monkeypatch.setenv("BACMAP_GAXIS_URL", "http://127.0.0.1:1/mcp")
    monkeypatch.setenv("BACMAP_GAXIS_TOKEN", "t")
    out = json.loads(
        asyncio.run(
            amr_figure._render(
                {"run_id": "run1", "out_dir": str(target / "results" / "figures")},
                home=target,
            )
        )
    )
    # No AMR TSV -> exported path validation succeeded under the explicit home.
    assert "error" in out and "no AMR calls in run run1" in out["error"]


# ---------------------------------------------------------------------------
# views: prelim summaries, identity pagination/enrichment, gene filter
# ---------------------------------------------------------------------------


def _summary(sample: str, species: str = "Salmonella") -> dict:
    return {
        "sample": sample,
        "steps": {
            "species": {"verdict": species},
            "mlst": "FILE\tSCHEME\tST\taroC\ncontigs\tsalmonella_2\t19\t2",
            "serotype": {"sistr": "Typhimurium"},
            "amr": {
                "abricate_card": [{"GENE": "blaCTX-M-15"}],
                "victors": [{"GENE": "vfa"}],
                "databases": {"resfinder": [{"GENE": "blaNDM-1"}]},
            },
            "plasmid": {"plasmidfinder": [{"GENE": "IncFIB"}]},
            "dec": {},
        },
    }


def test_sample_page_and_count_include_prelim_summaries(tmp_path: Path):
    from bacmap.interfaces.views import count_samples, sample_page

    for sid in ("S1", "S2", "S3"):
        (tmp_path / "results" / sid / "report").mkdir(parents=True)
    (tmp_path / "results" / "S1" / "report" / "S1_summary.prelim.json").write_text(
        json.dumps(_summary("S1")), encoding="utf-8"
    )
    for name in ("S2_summary.json", "S2_summary.prelim.json"):
        (tmp_path / "results" / "S2" / "report" / name).write_text(
            json.dumps(_summary("S2", "Final" if name.endswith("summary.json") else "Prelim")),
            encoding="utf-8",
        )
    (tmp_path / "results" / "S3" / "report" / "S3_summary.json").write_text(
        json.dumps(_summary("S3")), encoding="utf-8"
    )
    assert count_samples(tmp_path) == 3
    page1, cursor = sample_page(tmp_path, None, 1)
    assert [row["sample_id"] for row in page1] == ["S1"]
    assert page1[0]["prelim"] is True and cursor == "S1"
    rest, cursor2 = sample_page(tmp_path, cursor, 10)
    assert [row["sample_id"] for row in rest] == ["S2", "S3"]
    assert rest[0]["verdict"] == "Final" and rest[0]["prelim"] is False
    assert cursor2 is None


def _seed_specimens(home: Path, count: int) -> Path:
    from bacmap.store.specimens import SpecimenService

    db = home / "data" / "bacmap.sqlite"
    with SpecimenService(db):
        pass
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO specimens (specimen_id, origin, note, created_at, updated_at)"
            " VALUES (?, '', '', '2026-01-01', '2026-01-01')",
            [(f"S{i:05d}",) for i in range(count)],
        )
    return home


def test_identity_page_total_and_page_not_truncated_or_over_enriched(
    tmp_path: Path, monkeypatch
):
    from bacmap.interfaces import views

    _seed_specimens(tmp_path, 2105)
    calls: list[int] = []
    original = views._enrich_specimens
    monkeypatch.setattr(
        views,
        "_enrich_specimens",
        lambda home, rows: calls.append(len(rows)) or original(home, rows),
    )
    page = views.identity_page(tmp_path, query="S", specimen_limit=10, isolate_limit=10)
    assert page["specimen_total"] == 2105
    assert len(page["specimens"]) == 10
    assert calls == [10]
    full = views.identity_search(tmp_path, query="S", limit=2100)
    assert len(full["specimens"]) == 2100


def test_isolate_rows_only_enriches_page_for_default_sort(tmp_path: Path, monkeypatch):
    from bacmap.interfaces import views
    from bacmap.store.isolates import IsolateService

    db = tmp_path / "data" / "bacmap.sqlite"
    with IsolateService(db) as svc:
        for i in range(60):
            svc.ensure(f"ISO-{i:03d}")
    calls: list[int] = []
    original = views._enrich_isolates
    monkeypatch.setattr(
        views,
        "_enrich_isolates",
        lambda home, rows: calls.append(len(rows)) or original(home, rows),
    )
    page = views.isolate_rows(tmp_path, limit=5, query="ISO", sort="isolate_id", order="asc")
    assert len(page) == 5 and calls == [5]


def test_search_rows_gene_filter_includes_victors_and_panels(tmp_path: Path, monkeypatch):
    from bacmap.interfaces import views

    rep = tmp_path / "results" / "SAM-001" / "report"
    rep.mkdir(parents=True)
    (rep / "SAM-001_summary.json").write_text(
        json.dumps(_summary("SAM-001")), encoding="utf-8"
    )
    engine = SimpleNamespace(home=tmp_path)
    rows = views.sample_digest(views._read_summary(rep / "SAM-001_summary.json") or {})
    rows["_sample_id"] = "SAM-001"
    assert views.search_rows([rows], amr_gene="vfa") == [rows]
    assert views.search_rows([rows], amr_gene="blaNDM-1") == [rows]
    assert views.search_rows([rows], query="blaNDM-1") == [rows]
    assert views.search_rows([rows], query="IncFIB") == [rows]
    assert views.search_rows([rows], amr_gene="absent") == []

    import bacmap.interfaces.cli.main as cli

    monkeypatch.setattr(cli, "_engine", lambda home: engine)
    captured: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: captured.append(" ".join(str(x) for x in a)))
    cli.main(["search", "--home", str(tmp_path), "--gene", "vfa", "--json"])
    hits = json.loads(captured[-1])
    assert [row["sample_id"] for row in hits] == ["SAM-001"]


# ---------------------------------------------------------------------------
# update: source-layout checkout detection
# ---------------------------------------------------------------------------


def test_source_layout_finds_repo_root_without_executable(tmp_path: Path, monkeypatch):
    from bacmap.interfaces.cli import update_cmd

    monkeypatch.setattr(update_cmd, "_repo_from_install_meta", lambda home: None)
    monkeypatch.setattr(update_cmd, "_repo_from_executable", lambda: None)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "outside" / "bacmap")])
    expected = Path(update_cmd.__file__).resolve().parents[4]
    assert (expected / ".git").exists() and (expected / "pyproject.toml").is_file()
    assert update_cmd._repo_from_source_layout() == expected
    assert update_cmd.repo_root(tmp_path) == expected
