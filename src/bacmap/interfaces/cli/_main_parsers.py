"""Declarative top-level argparse builder for the ``bacmap`` CLI."""

from __future__ import annotations

import argparse
from importlib.metadata import version as pkg_version
from typing import Any

from bacmap.core.analysis.species_modes import SPECIES_MODES
from bacmap.interfaces.cli import selection as selection_cli
from bacmap.interfaces.cli._main_common import (
    _add_home,
    _add_json,
    _parse_port_arg,
)
from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.i18n import T

_COMMAND_METAVAR = (
    "{start,overview,task,plan,record,run,gom,config,doctor,backup,"
    "restore,results,events,isolate,specimen,sample,search,selection,db,research,"
    "agent,stats,detect,species,reference,database,completion,ops}"
)


def _epilog() -> str:
    """双列分组帮助：长驻界面 vs 一次性命令（`bacmap --help` 尾部说明）。"""
    interfaces_label = T(
        "Long-running interfaces (take over the terminal or a port)",
        "界面/模式（启动后接管终端或端口）",
    )
    commands_label = T(
        "One-shot commands (query/write; all support --json)",
        "命令（一次性查询/写操作，均支持 --json）",
    )
    note = T(
        "Each interface keeps its own flags, e.g. `bacmap start mcp --profile local-trusted`.",
        "注：各界面保留自己的参数，如 `bacmap start mcp --profile local-trusted`。",
    )
    return (
        f"{interfaces_label}: bacmap start {{mcp|web|tui|console}} · bacmap stop|restart\n"
        f"{commands_label}: overview · task · plan · record · run · gom · "
        "sample · search · selection · research · agent\n"
        f"{note}"
    )


def _add_start_parsers(sub: Any, h: Any) -> None:
    """长驻界面入口（启动后接管终端或端口）统一挂在 ``bacmap start`` 之下。"""
    p_start = sub.add_parser(
        "start",
        help=T(
            "start a long-running interface: mcp | web | tui | console",
            "启动长驻界面：mcp | web | tui | console",
        ),
    )
    start_sub = add_subcommands(
        p_start,
        dest="start_target",
        metavar="{mcp,web,tui,console}",
    )

    p_mcp = start_sub.add_parser(
        "mcp",
        help=T(
            "start the MCP server (stdio or Streamable HTTP)",
            "启动 MCP 服务器（stdio 或 Streamable HTTP）",
        ),
    )
    _add_home(p_mcp)
    p_mcp.add_argument(
        "--read-only",
        action="store_true",
        help=T("read-only mode (no task-submission tools)", "只读模式（不暴露任务提交工具）"),
    )
    from bacmap.interfaces.mcp.launch import add_profile_argument

    add_profile_argument(p_mcp)
    p_mcp.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help=T("transport", "传输"),
    )
    p_mcp.add_argument(
        "--host",
        default="127.0.0.1",
        help=T("HTTP bind address (default loopback only)", "HTTP 绑定地址（默认仅本机）"),
    )
    p_mcp.add_argument(
        "--port",
        type=int,
        default=8765,
        help=T("HTTP port (default 8765)", "HTTP 端口（默认 8765）"),
    )
    p_mcp.add_argument(
        "--uds",
        default="",
        help=T("use a unix socket path instead", "改用 unix socket 路径"),
    )
    p_mcp.add_argument(
        "--token-env",
        default="BACMAP_MCP_TOKEN",
        help=T("bearer token env var name", "Bearer token 环境变量名"),
    )
    p_mcp.set_defaults(func=h._run_mcp)

    p_web = start_sub.add_parser("web", help=T("start the Web console", "启动 Web 控制台"))
    _add_home(p_web)
    p_web.add_argument(
        "--host",
        default="127.0.0.1",
        help=T("bind address (default loopback only)", "绑定地址（默认仅本机）"),
    )
    p_web.add_argument(
        "--port",
        type=int,
        default=8800,
        help=T("port (default 8800)", "端口（默认 8800）"),
    )
    p_web.add_argument(
        "--token-env",
        default="BACMAP_WEB_TOKEN",
        help=T("bearer token env var name", "Bearer token 环境变量名"),
    )
    p_web.add_argument(
        "-D",
        "--daemon",
        action="store_true",
        help=T(
            "run in the background (daemon); PID file at $BACMAP_HOME/web.pid, "
            "log at $BACMAP_HOME/web.log; stop with `bacmap stop`",
            "后台守护进程方式运行；PID 写入 $BACMAP_HOME/web.pid，日志 "
            "$BACMAP_HOME/web.log；停止用 `bacmap stop`",
        ),
    )
    p_web.set_defaults(func=h._run_web)

    p_tui = start_sub.add_parser(
        "tui", help=T("start the fullscreen TUI (Textual)", "启动全屏 TUI（Textual）")
    )
    _add_home(p_tui)
    p_tui.set_defaults(func=h._run_tui)

    p_console = start_sub.add_parser(
        "console", help=T("start the interactive menu", "启动交互式菜单")
    )
    _add_home(p_console)
    p_console.set_defaults(func=h._run_console)


