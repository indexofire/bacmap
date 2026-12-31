# 界面：Web、CLI、TUI 与 JSON API

四种界面共用同一套任务引擎、门和审计轨迹。按当下场景选择即可；你可以在一个界面里启动任务，
在另一个界面里审批它。

## 1. Web 控制台

默认界面是 **Vue 3 控制台**（`/console/`，Vite 构建），首页先是实时**观测台英雄区**
（轨道式任务表盘 + 菌株/基因组对象/待审批遥测），随后是数据库概览、任务与 **物种优先**的
型别统计（先选物种，再看该物种的 MLST/血清型/耐药与毒力基因分布，不展示全库混合统计）；
`/` 会重定向到这里。旧 Jinja 任务台已移除：旧路径（`/tasks`、`/plans`、`/samples`、
`/gom` 等）会 307 重定向到对应的 `/console/...`。SPA 以预构建静态资源提供：运行期不需要
Node/Bun（ADR-01）；Node 只在重新构建前端时使用。每个页面标题都带独立的图标磁贴；卡片/分区
标题、导航分组、状态与计划徽章、门禁结论、任务类型标签、数据库页签/统计条以及研究/待办 KPI
卡片均使用图标分级，所有操作按钮均带图标；顶栏提供首页图标面包屑，让密集表格与审核队列更易
扫描。任务创建保持**计划优先**：AI 助手（外部 Harness 经 MCP，或可选内置对话）起草计划，人在
「计划」页或 CLI 确认后才会创建任务；「任务」页的「提交任务」抽屉只作为 analyze/curate 的
手动直交入口保留，不替代计划流程；顶栏不提供全局「新建任务」快捷入口。

控制台采用 **FOLIO** 编辑出版风设计系统，提供 **FOLIO（浅色默认）与 FOLIO NIGHT（暗色）两套内置主题**
（支持跟随系统）：在**设置**中切换即时生效，选择写入 `localStorage`（`bacmap-theme`），刷新后保持。
**FOLIO**（`light`，默认）以暖档案纸（`#f6f3ec`）、深墨印刷排版（`#16150f`）与单朱砂红强调（`#b4371f`）
搭配本地自托管拉丁/等宽字体（零外联，ADR-16）、去框化细线 KPI 数据带、8/4 阅读布局与点阵绘图纸流程/DAG
画布；**FOLIO NIGHT**（`dark`）在暖炭黑（`#121110`）与朱红亮色（`#f0704f`）下延续同一编辑层级。旧主题 ID
`gray` 与 `mist` 保留为透明别名并自动迁移至 `light`。图表与样本 HTML
报告同步主题：控制台链接带当前主题 ID，直接打开报告 URL 时回退到控制台写入的
`bacmap-theme` cookie。管理员可在**设置**中安装全局第三方主题；包格式与 CSS 约束见
[控制台主题](themes.zh.md)。

**列表排序**：控制台里每个列表页（物种、样本、菌株、测序数据、数据导入、运行记录、数据记录、
GOM、任务、计划、用户）都可以点表头排序，再点一次切换升降序；选择按页面记在 `localStorage`
（`bacmap-<页面>-sort`）。排序规则全站一致：数字按数值、文本按本地化比较，**缺失值恒排最后**，
升序降序都一样。分页接口在服务端排序（`sort`/`order` 查询参数，见
[JSON API 参考](../reference/api.zh.md)），一次性加载的列表在浏览器内排序；**计划**页是卡片
列表，排序在工具条的下拉框里选。

**控制台登录**：登录页采用分屏编辑式展示（左侧品牌宣言与精细系统发育树/菌落图版，右侧聚焦的访问卡片），
窄屏折叠为顶部紧凑横幅。默认是单部署令牌（`BACMAP_WEB_TOKEN` + `BACMAP_WEB_AUTH=cookie`，写入
`$BACMAP_HOME/web.env`，0600）。多人共用工作站时设置 `BACMAP_WEB_AUTH=accounts`，先在本机
执行 `bacmap user create <name> --role admin` 创建管理员，再用用户名/密码登录 `/console/login`。
角色与数据可见性见 [多用户与角色](../concepts/accounts.zh.md)。未设置令牌且回环访问时仍可
免鉴权；`bearer` 模式下登录页会说明浏览器需改用 cookie 模式。

