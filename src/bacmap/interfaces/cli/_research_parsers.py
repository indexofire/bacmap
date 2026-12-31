"""Argparse subcommand registration tree for ``bacmap research``."""

from __future__ import annotations

from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.i18n import T
from bacmap.research.models import ArtifactKind, ResearchProfile


def _add_session_and_figure_parsers(
    s: Any, add_home: Any, add_json: Any, h: Any
) -> None:
    ls = s.add_parser(
        "list", aliases=["ls"], help=T("List research sessions", "列出研究会话")
    )
    ls.add_argument("--limit", type=int, default=50)
    add_home(ls)
    add_json(ls)
    ls.set_defaults(func=h.run_ls)

    show = s.add_parser("show", help=T("Show research session", "查看研究会话"))
    show.add_argument("session_id")
    add_home(show)
    add_json(show)
    show.set_defaults(func=h.run_show)

    create = s.add_parser(
        "create",
        help=T(
            "Create an AMR association draft from an existing run",
            "从既有 run 生成 AMR 关联草案",
        ),
    )
    create.add_argument("--run-id", default="")
    create.add_argument("--gene", default="")
    create.add_argument("--test-name", default="")
    create.add_argument(
        "--analysis-type",
        default="association",
        help=T("generic analysis type (association)", "通用分析类型（association）"),
    )
    create.add_argument(
        "--spec",
        default="",
        help=T(
            "generic analysis spec JSON/file: {run_ids|cohort_id, exposures, outcomes}",
            "通用分析 spec（JSON/文件）：{run_ids|cohort_id, exposures, outcomes}",
        ),
    )
    create.add_argument(
        "--run-ids",
        default="",
        help=T(
            "comma-separated run ids for a generic analysis",
            "通用分析的数据 run，逗号分隔",
        ),
    )
    create.add_argument(
        "--profile", choices=[x.value for x in ResearchProfile], default=None
    )
    create.add_argument(
        "--study", dest="study_id", default="", help=T("link a Study", "关联 Study")
    )
    create.add_argument(
        "--cohort", dest="cohort_id", default="", help=T("link a Cohort", "关联 Cohort")
    )
    create.add_argument(
        "--plan",
        dest="plan_id",
        default="",
        help=T("link an AnalysisPlan", "关联 AnalysisPlan"),
    )
    create.add_argument("--note", default="", help=T("research note", "研究说明"))
    create.add_argument("--by", default="cli")
    add_home(create)
    add_json(create)
    create.set_defaults(func=h.run_create)

    art = s.add_parser(
        "artifact",
        help=T("Output figure/report/manuscript", "输出 figure/report/manuscript"),
    )
    art.add_argument("session_id")
    art.add_argument("kind", choices=[k.value for k in ArtifactKind])
    add_home(art)
    art.set_defaults(func=h.run_artifact)

    fig = s.add_parser(
        "figure",
        help=T(
            "Publication figure contract (spec/attach)", "发表级图片契约（spec/attach）"
        ),
    )
    fig_sub = add_subcommands(fig, dest="figure_command")
    fig_runtimes = fig_sub.add_parser(
        "runtimes",
        help=T("check recipe runtimes (R/Python/container)", "检查 recipe 运行时"),
    )
    add_json(fig_runtimes)
    fig_runtimes.set_defaults(func=h.run_figure_runtimes)
    fig_recipes = fig_sub.add_parser(
        "recipes", help=T("list figure recipes", "列出图片 recipe")
    )
    fig_recipes.add_argument(
        "--executable-only",
        action="store_true",
        help=T("only recipes with a working entrypoint", "只显示可执行 recipe"),
    )
    add_json(fig_recipes)
    fig_recipes.set_defaults(func=h.run_figure_recipes)
    fig_spec = fig_sub.add_parser(
        "spec",
        help=T("print the machine-readable figure contract", "输出图片契约 JSON"),
    )
    fig_spec.add_argument("session_id")
    add_home(fig_spec)
    add_json(fig_spec)
    fig_spec.set_defaults(func=h.run_figure_spec)
    fig_draft = fig_sub.add_parser(
        "draft", help=T("record an intermediate figure draft", "记录图片草稿")
    )
    fig_draft.add_argument("session_id")
    fig_draft.add_argument("--path", required=True, help=T("draft figure file", "草稿图片"))
    fig_draft.add_argument("--note", default="", help=T("iteration note", "迭代说明"))
    fig_draft.add_argument("--by", default="cli")
    add_home(fig_draft)
    add_json(fig_draft)
    fig_draft.set_defaults(func=h.run_figure_draft)
    fig_drafts = fig_sub.add_parser(
        "drafts", help=T("list figure drafts", "列出图片草稿")
    )
    fig_drafts.add_argument("session_id")
    add_home(fig_drafts)
    add_json(fig_drafts)
    fig_drafts.set_defaults(func=h.run_figure_drafts)
    fig_feedback = fig_sub.add_parser(
        "feedback", help=T("save feedback for a draft", "保存草稿反馈")
    )
    fig_feedback.add_argument("draft_id")
    fig_feedback.add_argument("--text", required=True)
    fig_feedback.add_argument("--by", default="cli")
    add_home(fig_feedback)
    add_json(fig_feedback)
    fig_feedback.set_defaults(func=h.run_figure_feedback)
    fig_final = fig_sub.add_parser(
        "finalize", help=T("attach a draft as the final custom figure", "草稿转最终图")
    )
    fig_final.add_argument("draft_id")
    fig_final.add_argument("--recipe", default="custom")
    fig_final.add_argument("--code", default="")
    fig_final.add_argument("--by", default="cli")
    add_home(fig_final)
    add_json(fig_final)
    fig_final.set_defaults(func=h.run_figure_finalize)
    fig_reject = fig_sub.add_parser("reject", help=T("reject a draft", "拒绝草稿"))
    fig_reject.add_argument("draft_id")
    fig_reject.add_argument("--note", default="")
    fig_reject.add_argument("--by", default="cli")
    add_home(fig_reject)
    add_json(fig_reject)
    fig_reject.set_defaults(func=h.run_figure_reject)
    fig_att = fig_sub.add_parser(
        "attach",
        help=T(
            "register a rendered figure with provenance", "登记已渲染图片及其来源"
        ),
    )
    fig_att.add_argument("session_id")
    fig_att.add_argument(
        "--path", required=True, help=T("rendered figure file", "图片文件")
    )
    fig_att.add_argument(
        "--code", default="", help=T("plotting script (optional)", "绘图脚本（可选）")
    )
    fig_att.add_argument(
        "--spec",
        default="",
        help=T("custom spec JSON (optional)", "自定义契约 JSON（可选）"),
    )
    fig_att.add_argument(
        "--renderer",
        choices=["agent-script", "bacmap-deterministic"],
        default="agent-script",
    )
    fig_att.add_argument(
        "--recipe",
        default="",
        help=T(
            "recipe id (default: custom for agent scripts)",
            "recipe id（agent 脚本默认 custom）",
        ),
    )
    fig_att.add_argument("--by", default="cli")
    add_home(fig_att)
    add_json(fig_att)
    fig_att.set_defaults(func=h.run_figure_attach)
    fig_render = fig_sub.add_parser(
        "render",
        help=T(
            "render a session figure with a builtin recipe",
            "用 builtin recipe 确定性渲染 session 图片",
        ),
    )
    fig_render.add_argument("session_id")
    fig_render.add_argument(
        "--recipe",
        default="association_bar",
        help=T(
            "builtin recipe id (see `figure recipes`)",
            "builtin recipe id（见 `figure recipes`）",
        ),
    )
    fig_render.add_argument("--by", default="cli")
    add_home(fig_render)
    add_json(fig_render)
    fig_render.set_defaults(func=h.run_figure_render)
    fig_tpl = fig_sub.add_parser(
        "template",
        help=T(
            "write the B-tier custom figure script template",
            "输出 B 档自定义图脚本模板",
        ),
    )
    fig_tpl.add_argument(
        "--output",
        default="",
        help=T("target file (default: print to stdout)", "目标文件（默认打印到 stdout）"),
    )
    add_json(fig_tpl)
    fig_tpl.set_defaults(func=h.run_figure_template)