def _add_daemon_parsers(sub: Any, h: Any) -> None:
    """后台 Web 守护进程的生命周期管理（stop/restart）。"""
    for command, func, help_text, help_zh in (
        (
            "stop",
            h._run_stop,
            "stop the background Web daemon (SIGTERM, then SIGKILL on timeout)",
            "停止后台 Web 守护进程（SIGTERM，超时后 SIGKILL）",
        ),
        (
            "restart",
            h._run_restart,
            "restart the background Web daemon (reuses the last start options)",
            "重启后台 Web 守护进程（复用上次启动参数）",
        ),
    ):
        p = sub.add_parser(command, help=T(help_text, help_zh))
        p.add_argument(
            "target",
            nargs="?",
            default="web",
            choices=["web"],
            help=T("daemon target (only web for now)", "守护进程目标（目前仅 web）"),
        )
        _add_home(p)
        p.add_argument(
            "--timeout",
            type=float,
            default=10.0,
            help=T(
                "seconds to wait for graceful shutdown before SIGKILL",
                "优雅退出等待秒数，超时后 SIGKILL",
            ),
        )
        if command == "restart":
            p.add_argument("--host", default="", help=T("override host", "覆盖绑定地址"))
            p.add_argument(
                "--port",
                type=_parse_port_arg,
                default=None,
                help=T("override port", "覆盖端口"),
            )
            p.add_argument(
                "--token-env",
                default="",
                help=T("override bearer token env var", "覆盖 Bearer 令牌环境变量名"),
            )
        p.set_defaults(func=func)