```bash
bacmap start web                            # 默认 127.0.0.1:8800
bacmap start web --host 127.0.0.1 --port 8800

# 前端改动后重新构建（仅开发期）
pixi run -e web web-install
pixi run -e web web-build
```

控制台路由：

| 路由 | 用途 |
|---|---|
| `/console/` | 仪表盘：观测台英雄区（实时任务表盘与遥测）、数据库概览、任务（KPI/7 天趋势/状态/待审批），最后物种优先的型别统计 |
| `/console/tasks` | 任务列表：状态/类型/时间范围筛选、ID 一键复制、键盘可达；失败任务在当前步骤下方显示单行失败原因（移动端在状态格）；仪表盘 KPI 卡片带 `?state=…` 直达同一筛选 |
| `/console/tasks/{id}` | 任务详情、事件时间线、审批卡、取消；右侧「概要」卡汇总状态/类型/耗时/提交人/计划/运行记录；失败任务顶部有「失败原因」警示卡（单行原因 + 可折叠的完整错误输出） |
| `/console/plans`、`/console/plans/{id}` | 智能体提出的计划：列表按「类型 · 样本数」给出意图、理由两行摘要与「待确认」筛选；详情页确认只需勾选「我已核对参数与计划哈希」（服务端仍校验 plan_hash），拒绝走带必填理由的弹层 |
| `/console/chat` | AI 助手完整页（会话列表 + 工作区）；任意页面右上角「AI 助手」打开同一工作区的侧栏：可拖动改宽 360–720px（记忆上次宽度）、`Esc` 关闭、窄屏为全屏 sheet、≥1740px 时推挤主内容否则浮层覆盖 |
| `/console/specimens`, `/console/specimens/{id}` | 样本列表（首屏即列表）；右上「新建 / 关联」打开抽屉完成新建样本或把未关联菌株/测序数据挂到样本（含菌株搜索、全选、已选计数）；详情页可删除样本（仅 admin；默认仅空样本，或先解除菌株关联再删——菌株/数据保留） |
| `/console/isolates`, `/console/isolates/{id}` | 菌株实体、所属样本与测序数据 |
| `/console/samples`、`/console/samples/{id}` | 测序数据（library）：列表展示物种、基因组大小、contigs 数量与 GC 含量；任意表头都可排序（排序/筛选/翻页全部在服务端完成）；本页全部为空的可选列会自动隐藏并提示，可一键恢复；详情页另有单库结果/注释、可视化组装质控（QUAST 指标、contig 长度/GC 分布、Nx 曲线）与内嵌完整报告的页签（可新标签打开/下载） |
| `/console/runs`、`/console/runs/{id}` | 不可变运行记录与来源比较；列表/详情可清理物理产物（保留记录与 GOM；运行中或最新 run 拒绝） |
| `/console/records` | 元数据、化验结果、知识导入/审核表单；元数据为逐字段编辑器（中文标签下拉 + 快捷字段片），日期须为 YYYY-MM-DD、年龄为 0–150 整数、电话仅限数字与 `+ - ( )`，行内报错并阻止提交 |
| `/console/gom`、`/console/gom/{id}` | GOM 对象、不可变版本与载荷 |
| `/console/baselines` | 本地流行特征库（ADR-19）：KPI（当前版本、已发布版本数、当前纳入菌株、待签批候选）、待签批/构建中的 curate 候选、发布历史表、版本详情（`?version=N`：与预览/审批页同一候选面板 + 病原×年份×地区×来源聚合快照）与「构建新版本」（在当前页打开提交抽屉并预选 curate；`?new=<pathogen>` 可深链接；管理员/分析员/研究员） |
| `/console/research` | 研究会话与 Study/Cohort/Plan/Claim 总览 |
| `/console/research/sessions/{id}` | 研究统计、图、产物与证据链 |
| `/console/research/studies/{id}` | Study、Cohort、Plan、Claim（只读） |
| `/console/research/worklist` | 研究待办（Claim/计划/热点/导入/任务） |
| `/console/research/references` | 本地文献库、BibTeX/RIS 导入与导出 |
| `/console/research/hotspots` | 研究热点与未读命中计数 |
| `/console/research/claims/{id}` | Claim 证据（报告/会话、证据边、账本、审核） |
| `/console/research/hotspots/{id}` | 查询器、预览、增量命中与提升为 Study |
| `/console/overview` | 系统概览（版本、路径、数据策略、沙箱） |
| `/console/search` | 统一检索：样本（背景信息）、菌株（湿实验元数据）与测序数据（分析结果） |
| `/console/admin/databases` | 数据库管理（admin）：gspec（毒力/耐药/质粒面板 + 物种特异库）、gside（按具体数据库列出 default/命名库）与 gmlst（MLST/cgMLST 方案）三个页签；未安装项带「安装/下载」按钮，已安装/就绪/已下载项带「更新」按钮（后台执行对应工具命令，页面每 4 秒轮询；手工 CLI 安装完成后也会自动更新）；保存写入 `$BACMAP_HOME/config/tool_selection.yaml` |
| `/console/admin/users` | 用户管理（admin） |
| `/research` | 高级研究工具（系统发育、logistic、对象写操作；Jinja） |
| `/samples/{id}/report` | 独立报告页：自带固定目录导航与“返回控制台”；`?download=1` 改为附件，`?theme=<id>` 按内置或已安装主题渲染，缺省时跟随控制台主题 cookie（`?embed=1` 隐藏独立页的返回链接，供控制台页签内嵌） |
| `/api/v1/*` | JSON API（见 [HTTP API 参考](../reference/api.zh.md)） |

