# BacMAP Standalone 框架设计（冻结版 v1.10.112）

- **日期**：2026-10-09（v1.1–v1.4.7 同日修订，见第 10 节）
- **状态**：冻结（Frozen）。第 8 节的验证项全部通过后，转为"已确认"
- **依据**：第一轮辩论（`dev/debate-standalone-architecture.md`，本地资料不入库）、第二轮辩论（`dev/debate-round2-harness-vs-delivery.md`）、调研证据（`dev/research-framework-evidence.md`）（下文以"证据 §x"引用）
- **变更规则**：本文中标为"冻结"的决策，修改必须新增一条 ADR 修订记录（第 10 节），写明原因、证据与迁移成本；标为"可替换"的部分，只要不改接口即可自由替换实现。v1.5 起为大版本，修订记录编号为 v1.5.x

---

## 0. 项目定位（核心定义）

**bacmap 是一个用 Python 实现、可独立运行的本地病原基因组分析系统，内置 AI 智能体层，并通过 MCP 把自身能力开放给外部 AI 助手。**

| 问题 | 回答 |
|---|---|
| bacmap 是 Python 实现的 AI 智能体吗？ | 是，但智能体只是其中一层。核心是确定性分析内核（管线、GOM、校验、门）；智能体层（pydantic-ai + 本地模型或 LLM API，按数据分级路由）负责理解用户意图、解读结果、执行开放任务。去掉智能体层，确定性功能照常可用（C3） |
| 需要 Hermes 等平台吗？ | **不需要。** bacmap 自带 Web 界面、CLI 与**任务内**智能体（解读/开放路径），直连本地模型服务（默认 Strata）或 LLM API（ADR-08），独立完成全部功能。（v1.5：日常对话交互推荐经外部 Harness——Hermes / Pi / DSH——的原生界面进行，见 ADR-21；确定性功能与可信确认面仍由 bacmap 自带的 CLI/Web 提供。）（已于 v1.10.58–v1.10.59 修订：Web 控制台另提供可选的原生 AG-UI 对话 `[web.chat]`，默认 `off`，支持内置 `pydantic-ai` 与外部 ACP/Pi 适配器，与外部 Harness 并存。）Hermes 是可选的外部客户端之一（ADR-15） |
| 多个专家角色是"多智能体"吗？ | 不是多个智能体自主对话。是**代码编排的多角色**：同一个模型，按任务步骤用不同的角色配置（说明书 + 工具白名单 + 权限）临时创建智能体实例，做完即结束，角色之间只通过 GOM 和任务工作区交换结果（ADR-10） |
| 智能体层用什么实现？ | pydantic-ai 负责单个智能体内部的"调用模型—执行工具—校验输出"循环；多角色编排、任务状态机、门、请求队列由 bacmap 自己的代码实现（ADR-08、ADR-10）。v1.5 起 pydantic-ai 只承担**任务内**智能体（解读、开放路径）；面向用户的对话由外部 Harness 承担（ADR-21）（已于 v1.10.58 修订：显式开启 `[web.chat]` 时内置 `pydantic-ai` 后端亦可选承担 Web 原生 AG-UI 对话，计划确认与写门仍留在 bacmap 自有界面） |
| 生信分析怎么做？ | 标准分析一律走 Snakemake 工作流（L1，唯一权威来源）；LLM 写的 Python/R 脚本只用于沙箱内的探索性挖掘（L2），其结果不能成为权威事实，可经人工改写验证后晋升为 L1（ADR-11） |
| 本地流行特征库是什么？ | 不是分析用的参考数据库，而是**本地菌株的流行病学特征集合**：存于 GOM，汇总本地菌株的分型、耐药、cgMLST 谱与时间/地点/来源，用于新分离株的特征比对与地方流行特征挖掘（ADR-19） |
| 通过 MCP 整合 AI 智能体工具吗？ | **方向相反：bacmap 是 MCP 服务端，不靠 MCP 组装自己。** 内置智能体在进程内直接调用工具注册表；MCP 是对外通道，让 Hermes、Claude、Codex、Cursor、Strata 聊天页等任何 MCP 客户端使用 bacmap 的工具。bacmap 也可以作为 MCP 客户端接入少量可选的外部能力（如 GBrain 知识库），但不依赖它们 |
| 其他 AI 助手能整合 bacmap 吗？ | 能。任何支持 MCP 的助手都能调用 bacmap 的工具，并通过 MCP prompts/resources 获得领域说明书（SKILL.md 内容）。写操作一律走"提交任务"，因此门对所有客户端同样生效（ADR-07、ADR-12） |

```
          外部 AI 助手（可选）                       bacmap（独立运行）
  ┌───────────────────────────────┐    MCP    ┌──────────────────────────────────┐
  │ Hermes · Claude · Codex ·     │ ───────▶ │ MCP Server ─┐                      │
  │ Cursor · Strata 聊天页 · ...  │          │ Web / CLI ──┼─▶ 任务层（门） ─▶ 内核 │
  └───────────────────────────────┘          │ 内置智能体 ─┘        ▲              │
                                              │      │ OpenAI 兼容 API │              │
                                              └──────┼─────────────────┼──────────────┘
                                                     ▼                 │
                                     Strata（本地默认）/ LLM API   Snakemake 9
```

---

## 1. 范围与硬约束

**功能范围**：病原微生物基因组分析、GOM 数据管理与挖掘、本地流行特征库构建（v1.2 更正：菌株流行病学特征，存于 GOM，不是分析用参考库）、报告与论文撰写。

**硬约束（不可协商）**：

| # | 约束 | 来源 |
|---|---|---|
| C1 | 单台 Linux 工作站/服务器即可运行，离线可用 | project.md §2.1 |
| C2 | 序列数据（D3）与个人及流调可识别信息（D4）**永不**出本地网络（v1.10.51 起的受控 debug 双开关例外见 ADR-16）；单株分型结果（D2）默认不发公网端点，管理员可按 ADR-16 放行至 D2 为止；LLM API 只能接收数据分级允许的内容 | 第一轮裁决，v1.2/v1.4.3 细化；**用户已批准（2026-10-09，后续调整走修订流程）** |
| C3 | **没有 LLM 也能完成全部确定性功能**（分析、特征库发布、报告） | 本文新增，由 ADR-02 依赖方向 + ADR-06 确定性路径 + ADR-09 T0 档共同保证 |
| C4 | 每个结论挂证据链 `(strain_id, run_id)`：`run_id` 指向一次分析运行的完整运行记录，含分析时间、流程版本、全部参数、参考数据库与工具的实测版本、输入文件校验值（v1.2 由三元证据链扩展，ADR-18）；结果不可覆盖 | project.md §4.5–4.6 |
| C5 | LLM 产生的文本在展示、导出、入库之前必须过门 | 第二轮裁决，ADR-07 |
| C6 | 支持信创环境（麒麟/统信，含 ARM） | 第二轮辩论 |

---

## 2. 总体架构

```
┌────────────────────────── 接口层（可并存） ──────────────────────────┐
│  Web UI (FastAPI+Jinja2+htmx)   CLI   MCP Server   Hermes 插件适配器  │
└───────────────┬──────────────────────────────┬────────────────────────┘
                │ 提交任务 / 查询                │ 只读工具 / 提交任务
┌───────────────▼──────────────────────────────▼────────────────────────┐
│  bacmap.tasks   任务层：封闭任务类型 · 状态机 · 门 · 审批              │
│                 （TaskEngine 接口，默认实现 DBOS）                      │
├───────────────────────────────┬────────────────────────────────────────┤
│  bacmap.agent  智能体层        │  bacmap.workflow  工作流层              │
│  LLM 接入 · 角色 · 意图分类    │  Snakemake 9 CLI（WorkflowRunner 接口） │
│  开放路径运行时 · 沙箱         │                                        │
├───────────────────────────────┴────────────────────────────────────────┤
│  bacmap.tools   工具层：ToolSpec 注册表（唯一事实来源）                  │
├─────────────────────────────────────────────────────────────────────────┤
│  bacmap.core    领域层：engine · analysis · typing · pathogens · verify │
│  bacmap.store   存储层：GOM · 索引 · 知识库（KnowledgeStore 接口）       │
└─────────────────────────────────────────────────────────────────────────┘
        依赖方向只能自上而下；core / store / tools 不得导入 agent
```

> 注（已于 v1.4.8 / v1.10.13 修订）：上图中 Hermes 插件适配器通道已于 v1.4.8 取消（仅保留 MCP 单通道）；Web 主控制台已于 v1.10.13 迁至 Vue 3 SPA（编译产物静态托管，运行时无 Node），Jinja2 仅保留用于研究工作台工具页与报告模板。

两条路径（第二轮裁决，本轮确认）：

| 路径 | 任务类型 | 驱动者 | LLM 的作用 |
|---|---|---|---|
| 确定性路径 | 分析、特征库发布、报告 | 任务状态机（代码） | 可选：写解读，必须过门 |
| 开放路径 | 数据挖掘、论文撰写 | 内置智能体运行时（pydantic-ai） | 写脚本、检索、成稿；在沙箱内执行；产物过门 |

> 注："报告"有两类（v1.4.3 明确）：①`analyze` 任务末尾的**模板化分析报告**（确定性路径，`generate_report` 式生成，不含自由文本或仅含已过门解读）；②`write` 任务的**定制撰写**（简报、论文，开放路径，过挖掘结论门/引用门后经人工签字产出）。"报告与论文撰写"功能横跨两条路径。

---

## 3. 架构决策记录（ADR）

每条 ADR 标注：**冻结**（改动须走修订流程）或 **可替换**（接口冻结、实现可换）。

### ADR-01 语言与运行时 —— 冻结
- **决策**：Python 3.12（`>=3.12,<3.14`）；pixi 是唯一的环境管理器，同时管理 Python 依赖与生信 CLI 工具；运行时不引入 Node/Bun。
- **理由**：全部现有资产为 Python（证据 §2.1）；LLM 接入、MCP SDK、持久化执行库均为 Python 一等支持；单一环境便于离线打包（C1、C6）。
- **否决**：TypeScript 外壳（第二轮已排除）；Rust 内核（按第一轮触发条件再议）。
- **反转成本**：极高。

### ADR-02 包结构与依赖方向 —— 冻结
- **决策**：单仓库、单个发行包 `bacmap`，按第 6 节划分子包；依赖方向用 `import-linter` 在 CI 中强制。
- **规则**：
  - `core`、`store`、`tools` 不得导入 `agent`、`tasks`、接口层
  - 只有 `bacmap.agent.llm` 可以导入 LLM 库（pydantic-ai/openai）
  - 只有 `bacmap.tasks.engine` 可以导入 DBOS
  - 只有 `bacmap.workflow` 可以调用 Snakemake
  - MCP **客户端**代码只允许出现在 `bacmap.store.knowledge`（可选外部知识后端，如 GBrain）与 `bacmap.agent.llm`（如需外部工具能力）；`bacmap.interfaces.mcp` 只实现 MCP 服务端（ADR-12）
  - （v1.5）上述规则以 import-linter 契约强制（LLM 库、DBOS、MCP SDK 三条，均含函数内延迟导入）；import-linter 覆盖不到的部分（外部子包 `mcp.client`、命名空间包 `bacmap.workflow`）由 `tests/unit/test_import_boundaries.py` 补足。后续新增的 `bacmap.application` 层不得导入接口层，其计划与任务服务不得导入 `bacmap.agent`（保 C3）
- **理由**：把三个第三方依赖（LLM 库、持久化执行库、Snakemake）各自关在一个模块里，日后替换只改一处；保证 C3（去掉 agent 层，系统仍可运行）。

### ADR-03 配置与路径 —— 冻结
- **决策**：任何路径都不由源码位置推导。数据根目录 `BACMAP_HOME`（默认 `~/.local/share/bacmap`）。配置为 TOML：`BACMAP_CONFIG` 显式路径 > 命令行/模块 home 下的 `config.toml` > `$XDG_CONFIG_HOME/bacmap/config.toml`（默认 `~/.config/bacmap/config.toml`）> 内置默认值（v1.10.6）；模板 `config.example.toml` 随仓库/发行包提供，项目本地文件必须显式指定。生信工具从当前 pixi/conda 环境的 PATH 解析。
- **v1.10.8 扩展**：可选的 `tool_selection.yaml` 覆盖层（`$BACMAP_HOME/config/tool_selection.yaml`；旧 `db_selection.yaml` / `bacmap.db_selection/1` 兼容）用于按物种选择 gspec 库与 gmlst 分型模式/scheme。它是 YAML，由 `core/tool_selection.py` 加载；不改变上面的 TOML 配置解析顺序。
- **理由**：现有 `config.py` 把 `PIXI_BIN`、`PROJECT_ROOT` 写死在开发仓库目录，插件靠软链接加载（证据 §2.2）——这是 standalone 无法安装的根因。

### ADR-04 工具契约 —— 冻结
- **决策**：每个工具由一个 `ToolSpec` 描述（第 4.1 节）：输入为 pydantic 模型，JSON Schema 由模型生成，取代手写的 973 行 `schemas.py`；返回统一的 `ToolResult` 信封。
- **工具元数据**（冻结字段）：`name`、`trust_layer`（L1/L2/L3）、`effect`（`read` / `compute` / `write`）、`long_running`、`version`、`output_data_class`（v1.2 新增：工具输出的数据级别 D0–D4，决定该输出能否发送给 LLM API，见 ADR-16）。
- **迁移**：现有 29 个 `handler(args: dict) -> str` 先用适配器包装接入，再逐个改写为类型化输入。
- **理由**：工具注册表是 MCP server、Hermes 插件、内置智能体三方共用的唯一事实来源（第二轮裁决）；`effect` 字段是门与权限控制的依据。

### ADR-05 工作流引擎 —— 冻结（引擎）/ 可替换（调用方式）
- **决策**：采用 Snakemake 9（v1.1 确认），pixi 中锁定为 `snakemake = "9.27.*"`，升级次版本需重跑 V1；只通过 CLI 子进程调用，封装在 `WorkflowRunner` 接口后面；保留 `.snakemake/` 断点续跑。
- **理由**：7.x 自 2023-08 停止维护；现有代码只用 CLI，且未使用 8.x 删除的指令（证据 §2.3、§4.1），升级成本低；CLI 是 7→8→9 中最稳定的契约。
- **否决**：继续锁 7.32（冻结 Python 版本）；改用 `snakemake.api` 进程内调用（必要性不足）。

### ADR-06 任务状态机 —— 冻结（接口与表）/ 可替换（执行库）
- **决策**：
  - 封闭任务类型：`analyze`、`curate`、`mine`、`write`、`record`（v1.7 新增）（第 4.3 节；v1.2 将 `build_db` 更名为 `curate`，含义改为本地流行特征库构建，见 ADR-19；已于 v1.10.11 / v1.10.39 修订：先后增补 `research`（ADR-23）与 `reanalyze`，共七类任务）；新增类型需修订本 ADR
  - `TaskEngine` 接口的默认实现为 **DBOS Transact**（嵌入式、SQLite 系统库、MIT）
  - `tasks`、`approvals`、`analysis_runs`（ADR-18）、`baseline_releases`（ADR-19）四张表以及 GOM `events` 由 bacmap 自有，是对外可见的唯一状态；DBOS 系统库是内部实现细节，使用独立的 SQLite 文件
  - （v1.5.1）新增 `plans` 表（版本化分析计划，`tasks.sqlite` 迁移 2）；可计划任务（analyze/curate）的参数由类型化模型 `tasks/params.py` 定义；`TaskEngine.submit` 增加可选关键字参数 `task_id`，显式 ID 提交幂等
- **理由**：需要崩溃恢复、人工审批等待、长任务（96 株约 8 小时）；DBOS 是唯一同时满足"无服务进程 + SQLite + 人工等待 + 自动恢复"的方案（证据 §4.2）。自写这些的代价被两轮辩论低估。
- **兜底**：若验证项 V2 不通过，换为 `transitions` + SQLite 手写实现，接口与表不变。

### ADR-07 门 —— 冻结
- **决策**：门是任务步骤之间的代码检查点，由 `bacmap.tasks` 强制执行，任何接口层都无法绕过。
- **四道门**：

| 门 | 触发点 | 检查内容 | 不通过时 |
|---|---|---|---|
| 分析结论门 | 解读文本展示、导出或入库前 | deterministic verifier + NLI reflector（均为确定性代码，证据 §1 第 12 条） | 标记 `NEEDS_HUMAN_REVIEW`，进入审批 |
| 特征库发布门（v1.2 改） | 发布新的本地流行特征库版本前 | 纳入的每株菌：确定性校验（deterministic verifier）已通过、QC 合格、必填元数据（分离日期、地区、来源）完整、无重复菌株；个人信息已与特征数据分离；人工签名 | 拒绝发布，旧版本不变 |
| 挖掘结论门 | 挖掘产物进入报告前 | 沙箱内可复现 + 用户签字 | 产物留在工作区，不进入报告 |
| 引用门 | 论文/报告成稿前 | 每条引用都能在本地知识库中找到 | 标记缺失引用，拒绝导出 |

- **规则**：所有 `effect=write` 的操作只能经由任务提交；外部 MCP 客户端和 Hermes 不能直接写 GOM 或已发布数据库。
- **理由**：现有校验是"可选"的（第二轮 F5），本地小模型容易漏调。

### ADR-08 LLM 接入 —— 冻结（接口）/ 可替换（库）
- **决策**：pydantic-ai（锁定大版本）作为唯一的 LLM/智能体库，仅 `bacmap.agent.llm` 可导入。支持两类端点，地位相同、按配置选用（v1.2 明确）：
  - **本地模型服务**：默认 Strata（ADR-09），也兼容 vLLM、Ollama 等 OpenAI 兼容服务
  - **LLM API**：OpenAI 兼容 API（如 Z.AI GLM、DeepSeek、通义等，经 `OpenAIChatModel` + `base_url`），以及 Anthropic Messages API（经 pydantic-ai 的 Anthropic 模型）
  - 每个端点在配置中声明 `location`：`local`（本机）、`lan`（单位内网，如单位自建推理服务器，视同本地）、`cloud`（公网 API）；`cloud` 端点受 ADR-16 数据分级约束
  - 角色可分别路由到不同端点（例如意图分类用本地 Strata，文献综述成稿用 API 模型）
- **调用规则**（v1.1 按 Strata 的实际能力修订，证据 §8）：
  - 意图分类与解读生成必须使用结构化输出（JSON Schema），**解析失败即重试，最多 2 次，仍失败则按无 LLM 处理**——Strata 的结构化输出是"提示 + 事后校验"，没有语法约束解码
  - 结构化输出与工具调用**不在同一请求中混用**（Strata 拒绝 `response_format` + `tools`）：不带工具的调用用 `response_format`；带工具的智能体以"最终结果也是一个工具调用"的方式输出（pydantic-ai 的 Tool Output 模式）
  - 工具调用与分类请求一律关闭思考：`reasoning_effort: "none"`（等价于 `enable_thinking=false`）；开放路径的复杂推理可按任务开启 `low`/`medium`，并设置 `reasoning_budget_tokens`
  - Strata 部署时须安装 `jsonschema` 包，否则 `json_schema` 只校验"是否为 JSON 对象"
  - 上述规则以端点能力声明为准：配置中为每个端点标注 `supports_tools_with_schema`、`constrained_decoding`、`max_concurrency`；支持原生结构化输出的 API 端点可直接使用，代码不针对具体厂商写分支
- **理由**：同一个库覆盖结构化输出、工具调用、MCP 客户端、工具级人工审批（证据 §5.1、§6.1）；思考模式与工具调用的冲突是已知首要陷阱（证据 §5.2）。
- **否决**：LiteLLM（企业目录为付费许可、发布频繁）；直接手写 openai SDK 调用（需要自己实现校验重试与工具循环）。

### ADR-09 模型档位 —— 冻结
- **决策**：

v1.2 起，"能力档位"与"部署位置"是两个独立维度：档位决定能做什么，位置决定能看到什么数据（ADR-16）。

| 能力档位 | 示例 | 允许的用途 |
|---|---|---|
| T0 | 无 LLM | 全部确定性功能（C3） |
| T1 | 本地小模型（可选，不作默认） | 仅单步意图分类、受 Schema 约束的解读生成；**不得执行多步工具调用** |
| T2 | **Strata + Qwen3.8-Flash-Next**（本地默认）；能力相当的 LLM API 模型 | 意图分类、解读、多步工具调用、开放路径智能体 |

| 部署位置 | 示例 | 可接收的数据 |
|---|---|---|
| `local` / `lan` | Strata、单位内网推理服务器 | D0–D4 全部（仍受角色白名单约束） |
| `cloud` | GLM、DeepSeek、Claude 等公网 API | 默认 D0–D1；管理员可放宽到 D2；D3、D4 永不发送 |

- **v1.1 变更**：放弃 Qwen3-14B 作为本地默认模型；本地默认改为 Strata 运行的 Qwen3.8-Flash-Next（约 125B 参数 MoE），因此 T1 不再是必需档位，单一本地模型覆盖 T1+T2 的用途。
- **v1.2 变更**：取消原 T3 档，云端 API 按能力归入 T2，按位置受数据分级约束；本地无 GPU 的机器可只配置 API 端点运行（受数据分级约束，涉及 D2 以上数据的角色将拒绝启动）。
- **本地硬件基线**：NVIDIA/AMD 显卡 ≥12 GB 显存 + **系统内存 64 GB**（Strata 把专家权重放在内存，显存放其余部分；"64G" 按 Strata 要求理解为内存）+ SSD 约 80 GB。
- **量化档选择**：
  - 独占一台机器运行模型：IQ3_XXS（3-bit，加载部分约 47 GB，上下文 ≤128K）
  - 模型与分析管线共用一台 64 GB 机器：**IQ2_XS**（约 39 GB），或保持 IQ3_XXS 并启用 ADR-17 的资源仲裁
- 每个角色声明 `min_model_tier`；运行时发现配置的模型低于要求时，拒绝启动该角色，并提示用户改走确定性路径。
- **档位是单调的**：T2 涵盖 T1 的全部用途（配置只有 Strata 时，"最低档位 T1"的角色由 T2 模型执行）。
- **理由**：Qwen3-14B 在 BFCL V4 多轮工具调用中只有 34.8%（证据 §5.3）；Strata 在 12 GB 显存 + 64 GB 内存的普通 PC 上提供 OpenAI 兼容接口与工具调用，本机实测工具调用与结构化输出均可用（证据 §8）。Qwen3.8-Flash-Next 尚无公开的函数调用基准成绩，能否胜任以 V3 实测为准。

### ADR-10 多智能体协作 —— 冻结
- **决策**：
  - **supervisor 是代码**：意图 →（本地模型结构化分类）→ 封闭任务类型 → **拆解结果展示给用户确认** → 状态机按代码定义的步骤执行（v1.1：实测中模型给"跑样本+比较+写简报"多拆出一个未要求的 `build_db`——该任务类型 v1.2 起已更名为 `curate`，此处保留实测原貌，证据 §8）
  - **子代理串行执行**：本地模型服务是单槽位，同一时间只处理一个请求（ADR-17），子代理按队列串行运行，不并发
  - **这不是多个智能体自主对话的"多智能体系统"**，而是代码编排的多角色：按任务步骤用不同角色配置临时创建智能体实例（模型按 §4.5 路由，默认全部为本地 Strata 同一实例、串行；配置 API 端点后各角色可用异构模型），角色之间不自主对话（v1.2 明确，v1.4.3 修正"同一模型"的过时表述）
  - **角色由三类文件定义，各管一件事**（v1.2 明确）：

| 文件 | 内容 | 加载时机 | 能否约束权限 |
|---|---|---|---|
| `agent/principles.md`（全局原则，相当于 Hermes 的 SOUL.md） | 系统身份与通用原则：公卫合规、不编造结论、引用必须有出处、不确定时明说 | 每次都加载 | 不能 |
| `agent/skills/<角色>/SKILL.md`（说明书，agentskills.io 规范） | 该角色**怎么做**：方法、判读标准、输出格式 | 角色启动时加载 | 不能 |
| `agent/roles/<角色>.role.yaml`（角色清单，bacmap 自有格式） | 该角色**能做什么**：工具白名单、能力档位、可用端点位置、数据级别上限、文件范围、能否联网 | 由代码读取并强制 | **能，只有它能** |

  - 区分角色的依据是角色清单中的工具白名单与数据级别上限，由代码执行；SKILL.md 与全局原则只是给模型的指导
  - **子代理短生命周期**：领任务、读 GOM、写任务工作区、结束；子代理之间不直接通信
  - **不设 LLM 审核角色**：审核由门完成
- **角色表**：

| 角色 | 任务类型 | 最低档位 | 写权限 |
|---|---|---|---|
| 生信分析师 | analyze | T1（仅解读） | 无（结果由管线写入） |
| 特征库管理员（v1.2 替代"建库员"） | curate | T0 即可；T2 可选（元数据清洗建议、特征摘要） | 特征库暂存区 |
| 挖掘分析员 | mine | T2 | 任务工作区（沙箱内） |
| 文献查询员 | write、mine | T2 | 知识库导入暂存区 |
| 撰写员 | write | T2 | 任务工作区 |
| 流行病学专家 | analyze（cohort）、mine | T2 | 任务工作区 |

- **理由**：工具权限不能放在 SKILL.md 中，因为 agentskills.io 的 `allowed-tools` 仍是实验字段（证据 §7.4）；科研多智能体系统都收敛到"规划/执行 + 独立校验 + 显式溯源"的模式（第一轮附录 A）。

### ADR-11 开放路径执行与沙箱 —— 冻结（隔离要求）/ 可替换（技术）
- **决策**：开放路径由 pydantic-ai 智能体驱动；智能体写的脚本只能在沙箱中执行：
  - 默认使用 **Apptainer**：`--containall --cleanenv --network none`；任务工作区可读写挂载，GOM 导出数据只读挂载
  - SIF 镜像预先构建、带版本号、离线分发
  - 宿主机没有 Apptainer 时，回退到 rootless Podman（`--network none`）
- **L1 与 L2 的关系**（v1.2 明确）：
  - Snakemake 工作流（L1）是物种、血清型、MLST、耐药、毒力、溯源等结果的唯一权威来源；LLM 不得修改工作流规则
  - LLM 编写的脚本（L2）只产生探索性结果，过挖掘结论门并经签字后，在报告中标注为"探索性结果"引用，永不写入权威结果表
  - **晋升路径**：反复使用的 L2 脚本，由人改写为 Snakemake 规则或正式 `ToolSpec` 工具，补充测试并通过验证后进入 L1，原脚本与晋升记录写入 GOM `events`
- **理由**：Apptainer 是生信/HPC 的标准，单文件离线复现；Biomni 的教训是"必须隔离，且必须预打包环境"（证据 §6.2）；麒麟 V10 需开启非特权 userns。
- **Hermes 的定位**：不作为内置执行器（插件 API 无稳定性承诺，要求原生工具调用与 ≥64K 上下文，证据 §3.1、§6.1）；作为外部客户端经 MCP 或插件接入（ADR-15）。

### ADR-12 MCP 出口 —— 冻结
- **决策**：
  - **MCP 只用于对外**：内置智能体在进程内直接使用工具注册表（由 `ToolSpec` 生成 pydantic-ai 工具），不经过 MCP（v1.1 明确）
  - 使用官方 `mcp>=2.3,<3` 的 `MCPServer`，实现 2026-07-28 规范
  - 传输方式：stdio（本机客户端，如 Hermes）+ Streamable HTTP（仅绑定 127.0.0.1 或 unix socket，bearer token 鉴权）
  - 除 tools 外，把角色说明书（SKILL.md）以 MCP prompts/resources 暴露，使外部助手也能获得领域指引
  - 长任务返回作业句柄，另提供 `job_status`、`job_cancel` 工具；进度通过 `progressToken` 推送；Tasks 扩展等 SDK 支持后再采用
  - MCP 只暴露 `effect=read/compute` 的工具，以及"提交任务"类工具；不暴露直接写入
  - **Profile（v1.5）**：每个 MCP 服务实例绑定一个 Profile——`cloud`（默认）只暴露 `output_data_class ≤ cloud_max_data_class`（默认 D1，最多 D2）的工具；`local-trusted` 可见至 D4，须管理员在 `config.toml` 中设置 `[mcp] allow_local_trusted = true` 显式开启，否则拒绝启动。Profile 由启动参数决定，客户端不可自我升级；2026-07-28 规范下工具列表不随连接变化，不同 Profile 以不同实例提供（stdio 启动参数 / HTTP 各自端口与 token）；调用层再做一次数据级别校验
  - **计划工具（v1.5.1；v1.10.4 修订）**：`bacmap_create_plan` / `bacmap_revise_plan` / `bacmap_get_plan`——客户端只能建/改/查计划；默认由人在 bacmap CLI/Web/本机对话框确认，或由管理员显式配置的服务端 `[plans.auto_confirm]` 预授权确认（ADR-21）。`bacmap_submit_task` 保留为兼容入口
  - **提交者身份（v1.5）**：由服务端按传输与 Profile 认定（`mcp-stdio:<profile>:<OS 账户>` / `mcp-http:<profile>`），`bacmap_submit_task` 不再接受客户端自填的 `submitted_by`
  - **2026-07-28 规范适配（v1.5）**：Tasks 已成为官方扩展 `io.modelcontextprotocol/tasks`，但 Python SDK v2 尚未实现——长任务继续以显式句柄工具实现，语义对齐该扩展以便日后迁移；MRTR/elicitation 由客户端（Harness）应答，**不得**作为计划确认或审批证据
- **安全**：客户端配置中的启动命令写死；所有参数按 JSON Schema 严格校验；日志写 stderr（Logging 已弃用）。
- **理由**：证据 §7.1–7.3；Hermes 内置 `mcp==2.0.0` 客户端，与服务端同代（证据 §3.5）。v1.5：Hermes、Pi（≥0.99 内置 MCP）、DSH（`dsh-mcp-client`）均可作为客户端，且 Hermes 已支持 2026-07-28 无状态协议（证据 §10.56）。

### ADR-13 数据层 —— 冻结（GOM）/ 可替换（知识库实现）
- **决策**：
  - SQLite（WAL）保留，GOM 表结构沿用（证据 §2.4），以 `PRAGMA user_version` + 编号 SQL 迁移脚本管理 schema 版本
  - 新增 `tasks`、`approvals`、`analysis_runs`（运行记录，ADR-18）、`baseline_releases`（本地流行特征库版本，ADR-19）四张表（v1.2：原 `db_releases` 取消）
  - 两类"数据库版本"严格区分（v1.2）：**参考数据库**（CARD、VFDB、PlasmidFinder、MLST/cgMLST 方案等，分析的输入）的版本记在运行记录中；**本地流行特征库**（分析结果的汇总）的版本记在 `baseline_releases` 中，凡结论引用了本地特征比对，同时记录所用特征库版本
  - 知识库通过 `KnowledgeStore` 接口访问；v1 实现为 SQLite FTS5（可选 sqlite-vec）；GBrain 可作为可选的 MCP 后端，不作为依赖
  - 结构化分析事实不进入向量库（project.md §8.3）
  - （v1.5）迁移机制落地：`bacmap.store.migrations`（编号自 1 连续、单个 `BEGIN IMMEDIATE` 事务、迁移前自动备份为 `<db>.bak-v<N>`、失败整体回滚、拒绝打开高于代码版本的库）；`tasks.sqlite` 首先纳管（基线迁移 1 = `tasks` + `approvals`），其余库在后续迁移中依次纳管；v1.5.2 起 `runs.sqlite`、`baseline.sqlite`、`gom.sqlite`（按文件清单）已纳管，`data/*.sqlite` 待定
- **理由**：GOM 已经过七个版本验证。GBrain 以独立进程经 MCP 接入，Bun 运行时只存在于选择部署 GBrain 的机器上，**不进入 bacmap 运行时**，因此与 ADR-01（运行时不引入 Node/Bun）不冲突；代价是启用该后端的机器需额外维护一个 Bun 服务，故仅为可选项。

### ADR-14 Web UI —— 可替换
- **决策**：FastAPI + Jinja2 + htmx + SSE；从只读看板升级为主交互入口（任务提交、对话、审批、签名）；默认只绑定本机，局域网访问需开启鉴权。（已于 v1.10.13 修订：主控制台迁至 Vue 3 + Vite + TypeScript SPA，构建产物随仓提交并由 FastAPI 静态托管，运行时仍不引入 Node；Jinja2 仅保留研究工作台/报告页面。）
- **理由**：一线用户不使用终端（第二轮）；不引入前端工程（ADR-01）。
- **v1.5.2 补充**：新增版本化 JSON API `/api/v1`（任务、计划确认/拒绝、事件轮询与 SSE 续传、样本游标分页），与页面共用鉴权；它是可信界面，令牌不得交给外部 Harness（ADR-21）。
- **v1.10.49 补充**：可选 `accounts` 模式（本地账号 + admin/analyst/user），服务端会话与权限点；普通用户只读自己提交/归属的数据。单令牌 `bearer`/`cookie` 仍是默认，MCP 令牌体系不变。

### ADR-15 Hermes 的角色 —— 可替换（v1.1 重写）
- **定位**：Hermes 是 bacmap 的**可选外部客户端之一**，与 Claude、Codex、Cursor、Strata 聊天页等地位相同。bacmap 不依赖 Hermes 运行，也不把任何核心功能放在 Hermes 里。
- **不是"其他助手无法整合 bacmap"**：任何 MCP 客户端都能使用 bacmap 的全部工具与说明书（ADR-12）；门在 bacmap 任务层执行，与客户端无关（ADR-07）。
- **Hermes 相对普通 MCP 客户端多出的价值**（这是保留它的理由，而非依赖它的理由）：

| 能力 | 用途 | 证据 |
|---|---|---|
| 消息网关（Telegram、Slack、Signal 等） | 实验室人员在手机 IM 里查询结果、接收任务完成通知 | 证据 §3 |
| cron 定时任务 | 定时检查新上机数据、生成周报 | 证据 §3 |
| 插件钩子（`pre_tool_call` 可阻断、`transform_llm_output`） | 在 Hermes 对话中对解读文本再加一道门 | 证据 §3.4 |
| 已有插件资产与使用习惯 | hermes-bacmap 用户平滑过渡 | — |

- **接入方式**：仅 MCP（Hermes 配置 `mcp_servers` 指向 bacmap，stdio）。v1.4.8 用户裁定取消插件第二渠道：`bacmap.adapters.hermes` 与 `hermes_agent.plugins` entry-point 已删除（V4 实测 ✓ Connected / 22 工具）。
- **门的机制**（v1.4.8 起单一通道）：MCP 通道由 bacmap 服务端强制（只暴露 read/compute 工具 + 任务提交，ADR-12）。原插件通道的 Hermes 钩子防线（`pre_tool_call`/`transform_llm_output`）随通道取消一并废止。
- **不做的事**：不用 Hermes 作内置执行器（插件 API 无稳定性承诺，证据 §3.1）；不要求用户安装 Hermes。
- **v1.5 修订**：Hermes 与 Pi、DSH 并列为一等支持的外部 Harness，承担面向用户的对话交互（ADR-21）；仍只经 MCP 接入，地位"可选"不变——不安装任何 Harness 时 bacmap 的确定性功能与可信确认面完整可用。
- **理由**：现有 entry-point 声明不生效，插件靠软链接加载（证据 §2.2）；MCP 让 Hermes 与其他助手走同一条路径，维护一份代码。

### ADR-16 安全红线与数据分级 —— 冻结
- **数据分级**（v1.2 新增）：

| 级别 | 内容 | 能否发送给 `cloud` 端点 |
|---|---|---|
| D0 | 公开知识：文献、公共数据库条目、方法说明、用户的一般性提问 | 可以 |
| D1 | 去标识的聚合统计：如本地各 ST 的占比、某年耐药基因检出率 | 可以 |
| D2 | 单株分型结果：某株的物种、血清型、ST、耐药基因（不含个人信息与精确地点） | 默认不可，管理员可开启 |
| D3 | 序列与比对数据：reads、组装、等位基因谱、SNP 矩阵 | **永不**（v1.10.51 debug 双开关例外，`agent.llm`/MCP `cloud`） |
| D4 | 个人与流调可识别信息：患者姓名、电话、病例细节、精确住址 | **永不**（v1.10.51 debug 双开关例外，`agent.llm`/MCP `cloud`） |