def _add_selection_commands(parent: Any, *, default_tool: str, dest: str) -> None:
    subparsers = add_subcommands(parent, dest=dest)

    d_path = subparsers.add_parser(
        "path", help=T("show the resolved selection path", "显示工具选择解析路径")
    )
    _add_home(d_path)
    _add_json(d_path)
    d_path.add_argument(
        "--selection",
        default="",
        help=T("explicit tool_selection.yaml", "显式 tool_selection.yaml 路径"),
    )
    d_path.set_defaults(func=selection_cli.run_selection_path)

    d_options = subparsers.add_parser(
        "options", help=T("list species defaults and catalogs", "列出物种默认值与 catalog")
    )
    _add_home(d_options)
    _add_json(d_options)
    d_options.add_argument("--tool", choices=["gspec", "gmlst", "all"], default=default_tool)
    d_options.add_argument(
        "--species", default="", help=T("species code/label", "物种码/标签（如 VPA）")
    )
    d_options.add_argument("--datadir", default="", help=T("gspec datadir", "gspec datadir"))
    d_options.add_argument(
        "--selection",
        default="",
        help=T("explicit tool_selection.yaml", "显式 tool_selection.yaml 路径"),
    )
    d_options.add_argument(
        "--downloaded-only",
        action="store_true",
        help=T("gmlst: only cached schemes", "gmlst: 只看已下载 scheme"),
    )
    d_options.set_defaults(func=selection_cli.run_selection_options)

    d_show = subparsers.add_parser(
        "show", help=T("show the effective selection", "显示生效的工具选择")
    )
    _add_home(d_show)
    _add_json(d_show)
    d_show.add_argument("--species", default="", help=T("filter one species", "只看一个物种"))
    d_show.add_argument(
        "--selection",
        default="",
        help=T("explicit tool_selection.yaml", "显式 tool_selection.yaml 路径"),
    )
    d_show.add_argument(
        "--diff",
        action="store_true",
        help=T("diff against registry defaults", "显示与 registry 默认的差异"),
    )
    d_show.set_defaults(func=selection_cli.run_selection_show)

    d_validate = subparsers.add_parser(
        "validate", help=T("validate the selection", "校验工具选择")
    )
    d_validate.add_argument(
        "path",
        nargs="?",
        default="",
        help=T("file to validate (default: effective)", "待校验文件（缺省用生效路径）"),
    )
    _add_home(d_validate)
    _add_json(d_validate)
    d_validate.add_argument("--datadir", default="", help=T("gspec datadir", "gspec datadir"))
    d_validate.add_argument(
        "--downloaded-only",
        action="store_true",
        help=T("gmlst: only cached schemes", "gmlst: 只看已下载 scheme"),
    )
    d_validate.set_defaults(func=selection_cli.run_selection_validate)

    d_select = subparsers.add_parser(
        "select", help=T("interactive or JSON/YAML proposal", "交互/从 JSON 生成工具选择")
    )
    _add_home(d_select)
    _add_json(d_select)
    d_select.add_argument("--tool", choices=["gspec", "gmlst", "all"], default=default_tool)
    d_select.add_argument(
        "--species", default="", help=T("species code/label", "物种码/标签（交互时可省略）")
    )
    d_select.add_argument(
        "--databases",
        default="",
        help=T("gspec: comma-separated DB names", "gspec: 逗号分隔的库名"),
    )
    d_select.add_argument(
        "--modes",
        default="",
        help=T("gmlst: mlst,cgmlst,wgmlst,tgmlst", "gmlst: mlst,cgmlst,wgmlst,tgmlst"),
    )
    d_select.add_argument(
        "--schemes",
        default="",
        help=T("gmlst: mlst=name,cgmlst=name", "gmlst: mlst=name,cgmlst=name"),
    )
    d_select.add_argument(
        "--from-json", default="", help=T("full proposal JSON", "完整 proposal JSON")
    )
    d_select.add_argument(
        "--from-yaml", default="", help=T("full proposal YAML", "完整 proposal YAML")
    )
    d_select.add_argument(
        "--selection",
        default="",
        help=T("target tool_selection.yaml", "目标 tool_selection.yaml 路径"),
    )
    d_select.add_argument("--datadir", default="", help=T("gspec datadir", "gspec datadir"))
    d_select.add_argument(
        "--downloaded-only",
        action="store_true",
        help=T("gmlst: only cached schemes", "gmlst: 只看已下载 scheme"),
    )
    d_select.add_argument("--mode", choices=["extend", "replace"], default="replace")
    d_select.add_argument("--yes", action="store_true", help=T("skip confirmation", "跳过确认"))
    d_select.add_argument(
        "--dry-run", action="store_true", help=T("print only, do not write", "只打印，不写盘")
    )
    d_select.set_defaults(func=selection_cli.run_selection_select)