命令面板：任意页面按 `Ctrl/⌘K`（或焦点不在输入框时按 `/`）打开「搜索或跳转」面板，顶栏搜索按钮与移动端搜索图标同样打开。面板按分组给出页面导航、测序数据、样本/菌株与任务的即时匹配（↑/↓ 选择、Enter 跳转、Esc 关闭、鼠标悬停即选中），空查询时显示最近访问；最后一项总是「在检索页中搜索」。

列表页（测序数据、菌株、样本）会把当前页全部为空的可选列自动隐藏，并在表格上方给出一行提示与「显示」按钮；测序数据页的列勾选记忆在浏览器，菌株/样本页仅在本次会话内展开。

控制台静态产物：`/console/assets/*` 带内容哈希，按 `immutable` 长缓存；SPA 壳（`/console/`、`index.html`、`theme-init.js`）按 `no-cache` 每次复验——升级后不会继续用旧壳引用已删除的 chunk。旧路径（`/tasks`、`/specimens`、`/isolates`、`/imports`、`/species`、`/chat`、`/admin/users`、`/admin/databases` 等）307 重定向到 `/console/...`。

样本详情页有两个页签：**结果详情** 与 **完整报告**。报告页签用同源 iframe 内嵌同一份
独立 HTML，并保留“新标签打开”“下载 HTML”入口。单独打开报告页时自带固定目录导航
（窄屏为可折叠目录）、锚点书签与“返回控制台”入口；内嵌模式下这些返回链接会隐藏。
旧模板生成的报告（无 `bacmap-report` 版本标记）会在首次访问时自动重渲染。

报告内容包含：KPI 摘要、AMR 类别分布与高置信基因条形图、VFDB 毒力基因、质粒复制子、
Bakta/eggNOG 注释与 COG 功能分类（有注释数据时）、副溶血弧菌的 VPAI 环状结构图，
完整基因表可折叠展开。
**AI 解读**：外部 Harness/分析师读取 summary 后生成 `interpretation_text`，调用
`bio_verify_result` 并传入该文本；NLI Reflector 会做事实一致性自检并持久化，报告展示
“AI 解读与 NLI 自检”（通过或需人工审核）。没有 LLM 时报告只显示确定性结果，不伪造解读。
数据列表页（任务、运行记录、GOM、样本、菌株、数据记录、检索）统一使用服务端分页
（每页条数、第 x/y 页、总数）；「数据记录」页分页列出全部 record 任务，不再只显示最近 10 条。
测序数据列表同样走服务端分页与排序（`sort`/`order` 参数，缺失值排在最后）。