- 执行方式：每个工具声明 `output_data_class`（ADR-04）；`bacmap.agent.llm` 在发出请求前检查本次上下文中所有内容的最高级别，超过端点允许级别即拒绝发送并记录事件；角色清单声明 `max_data_class`，路由到 `cloud` 端点的角色若需要更高级别数据，则拒绝启动
- **v1.10.51 调试例外（用户裁定 2026-11-27）**：仅当 `BACMAP_DEBUG=1`（或 `[debug].enabled=true`）**且** `BACMAP_DEBUG_ALLOW_CLOUD_D4=1`（仅环境变量）时，`agent.llm` 的 cloud 端点允许配置/接收 D3/D4；`LlmGateway` 在每次调用时复核双开关，任一关闭立即 fail-closed。MCP `cloud` Profile 的 D4 同样由第二开关控制；`local-trusted` 仍为受控本地 Profile。默认关闭；数据一旦发送到 cloud 不可撤回。
- 现有 `strain_metadata` 含患者姓名、电话等字段（证据 §2.4），这些字段一律为 D4，不进入发往 `cloud` 端点的请求，也不进入本地流行特征库的特征表
- 序列与流调数据不出本地网络
- 智能体生成的代码只在沙箱中运行，不联网
- 所有对外接口默认只绑定本机
- 数据库发布与报告导出需要人工签名，签名记录写入 `approvals` 与 GOM `events`
- （v1.5）MCP 客户端背后的模型位置不可验证，**一律按 `cloud` 处理**，除非管理员显式开启 `local-trusted` Profile（ADR-12）
- （v1.5）MCP 只保护经过 MCP 的数据；外部 Harness 自带 Shell/文件工具，部署时以操作系统账户隔离 `BACMAP_HOME`（ADR-21）


### ADR-17 本地模型资源仲裁 —— 冻结（v1.1 新增）
- **背景**：Strata 是单槽位服务，不并发处理请求；模型常驻内存约 39–47 GB，与 SPAdes/shovill 组装等内存密集步骤在 64 GB 机器上会争抢内存（本机实测：Strata 进程常驻 44.6 GB，系统可用内存约 6 GB，证据 §8）。
- **决策**：
  - `bacmap.agent.llm` 内设单一请求队列，所有 LLM 调用串行发出；每个请求带超时，超时按无 LLM 降级
  - 任务层在启动内存密集的工作流步骤前检查可用内存；不足时调用 Strata `POST /unload` 释放模型，步骤结束后 `POST /load` 重新加载（加载需 1–3 分钟），期间 LLM 请求排队或降级
  - 配置项 `llm.resources.co_located`（见 4.5 示例）：模型与管线是否同机。同机时默认启用仲裁；模型在独立主机上时关闭
  - （v1.5）外部 Harness 若直连本机 Strata，其请求不经 bacmap 串行队列：同机部署时仲裁 `unload` 期间 Harness 会话不可用；推荐 Harness 使用独立推理主机或云端端点（云端时对应 `cloud` Profile，ADR-21）
- **理由**：不仲裁时，组装可能因内存不足失败，违反"同一样本重跑结果一致"的要求；把模型视为可抢占资源，保证 C3（确定性功能优先于 LLM）。

### ADR-18 运行记录与可复现性 —— 冻结（v1.2 新增）
- **背景**：同一样本多次分析可能因参数、数据库版本、工具版本不同或工具本身的随机性而得到不同结果。现状是：`pipeline_version` 为手写标签（如 `salmonella-workflow-v0.1`），工具与数据库版本是 `ingest_results.py` 中的常量而非运行时实测值，工作流参数完全不记录，`created_at` 是入库时间而非分析时间，iqtree 未固定随机种子（证据 §9）。
- **决策**：
  - 证据链由三元组扩展为 `(strain_id, run_id)`；每次执行工作流生成一条不可修改的**运行记录**（`analysis_runs` 表 + 运行目录内的 `run_manifest.json`，两者内容一致，后者带 SHA256）
  - 运行记录字段（第 4.6 节）：分析开始与结束时间、入库时间；流程版本（工作流目录的 Git commit，有未提交改动时记录差异摘要并标记 `dirty`）；**完整的解析后参数**（config.yaml 与所有覆盖项合并后的全文及其哈希）；参考数据库清单（名称、版本、文件校验值）；工具版本（运行时调用各工具 `--version` 实测，以及 `pixi.lock` 的哈希）；输入文件 SHA256；随机种子；主机与 CPU/线程数；触发者与任务 ID
  - 涉及随机性的工具一律固定种子并把种子写入参数（如 iqtree `-seed`）；无法固定的步骤在运行记录中标记 `nondeterministic_steps`
  - LLM 生成的解读另记：端点、模型标识、位置、角色清单与说明书的 Git 版本（即 `prompt_version`）、采样参数
  - 不覆盖旧结果：每次运行产生新的结果版本，GOM 对象指向 `run_id`
  - 提供"运行比较"工具：对同一样本的两次运行，逐字段比较结果，并把差异归因到参数、数据库、工具版本、输入的不同；若运行记录中这些全部相同而结果不同，标记为不可复现并告警
- **理由**：分析时间只能说明"何时"，解释不了"为何不同"；参数与版本才是差异的来源。证据链必须能回答"这个结论是用什么、怎么算出来的"。
- **验证**：V8。

### ADR-19 本地流行特征库 —— 冻结（v1.2 新增）
- **定义**：本地流行特征库不是分析用的参考数据库，而是**本辖区菌株流行病学特征的版本化集合**，存于 GOM，用于：
  - 新分离株与本地背景的特征比对：该 ST/血清型/耐药谱在本地是否常见、是否首次出现、cgMLST 最近邻与聚类归属
  - 地方流行特征挖掘：时间趋势、地区分布、来源（食品类别、临床/环境）关联、耐药变化
- **构成**：
  - 纳入菌株清单：每株指向其分析结果版本与 `run_id`
  - 特征表：分型（物种、血清型、ST、cgMLST 型/簇）、耐药与毒力基因、质粒；时间（分离日期）、地区（到区县）、来源类别；**不含 D4 个人信息**
  - cgMLST 本地参考谱：现有 `build_cgmlst_reference.py` 与 `cgmlst_projection.py`（最近邻投影与暴发/相关/无关判定）即属于本库，迁入后由特征库版本管理
  - 汇总统计快照：按病原、年份、地区、来源的分布
- **版本与发布**：`curate` 任务生成候选版本 → 特征库发布门（ADR-07）→ 人工签名 → 写入 `baseline_releases`；已发布版本不可修改，新增菌株产生新版本
- **使用规则**：凡结论用到本地特征比对（如"本地首次出现"、"与 2025 年某暴发株同簇"），证据中记录所用 `baseline_version`
- **理由**：现有 `strain_metadata`（地区、分离日期、来源、暴发编号）、`strain_genotype_index`、`strain_amr_genes`、cgMLST 本地参考库已经具备特征库的数据基础（证据 §2.4、§9），缺的是版本化、发布门和去标识。

### ADR-20 标准外部工具链 —— 冻结（v1.3 新增）
- **决策**：分型与筛查类分析采用以下三个标准外部工具，均为同一作者的 agent-first CLI（统一 JSON 输出、自带版本号、文档化退出码）：

| 职责 | 工具 | 形态 | 在工作流中的位置 |
|---|---|---|---|
| 物种鉴定 | **gside** | Python CLI（git 安装，暂未上 PyPI），MIT，**开发中——路线图包含 GTDB-Tk 鉴定档**（v1.4 确认） | `species` 规则：`gside species --mode marker\|panel\|mash_refseq\|sourmash\|all` |
| MLST / cgMLST / wgMLST 分型 + 最小生成树 | **gmlst** | PyPI `gmlst>=0.1.4`（已在环境中） | `typing` 规则：`gmlst typing mlst/cgmlst`；cohort MST 用 `gmlst visual`，替代自写 MST 脚本 |
| 基因与基因簇鉴定（AMR/毒力/质粒/血清型靶点/自定义库） | **gspec** | PyPI `gspec>=0.5`，MIT | `screen` 规则：`gspec screen`（contigs 经 BLAST，reads 经 minimap2），替代 abricate 与自写基因扫描 |

- **职责分界原则**（v1.4.5 新增，用户裁定）：**只依赖基因组的分析（基因筛查、物种鉴定、分型及其判定）一律外部工具化（gspec / gside / gmlst）**；**需要与分析结果之外的数据结合的判定留在 bacmap**——cgMLST 对本地特征库的最近邻投影与暴发/相关判定（ADR-19）、多方法物种结果的共识合并（species_consensus）、结果与流调元数据的关联。bacmap 消费分析结果，再与其他数据结合。
- **genome_annotator 归属待定**（v1.4.5 标记）：按上述原则，pyrodigal 进程内注释也应外部工具化，但 gspec/gside/gmlst 目前均无注释能力。在 gspec 提供注释子命令之前，genome_annotator 暂留 bacmap，仅作为 L1 工作流步骤被调用；gspec 具备该能力后按本 ADR 修订流程外移。
  - **v1.10.14 更新**：不再等待 gspec。基因组注释由 **Bakta** 承担，功能分类由 **eggNOG-mapper** 承担；两者都是外部工具，bacmap 只负责编排、解析与合并（`core/annotation_parse.py`），符合 ADR-20“只依赖基因组的分析外部化”。
- **工具输出契约**：三者输出均含工具名与版本（gside JSON 顶层 `tool`/`version`；gspec 版本化 schema `gspec.report/1` 等；gmlst 为同族约定、以 V10 实测为准），入库时解析进 `AnalysisRun.tool_versions` 与结果 payload——ADR-18 的"运行时实测版本"以输出 JSON 内嵌版本为准，缺项时回退 CLI `--version` 探测。
- **替换关系**（对 hermes-bacmap 现有实现）：

| 现有模块 | 去向 |
|---|---|
| `analysis/species_identifier.py`、`taxonomic_validator.py`、`sourmash_identifier.py`、`ani_identifier.py`、`species_consensus.py`、五档 `bio_db_setup` | **由 gside 取代，且 v1.4.7 用户裁定立即生效**：不等第 5 步，上述模块与 `bio_validate_taxonomy`/`bio_species_compare`/`bio_db_setup`/`bio_db_status` 工具已从 bacmap 删除（注册表 29→24）；工作流 species/taxonomy/vpara_targets 规则输出 `pending_gside` 占位，第 5 步接入 `gside species` 后替换。direct blastn 编排类规则（abricate/amrfinder/vpara_virulence/kraken2_prefilter）保留至第 5 步统一换装 |
| `analysis/gene_scanner.py` 及其在 AMR/毒力/质粒筛查中的调用 | **由 gspec 取代**（contigs 与 reads 双通道，abricate 兼容 TSV + JSON） |
| ecoh / shigella / vpa 血清型模块（扫描**与判定**） | **整体迁入 gspec**（v1.4.5 裁定，v1.4.7 最终确认：不留过渡恢复——曾于 v1.4.6 作为迁移脚手架短暂恢复，用户明确推翻）。bacmap `core/typing` 与 `bacmap/typing` 垫片均已删除；工作流 ecoh/shigella/vpa 血清型规则输出 `pending_gspec` 占位（保留规则名与输出契约），第 5 步接入 gspec 血清型子命令后替换 |
| cgmlst cohort 自写 MST 脚本 | **由 `gmlst visual` 取代** |
| `engine/` 的 SequenceMatcher 抽象与 blast/kma 后端 | 筛查职责交给 gspec 后收缩；ReadMapper（bwa/bowtie2 SNP 比对）保留 |
| GTDB-Tk 标准档（101GB+140GB RAM） | **不由 bacmap 直接集成，由 gside 的 GTDB-Tk 档提供**（开发中）；该档就绪前，标准路径为 marker/panel/mash/sourmash（`all` 仲裁），与单工作站约束一致。gside 发布 GTDB-Tk 档后，`all` 仲裁自动纳入，bacmap 适配器按模式可用性探测，无需改架构 |

- **数据库版本管理**：三个工具自带的数据库（gside panel/mash sketch、gspec 的 card/vfdb/plasmidfinder 等、gmlst 的 scheme）在部署时登记进 `AnalysisRun.ref_databases`（名称、版本、目录校验值）；工具自管的下载目录通过 ADR-03 的 `BACMAP_HOME` 规划（如 `$BACMAP_HOME/refs/{gside,gspec,gmlst}/`），不再散落各仓库 `data/`。
- **依赖管理**：pixi 的 pypi-dependencies 增加 `gspec`、`gmlst`、`gside`（gside 在上 PyPI 前以 git+commit 锁定）；外部二进制 blast/minimap2/skani/mash/sourmash/kma/mummer 均已在现有 pixi 清单中。
- **标准工具质量门槛**（v1.4 新增；进入 L1 标准路径的外部工具必须满足）：
  1. **输出契约冻结**：版本化 schema（如 `gspec.report/1`）承诺向后兼容；破坏性变更必须升主版本并提前公告，bacmap 侧触发 V10 重跑
  2. **金标准回归**：对 bacmap 的 12 株 gold standard（含近缘阴性对照）100% 一致或有书面归因；工具仓库自带回归 harness 并在 CI 保持绿色
  3. **确定性**：同输入同输出字节级一致；任何随机性必须显式声明并支持固定种子
  4. **显式失败**：错误以非 0 退出码或类型化错误信封报告，不静默吞错、不降级输出
  5. **发布纪律**：语义化版本 + CHANGELOG；阈值、命中规则、数据库内容的变更必须留痕并可追溯到版本
  6. **版本与数据库自描述**：输出 JSON 内嵌工具版本与所用数据库版本（ADR-18 依赖此项）
- **对 gspec 的更高要求**（v1.4，按用户要求明确）：gspec 接管全部 L1 基因筛查，是标准链中风险面最大的替换（替代经过七个版本验证的 gene_scanner + abricate），因此额外要求：
  - parity harness（abricate 冻结基线）保留为**每版必跑**的发布门槛，不随 v0.5.0 的"parity 不再是发布门"而放松——bacmap 使用的发布版必须附 parity 绿色记录
  - 命中规则（identity/coverage 阈值、overlap 处理、多命中取舍）在 SPEC.md 中逐条文档化；任何规则调整须先在 bacmap gold standard 上验证影响
  - reads 通道（minimap2）与 contigs 通道（BLAST）对同一组装的检出差异须有基准报告，供 V10 归因使用
  - 内置数据库的每次更新发布独立版本号，旧版可复得（配合 ADR-18 的 `ref_databases` 校验值登记）
- **与 MCP 的关系**（v1.4 澄清）：bacmap 内部一律以 CLI/进程内方式调用生信工具，不经工具自带的 MCP 服务绕行——这是性能与调用链简单的考虑；gspec 等工具的 MCP 能力是面向**其他智能体客户端**（Strata 聊天页、Claude、Codex 等）的独立使用渠道，与 bacmap 的 CLI 集成并行不悖。两条通道最终落到同一工具与数据库，结果一致性由工具自身保证。bacmap 自己的 MCP server 继续暴露 `bio_*` 语义工具（内部再调这些 CLI）。
- **信任层**：三者均为 L1 确定性工具；`gside species` 恒以退出码 0 结束、单法错误写入 JSON——适配器必须检查各 method 条目的错误字段，而非只看退出码。
- **验证**：V10。

### ADR-21 交互智能体外置 —— 冻结（v1.5 新增）
- **背景**：Hermes、Pi、DeepSeek Harness（DSH）等通用智能体已具备成熟的对话界面（会话持久化、上下文压缩、多模型切换、技能、IM 网关或 Web 界面），且都能经 MCP 使用外部工具（Hermes `mcp_servers`；Pi ≥0.99 内置 MCP；DSH 官方 `@deepseek-ai/dsh-mcp-client`）。bacmap 自建的对话 UX（TUI 流式、思考块、会话历史，v1.4.13/31/32）与其重复且维护成本高（证据 §10.56）。
- **决策**：
  - **对话式交互外置**：用户的自然语言交互由外部 Harness 的原生界面承担，经 MCP（ADR-12）使用 bacmap；bacmap 内置的会话助手（`AgentSession`、TUI 对话面板、Web `/assistant`、CLI `ask`/`chat`）进入废弃期；移除条件（v1.5.2 调整）为三个 Harness 完成真实对话联调且计划闭环稳定；v1.5.3 已实测三端通过（Hermes/Pi/DSH 各完成创建计划→人工确认→读回任务），条件达成，按计划在 v1.6 移除；废弃期内只显示迁移提示、不再加功能
  - **任务内智能体保留**：analyze 解读、curate 建议、mine/write 开放路径智能体仍由 pydantic-ai 在任务层内运行（ADR-08/10/11 不变）——外部 Harness 无法进入沙箱、不受门约束、无法记录 `LlmProvenance`
  - **可信确认面留在 bacmap**：计划默认由 bacmap 自有界面（Web 审批页 / CLI / 本机对话框）确认；管理员可用服务端 `[plans.auto_confirm]` 预授权（v1.10.4 起可按任务类型显式放宽）。特征库发布签名、挖掘产物签字等任务门仍在 bacmap 自有界面完成；Harness 内的工具审批与 MCP elicitation 由客户端或模型应答，不构成确认事实
  - **结构化界面保留**：CLI（含 `--json`）与 Web 的任务/样本/报告/审批页保留，服务非终端用户（ADR-14）与无 LLM 场景（C3）
  - **数据红线由操作系统隔离兜底**：Harness 自带 Shell/文件工具，MCP Profile 只保护经 MCP 的数据。推荐部署：bacmap 以独立系统账户运行、`BACMAP_HOME` 仅该账户可读；Harness 以普通用户运行，仅经 Streamable HTTP（回环或 unix socket）+ Profile token 访问 bacmap（ADR-16）
  - **支持矩阵**：Hermes、Pi（≥0.99）、DSH（rc 阶段固定版本）为 v1.5 一等支持的 Harness，发布前均需真实联调（发现、只读、提交、状态、错误与退出）；Harness 的 Node/Python 运行时由用户自行安装，不进入 bacmap 运行时（与 ADR-13 对 GBrain/Bun 的处理一致，不违反 ADR-01）
  - **嵌入式 Runtime**（在 bacmap Web 内驱动外部 Harness）不在 v1.5 必交付范围；如需实现，优先 ACP（Agent Client Protocol，Hermes/DSH 原生支持），Pi RPC 为后备
- **已于 v1.10.58–v1.10.59 修订（有限放宽）**：Web 控制台新增可选的原生 AG-UI 对话（`[web.chat]`，默认 `off`），支持内置 `pydantic-ai` 后端与外部 ACP/Pi 适配器（DSH/OpenCode/Hermes/Pi），按用户严格隔离会话，与外部 Harness MCP 通道并存；计划确认（`PlanService`）与写门仍严格留在 bacmap 自有 Web/CLI 界面。
- **否决**：继续在 bacmap 内维护完整对话 TUI（与 Harness 能力重复）；把确认/审批交给 Harness（不可信）；把任务内智能体交给 Harness（无法受门约束）；为每个 Harness 写核心业务插件（违反 ToolSpec 单一事实来源）。
- **反转成本**：中——内置会话助手在移除前保持可用；移除后如需恢复，可由 pydantic-ai 重新挂接同一 MCP/应用服务契约。

---

### ADR-22 高级统计外部化 —— 冻结（v1.10.11 新增）
- **背景**：P4 论文级统计需要混合效应 logistic、IPTW、倾向评分匹配、生存分析（KM/log-rank/Cox）。这些方法的成熟实现是 R 生态（lme4/survival/MatchIt/WeightIt）与 Python statsmodels；把 statsmodels 引入主环境违反"运行时精简"原则，在 bacmap 内手写 GLMM/加权估计不现实且不可信。
- **决策**（与 ADR-20 生信外部化同构）：
  - **bacmap 只编排与归一**：高级统计以类型化 `AnalysisSpec`（方法/列名/参数，未知字段拒绝）进入计划；bacmap 从规格**确定性渲染 R 脚本**（同一规格恒得同一脚本），在固定镜像 `docker://bacmap-stats:r45`（R + lme4/survival/MatchIt/WeightIt/survey/jsonlite，`docker/stats/` 构建资产）的既有沙箱内执行；容器输出的 JSON 归一为 `bacmap.advstats_result/1`（估计/诊断/失败原因原样回传）。
  - **脚本非 agent 编写**：R 代码由 bacmap 渲染，agent 只提供类型化规格；因此**计划确认（人工）即授权，无挖掘门**；spec/脚本/输出全部留 SHA-256 并入 research ledger。
  - **数据零拷贝登记**（同 mine）：数据表经 DatasetRegistry 登记（D2）后只读挂载进沙箱。
  - **不进主环境**：主 bacmap 环境不依赖任何统计模型库；确定性统计（2×2/Fisher/logistic IRLS/MH/样本量/外部验证）仍内置（stdlib/numpy），不外部化。
- **否决**：statsmodels/lme4 进主依赖（破坏精简）；agent 在 mine 开放路径自由编写统计脚本（绕过类型化边界与可复现渲染）；手写 GLMM（不可信）。
- **反转成本**：低——渲染器与归一器独立于引擎；换实现（如 Python 容器）只需替换渲染目标与镜像。

### ADR-23 研究任务类型（research）—— 冻结（v1.10.11 新增）
- **背景**：Research Workbench 的操作此前散落在 CLI/Web/MCP 直连调用与"研究请求收件箱"（v1.10.9，人工在 Web 确认后才创建对象），没有统一经计划确认的执行入口；高级统计（ADR-22）也需要一个经确认的可执行载体。
- **决策**：
  - **新增第六任务类型 `research`**（analyze/curate/mine/write/record 之后）：参数为类型化 `ResearchParams`，两种分析——`session`（从既有 run 创建确定性 AMR 关联草案）与 `advstats`（ADR-22 高级统计）。
  - **统一写入口径**：research 任务只能经计划（`bacmap_create_plan` → 人在 bacmap CLI/Web 确认 → 引擎执行）提交；`[plans.auto_confirm]` 的 `task_types` 可显式加入 `research`（默认不开），MCP `bacmap_capabilities.plannable_task_types` 同步。
  - **advstats 数据表进入计划输入指纹**：确认时数据已变则冲突（与 fasta_dir/input_paths 同语义）。
  - **无挖掘门**：脚本由 bacmap 渲染（非开放路径）；research session 为确定性计算。任务级门（curate 发布、mine 签字、write 导出）不变。
  - **record 仍独立**：研究对象的创建（Study/Cohort/Plan/Claim）不经 research 任务——那是人对研究设计的操作，由 Web 收件箱/CLI 完成（v1.10.9 边界不变）。
- **否决**：让 research 任务绕过计划直接执行（破坏写操作唯一入口）；把 Study/Cohort 对象创建塞进 research 任务（混淆"分析执行"与"研究设计"）。
- **反转成本**：低——类型与工作流独立注册；移除即从 PlannableTask 联合中摘除。

---

## 4. 接口契约（冻结）

以下为签名与字段定义，实现时允许增加可选字段，不允许删改已有字段。

### 4.1 工具

```python
class TrustLayer(StrEnum):
    L1 = "L1"   # 固定管线：只调用，不改写
    L2 = "L2"   # 受控探索：沙箱 + 人审
    L3 = "L3"   # 自由对话：受门约束

class Effect(StrEnum):
    READ = "read"        # 只读查询
    COMPUTE = "compute"  # 计算但不写持久状态
    WRITE = "write"      # 写 GOM / 数据库，只能经由任务

class ToolSpec(BaseModel):
    name: str                     # 全局唯一，如 "bio_gene_scan"
    version: str
    description: str
    input_model: type[BaseModel]  # JSON Schema 由此生成
    trust_layer: TrustLayer
    effect: Effect
    long_running: bool = False    # True 时经 MCP 返回作业句柄
    output_data_class: DataClass  # D0–D4（v1.2，ADR-16）
    handler: Callable[[BaseModel, ToolContext], ToolResult]

class DataClass(IntEnum):
    D0 = 0  # 公开知识
    D1 = 1  # 去标识聚合统计
    D2 = 2  # 单株分型结果
    D3 = 3  # 序列与比对数据
    D4 = 4  # 个人与流调可识别信息

class ToolResult(BaseModel):
    ok: bool
    data: dict[str, Any] = {}
    error: str | None = None
    evidence: list[EvidenceRef] = []   # 指向 GOM object_id@version / file sha256
```

### 4.2 门

```python
class GateVerdict(StrEnum):
    PASS = "pass"
    NEEDS_HUMAN_REVIEW = "needs_human_review"
    REJECT = "reject"

class GateResult(BaseModel):
    gate: str                     # "analysis_claims" | "baseline_release" | "mining" | "citation"
    verdict: GateVerdict
    details: dict[str, Any]
    evaluated_at: datetime

class Gate(Protocol):
    name: str
    def evaluate(self, subject: GateSubject) -> GateResult: ...
```

每次门评估都写入一条 GOM `events` 记录（`event_type = "gate.<name>"`）。

### 4.3 任务

```python
class TaskType(StrEnum):
    ANALYZE = "analyze"
    CURATE = "curate"     # 本地流行特征库构建（v1.2，原 build_db）
    MINE = "mine"
    WRITE = "write"
    RECORD = "record"   # v1.7：元数据/化验/知识库记录（写操作仍只经任务层）
    # 已于 v1.10.11 / v1.10.39 修订：另增 RESEARCH = "research"（ADR-23）与 REANALYZE = "reanalyze"（共七类）

class TaskState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

class TaskEngine(Protocol):
    def submit(self, task_type: TaskType, params: BaseModel, submitted_by: str) -> TaskId: ...
    def status(self, task_id: TaskId) -> TaskStatus: ...
    def cancel(self, task_id: TaskId) -> None: ...
    def approve(self, task_id: TaskId, approval: Approval) -> None: ...
```

`tasks` 表最少字段：`task_id, task_type, state, params_json, submitted_by, created_at, updated_at, workspace_path, result_object_ids`。

### 4.4 角色清单

```yaml
# roles/miner.role.yaml
name: miner                       # 与 skills/miner/SKILL.md 对应
task_types: [mine]
min_model_tier: T2
allowed_locations: [local, lan]   # 可路由的端点位置（v1.2）
max_data_class: D3                # 本角色上下文可出现的最高数据级别（v1.2）
trust_layer: L2
tools:                            # 白名单，按 ToolSpec.name
  - bio_search_samples
  - bio_query_metadata
  - bio_cgmlst
  - sandbox_run                   # 沙箱执行
fs_scope:
  read: ["${GOM_EXPORT}"]
  write: ["${TASK_WORKSPACE}"]
network: false
```

对应的 `SKILL.md` 只包含说明书，frontmatter 符合 agentskills.io：`name`、`description` 必填，版本放在 `metadata.version`。

### 4.5 模型配置

```toml
[llm.endpoints.strata]
kind = "openai_compatible"
location = "local"
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3.8-flash-next-iq3_xxs"   # 共用机器时换 iq2_xs
tier = "T2"
max_concurrency = 1                     # Strata 单槽位（ADR-17）
supports_tools_with_schema = false      # 不能在同一请求中混用 tools 与 response_format
constrained_decoding = false
request_timeout_s = 300
admin_url = "http://127.0.0.1:8080"     # /load、/unload

[llm.endpoints.glm_api]
kind = "openai_compatible"
location = "cloud"
base_url = "https://open.bigmodel.cn/api/paas/v4"
model = "glm-5.x"
api_key_env = "GLM_API_KEY"             # 密钥只从环境变量读取
tier = "T2"
max_concurrency = 4
enabled = false

[llm.routing]                           # 角色/用途 → 端点
intent_classifier = "strata"
interpretation = "strata"
open_path = "strata"
writer = "strata"                       # 可改为 glm_api：仅能接收 D0–D1（或管理员允许的 D2）

[llm.data_policy]
cloud_max_data_class = "D1"             # 管理员最多可放宽到 D2；D3/D4 不可配置

[llm.resources]
co_located = true                       # 模型与管线同机时启用仲裁（ADR-17）
min_free_ram_gb_for_heavy_steps = 24
```

### 4.6 运行记录（v1.2，ADR-18）

```python
class RefDatabase(BaseModel):
    name: str                 # "card", "vfdb", "cgmlst:senterica_2", ...
    version: str
    checksum: str             # 数据库文件/目录的 SHA256

class AnalysisRun(BaseModel):
    run_id: str
    task_id: str
    strain_ids: list[str]
    workflow: str                         # "bacmap"、"snp"、"cgmlst" 等
    workflow_commit: str                  # 工作流目录 Git commit
    workflow_dirty: bool
    started_at: datetime                  # 分析开始
    finished_at: datetime | None          # 分析结束
    ingested_at: datetime | None          # 入库
    resolved_config: dict[str, Any]       # 合并全部覆盖项后的完整参数
    config_sha256: str
    ref_databases: list[RefDatabase]
    tool_versions: dict[str, str]         # 运行时实测（tool --version）
    env_lock_sha256: str                  # pixi.lock 哈希
    input_files: dict[str, str]           # 路径 → SHA256
    seeds: dict[str, int]                 # 步骤 → 随机种子
    nondeterministic_steps: list[str]
    host: dict[str, Any]                  # 主机名、CPU、线程数
    baseline_version: str | None          # 用到本地流行特征库比对时填写
    manifest_sha256: str                  # run_manifest.json 的哈希
```

LLM 解读另记 `LlmProvenance`：`endpoint`、`location`、`model`、`prompt_version`（角色清单与说明书的 Git 版本）、`sampling`、`data_class_max`。

### 4.7 辅助类型（最小定义，v1.4.3 补充——§4.1–4.3 中引用但原先未定义）

```python
TaskId = NewType("TaskId", str)

class EvidenceRef(BaseModel):
    kind: Literal["gom_object", "file"]
    object_id: str | None        # kind=gom_object：GOM 对象 ID
    version: int | None          # kind=gom_object：对象版本
    path: str | None             # kind=file：文件路径
    sha256: str | None           # kind=file：内容哈希

class ToolContext(BaseModel):
    task_id: TaskId
    role: str                    # 调用方角色（role.yaml 的 name）
    run_id: str | None           # L1 工具执行时所属的运行记录
    workspace: Path              # 任务工作区

class GateSubject(BaseModel):
    gate: str                    # 与 GateResult.gate 同域
    payload: dict[str, Any]      # 各门自定义，如 interpretation_text /
                                 # candidate_release / mining_artifact / draft

class TaskStatus(BaseModel):     # TaskEngine.status 的返回类型
    task_id: TaskId
    state: TaskState
    current_step: str | None
    message: str | None

class Approval(BaseModel):
    approver: str                # 签名人（本地账号）
    decision: Literal["approve", "reject"]
    signature: str               # 签名凭据形式，实现期细化（至少含时间戳与对象哈希）
    comment: str | None
    at: datetime
```

---

## 5. 关键流程

**确定性分析（analyze）**：提交 → 校验样本 → 生成运行记录草稿（参数、种子、数据库与工具实测版本、输入校验值）→ `WorkflowRunner` 运行 Snakemake → 补全结束时间并封存运行记录 → 入库 GOM（结果指向 `run_id`）→ deterministic verifier →（可选）与当前本地流行特征库比对（记录 `baseline_version`）→（可选）LLM 生成解读 → 分析结论门 → 报告生成 → 结束。中途崩溃时，由 DBOS 从最后完成的步骤恢复，Snakemake 依靠 `.snakemake/` 续跑。

**本地流行特征库构建（curate）**：提交（指定纳入范围，如某病原、某时间段）→ 从 GOM 选取候选菌株 → 逐株检查纳入条件（确定性校验已通过、QC 合格、元数据完整、去重）→ 剥离 D4 个人信息，生成特征表、cgMLST 本地参考谱与汇总统计 →（可选，T2）LLM 给出元数据清洗建议与特征摘要 → 特征库发布门 → `AWAITING_APPROVAL` → 人工签名 → 写入 `baseline_releases` 新版本。

**开放挖掘（mine）/ 撰写（write）**：提交 → 按角色清单启动 pydantic-ai 智能体（权限受白名单限制）→ 脚本在 Apptainer 沙箱中运行 → 产物写入任务工作区 → 挖掘结论门 / 引用门 → 用户签字 → 可进入报告。

---

## 6. 包结构

```
bacmap/
├── pixi.toml                    # 唯一环境定义（Python + 生信工具）
├── pyproject.toml               # 包名 bacmap；import-linter 规则
├── src/bacmap/
│   ├── config.py                # BACMAP_HOME + config.toml（ADR-03）
│   ├── core/                    # 领域层：engine / analysis / pathogen_registry（typing 已外移 gspec，v1.4.5）
│   │   └── verify/              # deterministic_verifier、nli_reflector
│   ├── store/                   # GOM、strain_index、metadata、lab_results、migrations/、knowledge/
│   │   ├── runs/                # 运行记录 analysis_runs（ADR-18）
│   │   └── baseline/            # 本地流行特征库 baseline_releases（ADR-19）
│   ├── tools/                   # ToolSpec 注册表；工具集合随版本演进（迁移起点为现有 29 个，ADR-20 替换后有增减）（ADR-04）
│   ├── workflow/                # WorkflowRunner + Snakemake 9 工作流文件
│   ├── tasks/                   # TaskEngine、任务类型、门、审批（ADR-06/07）
│   │   └── engine/              # 唯一导入 DBOS 的位置
│   ├── agent/                   # 智能体层
│   │   ├── llm/                 # 唯一导入 pydantic-ai 的位置（ADR-08）
│   │   ├── principles.md        # 全局原则（相当于 Hermes 的 SOUL.md）
│   │   ├── roles/               # *.role.yaml
│   │   ├── skills/              # agentskills.io 规范的 SKILL.md
│   │   ├── intent.py            # 意图 → 任务类型
│   │   └── sandbox/             # Apptainer / Podman 后端（ADR-11）
│   ├── interfaces/
│   │   ├── web/                 # FastAPI + Jinja2 + htmx（已于 v1.10.13 修订：主控制台迁至 Vue 3 SPA 静态产物 + /api/v1）
│   │   ├── cli/
│   │   └── mcp/                 # MCPServer（ADR-12）
├── sandbox/                     # SIF 镜像定义文件
└── tests/
```

---

## 7. 冻结边界一览

| 冻结（修改需走修订流程） | 可替换（接口不变即可更换实现） |
|---|---|
| Python 3.12 + pixi | Web 前端技术细节 |
| 包结构与依赖方向 | 持久化执行库（DBOS → 手写） |
| `ToolSpec` / `ToolResult` / `Gate` / `TaskEngine` 接口 | LLM 库（pydantic-ai → 其他） |
| 封闭任务类型集合 | 沙箱技术（Apptainer → Podman 等） |
| 四道门与"写操作只经由任务" | 知识库实现（FTS5 → sqlite-vec / GBrain） |
| 模型档位与部署位置规则 | 具体模型、推理服务与 API 厂商（当前默认 Strata） |
| GOM 表结构与证据链 `(strain_id, run_id)` | Hermes 适配器与其他外部客户端 |
| 运行记录字段（`AnalysisRun`） | 运行比较工具的展示方式 |
| 本地流行特征库的构成、版本与发布规则 | 特征统计的具体指标 |
| 角色三类文件的分工（权限只由角色清单决定） | 说明书与全局原则的具体内容 |
| MCP 规范版本与暴露范围（只对外） | |
| 本地模型资源仲裁与串行队列 | |
| 数据分级 D0–D4 与安全红线 | |
| 标准工具链 gside / gmlst / gspec 的职责划分（ADR-20） | 工具自身版本（跟随上游发布） |
| MCP Profile 数据级别裁剪与服务端认定的提交者身份（ADR-12，v1.5） | 各 Profile 的部署方式（stdio 参数 / HTTP 端口与 token） |
| 交互智能体外置与可信确认面留在 bacmap（ADR-21，v1.5） | 受支持 Harness 的具体版本与清单 |

---

