"""bacmap 控制台命令冒烟（参数解析层，不启动服务器）。"""

from __future__ import annotations

import sys

import pytest

from bacmap.interfaces.cli.main import main


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_prints_and_exits(
    flag: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["bacmap", flag])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "bacmap" in out
    assert out.strip().split()[-1].count(".") >= 2  # 形如 0.1.8


@pytest.mark.parametrize("argv", [["bacmap"], ["bacmap", "task"]])
def test_missing_subcommand_prints_help(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """不带子命令等价于该层 -h：打印帮助并正常退出（不报 usage 错）。"""
    monkeypatch.setattr(sys, "argv", argv)
    main()
    captured = capsys.readouterr()
    assert captured.out.startswith("usage: ")
    assert captured.err == ""


def test_unknown_subcommand_still_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """未知子命令仍走 argparse 报错（退出 2），帮助默认值不吞错。"""
    monkeypatch.setattr(sys, "argv", ["bacmap", "task", "nope"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_mcp_help_lists_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["bacmap", "start", "mcp", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--read-only" in out
    assert "--home" in out


def test_task_submit_help_lists_flags(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["bacmap", "task", "submit", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--samples" in out and "--type" in out and "--scope" in out


def test_overview_and_sample_ls_json(tmp_path, monkeypatch):
    import argparse
    import json

    from bacmap.interfaces.cli.main import _run_overview, _run_sample_ls

    rep = tmp_path / "results" / "SAM-001" / "report"
    rep.mkdir(parents=True)
    (rep / "SAM-001_summary.json").write_text(
        json.dumps(
            {
                "sample": "SAM-001",
                "steps": {
                    "species": {"verdict": "Salmonella"},
                    "mlst": "FILE\tSCHEME\tST\taroC\ncontigs\tsalmonella_2\t19\t2",
                    "serotype": {"sistr": "Typhimurium"},
                    "amr": {"abricate_card": [{"GENE": "blaCTX-M-15"}]},
                },
            }
        )
    )
    # 用 print 收集器而非 capsys：避免 DBOS 日志处理器绑定到被关闭的捕获流
    out: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: out.append(" ".join(str(x) for x in a)))
    try:
        _run_overview(argparse.Namespace(home=str(tmp_path), json=True))
        ov = json.loads(out[-1])
        assert ov["paths"]["BACMAP_HOME"] == str(tmp_path)

        out.clear()
        _run_sample_ls(argparse.Namespace(home=str(tmp_path), json=True))
        rows = json.loads(out[-1])
        assert [r["sample_id"] for r in rows] == ["SAM-001"]
        assert rows[0]["st"] == "19"
    finally:
        import bacmap.tasks.engine.dbos_engine as eng

        eng.shutdown_dbos()


def test_task_submit_rejects_unknown_type(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["bacmap", "task", "submit", "--type", "mine"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2  # argparse choices 拒绝


def test_task_submit_analyze_without_samples_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("BACMAP_LANG", "zh")
    monkeypatch.setattr(
        sys,
        "argv",
        ["bacmap", "task", "submit", "--type", "analyze", "--home", str(tmp_path)],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert "提交失败" in str(exc.value)
    import bacmap.tasks.engine.dbos_engine as eng

    eng.shutdown_dbos()


def test_task_show_unknown_task_exits(tmp_path, monkeypatch):
    monkeypatch.setenv("BACMAP_LANG", "zh")
    monkeypatch.setattr(
        sys, "argv", ["bacmap", "task", "show", "nope", "--home", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert "任务不存在" in str(exc.value)
    import bacmap.tasks.engine.dbos_engine as eng

    eng.shutdown_dbos()


def test_task_submit_rejects_traversal_sample(tmp_path, monkeypatch):
    monkeypatch.setenv("BACMAP_LANG", "zh")
    monkeypatch.setattr(
        sys,
        "argv",
        ["bacmap", "task", "submit", "--type", "analyze", "--samples", "../evil",
         "--home", str(tmp_path)],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert "提交失败" in str(exc.value)
    import bacmap.tasks.engine.dbos_engine as eng

    eng.shutdown_dbos()


def test_ask_and_chat_are_gone(tmp_path, monkeypatch, capsys):
    """v1.6（ADR-21）：内置会话助手移除——ask/chat 不再是命令，且给出迁移指引。"""
    for cmd in ("ask", "chat"):
        monkeypatch.setattr(sys, "argv", ["bacmap", cmd, "--help"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert "invalid choice" in err or "无效" in err



def test_help_documents_interface_vs_command_taxonomy(monkeypatch, capsys):
    monkeypatch.setenv("BACMAP_LANG", "zh")
    monkeypatch.setattr(sys, "argv", ["bacmap", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "界面/模式" in out and "命令（" in out
    assert "bacmap start {mcp|web|tui|console}" in out


def test_interface_commands_live_under_start(monkeypatch):
    """v0.2 CLI 重构：顶层不再有 mcp/web/tui/console，统一经 `bacmap start <iface>`。"""
    for cmd in ("mcp", "web", "tui", "console"):
        monkeypatch.setattr(sys, "argv", ["bacmap", cmd, "--help"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 2


def test_start_without_target_prints_help(monkeypatch, capsys):
    """`bacmap start` 不带目标：打印该层帮助（等价 -h），不报错。"""
    monkeypatch.setattr(sys, "argv", ["bacmap", "start"])
    main()
    captured = capsys.readouterr()
    assert captured.out.startswith("usage: bacmap start")
    assert "{mcp,web,tui,console}" in captured.out
    assert captured.err == ""


def test_start_help_lists_interfaces(monkeypatch, capsys):
    monkeypatch.setenv("BACMAP_LANG", "en")
    monkeypatch.setattr(sys, "argv", ["bacmap", "start", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "{mcp,web,tui,console}" in out


def test_default_language_is_english(monkeypatch, capsys):
    """默认 en；BACMAP_LANG 显式覆盖可切中文（优先级最高）。"""
    monkeypatch.setenv("BACMAP_LANG", "en")
    monkeypatch.setattr(sys, "argv", ["bacmap", "start", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "start the Web console" in out

    monkeypatch.setenv("BACMAP_LANG", "zh")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert "启动 Web 控制台" in capsys.readouterr().out


def test_language_from_config_toml(tmp_path, monkeypatch, capsys):
    """``[ui] language`` 生效；非法取值确定性回落默认 en。"""
    cfg = tmp_path / "config.toml"
    monkeypatch.setenv("BACMAP_CONFIG", str(cfg))
    monkeypatch.delenv("BACMAP_LANG", raising=False)
    monkeypatch.setattr(sys, "argv", ["bacmap", "start", "--help"])

    cfg.write_text('[ui]\nlanguage = "zh"\n', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert "启动 Web 控制台" in capsys.readouterr().out

    cfg.write_text('[ui]\nlanguage = "fr"\n', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    assert "start the Web console" in capsys.readouterr().out


def test_safe_escapes_rich_markup():
    from bacmap.interfaces.cli.main import _safe

    assert _safe("[red]boom[/red]") == r"\[red]boom\[/red]"
    assert _safe(12345) == "12345"


def test_console_tables_escape_untrusted_values():
    from bacmap.interfaces.cli.console import _sample_table, _task_table

    sample = _sample_table(
        [
            {
                "sample_id": "S1",
                "verdict": "[red]Salmonella[/red]",
                "st": "19",
                "serovar": "[blue]X",
                "n_card": 0,
                "n_vfdb": 0,
            }
        ]
    )
    assert sample.columns[1]._cells[0] == r"\[red]Salmonella\[/red]"
    assert sample.columns[3]._cells[0] == r"\[blue]X"

    task = _task_table([{"task_id": "t1", "task_type": "analyze", "state": "running",
                         "current_step": "[b]qc[/b]", "submitted_by": "[i]me"}])
    assert task.columns[3]._cells[0] == r"\[b]qc\[/b]"
    assert task.columns[4]._cells[0] == r"\[i]me"


def test_task_submit_rejects_non_object_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("BACMAP_LANG", "zh")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bacmap", "task", "submit", "--type", "curate",
            "--home", str(tmp_path), "--scope", "[1,2]",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert "JSON 对象" in str(exc.value.code)