菌株计数区分两个口径：**已分析菌株**是 `strains.total`（来自 `strain_genotype_index`，
也是物种/型别分布的数据源），**已登记菌株**是 `strains.registered`（`isolates` 表）。
已登记样本要等 analyze 产出并入库 final summary 后才进入型别统计；历史结果可用
`bacmap results reindex` 回填。

仪表盘对 `/api/v1/stats` 失败做降级：任务区照常加载，数据库统计显示不可用提示而不是全 0。

任务详情页在非终态时每两秒轮询 `/api/v1/tasks/{id}`。所有资源（CSS、JS、图标、favicon）
均为本地文件；不使用 CDN 或 webfont（可离线使用）。

任务详情页对 `curate` 任务在左侧主栏（「审批签名」卡片之前）显示「候选清单」卡片（v1.10.101；数据来自
`GET /api/v1/tasks/{id}/baseline-candidate`，与提交前预览是同一视图）：签名前核对的就是发布门
绑定哈希的那一版候选。候选已冻结，在这里补元数据不会改变本次发布内容，需要重新提交 curate。

**特征库**页（`/console/baselines`，v1.10.102，「证据链」分组，管理员/分析员/研究员）是已发布
特征库的首页：KPI（当前版本、已发布版本数、当前纳入菌株、待签批候选）、构建中/待签批的 curate
任务（带「去签批」链接）、发布历史（版本、发布时间、发布人、纳入/排除、范围、父版本、来源任务）
以及版本详情（复用候选面板 + 病原×年份×地区×来源聚合快照）。「构建新版本」**在当前页**打开提交
抽屉并预选 `curate`；`?new=<pathogen>` 可深链接同一入口，`?version=N` 直达某个版本。审批
`signature` 永远不显示，只显示发布人。

### 提交任务

表单接受**已登记的数据集 ID**，用半角逗号或换行分隔：

```text
SAM-TYP-001, SAM-TYP-002
```

路径和自然语言请求会被拒绝。`curate` 在抽屉里是**范围 → 预览 → 提交**三步（v1.10.101）：

1. **范围**：「病原」下拉只列出本机已有分析结果的物种（来自 `/api/v1/species`，附样本数与
   菌株实体数；`Unknown` 不列出），选中即写入 `scope.pathogen`；「高级 scope JSON」折叠区仍可手写
   完整范围：

   ```json
   {"pathogen": "Salmonella", "strains": ["HZCPE-01"], "representative_dataset": {"HZCPE-01": "SAM-0012"}}
   ```

2. **预览**：点「下一步：预览候选」调用 `POST /api/v1/curate/preview`（只读计算，不创建任务），
   抽屉加宽并显示候选清单面板：漏斗 KPI（已扫描 / 纳入 / 排除 / 被取代）、发布门结论与检查项、
   「纳入 / 排除 / 代表运行」三个页签。排除项可按原因筛选（元数据 / 其他）；`metadata_ok` 的行可以
   **直接在面板内补录**缺失的分离日期 / 省份（或城市）/ 样本来源（走既有
   `/wetlab/isolates/{id}/metadata` 的 record 任务，合并而不覆盖其它字段），保存成功后自动重新
   预览；代表运行有多个候选时可在行内切换（写回 `representative_dataset`）。
3. **提交**：没有可纳入菌株（`empty_candidate`）时「提交 curate」禁用并提示先补元数据；其余情况
   照常提交，候选落库后进入等待审批（发布门在任务层再评估一次）。

`scope.pathogen` 的匹配对大小写与下划线/空格不敏感（下拉写 `Vibrio parahaemolyticus`，结果里是
`Vibrio_parahaemolyticus`）；结果里只写到属的旧 verdict（`Salmonella`）也会被 `Salmonella enterica`
命中，宁可放宽候选、由审批人核对实际物种。