## 8. 动工前验证项（每项 1–3 天）

这些是冻结设计中依赖、但尚未在本机实测的假设。任一项不通过，按"不通过时"一栏修订对应 ADR，**不允许绕过**。

| # | 验证内容 | 通过标准 | 不通过时 |
|---|---|---|---|
| V1 | Snakemake 9.x 在 pixi 环境中运行现有工作流（v1.4.7 范围修订） | 12 株 gold standard 端到端重跑；比对范围 = QC/组装/MLST/SISTR/AMR/pathotype/vpa_virulence/注释/报告；物种（→gside）与血清型（→gspec）字段两侧一致剔除计为 SKIP；其余字段与 7.32 逐字段一致 | 定位不兼容规则后修正；不回退 7.x |
| V2 | DBOS（SQLite 系统库）运行 `analyze` 任务 | 运行中 kill 进程，重启后从断点继续；审批等待超过 24 小时仍可恢复 | 改用 `transitions` + SQLite（ADR-06 兜底） |
| V3 | Strata + Qwen3.8-Flash-Next 能力实测（IQ3_XXS 与 IQ2_XS 各测一遍） | 意图拆解准确率 ≥95%（自建 100 条中文测试集，含跨任务语句）；注册表内全部工具（迁移起点 29 个）的单步调用参数正确率 ≥95%；完成 3 个挖掘样例任务；确认模型与量化版本的许可证可用于本项目 | IQ2_XS 不达标则同机部署只用 IQ3_XXS + 仲裁；整体不达标则调整角色的 `min_model_tier` |
| V4 | `mcp` 2.x MCPServer 接入 Hermes 与至少一个其他客户端（如 Claude/Codex/Strata 聊天页） | 两个客户端经 MCP 调用工具、读取说明书，长任务句柄可轮询；写操作只能经提交任务 | 修订 ADR-12 的传输方式 |
| V5 | Apptainer 在目标信创系统上运行 | 麒麟 V10（x86 与 ARM 各一台）`--containall --network none` 正常执行 Python/R 脚本 | 改用 rootless Podman |
| V6 | pydantic-ai 对接 Strata | 结构化输出（提示+校验）重试后失败率 <1%；Tool Output 模式下多步工具调用可完成；Strata 环境已安装 `jsonschema` | 评估更换 LLM 库或自写薄层（ADR-08 接口不变） |
| V7 | 模型与管线同机运行（v1.1 新增） | 64 GB 机器上 Strata 加载时运行 shovill 组装：启用仲裁后组装成功、结果与模型未加载时一致；记录 unload/load 往返耗时 | 同机部署改为 IQ2_XS，或要求模型独立主机 |
| V8 | 可复现性（v1.2 新增） | 同一样本、相同运行配置（参数、数据库、工具、种子均相同）连续运行 3 次，结果逐字段一致；仅改一个参数后，运行比较工具能把差异归因到该参数 | 定位随机来源并固定种子；无法固定的步骤登记为 `nondeterministic_steps` |
| V9 | LLM API 与数据分级（v1.2 新增） | 配置一个 `cloud` 端点：D0–D1 请求正常；含 D2 以上内容的请求被拦截并记录事件；路由到该端点且 `max_data_class` 超限的角色拒绝启动 | 修正分级检查实现，未通过前禁用 `cloud` 端点 |
| V10 | 标准工具链接入（v1.3 新增，v1.4 扩充） | gside（marker 与 panel 模式）、gmlst（typing + visual MST）、gspec（screen contigs 与 reads）在 pixi 环境可用；三者的 JSON/TSV 输出能完整解析入库（含内嵌版本号），`ref_databases` 能登记各自数据库版本与校验值；用 hermes-bacmap 的 12 株 gold standard 复核：gside 判定、gspec 基因检出与原 species_identifier/gene_scanner 结果一致或有明确归因；gspec 质量门槛核查：所用发布版附 parity 绿色记录、同输入重复运行字节级一致、reads 与 contigs 通道差异有基准报告 | 定位差异：阈值或规则版本不同则对齐参数；工具缺陷则回退对应原实现并在 ADR-20 记录 |
| V11 | 门的强制力（v1.4.1 新增；v1.4.2 改为分阶段，与迁移步骤对齐） | **第 6 步（门框架落地）**：①构造的矛盾解读文本（固定样例，不必来自 LLM）在展示/导出/入库三处均被分析结论门拦截并标记 `NEEDS_HUMAN_REVIEW`；②CLI 与内部 API 直写 GOM/已发布数据库被拒绝。**第 7 步**：③不达金标准阈值的特征库候选版本被发布门拒绝且旧版本不变。**第 8 步**：④MCP write 类直写被拒绝。**第 10 步**：⑤未签字挖掘产物无法进入报告；⑥含知识库中不存在引用的成稿被引用门拒绝导出。**第 9 步后**：用 LLM 真实生成的解读回归① | 任一子项未拦截属架构级缺陷，冻结 C5 失效——修复后方可进入下一步骤 |

---

## 9. 从 hermes-bacmap 迁移的顺序

1. **骨架**：建立第 6 节的包结构、`config.py`、import-linter 规则
2. **领域与存储**：平移 `engine`、`analysis`、`typing`、`services`，修正路径推导；跑通原有单元测试
3. **工具注册表**：`ToolSpec` + 适配器包装现有 29 个 handler；从注册表生成 Hermes 插件，修正 entry-point
4. **工作流与运行记录**：完成 V1，升级 Snakemake 9，接入 `WorkflowRunner`；实现运行记录（工具版本实测、参数快照、iqtree 等固定种子），完成 V8
5. **标准工具链**：接入 gside / gmlst / gspec（ADR-20），完成 V10；替换物种鉴定、基因筛查与 cohort MST 规则；血清型判定整体切至 gspec（依赖 gspec 仓库完成三个血清型模块的移植与验证，`core/typing` 已删除、适配器在本步实现）
6. **任务与门**：完成 V2 与 V11 子项①②，实现 `analyze` 任务、门框架与分析结论门（此时达到 C3：无 LLM 可完成全流程）
7. **本地流行特征库**：迁入 cgMLST 本地参考库与菌株元数据，实现 `curate` 任务、去标识与特征库发布门（V11 子项③）
8. **接口**：MCP server（V4、V11 子项④）、Web 任务页
9. **智能体**：完成 V3、V6、V7、V9，接入 Strata 与 LLM API、请求队列、资源仲裁与数据分级，实现意图分类与解读；用真实 LLM 解读回归 V11 子项①
10. **开放路径**：完成 V5，实现 `mine`、`write` 与对应的门（V11 子项⑤⑥）

（v1.4.8 修订：插件通道已取消——迁移全程以 `bacmap mcp --read-only` 作为持续可用的外部通道。）

---

## 10. 修订记录

