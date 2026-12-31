[English](README.md) | **简体中文**

# bacmap

本地病原菌基因组分析工作站：确定性分析管线、带门与不可变证据链的持久任务引擎，以及供外部
AI 智能体使用的 MCP 服务。数据不出本地网络。

冻结设计：[docs/concepts/frozen-design.zh.md](docs/concepts/frozen-design.zh.md)（中文权威，修订
**v1.10.100**）；[英文参考翻译](docs/concepts/frozen-design.md)。程序版本：**0.1.13**。

## 用自然语言操作（推荐入口）

bacmap **默认没有内置聊天窗口**：对话发生在外部智能体（Hermes / Pi / DeepSeek Harness / 任意
MCP 客户端）里，bacmap 通过 MCP 提供工具、计划与证据。也可以配置 `[web.chat] mode = "builtin"`
启用 Web 控制台原生 AG-UI 对话（任意页右侧抽屉 + `/chat` 独立页、按用户隔离会话、内联计划
确认卡，无 iframe、无外部资产，见[智能体与计划](docs/guide/agent-plans.zh.md)）。
最小操作序列只有五步：

1. 安装并体检：`pixi install && pixi shell && bacmap doctor`；
2. 在智能体配置里启动 `bacmap start mcp`（配置片段见
   [智能体与计划](docs/guide/agent-plans.zh.md)）；
3. 在对话中给出**绝对路径**和目标，例如：
   > 用标准管线分析 `/data/run42` 下的八套副溶血性弧菌 reads。
4. 智能体会返回一个**计划**（参数、版本、哈希、确认链接）。计划只能由**你**确认：点击
   Web 链接、让本机弹出确认对话框，或用 CLI `bacmap plan confirm`；
5. 确认后继续用自然语言跟踪与追问：
   > 运行到哪一步了？完成后汇总血清型和耐药，并列出需要我复核的样本。

完整对话走见[教程](docs/getting-started/tutorial.zh.md)。如果你在文档里找“先记命令”，那不是
推荐路径；CLI 只是兜底和运维入口。


## 功能概览