在「任务 → 提交任务」抽屉的「测序数据 ID」中填写
`$BACMAP_HOME/workflows/bacmap/config/samples.tsv` 的 **`sample` 列**（数据集/测序数据 ID，
不是 `isolate` 列，也不是文件路径），多个 ID 用英文逗号或换行分隔。`mine`/`write` 请使用
（来自智能体的）计划；表单刻意只暴露 `analyze` 和 `curate` 的直接提交。目录直入
（`fasta_dir` / `fastq_dir`）不在 Web 抽屉中提供，请经 CLI、MCP 或计划登记。
该抽屉参照 AI 助手右侧栏样式：直角面板无圆角并占满整个窗口高度（覆盖顶栏，提交任务无需
顶栏可见）；任务类型、数据来源与筛查数据库以按钮组/按钮标签组合，说明文字放在元素的
hover 提示（title）中，不再平铺大段提示。筛查数据库 chips 只列出本机已安装的 gspec 面板库；
未安装的库不显示（先在「数据库管理」安装），管理员默认选择也会过滤为已安装库。
`analyze` 任务的**鉴定与验证**分区另有四个紧凑下拉框：物种鉴定模式
（`marker`/`ani`/`mash`/`sourmash`/`gtdbtk`/`all`）、升档开关、升档上限、以及 CheckM2 + GTDB-Tk
验证开关。每项默认都是「部署默认」，即提交时不带相应字段并沿用部署工作流配置；只有显式改动才
会作为 `species_mode`、`species_escalation`、`species_mode_max`、`taxonomy_validation` 发送。

#### 用 XLSX 登记表批量登记新测序数据

「任务」页提供「XLSX 模板」与抽屉内的「下载 XLSX 模板」按钮（
`GET /api/v1/sample-sheet/template.xlsx`）。模板的 `samples` 工作表按 `samples.tsv`
列名填写：`sample`、`species`、`R1`、`R2`、`longread`、`assembly`、`isolate`、
`platform`、`specimen`；填好后在「提交任务」抽屉选择该工作簿即可上传。
抽屉会把文件提交到 `POST /api/v1/sample-sheet/import`（multipart `file`，可选
`panel_databases`）并创建一个 `analyze` 任务，样本列表与筛查面板来自登记表。

- `sample` 为测序数据（library）ID，仅允许 `A-Z a-z 0-9 . _ -`，最长 128 字符，不能是
  `.`/`..`，且表内不可重复。
- `species` 接受三字母码、gside 标签/名称，或留空（登记为 `UNK`）。三字母码按“属名首
  字母 + 种名前 2 字母”（仅属名时取属名前 3 字母）：属级 `SAL`（沙门菌属）、`SHI`（志贺菌
  属）；种级 `SEN`（肠道沙门菌）、`SBO`（邦戈尔沙门菌）、`SDY`/`SFL`/`SBY`/`SSO`（痢疾/
  福氏/鲍氏/宋内志贺菌；`SBY` 用于消解与邦戈尔沙门菌 `SBO` 的冲突），以及 `ECO`、`VPA`
  等。当前 gside 标签 `Salmonella_enterica`/`Salmonella_bongori`/`Shigella_flexneri` 分别
  归一为 `SEN`/`SBO`/`SFL`。
- 必须至少填写 `R1`+`R2`（双端成对）、`longread` 或 `assembly` 之一。路径可写绝对路径
  （推荐）或相对于 `$BACMAP_HOME` 的路径，且文件必须在本机存在。
- `isolate` 留空默认等于 `sample`；`platform` 留空为 `unknown`；`specimen` 可选。
- 限制：文件 ≤ 5 MB、数据行 ≤ 1000；未知列忽略，常见中英文表头别名（`测序数据ID`、
  `物种`、`组装文件` 等）自动归一。

上传会把原始工作簿与解析结果保存到 `$BACMAP_HOME/uploads/sample_sheets/<id>/`，
**上传本身不写 `samples.tsv`**。创建的 `analyze` 任务在首个工作流步骤
（`_step_register_inputs`）用与目录登记相同的幂等/冲突规则合并行，然后运行标准管线。
已有行路径与内容一致时复用，可补充此前为空的模态；修改已登记文件会被拒绝。在
`BACMAP_WEB_AUTH=accounts` 模式下，`user` 角色只能引用归属自己的已有 library、isolate
与 specimen。

### 审批

当任务进入 `awaiting_approval`，详情页会显示一张审批卡。审批人姓名、决定与签名记入
`approvals` 表，并作为事件发出。签字属于仅限人执行的操作；智能体无法执行。

## 2. CLI

