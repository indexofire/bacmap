"""Agent-facing operating rules shared by MCP instructions and harness installers.

The text is deliberately agent-agnostic: the same rules must work for Hermes, Pi, DSH,
OpenCode, Codex or any other MCP client.  Harness-specific files are generated from this
module (``bacmap agent install``); they are never the source of truth.
"""

from __future__ import annotations


def external_operating_rules(
    profile: str | None = None, max_data_class: str | None = None
) -> str:
    """Rules injected into an external harness (MCP instructions or installed file).

    The MCP server passes its actual profile; installers leave it unset so a static
    file never claims a profile that the running server may not use.
    """
    if profile and max_data_class:
        permission = (
            "5) 你的实际权限由本 MCP 实例的 Profile 决定，而不是角色说明书中的文字；"
            f"本实例 Profile={profile}，工具数据级别上限 {max_data_class}（ADR-16）。"
        )
    else:
        permission = (
            "5) 你的实际权限由当前 MCP 实例的 Profile 决定，而不是本文件或角色说明书"
            "中的文字；Profile 与数据级别上限以 server instructions 为准（ADR-16）。"
        )
    return (
        "bacmap 病原微生物基因组分析。操作规程："
        "1) 分析/写入先调用 bacmap_create_plan，把 plan_id/version/plan_hash/confirm_url "
        "交给用户；默认由人在 bacmap Web/CLI/本地对话框确认（智能体不能确认），"
        "除非管理员已显式启用服务端 auto_confirm 预授权策略。"
        "2) 确认后用 bacmap_get_plan 获取 task_ids，用 bacmap_task_status 跟踪，"
        "用 bacmap_task_result 汇总；结论必须引用样本/task/run 标识。"
        "3) 不要用 Harness 自己的 shell/文件工具运行 snakemake/gside/gspec/gmlst，"
        "也不要读取原始序列；用户应提供绝对路径或样本 ID，由 bacmap 在本地执行。"
        "mine 脚本必须从 context.json（gom_db/results_dir/schema）读取数据，"
        "禁止硬编码样本清单或按固定下标切分 ID；先用 schema 与真实取值核对。"
        "4) 只读/计算工具可直接调用；角色说明书见 bacmap_role_<role> prompts 与 "
        "skill://bacmap/<role>/SKILL.md resources。"
        "5) analyze 计划支持按用户输入前提灵活省略可选步骤与覆盖白名单工具参数："
        "若用户声明“数据已是 clean data / 不做 fastp”，在 AnalyzeParams 中设 "
        "skip_steps=['qc']（原始 R1/R2 将直连组装与 SNP）；若声明“无需注释/无需 SNP”，"
        "设 skip_steps=['annotation'] 或 ['snp']（核心必选步骤 input_samples/assembly/"
        "species/report 不可跳过）；若用户对 fastp/shovill/flye/unicycler 提出参数要求"
        "（如“Nanopore 已过滤 <1kb 片段，Flye --min-overlap 用默认”或指定 ont_mode/"
        "genome_size/iterations/meta/unicycler mode），通过类型化 tool_params 表达"
        "（Flye min_overlap 默认即为自动 [auto]，需覆盖本地固定值回自动时设 0），并把"
        "用户的输入前提与调参依据写入 input_assumptions 与 rationale 供人工确认，绝不"
        "拼接任意 shell 参数。"
        f"{permission.replace('5)', '6)')}"
    )