- **确定性管线** — Snakemake 9：QC → 组装 → QUAST 组装质控 → Bakta 基因注释 →
  eggNOG-mapper 功能分类 → 物种 → 分型/耐药 → 报告。短读用 shovill，
  ONT/PacBio 长读用 flye（`--nano-hq`/`--pacbio-hifi`），混合输入用 unicycler。物种鉴定、
  基因筛查/血清型、MLST/cgMLST 分别交给 [gside](https://github.com/indexofire/gside)、
  `gspec`、`gmlst`（ADR-20）。
- **五类任务** — `analyze`、`curate`、`mine`、`write`、`record`。所有写入都经任务层；开放路径的
  脚本/草稿必须由人确认计划后才能执行。
- **持久执行** — DBOS 工作流逐步检查点，进程崩溃后从最后完成的步骤恢复；Snakemake 用
  `.snakemake` 续跑。
- **门 + 人工签字** — 分析结论、特征库发布、挖掘、引用四道门；智能体只能提议，计划确认与发布
  签字由人完成。
- **不可变证据** — run 级结果、`runs.sqlite` 运行记录、含哈希/工具版本/种子的 manifest、版本化
  GOM 对象。
- **仅 MCP 的智能体接入** — 16 个读/算注册表工具 + 计划/任务/记录工具，按固定的 `cloud`（默认）或
  `local-trusted` 数据分级 Profile 裁剪；配置 gaxis 上游后可额外获得 `bacmap_chart_*` 图表工具。
  可选 `[web.chat]` 原生控制台对话默认关闭（ADR-21 有限放宽，v1.10.58）。
- **多种界面** — `/console/` 的 Vue 3 控制台（**FOLIO** 编辑出版风默认浅色与 **FOLIO NIGHT**
  暗色双内置主题，本地自托管 OFL 拉丁/等宽字体，期刊头版式仪表盘、分屏登录页与点阵绘图纸流程/DAG
  画布；管理员可安装第三方主题，支持图表、审批与 Ctrl/⌘K 命令面板）、CLI、TUI、JSON API `/api/v1`、
  MCP（stdio / Streamable HTTP）。「任务」页可下载
  XLSX 测序数据登记表模板（`sample/species/R1/R2/longread/assembly/isolate/platform/specimen`）
  并上传填写后的工作簿创建 `analyze` 任务；登记仍在任务首个工作流步骤内完成。物种使用三字母码：
  属级 `SAL`（沙门菌属）/`SHI`（志贺菌属）；种级 `SEN`（肠道沙门菌）、`SBO`（邦戈尔沙门菌）、
  `SDY`/`SFL`/`SBY`/`SSO`（痢疾/福氏/鲍氏/宋内志贺菌；`SBY` 用于消解与邦戈尔沙门菌 `SBO`
  的冲突）；gside 当前 `Salmonella_enterica`/`Shigella_flexneri` 标签归一为 `SEN`/`SFL`。
  任务提交抽屉参照 AI 助手的直角右侧栏样式，采用按钮组控件，提示文字仅在 hover 时显示。
  `curate` 在抽屉里按「范围 → 预览 → 提交」进行：病原下拉、只读候选预览
  （`POST /api/v1/curate/preview`：漏斗 KPI、排除原因、面板内补录缺失元数据、行内切换代表运行），
  没有可纳入菌株时禁止提交；任务详情页在左侧主栏（审批签名卡片之前）显示同一份冻结候选。
  **特征库**页（`/console/baselines`）列出已发布的特征库版本（KPI、待签批候选、发布历史、逐版本候选面板
  + 聚合快照）并可在页内直接构建新版本；`bacmap baseline list|show` 是对应的 CLI。两者都不显示审批签名。
- **个人模式或本地账号** — `BACMAP_WEB_AUTH=personal` 用 `bacmap personal init` 生成的一次性
  访问密钥登录，单用户拥有全部功能；`BACMAP_WEB_AUTH=accounts` 提供
  admin/researcher/analyst/user 角色，普通用户只能看到自己提交/归属的任务、计划与数据，
  researcher 额外拥有研究热点与数据挖掘能力，数据删除仅 admin 可执行；修改/删除/新建
  同样走审核队列。单令牌模式仍是默认。见
  [多用户与角色](docs/concepts/accounts.zh.md)。
- **研究热点** — 一个热点挂载 1–N 个受控 DSL 查询器；新分析完成后只重新求值受影响的
  菌株，命中去重后追加并提示未读数，命中集可一键提升为 Study + Cohort。自然语言问题由
  LLM 层翻译为 DSL，服务端再次校验；不执行任意 SQL。见
  [研究热点](docs/guide/research-workbench.zh.md#研究热点与查询器v11075)。
- **gvixb 集成** — 从控制台的样本、运行和 GOM 页面直接打开线性组装、Bakta/eggNOG 注释圈图、
  SNP 进化树及 gmlst 原始 MST；全部资源本地化，历史结果严格按运行读取。

## 快速开始

```bash
curl -fsSL https://bacmap.dev/install.sh | bash   # 交互式：中/英，workstation | lab | headless
```

也可以按下面的步骤手动装：

```bash
git clone <repo> bacmap && cd bacmap
pixi install            # 运行时环境（Python 3.12 + 生信工具链）
pixi shell
bacmap --version        # 0.1.13
bacmap config init      # 可选：从 config.example.toml 生成配置
bacmap doctor           # 只读体检
bacmap start web        # http://127.0.0.1:8800/console/
bacmap start web -D      # 守护进程后台运行（PID/日志在 $BACMAP_HOME）
bacmap stop               # 停止守护进程
bacmap restart            # 按上次参数重启
```

可选工具不进入默认环境：`pixi run -e recomb ...` 提供 Gubbins；
`pixi install -e taxonomy` / `pixi run -e taxonomy gside validate ...` 在独立环境中提供
CheckM2 + GTDB-Tk 组装质量/分类验证；交互安装会询问是否安装，选择后在安装完成时打印数据库
下载提示。物种鉴定可按 analyze 任务显式指定 `marker`/`ani`/`mash`/`sourmash`/`gtdbtk`/`all`
任一模式（可叠加升级阶梯），`--taxonomy-validation` 额外运行 CheckM2 + GTDB-Tk 验证并写入摘要；
省略的选项沿用部署工作流配置。详情见[安装](docs/getting-started/installation.zh.md#5-参考数据库)与
[任务与门](docs/guide/tasks.zh.md#species-identification-and-assembly-validation)。

控制台只接受回环名/绑定地址作为 `Host`（DNS rebinding 防护）；局域网或反向代理域名用
`BACMAP_WEB_ALLOWED_HOSTS` 添加。

第一次分析：

```bash
bacmap task submit --type analyze --samples SAM-TYP-001
bacmap task list
bacmap task show <task_id>
```

智能体流程：

```bash
bacmap start mcp --profile local-trusted     # 或直接用 bacmap start mcp（cloud）
bacmap plan list
bacmap plan show <plan_id>
bacmap plan confirm <plan_id> --version 1 --hash <前12位>
```

## 文档

完整双语文档站：<https://indexofire.github.io/bacmap/>（中文 `/zh/`）。

| 我想… | 阅读 |
|---|---|
| 安装并验证 | [快速开始](docs/getting-started/installation.zh.md) |
| 配置端点、样本、MCP | [配置](docs/getting-started/configuration.zh.md) |
| 跟着智能体走一遍 | [教程](docs/getting-started/tutorial.zh.md) |
| CLI / Web / TUI / API | [界面](docs/guide/interfaces.zh.md) |
| 任务类型与门 | [任务与门](docs/guide/tasks.zh.md) |
| 身份、样本、记录 | [数据与身份](docs/guide/data.zh.md) |
| Hermes / Pi / DSH + 计划 | [智能体与计划](docs/guide/agent-plans.zh.md) |
| 结果、运行记录、GOM | [结果与证据](docs/guide/results.zh.md) |
| 3D 可视化 | [gvixb](docs/guide/visualization.zh.md) |
| 研究工作台（P1） | [研究工作台](docs/guide/research-workbench.zh.md) |
| 架构与 DBOS | [核心概念](docs/concepts/index.zh.md) |
| 备份、升级、排障 | [运维](docs/operations/index.zh.md) |
| CLI/MCP/API/配置/工具精确参考 | [参考](docs/reference/index.zh.md) |

## 开发

```bash
pixi install -e dev
pixi run -e dev test        # pytest（当前基线：3603 passed）
pixi run -e dev lint        # ruff
pixi run -e dev typecheck   # mypy
pixi run -e dev contracts   # import-linter（6 条契约）
pixi run -e dev docs-build  # mkdocs，中英双语
```

> pytest/ruff 只在 dev 环境；必须带 `-e dev`，默认环境只有运行时依赖。

依赖方向与贡献规则：[开发](docs/development/index.zh.md) 与 [AGENTS.md](AGENTS.md)。

## 许可证

见 [LICENSE](LICENSE)。