| 版本 | 日期 | 变更 | 依据 |
|---|---|---|---|
| v1 | 2026-10-09 | 初版冻结 | 两轮辩论 + 调研证据 |
| v1.1 | 2026-10-09 | 新增第 0 节项目定位；ADR-05 锁定 Snakemake 9.27.*；ADR-08 按 Strata 能力修订调用规则；ADR-09 本地默认模型改为 Strata + Qwen3.8-Flash-Next，放弃 Qwen3-14B；ADR-10 拆解结果需用户确认、子代理串行；ADR-12 明确 MCP 只用于对外；ADR-15 重写 Hermes 定位；新增 ADR-17 资源仲裁；V3/V4/V6 修订，新增 V7 | 用户决策 + Strata 源码与本机实测（证据 §8） |
| v1.2 | 2026-10-09 | 第 0 节补充多角色、智能体实现、生信分析路径与特征库定义；C2、C4 修订；ADR-04 新增 `output_data_class`；ADR-06 任务类型 `build_db` 更名为 `curate`；ADR-07 建库发布门改为特征库发布门；ADR-08 明确支持本地模型与 LLM API 两类端点；ADR-09 档位与部署位置分离，取消 T3；ADR-10 明确非多智能体对话及角色三类文件分工；ADR-11 明确 L1/L2 关系与晋升路径；ADR-13 区分参考数据库与本地特征库版本；ADR-16 新增数据分级 D0–D4；新增 ADR-18 运行记录、ADR-19 本地流行特征库；新增接口 4.6；新增 V8、V9 | 用户补充 + hermes-bacmap 运行记录现状核查（证据 §9） |
| v1.3 | 2026-10-09 | 新增 ADR-20 标准外部工具链（gside 物种鉴定 / gmlst 分型与 MST / gspec 基因与基因簇鉴定）及替换关系表；鉴定档位改为 gside 数据分层，GTDB-Tk 退出标准路径；工具数据库纳入 `ref_databases` 登记与 `BACMAP_HOME` 规划；新增 V10；迁移顺序插入"标准工具链"步骤 | 用户申明 + 三工具源码/仓库核实（证据 §10） |
| v1.4 | 2026-10-09 | ADR-20：gside 标注开发中、路线图含 GTDB-Tk 档（GTDB-Tk 改为由 gside 提供，不由 bacmap 直接集成）；新增标准工具质量门槛与对 gspec 的更高要求（parity 每版必跑、规则文档化、双通道差异基准、数据库版本可复得）；澄清工具自带 MCP 与 bacmap CLI 集成并行不悖；V10 扩充质量核查 | 用户对 v1.3 五点决策的逐项裁定 |
| v1.4.1 | 2026-10-09 | 全文审核勘误：修复 ADR-13 GBrain 理由自相矛盾（改为"独立进程经 MCP 接入，不进 bacmap 运行时"）；4.2 门枚举 `db_release` 更名 `baseline_release`（v1.2 改名残留）；ADR-17 配置名统一为 `llm.resources.co_located`；ADR-10 v1.1 注记标注 `build_db` 为 `curate` 旧名；§6 与 V3 的"29 个工具"改为"注册表全部工具（迁移起点 29 个）"；ADR-02 新增 MCP 客户端模块归属规则；ADR-09 声明档位单调性；ADR-15 澄清两条通道门机制不同；ADR-07 特征库发布门检查项改为 deterministic verifier；C3 依据改为 ADR-02/06/09；新增 V11 门的强制力验证并挂到迁移第 6 步 | 全文复审 |
| v1.4.2 | 2026-10-09 | 第二轮全文复审勘误：修复 ADR-06 "两张表"与 ADR-13 "四张表"矛盾（统一为四张）；§5 curate 流程"分析结论门已通过"同步改为确定性校验（v1.4.1 遗漏）；**V11 时序矛盾**——原文要求第 6 步测试 LLM 解读与 MCP 拦截，但智能体第 9 步、MCP 第 8 步才存在，改为分阶段子项①–⑥并对齐迁移步骤；ADR-20 中 gmlst 版本内嵌声明降级为"以 V10 实测为准"；V1 与 V10 金标准株数统一为 12 株；V8 "同一运行记录"改为"相同运行配置"；ADR 顺序修正（ADR-16 原误排在 ADR-20 之后，移回 ADR-15 与 ADR-17 之间） | 第二轮全文复审 |
| v1.4.3 | 2026-10-09 | 第三轮全文复审：**修复 C2 与 ADR-16 的政策级矛盾**——C2 原写"菌株级明细（D2）不出本地网络"为绝对约束，与 ADR-16 "D2 管理员可放行"冲突，C2 改为"D3/D4 永不、D2 默认不发可放行"（**此政策选择待用户批准**，见 ADR-16）；§0 定位表与 ADR-10 "同一模型/本地模型"的过时表述更新（支持 API 端点后角色可异构）；§2 补"两类报告"注（analyze 模板报告=确定性路径，write 定制撰写=开放路径）；新增 §4.7 辅助类型最小定义（TaskId、EvidenceRef、ToolContext、GateSubject、TaskStatus、Approval——原先被 §4.1–4.3 引用但未定义，且 TaskStatus/TaskState 命名不一致） | 第三轮全文复审 |
| v1.4.4 | 2026-10-09 | D2 数据政策获用户批准：D3/D4 永不出本地网络；D2 默认不发公网端点、管理员可放行至 D2 为止（C2 与 ADR-16 一致生效）；后续调整按本文变更规则走 ADR 修订 | 用户批准 |
| v1.4.5 | 2026-10-09 | ADR-20 修订（用户裁定）：**血清型判定层也归 gspec**，推翻 v1.3"判定逻辑保留"条款；新增职责分界原则——只依赖基因组的分析一律外部工具化，需与分析结果之外数据结合的判定留在 bacmap（cgMLST 本地投影、共识合并保留）；genome_annotator 归属标记待定（gspec 具备注释能力前暂留）；bacmap `core/typing` 已删除（8 个模块 + 4 个测试文件），测试基线 839 passed / 2 skipped，ruff 与 import-linter 契约保持全绿 | 用户裁定 + 实施验证 |
| v1.4.7 | 2026-10-09 | **两条用户裁定即时生效**：①血清型三模块彻底放弃（推翻 v1.4.6 迁移脚手架式的临时恢复），gspec 承接，规则改 `pending_gspec` 占位；②**物种鉴定分析能力全部外移 gside**——species_identifier/taxonomic_validator/sourmash_identifier/ani_identifier/species_consensus 五模块与 4 个物种类工具（validate_taxonomy/species_compare/db_setup/db_status）立即删除（注册表 24 工具），species/taxonomy/vpara_targets 规则改 `pending_gside` 占位；测试基线 1004 passed / 1 skipped，ruff 与契约全绿；V1 比对范围相应修订（物种/血清型字段 SKIP）；deploy() 修复（重部署保留 .snakemake 续跑状态） | 用户两条裁定 + 实施验证 |
| v1.4.8 | 2026-10-10 | **用户裁定：取消插件通道，仅保留 MCP**——`bacmap.adapters` 包、`hermes_agent.plugins` entry-point、importlinter forbidden 层中的 adapters 条目删除；Hermes 侧 `~/.hermes/plugins/hermes_bacmap` 目录与 plugins.enabled 条目移除（该插件自 09-18 起已因语法错误加载失败）；ADR-15 接入方式修订为 MCP 唯一通道，插件钩子防线条款废止。前置事实：V4 已实测 MCP 通路（✓ Connected 2038ms / 22 工具全量发现，含写操作唯一入口 bacmap_submit_task） | 用户裁定 + 实施验证 |
| v1.4.9 | 2026-10-15 | **ADR-20 实现落地：vpara_virulence 完成 gspec 换装**——删除内联 blastn 筛查，改用 gspec 自定义库 `vpara_virulence`（tdh/trh/tlh）；库由部署期 `workflow/scripts/build_gspec_db.py` 构建于 `$BACMAP_HOME/refs/gspec/` 并登记 `refs/manifest.json`（ADR-18 `ref_databases` 可追溯）；规则输出归一化为既有 `virulence.json` 契约并新增 tool/database/hits 溯源字段。至此 ADR-20 替换表中的 direct blastn 编排类规则仅余 amrfinderplus（NCBI 专用工具）与 kraken2_prefilter（reads 级预筛），二者不在 gspec 三库职责范围内，维持现状。测试基线 1101 passed / 1 skipped | 实施验证（含真实 gspec 建库 + Snakemake 规则端到端冒烟） |
| v1.4.10 | 2026-10-15 | **清理 gside 已覆盖的专项占位规则**：删除 `species_ani`/`species_sourmash`（alternate 物种鉴定档——gside `all` 模式内部已完成多法仲裁并自动纳入 GTDB-Tk 档）、`taxonomy.smk`（`taxonomy_validation`，属 gside GTDB-Tk 能力）、`vpara_targets`（vpara 物种靶点判定，属 gside species）；Snakefile 移除 `_ALT_*`/`_STANDARD_ACTIVE` 档位门控（`.smk` 11→10）。物种与分类学鉴定收敛为单一入口 `species_identify`（`gside species`，档位由 `species_mode` 选择）。测试基线 1101 passed / 1 skipped | 用户裁定 + 实施验证 |
| v1.4.11 | 2026-10-17 | **GOM 分析入库层落地（ingest 契约修复）**：此前生产 analyze 只向 GOM 写 SAMPLE 对象（payload `{summary,run_id}`），而六处消费点（`snp_tree`/`cgmlst_traceback`/`search_samples`/`review_flags`/`nli_reflector`/`strain_index.rebuild_from_gom`）按 ANALYSIS 过滤、且读 `BACMAP_DB_PATH`（`data/bacmap.sqlite`），与写入的 `gom.sqlite` 分属两库——导致"人审回流、队列树、cgMLST 溯源、菌株检索"在生产中**静默空转**（本机实测两库均未生成，故长期未暴露）。本次统一三处：①**库路径**——GOM 对象/事件一律落 `BACMAP_GOM_DB`（`$BACMAP_HOME/gom.sqlite`），GOM 读工具（含 `nli_reflector`、报告自检）同步改用之；`BACMAP_DB_PATH` 仅承载菌株元数据/化验/特征索引表；②**对象类型**——analyze 落 ANALYSIS 对象：单样本 `sample_analysis`（扁平分型视图 `species_verdict/serotype/mlst/amr/dec/plasmid` + 完整 `summary` + `run_id`）、逐样本 `cgmlst_profile`、队列 `cohort:<group>-snp` / `cohort:<group>-cgmlst`，并同步填充 `strain_genotype_index`；③**证据链**——`AnalysisRun.workflow_commit`/`workflow_dirty` 由工作流目录 Git 采集（ADR-18 原为常量空值），ANALYSIS 校验放宽为 `pipeline_version` + （`database_versions` **或** `tool_versions`），与 C4"参考数据库与工具的实测版本"一致。测试基线 1199 passed / 1 skipped，ruff/mypy/contracts 全绿 | 用户裁定（完整档）+ 实施验证（含端到端 analyze→入库→工具读回） |
| v1.4.12 | 2026-10-17 | **外部数据访问能力（A+B+D，ADR-11 补完）**：此前助手无法使用用户给定的数据路径——没有接受路径的工具、`fs_scope` 只声明不强制、沙箱只挂任务工作区（且 `context.json` 宣称的 results/GOM 路径未真正挂载）。本次补完：①**数据登记（A）**——`store/datasets.py` 在 GOM 库新增 `datasets` 表，**零拷贝**登记用户路径（逐文件 SHA256 + 清单哈希去重、来源描述符 dev/inode/mtime、数据级别），`mine` 任务新增 `input_paths` 参数在沙箱前登记并把数据**只读 bind-mount** 到 `/input/<dataset_id>`（ADR-11"数据只读挂载"，不复制、不落副本）；②**只读工具（B）**——新增 `bio_inspect_dataset`（read/L1，注册表 25 项：8 read/14 compute/3 write）列出/查看已登记数据集与挂载点；③**沙箱访问面与边界（D）**——`SandboxSpec` 新增 `allowed_readonly_roots` 白名单，只读挂载越权即拒绝（fs_scope 代码化）；`context.json` 与实际后端一致（容器用 `/data/*`、`/input/<id>` guest 路径，直通用宿主路径），并修正 results/GOM 未挂载的缺陷。哈希用 SHA256（与 file_artifacts/ADR-18 一致）；按需物化（副本）留作可选、默认关。测试基线 1216 passed / 1 skipped，ruff/mypy/contracts 全绿 | 用户裁定（A+B+D）+ 实施验证 |
| v1.4.13 | 2026-10-17 | **受限通用 shell（方案 C 收窄形态）+ Web/TUI 十轮巡检**：①**`sandbox_shell`**（会话内部工具，不入注册表/MCP）在同一沙箱内执行**一条** shell 命令——只读/分析白名单（ls/cat/grep/zcat/samtools/seqkit/python 等）直通，其余命令拒绝并引导改用需签字的 `mine` 任务，禁用清单（podman/docker/nsenter/mount/curl/…）硬拒；**仅在真实容器后端运行**（直通模式默认拒绝，`BACMAP_SANDBOX_ALLOW_SHELL_PASSTHROUGH=1` 仅开发）；每次调用写审计 `$BACMAP_HOME/audits/sandbox_shell.jsonl`。②**Web 巡检**：新增安全响应头中间件（严格 CSP + nosniff + frame-deny + referrer-policy + COOP，鉴权 401 亦覆盖）；内联轮询脚本外置为 `/static/js/task_poll.js`、内联 style 改工具类以配合严格 CSP；HTML 报告改为**附件下载**（消除同源内联渲染 XSS 面）；助手会话 **LRU 上限 32** 防无界增长；助手输入限长（空→400、超长→413）。③**TUI 巡检**：修复**连按 Ctrl+Y 重复提交同一计划**（确认即清 pending）、`_start_chat` 误用线程 worker、线程 worker 内直接调 `refresh_tasks`（改 `call_from_thread`）、leader 模式残键落回输入框、新会话未取消在途请求；提示词限长。测试基线 1235 passed / 1 skipped，ruff/mypy/contracts/docs-build 全绿 | 用户裁定（落地 C + web/tui 十轮巡检）+ 实施验证 |
| v1.4.14 | 2026-10-18 | **逐模块巡检（config/utils/analysis/engine/agent/tasks/cli/mcp）与行为收紧**：①**config**——`DATA_DIR` 解析改为 env > `config.toml[paths].data_dir`（展开 `~` 并 resolve）> `$BACMAP_HOME/data`（此前 toml 会静默覆盖 env 且未规范化）；`CHECKM2_DB` 环境变量名与文档对齐（原代码误读 `CHECKM2DB`，保留旧名兼容）。②**tasks/gates**——四道门对畸形输入改为 **fail-closed（REJECT）**，不再在门内抛异常（保 C5 强制力）；`DbosTaskEngine.cancel()` 仅允许非终态任务（原实现会把已完成/已失败任务改写成 CANCELLED）；**`analyze` 提交必须含样本**（原会落成静默 FAILED 任务），Web/MCP/CLI 三端同步返回清晰错误。③**CLI**——不可信样本值统一经 `rich.markup.escape`（防 Rich 标记改版式）；`bacmap --help` 显式区分"界面/模式（mcp/web/tui/console）"与"命令（overview/task/sample/search/ask/chat）"，命令**保持顶层**、不新增 `cli` 子命令（`bacmap` 本身即 CLI，零 BC 破坏）。④**engine**——`get_backend` 大小写归一化（`BLASTP` 原会退化为 `blastn`）。⑤**agent**——`RoleDef` 枚举字段校验（坏清单加载即报错）+ 全部角色工具白名单一致性测试。⑥**mcp**——`submit_task` 对引擎校验错误返回错误信封。测试基线 1260 passed / 1 skipped，ruff/mypy/contracts/docs-build 全绿 | 逐模块代码质量巡检（用户指定）+ 实施验证 |
| v1.4.15 | 2026-10-18 | **Web 浏览器端鉴权：token → cookie + CSRF（ADR-14 补完）**：默认 `BACMAP_WEB_AUTH=bearer` **保持向后兼容**（仅 `Authorization: Bearer`，供 API 客户端）；新增 `cookie` 模式——`/login` 输入部署令牌（常量时间比较 + Origin 校验）→ 签发 `sid.exp.HMAC-SHA256` **无状态会话 cookie**（`HttpOnly; SameSite=Strict; Path=/`；登录即换新 sid **防会话固定**；`BACMAP_WEB_COOKIE_SECURE=1` 加 `Secure`），另设非 HttpOnly 的 `bacmap_csrf` cookie；**状态变更 POST 三重 CSRF 防护**：SameSite=Strict + Origin/Referer 同源校验 + `csrf` 表单字段与 cookie **双提交一致**；未鉴权 HTML 请求 303 跳 `/login`、XHR 401；`/logout` 清 cookie；`next` 仅限站内（防开放重定向）。签名密钥取 `BACMAP_WEB_SECRET`（缺省由 token 派生）。测试基线 1275 passed / 1 skipped，ruff/mypy/contracts/docs-build 全绿 | 用户裁定（web token→cookie+CSRF 立项后实施）+ 实施验证 |
| v1.4.16 | 2026-10-18 | **病原注册表重建（码为准）+ 三字母物种码**：`pathogens.yaml` 由"仅 4 种肠道病原、名称键、含 marker 基因"重建为**覆盖 gside `D1_marker` 全部 40 条物种标签**的注册表，键改为**三字母物种码**（新 `core/species_codes.py`：规则"属首字母+种前 2 字母"，覆盖 SAL/SHI/ECO/EFM/CDP；VCH 有意合并 cholerae/O1/O139；`UNK` 哨兵；冲突检测）。**marker 基因删除**（鉴定归 gside，ADR-20）；新增 `gside_labels`/`gspec_screens`/`serotype_engine`/`plan{snp,cgmlst,recombination}` 字段。**SNP/cgMLST 分组改为通用机制**：组成员由 `snp_group` 声明**派生**，不再在 yaml 里手列 species。消费者（`snp.smk`/`cgmlst.smk`/`typing_amr.smk`）改经 `resolve_species()` **双接受**（码 / gside 标签 / 显示名）取键；`samples.tsv.species` 双接受。参考基因组将随 Stage C 从 NCBI 供给（accession 清单/智能体 skill）；种以下判定（DEC 致病型等）走 **gspec** 库（`ecoli_dec`/`ecoh`/`lm_doumith`/`kpsc`/`ab_k` 等）；重组检测用 **Gubbins**（外部工具，Stage C）。测试基线 1287 passed，ruff/mypy/contracts/docs-build 全绿 | 用户裁定（registry 重建 + 码为准 + 双接受）+ 实施验证 |
| v1.4.17 | 2026-10-18 | **Stage C：鉴定升级 + 参考供给 + 重组检测（含编排修复）**：①**升级阶梯**——`gside_species.py` 支持 `--escalation`：未定种时按 `marker→panel→mash_refseq→sourmash→all` 升档直至可识别，每档结果记入 `attempts`；库未就绪的档自动落空（不崩溃），全档失败仍 `Unknown` 并带诊断（配置 `species_escalation`/`species_mode_max`，默认关）。②**参考基因组供给（NCBI）**——新增 `workflow/config/reference_accessions.yaml`（`group→out+accessions`，多复制子拼接）与 `scripts/fetch_reference_genomes.py`（efetch 取回 → `data/reference/genomes/` → 登记 `refs/manifest.json` 供 ADR-18 溯源；离线失败不中断，`--strict` 非零退出）。③**重组检测（Gubbins）**——新增 `scripts/run_recombination.py`（仅编排+格式适配）与 `rules/recombination.smk`；`plan.recombination` 为唯一开关，**工具缺失写 `status=skipped`（不静默）**；Gubbins 置于**独立 `recomb` pixi 环境**（其 `iqtree 2.0.3.*` 与管线 `3.1.2.*` 冲突，故 `no-default-feature` 独立求解）。④**编排修复**——`run_analysis.py` 删除硬编码分组表（改由 registry 派生 + `resolve_species` 双接受，修正码/名称混用的失配）；`--snp` 目标由错误的单文件路径改为**按组**（并附重组目标），修正 ≥2 样本计数（曾按去重码计数）。真实 Gubbins 冒烟通过（3.4.3，产出 GFF+树）。测试基线 1313 passed，ruff/mypy(88)/contracts/docs-build 全绿 | 用户裁定（继续 Stage C）+ 实施验证 |
| v1.4.18 | 2026-10-18 | **DEC 致病型判定外移 gspec（`ecoli_dec`）**：gside 止于种（`ECO`），种以下判定改由 gspec 的 `ecoli_dec` 库承担（`gspec.typing/2`，两套 scheme：GB 4789.6-2016 与风险监测；fallback `non-DEC`；对照基因 `uidA`）。①删除 bacmap 侧自判脚本 `call_pathotype.py`（ADR-20：不在 bacmap 写判定）与旧规则；②新增适配器 `run_dec_typing.py`（`gspec screen --db ecoli_dec` → `gspec typing -f json`；**gspec 缺失写 `status=skipped`**，screen/typing 失败写 `status=failed`+stage，绝不猜测）；③纯适配模块 `core/analysis/dec_pathotype.py::summarize`（首选 `gb4789_6`，输出 `pathotype`/`pathotype_scheme`/`pathotype_confidence`/`pathotype_genes`/`pathotype_runner_up`/`pathotype_schemes`）；④`dec/pathotype.tsv` → `dec/pathotype.json`（`report.smk` 输入同步），`collect_summary` 归一进 `steps.dec`，`pipeline.get_result` 兼容新旧（干净串或旧多行 TSV）。真实冒烟通过：阳性 contig（escV+stx1a+uidA）→ `EHEC`（gb4789_6, high, runner-up STEC）。测试基线 1317 passed，ruff/mypy(89)/contracts/docs-build 全绿 | 用户裁定（继续 Stage C 剩余项）+ 实施验证 |
| v1.4.19 | 2026-10-18 | **智能体 skill：参考基因组清单与供给状态**：新增只读工具 `bio_list_reference_genomes`（L1/READ/D0；注册表 25→26，9 read），返回 accession 清单（部署副本优先，缺省回退包内模板）、各 cohort 组的 NCBI accession、预期输出路径、是否已取回、是否登记 `refs/manifest.json`（含 checksum）以及**联网取回命令**；据此智能体可先查状态再给命令/计划（助手无网络权限，不尝试下载）。同步 `assistant`/`analyst` SKILL 的参考基因组与 SNP cohort 指引（含 DEC 致病型字段引用说明）。测试基线 1321 passed，ruff/mypy(89)/contracts/docs-build 全绿 | 用户裁定（做智能体 skill）+ 实施验证 |
| v1.4.20 | 2026-10-18 | **cgMLST 阈值/方案键迁到码 + 参考库按 scheme**：①`config.yaml` 的 `cgmlst.thresholds` 键由物种名（`salmonella`/`ecoli`/`shigella`/`vparahaemolyticus`）改为**三字母码**（`SAL`/`ECO`/`SHI`/`VPA`）；②**删除已死的 `cgmlst.schemes` 配置块**（无人读取，方案映射早已由 `pathogens.yaml` 码键承担）；③`cgmlst_projection._normalize_species_key` 改用 `species_code` 归一，**删除 `_SPECIES_KEY_ALIASES` 别名表**（`Escherichia coli`→`ECO` 等一律命中）；④新增 `core/analysis/cgmlst_reference.py`（**按 scheme 定位参考库**的单一实现），`services`/`generate_report` 两处重复的"物种→目录名"别名表与 `_species_dir_name`/`_CGMLST_SPECIES_DIRS` **删除**，参考库路径统一为 `data/reference/cgmlst/<scheme>/reference_profiles.tsv`（scheme 目录约定与 `vendor_cgmlst_schemes.py` 一致）；⑤`generate_cgmlst_summary._load_thresholds` 的 group→键映射改指向码。测试基线 1321 passed，ruff/mypy(90)/contracts/docs-build 全绿 | 用户裁定（迁移）+ 实施验证 |
| v1.4.21 | 2026-10-18 | **gspec 通用分型（registry 驱动）+ 血清型占位事实化**：①新增 `run_gspec_typing.py`（对样本物种声明的每个 `gspec_screens` 库执行 `screen`+`typing`；状态**如实**：`ran`/`no_scheme`(库未 `--typing` build)/`skipped`/`failed`；`ecoli_dec` 由 DEC 专用步骤排除）+ `rules/gspec_typing.smk`（库清单由 `gspec_screens_for()` 从 registry 派生）；②新增纯适配 `core/analysis/gspec_typing.py::summarize`，结果入 `steps.gspec_typing`，并把 scheme 名含 serogroup 的表型并入 `steps.serotype.serogroup`（+`serogroup_scheme`）；③三个 `pending_gspec` 占位改为**事实性**输出：`ecoh_serotype` 标 `unavailable`（gspec ecoh 无 typing scheme，实测 `TYPING_NO_SCHEME`）、`shigella_serotype` 指向已集成的 **SISTR**、`vpa_serotype` 标 `unavailable`（上游无库）。真实冒烟：`lm_doumith` → LMO Doumith 血清群 **IIa**。测试基线 1330 passed，ruff/mypy(91)/contracts/docs-build 全绿 | 用户裁定（继续）+ 实施验证（含真实 gspec 分型冒烟） |
| v1.4.22 | 2026-10-18 | **参考基因组扩充（21 cohort，全部 NCBI 核验）+ gspec 缺库状态 + TUI pty 冒烟**：①新增 `verify_reference_accessions.py`（NCBJ esummary 核验 accession↔物种，防张冠李戴）；`reference_accessions.yaml` 增至 **21 组**（原 3 + 18 常见病原：VCH/VVU/LMO/SAU/KPN/ABA/PAE/EFA/SPN/SPY/NME/NGO/CDI/LPN/HPY/CJE/BPS/YPE），**25 条 accession 全部核验通过**；`pathogens.yaml` 对应加 `snp_group`+`plan.snp`（分组机制仍由 registry 派生）。②`run_gspec_typing.py` 新增 **`unavailable`** 状态：gspec 报 `DATABASE_NOT_FOUND`（库已声明未 fetch）与真失败区分，如实记录。③**TUI "computer use" 冒烟**：新增 `interfaces/tui/pty_smoke.py`（伪终端驱动真实 `bacmap tui`：渲染→输入斜杠命令→Leader 和弦退出）+ `test_tui_pty_smoke.py`；据此**抓出并修复真实 UX 缺陷**——开屏焦点落在任务表导致输入被吞，改为 `on_mount` 聚焦输入框。测试基线 1333 passed，ruff/mypy(92)/contracts/docs-build 全绿 | 用户裁定（补充 accession/gspec 声明 + computer-use 测 TUI）+ 实施验证 |
| v1.4.23 | 2026-10-18 | **TUI computer-use 会话（tmux 驱动 + 真实装配 `GCF_003045604.1.fna`）发现并修复 4 个真实缺陷**：①`list_tasks`/`count_states` 读取前**惰性对账** running 任务的工作流终态——此前只有显式 `status(id)` 才迁移，TUI/Web/CLI 列表永远显示 running（实测两个早已结束的任务卡在 running）。②`_run_snakemake` 改走 `deploy()`：全新 BACMAP_HOME 下 `<home>/workflows/bacmap` 不存在，旧代码直接把它当 cwd、还跳过内容哈希检查 → `FileNotFoundError` 且升级后仍跑旧模板（实测全新 home 现能部署出 Snakefile 并把 project_root 重写到 BACMAP_HOME）。③**失败原因进任务 `message`**：`_step_run` 捕获步骤异常并回传 stderr 尾部、mine 回传沙箱 stderr、工作流以 ERROR 结束（无 result）时记 `workflow <状态>`，不再只剩裸 DBOS 堆栈。④助手技能文档化 `context.json` **精确字段结构**（`datasets` 是 id→路径**映射**而非数组；LLM 曾按数组迭代 → `AttributeError` 致 mine 失败）。另：TUI 增 Leader 和弦 `i`→聚焦输入框（表格聚焦后无直路回输入框，真实会话暴露）。测试基线 1339 passed，ruff/mypy(92)/contracts 全绿 | 用户裁定（tmux computer-use + 指定数据）实测暴露 + 修复 |
| v1.4.24 | 2026-10-18 | **种以下步骤按物种路由 + 志贺菌血清型接 ShigaTyper**：①新增纯路由模块 `core/analysis/routing.py`（`serotype_engine`/`uses_gspec_db`/`report_inputs`）；`rules/report.smk` 改为 `unpack(_report_inputs)` **条件依赖**——不适用的步骤不进 DAG、不跑外部工具（实测 ECO 的 DAG 不再含 `typing_sistr`/`shigella_serotype`/`vpara_*`，结果目录不再出现无关产物）。②`pathogens.yaml` 补 `serotype_engine`：SHI=`shigatyper`、ECO=`ecoh`（SAL 原有 `sistr`）；`WorkflowTables` 暴露 `serotype_engines`。③**接入 ShigaTyper**（bioconda 2.0.5，`pixi add`）：`scripts/run_shigatyper.py` 读段级判定（状态如实 `ran`/`not_shigella`/`unavailable`/`failed`；未来迁 gspec）+ `dec_shigella.smk::shigella_serotype` 实跑，**替换「志贺菌血清型由 SISTR 给出」的错误占位**（SISTR 只做沙门菌）。④`collect_summary.py` 对缺失输入写 `not_applicable`（`steps.serotype.sistr_status`/`steps.dec.status`/`shigella_status`/`pathotype_status`），`vpa_*` 不再出现在不适用物种的汇总；GOM 菌株索引不再把 `-:-:-` 当 SISTR 结果记给 ECO（现为 `N/A`）。测试基线 1362 passed，ruff/mypy(93)/contracts/docs-build 全绿 | 用户裁定（SISTR 只做沙门菌；志贺菌用 ShigaTyper；按方案 A 修复） |
| v1.4.25 | 2026-10-19 | **Web 登录可达性 + 报告内联查看**：①**修复 `/login` 重定向死循环**——旧实现在非 cookie 模式把 `/login` 303 回 `/`，而中间件又把未鉴权 HTML 303 到 `/login`，浏览器无限跳转（实测 `curl -L` 停在 303）。现 `/login` **始终渲染**：cookie=登录表单、bearer=说明页（如何启用 cookie 或改用 Bearer）、未启用鉴权=“无需登录”；bearer 模式的未鉴权 HTML 请求改为 **401 + 可操作说明页**（含 `/login` 链接），API/XHR 仍纯文本 401。②`bacmap web` 启动打印访问地址与鉴权提示。③**HTML 报告默认内联查看**（此前点“查看”变成下载）：`/samples/{id}/report` 默认 `content-disposition: inline`，响应级 `Content-Security-Policy: sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:`（禁脚本/禁外联/不透明源）；`?download=1` 仍为附件；详情页同时给“查看/下载”链接。④pty 冒烟改为**等标记**（就绪/输出/Leader 已激活/退出），不再固定 sleep，消除高负载偶发失败。测试基线 1369 passed，ruff/mypy(93)/contracts/docs-build 全绿 | 用户反馈（“没有 login 路径”“查看报告变成下载”）+ 实测复现与修复 |
| v1.4.26 | 2026-10-19 | **全仓代码质量评估整改（安全收紧 + 正确性 + 工具链）**：①**`sandbox_shell` 白名单结构性绕过修复**（v1.4.13 落地质量补完）：分段正则补**换行**边界（`ls\nrm -rf` 不再整段放行）；禁用清单增补**隐藏执行语法**（`$(...)`/反引号/`<(...)`/`-exec(dir)`/`system(`）——实测 `cu""rl` 引号拼接、`find -exec nc`、`awk system()` 均改判 deny/confirm；工具描述如实降级（白名单=意图分类，安全边界=容器 network-none+只读挂载）。②**Web 非回环 fail-fast**（对齐 MCP HTTP 语义）：无 token 绑非回环拒绝启动，堵住"漏配 token 即向网段暴露提交/审批"的静默降级。③**写侧确认强制点**：`execute_plan` 增 `confirmed` 断言参数，`PlannedTask.requires_confirmation` 由死字段变为强制点；Web 确认页展示**完整任务参数**（script/input_paths/sandbox_image 此前不可见）。④GOM `create()` 不可变检查移入 `BEGIN IMMEDIATE` + IntegrityError→GOMImmutableError（并发下保 `dbos_engine` 幂等重跑契约）；`search_samples`/`_ensure_task_object` 连接泄漏改 with。⑤工程面：ruff 扩 B/C90/SIM/RUF/S（178 项清零，含 F821/W605/恒真断言真缺陷），mypy core/store `disallow_untyped_defs`，覆盖率配置+任务，mine 产物清单/GOM 最新版 SQL/EventType 三处复制粘贴消除，`approve()` 分发表化。测试基线 1373 passed，ruff/mypy/contracts 全绿 | 全仓质量评估（安全审查实测复现绕过）+ 用户指示按优先级整改 |
| v1.4.27 | 2026-10-19 | **质量评估低风险遗留项清理（第二轮）**：①**工具层双层兜底移除**：`query_metadata`/`add_metadata`/`query_lab_results`/`add_lab_result` 内层 try/except 与 `tool_handler` 装饰器重复且前缀不一致，统一交装饰器；`_parse_limit` 助手消除两处重复；工具错误消息统一英文。②**巧合代码消除**：`snp_tree`/cgMLST 载入的 `max(objs, key=version)` 跨 object_id 比较无语义（version 是 object 内部序号），`list_by_type` 的 created_at DESC 排序才是真实依据——改显式取首个并注释。③**引擎健壮性**：`init_dbos` check-then-set 加 threading 锁（Web 线程池并发初始化不双 launch）；`_fastqs` 改 `csv.DictReader`（表头校验替代 parts[0]/[2]/[3] 魔法列位）；`status()` 工作流状态映射提取纯函数 `_map_workflow_outcome`（+5 单测）。④**Web 卫生**：`/logout` 补 CSRF（跨站强制登出，骚扰面）；task 双胞胎路由合并渲染；`BACMAP_WEB_AUTH` 非法值静默回退改 warning。⑤**GOM**：`close()` 后调用抛可定位的 `sqlite3.ProgrammingError`（原为裸 AttributeError）；三个逐字相同的 ID 生成函数合一。⑥**ADR-16 面**：`LlmConfig.resolve` 漏配路由回退首个 enabled 端点时打 warning（cloud + 默认 D0 的意外外发路径，留痕可查）。测试基线 1381 passed，ruff/mypy/contracts 全绿 | 质量评估遗留清单 + 用户指示"低风险的地方也进行修改" |
| v1.4.28 | 2026-10-19 | **结构重构收尾（第三轮，热点清零）**：①**`dbos_engine.py` 拆分**（1044 → 715 行，评估报告 god module 项）：`_runtime.py`（DBOS 单例生命周期）、`_outcomes.py`（审批副作用分发表 + 工作流状态→任务终态映射）、`task_engine.py`（`DbosTaskEngine`：tasks.sqlite CRUD/惰性对账/审批落库）。**拆分边界由两条硬约束决定**：DBOS 恢复语义要求 step 身份模块级稳定、测试 monkeypatch 走模块属性（`_run_snakemake`/`_step_*` 等）——故 step/workflow 编排核留在 dbos_engine 同模块，`task_engine.submit` 经**调用期模块属性访问**取 workflow（无顶层循环导入）。旧名全量 re-export，既有导入路径与测试 patch 点零变化。②**`create_app` 拆分**（290 行闭包工厂 → 组装器 + auth/sample/task/assistant 四个路由工厂，各 <15 复杂度）；表单解析（`_submit_task_payload`）与审批构造（`_approval_from_form`）提取为可测函数。③**复杂度热点清零**（v1.4.26 标注的四个 noqa 全部移除）：`samtools_op`(24)→构造器+前置校验；`seq_ops`(25)→8 个 `_seq_*` + `_SEQ_OPERATIONS` 分发表；`_extract_genotype`(20)→血清型/MLST/AMR/质粒四提取器。**全仓无 mccabe>15 函数**。④mine 门顺序维持冻结语义不变（门评产物、签字复检；执行侧网络隔离 + 只读挂载，无外发通道；v1.4.26 确认强化已覆盖人工知情面）。测试基线 1381 passed，ruff/mypy(96)/contracts/docs-build 全绿 | 用户指示"重构剩下的部分"（评估报告遗留重构清单） |
| v1.4.29 | 2026-10-20 | **遗留修复（第四轮 A1-A3，评估报告盘点后续）**：①**`bio_generate_report` effect 修正 COMPUTE→WRITE**（冻结规则 5 实锤违例）：报告生成向 `results/` 落盘（generate_report.py 三处 write_text），此前误标 COMPUTE 经 MCP 只读面暴露；改标后从 MCP 摘除（测试锁定写类工具清单 3→4），内部调用路径不受影响，docs/tools 双语同步。②**GOM 保留前缀防护**：`GenomeObject.__post_init__` 拒绝 `__gom_*` 前缀 payload 键——服务层用该前缀注入管线/数据库版本（写入覆盖/读出剥离），用户 payload 携带同名键属静默数据损坏，模型边界直接 `GOMValidationError`（+回归测试）。③**`tool_handler` 错误信封收敛**：兜底 catch-all 只返回 `f"{func} failed: {type(e).__name__}"`——异常原文常含宿主绝对路径，经 MCP 进入客户端与 LLM 工具上下文（L2 泄漏面）；完整堆栈在服务日志（logger.exception 保留）。已知未修（记录在案）：effect/DataPolicy 自报机制无强制点（需机制设计）、`_reconcile_running` N+1、样本页全量扫描、登录速率限制、会话撤销通道、sandbox_image 白名单、时间戳 aware/naive 双轨。测试基线 1382 passed，ruff/mypy/contracts/docs-build 全绿 | 用户指示修复 A1-A3（评估盘点 A 档推荐项） |
| v1.4.30 | 2026-10-20 | **云端会话助手（ADR-16 红线不动的裁剪式支持）**：此前会话助手（Web `/assistant`、TUI 对话、CLI ask/chat）整体按 D4 标记（工具带含 D4 元数据/检验查询），只能路由 local/lan 端点——而 §4.5 v1.2 明确支持"本地无 GPU 只配 API 端点运行"，该形态下助手不可用，与用户裁定（外部 API 须能承载助手；本地模型是安全选项而非门槛）冲突。本次：①**工具带按端点位置自适应**——`build_session` 在 cloud 端点时按 `cloud_max_data_class` 过滤注册表 `output_data_class` 裁剪只读工具带（D4 的 `bio_query_metadata`、D3 的 `bio_inspect_dataset` 不进会话），沙箱工具（`sandbox_run`/`sandbox_shell`，输出无界可读原始数据）整体排除；②**会话数据级别由实际工具带派生**（新增 `session_belt()`：取工具带最高级别，替代硬编码 `_ASSISTANT_DATA_CLASS = D4`），cloud 上 ≤D2，策略收紧到 D1 时自动退到 D0 工具带；③`assistant.role.yaml` 的 `allowed_locations` 增补 `cloud`（仅放行**位置**；数据红线仍由网关按 ADR-16 代码强制，D3/D4 载荷照拦，`DataPolicy` 配置层上限 D2 拒绝不变）；④local/lan 行为不变（全量工具带 + 沙箱 + D4）。ADR-16 边界原样未动：D3/D4 永不出本地网络。测试基线 1382 → 1390 passed（+8：belt 裁剪/级别派生/双路径构建/网关放行），ruff/mypy/contracts/docs-build 全绿 | 用户裁定（助手须支持外部 API 接入；安全与可用按数据分级裁剪平衡） |
| v1.4.31 | 2026-10-20 | **助手流式输出与思考指示（展示层，契约不动）**：此前会话助手（Web/TUI/CLI）需等「工具调用→思考→结构化计划」全部完成才一次性渲染，静默等待体验差。本次：①**网关事件流**——`LlmGateway.run_agent_events_async` 经 pydantic-ai `agent.iter()` 逐节点迭代，以 `(kind, payload)` 事件回调下发：`thinking_delta`（GLM 等原生 reasoning 流）、`text_delta`、`reply_delta`（输出工具参数增量下发时，容错提取 `"reply"` 前缀，截断转义安全等待下一个增量）、`tool_call`/`tool_result`、`retry`；重试与信号量语义与 `run_agent_async` 一致，事件仅作展示、最终结果仍由 pydantic-ai 完整校验；②**会话层**——`AgentSession.respond_stream(text, on_event)`，`respond_async` 委托之（TUI 取消语义同入口）；③**TUI**——OpenCode 式 braille spinner 活动指示行（`⠋ 调用 bio_list_samples…`）+ 底部流式显示区（思考尾窗 dim 斜体 + 回复缓冲带 `▌` 光标，完成即并入会话历史），`Esc` 取消时停表并隐藏；④**CLI**——`ask`/`chat` 流式（回复增量 stdout、工具活动 dim stderr，`--json` 保持整包）；Web `/assistant` 暂不流式（后续可做 SSE）。ADR-08 Tool Output 模式与 ADR-10 规划型契约均未改动。测试基线 1390 → 1399 passed（+9：reply 前缀提取 6 项/respond_stream 接线 3 项；TUI 假会话随 API 更名 respond_async→respond_stream），ruff/mypy/contracts/docs-build 全绿 | 用户裁定（要求流式输出与 opencode 式思考动态指示）+ GLM 真实端点实测（424 思考增量、2 组工具事件、回复正常） |
| v1.4.32 | 2026-10-20 | **TUI 思考流内联主显示区（展示层，v1.4.31 事件契约不动）**：v1.4.31 的思考尾窗落在输入框上方的底部面板（尾 240 字符逆向滚动），主会话区只渲染最终回复——与用户要求的 OpenCode 式交互不符。本次：①会话区从 append-only RichLog 重构为组件化消息流（VerticalScroll + 逐消息 Static；`_chat_append` 签名与不可信文本转义纪律不变）；②`thinking_delta` 首个增量起惰性挂载思考消息组件，dim 斜体内联流式（直播窗上限 4000 字符，60ms 节流合并高频增量），回合结束**保留全文可见**（用户裁定：思考内容不得自动消失），新增 `Ctrl+T` 折叠/展开最近一次思考块（Esc 中断/异常路径同样定稿并注明原因）；③回复组件原位流式（`▌` 光标）并以 `reply.message` 权威文本定稿，不再重复追加；④移除底部 `#stream` 面板，spinner/工具活动行保留在提示行；⑤随宿主机安装 podman 暴露 3 处直通（passthrough）类测试的"无后端"环境假设，统一 monkeypatch `_which` 固定直通语义（测试密闭性修复，断言不削弱）。测试基线 1405 → 1408 passed（+3：内联流式定稿/Ctrl+T 折叠展开/中断定稿），ruff/mypy/contracts/docs-build 全绿 | 用户裁定（思考内容须显示在主界面且完成后保留，交互对齐 opencode） |
| v1.4.33 | 2026-10-20 | **已组装 FASTA（assembly）直入封闭 analyze 路径**：此前封闭流程仅接受 reads 入口（samples.tsv 的 R1/R2 → fastp → shovill），已完成组装的 FASTA 只能走 mine 沙箱探索，无法进入受门与运行记录保护的封闭路径——与"外部数据也要能走标准分析"的需求不符。本次：①samples.tsv 新增可选 `assembly` 列（路径相对 BACMAP_HOME；与 R1/R2 二选一，同时登记时 reads 优先，两者皆缺在 DAG 构建期快速失败）；②`assembly_shovill` 输出改为中间产物 `assembly/shovill/contigs.fa`，新增 `contigs_finalize` 统一 contigs 通道（reads 组装产物或用户 FASTA 汇入同一 `assembly/contigs.fasta`，下游 species/分型/耐药/注释/报告规则零改动）；③`report_inputs` 增加 `has_qc` 门控（assembly 直入样本 `qc_json` 不进 DAG），`collect_summary.py` 对缺失 qc 段容错；④kraken2 预筛目标仅对 reads 样本展开；⑤引擎 `_fastqs` 把 assembly FASTA 纳入 input_files 证据链（C4）。测试基线 1408 → 1414 passed（+6：路由 qc 门控 2 项、FASTA/reads 双入口 DAG dry-run、缺输入快速失败、证据链 1 项），ruff/mypy/contracts/docs-build 全绿 | 用户裁定（给出 FASTA 数据需要 smk 封闭路径而非 mine） |
| v1.4.39 | 2026-10-21 | **目录直入全自动登记（引擎侧，v1.4.38/39）**：此前 analyze 只接受已登记样本（samples.tsv），目录登记是 CLI 专属的同步动作——助手无法规划、samples.tsv 误删时 Snakefile 直接 pandas 崩溃（用户实测踩坑）。本次：①analyze 参数新增 ``fasta_dir``/``fastq_dir``，工作流首步 ``_step_register_inputs`` 自动登记（写操作经由任务引擎）：FASTA 逐株 ``gside species --mode marker`` 识别物种并落码（解析顶层 ``verdict`` 优先、回退 ``methods.<mode>.species``——修复只读顶层 species 导致的全批 Unknown），reads 识别 ``*_R1/_R2``（含 ``_001``/``_1`` 变体）配对、物种缺省登记 ``UNK``；识别失败文件跳过并在任务消息列明；②登记逻辑收敛到 ``workflow/samples_registry``（CLI/引擎同源），CLI 同步支持 ``--fastq-dir`` 且 ``--species`` 对 FASTA 转为可选；③deploy 自愈扩展：stamp 命中但 samples.tsv 缺失也触发重部署（恢复模板）；④submit 校验放宽为 samples 或目录参数其一。SKILL 同步：助手可直接规划 ``{"fasta_dir"|"fastq_dir"}``，消除"装配 FASTA 不能进管线"的过时教学。真机端到端：8 株 ~/temps 副溶血弧菌无 species 参数全自动（识别 VPA→登记→analyze→门 pass）。测试基线 1429 → 1436 passed（+7：配对识别/UNK/单端跳过/gside 三种 JSON 形态解析/自动登记），ruff/mypy/contracts/docs-build 全绿 | 用户裁定（给目录即全自动：识别→登记→跑标准流程，不再手填 species 或手动登记） |
| v1.5.0 | 2026-10-25 | **大版本：交互智能体外置 + MCP 数据级别 Profile（M0 安全基线）**。用户裁定：①ADR 版本体系升为 v1.5；②接受 MCP 默认 Profile 收紧（破坏性变更）；③Runtime 协议 ACP 优先、Pi RPC 后备，Web 内嵌 Runtime 降为可选；④DSH 保留为一等支持 Harness；⑤ADR-02 违例修代码。**新增 ADR-21**：对话交互由 Hermes/Pi/DSH 原生界面经 MCP 承担，内置会话助手进入废弃期；任务内 pydantic-ai 智能体、可信确认面、CLI/Web 结构化界面保留；数据红线以操作系统账户隔离兜底。**本次落地（M0）**：①**MCP 数据级别裁剪**——此前 MCP 只按 effect 过滤，D3/D4 工具（`bio_query_metadata`、`bio_inspect_dataset`、8 个序列工具等）对任意客户端可见可调（ADR-16 现存缺口）；现每个实例绑定 Profile，默认 `cloud` 只暴露 ≤ `cloud_max_data_class` 的工具（默认 D1），`local-trusted`（≤D4）须 `[mcp] allow_local_trusted = true` 显式开启，未开启即拒绝启动；发现层 + 调用层双重校验；`bacmap mcp`/`python -m bacmap.interfaces.mcp` 新增 `--profile`。②**提交者身份服务端认定**——`bacmap_submit_task` 删除客户端自填的 `submitted_by`，改为 `mcp-stdio:<profile>:<OS 账户>` / `mcp-http:<profile>`。③**CLI 写绕过修复**——`task submit --fasta-dir/--fastq-dir` 不再在任务层外写 `samples.tsv`，目录参数原样交给引擎首步 `_step_register_inputs`（ADR-07 写只经任务），CLI 只做只读存在性预检。④**ADR-02 契约化**——import-linter 由 1 条增至 4 条（LLM 库仅 `agent.llm`、DBOS 仅 `tasks.engine`、MCP SDK 仅 `interfaces.mcp`/`store.knowledge`/`agent.llm`），并修复既有违例（`agent/session.py`、`agent/sandbox/tool.py` 直接导入 pydantic-ai → 经新增 `agent/llm/tools.py::tool_from_schema`）；`mcp.client` 与命名空间包 `workflow` 由 AST 边界测试补足。⑤**ADR-13 迁移机制落地**——`store/migrations.py`，`tasks.sqlite` 纳管为版本 1。**迁移成本**：现有以 stdio 接入 Hermes 等客户端的部署，默认将看不到 D2 及以上工具；本地模型部署需在 config.toml 开启 `local-trusted` 并以 `bacmap mcp --profile local-trusted` 启动。测试基线 1438 → 1461 passed（+23：Profile 裁剪/拒绝启动/身份/CLI 委托/迁移框架/导入边界），ruff/mypy/contracts（4 条）/docs-build 全绿 | 用户裁定（评审意见 §5 五问 + v1.5 交互外置）+ 代码核查（MCP 无数据级别过滤、`submitted_by` 客户端自填、CLI 任务层外写、ADR-02 未契约化且已违例、无迁移机制）+ 外部调研（证据 §10.56） |
| v1.5.1 | 2026-10-25 | **版本化计划闭环（ADR-21 的执行面）**：外部 Harness 只能经 MCP **创建/修订/查询**计划（`bacmap_create_plan`/`bacmap_revise_plan`/`bacmap_get_plan`），确认只在 bacmap 可信界面完成（CLI `bacmap plan ls/show/confirm/reject`；Web `/plans`），MCP 不提供任何确认/审批工具。①**类型化任务参数**（`tasks/params.py`，ADR-06 补充）：`AnalyzeParams`（samples / fasta_dir / fastq_dir 三选一，样本 ID 白名单，目录须绝对路径，未知字段拒绝）、`CurateParams`（scope = pathogen / strains）；mine/write 不进入计划（与既有 MCP/表单规则一致）。②**plans 表**（`tasks.sqlite` 迁移 2）+ 新增应用服务层 `bacmap.application`（`PlanService`、统一错误 `validation_error/not_found/conflict`）；import-linter 增至 5 条契约（应用层不得导入接口层与智能体层）。③**规范哈希**：`plan_hash` = SHA-256(键排序、紧凑、ASCII 转义的规范 JSON：类型化参数 + 输入目录指纹)；确认须给出 `(plan_id, version, hash≥12 位前缀)`，修订产生新版本并使旧版本 `superseded`——确认 v1 不能执行 v2。④**输入指纹**：目录输入在建计划时记录（相对路径 + 大小 + mtime_ns），确认时复核，变化或缺失即冲突。⑤**确定性 task_id 幂等提交**：`TaskEngine.submit` 新增可选关键字参数 `task_id`（显式 ID 已存在即幂等返回，不重复启动工作流）；计划任务 ID 由 `plan_id/version/序号` 派生，重复确认、双端并发确认、领取后崩溃再确认都只产生同一组任务。⑥`bacmap_submit_task` 保留为兼容入口，描述引导新客户端改用计划。真实冒烟：stdio MCP 客户端（cloud Profile）建计划 → CLI 确认 → `bacmap_get_plan` 取回 task_id → `bacmap_task_status` 可查。测试基线 1461 → 1502 passed（+41：参数/哈希/版本取代/并发确认/输入指纹/引擎幂等/CLI/Web/MCP），ruff/mypy/contracts（5 条）/docs-build 全绿 | ADR-21 与评审意见 §3.4（计划哈希、输入快照、确定性 ID）+ 实施验证 |
| v1.5.2 | 2026-10-25 | **领域事件、版本化 JSON API、MCP 任务控制与 Harness 实测；计划调整**。①**事件日志**（`tasks/events.py`，`tasks.sqlite` 迁移 3）：追加式 `events` 表，单调 `seq` 为续传游标；计划（created/revised/confirmed/submitted/rejected/failed）与任务（submitted/step/state/approval）关键转换写事件；事件不是真相，断线以查询恢复；任务消息类事件标 D2。②**步骤进度**：`current_step` 此前提交后永不更新，现在既有 DBOS step 函数体内写入（register_inputs/pipeline/run_record/ingest_and_gates/sandbox/draft/curate_build/gate），不新增 step、不改变在途工作流回放序列。③**`/api/v1`**（ADR-14 补充）：capabilities、tasks（含 cancel）、plans（含 confirm/reject）、events（游标轮询 + SSE，`Last-Event-ID` 续传）、samples（游标分页，只解析当页 summary）；与页面共用鉴权，cookie 模式状态变更须 `X-CSRF-Token`；错误统一 `validation_error/not_found/conflict`→400/404/409；API 属可信界面，令牌不得交给 Harness。④**MCP**（ADR-12 补充）：新增 `bacmap_task_cancel`（仅限本主体直接提交或经其自建计划派生的任务）与 `bacmap_task_result`（运行 ID + 门结论；低于 D2 的 Profile 只给计数）；`cloud` 下 `bacmap_task_status` 不回传任务消息（可能含样本 ID/宿主路径）；角色说明书以 `skill://bacmap/<role>/SKILL.md` 资源发布并带 sha256（SDK 2.3 尚无 Skills 扩展，先以标准资源分发）。⑤**迁移纳管**：`runs.sqlite`、`baseline.sqlite` 纳入编号迁移（版本 1）；`gom.sqlite` 由 GOM 与数据集登记两个模块共用，改为**按文件**的统一清单 `GOM_MIGRATIONS`（两模块共用，旧库无损纳管并自动备份）；`data/*.sqlite`（菌株索引/元数据/检验/知识库，文件归属随调用方而变）**顺延**。⑥**Harness 实测**：Hermes 0.21.3（`hermes mcp test`）与 Pi 1.1.0（`pi mcp list`）均连通并发现 9 个工具（Pi 另见 7 个 skill 资源）；DSH 0.2.1-rc.2 配置组合成功、插件启动时拉起 bacmap MCP，模型调用因无凭据未执行；发现 DSH 新增条目须包在 `insert:` 下，已写入新增双语文档 `docs/harnesses*.md`。⑦**计划调整（ADR-21）**：内置会话助手的移除条件由“三端迁移完成”改为“三个 Harness 完成真实对话联调（需模型凭据，非自动化）且计划闭环稳定”，预计 v1.6；废弃期内三端显示迁移提示（CLI `ask/chat` 输出到 stderr，不污染 `--json`），不再新增功能；原计划中把助手执行路径改走 PlanService 的工作取消（将被移除的路径不再投入）。⑧`bacmap.__version__` 改取安装元数据，与 `pyproject.toml` 单一来源。**版本号说明（用户裁定）**：v1.5.x 是本架构文档的修订版本，不是程序版本；程序版本保持 0.1.0（早期开发），此前随文档修订同步改动程序版本号（1.4.x/1.5.x）的做法停止。测试基线 1502 → 1546 passed（+44），ruff/mypy/contracts（5 条）/docs-build 全绿 | 评审意见 §3.4/§3.6/§3.9 + Harness 实测 + 实施验证 |
| v1.5.3 | 2026-10-25 | **ADR-21 验证条件达成（三端真实对话联调）**：以 `glm-5.3`（Zhipu 编码套餐端点）实测 Hermes 0.21.3、Pi 1.1.0、DSH 0.2.1-rc.2 各完成两轮对话——①调用 `bacmap_create_plan` 并报告 `plan_id/version/state`；②人在 CLI `plan confirm` 确认该确切版本后，调用 `bacmap_get_plan` 与 `bacmap_task_status` 读回 `submitted` 与 task ID。三端全部通过（DSH 需补丁**已有** `llm-pi-ai` 条目，新增第二个 `dsh-llm-pi-ai` 会因 `amazon-bedrock` 重复声明而失败）。结论：ADR-21 的“三个 Harness 完成真实对话联调”条件已满足，内置会话助手**具备移除条件**，按既定计划仍在 v1.6 移除（本版不删代码，避免与 API/事件工作同批发布）。复现脚本 `dev/harness-e2e.sh`（本地、不入库、密钥仅经环境变量）。验证记录见 `docs/harnesses*.md` §5。无代码变更，测试基线 1546 passed 不变 | 用户裁定（用 zhipu 编码套餐凭证）+ 实测 |
| v1.6.0 | 2026-10-25 | **ADR-21 落地：内置会话助手移除（TUI 改为任务台）**。v1.5.3 已实测三端 Harness 完成真实对话闭环，本版按计划删除内置助手：①删除 `bacmap.agent.session`（AgentSession/AnalysisPlan/PlannedTask/build_read_tools）、`bacmap.interfaces.assistant`（build_session/execute_plan/format_plan）、`agent/skills/assistant/SKILL.md` 与 `agent/roles/assistant.role.yaml`（MCP prompts 由 7 个角色变为 6 个）；②CLI 删除 `ask`/`chat`（`bacmap <cmd>` 现为 `{mcp,web,tui,console,overview,task,plan,sample,search}`）；③Web 删除 `/assistant` 页与模板，导航改为 任务/计划/系统/样本；④**TUI 重写为任务台**：保留状态头、任务/样本侧栏、leader 和弦、签批两步确认、任务失败回显、`/result`、`/search`、`/analyze`、`/curate`；删除对话流、思考流、计划确认、`Ctrl+F`/`Ctrl+T`、`/new`、`/model` 会话语义；输入框只接受斜杠命令，自然语言给出"请用外部 Harness"提示。顺带修复真实缺陷：**Input 会吞掉 leader 和弦的可打印字符**（`a`/`t` 等在输入框聚焦时无效），新增 `_CommandInput` 在 leader 态把按键交回 App，并加回归测试。⑤**任务内智能体保留**（解读、sandbox_run/sandbox_shell 仍由 pydantic-ai 驱动，ADR-08/11 不变）。⑥**ADR-13 按文件迁移补齐**：`data/bacmap.sqlite`（菌株元数据 + 检验结果）、`data/knowledge.sqlite`（知识库 + FTS 触发器）纳入清单；**菌株基因型索引实际与 GOM 同库**（`dbos_engine`/`tools.services` 均在 `gom.sqlite` 上打开），故作为 `GOM_MIGRATIONS` 版本 2 而非 data 库；DDL 单一来源仍在各 store 模块，`store/schema.py` 只做文件级汇总（延迟导入避免环）。⑦证据与文档：`docs/usage*.md` 重写 §2/§3/§4（对话→外部 Harness、计划确认、TUI 任务台）、`docs/installation*.md` 验证步骤改 `bacmap overview`、README 命令表删 `ask/chat`、`docs/harnesses*.md` 更新实测版本；`dev/harness-e2e.sh` 保留为本地复现脚本（不入库）。**测试基线调整**：1546 之后，本版按 ADR-21 删除内置助手相关测试（`test_agent_session.py`、`test_assistant_deprecation.py`、TUI 对话/思考/计划、CLI ask/chat、Web assistant 共约 90 项），新增任务台/移除断言/按文件迁移测试；基线由 1546 调整为 **1500**（**功能删除导致的合法调整，非"删测试求通过"**，已同步 AGENTS.md 规则 7 的说明） | 用户裁定（继续 v1.6）+ v1.5.3 Harness 实测 + 实施验证 |
| v1.6.1 | 2026-10-25 | **v1.7 四项收尾：助手专属代码清理、能力协商工具、Hermes 新版复验、ACP 决策**。①**清理仅被旧助手使用的死代码**：`interfaces/llm gateway` 删除 `run_agent*`/`structured_async`/工具智能体工厂/流式解析（550→203 行），删除 `agent/intent.py`（意图分类，ADR-21 已判定可去）、`agent/sandbox/tool.py`（`sandbox_run`/`sandbox_shell` 的 pydantic-ai 工具壳——生产不可达；沙箱执行器 `SandboxExecutor` 与访问面 `access.py` 保留，mine 任务仍用它）、`agent/llm/tools.py`、CLI `_stream_respond`；对应测试同步删除，新增"模块/方法已移除"回归断言。②**新增 MCP `bacmap_capabilities`**（read/D0，read-only 模式亦可用）：返回服务版本、Profile 与数据级别上限、可计划任务类型、推荐写入路径、长任务机制，以及 **`tasks_extension: unsupported_by_sdk`**。③**MCP Tasks 扩展状态**：Python SDK 最新仍为 2.3.0，未实现 `io.modelcontextprotocol/tasks`（其 docstring 仅以 `tasks/get` 举例）；bacmap 继续以显式任务句柄实现长任务，语义对齐扩展，SDK 支持后再迁移——结论写入 capabilities 与证据。④**Hermes 0.17.0+52045 复验通过**：需要两个上游变通——首次启动设 `CMAKE_POLICY_VERSION_MINIMUM=3.5`（python-olm 3.2.16 的 cmake 下限），以及 `hermes auth add zai` 写入其隔离运行时自己的凭据库（环境变量不再生效）；已写入 `docs/harnesses*.md`。⑤**ACP 嵌入式 Runtime 决策（可选，暂不实现）**：ACP 是"编辑器驱动智能体"的对话协议，实现它需要重新引入对话面与工具层，与 ADR-21（对话外置）及本版刚清理的死代码方向相反；且当前无具体消费者（编辑器可经 MCP 直接接 bacmap）。记录 ACP Python SDK 0.12.1 可用、不加入依赖；出现具体编辑器/远程需求时再以"薄适配 `agent.llm` + 应用服务、不重建 TUI/Web 对话"为前提立项。测试基线 1500 → 1489（净删除死代码测试，新增能力协商/移除断言，理由同 v1.6.0） | 用户裁定（继续 v1.7 四项）+ 实施验证 + Hermes 实测 |
| v1.7.0 | 2026-10-26 | **P0 数据入口：新增第五类任务 `record`（ADR-06 修订）**。背景：元数据/化验结果/文献知识库此前只有注册表 write 工具或 store 方法，CLI/Web/MCP 都没有入口——`curate` 要求元数据完整、`write` 的引用门要求已审核条目，两条主线实际卡在数据入口（v1.6 移除助手后更明显）。按 ADR-07「写操作只经任务层」，新增 `RECORD` 闭集类型（`tasks/records.py`）：①`metadata`（字段白名单 = store 已知列，额外键拒绝）；②`lab_result`；③`knowledge_import`（只入暂存，`approved_by` 为空）；④`knowledge_approve`（人审后引用门才认可）。参数在**提交入口**用判别联合校验；引擎 `submit` 拒绝非法载荷；工作流单步写入对应 store，异常转成 `FAILED` + 可读消息（不再只剩裸 `workflow ERROR`）。入口：CLI `bacmap record metadata|lab|knowledge-import|knowledge-approve`，Web `/records`（三个表单 + 审核，cookie 模式带 CSRF）。record 任务**不进计划**（`PlanService` 仍只收 analyze/curate），**不经 MCP 暴露**（D4 写，ADR-16）。顺带修复 `StrainMetadataService`/`LabResultService` 先连接后建目录的顺序缺陷（父目录不存在时 `unable to open database file`）。测试基线 1489 → 1510（+21：模型/工作流/CLI/Web），四绿全过 | 用户裁定（按 P0 数据入口顺序）+ 实施验证 |
| v1.7.1 | 2026-10-26 | **证据可见性（P0 第二项）**：运行记录与 GOM 此前只有内部工具能读。新增只读入口：①CLI `bacmap run ls|show|compare`、`bacmap gom ls|show`；②`/api/v1/runs`、`/runs/{id}`、`/runs/{id}/compare?other=`、`/gom/objects`、`/gom/objects/{id}?version=`；③Web **运行**（列表/详情/来源比较表单）与 **GOM**（最新版本列表 + 载荷查看）页面。运行比较直接复用 ADR-18 的 `compare_runs`（参数/数据库/工具/输入/工作流逐字段归因），不新造判定。GOM 列表只给载荷键名，全文在详情页（避免一次渲染大对象）。测试基线 1510 → 1517 | 用户裁定（按 P0 顺序）+ 实施验证 |
| v1.7.2 | 2026-10-26 | **开放路径入计划 + 运维命令 + 文档站补全**。①**计划类型扩到四类**：`PlannableTask` 增加 `mine`（objective、script ≤20k、绝对 input_paths、sandbox_image、input_data_class D2–D4）与 `write`（objective、draft ≤40k、known_citations）；`MineParams.script`/`WriteParams.draft` **全文进入计划哈希**，确认页展示全文——所见即所执行；`mine` 的输入文件/目录在建计划时记录指纹（文件取大小+mtime，目录递归），确认时复核，变化即冲突。MCP `bacmap_create_plan` 相应接受四类（描述已更新），`bacmap_capabilities.plannable_task_types` 同步。安全语义不变：执行仍在无网络沙箱内，产物过挖掘门 + 签字；record 类仍不可计划、不经 MCP。②**运维命令**：`bacmap doctor`（目录可写/库版本/沙箱后端/LLM/磁盘/外部工具，fail→退出码 1）、`bacmap backup --out [--with-results]`（配置 + 全部 SQLite 用 backup API 取一致快照 + 运行清单，zip）、`bacmap restore --from [--force]`（拒绝非空目录、zip-slip 防护、逐库 integrity_check）、`bacmap events prune --days N`（事件保留期）；`EventLog.prune` 实现。③**文档站补全**：新增双语文档 `docs/operations*.md`（体检/备份/恢复/迁移/升级清单/运行隔离），mkdocs 导航与 README 文档索引更新，usage 增补"运行记录与 GOM""开放路径计划""运维"入口。测试基线 1517 → 1529 | 用户裁定（继续 P1 并提升文档到可发布）+ 实施验证 |
| v1.8.0 | 2026-10-26 | **身份模型（ADR-22 方向）与登记冲突修复（I1）**。背景：一株菌可多次测序（不同平台/批次/传代），每次数据与结果必须独立留证；当前 sample 把"菌株/数据集/结果目录"压成一个键，导致同名不同文件被静默复用（分析跑旧文件）、同 ID 重跑覆盖报告、多平台/传代无法表达。用户裁定：①传代采用 **每代一个 isolate + lineage_id + passage**；②P2（run 级结果目录）落地后**立即删除**旧扁平目录；③存储优化（冗余中间产物/冷归档）暂缓并记录（实测 8 株 results 149 MB，单株约 19 MB，其中 `spades.fasta`+`contigs.gfa` 约 10 MB 纯冗余）。**本版落地 I1 第一片**：`samples.tsv` 升级 v3（`sample` 列语义 = dataset id，新增 `isolate`/`platform`/`checksum`；v2 自动升级）；命名约定 `<isolate>__<platform>[__<date>]` 自动解析；登记同名时**仅内容哈希一致才幂等**，路径或内容不同立即抛错并给出改名建议（FASTA 单文件、FASTQ R1+R2 联合哈希），消除"静默分析旧文件"。剩余：I2 run 级结果目录（引擎已支持 `--config workdir` 整体重定向，无需改 10 个 .smk）、I3 isolate 级队列/特征库代表运行策略、`isolates` 表与 lineage/passage 命令。测试基线 1529 → 1537 | 用户裁定（P1 暂缓、P2 方案 A、P3 重新规划）+ 实施验证 |
| v1.8.1 | 2026-10-26 | **P2 方案 A 落地：run 级结果目录**。物理布局改为 `results/runs/<task_id>/<sample>/...`（一次执行的全部产物，永不覆盖；队列产物 `snp/`、`cgmlst/` 同属该 run）。`results/<sample>`、`results/snp`、`results/cgmlst` 为指向**最新运行**的相对符号链接——视图、报告脚本、工具与测试无需改路径即拿到"最新结果"，历史运行完整保留。实现仅改引擎：`_run_snakemake` 以 `--config workdir=results/runs/<task_id>` 整体重定向（`Snakefile` 的 `WORKDIR = PROJECT_ROOT / config["workdir"]`），targets 改为 run 目录；成功后原子重链。新增 `bacmap results migrate [--dry-run]`：旧扁平 `results/<sample>/` 搬入 `runs/legacy-<sample>/` 后**立即替换为链接**（用户裁定：不留兼容副本）。视图/工具/GOM 入库继续按扁平路径读取（跟随链接），因此本次无需改动 29 个测试夹具与报告脚本。风险：若 `<sample>` 已是真实目录而未迁移，重链会拒绝并提示先迁移（防覆盖）。测试基线 1537 → 1545 | 用户裁定（P2 方案 A，旧目录立即删除）+ 实施验证 |
| v1.8.2 | 2026-10-26 | **I3 第一片：isolate 注册表与传代谱系**。新增 `isolates` 表（`data/bacmap.sqlite` 迁移 2：`isolate_id`/`lineage_id`/`passage`）与 `IsolateService`；`samples.tsv` 登记后自动同步 isolate（幂等，显式 lineage/passage 不被覆盖）。命名 `EVO-001-P037` 自动解析为 `lineage=EVO-001, passage=37`；普通株不带谱系。新增 CLI `bacmap isolate ls|show [--json]`。**剩余 I3**：curate 按 isolate 选"代表运行"（避免同株多测重复计入特征库）、队列按 isolate/lineage 聚合、`isolate create/update` 显式维护 lineage。测试基线 1545 → 1552 | 用户裁定（继续 I3）+ 实施验证 |
| v1.8.3 | 2026-10-26 | **I3 第二片：curate 按 isolate 选代表运行**。`build_candidate` 先按 `isolate` 分组（来自 `samples.tsv` v3，缺失时回落 dataset），同一 isolate 的多个 dataset 只纳入一次：默认取**最新分析**（summary mtime，稳定 tie-break），或用 scope `{"representative_dataset": {"<isolate>": "<dataset>"}}` 显式指定；结果写入 `representative_runs`（dataset、summary、reason）与 `superseded`（未选中的 dataset 及原因），显式指定不存在时记入 `excluded`（`representative_dataset_missing`）。`scope.strains` 同时接受 dataset 与 isolate；元数据按 isolate 查找（回退 dataset），并修正默认元数据库为 `data/bacmap.sqlite`。测试基线 1552 → 1556 | 用户裁定（继续 curate 代表运行）+ 实施验证 |
| v1.8.4 | 2026-10-26 | **面向普通用户：自然语言数据管理 + 教程重定位**。①新增 MCP `bacmap_record_data`（仅 `local-trusted`，D4 Profile）：智能体可经任务层提交元数据/化验/知识库导入与审核（复用 `record` 任务与校验），云 Profile 不暴露；这让“把菌株信息告诉智能体”成为真实路径。②教程整体重写为**智能体优先**（中英各约 180 行）：以自然语言对话贯穿安装、首次分析、追问、数据管理、挖掘、报告与边界；CLI 仅在“兜底工具”一节出现并链接参考文档，回应“普通用户不想记生信命令”的定位。测试基线 1556 → 1559 | 用户反馈（教程应发挥 LLM/智能体，减少 CLI 篇幅）+ 实施验证 |
| v1.8.5 | 2026-10-26 | **自然语言排障**：①MCP `bacmap_task_status` 在低于 D2 的 Profile 下不再只返回空白消息——新增**脱敏 `failure` 块**（故障类别/建议/修复命令，不含样本 ID 或路径原文），让云端智能体也能协助诊断；`failure_diagnostics` 增补 `sandbox_unavailable` 模式（Apptainer/Podman 缺失）。②教程（中英）新增“出问题时，先跟它说”一节：失败任务、沙箱缺失、路径错误、dataset 冲突、确认冲突、数据分级拦截、卡住与日志查看的对话式处置，并明确“智能体诊断/提议，不越权执行或签字”。测试基线 1559 → 1562 | 用户反馈（使用中的问题也应用自然语言交给 LLM）+ 实施验证 |
| v1.9.0 | 2026-10-26 | **计划确认的三种便捷通道（A→B→C，用户裁定）**，解决"在 Hermes 提计划、却要切终端确认"的体验问题。A：计划返回带 `confirm_url`（`BACMAP_WEB_URL`，默认 `http://127.0.0.1:8800`）→ 点开 Web 计划页确认；B：新增 MCP `bacmap_confirm_plan_locally`（仅 stdio）在本机弹系统对话框（zenity/kdialog），**人的点击**即确认事实，审计 `actor=local-dialog`；无图形环境时回退返回 `confirm_url`。C：新增 `[plans.auto_confirm]`（默认关闭）：仅 analyze、无脚本、样本数 ≤ `max_samples` 的低风险计划可自动确认，审计 `actor=policy:auto-confirm`；mine/write/curate 永不自动确认。共同不变量：绑定 `(plan_id, version, plan_hash)`、一次性、修订即失效、模型无法自证确认。教程 §3.4 改为"不用离开对话"，配置文档新增确认策略说明。测试基线 1562 → 1568 | 用户裁定（A/B/C 顺序实现）+ 实施验证 |
| v1.9.1 | 2026-10-27 | **代码巡检（R1–R7）修复**：①`results migrate` 目标 run 目录已存在时不再 `rmtree`（会删既有运行数据），改为递增目录、绝不删除；②旧版 samples.tsv 行缺 `checksum` 时按记录路径重算哈希，同 ID 异内容不再漏检；③`[plans.auto_confirm] max_samples` 配置非法时安全回退为"需人工确认"而非抛错中断；④全仓 ruff/mypy/contracts 与 MCP/计划/记录/证据视图/CLI 复核无新问题。连续 3 轮无新问题，按用户停止条件结束本轮巡检（范围见 `dev/code-review-log.md`，未声称 100 轮全覆盖）。测试基线 1568 → 1571 | 用户要求（100 轮巡检、连续 3 轮无新问题停止）+ 实施验证 |
| v1.9.2 | 2026-10-27 | **代码巡检 20 轮（R1–R20）修复**。①**结果布局**：`link_run_results` 在建立最新别名前自动迁移遗留实体目录（样本 + 旧 `results/snp`/`cgmlst`），不再因 `_link` 拒绝覆盖真实目录而把**已成功的分析标成失败**；`results migrate` 同步覆盖队列目录，覆盖 v1.8.1 "重链拒绝并提示先迁移"的风险条款。②**身份/输入**：sample id 白名单拒绝 `.`/`..`，目录登记对非法 dataset id 跳过并给原因；`_fastqs` 的相对 R1/R2 改按 BACMAP_HOME 解析（与 Snakefile `PROJECT_ROOT` 一致），修复证据链 input_files 漏记。③**确认与计划**：C 预授权只接受**非空已登记 samples**（目录直入不再以 0 样本绕过 `max_samples`）；MCP `bacmap_get_plan`/`bacmap_revise_plan` 仅限创建该计划的客户端（防跨 Harness 掉包）。④**写入与审计**：`write` 的 `known_citations=[]` 按契约回退已审核知识库（此前默认值使成稿必被引用门拒绝）；知识库审核一次性，后审不得覆盖原审核人；数据集内容去重时数据级别只升不降（D4 不会因先登记为 D3 被降级）。⑤**接口健壮性**：Web 审批已终态任务返回 409 而非 500；`scope` 必须是 JSON 对象（Web/CLI）；`safe_next` 拒绝 `/\` 开放重定向绕过与控制字符；analyze 输入登记/mine 沙箱准备异常落成可读 FAILED 而非 `workflow ERROR`；视图与 curate 只认同名 summary（遗留旧名文件不再产生重复/错误样本）；运行记录补写 `ingested_at`；显式代表 isolate 不存在时记入 `excluded`。⑥`dev/code-review-log.md` 记录 20 轮范围与仍未覆盖项。测试基线 1571 → 1606 | 用户要求（20 轮巡检、测试后修复、同步文档）+ 实施验证 |
| v1.9.3 | 2026-10-27 | **并发分析的 run 级读隔离 + DBOS 检查点备份**。①`analyze_workflow` 在流水线成功后解析本次运行的物理目录 `results/runs/<task_id>/`，summary 读取、分析结论门、报告生成、逐样本 cgMLST 谱与队列汇总入库全部只读该目录；`_load_summary`/`_run_results_base` 仅在运行目录不存在时回落旧扁平布局（兼容测试夹具与升级前遗留任务），运行目录存在但缺产物时按"本次运行无结果"处理，绝不跟随可能已被并发任务重链的"最新运行"别名。报告脚本新增内部 `--results-dir`（MCP 工具面不暴露），报告写入本次运行目录。②`bacmap backup` 纳入 `dbos.sqlite`（工作流/步骤检查点）：此前备份了任务表却没有 DBOS 系统库，恢复到新机器后运行中任务无法续跑；operations 文档同步。关闭 v1.9.2 记录的"同 dataset 并发分析可能读到对方结果"遗留项。测试基线 1606 → 1610 | 用户要求（继续修改）+ 实施验证 |
| v1.10.0 | 2026-11-02 | **Research Workbench P1（顶层研究/创作层第一片）**：在现有 Snakemake/DBOS/GOM/ToolSpec/MCP/run 证据基座之上新增 `research/` 模块与独立 `research.sqlite`，不改 GOM 的 isolate/dataset/run 语义、不新增 TaskType。P1 实现确定性 AMR 关联薄链路：从既有 `run_id` 读取 `strain_amr_genes` 与 `lab_results`，生成 2×2 表、OR/95% CI、Fisher 精确检验与诊断，写出 `figure.svg`/`report.md`/`manuscript.md`，并记录 session/stat/artifact/ledger。新增治理 Profile `open-test`（产物 `TEST/UNVERIFIED`）与 `research`/`publication`（`REVIEW REQUIRED`），与 MCP 数据 Profile 正交；新增 `bacmap research` CLI、Web `/research`、`/api/v1/research` 与只读 MCP 工具（D2）。同时落地 P2 核心对象：Study/Cohort/AnalysisPlan/Claim/evidence_edges，含 Cohort/Plan 冻结哈希、Claim 最低等级/措辞门、冻结计划执行 P1 AMR 配方、对象列表/账本 API、L0 AMR 基准和 Web study 页面；P2 的完整科研配方、L1–L3 科学基准、自动探索与投稿包尚未实现，范围见 `dev/next-phase-research-workbench-plan.md`。测试基线 1610 → 1632 | 用户要求按设计报告推进 + 实施验证 |
| v1.10.1 | 2026-11-03 | **P2 真实数据科学基准与统计评审补强**：在不改变 v1.10.0 治理/对象语义的前提下，为 P2 增加可复现的真实数据验证层。①统计：新增 Benjamini–Hochberg FDR 校正与 Mantel–Haenszel 分层合并 OR（Greenland–Robins 95% CI；稀疏格子诊断），用于多重靶点与谱系/来源分层；②基准：L1 使用 BV-BRC *K. pneumoniae*/meropenem 公开实验室 AST + beta-lactamase 快照（998 基因组、965 个二分类可分析、方向先验、BH q、Intermediate 计数），L2 使用 OSF n78q3 暴发上下文/colistin 数据生成表型覆盖与来源构成摘要；③完整性：每个快照带 `manifest.json`（SHA-256 + 最小行数），`verify` 对替换/截断返回 `ok=false`；④反例：保留 CTX-M 的未校正负相关作为混杂示例，保留 OSF 原始 GWAS 阴性结果，禁止在管线中改写为阳性/保护机制；⑤接口：`bacmap research benchmark`、`/api/v1/research/benchmarks/{bvbrc-amr,osf-cohort,verify}`；⑥P2 Experiment 账本（success/failed/negative/deviated，绑定冻结计划哈希）与 `publication-readiness` G0–G3（冻结来源/Claim 门/D0–D2/可复现执行），过门仍需人工评审；⑦CLI 增加 Study/Cohort/Plan/Claim/Experiment/Publication 全对象生命周期。真实数据仅存于本地 `dev/benchmark-data/`（gitignored），不随仓库分发；基准仍是观察性 L1/L2，不是因果/机制/传播金标准。测试基线 1632 → 1649 | 用户要求获取高质量公共文献与数据 + 统计评审 + 实施验证 |
| v1.10.2 | 2026-11-03 | **P2 收尾 + 暴发事件挖掘 + 真实队列敏感性 + P3 第一片**：①P2 Web 表单补齐 Study/Cohort/Plan/Experiment/Claim 创建、冻结、审核与 G0–G3 展示；②新增 `research/outbreak.py`：按已记录地点 + 日期精度聚类，区分聚集/散在与未知日期，BH 校正分类关联（clustered/source/lineage）；明确不推断传播方向，OSF n78q3 实际得到 71 个上下文聚类、145 聚集/31 散在；③真实队列敏感性：L1 BV-BRC 基准加入 Mantel–Haenszel 分层、留一范围与 E-value，KPC crude 113.7→MH 33.9、NDM 28.0→7.87、OXA-48 4.03→2.48、CTX-M 0.70→0.71；④P3 第一片：`research/discovery.py` 仅接受 screening 数据，按预算/最小 n/FDR 排序候选并记录停止原因，拒绝确认性输入，不创建 Claim；CLI/API 增加 `outbreak`/`sensitivity`/`explore`。真实数据仍只在本地 dev/benchmark-data；观察性基准不构成因果/传播真值。测试基线 1649 → 1665 | 用户要求完成 P2 收尾、暴发溯源/散在事件挖掘、真实队列敏感性并开始 P3 + 实施验证 |
| v1.10.3 | 2026-11-03 | **开发调试模式 `BACMAP_DEBUG=1`（治理放宽，数据红线不变）**：为本地功能测试提供显式开关。开启后：①Web 免鉴权/免 CSRF（允许非回环绑定但打印警告）；②计划创建/修订自动确认并提交；③任务进入 awaiting_approval 时自动以 `debug:auto-approve` 签名通过；④四道门（analysis_claims/baseline_release/mining/citation）返回 debug pass；⑤MCP Profile 上限统一放宽到 D4，`local-trusted` 无需 config 开关；⑥Research Claim 等级/措辞门与发表门 G0–G3 放行；⑦沙箱无 Apptainer/Podman 时回退 direct。硬边界：D3/D4 仍不得发往 cloud LLM 端点（ADR-16）；不设置该变量时所有控制保持 fail-closed。所有入口打印醒目 DEBUG 警告；新增 13 项测试覆盖放宽面与默认拒绝。测试基线 1665 → 1678 | 用户要求开发时提供 debug 模式 + 实施验证 |
| v1.10.4 | 2026-11-04 | **计划预授权策略放宽（ADR-21/v1.9.0 修订）**：用户裁定默认"人工点击确认"阻碍智能体自动迭代，允许管理员显式配置自动确认范围。①`[plans.auto_confirm]` 新增 `task_types`（analyze/curate/mine/write）、`max_tasks`、`allow_directory_ingestion`、`allow_scripts`、`allow_drafts`；②默认语义与 v1.9 完全兼容（仅已登记样本的 analyze，无目录/脚本）；③`mine` 必须 `task_types` 包含 mine 且 `allow_scripts=true`，`write` 必须含 write 且 `allow_drafts=true`；目录摄入必须显式放开；④配置非法或任一任务不满足策略 fail-closed 回到人工确认；⑤自动确认发生在服务端并审计 `actor=policy:auto-confirm`，模型/Harness 仍不能自证确认；⑥计划**修订**同样应用预授权，支持自动重试/迭代；⑦任务门不消失：curate 发布、mine 产物签字、write 导出、分析结论复核仍可进入 awaiting_approval。推翻 v1.9.0"mine/write/curate 永不自动确认"的绝对措辞；不改变 ADR-16 数据红线与 ADR-21"确认事实由服务端认定"的原则。测试基线 1684 → 1689 | 用户裁定（支持 AI 全自动迭代，至少允许自动确认）+ 实施验证 |
| v1.10.5 | 2026-11-04 | **Debug 模式支持配置文件开关**：`debug_mode()` 新增读取 `$BACMAP_HOME/config.toml` 的 `[debug] enabled=true`，无需每个命令前缀 `BACMAP_DEBUG=1`。优先级为显式环境变量 > 配置文件：`BACMAP_DEBUG=0` 可临时关闭配置开启的 debug；配置缺失/解析错误/非布尔 true 均视为关闭。`bacmap doctor` 对配置开启同样输出 `debug=warn`；自动审批签名改为 `DEBUG_MODE`，注释不再误导为仅环境变量。放宽面与硬边界不变：仍不放宽 D3/D4→cloud（ADR-16），生产不得开启。测试基线 1689 → 1693 | 用户要求 debug 模式可写入配置文件 + 实施验证 |
| v1.10.6 | 2026-11-04 | **配置模板与配置路径分层（ADR-03 修订）**：新增仓库根目录模板 `config.example.toml` 并纳入发行包；新增 CLI `bacmap config init|path`（`--user` 写 XDG、`--project` 写当前目录、默认写 `$BACMAP_HOME`）。配置解析顺序改为：`BACMAP_CONFIG` 显式路径 > 命令行/模块传入 home 的 `config.toml` > `$XDG_CONFIG_HOME/bacmap/config.toml`（默认 `~/.config/bacmap/config.toml`）> 内置默认值。源码检出中的项目根 `config.toml` 被 `.gitignore` 忽略，且**不会被自动发现**，必须显式 `BACMAP_CONFIG="$PWD/config.toml"`，保持“路径不由源码位置推导”的原则。pip/conda 安装可用 `bacmap config init --user` 把配置与数据分离。所有原直接读取 `$BACMAP_HOME/config.toml` 的路径（LLM、MCP Profile、auto-confirm、debug、备份）统一改经 `config_path()`；备份会包含实际生效的外部配置。测试基线 1693 → 1703 | 用户要求提供配置模板、pixi 项目本地配置不入库、conda/pip 使用用户配置目录 + 实施验证 |
| v1.10.7 | 2026-11-04 | **外部工具依赖升级（gside/gspec/gmlst/gseek）**：pixi PyPI 依赖从 gside 0.1.4、gspec 0.5.6、gmlst 0.5.5 升级到 **gside 0.2.2、gspec 0.6.8、gmlst 0.6.1**，并显式加入 **gseek 0.10.4**（gside 0.2+ 的默认引擎依赖；gspec/gmlst 的可选 gseek 引擎同用）。接口复核：`gside species --mode/-f/-o`、`gspec screen/typing --db/-f/-o/-D`、`gmlst typing cgmlst -s/--format/-o`、`gmlst visual matrix --input/--output/--format` 均保持 bacmap 适配器所需签名。适配 gspec 0.6 的库重命名：`ecoli_dec→eco_dec`、`lm_doumith→lmo_sero`（registry、DEC 专用步骤、routing、测试与文档同步；历史冻结记录保留旧名）；同时补 Listeria MLST 声明 `lmonocytogenes_1`，未声明 scheme 的物种不再静默回退 salmonella_2，而是输出 scheme=none/ST=N/A。真实冒烟：本地 E. coli 组装经完整 analyze 成功（gside 0.2.2 → Escherichia_coli/high；gmlst 0.6.1 → ecoli_1 ST795；gspec 0.6.8 eco_dec → EPEC_atypical/high；ecoh 如实 no_scheme；analysis gate pass）。注意 gspec 0.6.7 起部分 provider 快照不再随 wheel 捆绑，需安装期 `gspec db fetch`。测试基线 1703 → 1703（无增量）。 | 用户要求升级外部依赖到最新 + CLI/解析器/单株冒烟验证 |
| v1.10.8 | 2026-11-07 | **物种→工具参考数据覆盖层（`tool_selection.yaml`）**：`pathogens.yaml` 保持包内默认值。新增 `$BACMAP_HOME/config/tool_selection.yaml`（`bacmap.tool_selection/1`），按工具分节：`gspec`（`mode`/`databases`）与 `gmlst`（`mode`/`modes`/`schemes`），支持 `replace`/`extend` 与物种级/单样本覆盖（优先级 sample > species > registry）。旧 `db_selection.yaml`（`bacmap.db_selection/1`）自动翻译为 gspec-only 并告警。新增 `core/tool_selection.py` 与 `core/tool_selection_validate.py`；`bacmap selection options|select|show|validate` CLI（`bacmap db` 保留为 gspec-only 别名）；只读 MCP 工具 `bio_tool_selection_options`（L1/READ/D0）。工作流在 DAG 解析期合并覆盖层：gspec 库（gene/cluster 分流）、gmlst MLST/cgMLST scheme、scheme-free tgMLST，以及 VPA `vpa_ok` 血清型回填。运行记录保存 `tool_selection_effective`/`tool_selection_sha256`。测试基线 1703 → 1761；ruff/mypy/contracts/docs-build 全绿。 | 用户裁定（用户自选物种→工具参考数据；gmlst 与 gspec 同一需求）+ 实施验证 |
| v1.10.9 | 2026-11-07 | **研究请求提案（Agent → 人）**：新增 MCP `bacmap_research_request`/`bacmap_research_requests`（D2+，local-trusted）。提案只写 `research.sqlite` 的草案请求，不创建 Study/Cohort/Plan、不执行分析；人工在 Web“研究请求收件箱”确认后才创建对象/session。ADR-07/12 的执行边界不变：MCP 不获得分析执行或对象直写权。CLI 提供同构 `research request` 兜底。测试基线 1824 → 1831。 | 用户要求自然语言下达 research 指令 + Web 作为主审核界面 |
| v1.10.10 | 2026-11-08 | **工作流面向全病原注册表泛化 + 校验/报告按物种路由**：①删除 `vpara.smk` 与打包私有库链路（`build_gspec_db.py`、`refs/vpara_virulence.fasta`、部署期建库）——VPA 毒力标记（tdh/trh/tlh）改用官方 gspec catalog `vpa_vf` 库，O/K 血清型用 `vpa_ok`（v1.4.9 的私有库实现被官方库取代，历史记录保留），registry VPA 默认库改为 `[vpa_vf, vpa_ok, vpa_pai]`；②删除 ECO ecoh 占位规则——O/H 能力状态/表型统一出自 `gspec/typing.json`（`ecoh_serotype_summary` 归一），不再逐菌占位文件；VPA 血清型 unavailable 语义由 collect_summary 按物种生成，`routing.report_inputs` 移除逐菌专用输入；③`run_gspec_typing` 对 no_scheme 的 gene 库保留 screen 基因命中（gspec ≥0.10 JSON 无 genes 键，从 hits/TSV 归一）；④Deterministic Verifier 按物种路由：MLST 期望位点取自 gmlst TSV 的 SCHEME 列（已登记方案用其位点表，未登记方案按实际位点全量校验，绝不套用别种位点表），serotype 尊重 `sistr_status=not_applicable`（非沙门菌不再假阴性）；⑤HTML 报告修复：基本信息"物种判定"读 gside `species` 键（旧 `verdict` 键兼容）、Contigs 数列索引、MLST alleles 剔除元列。ADR-20 原则不变且更彻底：种以下判定全部经 registry + 官方 gspec 库路由，无逐菌专用 smk 规则。真实单株验证：VPA 组装 → ST1762、tlh⁺/tdh⁻/trh⁻（vpa_vf）、O3:KUT（vpa_ok，O high/K low）、Verifier 四项全过。 | 用户裁定（vpara.smk 已无效；pipeline 从 SAL/ECO/VPA/SHI 四菌扩展为常见病原菌）+ 实施验证 |
| v1.10.11 | 2026-11-09 | **P4 高级统计外部化（ADR-22）+ 研究任务类型（ADR-23）**：①新增 `TaskType.RESEARCH`（第六任务类型）与类型化 `ResearchParams`（`analysis=session|advstats`），经计划确认后执行——session 走 P1 确定性 AMR 关联；advstats 由 bacmap 从类型化 `AnalysisSpec` **确定性渲染 R 脚本**（glmer/WeightIt+survey/MatchIt/survfit+survdiff/coxph），在固定镜像 `docker://bacmap-stats:r45`（`docker/stats/` 构建资产）沙箱内拟合并归一为 `bacmap.advstats_result/1`；脚本非 agent 编写 → 计划确认即授权、无挖掘门；spec/脚本/输出 SHA-256 入 research ledger，数据表零拷贝登记（D2）并进入计划输入指纹；②`PlannableTask`/MCP `plannable_task_types`/`[plans.auto_confirm] task_types` 同步纳入 research；③确定性统计另增样本量/把握度（`stats power`，两比例正态近似）与外部验证（`stats validate`，Woolf Q）及 MCP `bacmap_research_power`；④新增 ADR-22/ADR-23（冻结）。主环境不新增统计模型依赖。 | 用户裁定（高级统计选容器外部化；统一新增 research 计划类型）+ 实施验证 |
| v1.10.12 | 2026-11-09 | **长读/混合组装入口（PLAN #4，0.1.5）**：samples.tsv 新增 `longread` 列（位于 R2 与 assembly 之间；旧表自动升级并保持行对齐）；按输入形态路由——纯长读 → flye（ONT R10.4.1 SUP 默认 `--nano-hq`，旧 R9.4 可配 `ont_mode: raw`；PacBio HiFi → `--pacbio-hifi`；flye 2.9+ 自动估计基因组大小，默认不传 `--genome-size`），短读+长读 → unicycler 混合组装，`platform=trycycler` → trycycler 高级路径（需 R1/R2 + longread；trycycler conda 包要求 Python <3.11，未随默认环境安装）；`_scan_unpaired_longreads` 在 `--fastq-dir` 登记时自动识别未配对且中位读长 ≥1kb 的长读并探测平台；pixi conda 依赖新增 flye/unicycler。数据红线与写路径不变（长读输入仍经任务登记）。测试基线 1989 → 2000（+11）。 | 用户裁定（0.1.5 开发长读/混合组装规则；ONT R10.4.1 SUP 用 --nano-hq；不强制 genome-size）+ 实施验证 |
| v1.10.13 | 2026-11-09 | **Web 控制台重设计（Vue 3 SPA，ADR-01/ADR-14 解释）**：默认入口改为 `/console/` 的 Vue 3 + Vite + TypeScript 控制台，`/` 重定向；原 Jinja 任务台保留 `/legacy`。**ADR-01 不引入运行时 Node**：Node 只在独立 pixi `web` 环境构建期使用，产物 `src/bacmap/interfaces/web/static/console/` 随仓库提交并由 FastAPI 托管；`pixi install` 默认环境不含 Node。**ADR-14 Web UI 实现可替换**：仍是 FastAPI 同源、cookie/bearer 鉴权与 CSRF 不变；任务提交/审批/记录新增 JSON 入口（`POST /api/v1/tasks`、`/tasks/{id}/approve`、`/records/{kind}`、`GET /overview`、`GET /search`），提交者由服务端固定为 `web`。控制台覆盖仪表盘（KPI/7 天趋势/状态环图/待审批）、任务、计划确认、运行记录、数据记录、系统概览与样本检索；ECharts 按需加载、零 CDN/webfont、无 3D。CI 新增 web job 重建并校验提交产物。测试基线 2000 → 2006（+6）。 | 用户裁定（0.2.0 Web 前端重新设计：Vue 3 + Vite SPA、暗色 Linear 风格、核心任务台优先、ECharts/D3 图表）+ 实施验证 |
| v1.10.14 | 2026-11-09 | **细菌基因组注释落地（ADR-20 修订）**：`workflow/rules/annotation.smk` 由占位改为真实流程——组装后先跑 QUAST（`assembly_qc_quast`，输出 `assembly/quast/report.tsv` 与 `transposed_report.tsv`），再跑 Bakta 基因注释（JSON/GFF3/FAA/TSV）与 eggNOG-mapper 功能分类（COG/GO/KEGG/CAZy/Pfam），最后合并为 `annotation/annotation.json`。新增纯函数解析层 `core/annotation_parse.py`（Bakta stats/CDS + eggNOG 表头/COG/GO/KEGG 归一），`collect_summary.py` 的 annotation 段增加 `status`/`bakta`/`eggnog` 子段并容忍无 identity 的注释特征。依赖新增 `bakta >=1.12`、`eggnog-mapper >=2.1.12`（conda）与 `quast >=5.2`（PyPI）；AMRFinderPlus 升级到 `>=4.2.7`，既作为 Bakta 1.12 内部 AMR 专家系统依赖，也保留直接 `amrfinder` 规则用于 AMR 基因 + 点突变检出（gspec `ncbi` 仅提供同一 Reference Gene Catalog 的存在性筛查，不含点突变）；`abricate` 依赖移除；数据库不随 `pixi install` 下载，新增 `scripts/setup_annotation_dbs.py`，路径可用 `BACMAP_BAKTA_DB`/`BACMAP_EGGNOG_DATA_DIR` 覆盖；`BACMAP_ANNOTATION_ENABLED=0` 时写 `disabled` 占位，不伪造结果。ADR-20 不再等待 gspec 注释子命令。测试基线 2006 → 2015（+9：Bakta/eggNOG 解析与合并 4、collect_summary annotation 1、DAG 启用/关闭 2、报告注释章节 2）。 | 用户裁定（组装完成后做 QUAST 质控、Bakta 注释与 eggNOG-mapper 功能分类）+ 实施验证 |
| v1.10.15 | 2026-11-09 | **Web 控制台续作（ADR-14 可替换实现）**：Vue 3 控制台新增样本列表/详情（`GET /api/v1/samples/{id}`，digest + 完整 steps + 报告就绪标记）、GOM 对象列表/详情、研究会话列表/详情（统计/图/产物/ledger）与 Study/Cohort/Plan/Claim 只读总览；导航增加研究/样本/GOM。高级研究工具（系统发育、logistic、对象写操作）仍保留旧版 `/research`，下一批迁移。测试基线 2015 → 2016（+1：样本详情 API）。 | 用户要求继续完成 Web 重设计 + 实施验证 |
| v1.10.16 | 2026-11-09 | **Web 控制台收官 + 旧 Jinja 任务台移除 + 依赖升级**：内容区改为 full width，仪表盘全宽堆叠并新增数据库统计（菌株/GOM/AMR/样本报告/研究会话/知识库/运行记录/化验结果，以及物种/血清型/MLST/AMR Top 分布）；单样本 HTML 报告改用与 SPA 一致的暗色 token/卡片/状态徽章，并新增 TailAdmin 风格浅色主题（顶栏切换、localStorage 持久化，图表与报告同步）；报告内嵌到样本详情的“完整报告”页签（沙箱 iframe，旧 URL 307 回面板），旧模板报告按 `bacmap-report` 版本标记在首次访问时自动重渲染；仪表盘在 `/api/v1/stats` 失败时降级为提示而非全 0；修复 assembly 直入志贺菌样本把读段级 ShigaTyper 放进 DAG 导致的 `PosixPath / float` 崩溃（`has_reads` 门控；v1.10.17 起志贺菌血清型改由 gspec `shi_sero` 判定）；删除旧 Jinja 任务台模板与 HTML 路由（旧路径 307 到 `/console/...`），仅保留登录、样本 HTML 报告和高级研究页（Jinja）。依赖升级：gside 0.2.3、gspec 0.10.2、gseek 0.10.5、gmlst 0.6.1，新增 gmeta 0.1.0（mNGS 可选）。新增 `GET /api/v1/stats`。测试基线 2016 → 1995（-21：旧 HTML 页面/表单测试删除，API 覆盖保留），报告内嵌/主题/检索/DAG 回归另增 7 个测试（共 2002）。 | 用户裁定（报告主题一致、仪表盘加入数据库/菌株/表型统计、旧 UI 移除、全宽布局、依赖更新 + gmeta）+ 实施验证 |
| v1.10.17 | 2026-11-10 | **志贺菌血清型迁移 gspec `shi_sero`**：SHI registry 从 `serotype_engine: shigatyper` 改为 `gspec_screens: [shi_sero]`；`report_inputs` 不再请求读段级 `shigella_serotype.json`，`gspec_typing` 直接对组装 contigs 执行 screen + typing。`collect_summary` 将 `schemes.serotype` 归一为 `steps.serotype.value` / `steps.dec.primary_serotype`（方法 `gspec shi_sero`），GOM 菌株索引、前端和报告统一读取；旧 summary 的 `sistr` 字段保留兼容；删除 ShigaTyper 规则、脚本、pixi 依赖与其 7 个专属测试。修复旧 gspec 数据目录 `shi_sero` 缺 `serotype.json` 的 `TYPING_NO_SCHEME`（备份旧库后 `gspec db setup -d shi_sero` 重建）。真实数据：`26OTH0027` 组装子判定 `S. flexneri 3a`。测试基线 2002 → 2001（新增 7 个 shi_sero/gspec 测试；删除 8 个 ShigaTyper 专属测试）。 | 用户裁定（志贺菌血清型交 gspec `shi_sero`；组装子不应走 reads 工具）+ 真实数据验证 |
| v1.10.18 | 2026-11-10 | **gside 模式升级 + CONCRETE 灰色主题**：`gside_species.py` 接受 gside 0.2.4 canonical 模式 `marker/ani/mash/sourmash/gtdbtk/all`，并兼容旧别名 `simple/panel/skani_gtdb/mash_refseq/standard`；在 gside 0.2.3 CLI 上自动映射为 `marker/panel/mash_refseq/sourmash/gtdbtk/all`。`species_mode` 默认改为 `marker`，升级阶梯加入 gtdbtk。控制台新增第三套 **CONCRETE** 灰色模板（Swiss/brutalist：网格纸、硬边框、Helvetica 大标题、等宽数据、分屏首页海报、三态主题菜单、灰色报表），保留 dark/light。宋门菌血清型暂继续用 SISTR，等待 gspec `sen_sero_sistr` 的 serotype/2 支持发布后再迁移。同时修复报告读取 gspec `serotype.value`、Verifier 的 `N/A` serogroup 兼容，以及注释关闭时空章节误显示；`26OTH0027` 重跑后报告可用。测试基线 2001 → 2006（+5：gside alias、gray report、verifier value/NA serogroup、disabled annotation）。 | 用户要求（更新 gside 模式参数；新增奖项级灰色风格；宋门菌暂不换）+ 实施验证 |
| v1.10.25 | 2026-11-14 | **代码质量审查加固批次（ADR-16 失败关闭 + 任务生命周期正确性 + 契约收口）**：①任务引擎——`reconcile_stuck_tasks` 仅把 `ERROR`/`CANCELLED` 记为 interrupted，`SUCCESS`（工作流已完成、任务行未对账）保持 `running` 交由 `_reconcile_running` 按载荷落 `succeeded`/`awaiting_approval`/`failed`，修复重启窗口内已完成任务被篡改并绕过审批门；`resume()` 按存储 `task_type` 复用 submit 分发表，不再硬编码 `analyze_workflow`；取消改为进程组定向终止（`start_new_session=True` + 按 `runs/{task_id}` 定位 PID/PGID，SIGTERM→宽限→killpg SIGKILL；遗留同组进程降级 PID+子孙树），移除对 `bakta`/`diamond`/`emapper.py`/`gmlst` 的全局按名 SIGKILL（此前取消任务 A 会误杀并发任务与同机外部生信作业）；`resolve_task_id` 前缀限小写十六进制。②Web 安全——`agent_embed` URL 改 `urlsplit` 校验（仅 http/https 回环、禁凭据、端口合法性即时触达），CSP `frame-src` 收纯 origin（查询串 token 不再泄露进响应头）；prelim/重渲染报告分支与最终分支统一走 sandbox CSP + `frame-ancestors 'self'` + `SAMEORIGIN` + 主题注入出口；`/research` 同源可嵌并入纯 ASGI `SecurityHeadersMiddleware`（移除最外层 BaseHTTPMiddleware 对 SSE 的包裹）；Bearer/CSRF/会话统一 UTF-8 字节常量时间比较（非 ASCII 不再 500）；Markdown 渲染拒绝 `//host` 协议相对链接。③ADR-16 失败关闭——`LlmConfig.resolve` 隐式回退跳过 cloud 端点：漏配路由的 purpose 宁可返回 None（上层降级）也不把数据静默外发云端点；显式路由云端点仍过 DataPolicy。`structured()` 对编程错误（TypeError/AttributeError/KeyError/NameError）立即失败不再重试。④资源与契约——SQLite 连接全面收敛为显式关闭的 contextmanager/closing（SSE 轮询不再泄漏句柄）；GOM 文件库只走编号迁移、`strain_index` 删除重复 DDL 且 upsert 同事务；import-linter 新增 research 层契约并补全 source 清单，另增全仓 AST 白名单测试兜底 LLM/DBOS/MCP 导入边界；`/api/v1/capabilities` 的 `plannable_task_types` 与 `PlannableTask` 对齐为五类；前端类型补 `agent_embeds`/`paused` 并移除 `as unknown as`。⑤健壮性——SMD 要求每组 ≥2 观测；gzip/gunzip 与别名软链改原子写。架构决策面不变（数据红线、写路径、外部化均为更严格执行），迁移成本为零。测试基线见 CHANGELOG/runs（新增 SUCCESS 恢复、进程组定向杀、类型分发、URL 绕过、AST 边界、云不回退等回归用例），ruff/mypy/contracts（6 条）/docs-build 全绿 | 代码质量审查（状态篡改/跨任务误杀/CSP 注入/连接泄漏/契约漏检）+ 实施验证 |
| v1.10.27 | 2026-11-14 | **身份模型 P1：样本（specimen）与菌株/测序数据分离**：身份层级改为 specimen → isolate → library → run；新增 `specimens` 表（`data/bacmap.sqlite`）与 `isolates.specimen_id`（迁移 3，只追加）；`samples.tsv` 追加 `specimen` 列（`sample` 列语义仍为测序数据 ID，12 个管线规则不变）；样本编号可空（外部未提供时留空），`bacmap specimen list|show|import|assign` 补录/查看；旧库自动生成影子样本（`specimen_id = isolate_id`，origin=legacy，1:1），查询/报告/策展行为不变。样本级测序（mNGS/tNGS）依赖 gmeta，属下一大版本。测试基线 2118 → 2137。 | 用户裁定（样本与菌株必须分开；编号外部提供、可后补；mNGS 属下一大版本） |
| v1.10.28 | 2026-11-14 | **Web 控制台登录体验（单令牌）**：未登录的浏览器导航由 303 `/login` 改为 `/console/login`（Vue 登录页；服务端渲染 `/login` 保留为兼容/说明页）；新增 `GET /api/v1/auth/status`、`POST /api/v1/auth/login`、`POST /api/v1/auth/logout`（需 CSRF），登录仍沿用 ADR-14 的部署令牌 + 签名 `HttpOnly` 会话 + CSRF，不引入 users/角色（`docs/concepts/accounts.md` 仍为设计稿）；`/console/login`、`/console/assets/*` 与登录/状态接口免鉴权，其余路径行为不变；控制台顶栏显示令牌指纹（`operator-xxxxxxxx`）与登出，API 401 跳转同步改为控制台登录页。测试基线 2173 → 2177。 | 用户裁定（先做控制台内登录体验，暂不做多用户 RBAC） |
| v1.10.30 | 2026-11-14 | **智能体任务反馈（回调 + 进度）**：`tasks.sqlite` 迁移 4 新增 `task_notifications` / `task_watches`；任务提交、step、周期进度与终态写入 outbox（D1，不含 message）；MCP 新增 `bacmap_task_notifications`（after/task_id/plan_id/wait_seconds 长轮询）与 `bacmap_task_watch`；`bacmap_submit_task` / `bacmap_create_plan` 接受 loopback `callback_url`（`BACMAP_NOTIFY_ALLOWED_HOSTS` 扩展），step/终态/周期进度 POST；`TaskStatus` 增加 `stage/progress_pct/elapsed_seconds/eta_seconds/estimated`（按同类型历史中位耗时，无历史只报阶段下限）；Web 控制台经 SSE 对终态弹 toast。通知不携带 D2 message。测试基线 2200 → 2206。 | 用户需求（长时间任务结束/失败/进度主动反馈给智能体） |
| v1.10.31 | 2026-11-14 | **数据列表统一分页**：`/tasks`、`/samples`（新增 offset 模式）、`/runs`、`/gom/objects`、`/specimens`、`/isolates`、`/search`、`/search/identity`、`/records` 统一接受 `offset`/`limit` 并返回 `{items,total,offset,limit}`；`/tasks` 增加 `task_type`；Web 引入共用 Pager，数据记录页改为分页列出全部 record 任务；`/samples` 保留 cursor 兼容。测试基线 2206 → 2211。 | 用户反馈（Web 数据条目缺分页） |
| v1.10.32 | 2026-11-14 | **历史结果索引回填**：新增 `bacmap results reindex [--dry-run] [--force] [--json]`，从现有 final summary 回填 `strain_genotype_index`（Dashboard 物种/型别数据源）；仅用于未经过 analyze `ingest_and_gates` 的历史结果，不创建 GOM 对象、不改原始结果，已存在菌株默认跳过。实测扫描 152 个 summary、写入 131 行，VPA 从 2 恢复到 132。测试基线 2211 → 2213。 | 用户反馈（Dashboard 物种统计落后于测序数据） + 实施验证 |
| v1.10.33 | 2026-11-14 | **安全删除空菌株**：新增 `bacmap isolate delete`、`POST /api/v1/isolates/{id}/delete`（CSRF）与控制台详情页按钮；仅允许删除无测序数据（samples.tsv isolate 列）、无元数据、无化验、无 GOM 对象/索引、无运行记录的空菌株；有关联时 409 并列出计数，绝不级联。测试基线 2213 → 2219。 | 用户需求（样本可删后，菌株如何删除） |
| v1.10.34 | 2026-11-15 | **同名样本回填与默认样本模板清空**：新增 `bacmap specimen backfill [--dry-run] [--json]`，把 `specimen_id` 为空的菌株关联到同名样本（不存在则创建，`origin=backfill`）并回写 `samples.tsv` 的 `specimen` 列（幂等、只补空关联）；随包 `workflow/config/samples.tsv` 模板改为只有表头，新部署不再预置指向不存在夹具的 `SAM-*` 样例登记。实测清空 12 行样例登记并安全删除 12 株空菌株，回填 214 株未关联菌株，235 株全部关联。测试基线 2219 → 2224。 | 用户要求（删除 SAM-* 样例菌株；未关联菌株与同名样本关联） |
| v1.10.35 | 2026-11-15 | **运行产物清理（保留证据链）**：新增 `bacmap run purge`、`POST /api/v1/runs/{id}/purge` 与控制台按钮；只删除 `results/runs/<task_id>/`，保留不可变运行记录、manifest 哈希与 GOM 对象；活动任务与仍是样本最新结果的 run 拒绝；清理写入追加式`run_artifact_purges`（runs.sqlite 迁移 2）。测试基线 2224 → 2234。 | 用户需求（同一批数据多次运行占用磁盘，Web 需可清理） |
| v1.10.36 | 2026-11-15 | **gmlst 依赖升级 0.6.1 → 0.6.2**：`pixi.toml` PyPI 依赖与 `pixi.lock` 同步；复核 `scheme list -a`、`typing cgmlst/mlst --format json`、`visual matrix/mst` 签名及 bacmap 解析器（`parse_mlst`/`parse_cgmlst_profiles`）；单株冒烟 24CPE1001：cgMLST 1428/1431、MLST cperfringens_1 ST=887。测试基线不变 2234。 | 用户要求升级 gmlst 到 0.6.2 |
| v1.10.37 | 2026-11-15 | **gvixb 注释圈图交互修复**：`pickFor` 统一返回 `{type:'feature', id}`（此前返回内部 record，`select`/`inspect` 取不到）；补 `mountSidebar`（圈图 contig 列表 + 位点搜索/点击详情 + 轨道/临床图例）；右侧详情补 长度/AA/GC/链/COG/位置 与碱基序列+翻译，选中基因方块沿径向弹出并放大为白色（无光晕/描边）；左侧功能分类 COG 复选与 demo 调色板/深空光晕；静态资源整棵模块图版本化（`/gvixb-assets/<version>/`，HTML no-cache）绕过旧 JS 缓存。Bakta 改写 contig 名且无 `replicons.tsv` 时按唯一长度回填 GC/GC-skew 轨道（1 kb 滑窗 + demo 同款 GC 色带/青绿 skew 折线），分类色改为 COG 家族暖色方案，选中方块加白色描边；结果页增加 Demo 入口并本地托管上游 demo；gvixb 静态资源 `no-cache` 且模板用内容版本查询串绕过旧 CSS 缓存。测试基线 2234 → 2240（含 CPE cgMLST cohort 4 个测试）。 | 用户实测圈图无法点击、缺少 GC/skew 与左侧位点列表，要求可访问 demo |
| v1.10.38 | 2026-11-16 | **数据库预检 + 按任务关闭注释**：`AnalyzeParams.annotation`（默认 true）映射到 `BACMAP_ANNOTATION_ENABLED=0`；新增只读 `resource preflight`（`bacmap database status`）检查 Bakta/eggNOG、AMRFinderPlus、gmlst scheme、gspec 库与 SNP 参考基因组，缺库返回安装命令/退出码 1；analyze 入口与 Snakemake `database_preflight` 规则共用实现，缺库在进入 DAG 前 FAILED；**不隐式下载**（下载留作受控 fetch 阶段）。测试基线 2325 → 2331。 | 用户要求：缺库应可检测、避免跑一半失败；agent 编排需可关闭注释 |
| v1.10.39 | 2026-11-16 | **partial reanalyze**：新增任务类型 `reanalyze`（`samples + steps + base_run_id`），阶段白名单 `mlst/amr/annotation`；从 base run 硬链接快照，删除选中阶段与 summary/report 后只重建目标，生成带 `base_run_id/reanalysis_steps` 的新不可变 run，base 保持只读，成功后 latest 别名切换；预检按阶段收窄（只补 MLST 不要求注释库）。测试基线 2331 → 2340。 | 用户要求 agent 可直接补跑单阶段并缩短标准流程 |
| v1.10.40 | 2026-11-16 | **Dashboard 菌株统计口径**：`/api/v1/stats` 增加 `strains.registered`（`data/bacmap.sqlite` 的 `isolates` 计数），与 `strains.total`（`gom.sqlite` 的 `strain_genotype_index`）分开；Dashboard KPI 改为「已分析菌株」并显示「已登记 N」，物种/型别面板注明只统计已入库菌株。根因：`strain_genotype_index` 落后于登记样本（235/450），其中 214 个 final summary 来自失败任务、未经 ingest；`bacmap results reindex` 回填后为 449/450（余 1 个已登记样本无结果）。测试基线保持 2340（扩展现有测试）。 | 用户反馈 Dashboard 物种/型别统计与实际数据不一致 |
| v1.10.41 | 2026-11-16 | **测序数据列表组装指标**：`sample_digest` 增加 `genome_size/contigs/gc_pct`，`/console/samples` 在物种与 MLST 之间展示基因组大小、Contigs、GC 含量；取值优先 `steps.assembly_contig_stats`（seqkit 聚合），回退 `steps.assembly_quast`，再回退 `steps.assembly`（无 GC）；QUAST 解析收敛到 `assembly_qc.quast_metrics` 供报告与列表共用。测试基线 2340 → 2343。 | 用户要求列表直接可见基因组大小与组装质量 |
| v1.10.42 | 2026-11-16 | **列表按组装指标/全字段排序**：`/api/v1/samples` 增加 `sort=sample_id|genome_size|contigs|gc_pct` 与 `order=asc|desc`，服务端对全量展示行排序后再分页，缺失值恒排最后，非法参数返回 400；默认样本 ID 升序且无 `offset` 时保留游标分页（只解析本页）。`/console/samples` 首次加载取全量行，筛选/排序/翻页全部在浏览器内完成（点击任意表头即时升/降序，不产生 HTTP 请求），10 列均可排序且缺失值恒排最后，表头保留方向箭头与 `aria-sort`。测试基线 2343 → 2344。 | 用户要求列表可按新增组装字段及全字段即时排序 |
| v1.10.43 | 2026-11-16 | **报告主题跟随控制台**：控制台把解析后的主题写入 `bacmap-theme` cookie（一年、`SameSite=Lax`）；`/samples/{id}/report` 在无显式 `?theme=` 时读取 cookie 注入 `data-report-theme`，显式参数优先；样本详情「完整报告」链接携带 `?theme=<当前主题>`。修复直接打开报告 URL 总是暗色、与控制台主题不一致。测试基线 2344 → 2345。 | 用户实测报告链接未使用当前主题模板 |
| v1.10.44 | 2026-11-16 | **样本详情内嵌完整报告**：样本详情增加「结果详情 / 完整报告」页签，「查看报告」改为当前页面 iframe 内嵌（保留「新标签打开」「下载 HTML」），旧深链 `?tab=report` 直接切到内嵌页签；`?embed=1` 由服务端注入 `data-report-embed` 并隐藏报告自带的返回控制台链接，独立报告页与主题注入保持不变。测试基线 2345 → 2346。 | 用户反馈“查看报告为何要新开一页”，要求控制台内查看 |
| v1.10.45 | 2026-11-17 | **gvixb 运行时同步与缓存版本**：同步 gvixb `runtime/` 发布包（`mountGvixb(root, options)`、默认外壳 DOM 端口、单一视图注册表、挂载前 schema 校验）；`_asset_version()` 改为优先读取 `gvixb/manifest.json` 的 `bundleHash`（覆盖全部发布文件），manifest 缺失/损坏时回退整棵静态树哈希，修复仅改视图或 vendor 文件时静态资源 URL 不变、浏览器继续使用旧模块的问题；清理已废弃的 `preview.html`，宿主自有 `gvixb/demo/` 保留。测试基线不变 2346。 | 用户要求整理 gvixb 目录与宿主调用方式，并提交双向同步 |
| v1.10.46 | 2026-11-18 | **预检识别「未声明的分型方案」**：`PreflightReport` 新增 `decisions`，对「gmlst catalog 里有该物种的 MLST/cgMLST 方案、但 registry 与 `tool_selection.yaml` 都没声明」的情况逐项列出（含 `gmlst scheme download`，已缓存未声明时改提示 `bacmap selection select`）；这类缺口**不触发 fail-fast**，但此前会让 `typing_mlst` 静默写 `NO_SCHEME`，与「本物种没有 MLST」无法区分。仅在物种完全没有声明分型方案时才读取 gmlst 目录（避免每次预检拉子进程），目录不可用时静默降级；`bacmap database status`、MCP `bacmap_database_status` 与 analyze/reanalyze 日志均透出。`scheme_matches_species` 提升为公开函数并排除上游 `non-<species>` 方案的误命中。测试基线 2346 → 2351。 | 用户反馈：缺 MLST 数据库时流程未提示就出 N/A（CAM/CDI 全为 NO_SCHEME） |
| v1.10.47 | 2026-11-18 | **登记阶段物种识别升档 + 跳过项上报**：`register_fastas` 不再单档 marker 判生死——marker 未命中时补一档 ANI（自动适配 `ani`/`panel` 跨版本别名），仍判不出才跳过；新增 `SpeciesCall`/`detect_species_call()` 记录逐档结论（含失败原因与 ANI 命中 ani/af），`detect_species()` 签名不变。登记被跳过的文件（文件名+原因）无条件写入运行日志并追加 `task.step` 事件（D1：不含绝对路径），修复“部分失败全程静默”。同时修 `_gside_species_name` 读不到 `methods.<mode>.result.species` 的缺陷（此前非 marker 档一律被读成 Unknown）。实施中实测发现 `D2_ani` 分级库缺 `metadata.tsv`/`taxa_map.tsv`：ANI 命中 99.14%/af 91.89% 仍返回 Unknown，escalation 实为空转——已记入 ADR-24 提案（P1a）。新增 9 个用例。 | 用户反馈：给了目录却漏了 4 个基因组，且程序未提示 |
| v1.10.48 | 2026-11-20 | **gvixb 合同与 demo 预览修复**：`gvixb.annotated-genome/v1` 要求 `replicons[].gc` 为数字；Bakta 改名导致装配映射缺失时，改为从 Bakta `.fna`（支持 `.gz`）按精确 contig 计算 GC，回退装配 GC，未知填 0.0，模型层改为非空 float。恢复 runtime 同步时误删的 `/static/gvixb/preview.html`，修复 Demo 的 Phylo/MST 样例 404。实测 15VPA0065 注释圈图与 Phylo/MST 预览正常，431 个注释载荷无 null GC。测试基线 2365 → 2367。 | 用户实测 gvixb 更新后注释图与 Phylo/MST 样例无法加载 |
| v1.10.49 | 2026-11-26 | **本地账号/RBAC + 结果索引目录（多用户与 10 万级浏览）**：用户裁定启用本地账号。新增 `BACMAP_WEB_AUTH=accounts`（`data/bacmap.sqlite` 迁移 4：users/web_sessions/api_tokens + specimens/isolates.owner_user_id）；scrypt 密码、服务端会话哈希、登录限速，CSRF 沿用 ADR-14；admin/analyst/user 由服务端强制，审批/计划确认的 approver/confirmer 不再信任请求体；user 仅见自己提交/归属的任务、计划、样本、菌株与结果，无主历史数据仅 analyst/admin 可见（`bacmap specimen assign-owner` 回填）；新增 `bacmap user list/create/set-role/disable/passwd/token`。结果索引 `strain_genotype_index` 迁移 3 增列 specimen/isolate、组装指标、CARD/VFDB/质粒计数、owner、analysis_date；analyze ingest 直写，`bacmap results reindex` 回填历史；`/api/v1/samples|species|specimens|isolates` 改为服务端过滤/分页，控制台新增物种页、用户管理页，测序数据列表不再全量拉取。**DuckDB 不引入**：SQLite 10 万级实测深分页 <1 ms、物种过滤 ~3 ms、全表 LIKE ~20 ms；仅未来千万级或宽表 Parquet/即席分析再评估只读分析侧车。迁移成本：升级后执行一次 `bacmap results reindex --backfill-metadata`（已有索引行只补新列、保留 GOM 关联；未回填时列表回退旧扫描）；启用 accounts 前先执行 `bacmap user create --role admin`。测试基线 2367 → 2382（+15；工作区另有未提交的 gaxis 4 个测试未计入）。 | 用户裁定（账号分级 + 10 万级 SQLite/DuckDB 评估 + 管理页检索）+ 实施验证 |
| v1.10.50 | 2026-11-26 | **湿实验批量导入（XLSX/CSV/TSV）**：`record` 任务新增 `batch` 子类型，一个任务批量写 `strain_metadata` / `lab_results`（仍经任务层审计，不新增任务类型、不改变门禁）；`MetadataRecord` / `LabResultRecord` 增加 `extra` JSON，保留 Excel 中不在白名单的自定义列；新增 `bacmap record import`（自动识别 metadata/lab 工作表、中文列名映射、菌株/测序数据/样本编号解析到 isolate、整体校验、`--dry-run`）；菌株详情在无数据时显示湿实验空状态与导入入口。测试基线 2382 → 2386。 | 用户需求（xlsx 导入湿实验字段）+ 实施验证 |
| v1.10.51 | 2026-11-27 | **Debug 双开关允许 agent.llm/MCP cloud D3/D4（用户裁定）**：`DataPolicy` 在 `BACMAP_DEBUG`（环境变量或 `[debug].enabled=true`）且 `BACMAP_DEBUG_ALLOW_CLOUD_D4=1`（仅环境变量）时允许 `cloud_max_data_class` 配到 D4；`LlmGateway` 在每次调用时运行期复核双开关，任一关闭立即 fail-closed，不只依赖配置加载时检查。例外覆盖 `agent.llm` 与 MCP `cloud` Profile：D4 需双开关；`local-trusted` 仍为受控本地 Profile。默认关闭，启动/每次 D3/D4 cloud 调用打醒目警告。**风险**：数据一旦发送到 cloud 模型即不可撤回；仅限受控开发机。测试基线 2386 → 2391（+5：配置校验、配置加载、运行期双开关、MCP cloud、无端点策略）。 | 用户裁定（保留 debug 权限，cloud 可开 D4）+ 实施验证 |
| v1.10.52 | 2026-11-27 | **四层湿实验存储与导入**：`data/bacmap.sqlite` 迁移 5 新增 `specimen_metadata`（患者/采样/来源，JSON 扩展）、`library_metadata`（一个菌株多份测序数据；mNGS 只挂 specimen）；`lab_results` 增加 `subject_type/subject_id`（默认 isolate，兼容旧 `strain_id`）。`record` batch 新增 `specimen_metadata`/`library_metadata` 行类型；`bacmap record import` 支持 specimen/isolate/library/lab 四类工作表，按 samples.tsv/身份表解析链接并整体校验；样本详情展示样本元数据与样本级化验，菌株详情展示测序数据元数据。GOM 不被写入，只通过身份 ID 关联。测试基线 2391 → 2398（+7）。 | 用户需求（样本/菌株/测序/实验四层湿实验数据导入）+ 第一性原理评审 |
| v1.10.53 | 2026-11-27 | **P1 Web 湿实验导入提案与审核**：`data/bacmap.sqlite` 迁移 6 新增 `import_jobs`（文件哈希/路径、pending_review 状态、提交人/审核人、摘要与错误）；新增 `/api/v1/imports` 上传/列表/详情/approve/reject/withdraw：上传只解析并生成提案，不写业务表；`user` 只能看/撤回自己的提案，`analyst/admin` 审核通过后才提交一个 `record` batch 任务；提交人不能自审（admin 可显式 force）；文件 20 MB/类型白名单、0600 保存在本机；控制台新增“湿实验导入”页。测试基线 2398 → 2400（+2）。 | 用户裁定（P0 后进入 P1：user 上传、analyst/admin 审核写入） |
| v1.10.54 | 2026-11-27 | **P2 个人模式与 AI 映射建议**：①`BACMAP_WEB_AUTH=personal` + `bacmap personal init|status|rotate`：访问密钥（`bk_…`，scrypt 哈希，`$BACMAP_HOME/personal.json` 0600）登录，内置 `owner`（admin，全功能）服务端会话；密钥只在创建/轮换时显示一次，默认回环绑定。②`[llm.data_policy] ai_max_data_class`（D0–D4，默认 D4）作为 AI 总上限，`LlmGateway` 每次调用复核；实际生效 = min(AI 总上限, 端点位置策略, 角色 max_data_class)。③湿实验导入新增只读 AI 映射顾问 `/api/v1/imports/{id}/advise`：云端点仅接收列名与聚合统计（D1），local/lan 且上限允许 D4 时才附 3 行截断样例；输出仅建议，不写业务表/GOM；控制台预览面板展示建议与风险。④修复守护进程归属：`bacmap stop/start` 按目标进程实际 `BACMAP_HOME`（argv `--home` 或 `/proc/<pid>/environ`）匹配，避免跨 home 误杀。测试基线 2400 → 2413（+13）。 | 用户裁定（P1 验收后进入 P2：个人模式 + AI 映射顾问） |
| v1.10.55 | 2026-11-27 | **P3 湿实验数据管理闭环**：①新增 record 种类 `metadata_delete` / `specimen_metadata_delete` / `library_metadata_delete` / `lab_result_update` / `lab_result_delete`，三种元数据记录增加 `replace` 全量替换语义；②`specimen_metadata` / `library_metadata` / `strain_metadata` 支持清空字段，`lab_results` 支持部分更新与删除，`library_metadata` 增加删除；③新增 `/api/v1/wetlab/...` 编辑接口：保存/删除 specimen、isolate、library 字段，新增/更新/删除化验结果；关联也经 `specimen_assign` record 任务；所有写入仍只提交 `record` 任务（ADR-07），仅 `analyst`/`admin`（`record.write`），CSRF 强制；④样本/菌株详情页增加编辑、删除、新增化验、关联菌株/测序数据，保存等待任务终态后刷新；普通 `user` 仍走上传提案+审核，不直接写库。测试基线 2413 → 2420（+7）。 | 用户裁定（P2 后进入 P3：湿实验数据管理闭环） |
| v1.10.56 | 2026-11-27 | **P4 多用户湿实验写闭环**：①迁移 7 扩展 `import_jobs`（`kind`/`payload_json`/`target_type`/`target_id`/`base_version`），文件导入与用户修改/删除/新建/关联提案共用同一审核队列；`user` 可对**自己可见**的数据提交提案，提交人不能自审，审核时检测目标版本变化并重新校验归属。②record 模型增加 `owner_user_id`：审核通过后只对**无主** specimen/isolate/library/lab 归属到提交人，已有 owner 不覆盖；新增 `specimen_create`/`isolate_create` record 种类与 Web 新建入口。③新增 `bacmap imports list|prune`：过期 pending、清理终态提案与本机上传目录。④Web 样本/菌株详情页支持 user 提案模式，审核仍在 `/console/imports`。测试基线 2420 → 2428（+8）。 | 用户裁定（P4：多用户写闭环、归属、新建实体与保留期） |
| v1.10.57 | 2026-11-27 | **可选 gaxis 图表上游 + 外部工具版本更新**：①新增 `interfaces/mcp/upstream/gaxis.py` 薄适配器：仅配置 `BACMAP_GAXIS_URL` 时把本地/局域网 gaxis MCP 服务暴露为 `bacmap_chart_*`，按 gaxis 声明的数据级别与 MCP Profile 上限双重裁剪（注册期 + 调用期），未配置/不可达时静默跳过；默认仅允许回环/私网地址，公网端点需 `BACMAP_GAXIS_ALLOW_REMOTE=1` 且限 D0–D1；不改变 `bacmap_*` 工具与计划/证据链。②`pixi.toml` 以 git rev 固定 gaxis（公开仓库），并更新 gside 0.2.4、gspec 0.10.6、gmlst 0.6.3、gseek 0.10.5、gmeta 0.1.2。测试基线 2428 → 2432（+4 gaxis 适配器测试）。 | 用户要求提交全部更新并升级外部工具版本 |
| v1.10.58 | 2026-11-28 | **Web 控制台原生 AG-UI 对话（P1：内置 `pydantic-ai` 后端 + 双形态 Vue 界面 + 多用户会话隔离）**：对 ADR-21 的**有限放宽**——面向用户的对话交互在 Web 控制台内重新可用，但仅限显式配置的 `[web.chat]`（默认 `off`），并满足以下全部约束：①内置后端仍是任务外对话，走 AG-UI v0.1 事件协议（`POST /api/v1/chat/sessions/{id}/run` SSE），与外部 Harness 的 MCP 通道并存、互不替代；`external`/`both` 模式桥接外部 Harness 属 P2。②计划确认仍在 bacmap 自有界面完成：对话内渲染原生计划确认卡（确认/拒绝走 `PlanService`，校验 plan_hash+version），`Role.USER` 仅能创建 analyze/reanalyze 计划且不能确认，`auto_confirm` 服务端复核照旧；CSRF 与 `Permission.DATA_READ` 全覆盖。③ADR-16 不变：云端端点上限照旧（debug 双开关除外），`Role.USER` 工具面收敛为 D0 只读 + owner 限定的 `bacmap_my_samples`/`bacmap_my_tasks`/`bacmap_task_status`，D2 消息脱敏与 MCP 一致。④迁移 8 新增 `chat_sessions`/`chat_messages`，所有读写严格 owner 隔离（跨用户 404）；`llm.routing.chat` 解析在每次运行时复核 `debug_allow_cloud_d4()`，fail-closed。⑤Vue 双形态界面（任意页右侧抽屉 + `/chat` 独立页），零外部资产、零新 npm 依赖，Markdown 渲染转义优先、链接白名单。测试基线 2432 → 2460（+28：chat store/配置/后端/流式/RBAC/API 27 + 最近消息窗口 1）。 | 用户裁定（P1：内置后端 + 原生界面先行，P2 再接外部 Harness）+ 实施验证 |
| v1.10.59 | 2026-11-28 | **Web 对话 P2：外部智能体适配器（DSH / OpenCode / Hermes / Pi）统一接入 AG-UI**：`[web.chat]` `mode = "external" | "both"` 正式启用。①ACP stdio 持久子进程池（按 backend+会话复用 `session/new` 会话，多轮不重握手）与回环 HTTP+SSE 传输（`Acp-Connection-Id`，`DELETE` 清理）覆盖 DSH/OpenCode/Hermes/通用 ACP；Pi 走 `pi --mode rpc` JSONL 协议适配。②`agent/chat/` 仍零 LLM/MCP/DBOS 依赖（ADR-02 契约不变），仅 stdlib asyncio + httpx + pydantic，零新增依赖。③外部代理调 bacmap 工具的结果经结构识别提取为原生 `bacmap.plan_card` / `bacmap.task_ref` 卡片——计划确认仍在 bacmap 控制台内联完成，ADR-21 纪律不因外部 Harness 改变。④ACP 权限请求默认只放行只读与 bacmap MCP 工具、拒绝破坏性 shell/写操作（`auto_approve_permissions` 显式开启才全部放行），代理永不悬挂在无人值守提示上。⑤`allowed_roles` 服务端强制：`Role.USER` 看不到也跑不了外部后端（运行前置校验 404，SSE 不再静默吞错）；会话删除回收池化子进程。⑥`url` 维持回环-only + 无凭据（ADR-16），HTTP Bearer 仅经 `api_key_env` 环境变量注入。测试基线 2460 → 2478（+18：卡片提取/助手/ACP stdio 多轮与权限/ACP HTTP+SSE/Pi RPC/Web 集成）。 | 用户裁定（P2 Scheme B：外部 Harness 统一 AG-UI 接入）+ 实施验证 |
| v1.10.60 | 2026-11-28 | **管线步级实时推送（P3：StepWatcher + 事件用户域过滤 + 渐进结果卡）**：分析运行期间不再等整条管线结束才可见结果。①`tasks/engine/step_watch.py` 新增 StepWatcher：引擎执行 `runner.run()`（保持整包阻塞，ADR-05 单入口不变）期间以 daemon 线程轮询 run 目录（analyze 两阶段与 reanalyze 部分重跑均覆盖；reanalyze 复用同一 run 目录，经 `since` mtime 过滤只推本次真正再生的产物，原始运行旧产物不重推），物种鉴定/组装质控/MLST/血清型/AMR/毒力耐药质粒筛查/prelim/final 汇总/报告/cgMLST 共 12 类产物落盘且连续两轮签名稳定即写一条富化 `task.step` 事件（payload 含 subject/轻量结果摘要/相对产物路径，样本级标 D2）；解析层在 `workflow/progress.py` 保持纯函数（ADR-02：workflow 不导入 tasks），防御性解析任何异常返回空——**事件是观察不是真相**，监听失败绝不影响分析。②颗粒度事件默认不进通知 outbox（仅 prelim/final 汇总里程碑写通知），避免按样本倍数刷屏；同一 (step, subject) 单次任务内首发去重，前端覆盖式合并。③多用户可见性修订：`/api/v1/events(+stream)` 从 `DATA_READ_ALL` 放宽为 `DATA_READ` 可及，但 `Role.USER` 在服务端只收到**自己提交任务**的事件（task_id 为空的计划/系统事件不下发，游标对过滤事件照推进）；中间件 `_USER_DENIED_PREFIXES` 相应移除 `/api/v1/events`——其余全库视图（runs/gom/gvixb/stats/records/users/research）维持硬拒绝不变，analyst/admin 与旧令牌模式可见性不变。④前端新增 `useTaskEvents` 共享 store（SSE 单例 + 轮询回填双通道）与 `TaskProgressSteps` 组件：对话流任务引用卡下方与任务详情页「分析步骤进度」面板随步骤完成逐个点亮（物种/ST/血清型/命中数等关键结果内联），任务详情页既有的 2s 轮询顺手喂入 store，零额外请求。测试基线 2478 → 2511（+33：解析器 9 + record_step_result 3 + watcher 7 + 事件用户域过滤 4 + 自动解读 10）。同批落地 `[web.chat.builtin].auto_interpret_milestones`：任务 succeeded 事件触发，对链接该任务且后端为 builtin 的会话做一次后台简短解读——仅 builtin（external 进程不在无人值守时唤起）、先记账后执行（迁移 9 `chat_auto_interpretations` 去重，失败不重试防 token 空转）、属主授权沿用会话 owner（local 哨兵为全权；accounts 模式查 users 表，禁用/缺失即跳过，绝不升格）。 | 用户裁定（P3：步级实时推送，对话/任务页渐进结果卡）+ 实施验证 |
| v1.10.61 | 2026-11-30 | **发布级升级锚点**：新增 `bacmap update`，只按发布 tag（`v*`，语义版本倒序）切换代码，不跟踪分支 HEAD——`main` 上未发布的提交不会被装到生产；本地 HEAD 已超过最新 tag（开发分支）时不切换，`--tag` 显式指定才允许降级并告警；依赖仅在 `pixi.toml`/`pixi.lock`/`pyproject.toml` 于 `HEAD..<tag>` 之间变化时重装；数据库沿用 ADR-13 的编号迁移（备份/事务/拒绝降级），`--check`/`--list`/`--dry-run`/`--json` 只读可用。 | 用户裁定（升级只认发布 tag，不跟分支） |
| v1.10.62 | 2026-11-30 | **`bio_align`/`bio_samtools`/`bio_variant` effect 修正 COMPUTE→WRITE**（冻结规则 5 违例，同 v1.4.29 `bio_generate_report`）：三者向调用方指定的 `output`/`output_bam` 落盘（无根目录约束），并把原样 `extra_args` 拼进 bwa/minimap2/samtools/bcftools 命令行（可注入 `-o`/`-d` 另写任意路径）；误标 COMPUTE 时在 local-trusted/debug（D3+）Profile 下经 MCP 直接暴露、绕过计划确认，内置对话工具面亦按 effect 过滤故一并退出。改标后 MCP 读/算 23→20、注册表写类 4→7，docs/tools 与 README 双语同步。测试基线 2567 → 2568。 | 外部评审 PR #3（Code Scan：MCP 任意路径写入 / 参数注入） |
| v1.10.70 | 2026-12-02 | **移除 SISTR，血清型统一走 gspec + NumPy 2**：沙门菌 `sen_sero`、志贺菌 `shi_sero`、大肠埃希菌 `ecoh` 等结论均已由 gspec `typing.json` 归一，`typing_sistr` 规则、`tools.sistr` 配置、`serotype_engine` 注册表字段/路由分支均为死路径。本版删除 `sistr-cmd` PyPI 依赖与上述代码，`numpy` 由 `<2`（SISTR 约束）改为 `>=2,<3`，锁定解析到 2.5.5；旧 summary 中的 `sistr` 字段仅保留读取兼容，新运行不再生成 SISTR 产物。测试基线保持 2575（路由测试改写为“任何物种都不得请求 sistr 输入”，测试数不变）。 | 用户裁定（功能不再需要 SISTR，直接用 gspec） |
| v1.10.71 | 2026-12-07 | **所有列表页可按字段排序**：控制台每个列表视图（物种/样本/菌株/测序数据/湿实验导入/运行记录/数据记录/GOM/任务/计划/用户）点表头即排序、再点切换升降序，选择按页面记忆；分页接口 `sort`/`order` 走各接口白名单（未知字段回落默认列），统一由 `store/ordering.py` 生成`ORDER BY`（缺失值恒排最后、同值按主键稳定）；样本/菌株排序字段含 enrich 列，故先取全量过滤集再enrich/排序/切页。只影响只读列表契约，MCP 工具面与写路径不变。测试基线 2607 → 2623。 | 用户要求（列表类界面都应支持字段排序） |
| v1.10.72 | 2026-12-11 | **按物种完善分子分型/毒素库 + 可配置毒力/耐药/质粒面板**：①注册表为沙门菌、致泻性大肠、志贺菌、副溶血弧菌、霍乱弧菌、空肠弯曲菌、鲍曼不动杆菌、肺炎克雷伯菌、单增李斯特菌、肺炎链球菌、脑膜炎奈瑟菌、铜绿假单胞菌、无乳链球菌、嗜肺军团菌、A 群链球菌（SPY）、金黄色葡萄球菌、艰难梭菌补齐 `gspec_screens`：`vch_oagc/vch_vf`、`cje_penner/cam_vf`、`spn_sero`、`nme_sero`、`pau_sero`、`sag_sero`、`lpn_sero/lpn_vf`、`spy_emm`、`sau_ent/sau_spa`、`cdi_vf`（emm 分型按生物学归 SPY；SAG 用 `sag_sero` 荚膜分型）。②新增 `core/analysis/database_panels.py`：毒力（vfdb/victors）、耐药（card/argannot/bacmet2/ncbi/megares/resfinder）、质粒（plasmidfinder）三组通用面板；`tool_selection.yaml` 新增 `panels` 默认值，任务级 `AnalyzeParams.panel_databases`/CLI `--panel-databases`/Web 提交抽屉可逐库覆盖。③工作流新增 `rules/panel_screens.smk` 通用规则（写 `gspec/panels/<db>.json`），移除固定 vfdb/card/plasmidfinder 规则；`gspec_typing` 只跑物种特异库；summary 汇总 `steps.panels/amr/virulence/plasmid`，报告与样本详情展示分型/毒素与扩展面板；菌株索引纳入全部 AMR/毒力库。④管理员控制台新增 `/console/admin/databases` 与 `GET /api/v1/selection/options|panels|installs|status`、`PUT /api/v1/selection`、`POST /api/v1/selection/databases/{name}/install`（`system.manage`）：页面按通用面板/物种特异库两张表重做，未安装库可在页面直接安装（后台 `gspec db fetch` + 4 秒状态轮询，单并发；手工 CLI 安装同样自动反映），默认值保存到 `$BACMAP_HOME/config/tool_selection.yaml`。ADR-20 不变：筛查与判定仍由 gspec 执行。测试基线 2629 → 2652。 | 用户裁定（各物种分型/毒素入库 + 通用毒力/耐药/质粒库可选 + 管理员默认值） |
| v1.10.73 | 2026-12-11 | **通用研究关联会话（多 run / 多暴露 / 多结局）**：`CreateSessionRequest` 新增 `analysis_type`、`spec`、`run_ids`，旧 `run_id/gene/test_name` 保留为兼容路径。数据范围可为已冻结/草稿 Cohort（`CohortMember` 逐成员带 `run_id`，因此可跨 run）或显式 run 列表；暴露支持 gene/plasmid/serotype/mlst_st/species/metadata（分类变量需给 value），结局为 lab_results 的多个二分类药敏检测；计算复用 `associate_counts`，多重比较用 Benjamini–Hochberg q 值。会话结果以 `result.rows` 持久化（payload），旧 `stat` 仅用于单基因会话；通用会话生成 report/manuscript，不强制生成单基因标准图。Web 研究页新增「快速单基因 / 通用关联」双模式及暴露/表型动态行、Cohort 选择；会话页展示多行结果表；CLI/计划执行同步支持 generic spec；运行记录增加 task_state/usable，研究页默认只列已完成 run（失败/取消 run 需显式显示）。当前限制：结局仅二分类，未做谱系/混杂校正（走高级 stats/advstats/DAG）。测试基线 2652 → 2658。 | 用户裁定（研究设计不能只绑定单 run/单基因/单表型，按通用 spec 落地） |
| v1.10.74 | 2026-12-12 | **数据库管理扩展到 gside/gmlst**：`/console/admin/databases` 新增 gside 与 gmlst 页签。gside 从 `gside db list -f json` 列出每个**具体数据库**（default 与命名库，如 `marker`/`marker:cpin`）的就绪状态、体积与输入类型，不展示 `all` 组合安装快捷方式；default 库未就绪时可后台执行 `gside db setup --tier <layer> -f json`，命名库为本地 bundled/source 库，仅展示状态；gmlst 从 `gmlst scheme list -f json` 读取方案目录与 `downloaded` 状态，未下载方案可后台执行 `gmlst scheme download -f json <scheme>`。两者复用既有单并发安装服务（扩展 `tool` 维度）、`/selection/status` 4 秒轮询与手工 CLI 安装自动反映；新增 `GET /api/v1/selection/gside|gmlst`、`POST /api/v1/selection/gside/{layer}/install|gmlst/{scheme}/install`。测试基线 2658 → 2661。 | 用户要求（数据库管理不能只有 gspec；`all` 不是数据库层，不放入管理页） |
| v1.10.75 | 2026-12-13 | **researcher 角色 + 研究热点/查询器增量匹配**：①新增 `researcher` 角色（`data/bacmap.sqlite` 迁移 10 重建 users 表 CHECK 约束）：继承 analyst 的全库读取、审核/签批、湿实验写入与提案审核，另独享 `research.hotspot_manage`/`research.mine`（研究热点、查询器、扫描与命中转化）；`analyst` 保留原有研究读写，但**数据删除（样本/菌株/运行产物清理）收窄为仅 admin**，researcher 不继承删除。②research.sqlite 迁移 13 新增 `research_hotspots`/`research_queryers`/`research_query_matches`/`research_hotspot_events`/`research_watch_state`：热点 1–N 查询器；查询器只接受受控 DSL（字段/操作符白名单，`all` AND + `any` OR），AI（`agent.llm.hotspot_query`，D1 载荷）只把自然语言翻译为 DSL，实际筛选由本地确定性求值器执行，禁止任意 SQL/脚本。③查询器创建时回填历史数据；Web 守护进程 `HotspotWatcher` 监听 `task.state` 成功事件，analyze/reanalyze 只重新求值该 run 内菌株，record 重新求值受影响菌株/样本，命中按 `(queryer_id, queryer_version, subject_id, run_id)` 去重并累计未读数；查询器条件变更清空旧命中后重扫。④命中集可一键提升为 Study + Cohort，继续走现有 Plan/Session/Claim 链路；新增 `/api/v1/research/hotspots` 系列接口与控制台 `/console/research/hotspots` 页面。限制：第一版只做确定性筛选与二分类化验，不做文献检索/基因多态性/自动 Claim。测试基线 2661 → 2680（+19）。 | 用户裁定（researcher 角色；analyst 不应有删除权；新分析完成后自动重新匹配、追加命中并通知） |
| v1.10.76 | 2026-12-13 | **研究热点挖掘概览 + CLI**：①新增 `research/hotspot_mining.py`：对热点当前命中集输出物种/MLST ST/省份/样本来源/采集月份分布、耐药基因频率、命中集 vs 背景集（`all` 全库或 `same_species` 同物种）的 2×2 富集（OR/95% CI/Fisher p/BH q/lift）、命中集内共现基因对；背景为空/索引缺失/背景截断时给出警告。②边界不变：纯描述性筛选，不创建 Claim、不改变证据等级、不建立因果；q 值仅用于排序，候选需独立数据确认。③新增 `GET /api/v1/research/hotspots/{id}/mining`（`research.read`）与控制台热点详情「挖掘概览」面板。④新增 `bacmap research hotspot ls|create|show|scan|mining|promote` 与 `bacmap research queryer add|ls|update|scan|delete`，支持 `--json`、DSL 文件/内联 JSON、`--background`、`--min-matches`。测试基线 2680 → 2687（+7）。 | 用户要求继续下一步开发（P4 数据挖掘与成果转化；CLI 补齐） |
| v1.10.77 | 2026-12-13 | **研究热点报告（Markdown + SHA256 + 历史）**：①新增 `research/hotspot_report.py`，把热点元数据、查询器范围、挖掘概览（基因富集/分布/时间/共现）、最多 500 条命中摘要与限制渲染为 Markdown；报告刻意排除患者姓名/电话等身份字段，保留描述性筛选边界。②research.sqlite 迁移 14 新增 `research_hotspot_reports`（report_id/hotspot_id/queryer_id/background/sha256/path/summary_json/created_by/created_at），报告落盘 `$BACMAP_HOME/research/hotspots/<id>/reports/<report_id>.md`（0600）。③新增 `POST /api/v1/research/hotspots/{id}/report`（`research.mine`）、`GET .../reports` 与 `GET .../report.md`（`research.read`，最新或指定 report_id）；控制台热点详情增加「生成报告 / 下载报告 / 报告历史」。④新增 `bacmap research hotspot report|reports`，支持 `--out`、`--background`、`--queryer`、`--min-matches` 与 `--json`。测试基线 2687 → 2692（+5）。 | 用户要求继续下一步（成果转化：可追溯报告与证据链） |
| v1.10.78 | 2026-12-13 | **研究热点未读状态按用户隔离**：①research.sqlite 迁移 15 新增 `research_match_reads(match_id,user_id,seen_at)`；`unread_counts`、`list_matches(unseen_only)`、热点 `unread_count` 与 `mark_seen` 均按当前用户判定，旧版 `research_query_matches.seen_at` 保留为只读兼容（视为已读）。②API 从服务端主体取用户（`actor(request)`），不信任请求体；`seen_at` 返回当前用户阅读时间；`POST /seen` 只影响当前用户。③CLI 增加 `bacmap research hotspot seen` 与 `bacmap research match dismiss`，`hotspot ls/show`、`queryer ls` 支持 `--by` 模拟/指定用户。④控制台无需改动，服务端按登录用户返回未读。测试基线 2692 → 2694（+2）。 | 用户要求继续下一步（多 researcher 场景的未读隔离） |
| v1.10.79 | 2026-12-13 | **命中集提升为 Study + Cohort + 分析计划草案**：①`HotspotService.promote` 新增 `create_plan`（默认 true）：命中集创建 Study + Cohort 后，若有可用耐药基因则冻结队列，并按挖掘概览生成 AnalysisPlan 草案——暴露变量取富集靠前的 AMR 基因，结局取命中集中同时有 R/S 的化验项目（`lab_tests` 新增于 mining 输出），`multiple_testing=bh`，spec 记录 `source.hotspot_id/match_ids`。②计划保持 draft，需人工复核后冻结/执行；无基因时跳过计划并返回 `plan_warnings`。③API `POST /research/hotspots/{id}/promote` 新增 `create_plan`（默认 true），响应增加 `plan/plan_warnings`；CLI `hotspot promote` 新增 `--no-plan`；控制台提示“Study、Cohort 与计划草案”。测试基线 2694 → 2695（+1）。 | 用户要求开始下一步开发（成果转化：命中集→可执行研究计划） |
| v1.10.80 | 2026-12-13 | **分析计划草案可编辑**：①`ResearchObjectStore.update_plan` 仅允许 `draft` 计划更新 spec，按 study/cohort/cohort snapshot/spec 重算 `plan_hash` 并写 `plan.updated` 账本；冻结计划拒绝（409）。②新增 `PATCH /api/v1/research/plans/{id}`（`research.write` + CSRF）；Study 页分析计划表增加规格摘要与「编辑」入口，保存后重新加载。③CLI 新增 `bacmap research plan update <plan_id> --spec JSON|FILE`。④计划仍不会自动冻结/执行，人工复核边界不变。测试基线 2695 → 2698（+3）。 | 用户要求继续下一步（复核/编辑热点生成的分析计划草案） |
| v1.10.81 | 2026-12-13 | **研究热点报告 → Claim 草案（人工触发）**：①`HotspotService.create_claim_draft` 读取最新/指定热点报告，创建 `proposed` Claim，证据记录 `report_id/report_sha256/report_path/queryer_ids/match_ids/mining`，并写入 `SUPPORTED_BY report` 与 `DERIVED_FROM hotspot` 证据边；Claim 仍走既有 support/challenge/reject/approve 审核门，绝不自动成立。②新增 `POST /api/v1/research/hotspots/{id}/claim`（`research.mine` + CSRF），`claim_type`/`evidence_level` 经 `ClaimType`/`EvidenceLevel` 白名单校验。③控制台热点详情增加「创建 Claim 草案」表单（Study/类型/等级/表述，缺报告时自动生成）；CLI 新增 `bacmap research hotspot claim`。④`GET /research/hotspots/{id}` 增加 `promotion` 字段，供默认选择提升生成的 Study。测试基线 2698 → 2700（+2）。 | 用户要求继续下一步（报告→Claim 证据链，人工审核边界不变） |
| v1.10.82 | 2026-12-13 | **通用研究会话 → Claim 草案 + 证据回链**：①`ResearchObjectService.claim_from_session` 不再要求 P1 `stat`；通用关联会话（`result.rows`）同样可创建 `proposed` association Claim，证据记录 `session_id/run_ids/analysis_type/result`。②`POST /api/v1/research/claims/from-session` 改为 pydantic body（session_id/wording/evidence_level），增加 `research.write` 权限并使用服务端主体；仍走人工审核门。③会话页新增「创建 Claim 草案」表单（关联 Study 时可见，预填首行关联表述）；Study 页 Claim 表新增证据列，回链热点报告/会话/运行记录。④CLI 新增 `bacmap research claim from-session`。测试基线 2700 → 2703（+3）。 | 用户要求继续下一步（计划/会话结果进入 Claim 证据链） |
| v1.10.83 | 2026-12-13 | **Claim 证据审核页**：①`ResearchObjectService.claim_context` 返回 claim + 证据边 + 账本 + 关联热点报告（id/SHA256/摘要/下载 URL）或研究会话（含 `result.rows`）；`GET /research/claims/{id}/context`（`research.read`）暴露。②控制台新增 `/console/research/claims/{id}`：报告证据（KPI/Top 基因/SHA256/下载）、会话证据（关联结果表/会话链接）、证据边与账本、人工审核表单。③Study 页 Claim ID 链接到详情页；CLI 新增 `bacmap research claim show`。④Claim 审核门与人工边界不变。测试基线 2703 → 2704（+1）。 | 用户要求开始下一步（审核者需看到完整证据再决定） |
| v1.10.84 | 2026-12-13 | **Claim 证据导出**：①新增 `research/claim_export.py`，把 Claim 上下文（报告证据/会话结果/证据边/账本）渲染为 Markdown，落盘 `$BACMAP_HOME/research/claims/<claim_id>/exports/<export_id>.md`（0600）。②research.sqlite 迁移 16 新增 `research_claim_exports`（export_id/claim_id/sha256/path/format/created_by/created_at），导出写 `claim.exported` 账本。③新增 `POST /research/claims/{id}/export`（`data.export` + CSRF）、`GET .../exports` 与 `GET .../evidence.md`（`research.read`，最新/指定 export_id）；Claim 证据页增加「导出证据/下载导出/导出历史」。④CLI 新增 `bacmap research claim export|exports`。⑤导出是证据快照，不改变 Claim 状态、不自动批准。测试基线 2704 → 2705（+1）。 | 用户要求继续下一步（证据归档/投稿附件） |
| v1.10.85 | 2026-12-13 | **投稿包纳入 Claim 证据导出**：①`build_submission_package` 对 Study 下每个 Claim 重新调用 `export_claim_evidence`，复制到 `supplementary/claim-evidence/<claim_id>.md`，并写 `supplementary/claims.json`（claim_id/type/status/level/wording/export_id/export_sha256）。②manifest 新增 `kind=claim_evidence` 文件项；导出失败写 blocker 而不静默丢证据。③投稿包 ZIP 自动包含这些文件；既有 `claims.json` 也作为 supplementary 文件。④导出仍是快照，不改变 Claim 状态。测试基线 2705 → 2706（+1）。 | 用户要求继续下一步（证据归档接入投稿包） |
| v1.10.86 | 2026-12-13 | **本地文献库与 Claim 引用锁定（P5 第一片）**：①research.sqlite 迁移 17 新增 `research_references`（DOI/PMID/标题/作者/期刊/年份/摘要/URL，DOI/PMID 唯一）与 `research_claim_references`（claim_id/reference_id/role/added_by/added_at）。②新增 `ReferenceService`：DOI/PMID 去重、标题/作者/期刊/摘要检索、Claim 绑定/解绑、`supporting/contrasting/method/background` 角色；Claim 进入 `approved_for_export` 后引用锁定（409），变更写 Claim 账本。③新增 `/api/v1/research/references` 与 `/research/claims/{id}/references` 接口、CLI `bacmap research reference add|ls|show|link|unlink|for-claim`；Claim 证据页可检索/登记/绑定/解绑并显示锁定状态。④Claim 证据导出新增参考文献表；投稿包仍只列已登记文献。测试基线 2706 → 2710（+4）。 | 用户要求下一步（P5 本地文献与引用锁定） |
| v1.10.87 | 2026-12-13 | **文献引用格式化与 BibTeX/RIS 导出**：①新增 `research/reference_format.py`：Vancouver/APA 文本引用、BibTeX（确定性 key，重复 key 加 a/b 后缀）、RIS、Markdown 编号参考文献表。②`GET /research/references/export?format=...&claim_id=&q=`（`research.read`）返回附件；Claim 证据导出新增 Vancouver 引用列表。③控制台 Claim 证据页增加导出格式选择与「导出参考文献」链接；CLI 新增 `bacmap research reference export [--claim] [--q] [--format] [--out]`。④只处理本地已登记元数据，不联网抓取。测试基线 2710 → 2714（+4）。 | 用户要求继续下一步（引用格式化/投稿附件） |
| v1.10.88 | 2026-12-13 | **BibTeX/RIS 本地导入 + 独立文献库页面**：①新增 `research/reference_import.py`：本地解析 BibTeX（嵌套花括号/引号/`and` 作者）与 RIS（多记录/AU/PY/DO/AN），自动识别格式；上限 2 MB/1000 条；缺标题条目记 errors 不阻断。②导入逐条走 `ReferenceService.add_reference`，DOI/PMID 自动去重。③新增 `POST /research/references/import`（`research.write` + CSRF）；CLI 新增 `bacmap research reference import <file>|--text [--format]`。④控制台新增 `/console/research/references`（检索/登记/批量导入/导出），研究页增加「文献库」入口。测试基线 2714 → 2718（+4）。 | 用户要求继续下一步（本地文献库工作流补齐） |
| v1.10.89 | 2026-12-13 | **可选 DOI/PMID 在线元数据导入（默认关闭）**：①新增 `research/reference_lookup.py`：DOI→Crossref、PMID→NCBI E-utilities（失败回退 Europe PMC）；标识符严格校验后拼入固定 HTTPS URL，超时 15s，响应上限 4 MB；禁用时抛 `LiteratureDisabledError`，上游失败抛 `LiteratureLookupError`。②默认**不出网**，仅 `BACMAP_LITERATURE_ONLINE=1` 时启用；出网载荷只有 DOI/PMID（D0/D1），不发送本地菌株/样本/化验/患者数据。③新增 `POST /research/references/lookup`（`research.write` + CSRF；禁用 403/非法 400/上游 502）；CLI 新增 `bacmap research reference lookup --doi|--pmid`；文献库页面增加在线查询表单与开启提示。④导入仍走 `ReferenceService`，DOI/PMID 去重。测试基线 2718 → 2724（+6）。 | 用户要求继续下一步（P5 可选在线元数据导入，默认关闭） |
| v1.10.90 | 2026-12-13 | **研究待办中心**：①新增 `GET /research/worklist`（`research.read`）聚合 proposed/supported Claim、draft AnalysisPlan、当前用户有未读命中的热点、pending_review 导入提案与 `awaiting_approval` 任务，返回 `{claims,plans,hotspots,imports,task_approvals,totals}`；不返回任务 params/敏感载荷。②控制台新增 `/console/research/worklist`：KPI 计数与分节表格，链接到 Claim 证据页/Study/热点/导入/任务；研究页增加「待办」入口。③按登录主体与未读状态过滤；user 仍被研究前缀硬拒绝。④这是 P6 的 researcher 工作入口收尾，不改变任何审批门。测试基线 2724 → 2725（+1）。 | 用户要求继续下一步（P6 研究待办/审计入口） |
| v1.10.91 | 2026-12-16 | **全仓代码质量审计 P0/P1 修复批次**：①安全/数据边界：Bearer API 令牌（Authorization 头）写请求不再要求 CSRF cookie（cookie 会话仍需）；`cloud_allow_d3` 废弃并忽略，cloud D3/D4 仅 debug 双开关；持久化聊天历史仅在策略上限为 D4 时回放；ACP 权限默认拒绝且不再把含 `bacmap` 的标题当只读；`tool_selection.yaml` 名称/库/scheme 在加载与工作流启动时 fail-closed 校验并对 shell 参数加引号；remote BLAST 按 ADR-16 禁用；`bio_seq_ops`/`bio_fastq_qc`/`bio_seq_convert`/`bio_blast`/`bio_verify_result` effect 修正为 WRITE（MCP 读/算 21→16）；`bio_cgmlst` 校验 sample_id；AMR 总结图退出 MCP 且 run_id/out_dir/tree_edges_path 限 BACMAP_HOME；湿实验提案/导入剥离引擎参数且 `engine.submit` 强制覆盖 home/submitted_by；投稿包限 D0–D2 且 artifact 限 research 目录、旧 GET 路由改用临时目录不删版本历史；isolate 补关联校验 owner；引用门忽略调用方 `known_citations`，只使用已审核本地文献；任务通知按主体归属过滤；工作流 SUCCESS 内 CANCELLED 映射为 CANCELLED；DAG 外部状态读取改为 DBOS step 以保证重放对齐；advstats `data_path` 校验/转义；hotspots `contains_any` SQL 预筛改 OR；`ops restore` 与 `ops events --json` 修复。②研究正确性：Fisher 大表退化边界返回 1；经典 session 继承 Study data_class 并校验 cohort/plan 同 Study；计划要求 cohort 同 Study；Claim `rejected`/`approved_for_export` 为不可变终态并在 store 层复验等级/措辞门；advstats `alpha` 驱动 CI、matching 必填 outcome 且匹配计数修正、KM 分层中位数、n_used 用拟合样本量；回归解析拒绝 NaN/inf 与非 0/1 结局；基准 manifest 强制 SHA-256 且路径不越界；确定性验证器/NLI 读取全部 AMR/毒力/质粒面板和 dict MLST。迁移成本：无 schema 迁移；旧 `cloud_allow_d3` 被忽略。测试基线 2725 → 2756（+31）；lint/typecheck/contracts/docs-build 全绿。 | 20 模块只读代码审计 P0/P1 修复 + 实施验证 |
| v1.10.92 | 2026-12-16 | **全仓代码质量审计 P2/P3 与测试质量收尾批次**：关闭 20 模块只读审计剩余全部 P2/P3 及跨模块遗留项。①安全/所有权/并发：登录限速改为有界 TTL 并覆盖表单/API/accounts/personal；表单登出撤销服务端会话，accounts/personal `/login` 重定向控制台登录；事件可见性 SQL JOIN 任务解除 500 上限并修复空页游标；研究路由逐路由 RBAC 与类型化错误映射；`/gvixb` HTML/API 拒绝普通 user 并校验权限；selection options 管理/精简 payload 分流并单次读取目录；导入审批先原子占用再提交失败回滚；湿实验更新校验生效 subject 归属，`isolate_create` 不重链也不认领既有无主 isolate；引用增删在 store 层强制 `approved_for_export` 锁；DOI 统一规范化并新增 research migration 18（合并大小写重复 DOI、重建 `lower(trim(doi))` 唯一索引）；在线文献查询加固定 HTTPS 主机白名单、重定向拒绝和 DataPolicy 校验，capabilities 暴露 `literature_online`/`literature.online`；研究表单路径限制在 home，草稿上传先限额再读取并移入线程池，写操作记录真实 actor；Markdown 拒绝反斜杠/控制字符 URL；Web shutdown 回收聊天运行时与外部后端进程。②工具/工作流：`bio_compare_runs` 缺摘要不再判 IDENTICAL；失败重跑不复用旧产物；motif 严格 IUPAC 校验；`bio_tool_selection_options` 限制 selection 路径并移除调用方路径参数；本地 BLAST DB 侧车/可执行解析/临时文件清理；fastq_qc 全文件 adapter QC；review_flags SQL 过滤与 limit；工具注册表 28→26（移除无入口的 `bio_add_metadata`/`bio_add_lab_result`，写工具 12→10）；Kraken 物种匹配与预检 selection 解析；gspec/DEC 超时与临时文件清理；gmlst 失败显式记录并保留 stderr；IQ-TREE 线程/内存声明；cgMLST cohort 默认规则常驻；批次临时目录隔离；SNP 混合 indel 过滤；失败 cgMLST stub 不进 cohort；SNP plan 激活/空 BAM 拒绝与 shell 路径引用。③存储/任务：排序 tiebreak；最后管理员保护、改密与令牌撤销原子化及唯一 `token_id`；迁移备份并发安全；catalog 身份/owner 同步与连接关闭；chat 关联规范化表迁移 11；schema 拒绝更高版本；知识库 FTS 迁移 2；strain index rebuild/N+1/owner self-heal；run purge fail-closed 与审计先行；基线面板基因、datasets kind、file artifact 版本与 UTC 事件；未知 workflow 状态 fail-closed；DAG 单 DBOS step 重放；审批/取消/恢复原子与进程/沙箱清理；终态化/通知/事件同事务；取消/preflight 非记忆步骤；进度最佳努力；回调锁/SSRF；DBOS runtime 检测；reanalyze 分页与 base 校验；mining gate；事件幂等；计划生命周期状态与事件同事务。④研究/热点/文献/DAG：power alpha CI；numeric audit/配置/发现预算/回归溢出；共享实验室表型加载与 MH n；通用研究未知解析与事务审批；自定义图附件防覆盖；cohort/plan/session 校验；热点 prefilter 日期数值跳过 SQL、标本/分离株 labs、per-user unread、queryer 报告/Claim 范围；在线查询 SSRF/DOI 规范化；BibTeX 转义；匹配跨 run 去重；mining 分页与背景剔除；DAG forest 图、图链接、确定性/版本固定、dagstore 重跑清理/原子写、PNG/FASTA/沙箱清理、渲染统一与账本 data_class；⑤Agent/前端/测试：LLM 共享 ceiling/并发/超时/重试/配置校验/有效 JSON prompt/流式 delta；ACP/Pi 子进程生命周期、权限应答、取消、EOF、自动解读游标、卡片/附件模型与关闭回收；role.yaml 工具/任务类型/fs_scope/network 策略接入聊天、计划、解读与 miner 沙箱；沙箱进程组/容器超时清理、镜像校验、访问面路径解析、harness skill 原子安装；控制台保守权限 gating、聊天草稿隔离、热点分页、Markdown URL、401/登录、排序 tiebreak、共享 auth、证据等级、助手上下文与在线查询禁用提示；测试质量 12 项（真实 record→match 断言、精确 worklist/RBAC/挖掘统计/SHA256/PMID/502/API 404 断言、导入边界、共享 conftest fixture、删除 2 个过期 `.step3` 死快照、BibTeX 不平衡花括号 ValueError）。迁移成本：data 10→11、knowledge 1→2、research 17→18（research 18 合并重复 DOI 并迁移 claim links），无破坏性 schema 变更；测试基线 2756 → 3081（+325）；lint/typecheck/contracts/docs-build 全绿。 | 20 模块只读代码审计 P2/P3 收尾 + 测试质量修复 + 跨模块验证 |
| v1.10.93 | 2026-12-16 | **二次第一性原理审计修复批次（20 模块复核）**：关闭 P0 数据红线/正确性缺陷与 P1/P2/P3 结构性问题，不改变冻结决策方向（ADR-16/ADR-20/ADR-21 更严格）。①安全/数据边界：`bio_diagnose` 改为 D2 并限制日志路径到受控 Snakemake 日志目录、输出脱敏；LLM 网关在发送时按分类结果再次执行数据分级/端点校验；外部 Harness 子进程隔离环境变量与工作目录；MCP `bacmap_task_status`/`result` 校验任务归属，`bacmap_record_data` 使用标准主体，本地弹窗确认展示完整计划参数/脚本/路径/输入指纹并校验创建者，HTTP 拒绝非回环绑定，capabilities 返回 read_only/写入/本地确认可用性。②核心/任务正确性：物种规范名与无血清型方案判定、gmlst JSON call_type（partial/closest）、NLI 矛盾率与全名/规范化、cgMLST 低覆盖与 closest、gspec/AMR 报告严格 schema、资源预检路径与 AMRFinderPlus 选择一致；全部工作流取消/暂停守卫、typed submit、确定性 task_id 冲突拒绝、审批完成意图与幂等发布、挖掘/产物 manifest、reanalyze 冷产物展开与压缩、record 批次原子/幂等与 CAS、DAG 缓存 data_class。③存储/接口：run manifest 与库跨源校验、索引确定性重建/归属全量对账、baseline 发布门 QC 复核与 `baseline.sqlite` 迁移 2（source_task_id 幂等）、data/knowledge 迁移字面量快照冻结、账户撤销与并发线性化、聊天消息最新窗口/游标/顺序、知识库中文 FTS；Web SSE 重鉴权、CSRF/所有权/RBAC/线程池、统一 API 错误包裹；前端事件游标/任务等待/登录回跳/挂载前缀/聊天状态机/分页与空态。④研究/文献/热点：统计 Fisher/MH/外部验证/advstats 失败产物、研究接收范围与 data_class/Claim 证据与状态 CAS/冻结计划哈希、热点增量匹配/失效/迁移 19 唯一约束、热点报告/Claim 导出哈希校验与 Markdown 防注入、参考文献规范/BibTeX-RIS/DOI-PMID/在线查询 SSRF、DAG 产物数据级别/图附件校验/报告方向/系统发育字段、角色与沙箱镜像/路径/网络策略、计划器约束校验；CLI/TUI 备份纳入 `research/`/`artifacts/`/tool_selection/restore 清单校验与终端转义/签批。⑤治理：冻结文档标题/修订表去重排序并新增本修订，测试基线 3081 → 3512（新增二次审计回归与跨模块集成测试）；文档/双语参考同步，前端静态控制台重建。迁移成本：research 18→19（清理重复热点命中并建 subject 唯一索引）、baseline 1→2（`baseline_releases.source_task_id` 列与唯一索引）；其余迁移版本不变、无破坏性 schema 变更。 | 20 模块二次第一性原理只读评估 + 17 并行修复批次 + 跨模块集成验证 |
| v1.10.94 | 2026-12-17 | **ADR-04 工具契约类型化落地（26/26）**：删除手写 `tools/schemas.py`，新增 `tools/models.py` 为全部 26 个注册工具声明严格 pydantic 输入模型（`extra="forbid"`、枚举/范围/数组/默认值/字段描述），JSON Schema 由模型生成并作为 MCP 与内置 chat 的唯一参数契约；每个 `ToolSpec` 声明 `input_model` 与返回统一 `ToolResult(ok,data,error,evidence)` 的 `typed_handler`，MCP/chat 不再直接调用 legacy handler，同时保留 legacy wire payload 兼容层与模块级 JSON 字符串辅助函数供旧调用方/测试使用。`tools/typed.py` 负责 legacy 实现到 typed 契约适配并提取 GOM/文件证据引用；注册表导入期自检强制所有工具具备输入模型（无 legacy schema）、`extra=forbid` 与描述元数据。工具版本升至 0.2.0；测试新增 typed 契约/非法输入/未知字段拒绝/ToolResult 信封回归，基线 3512 → 3514（+2）；文档同步。迁移成本：无数据库迁移；MCP/chat 参数校验从此严格拒绝未知字段与非枚举值，旧客户端需按生成 schema 传参。 | 第二次评估 P1（ADR-04 类型化工具契约）+ 推荐实施顺序（契约层→read/query→compute→write→清理 legacy） |
| v1.10.95 | 2026-12-17 | **后台数据库管理增加更新能力**：`/console/admin/databases` 三个页签除安装/下载外，为已安装/已就绪/已下载目标提供「更新」按钮：gspec 执行 `gspec db fetch -d <name> --force`，gside 已就绪 default 层重新执行 `gside db setup --tier <layer> -f json`，gmlst MLST/cgMLST/wgMLST 已下载方案执行 `gmlst scheme update -s <scheme> --format json`。后台 `DatabaseInstallService` 增加 `action=install|update` 任务元数据与命令编排，新增 `POST /api/v1/selection/databases/{name}/update`、`/selection/gside/{layer}/update`、`/selection/gmlst/{scheme}/update`（admin + CSRF + 单任务并发；未安装目标返回 409），前端轮询显示安装/更新状态、失败重试文案与刷新按钮，参考 API/界面/任务文档双语同步。迁移成本：无数据库迁移；旧客户端无需变化，仅新增可选接口。测试基线 3514 → 3516（+2：更新命令与更新 API 回归）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（后台数据库管理特别是 gmlst MLST/cgMLST 除下载外需要更新按钮） |
| v1.10.96 | 2026-12-18 | **Web 控制台视觉重设计：INK 2.0 生物发光观测台**：默认暗色主题从通用仪器面板升级为深海墨绿画布 + 荧光黄绿交互光 + 水青/琥珀/珊瑚数据色的完整设计系统（`tokens.css` 新色板/数据色板/状态语义/字体栈/圆角与阴影；新增暗色专属 `styles/themes/ink.css` 并限定 `:root[data-theme="dark"]`）。侧栏新增品牌副标与 LOCAL NODE 状态卡，顶栏加入 LOCAL 信标；页面标题增加观测台等宽眉题；卡片/KPI/表格/按钮/输入/徽章/空态/弹层与命令面板统一精修；仪表盘新增纯内联 SVG 的轨道式观测台英雄区（实时任务表盘 + 菌株/基因组对象/待审批遥测 + 慢速轨道/脉冲动效，移动端隐藏视觉），物种型别面板按指标着色；登录页改为分屏编辑式展示（品牌宣言 + 轨道图案）与聚焦访问卡，窄屏折叠为顶部横幅。PAPER/MIST 继承语义 token 与新构图；CONCRETE 保留方形粗野主义与既有海报首页并隐藏新英雄区；内置主题ID `dark/light/gray/mist`、第三方主题 CSS 契约、API 与数据流均不变。并补充图标与显示优化：全站页面标题图标磁贴、卡片/分区标题图标、状态/计划/门禁图标徽章、任务类型图标磁贴、侧栏分组图标、顶栏首页图标面包屑、数据库页签/统计条及研究/待办 KPI 图标磁贴，全部操作按钮补齐图标。迁移成本：无数据库迁移、无接口变更、无破坏性主题契约变化；旧第三方主题继续通过标准 token 生效。文档 `DESIGN.md` 重写并双语同步界面/主题/README/CHANGELOG；测试新增 2 条 INK token 与作用域契约（并把 `ink.css` 纳入零外联检查），基线 3516 → 3518；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（默认 Web 界面缺乏审美，需达到获奖级设计水平并先调用设计 skill） |
| v1.10.97 | 2026-12-18 | **Web 任务页 XLSX 测序数据登记表 + 物种码说明**：①任务页新增「XLSX 模板」下载（`GET /api/v1/sample-sheet/template.xlsx`；生成标准 `samples` 工作表与「填写说明」：列 `sample/species/R1/R2/longread/assembly/isolate/platform/specimen`）和「提交任务」抽屉中的模板下载/选择工作簿上传（`POST /api/v1/sample-sheet/import`，multipart `file` + 可选 `panel_databases`，`task.submit` + CSRF；Role.USER 校验既有 library/isolate/specimen 归属）。校验 sample ID 唯一/长度、R1/R2 成对、至少一种输入模态、路径存在、中英文表头别名，上限 5 MB / 1000 行；物种经 `normalise_sample_sheet_row` 归一为三字母码（推荐 `SAL`/`ECO` 等；当前 gside 的 `Salmonella_enterica` 解析为 `SAL`，明确不识别 `SEN`；留空为 `UNK`）。②上传只保存原始工作簿与解析结果到 `uploads/sample_sheets/<id>/`，**不直接写 samples.tsv**：`AnalyzeParams` 新增第四种互斥输入 `sample_sheet_id`（32 位十六进制，仅服务端上传接口生成），`analyze_workflow` 首步 `_step_register_inputs` 调用 `register_sample_sheet_rows`/`register_sample_sheet_file` 以与目录登记相同的幂等/冲突规则合并（同内容复用、补空模态允许、改已有文件报错），保持 ADR-07 写操作只在任务层。③`resolve_species` 对 `SAL`/`Salmonella`/`Salmonella_enterica`/`Salmonella enterica` 均返回 `SAL`，`SEN` 返回 None；CLI/文档示例改为 `--species SAL`，双语同步 `docs/guide/interfaces|tasks|data`、`docs/reference/api|cli`、`getting-started/configuration`、`concepts/data-model`、README 与 CHANGELOG。迁移成本：无数据库迁移、无破坏性接口变更（新增模板/上传接口与 analyze 参数）；测试基线 3518 → 3524（+6：模板内容、上传→任务→任务内登记、非法行/物种/扩展名拒绝、登记幂等与冲突、AnalyzeParams 互斥校验、Role.USER CSRF 与归属拒绝）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（确认 `--fastq-dir --species` 应填 gside 的 `Salmonella_enterica`/SEN 还是旧 Salmonella；Web 任务页下载 XLSX 模板填写上传登记新测序数据，不再手改 samples.tsv） |
| v1.10.98 | 2026-12-18 | **物种码细分（沙门/志贺）+ 任务提交抽屉重设计**：①移除 Salmonella/Shigella 属级覆盖；纯属名按属名前 3 字母得 `SAL`/`SHI`，种级按“属名首字母+种名前 2 字母”：`SEN`=肠道沙门菌（*S. enterica*）、`SBO`=邦戈尔沙门菌（*S. bongori*）、`SDY`/`SFL`/`SBY`/`SSO`=痢疾/福氏/鲍氏/宋内志贺菌。`Shigella boydii` 规则结果 `SBO` 与用户指定的邦戈尔沙门菌 `SBO` 冲突，故显式消歧为 `SBY`；旧 `Shigella_EIEC` 标签仍映射 `SHI`。`pathogens.yaml` 新增 6 个种级条目（44 个码）：SEN 复用 `senterica_1`/`senterica_2`/`sen_sero`/`snp_group: salmonella`；SBO 仅登记 AMRFinder `Salmonella`；4 个志贺菌种复用 `ecoli_1`/`ecoli_2`/`shi_sero`/`snp_group: ecoli`；`species_canon` 保持 Salmonella/Shigella 规范展示名并把别名解析到新码；`cgmlst` 阈值配置（含 fixtures）补 SEN/SDY/SFL/SBY/SSO；XLSX 模板/校验提示与五语文档、CLI 示例改为 `--species SEN` 等（v1.10.97 的“SEN 不可识别”由本修订更正）。②任务提交抽屉改为参照 AI 助手的直角右侧栏：全主题 `border-radius: 0`，桌面在顶栏下对齐、移动端全高，44px 紧凑顶栏；任务类型/数据来源（已登记 ID / XLSX 登记表）用按钮组，筛查数据库用可切换 chips（含默认重置），模板下载/上传/移除用按钮；移除全部大段内联提示，说明移入 hover `title`，内联仅保留错误与加载/文件状态；静态控制台重建，`DESIGN.md` 与双语文档同步。迁移成本：无数据库迁移、无破坏性 API 变更；旧 `SAL`/`SHI` 仍作属级码兼容；测试基线 3524 → 3527（+3：物种码 2 条 + 抽屉直角/hover 契约 1 条）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户裁定（沙门菌属 SAL/肠道沙门菌 SEN/邦戈尔沙门菌 SBO；志贺菌属 SHI 及 4 群按属首字母+种前 2 字母；任务提交右侧页面不要圆角、参照 AI 助手、按钮组 UI 且提示文字放 hover） |
| v1.10.99 | 2026-12-18 | **任务提交抽屉占满窗口高度（澄清 v1.10.98）**：任务提交弹出页虽然沿用 AI 助手右侧栏的直角/无圆角与按钮组/hover 提示风格，但提交任务不需要顶栏保持可见，因此去掉桌面端顶栏下偏移，统一 `top: 0; height: 100dvh` 占满整个窗口高度并覆盖顶栏（移动端同为全高）。更新 `TaskDrawer.vue`、直角/hover 契约测试、`DESIGN.md`、`frontend/README.md` 与双语界面文档；无数据库迁移、无接口/行为变更；无新增测试，基线保持 3527；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户澄清（参考 AI 助手样式，但提交任务不需要显示顶部工具栏，弹出页面可占据整个窗口高度） |
| v1.10.100 | 2026-12-18 | **任务提交抽屉仅显示已安装筛查数据库**：任务提交抽屉的筛查数据库按钮组按 `/api/v1/selection/panels` 的 `panel_options[].installed` 过滤，只展示本机已安装的 gspec 面板库；未安装库不再显示（也不再有 `!` 提示）；管理员默认选择同样过滤为已安装库，避免默认把未安装库带入任务；无已安装库时显示简短状态“暂无已安装数据库”并把提示放在 hover title。更新 `TaskDrawer.vue`、`test_theme_contracts.py` 断言、`DESIGN.md`、`frontend/README.md` 与双语 interfaces/tasks 文档。迁移成本：无数据库迁移、无接口变更；测试基线保持 3527；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（筛查数据库只显示已经下载安装的数据库，没有下载的不用显示） |
| v1.10.101 | 2026-12-19 | **curate 提交前预览与面板内补元数据**：①新增只读端点 `POST /api/v1/curate/preview`（直接运行 `baseline.build_candidate` + 特征库发布门，不建任务、不写 `baseline_candidates`；角色门与提交 `curate` 一致：`task.submit` + CSRF、Role.USER 403；`scope` 经 `CurateParams` 校验；为 `metadata_ok` 排除项附带 `missing` 必填字段提示）与 `GET /api/v1/tasks/{id}/baseline-candidate`（已持久化候选，非 curate/未写入 404），两处共用 `interfaces/web/curate.py::candidate_view`，测试断言同一 scope 下视图逐字段一致（所见即所签）。预览不绕过门：发布仍只经 `curate` 任务 → 发布门 → 人工签名（ADR-07/19）。②提交抽屉 `curate` 分支改为「范围 → 预览 → 提交」：新增手绘 ARIA 1.2 可搜索下拉 `SpeciesCombobox.vue`（不引入组件库；选项来自 `/api/v1/species`，剔除 `Unknown`，附样本/实体数）写 `scope.pathogen`，高级 JSON 折叠保留并双向同步；新增 `CurateCandidatePanel.vue`（漏斗 KPI / 发布门徽章 / 纳入·排除·代表运行页签 / 原因筛选），交互模式可在排除行内补录缺失的分离日期 / 省份（或城市）/ 样本来源（走既有 `/wetlab/isolates/{id}/metadata` 的 record 任务，`replace=false` 合并，不新增写路径）并自动重新预览，代表运行多候选时行内切换；`empty_candidate` 时禁止提交；预览步骤抽屉加宽到 `min(760px, 100vw)`。任务详情页在左侧主栏（审批签名卡片之前）显示同一份冻结候选。③`CurateScope` 补齐 `representative_dataset: dict[str, str]`（非空键值校验）——该字段早已由 `build_candidate` 实现并见于文档，但类型化模型缺失，CLI 与计划路径此前被 `extra_forbidden` 拒绝。④`scope.pathogen` 匹配改为大小写与下划线/空格不敏感子串，并接受只写到属的旧 verdict（`Salmonella` 被 `Salmonella enterica` 命中；不同种互不匹配）。⑤`_map_workflow_outcome` 兼容单数 `gate`，curate 待审批任务 `message` 不再是 `{}`。迁移成本：无数据库迁移；新增两个只读端点；`CurateScope` 新字段默认 None 不改变既有计划指纹；测试基线 3527 → 3546（+19）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（curate 的 Web 选择体验：先用现代化交互做深度方案讨论；确认：Tier 1 与发布历史页分开、只拦 `empty_candidate`、排除项直接在面板内编辑） |
| v1.10.102 | 2026-12-19 | **特征库页与 `bacmap baseline`**：①新增 `/console/baselines` 页（「证据链」分组，管理员/分析员/研究员）：KPI（当前版本、已发布版本数、当前纳入菌株、待签批候选）、构建中/待签批的 curate 任务（带「去签批」链接）、发布历史表（版本、发布时间、发布人、纳入/排除、范围、父版本、来源任务）、版本详情（`?version=N`，复用 `CurateCandidatePanel` 候选清单 + 病原×年份×地区×来源聚合快照）与「构建新版本」——此前 `baseline_releases` 除了测试之外在 Web/CLI 都无处可见。②新增只读端点 `GET /api/v1/baselines`（新→旧摘要 + `latest`）与 `GET /api/v1/baselines/{version}`（摘要 + 同一 `candidate_view` + 聚合统计），门控 `DATA_READ_ALL`（特征库聚合全库菌株）；两者与 CLI 输出都**不包含审批 `signature`**（签名是凭证，只显示发布人）。`candidate_view` 迁入 `interfaces/views.py`（接口层共享只读视图，Web/CLI 同源）；`store/baseline.py` 新增 `release_summary()` / `get_release_view()`，`list_releases()` 增返 scope/stats/父版本/来源任务（既有调用方只读 version，兼容）。③CLI 新增 `bacmap baseline list|ls` 与 `baseline show <version>`（`--json`，只读不启动引擎）。④提交抽屉提升为全局组件：`AppShell` 经 `composables/useTaskDrawer.ts` 挂载一次，任务页行为不变，特征库页在当前页打开并预填 curate（`?new=<pathogen>` 深链接）。发布流程不变：仍只经 `curate` 任务 → 发布门 → 人工签名（ADR-07/19），本修订只增加读路径与入口。迁移成本：无数据库迁移；新增两个只读端点与一个 CLI 命令组；测试基线 3546 → 3556（+10）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（Tier 2：特征库发布历史页，与 Tier 1 预览闭环分开实施） |
| v1.10.103 | 2026-12-22 | **gside 旧版 CLI 清理与 bacmap 调用同步**：gside 移除隐藏的 `species`、`db status` 命令、`db setup -t/--tier` 以及 `panel`/`mash_refseq` 旧模式与层前缀；仅保留 `scan`、`db list|setup|add|check|index`、规范 `-m` 模式、规范 `-d LAYER:NAME` 与 `db setup -d`。bacmap 改用 `gside scan --mode ...` 登记 FASTA 物种；`gside_species.py` 原样传递规范模式（配置/命令行拒绝旧别名）；当模式或升级阶梯可调用 `gtdbtk`/`all` 时强制要求 `--gtdbtk-ncbi-metadata`（工作流解析期与适配器双重校验，缺 metadata 快速失败，不再回退 GTDB 标签）；Web 数据库安装改用 `gside db setup -d <layer> -f json`。当前文档同步；无数据库/API 迁移；测试基线 3556 → 3571（+15）；lint/typecheck/contracts/docs-build 全绿。 | 用户要求（移除 gside species 等旧版命令，并让 bacmap 调用方改用最新 CLI；gtdbtk 模式必须带 NCBI metadata） |
| v1.10.104 | 2026-12-22 | **Snakemake 物种鉴定多模式与可选 CheckM2/GTDB-Tk 验证**：①`AnalyzeParams`/计划/CLI/Web API 新增 `species_mode`（`marker/ani/mash/sourmash/gtdbtk/all`）、`species_escalation`、`species_mode_max`、`taxonomy_validation`，省略继承部署 `config.yaml`；CLI `task submit` 增加对应开关，`run_analysis.py` 同步；Web `POST /api/v1/tasks` 仅 analyze 接受（其他任务 400），提交抽屉新增「鉴定与验证」原生下拉网格（首项部署默认，未改不发送），静态控制台重建。②`species_identify` 经 `gside_species.py` 原样转发规范模式、`--threads`（`species_threads`，受顶层 `threads`/主机预算裁剪）与超时（每档 3600 s）；模式或阶梯可达 `gtdbtk`/`all` 时仍强制 `--gtdbtk-ncbi-metadata`（`species.smk` + 适配器双校验，缺文件快速失败）。③恢复可选 `rules/taxonomy.smk` + `scripts/run_taxonomy_validation.py`（澄清 v1.4.10：不作算法、仅薄适配）：显式请求时在独立 `taxonomy` 环境调用 `gside validate`（CheckM2 完整度/污染 + GTDB-Tk 分类），写 `{sample}/taxonomy/validation.json` 并嵌入最终 `summary.steps.taxonomy_validation`（prelim 不含）；非零退出/缺库/缺工具使规则失败并删除半成品输出；helper 同步 `CHECKM2_DB`/`CHECKM2DB` 与 `GTDBTK_DATA_PATH`/`GTDBDB` 别名、优先 taxonomy 环境 `gside`；`taxonomy_env.py` 探测独立环境（`BACMAP_TAXONOMY_BIN` 可覆盖）。④config/校验新增 `species_threads`、`taxonomy_threads`、`taxonomy_validation`、`resources.checkm2_mb`（8192）、`resources.gtdbtk_mb`（65536）；验证规则内存取 `max(checkm2_mb, gtdbtk_mb)`（顺序执行且经主机预算裁剪）。预检检查验证/gtdbtk 模式所需 CheckM2/GTDB-Tk 数据库、metadata 与工具箱工具并逐项命名缺失。资源方案仍只在任务启动时按实时 CPU 负载/可用内存计算；运行中动态调线程/内存不支持（Snakemake 资源声明是调度估计、非 cgroup 限制，`gside validate` 无运行中调参接口），文档明确需重新提交或启动前改配置。迁移成本：无数据库迁移、无破坏性 API 变更；新增可选任务参数与工作流规则；测试基线 3576 → 3603（+27）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 用户要求（Snakemake 支持显式请求 CheckM2+GTDB-Tk 组装质量/分类验证，以及 ani/mash/sourmash/gtdbtk/all 物种鉴定模式而非仅 marker；关注多线程/内存管理与负载调整可行性） |
| v1.10.105 | 2026-12-23 | **全仓代码质量与 AG-UI 专项审计 P0–P2 修复批次**：不改变既定冻结架构方向，集中关闭 5 路并行代码审计与 AG-UI 评估发现的全部 P0/P1/P2 安全、协议、并发与可靠性缺陷。①AG-UI 后端：`DELETE /chat/sessions/{id}` 先校验属主再查活跃与杀子进程；新增 `ChatActor.internal_role` 解除 Web `Role.ANALYST` 与内部 `analyst.role.yaml` 碰撞；补齐 `_PlanTooling`/`_TaskTooling`/工具返回发送前分级、CSV/TSV 附件抽样分级及跨后端外部历史过滤；事件循环内同步 SQLite/DBOS 下沉 `asyncio.to_thread`、`ChatOrchestrator` 按应用缓存使 `_builtin_availability()` 生效；ACP/Pi 提至 16 MiB `StreamReader`、消 Pi 双终态、修 ACP 过早结束工具与 HTTP+SSE 多行帧/就绪竞态、补有界队列/`stdin.drain`/池 TTL 与上限回收/删会话清工作目录/15 s SSE 心跳；`agui.py` 补齐 `Step*`/`Activity*`/`MessagesSnapshot` 与错误脱敏，`RunBody` 支持 `threadId`/`runId` camelCase 别名；`auto_interpret` 读真实 `task_type` 并复用 RBAC。②AG-UI 前端：修 INK 2.0 气泡对比度（`var(--on-accent)`）、`useChat` 单调 `runSeq` 同步竞态、`TOOL_CALL_END` 与 `TOOL_CALL_RESULT` 分离、思考自动折叠与多段文本分段、`agui.ts` 断流检测/异常隔离/keepalive；合并双 `EventSource` 为单例并收口登出清理；新增 `lib/storage.ts` 封装 `localStorage`；修 `ChatDrawer` `Escape` 劫持、`ChatFigureCard`/`ChatPlanCard` 缺陷、加固 `markdown.ts` 并清多视图计时器；重建静态控制台并新增 11 项 Node 原生单测（零新增 npm 依赖）。③Core/Store/Tools/Workflow：修 `bio_variant(consensus)` 崩溃与 `bio_blast`/`bio_variant(query)` 8 KB 截断、FASTA `"UNK"` 跳过升级、沙门氏菌血清型污染 `steps.dec`、ADR-04 模型缺字段、报告 HTML 未转义、v1.10.72 面板 schema 漂移、`core/` 逆向导入；统一 SQLite 超时/锁/原子写与 `closing()`、子进程超时/进程组清理、损坏摘要容错、`_find_orfs`/`_seq_kmer_count` 修正、SQL `IN` 分批与 TOML 告警。④Tasks/Research/Interfaces/Agent：XLSX `Role.USER` 路径与跨用户文件占用校验、MCP 科研路径隔离/DAG 属主校验/`_default_profile()` 双开关、`/specimens/assign` 经 `TaskType.RECORD`；修 DAG Checkpoint `PAUSED` 终态化、`analyze`/`mine` `@DBOS.step()` 确定性、`PlanService.confirm()` 并发防重提与 CAS、`dag_engine` 并行波次竞态；统一文本分级与 `LlmGateway.structured()` 发送前复核、`draft_file` 路径与 SHA-256 校验、内联 SVG `sandbox` CSP、`TASK_STATE` 携带 `task_type`、停机回收后台线程与有界 `TaskNotifier._last`。迁移成本：无数据库迁移、无破坏性 API 变更；测试基线 3603 → 3678（+75 后端 pytest + 11 前端 Node 单测）；lint/typecheck/contracts/docs-build 与前端构建全绿。 | 5 路并行代码质量审计与 AG-UI 专项评估 P0–P2 整改 + 实施验证 |
| v1.10.106 | 2026-12-23 | **分类命名标准化（gside ↔ bacmap）**：gside marker `default` 按当前 NCBI 分类名审计并更新两个陈旧标签：`Mycoplasma_pneumoniae` → `Mycoplasmoides_pneumoniae`（taxid 2104）、`Haemophilus_parainfluenzae` → `Parahaemophilus_parainfluenzae`（taxid 729）；48 条 default 规则全部核对，`cpin` 保留识别网/上报标签不动。ANI 面板 78 个规范标签全部确认当前 NCBI 科学名；mash 确认来自 RefSeq/NCBI 快照。bacmap `pathogens.yaml` 的 MPN 增加 `Mycoplasmoides_pneumoniae` 为当前标签并保留 `Mycoplasma_pneumoniae` 迁移别名；`species_codes.GSIDE_MARKER_LABELS` 与测试同步。`gside_species.py` 顶层 `species` 始终采用 gside `verdict.species`（各层原生命名：sourmash/GTDB-Tk 为 GTDB 命名层）；GTDB-Tk 即使带 NCBI 翻译也保持 GTDB 物种名，`ncbi_species` 仅作辅助字段保留，`--gtdbtk-ncbi-metadata` 对 gtdbtk/all 仍为必填。迁移成本：无数据库迁移、无破坏性 API 变更（保留 `ncbi_species`，旧 MPN 标签仍接受）；基线 3678 → 3680（+2 回归测试）；lint/typecheck/contracts/docs-build 全绿。 | 用户要求（marker default 全部采用 NCBI 物种名，cpin 暂不处理；确认 ANI/mash 采用 NCBI 名称；sourmash 与 GTDB-Tk 采用 GTDB 命名）+ 实施验证 |
| v1.10.107 | 2026-12-24 | **P3 架构质量治理、AG-UI 能力升级与身份删除写路径收口**：在严守 ADR-02/ADR-07/ADR-16/ADR-21 红线前提下完成第三阶段 AG-UI 交互能力升级与 P3 结构治理。①AG-UI 能力升级：`PageContext`/`RunBody` 支持结构化 `filters`/`selected_ids`/`summary`/`data_class` 及标准 `context`/`state`/`tools`，云端 D1 细粒度脱敏并在 `STATE_SNAPSHOT` 上报 `context_redacted`，前端新增 `usePageContext.ts` 接入 5 大工作台视图；新增白名单只读/预填 UI 工具（`bacmap.ui_action`：`ui_navigate`/`ui_open_entity`/`ui_prefill_task_drawer`，前端 `ChatUiActionCard.vue`，严禁写库与确认）；内置后端发射 `STEP_*`、RFC 6902 `STATE_DELTA` 与 `RunFinishedEvent(outcome="interrupt")`，前端实现零依赖 `applyJsonPatch`（防原型污染）与计划卡「确认并继续对话」；新增 `EventType.CHAT_MESSAGE`（服务端严格按 `owner_user_id` 隔离，管理员亦不可见他人对话通知）驱动 `auto_interpret` 实时刷新与未读角标；新增 `bacmap.data_card`（交互表格+CSV 导出/实体芯片/只读 Curate 预览，`ChatDataCard.vue`）。②P3 治理：补齐最后 21 个未标注函数并全局开启 `mypy disallow_untyped_defs = true`；`import-linter` 由 6 条扩至 8 条（纳入 `bacmap.agent.chat` 与 `core`/`store`/`tools` 域内分层）；新增 `store/_sqlite.py` 与 `core/summary_schema.py`；从 `web/api.py` 拆出 `web/api_research.py`；新增 `PlanService.resolve_plan_id()` 消除 CLI `_conn()` 直连；清理 `auth.py`/`web/research.py`/孤立 `SpeciesView.vue`、`ChatView` 接线重命名会话、`SamplesView`/`PlansView` 统一复用 `useTableSort`；同步 `AGENTS.md` 与冻结文档正文修订注释。③ADR-07 收口：`tasks/records.py` 新增 `IsolateDelete`/`SpecimenDelete`，`POST /api/v1/isolates/{id}/delete` 与 `/specimens/{id}/delete` 经 `TaskType.RECORD` 审计落库（保持原有响应与 404/409 语义并附 `task_id`）。迁移成本：无数据库迁移、无破坏性 API 变更；测试基线 3680 → 3711（+31 后端 pytest + 5 前端 Node 单测，总计 16 项前端单测）；lint/typecheck/contracts(8/8)/docs-build 与前端构建全绿。 | 用户确认推进 P3 治理、AG-UI 能力升级与身份删除 RECORD 收口 + 实施验证 |
| v1.10.108 | 2026-12-24 | **gside 各层统一为 NCBI 分类命名基准**：gside 新增内置 GTDB→NCBI 物种转换（`analysis/taxonomy_names.py` 与 `src/gside/data/taxonomy/` 中基于官方 GTDB R226/R232 NCBI 多数交叉表的紧凑差异表）、当前 NCBI 重命名别名（`Mycoplasmoides_pneumoniae`、`Parahaemophilus_parainfluenzae`、`Borreliella_burgdorferi`），sourmash/GTDB-Tk 默认把 GTDB 物种名转换为 NCBI 名并在 `species_raw`/`classification` 保留原始 GTDB 溯源，mash 旧 ID 经别名规范化，cpin `Borrelia_burgdorferi` 更新为 `Borreliella_burgdorferi`，并复核 marker/cpin/ANI/mash 标签。`--gtdbtk-ncbi-metadata` 改为补充完整 NCBI 谱系。bacmap `gside_species.py` 对 gtdbtk/all 重新优先采用 `ncbi_species`（NCBI 翻译），否则回退 gside 已统一的 `verdict.species`；gtdbtk/all 仍要求 metadata 以提供完整 NCBI 谱系。迁移成本：无数据库/API 迁移；不新增测试（更新断言），基线保持 3711；lint/typecheck/contracts/docs-build 全绿。 | 用户要求（检查各 tier 数据库种、属名称是否因 NCBI/GTDB 不一致冲突，并统一转换为 NCBI 分类基准）+ 实施验证 |
| v1.10.109 | 2026-12-24 | **CheckM2 + gside 双门控 SKA2 增量 SNV 溯源预警**：在严守 ADR-02/ADR-13/ADR-20 边界下补齐组装体级增量 SNV 溯源与近缘聚集预警链路。①纯领域门控与数学（`core/analysis/snv_gate.py`）：定义 `SnvGateConfig`（`config.yaml` `snv.*` 默认 `checkm2_min_completeness=90.0`、`checkm2_max_contamination=10.0`、`kmer_size=31`、`min_shared_fraction=0.8`、按物种预警阈值与 7 级 `[250,100,50,25,10,5,0]` SNP Address）、双门控判定与 `ska distance` TSV 解析；`SummaryView` 增补可选 `checkm2`/`snv` 字段。②独立轻量 CheckM2 + SKA2 工作流（`workflow/rules/snv.smk`、`run_checkm2_qc.py`、`run_ska2_build.py`）：`checkm2_qc` 复用 `taxonomy` 环境仅运行 CheckM2（~8 GB + `CHECKM2DB`，无需 64 GB GTDB-Tk），开启 `taxonomy_validation` 时自动复用 `validation.json` 不重复运行；`snv_ska_build` 仅对双门均通过的 `contigs.fasta` 调用 `ska build` 生成不可变 `profile_key="ska2:<ver>:k<k>:fasta"` 的 `.skf` 草图，未过门直接记 `skipped_gate` 并清理陈旧 `.skf`，工具或库缺失时优雅降级 `skipped_tool`（暂不向 `pixi.toml` 添加 `ska2`）；规则纳入终报而排除于 prelim 初报。③增量索引、预警与只读 API：`store/snv_index.py` 新增 `data/snv.sqlite`（v1：`snv_profiles`/`snv_distances`/`snv_alerts`，接入 `db_inventory.py`），严格按 `(species_code, profile_key)` 隔离比较；`workflow/snv_surveillance.py` 在 `_step_ingest_gom` 末尾容错入库并发射幂等 `EventType.SNV_ALERT`（`DataClass.D2`）；新增只读 `GET /api/v1/snv/alerts` 与 `GET /api/v1/snv/neighbors/{sample_id}`（`data.read_all`）。迁移成本：新增可选 `data/snv.sqlite`（自动迁移 v1），既有库/API 无破坏性变化，无 `ska`/`checkm2` 环境自动降级跳过；测试基线 3716 → 3732（+16，含真实 `ska 0.5.1` 端到端集成与 Snakemake dry-run DAG 验证）；lint/typecheck/contracts(8/8)/docs-build 全绿。 | 用户要求（仅通过 CheckM2 质控与 gside 物种鉴定门的 `contigs.fasta` 才执行 SKA2 增量 SNV 分析与近缘预警；独立轻量 `checkm2_qc` 并复用 `taxonomy_validation`；默认 90%/10% 可配；暂不改 `pixi.toml`）+ 实施验证 |
| v1.10.110 | 2026-12-24 | **模式 A 跨实验室脱敏溯源交换包（cgMLST + SKA2 `.skf`，CLI/Web/MCP 三端查询与临时比对）**：在严守 ADR-02/ADR-16（D3/D4 绝不出网、MCP 无直写入口）前提下，落地网络化实验室跨机构溯源的模式 A 基础能力。①纯领域包规范与距离（`core/analysis/trace_bundle.py`）：定义 `bacmap.trace_bundle/1`（`.bacmap-trace.zip`，成员白名单 `manifest.json` / `cgmlst_profile.json` / `sketch.skf`），内置 D1/D2 标签白名单清洗、Zip-Slip/符号链接/128 MiB Zip-Bomb 防护、全成员 SHA256 校验与 HierCC 成对 cgMLST 距离。②工作流编排（`workflow/trace_exchange.py`）：支持原子导出到 `$BACMAP_HOME/exports/trace/`（严禁导出未过 CheckM2+gside 双门控的 `.skf`）、封闭目录列表/校验/分部提取，以及临时目录解包即焚的双模态只读比对（同 `scheme` cgMLST + 同物种同 `profile_key` SKA2，绝不写入本地 GOM 或 `snv.sqlite`）。③三端接口：CLI 新增 `bacmap trace export|list|show|compare`；Web 新增 `interfaces/web/trace.py`（`POST /api/v1/trace/export/{sample_id}`、`GET /api/v1/trace/exports[/{id}[/download]]`、`POST /api/v1/trace/compare` 支持 multipart 上传与 `bundle_id`）；MCP 新增 5 项 D2 只读/计算工具（`bacmap_trace_list_exports`/`inspect_export`/`compare_export`/`snv_alerts`/`snv_neighbors`，默认 cloud D1 隐藏、仅限 `exports/trace/`）。迁移成本：无数据库迁移、无破坏性接口变更，仅新增可选导出目录与接口；测试基线 3732 → 3739（+7，含真实 `ska 0.5.1` + cgMLST 双实验室端到端及 CLI/Web/MCP 验证）；lint/typecheck/contracts(8/8)/docs-build 全绿。 | 用户要求（先做模式 A，且 CLI、MCP、Web 均提供查询导出 cgMLST/SKF 数据文件的接口）+ 实施验证 |
| v1.10.111 | 2026-12-24 | **可定制声明式 Snakemake `analyze` 分析流程与 Web 拖拽连线编排**：在不引入任意代码注入风险、严守 ADR-02/ADR-20 前提下，将固定 analyze 流程升级为可配置模板化 DAG 编排。①纯领域契约与校验（`core/pipeline/definitions.py`）：将现有 `.smk` 规则抽象为 17 个带输入/输出强类型端口与参数模式的模块，内置 `full`/`fast-surveillance`/`qc-assembly-only` 三套只读预设；支持扫描管理员本地受控目录 `$BACMAP_HOME/workflows/custom_rules/` 的自定义 `<name>.smk` + `<name>.module.yaml`（严格文件名白名单与路径限域，不经 Web 上传代码）；实现 Kahn 拓扑无环检验、端口兼容检验与 YAML 双向序列化（`bacmap.pipeline/1`）。②存储与动态运行（`store/pipelines.py`、`Snakefile`、`report.smk`、`snv.smk`、`collect_summary.py`、`tasks/params.py`、`dbos_engine.py`）：`$BACMAP_HOME/config/pipelines/` 存储多套命名模板与全站默认指针；任务执行编译 `.bacmap_pipeline.json` 经 `BACMAP_PIPELINE_MANIFEST` 动态裁剪 Snakemake 规则与安全 `include` 自定义 `.smk`。③CLI & Web 可视化编排：CLI 新增 `bacmap pipeline list|modules|show|validate|apply|set-default|export|delete` 及 `task submit --pipeline`；Web 新增 `/api/v1/pipelines/*`（管理员写操作 `SYSTEM_MANAGE` + CSRF），前端零新增依赖实现 Vue 3 + SVG 贝塞尔交互式节点画布（`/admin/pipelines`：`AdminPipelinesView.vue` 支持模块拖拽入画布、输出→输入端口鼠标拉线连路径、实时端口兼容性高亮、右侧参数/校验/YAML 同步与设为默认）及 `TaskDrawer` 流程模板选择器。迁移成本：无数据库迁移，默认流程保持 `full` 与既有行为 100% 兼容；测试基线 3740 → 3747（+7，含真实 Snakemake dry-run 裁剪与自定义 `.smk` 调度验证）；lint/typecheck/contracts(8/8)/docs-build 与前端构建全绿。 | 用户要求（支持 CLI YAML 配置自定义 analyze 流程、支持本地自定义 `.smk` 扩展、多套命名模板库与默认模板、Web 管理员后台鼠标拖拽 `.smk` 模块拉线编排）+ 实施验证 |
| v1.10.112 | 2026-12-26 | **FOLIO 编辑出版风 Web 控制台全面改版**：以“学术专著 / 编辑出版期刊（FOLIO）”视觉体系重构整套 Vue 3 控制台（`DESIGN.md`、`tokens.css`、`app.css`、`AppShell`、全部 38 个视图与 34 个共享组件）。①双内置主题收敛：收敛为 `light` = **FOLIO**（默认：暖档案纸 `#f6f3ec`、深墨 `#16150f`、单朱砂红强调 `#b4371f`、`tokens.css` 定义于 `:root` 并配 `themes/light.css`）与 `dark` = **FOLIO NIGHT**（暖炭黑 `#121110`、朱红亮色 `#f0704f`，新增 `:root[data-theme="dark"]` 作用域的 `themes/night.css`）；删除旧 `ink.css`/`gray.css`/`mist.css`，保留 `gray`/`mist` 为保留别名透明映射至 `light` 并自动迁移既有本地偏好，第三方主题删除/加载失败回退至 `light`（FOLIO）；保留第三方 ZIP 主题机制及独立 HTML 报告 `?theme=gray` 兼容（`light`/`gray`/`mist` 共用同一 FOLIO 报告色板）。②本地自托管 OFL-1.1 字体与极简依赖：通过 npm 仅打包 6 个 Latin 子集 WOFF2 字体（`Newsreader` 常规/斜体可变字、`Instrument Sans` 常规/斜体可变字、`IBM Plex Mono` 400/500，合计约 361 KB，许可全文存 `frontend/licenses/FONTS.md`，`app.py` 注册 `font/woff2` MIME），中文沿用本地系统字体栈，严格零外部网络请求（ADR-16）；仅引入轻量无头定位库 `@floating-ui/dom`（用于 `Popover.vue`），其余组件全自研。③全站布局与交互重构：重做 `AppShell`（220px 细线侧栏可折叠、56px 顶栏 + 命令面板触发、`Popover` 用户菜单）、期刊头版式仪表盘（刊头衬线主标题、去框化细线 KPI 数据带、8/4 非对称布局、编号 `<figure>` 图版与实时事件流）、分屏宣言登录页、全站 `.filters--toolbar` 列表工具条与 8/4 `.article-grid`/`.article-aside` 证据详情页、编辑部风格 AI 对话区、点阵绘图纸风格流程编排/DAG 画布、分段设置布局管理后台、学术斜体拉丁双名法 `SpeciesName` 与出版级 404 版权页，并补齐移动端筛选折叠与窄屏无溢出适配。迁移成本：无数据库迁移、无 API 变更；既有 `gray`/`mist` 主题偏好自动映射 `light`，独立报告 `?theme=gray` 与既有第三方主题契约保持兼容。`tests/unit/test_theme_contracts.py` 由 8 项重写扩展至 10 项（INK/MIST 契约重写为 FOLIO/NIGHT 契约，并新增 `font/woff2` MIME 与 6 文件 Latin WOFF2 产物契约；属契约重写而非删测）；独立 HTML 报告版本标记由 `13` 升至 `14`（旧缓存报告下次打开自动按 FOLIO 色板重渲染），治理版本锚点推进至 `v1.10.112`，报告色板断言由 `#08090a` 更新为 FOLIO/NIGHT `--bg` 值；测试基线 4212 → 4214（4218 collected，4 env-skipped）；`ruff`/`mypy`/`import-linter`(8/8)/`mkdocs --strict`/前端构建与 16 项 Node 单测全绿，且完成桌面与移动端双主题实机截图验收。 | 用户要求将 bacmap Web 前端从构架到主题全面提升为商业级布局与获奖级美感；经 `ask_question` 锁定制式方向（FOLIO）、全站迁移、双主题收敛、本地自托管字体与最小依赖策略 |