def _add_phylo_stats_request_parsers(
    s: Any, add_home: Any, add_json: Any, h: Any
) -> None:
    phylo_p = s.add_parser(
        "phylo",
        help=T(
            "Phylogenetic planning (profile/plan/XML)",
            "系统发育规划（profile/plan/XML）",
        ),
    )
    phylo_sub = add_subcommands(phylo_p, dest="phylo_command")
    phylo_prof = phylo_sub.add_parser(
        "profile", help=T("summarise an alignment", "统计比对特征")
    )
    phylo_prof.add_argument("--alignment", required=True)
    phylo_prof.add_argument(
        "--dates", default="", help=T("taxon/date TSV", "taxon/date TSV")
    )
    phylo_prof.add_argument(
        "--partitions",
        default="",
        help=T("comma-separated partition candidates", "逗号分隔分区候选"),
    )
    add_json(phylo_prof)
    phylo_prof.set_defaults(func=h.run_phylo_profile)
    phylo_plan = phylo_sub.add_parser(
        "plan", help=T("recommend a typed PhyloPlan", "生成类型化 PhyloPlan")
    )
    phylo_plan.add_argument("--profile", required=True)
    phylo_plan.add_argument("--goal", choices=["ml", "bayesian"], default="bayesian")
    add_json(phylo_plan)
    phylo_plan.set_defaults(func=h.run_phylo_plan)
    phylo_val = phylo_sub.add_parser(
        "validate",
        help=T("validate a PhyloPlan against its profile", "校验 PhyloPlan"),
    )
    phylo_val.add_argument("--profile", required=True)
    phylo_val.add_argument("--plan", required=True)
    add_json(phylo_val)
    phylo_val.set_defaults(func=h.run_phylo_validate)
    phylo_xml = phylo_sub.add_parser(
        "xml", help=T("render a BEAST2 XML template", "渲染 BEAST2 XML 模板")
    )
    phylo_xml.add_argument("--profile", required=True)
    phylo_xml.add_argument("--plan", required=True)
    phylo_xml.add_argument("--alignment", required=True)
    phylo_xml.add_argument("-o", "--out", required=True)
    phylo_xml.add_argument(
        "--validate",
        action="store_true",
        help=T("run beast -validate", "运行 beast -validate"),
    )
    add_json(phylo_xml)
    phylo_xml.set_defaults(func=h.run_phylo_xml)
    phylo_iq = phylo_sub.add_parser(
        "iqtree", help=T("print the IQ-TREE command", "输出 IQ-TREE 命令")
    )
    phylo_iq.add_argument("--plan", required=True)
    phylo_iq.add_argument("--alignment", required=True)
    phylo_iq.add_argument("--prefix", default="iqtree")
    add_json(phylo_iq)
    phylo_iq.set_defaults(func=h.run_phylo_iqtree)

    stats = s.add_parser("stats", help=T("Deterministic statistics", "确定性统计"))
    stats_sub = add_subcommands(stats, dest="stats_command")
    logistic = stats_sub.add_parser(
        "logistic", help=T("multivariable logistic regression", "多变量 logistic 回归")
    )
    logistic.add_argument("--data", required=True, help=T("CSV/TSV table", "CSV/TSV 表"))
    logistic.add_argument(
        "--outcome", required=True, help=T("0/1 outcome column", "0/1 结局列")
    )
    logistic.add_argument(
        "--predictors",
        required=True,
        help=T("comma-separated predictor columns", "逗号分隔预测列"),
    )
    logistic.add_argument("--study", default="", help=T("save to Study", "保存到 Study"))
    logistic.add_argument("--by", default="cli")
    add_home(logistic)
    add_json(logistic)
    logistic.set_defaults(func=h.run_stats_logistic)
    stats_power = stats_sub.add_parser(
        "power",
        help=T(
            "sample size / achieved power for two proportions (a priori design)",
            "两比例比较的样本量/把握度（事先设计）",
        ),
    )
    stats_power.add_argument(
        "--p1",
        type=float,
        default=None,
        help=T("expected proportion, group 1 (exposed)", "组 1（暴露组）预期比例"),
    )
    stats_power.add_argument(
        "--p2",
        type=float,
        default=None,
        help=T("expected proportion, group 2", "组 2 预期比例"),
    )
    stats_power.add_argument(
        "--baseline",
        type=float,
        default=None,
        help=T(
            "baseline proportion (with --odds derives p1)",
            "基线比例（配 --odds 推导 p1）",
        ),
    )
    stats_power.add_argument(
        "--odds",
        type=float,
        default=None,
        help=T(
            "target odds ratio (with --baseline derives p1)",
            "目标 OR（配 --baseline 推导 p1）",
        ),
    )
    stats_power.add_argument(
        "--n1",
        type=int,
        default=None,
        help=T("group-1 n (with --n2: achieved power)", "组 1 n（配 --n2：求把握度）"),
    )
    stats_power.add_argument(
        "--n2", type=int, default=None, help=T("group-2 n", "组 2 n")
    )
    stats_power.add_argument("--alpha", type=float, default=0.05)
    stats_power.add_argument("--power", type=float, default=0.80)
    stats_power.add_argument(
        "--ratio",
        type=float,
        default=1.0,
        help=T("n2/n1 allocation ratio", "n2/n1 样本分配比"),
    )
    stats_power.add_argument(
        "--session",
        default="",
        help=T(
            "use a research session's observed proportions as the design input",
            "以某研究会话的观察比例作为设计输入",
        ),
    )
    add_home(stats_power)
    add_json(stats_power)
    stats_power.set_defaults(func=h.run_stats_power)
    stats_validate = stats_sub.add_parser(
        "validate",
        help=T(
            "external validation: compare two session associations (Woolf Q)",
            "外部验证：比较两个会话关联（Woolf Q 检验）",
        ),
    )
    stats_validate.add_argument(
        "--derivation",
        required=True,
        help=T("derivation-cohort session id", "推导队列 session id"),
    )
    stats_validate.add_argument(
        "--validation",
        required=True,
        help=T("validation-cohort session id", "验证队列 session id"),
    )
    stats_validate.add_argument("--alpha", type=float, default=0.05)
    add_home(stats_validate)
    add_json(stats_validate)
    stats_validate.set_defaults(func=h.run_stats_validate)

    adv = s.add_parser(
        "advstats",
        help=T(
            "advanced statistics (ADR-22: render/inspect the container script)",
            "高级统计（ADR-22：渲染/审阅容器脚本）",
        ),
    )
    adv_sub = add_subcommands(adv, dest="advstats_command")
    adv_render = adv_sub.add_parser(
        "render",
        help=T("render the deterministic R script for review", "渲染确定性 R 脚本供审阅"),
    )
    adv_render.add_argument(
        "--method",
        required=True,
        choices=["mixed_logistic", "iptw", "matching", "survival_km", "cox"],
    )
    adv_render.add_argument(
        "--data", required=True, help=T("CSV/TSV absolute path", "CSV/TSV 绝对路径")
    )
    adv_render.add_argument("--outcome", default="", help=T("outcome column", "结局列"))
    adv_render.add_argument(
        "--treatment", default="", help=T("treatment column", "处理列")
    )
    adv_render.add_argument(
        "--predictors", default="", help=T("comma-separated", "逗号分隔")
    )
    adv_render.add_argument(
        "--confounders", default="", help=T("comma-separated", "逗号分隔")
    )
    adv_render.add_argument("--group", default="")
    adv_render.add_argument("--time", default="")
    adv_render.add_argument("--event", default="")
    adv_render.add_argument("--alpha", type=float, default=0.05)
    adv_render.add_argument(
        "--output",
        default="",
        help=T("write to file (default: stdout)", "写入文件（默认 stdout）"),
    )
    add_json(adv_render)
    adv_render.set_defaults(func=h.run_advstats_render)

    package = s.add_parser(
        "package",
        help=T("build a submission package and STROBE draft", "生成投稿包与 STROBE 草案"),
    )
    package.add_argument("study_id")
    package.add_argument("--out", required=True, help=T("output directory", "输出目录"))
    add_home(package)
    add_json(package)
    package.set_defaults(func=h.run_package)

    request_p = s.add_parser(
        "request", help=T("Research request inbox", "研究请求收件箱")
    )
    request_sub = add_subcommands(request_p, dest="request_command")
    req_create = request_sub.add_parser(
        "create", help=T("propose a research request", "提交研究请求草案")
    )
    req_create.add_argument("--question", required=True)
    req_create.add_argument("--pathogen", default="")
    req_create.add_argument(
        "--data-class", type=int, choices=[0, 1, 2, 3, 4], default=2
    )
    req_create.add_argument("--run-id", action="append", default=[])
    req_create.add_argument("--gene", default="")
    req_create.add_argument("--test-name", default="")
    req_create.add_argument(
        "--analysis",
        choices=["association", "logistic", "phylo", "figure"],
        default="association",
    )
    req_create.add_argument("--members", default="")
    req_create.add_argument("--spec", default="")
    req_create.add_argument("--note", default="")
    req_create.add_argument("--by", default="cli")
    add_home(req_create)
    add_json(req_create)
    req_create.set_defaults(func=h.run_request_create)
    req_list = request_sub.add_parser(
        "list", aliases=["ls"], help=T("list requests", "列出请求")
    )
    req_list.add_argument("--status", default="proposed")
    req_list.add_argument("--limit", type=int, default=50)
    add_home(req_list)
    add_json(req_list)
    req_list.set_defaults(func=h.run_request_list)
    req_show = request_sub.add_parser("show", help=T("show a request", "查看请求"))
    req_show.add_argument("request_id")
    add_home(req_show)
    add_json(req_show)
    req_show.set_defaults(func=h.run_request_show)
    req_approve = request_sub.add_parser(
        "approve", help=T("approve and create research objects", "确认并创建研究对象")
    )
    req_approve.add_argument("request_id")
    req_approve.add_argument("--members", default="")
    req_approve.add_argument("--spec", default="")
    req_approve.add_argument("--note", default="")
    req_approve.add_argument("--by", default="cli")
    add_home(req_approve)
    add_json(req_approve)
    req_approve.set_defaults(func=h.run_request_approve)
    req_reject = request_sub.add_parser("reject", help=T("reject a request", "拒绝请求"))
    req_reject.add_argument("request_id")
    req_reject.add_argument("--note", default="")
    req_reject.add_argument("--by", default="cli")
    add_home(req_reject)
    add_json(req_reject)
    req_reject.set_defaults(func=h.run_request_reject)

    analysis = s.add_parser(
        "analysis", help=T("persisted analysis results", "持久化分析结果")
    )
    analysis_sub = add_subcommands(analysis, dest="analysis_command")
    ana_save = analysis_sub.add_parser(
        "save", help=T("save a result to a Study", "保存结果到 Study")
    )
    ana_save.add_argument("--study", dest="study_id", required=True)
    ana_save.add_argument("--type", required=True)
    ana_save.add_argument(
        "--result", required=True, help=T("result JSON/file", "结果 JSON/文件")
    )
    ana_save.add_argument("--params", default="")
    ana_save.add_argument("--input", action="append", default=[])
    ana_save.add_argument("--title", default="")
    ana_save.add_argument("--note", default="")
    ana_save.add_argument("--by", default="cli")
    add_home(ana_save)
    add_json(ana_save)
    ana_save.set_defaults(func=h.run_analysis_save)
    ana_list = analysis_sub.add_parser(
        "list", aliases=["ls"], help=T("list analyses", "列出分析")
    )
    ana_list.add_argument("--study", dest="study_id", required=True)
    ana_list.add_argument("--type", default="")
    ana_list.add_argument("--limit", type=int, default=50)
    add_home(ana_list)
    add_json(ana_list)
    ana_list.set_defaults(func=h.run_analysis_list)
    ana_show = analysis_sub.add_parser("show", help=T("show an analysis", "查看分析"))
    ana_show.add_argument("analysis_id")
    add_home(ana_show)
    add_json(ana_show)
    ana_show.set_defaults(func=h.run_analysis_show)

    evidence = s.add_parser("evidence", help=T("list evidence edges", "列出证据链"))
    evidence.add_argument("identifier")
    add_home(evidence)
    add_json(evidence)
    evidence.set_defaults(func=h.run_evidence)