```bash
bacmap --version
bacmap overview [--json]
bacmap doctor [--json]
bacmap task list|show|submit|approve|cancel
bacmap plan list|show|confirm|reject
bacmap record metadata|lab|knowledge-import|knowledge-approve
bacmap run list|show|compare
bacmap gom list|show
bacmap isolate list|show
bacmap sample ls|show
bacmap search [--query ...] [--serotype ...] [--st ...] [--gene ...]
bacmap results migrate [--dry-run]
bacmap events prune --days N
bacmap backup --out FILE [--with-results]
bacmap restore --from FILE [--force]
bacmap start mcp     # MCP server
bacmap start web     # Web console
bacmap start tui     # task console
bacmap start console  # numbered menu
```

查询类命令接受 `--json`；任务/计划 ID 支持唯一前缀，因此 `task list` 显示的 12 个字符可直接使用。

### 提交并跟踪一次分析

```bash
bacmap task submit --type analyze --samples SAM-TYP-001
# => task_id

bacmap task list
bacmap task show 3f9c2a1b
bacmap task show 3f9c2a1b --json | jq .state
```

登记一个目录，而不是手工编辑 samples.tsv：

```bash
bacmap task submit --type analyze --fasta-dir /data/genomes
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN
```

### 整理本地基线

```bash
bacmap task submit --type curate --scope '{"pathogen":"Salmonella"}'
bacmap task show <task_id>          # ends in awaiting_approval
bacmap task approve <task_id> \
  --approver "Jane Doe" --decision approve --signature "jd-2026-10-30"
```

### 确认智能体计划

```bash
bacmap plan list
bacmap plan show <plan_id>                 # full tasks, hash, input fingerprints
bacmap plan confirm <plan_id> --version 1 --hash <first 12+ chars>
bacmap plan reject <plan_id> --version 1 --reason "wrong sample"
```

如果省略 `--hash`，`plan confirm` 会先打印计划再交互询问；脚本应显式传入哈希。

### 记录

```bash
bacmap record metadata --strain-id HZCPE-01 \
  --field isolation_date=2026-10-12 --field province=Guangdong --field sample_source=food
bacmap record lab --strain-id HZCPE-01 --category mic \
  --test-name meropenem --result 0.25 --unit mg/L --interpretation S
bacmap record knowledge-import --title "O3:K6 outbreak" --identifier PMID:12345678
bacmap record knowledge-approve 7
```

每条命令都会提交一个 `record` 任务；用 `bacmap task show` 查看结果。

### 退出码与 JSON

- `0` 成功，`1` 检查未通过 / 操作失败，`2` 参数错误（argparse）。
- `--json` 只打印一个 JSON 文档；诊断信息写到 stderr。
- 仅当某项检查的状态为 `fail` 时，`bacmap doctor` 才以 `1` 退出。

## 3. TUI 任务台

```bash
bacmap start tui
```

TUI 是一个仪表盘加显式操作的界面；**没有对话**。

| 按键 | 操作 |
|---|---|
| `Enter` | 执行当前斜杠命令 |
| `Esc` | 取消待签批的审批 / 聚焦输入框 |
| `Ctrl+B` | 切换侧栏 |
| `Ctrl+R` | 刷新 |
| `Ctrl+L` | 清空日志 |
| `Ctrl+Y` | 确认待执行的签名 |
| `Ctrl+G` 再按 `i/l/s/m/t/a/h/q` | 聚焦输入框 / 任务 / 样本 / 端点 / 主题 / 审批 / 帮助 / 退出 |

斜杠命令：

```text
/help
/clear
/tasks
/samples
/search <keyword>
/model
/result <sample>
/approve <task-id> [signature]
/analyze <sample>
/curate [scope-json]
/quit
```

`/approve` 需要两步确认：提示栏会显示任务与签名；`Ctrl+Y` 提交，`Esc` 取消。

## 4. 交互式控制台

```bash
bacmap start console
```

为偏爱提示式操作而非子命令的用户准备的编号菜单。它使用同一套引擎与门；不是另一套实现。

## 5. JSON API（`/api/v1`）

Web 服务器在同一鉴权之下还提供版本化的 JSON API。它是**可信操作员界面**：持有 Web 令牌的人
即可审批与确认。切勿把该令牌交给外部 Harness —— Harness 使用 MCP。