def _add_task_parsers(sub: Any, h: Any) -> None:
    p_task = sub.add_parser("task", help=T("task queries and write operations", "任务查询与写操作"))
    task_sub = add_subcommands(p_task, dest="task_command")

    t_ls = task_sub.add_parser("list", aliases=["ls"], help=T("list recent tasks", "列出最近任务"))
    _add_home(t_ls)
    _add_json(t_ls)
    t_ls.add_argument("--limit", type=int, default=50)
    t_ls.set_defaults(func=h._run_task_ls)

    t_show = task_sub.add_parser("show", help=T("show task status", "查看任务状态"))
    t_show.add_argument("task_id")
    _add_home(t_show)
    _add_json(t_show)
    t_show.set_defaults(func=h._run_task_show)

    t_sub = task_sub.add_parser(
        "submit", help=T("submit an analyze/curate task", "提交 analyze/curate 任务")
    )
    t_sub.add_argument(
        "--fasta-dir",
        help=T(
            "assembly FASTA directory: recursively scan .fna/.fasta/.fa, "
            "register, then submit analyze",
            "组装 FASTA 目录：递归扫描 .fna/.fasta/.fa 登记后提交 analyze",
        ),
    )
    t_sub.add_argument(
        "--fastq-dir",
        help=T(
            "reads directory: detect *_R1/_R2 pairs, register, then submit analyze",
            "reads 目录：识别 *_R1/_R2 配对登记后提交 analyze",
        ),
    )
    t_sub.add_argument(
        "--species",
        help=T(
            "sample species (code or name; per-isolate auto-detection from FASTA when omitted)",
            "样本物种（码或名称；省略时 FASTA 逐株自动识别）",
        ),
    )
    t_sub.add_argument(
        "--species-mode",
        default=None,
        help=T(
            "species identification mode: single tier (marker/ani/mash/sourmash/gtdbtk/all) "
            "or '+' combination (e.g. marker+ani, marker+ani+sourmash; default: deployed config)",
            "物种鉴定模式：单档（marker/ani/mash/sourmash/gtdbtk/all）或 '+' 组合并发仲裁"
            "（如 marker+ani、marker+ani+sourmash；缺省用部署配置）",
        ),
    )
    t_sub.add_argument(
        "--species-escalation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=T(
            "escalate unresolved species markers (default: deployed config)",
            "未定种时按档位升级（缺省用部署配置）",
        ),
    )
    t_sub.add_argument(
        "--species-mode-max",
        choices=SPECIES_MODES,
        default=None,
        help=T(
            "highest species mode in the escalation ladder (default: deployed config)",
            "物种升级阶梯的最高模式（缺省用部署配置）",
        ),
    )
    t_sub.add_argument(
        "--species-db",
        action="append",
        default=None,
        help=T(
            "explicit gside database selector ([LAYER:]NAME_OR_PATH, e.g. marker:cpin "
            "or ani:default; repeatable or comma-separated)",
            "显式指定 gside 数据库选择器（[LAYER:]NAME_OR_PATH，如 marker:cpin 或 ani:default；"
            "可重复传参或逗号分隔）",
        ),
    )
    t_sub.add_argument(
        "--taxonomy-validation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=T(
            "run CheckM2 + GTDB-Tk assembly/taxonomy validation in the taxonomy env",
            "在 taxonomy 环境运行 CheckM2 + GTDB-Tk 组装质量/分类验证",
        ),
    )
    t_sub.add_argument("--type", choices=["analyze", "reanalyze", "curate"], required=True)
    t_sub.add_argument(
        "--samples",
        default="",
        help=T(
            "comma-separated sample IDs (analyze/reanalyze)",
            "样本 ID，逗号分隔（analyze/reanalyze）",
        ),
    )
    t_sub.add_argument(
        "--scope",
        default="",
        help=T(
            'filter JSON (curate, e.g. {"pathogen":"Salmonella"})',
            '筛选 JSON（curate，如 {"pathogen":"Salmonella"}）',
        ),
    )
    t_sub.add_argument(
        "--steps",
        default="",
        help=T(
            "reanalyze: comma-separated stages (mlst/amr/annotation)",
            "reanalyze：阶段，逗号分隔（mlst/amr/annotation）",
        ),
    )
    t_sub.add_argument(
        "--base-run",
        default="",
        help=T(
            "reanalyze: base run_id (default: common latest run)",
            "reanalyze：base run_id（默认取共同最近一次运行）",
        ),
    )
    t_sub.add_argument(
        "--annotation",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=T(
            "run Bakta/eggNOG annotation (use --no-annotation for a faster run)",
            "运行 Bakta/eggNOG 注释（--no-annotation 可显著提速）",
        ),
    )
    t_sub.add_argument(
        "--panel-databases",
        default="",
        help=T(
            "comma-separated virulence/AMR/plasmid databases "
            "(default: admin selection; e.g. vfdb,victors,card,resfinder)",
            "毒力/耐药/质粒筛查库，逗号分隔（缺省用管理员默认值；"
            "如 vfdb,victors,card,resfinder）",
        ),
    )
    t_sub.add_argument(
        "--resource-profile",
        choices=["auto", "low", "balanced", "max"],
        default="",
        help=T(
            "host resource profile (auto caps by CPU load and free RAM)",
            "主机资源档位（auto 按 CPU 负载与可用内存自动限流）",
        ),
    )
    t_sub.add_argument(
        "--pipeline",
        default="",
        help=T(
            "analyze pipeline template name or local YAML file (default: admin default)",
            "analyze 分析流程模板名或本地 YAML 文件（缺省使用管理员默认流程）",
        ),
    )
    t_sub.add_argument(
        "--skip-steps",
        default="",
        help=T(
            "comma-separated optional analyze steps to omit for this run "
            "(e.g. qc,annotation; core steps cannot be skipped)",
            "本次分析临时省略的可选步骤，逗号分隔（如 qc,annotation；核心步骤不可跳过）",
        ),
    )
    t_sub.add_argument(
        "--tool-params",
        default="",
        help=T(
            "JSON object of typed tool overrides (fastp/shovill/flye/unicycler), "
            "e.g. '{\"flye\":{\"ont_mode\":\"hq\",\"min_overlap\":0}}'",
            "类型化外部工具参数覆盖 JSON（fastp/shovill/flye/unicycler），"
            "例如 '{\"flye\":{\"ont_mode\":\"hq\",\"min_overlap\":0}}'",
        ),
    )
    t_sub.add_argument(
        "--assumption",
        action="append",
        default=[],
        help=T(
            "input data assumption/rationale note recorded in run metadata (repeatable)",
            "输入数据前提或调参说明，写入运行元数据留痕（可重复传参）",
        ),
    )
    t_sub.add_argument("--by", default="cli", help=T("submitter", "提交者"))
    _add_home(t_sub)
    _add_json(t_sub)
    t_sub.set_defaults(func=h._run_task_submit)

    t_appr = task_sub.add_parser(
        "approve",
        help=T("sign an approval (tasks awaiting_approval)", "审批签名（awaiting_approval 任务）"),
    )
    t_appr.add_argument("task_id")
    t_appr.add_argument("--approver", required=True)
    t_appr.add_argument("--decision", choices=["approve", "reject"], required=True)
    t_appr.add_argument(
        "--signature",
        default="",
        help=T(
            "optional signer note (stored alongside the generated object-bound signature)",
            "可选签名备注（与自动生成的对象绑定签名一并保存）",
        ),
    )
    t_appr.add_argument(
        "--yes",
        action="store_true",
        help=T("skip interactive confirmation on a TTY", "在交互终端跳过二次确认"),
    )
    t_appr.add_argument("--comment", default=None)
    _add_home(t_appr)
    t_appr.set_defaults(func=h._run_task_approve)

    t_cancel = task_sub.add_parser("cancel", help=T("cancel a task", "取消任务"))
    t_cancel.add_argument("task_id")
    _add_home(t_cancel)
    t_cancel.set_defaults(func=h._run_task_cancel)

    t_pause = task_sub.add_parser(
        "pause",
        help=T(
            "pause a running task (workflow stops at the next step boundary)",
            "暂停任务（工作流在下一个步骤边界收场，snakemake 跑完当前规则）",
        ),
    )
    t_pause.add_argument("task_id")
    _add_home(t_pause)
    t_pause.set_defaults(func=h._run_task_pause)

    t_resume = task_sub.add_parser(
        "resume",
        help=T(
            "resume a paused/failed(interrupted) task (same run dir, snakemake "
            "rerun-incomplete continues from completed rules)",
            "恢复暂停/中断的任务（同一 run 目录，已完成规则不重算）",
        ),
    )
    t_resume.add_argument("task_id")
    _add_home(t_resume)
    t_resume.set_defaults(func=h._run_task_resume)