def _add_reference_and_hotspot_parsers(
    s: Any, add_home: Any, add_json: Any, h: Any
) -> None:
    reference = s.add_parser("reference", help=T("Local literature library", "本地文献库"))
    reference_sub = add_subcommands(reference, dest="reference_command")
    rf_add = reference_sub.add_parser("add", help=T("Add a reference", "登记文献"))
    rf_add.add_argument("--title", required=True)
    rf_add.add_argument("--doi", default="")
    rf_add.add_argument("--pmid", default="")
    rf_add.add_argument("--authors", default="")
    rf_add.add_argument("--journal", default="")
    rf_add.add_argument("--year", type=int, default=None)
    rf_add.add_argument("--abstract", default="")
    rf_add.add_argument("--url", default="")
    rf_add.add_argument("--source", default="manual")
    rf_add.add_argument("--by", default="cli")
    add_home(rf_add)
    add_json(rf_add)
    rf_add.set_defaults(func=h.run_reference_add)
    rf_ls = reference_sub.add_parser(
        "ls", aliases=["list"], help=T("Search references", "检索文献")
    )
    rf_ls.add_argument("--q", default="")
    rf_ls.add_argument("--limit", type=int, default=100)
    add_home(rf_ls)
    add_json(rf_ls)
    rf_ls.set_defaults(func=h.run_reference_ls)
    rf_s = reference_sub.add_parser("show", help=T("Show a reference", "查看文献"))
    rf_s.add_argument("reference_id")
    add_home(rf_s)
    add_json(rf_s)
    rf_s.set_defaults(func=h.run_reference_show)
    rf_link = reference_sub.add_parser("link", help=T("Link to a Claim", "绑定到 Claim"))
    rf_link.add_argument("claim_id")
    rf_link.add_argument("reference_id")
    rf_link.add_argument(
        "--role",
        default="supporting",
        choices=["supporting", "contrasting", "method", "background"],
    )
    rf_link.add_argument("--by", default="cli")
    add_home(rf_link)
    add_json(rf_link)
    rf_link.set_defaults(func=h.run_reference_link)
    rf_unlink = reference_sub.add_parser(
        "unlink", help=T("Unlink from a Claim", "从 Claim 解绑")
    )
    rf_unlink.add_argument("claim_id")
    rf_unlink.add_argument("reference_id")
    rf_unlink.add_argument("--by", default="cli")
    add_home(rf_unlink)
    add_json(rf_unlink)
    rf_unlink.set_defaults(func=h.run_reference_unlink)
    rf_claim = reference_sub.add_parser(
        "for-claim", help=T("List Claim references", "列出 Claim 引用")
    )
    rf_claim.add_argument("claim_id")
    add_home(rf_claim)
    add_json(rf_claim)
    rf_claim.set_defaults(func=h.run_reference_for_claim)
    rf_lookup = reference_sub.add_parser(
        "lookup",
        help=T("Lookup DOI/PMID online (opt-in)", "在线查询 DOI/PMID（需显式开启）"),
    )
    rf_lookup.add_argument("--doi", default="")
    rf_lookup.add_argument("--pmid", default="")
    rf_lookup.add_argument("--by", default="cli")
    add_home(rf_lookup)
    add_json(rf_lookup)
    rf_lookup.set_defaults(func=h.run_reference_lookup)
    rf_import = reference_sub.add_parser(
        "import", help=T("Import BibTeX/RIS", "导入 BibTeX/RIS")
    )
    rf_import.add_argument("file", nargs="?", default="")
    rf_import.add_argument(
        "--text", default="", help=T("Inline BibTeX/RIS text", "内联文本")
    )
    rf_import.add_argument(
        "--format", default="auto", choices=["auto", "bibtex", "ris"]
    )
    rf_import.add_argument("--by", default="cli")
    add_home(rf_import)
    add_json(rf_import)
    rf_import.set_defaults(func=h.run_reference_import)
    rf_export = reference_sub.add_parser(
        "export",
        help=T(
            "Export references (BibTeX/RIS/Markdown)",
            "导出文献（BibTeX/RIS/Markdown）",
        ),
    )
    rf_export.add_argument("--claim", dest="claim_id", default=None)
    rf_export.add_argument("--q", default="")
    rf_export.add_argument(
        "--format",
        default="bibtex",
        choices=["bibtex", "ris", "markdown", "vancouver", "apa"],
    )
    rf_export.add_argument(
        "--out", default="", help=T("Write to this file", "写入该文件")
    )
    add_home(rf_export)
    add_json(rf_export)
    rf_export.set_defaults(func=h.run_reference_export)

    hotspot = s.add_parser("hotspot", help=T("Research hotspot", "研究热点"))
    hotspot_sub = add_subcommands(hotspot, dest="hotspot_command")
    ho_ls = hotspot_sub.add_parser(
        "ls", aliases=["list"], help=T("List hotspots", "列出研究热点")
    )
    ho_ls.add_argument("--limit", type=int, default=100)
    ho_ls.add_argument("--include-archived", action="store_true")
    ho_ls.add_argument("--by", default="cli")
    add_home(ho_ls)
    add_json(ho_ls)
    ho_ls.set_defaults(func=h.run_hotspot_ls)
    ho_c = hotspot_sub.add_parser("create", help=T("Create a hotspot", "创建研究热点"))
    ho_c.add_argument("--title", required=True)
    ho_c.add_argument("--question", default="")
    ho_c.add_argument("--tags", default="", help=T("Comma-separated tags", "逗号分隔标签"))
    ho_c.add_argument("--by", default="cli")
    add_home(ho_c)
    add_json(ho_c)
    ho_c.set_defaults(func=h.run_hotspot_create)
    ho_s = hotspot_sub.add_parser("show", help=T("Show a hotspot", "查看研究热点"))
    ho_s.add_argument("hotspot_id")
    ho_s.add_argument("--match-limit", type=int, default=20, dest="match_limit")
    ho_s.add_argument("--by", default="cli")
    add_home(ho_s)
    add_json(ho_s)
    ho_s.set_defaults(func=h.run_hotspot_show)
    ho_scan = hotspot_sub.add_parser(
        "scan", help=T("Rescan a hotspot", "重新扫描研究热点")
    )
    ho_scan.add_argument("hotspot_id")
    ho_scan.add_argument("--by", default="cli")
    add_home(ho_scan)
    add_json(ho_scan)
    ho_scan.set_defaults(func=h.run_hotspot_scan)
    ho_p = hotspot_sub.add_parser(
        "promote",
        help=T("Promote matches to Study + Cohort", "命中集提升为 Study + Cohort"),
    )
    ho_p.add_argument("hotspot_id")
    ho_p.add_argument("--question", default="")
    ho_p.add_argument(
        "--no-plan", action="store_false", dest="create_plan", default=True
    )
    ho_p.add_argument("--by", default="cli")
    add_home(ho_p)
    add_json(ho_p)
    ho_p.set_defaults(func=h.run_hotspot_promote)
    ho_m = hotspot_sub.add_parser(
        "mining", help=T("Descriptive mining summary", "描述性挖掘概览")
    )
    ho_m.add_argument("hotspot_id")
    ho_m.add_argument("--queryer", dest="queryer_id", default=None)
    ho_m.add_argument("--background", choices=["all", "same_species"], default="all")
    ho_m.add_argument("--min-matches", type=int, default=2, dest="min_matches")
    add_home(ho_m)
    add_json(ho_m)
    ho_m.set_defaults(func=h.run_hotspot_mining)
    ho_report = hotspot_sub.add_parser(
        "report", help=T("Generate a Markdown report", "生成 Markdown 报告")
    )
    ho_report.add_argument("hotspot_id")
    ho_report.add_argument("--queryer", dest="queryer_id", default=None)
    ho_report.add_argument(
        "--background", choices=["all", "same_species"], default="all"
    )
    ho_report.add_argument("--min-matches", type=int, default=2, dest="min_matches")
    ho_report.add_argument(
        "--out", default="", help=T("Write the report to this path", "写入该路径")
    )
    ho_report.add_argument("--by", default="cli")
    add_home(ho_report)
    add_json(ho_report)
    ho_report.set_defaults(func=h.run_hotspot_report)
    ho_reports = hotspot_sub.add_parser(
        "reports", help=T("List report history", "列出报告历史")
    )
    ho_reports.add_argument("hotspot_id")
    ho_reports.add_argument("--limit", type=int, default=20)
    add_home(ho_reports)
    add_json(ho_reports)
    ho_reports.set_defaults(func=h.run_hotspot_reports)
    ho_seen = hotspot_sub.add_parser(
        "seen", help=T("Mark matches as read for a user", "按用户标记命中已读")
    )
    ho_seen.add_argument("hotspot_id")
    ho_seen.add_argument("--match-id", action="append", default=[], dest="match_id")
    ho_seen.add_argument("--by", default="cli")
    add_home(ho_seen)
    add_json(ho_seen)
    ho_seen.set_defaults(func=h.run_hotspot_seen)
    ho_claim = hotspot_sub.add_parser(
        "claim", help=T("Create a Claim draft from a report", "从报告创建 Claim 草案")
    )
    ho_claim.add_argument("hotspot_id")
    ho_claim.add_argument("--study", required=True, dest="study_id")
    ho_claim.add_argument("--wording", required=True)
    ho_claim.add_argument(
        "--type",
        dest="claim_type",
        default="observation",
        choices=["observation", "association", "transmission", "causal", "mechanism"],
    )
    ho_claim.add_argument(
        "--level",
        dest="evidence_level",
        default="E0",
        choices=["E0", "E1", "E2", "E3", "E4"],
    )
    ho_claim.add_argument("--report", dest="report_id", default=None)
    ho_claim.add_argument("--by", default="cli")
    add_home(ho_claim)
    add_json(ho_claim)
    ho_claim.set_defaults(func=h.run_hotspot_claim)

    match = s.add_parser("match", help=T("Hotspot match", "研究热点命中"))
    match_sub = add_subcommands(match, dest="match_command")
    ma_d = match_sub.add_parser("dismiss", help=T("Dismiss a match", "忽略一条命中"))
    ma_d.add_argument("match_id")
    ma_d.add_argument("--by", default="cli")
    add_home(ma_d)
    add_json(ma_d)
    ma_d.set_defaults(func=h.run_match_dismiss)

    queryer = s.add_parser("queryer", help=T("Hotspot queryer", "研究热点查询器"))
    queryer_sub = add_subcommands(queryer, dest="queryer_command")
    q_add = queryer_sub.add_parser("add", help=T("Add a queryer", "添加查询器"))
    q_add.add_argument("hotspot_id")
    q_add.add_argument("--name", default="")
    q_add.add_argument(
        "--dsl", required=True, help=T("JSON object or file", "JSON 对象或文件")
    )
    q_add.add_argument("--no-backfill", action="store_true")
    q_add.add_argument("--by", default="cli")
    add_home(q_add)
    add_json(q_add)
    q_add.set_defaults(func=h.run_queryer_add)
    q_ls = queryer_sub.add_parser(
        "ls", aliases=["list"], help=T("List queryers", "列出查询器")
    )
    q_ls.add_argument("hotspot_id")
    q_ls.add_argument("--by", default="cli")
    add_home(q_ls)
    add_json(q_ls)
    q_ls.set_defaults(func=h.run_queryer_ls)
    q_upd = queryer_sub.add_parser("update", help=T("Update a queryer", "更新查询器"))
    q_upd.add_argument("queryer_id")
    q_upd.add_argument("--name", default=None)
    q_upd.add_argument("--dsl", default="")
    q_state = q_upd.add_mutually_exclusive_group()
    q_state.add_argument("--active", action="store_true")
    q_state.add_argument("--inactive", action="store_true")
    q_upd.add_argument("--by", default="cli")
    add_home(q_upd)
    add_json(q_upd)
    q_upd.set_defaults(func=h.run_queryer_update)
    q_scan = queryer_sub.add_parser("scan", help=T("Rescan a queryer", "重新扫描查询器"))
    q_scan.add_argument("queryer_id")
    q_scan.add_argument("--by", default="cli")
    add_home(q_scan)
    add_json(q_scan)
    q_scan.set_defaults(func=h.run_queryer_scan)
    q_del = queryer_sub.add_parser("delete", help=T("Delete a queryer", "删除查询器"))
    q_del.add_argument("queryer_id")
    q_del.add_argument("--by", default="cli")
    add_home(q_del)
    add_json(q_del)
    q_del.set_defaults(func=h.run_queryer_delete)