```bash
TOKEN=...                         # BACMAP_WEB_TOKEN
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/tasks | jq .

curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"version":1,"plan_hash":"c1d2e3f4a5b6...","confirmer":"jane"}' \
  http://127.0.0.1:8800/api/v1/plans/<plan_id>/confirm
```

完整的端点与错误参考：[HTTP API](../reference/api.zh.md)。

## 6. 远程访问与鉴权

`bacmap start web` 默认绑定 `127.0.0.1`。需要远程访问时，请使用 SSH 隧道：

```bash
ssh -L 8800:127.0.0.1:8800 user@workstation
# then open http://127.0.0.1:8800 locally
```

后台运行控制台（不随终端退出），使用守护进程模式：

### 内嵌本机智能体对话（DSH / Hermes / opencode）

不必同时开 bacmap 与智能体两个窗口——把智能体自己的 web UI 嵌成控制台
侧边栏页面（仅限回环地址，ADR-16；云托管前端不可嵌入）：

```toml
# config.toml
[[web.agent_embed]]
name = "DSH"
url = "http://127.0.0.1:3080/?token=<dsh-browser-trust-token>"

[[web.agent_embed]]
name = "Hermes"
url = "http://127.0.0.1:56791"      # hermes dashboard

[[web.agent_embed]]
name = "opencode"
url = "http://127.0.0.1:49374"      # opencode serve
```

重启 `bacmap start web` 后侧边栏出现"智能体对话"分组，每条配置一个页面
（`/agent/<n>`）。URL 必须是 http/https 回环地址（`127.0.0.1`/`localhost`/`::1`）
且不得内嵌用户名/密码凭据——非法条目在配置加载期即被拒绝；合法条目的
`scheme://host[:port]` origin（不含路径与查询串，token 不会泄露进响应头）
会自动加入 Web CSP 的 `frame-src` 白名单，非回环条目直接跳过。
已实测：DSH（需把 browser-trust token 写进 URL）、
Hermes Dashboard、`opencode serve` 三端可嵌；Pi 为纯 TUI（无 web 面可嵌）。

```bash
bacmap start web -D            # 或 --daemon
# PID 文件：$BACMAP_HOME/web.pid · 日志：$BACMAP_HOME/web.log
bacmap stop                    # 优雅停止（SIGTERM，超时后 SIGKILL）
bacmap restart                 # 停止后按上次启动参数重新拉起
```

守护进程已在运行时再次启动会被拒绝（陈旧 PID 文件自动放行）。
`bacmap restart` 复用上次守护启动记录的 host/port/token-env；可用 `--host`/`--port`/`--token-env` 覆盖。

如果绑定非回环地址，bacmap 在缺少令牌时会拒绝启动：

```bash
export BACMAP_WEB_TOKEN="$(openssl rand -hex 24)"
bacmap start web --host 0.0.0.0 --port 8800
```

控制台只响应 `Host` 为回环名、绑定地址（`0.0.0.0`/`::` 时为本机主机名）或列在
`BACMAP_WEB_ALLOWED_HOSTS`（逗号分隔）中的请求，其余返回 `400`。请把浏览器访问用的局域网
IP/域名或反向代理转发的主机名加进去：

```bash
export BACMAP_WEB_ALLOWED_HOSTS=192.168.1.20,bacmap.lab.example
```

三种鉴权模式：

- `bearer`（默认）：API 客户端发送 `Authorization: Bearer <token>`；浏览器无法设置该请求头，
  因此 HTML 控制台会返回一段简短的 401 说明（请改用 SSH 隧道）。
- `cookie`：设置 `BACMAP_WEB_AUTH=cookie`；在 `/login` 登录；会话 cookie 经过签名且为
  `HttpOnly`，每个改变状态的 POST 都需要 CSRF 令牌。在 TLS 之后请再加上
  `BACMAP_WEB_COOKIE_SECURE=1`。
- `accounts`：设置 `BACMAP_WEB_AUTH=accounts`；本地账号 + 角色（admin/researcher/analyst/user）登录，
  普通用户只能查看自己提交/归属的数据。首个管理员用 `bacmap user create` 创建。

MCP 的 HTTP 传输是独立的：它始终要求 `BACMAP_MCP_TOKEN`（或 `--token-env`），相关内容见
[智能体与计划](agent-plans.zh.md)。