def _build_parser(handlers: Any) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bacmap",
        description=T(
            "bacmap local pathogen genomics analysis system (architecture-frozen-v1)",
            "bacmap 本地病原菌基因组分析系统（architecture-frozen-v1）",
        ),
        epilog=_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"bacmap {pkg_version('bacmap')}",
    )
    sub = add_subcommands(
        parser,
        dest="command",
        metavar=_COMMAND_METAVAR,
    )

    _add_start_parsers(sub, handlers)
    _add_daemon_parsers(sub, handlers)

    p_ov = sub.add_parser("overview", help=T("system overview", "系统概览"))
    _add_home(p_ov)
    _add_json(p_ov)
    p_ov.set_defaults(func=handlers._run_overview)

    _add_task_parsers(sub, handlers)

    p_baseline = sub.add_parser(
        "baseline",
        help=T("local epidemiological feature library releases", "本地流行特征库发布版本"),
    )
    baseline_sub = add_subcommands(p_baseline, dest="baseline_command")

    b_ls = baseline_sub.add_parser(
        "list", aliases=["ls"], help=T("list baseline releases", "列出特征库发布版本")
    )
    _add_home(b_ls)
    _add_json(b_ls)
    b_ls.set_defaults(func=handlers._run_baseline_ls)

    b_show = baseline_sub.add_parser(
        "show", help=T("show one baseline release", "查看单个特征库版本")
    )
    b_show.add_argument("version", type=int, help=T("release version number", "版本号"))
    _add_home(b_show)
    _add_json(b_show)
    b_show.set_defaults(func=handlers._run_baseline_show)

    from bacmap.interfaces.cli.agent import add_parser as add_agent_parser
    from bacmap.interfaces.cli.config_cmd import add_parser as add_config_parser
    from bacmap.interfaces.cli.evidence import add_parser as add_evidence_parser
    from bacmap.interfaces.cli.imports_cmd import add_parser as add_imports_parser
    from bacmap.interfaces.cli.isolates import add_parser as add_isolate_parser
    from bacmap.interfaces.cli.ops import add_parser as add_ops_parser
    from bacmap.interfaces.cli.personal import add_parser as add_personal_parser
    from bacmap.interfaces.cli.pipeline_cmd import add_parser as add_pipeline_parser
    from bacmap.interfaces.cli.plans import add_parser as add_plan_parser
    from bacmap.interfaces.cli.quickwin import add_parser as add_quickwin_parser
    from bacmap.interfaces.cli.records import add_parser as add_record_parser
    from bacmap.interfaces.cli.research import add_parser as add_research_parser
    from bacmap.interfaces.cli.specimens import add_parser as add_specimen_parser
    from bacmap.interfaces.cli.trace import add_parser as add_trace_parser
    from bacmap.interfaces.cli.update_cmd import add_parser as add_update_parser
    from bacmap.interfaces.cli.users import add_parser as add_user_parser

    add_plan_parser(sub, _add_home, _add_json)
    add_record_parser(sub, _add_home, _add_json)
    add_config_parser(sub, _add_home, _add_json)
    add_research_parser(sub, _add_home, _add_json)
    add_agent_parser(sub, _add_home, _add_json)
    add_update_parser(sub, _add_home, _add_json)
    add_evidence_parser(sub, _add_home, _add_json)
    add_imports_parser(sub, _add_home, _add_json)
    add_isolate_parser(sub, _add_home, _add_json)
    add_specimen_parser(sub, _add_home, _add_json)
    add_trace_parser(sub, _add_home, _add_json)
    add_user_parser(sub, _add_home, _add_json)
    add_personal_parser(sub, _add_home, _add_json)
    add_pipeline_parser(sub, _add_home, _add_json)
    add_ops_parser(sub, _add_home, _add_json)
    add_quickwin_parser(sub, _add_home, _add_json)

    p_sample = sub.add_parser("sample", help=T("sample queries", "样本查询"))
    sample_sub = add_subcommands(p_sample, dest="sample_command")
    s_ls = sample_sub.add_parser("ls", help=T("list completed samples", "列出已完成样本"))
    s_ls.add_argument("--limit", type=int, default=0, help=T("0=all", "0=全部"))
    s_ls.add_argument("--offset", type=int, default=0, help=T("skip N rows", "跳过 N 行"))
    _add_home(s_ls)
    _add_json(s_ls)
    s_ls.set_defaults(func=handlers._run_sample_ls)
    s_show = sample_sub.add_parser("show", help=T("show sample details", "查看样本详情"))
    s_show.add_argument("sample_id")
    _add_home(s_show)
    _add_json(s_show)
    s_show.set_defaults(func=handlers._run_sample_show)

    p_selection = sub.add_parser(
        "selection",
        help=T(
            "species→tool reference selection (gspec DBs / gmlst modes and schemes)",
            "物种→工具参考数据选择（gspec 库 / gmlst 模式与 scheme）",
        ),
    )
    _add_selection_commands(p_selection, default_tool="all", dest="selection_command")

    p_db = sub.add_parser(
        "db",
        help=T(
            "gspec-only alias for `selection --tool gspec`",
            "gspec-only 别名（等价于 selection --tool gspec）",
        ),
    )
    _add_selection_commands(p_db, default_tool="gspec", dest="db_command")

    p_search = sub.add_parser("search", help=T("search samples", "样本检索"))
    p_search.add_argument(
        "--query",
        default="",
        help=T("keyword (species/serotype/ST/gene)", "关键词（物种/血清型/ST/基因）"),
    )
    p_search.add_argument("--serotype", default="", help=T("serotype filter", "血清型过滤"))
    p_search.add_argument("--st", default="", help=T("MLST ST filter", "MLST ST 过滤"))
    p_search.add_argument(
        "--gene", default="", help=T("gene filter (AMR/virulence)", "基因过滤（AMR/毒力）")
    )
    _add_home(p_search)
    _add_json(p_search)
    p_search.set_defaults(func=handlers._run_search)

    return parser