def _add_object_and_benchmark_parsers(
    s: Any, add_home: Any, add_json: Any, h: Any
) -> None:
    study = s.add_parser("study", help=T("Study object", "Study 对象"))
    study_sub = add_subcommands(study, dest="study_command")
    st_c = study_sub.add_parser("create", help=T("Create a Study", "创建 Study"))
    st_c.add_argument("--question", required=True)
    st_c.add_argument("--pathogen", default="")
    st_c.add_argument("--data-class", type=int, choices=[0, 1, 2, 3, 4], default=2)
    st_c.add_argument("--by", default="cli")
    add_home(st_c)
    add_json(st_c)
    st_c.set_defaults(func=h.run_study_create)
    st_ls = study_sub.add_parser(
        "ls", aliases=["list"], help=T("List Study", "列出 Study")
    )
    st_ls.add_argument("--limit", type=int, default=50)
    add_home(st_ls)
    add_json(st_ls)
    st_ls.set_defaults(func=h.run_study_ls)
    st_s = study_sub.add_parser("show", help=T("Show Study", "查看 Study"))
    st_s.add_argument("study_id")
    add_home(st_s)
    add_json(st_s)
    st_s.set_defaults(func=h.run_study_show)

    cohort = s.add_parser("cohort", help=T("Cohort object", "Cohort 对象"))
    cohort_sub = add_subcommands(cohort, dest="cohort_command")
    co_c = cohort_sub.add_parser("create", help=T("Create a Cohort", "创建 Cohort"))
    co_c.add_argument("--study", dest="study_id", required=True)
    co_c.add_argument("--name", default="")
    co_c.add_argument(
        "--members",
        required=True,
        help=T(
            "JSON array, or a JSON file containing members",
            "JSON 数组或包含 members 的 JSON 文件",
        ),
    )
    co_c.add_argument(
        "--rules", default="", help=T("JSON object or file", "JSON 对象或文件")
    )
    co_c.add_argument("--by", default="cli")
    add_home(co_c)
    add_json(co_c)
    co_c.set_defaults(func=h.run_cohort_create)
    co_p = cohort_sub.add_parser(
        "preview", help=T("Cohort dry run (without writing)", "Cohort 预检（不写库）")
    )
    co_p.add_argument("--study", dest="study_id", required=True)
    co_p.add_argument("--members", required=True)
    co_p.add_argument("--rules", default="")
    add_home(co_p)
    add_json(co_p)
    co_p.set_defaults(func=h.run_cohort_preview)
    co_f = cohort_sub.add_parser("freeze", help=T("Freeze Cohort", "冻结 Cohort"))
    co_f.add_argument("cohort_id")
    co_f.add_argument("--by", default="cli")
    add_home(co_f)
    add_json(co_f)
    co_f.set_defaults(func=h.run_cohort_freeze)
    co_ls = cohort_sub.add_parser(
        "ls", aliases=["list"], help=T("List Cohort", "列出 Cohort")
    )
    co_ls.add_argument("--study", dest="study_id", default=None)
    co_ls.add_argument("--limit", type=int, default=100)
    add_home(co_ls)
    add_json(co_ls)
    co_ls.set_defaults(func=h.run_cohort_ls)

    plan = s.add_parser("plan", help=T("AnalysisPlan object", "AnalysisPlan 对象"))
    plan_sub = add_subcommands(plan, dest="plan_command")
    pl_c = plan_sub.add_parser(
        "create",
        help=T("Create a plan (requires a frozen Cohort)", "创建计划（需已冻结 Cohort）"),
    )
    pl_c.add_argument("--study", dest="study_id", required=True)
    pl_c.add_argument("--cohort", dest="cohort_id", required=True)
    pl_c.add_argument(
        "--spec", required=True, help=T("JSON object or file", "JSON 对象或文件")
    )
    pl_c.add_argument("--by", default="cli")
    add_home(pl_c)
    add_json(pl_c)
    pl_c.set_defaults(func=h.run_plan_create)
    pl_u = plan_sub.add_parser(
        "update", help=T("Edit a draft plan spec", "编辑计划草案规格")
    )
    pl_u.add_argument("plan_id")
    pl_u.add_argument(
        "--spec", required=True, help=T("JSON object or file", "JSON 对象或文件")
    )
    pl_u.add_argument("--by", default="cli")
    add_home(pl_u)
    add_json(pl_u)
    pl_u.set_defaults(func=h.run_plan_update)
    pl_f = plan_sub.add_parser("freeze", help=T("Freeze plan", "冻结计划"))
    pl_f.add_argument("plan_id")
    pl_f.add_argument("--by", default="cli")
    add_home(pl_f)
    add_json(pl_f)
    pl_f.set_defaults(func=h.run_plan_freeze)
    pl_r = plan_sub.add_parser(
        "run", help=T("Run a frozen plan (P1 AMR recipe)", "执行冻结计划（P1 AMR recipe）")
    )
    pl_r.add_argument("plan_id")
    pl_r.add_argument("--by", default="cli")
    add_home(pl_r)
    add_json(pl_r)
    pl_r.set_defaults(func=h.run_plan_run)

    claim = s.add_parser("claim", help=T("Claim object", "Claim 对象"))
    claim_sub = add_subcommands(claim, dest="claim_command")
    cl_c = claim_sub.add_parser("create", help=T("Create a Claim draft", "创建 Claim 草案"))
    cl_c.add_argument("--study", dest="study_id", required=True)
    cl_c.add_argument(
        "--type",
        dest="claim_type",
        required=True,
        choices=["observation", "association", "transmission", "causal", "mechanism"],
    )
    cl_c.add_argument("--wording", required=True)
    cl_c.add_argument("--level", default="E0", choices=["E0", "E1", "E2", "E3", "E4"])
    cl_c.add_argument(
        "--evidence", default="", help=T("JSON object or file", "JSON 对象或文件")
    )
    cl_c.add_argument("--by", default="cli")
    add_home(cl_c)
    add_json(cl_c)
    cl_c.set_defaults(func=h.run_claim_create)
    cl_fs = claim_sub.add_parser(
        "from-session",
        help=T("Create a Claim draft from a research session", "从研究会话创建 Claim 草案"),
    )
    cl_fs.add_argument("session_id")
    cl_fs.add_argument("--wording", required=True)
    cl_fs.add_argument("--level", default="E2", choices=["E0", "E1", "E2", "E3", "E4"])
    cl_fs.add_argument("--by", default="cli")
    add_home(cl_fs)
    add_json(cl_fs)
    cl_fs.set_defaults(func=h.run_claim_from_session)
    cl_r = claim_sub.add_parser("review", help=T("Review Claim", "审核 Claim"))
    cl_r.add_argument("claim_id")
    cl_r.add_argument(
        "--decision",
        required=True,
        choices=["support", "challenge", "reject", "approve"],
    )
    cl_r.add_argument("--message", default="")
    cl_r.add_argument("--by", default="cli")
    add_home(cl_r)
    add_json(cl_r)
    cl_r.set_defaults(func=h.run_claim_review)
    cl_x = claim_sub.add_parser(
        "export", help=T("Export Claim evidence (Markdown)", "导出 Claim 证据")
    )
    cl_x.add_argument("claim_id")
    cl_x.add_argument(
        "--out", default="", help=T("Write the export to this path", "写入该路径")
    )
    cl_x.add_argument("--by", default="cli")
    add_home(cl_x)
    add_json(cl_x)
    cl_x.set_defaults(func=h.run_claim_export)
    cl_xs = claim_sub.add_parser(
        "exports", help=T("List Claim export history", "列出 Claim 导出历史")
    )
    cl_xs.add_argument("claim_id")
    cl_xs.add_argument("--limit", type=int, default=20)
    add_home(cl_xs)
    add_json(cl_xs)
    cl_xs.set_defaults(func=h.run_claim_exports)
    cl_s = claim_sub.add_parser("show", help=T("Show Claim evidence", "查看 Claim 证据"))
    cl_s.add_argument("claim_id")
    add_home(cl_s)
    add_json(cl_s)
    cl_s.set_defaults(func=h.run_claim_show)
    cl_ls = claim_sub.add_parser(
        "ls", aliases=["list"], help=T("List Claim", "列出 Claim")
    )
    cl_ls.add_argument("--study", dest="study_id", default=None)
    cl_ls.add_argument("--limit", type=int, default=100)
    add_home(cl_ls)
    add_json(cl_ls)
    cl_ls.set_defaults(func=h.run_claim_ls)

    experiment = s.add_parser("experiment", help=T("Experiment ledger", "Experiment 账本"))
    exp_sub = add_subcommands(experiment, dest="experiment_command")
    ex_r = exp_sub.add_parser("record", help=T("Record an actual run", "记录一次实际执行"))
    ex_r.add_argument("--plan", dest="plan_id", required=True)
    ex_r.add_argument(
        "--status",
        required=True,
        choices=["success", "failed", "negative", "deviated"],
    )
    ex_r.add_argument("--run-id", action="append", default=[], dest="run_id")
    ex_r.add_argument(
        "--outcome", default="", help=T("JSON object or file", "JSON 对象或文件")
    )
    ex_r.add_argument("--deviation", default="")
    ex_r.add_argument("--by", default="cli")
    add_home(ex_r)
    add_json(ex_r)
    ex_r.set_defaults(func=h.run_experiment_record)
    ex_ls = exp_sub.add_parser(
        "ls", aliases=["list"], help=T("List Experiment", "列出 Experiment")
    )
    ex_ls.add_argument("--study", dest="study_id", default=None)
    ex_ls.add_argument("--plan", dest="plan_id", default=None)
    ex_ls.add_argument("--limit", type=int, default=100)
    add_home(ex_ls)
    add_json(ex_ls)
    ex_ls.set_defaults(func=h.run_experiment_ls)

    pub = s.add_parser(
        "publication", help=T("Check publication gates G0-G3", "检查发表门 G0–G3")
    )
    pub.add_argument("study_id")
    add_home(pub)
    add_json(pub)
    pub.set_defaults(func=h.run_publication)

    outbreak = s.add_parser(
        "outbreak",
        help=T(
            "Outbreak/sporadic event mining (context only, no transmission direction)",
            "暴发/散在事件挖掘（上下文，不做传播方向）",
        ),
    )
    outbreak.add_argument(
        "--events",
        required=True,
        help=T("JSON array of events, or a file", "事件 JSON 数组或文件"),
    )
    outbreak.add_argument("--min-count", type=int, default=5, dest="min_count")
    add_home(outbreak)
    add_json(outbreak)
    outbreak.set_defaults(func=h.run_outbreak)

    sens = s.add_parser(
        "sensitivity",
        help=T(
            "2x2 sensitivity analysis (MH/leave-one-out/E-value)",
            "2×2 敏感性分析（MH/留一/E-value）",
        ),
    )
    sens.add_argument("--table", required=True, help="a,b,c,d")
    sens.add_argument(
        "--strata",
        default="",
        help=T("[[label,a,b,c,d], ...] or a file", "[[label,a,b,c,d], ...] 或文件"),
    )
    add_home(sens)
    add_json(sens)
    sens.set_defaults(func=h.run_sensitivity)

    explore = s.add_parser(
        "explore",
        help=T(
            "P3 candidate exploration (screening data only)",
            "P3 候选探索（仅 screening 数据）",
        ),
    )
    explore.add_argument("--study", dest="study_id", required=True)
    explore.add_argument(
        "--cases",
        required=True,
        help=T("JSON array of candidate cases, or a file", "候选案例 JSON 数组或文件"),
    )
    explore.add_argument("--max-tests", type=int, default=200, dest="max_tests")
    explore.add_argument(
        "--max-candidates", type=int, default=20, dest="max_candidates"
    )
    explore.add_argument("--min-n", type=int, default=20, dest="min_n")
    explore.add_argument("--max-q", type=float, default=0.05, dest="max_q")
    add_home(explore)
    add_json(explore)
    explore.set_defaults(func=h.run_explore)

    bench = s.add_parser(
        "benchmark", help=T("Run L0/L1/L2 scientific benchmarks", "运行 L0/L1/L2 科学基准")
    )
    bench.add_argument(
        "name",
        choices=["amr", "bvbrc", "osf", "verify-bvbrc", "verify-osf"],
        help=T(
            "amr=L0 synthetic; bvbrc=L1 real AMR;"
            " osf=L2 cohort summary; verify-* verifies snapshots",
            "amr=L0 合成；bvbrc=L1 真实 AMR；osf=L2 队列摘要；verify-* 校验快照",
        ),
    )
    bench.add_argument(
        "--data",
        default="",
        help=T(
            "Local data directory (default $BACMAP_HOME/benchmarks)",
            "本地数据目录（默认 $BACMAP_HOME/benchmarks）",
        ),
    )
    add_home(bench)
    add_json(bench)
    bench.set_defaults(func=h.run_benchmark)


def _register_research_parser(
    sub: Any, add_home: Any, add_json: Any, handlers: Any
) -> None:
    p = sub.add_parser(
        "research",
        help=T("Research Workbench (P1 thin path)", "Research Workbench（P1 薄链路）"),
    )
    s = add_subcommands(p, dest="research_command")
    _add_session_and_figure_parsers(s, add_home, add_json, handlers)
    _add_phylo_stats_request_parsers(s, add_home, add_json, handlers)
    _add_object_and_benchmark_parsers(s, add_home, add_json, handlers)
    _add_reference_and_hotspot_parsers(s, add_home, add_json, handlers)

    from bacmap.interfaces.cli.research_dag import add_parser as _add_dag_parser

    _add_dag_parser(s, add_home, add_json)
