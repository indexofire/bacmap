# 更新日志

本文件格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### 核心超大模块结构性解耦与 SQLite WAL 并发首开加固

- **内置对话后端解耦（`agent/llm/chat.py` 3,210 → 1,060 行，-67%）**：按职责拆分为同包 5 个无环子模块（严格遵守 ADR-02 仅 `bacmap.agent.llm` 导入 LLM 依赖）——`_chat_context.py`（ADR-16 上下文脱敏、附件分级与角色映射）、`_chat_task_tools.py`（任务与版本化计划工具面）、`_chat_gaxis_tools.py`（Gaxis 绘图与 AMR 图形工具面）、`_chat_ui_tools.py`（生成式 UI 动作、数据卡片与 curate 预览）及 `chat.py`（`BuiltinChatBackend` 编排核与兼容 re-export）。
- **DBOS 任务引擎解耦（`tasks/engine/dbos_engine.py` 4,988 → 1,970 行，-60.5%）**：将纯领域实现拆入 6 个零 `dbos` 依赖的无环助手模块——`_analyze_pipeline.py`（管线解析、队列目标与 CheckM2 预检）、`_ingest_helpers.py`（GOM/cgMLST/队列入库）、`_mine_helpers.py`（mine 沙箱与自修复）、`_research_gaxis_helpers.py`（advstats 与 gaxis 协作）、`_record_ops.py`（湿实验元数据/标本/分离株/化验/批量记录与 CAS）及 `_reanalyze_helpers.py`（部分重分析预检与执行）；全部 7 个 `@DBOS.workflow()`、32 个 `@DBOS.step()` 的 `__module__` 检查点身份与既有测试 monkeypatch 注入钩子 100% 保持不变。
- **Web JSON API 路由解耦（`interfaces/web/api.py` 2,672 → 264 行，-90.1%）**：将 `/api/v1` 拆为 7 个无环模块——`_api_common.py`（Pydantic 请求体、登录限流、审计与分页边界）、`_api_auth_users.py`（鉴权与用户/令牌管理）、`_api_meta.py`（能力清单、样本目录、物种汇总、统计与检索）、`_api_selection.py`（数据库选择与后台安装）、`_api_tasks_plans.py`（任务/记录/计划/SSE 事件流）、`_api_identity_evidence.py`（specimen/isolate、运行/GOM 证据与 SNV 预警）及薄编排门面 `api.py`（保留全部测试注入钩子与兼容 re-export）。
- **研究热点与研究仓储解耦（`research/hotspots.py` 2,975 → 1,001 行，-66.4%；`research/store.py` 2,882 → 598 行，-79.2%）**：`hotspots.py` 拆出零 SQLite 的纯 DSL/求值器 `_hotspot_dsl.py`、只读预筛与对象拼装 `_hotspot_subjects.py` 与持久化仓储 `_hotspot_store.py`（同步切换至防并发 WAL 竞态的 `connect_sqlite`）；`store.py` 拆出 19 版迁移与路径限域 `_store_migrations.py`、15 个纯行映射 `_store_rows.py`、`ResearchStore` `_store_sessions.py`、队列快照/红灯 QC 校验 `_store_cohort_helpers.py` 及证据交付混入 `_store_evidence_mixin.py`。
- **MCP 服务端、研究业务服务与研究 CLI 解耦（`interfaces/mcp/server.py` 2,549 → 219 行，-91.4%；`research/service.py` 2,358 → 57 行，-97.6%；`interfaces/cli/research.py` 2,680 → 315 行，-88.2%）**：`mcp/server.py` 拆出零 MCP SDK 的安全与脱敏内核 `_server_security.py` 及三组工具注册模块 `_tools_tasks.py` / `_tools_research.py` / `_tools_trace.py`；`research/service.py` 拆出 `_service_common.py`、图形草稿混入 `_service_figures.py`、`ResearchService` `_service_sessions.py`、`ResearchObjectService` `_service_objects.py` 与 `ResearchRequestService` `_service_requests.py`；`cli/research.py` 拆出 `_research_common.py`、会话/图形 `_research_sessions_figures.py`、进化/统计/请求 `_research_phylo_stats.py`、研究对象/基准 `_research_objects.py`、文献/热点 `_research_hotspots_refs.py` 与声明式子命令树 `_research_parsers.py`（完整保留所有门面 re-export 与测试 monkeypatch 注入缝）。
- **菌株索引、离线报告生成器与主 CLI 解耦（`store/strain_index.py` 2,203 → 420 行，-80.9%；`tools/_scripts/generate_report.py` 2,533 → 877 行，-65.4%；`interfaces/cli/main.py` 2,324 → 262 行，-88.7%；全仓 `src/bacmap/` 彻底清零 >2,000 行单文件）**：`strain_index.py` 拆出零 SQLite 的纯提取模块 `_strain_extract.py`、归属指纹与对账 `_strain_owners.py`、查询聚合 `_strain_queries.py` 与 GOM 确定性重建 `_strain_rebuild.py`；`generate_report.py` 拆出纯 HTML/SVG 原语 `_report_primitives.py`、单样本板块渲染 `_report_sections.py`、队列树/热图 `_report_cohort.py` 与 PDF 进程组导出 `_report_pdf.py`（保留 FOLIO 主题契约与全部测试注入缝）；`cli/main.py` 拆出公共校验/格式化 `_main_common.py`、Web 守护进程生命周期 `_main_daemon.py`、一次性命令 `_main_commands.py` 与顶层声明式 argparse 树 `_main_parsers.py`。
- **架构防回胀契约测试（`tests/unit/test_module_decomposition_contracts.py`）**：共 23 项契约测试，覆盖全部 11 个已拆解超大模块（`chat.py`、`dbos_engine.py`、`web/api.py`、`research/hotspots.py`、`research/store.py`、`mcp/server.py`、`research/service.py`、`cli/research.py`、`store/strain_index.py`、`generate_report.py`、`cli/main.py`）的行数上限、无环边界、纯领域零底层依赖、DBOS 检查点 `__module__` 身份及门面/测试注入钩子兼容性。
- **SQLite 首次并发切 WAL 死锁修复（`store/_sqlite.py`）**：新增 `_enable_wal_mode()` 在已处于 `wal` 模式时跳过写锁 `PRAGMA`，并在多连接并发首次建库触发 SQLite `DELETE -> WAL` 锁升级 `SQLITE_BUSY` 竞态（绕过 `busy_timeout`）时以短指数退避重试并复核模式，消除并发 `personal.create_personal` / `UserService` 初始化偶发 `database is locked` 缺陷（新增回归测试）。

### SKA2 正式接入默认 pixi 环境

- **依赖打包与环境锁定（`pixi.toml`、`pixi.lock`）**：将 bioconda `ska2 = "0.5.*"`（纯静态 Rust 二进制，零额外冲突）正式加入默认 `[dependencies]`，`default` 与 `dev` 环境开箱内置 `ska` 可执行文件，无需单独安装 `recomb` 环境即可直接运行 CheckM2+gside 双门控增量 SNV 监测与模式 A 跨实验室溯源比对。
- **体检检查与契约保障（`interfaces/cli/ops.py`、`tests/unit/test_pixi_environments.py`）**：`bacmap doctor` 新增 `ska2` 可用性检查项；新增环境锁契约测试确保 `ska2` 持续打包在 `default` 与 `dev` 环境中，并同步更新中英文安装与配置文档。

### Wave 11–13 二十路第一性原理全栈审计与收尾加固（300+ 项缺陷含 7 项 P0，+478 后端 / +50 前端测试）

- **7 项 P0 级高危安全与 ADR-16 红线闭环**：
  - `tools/cli.py` 封堵 GNU `getopt_long` 缩写前缀、`--` 位置参数、`minimap2 -j`、`samtools --input-fmt-option`、`file://`/`http://` URI、`bcftools ID=@/etc/passwd` 与 FIFO 死锁；
  - `agent/sandbox/access.py` 修复 `reject_protected_home_path` 祖先目录穿越；
  - `tasks/engine/{dbos_engine,mine_repair,_outcomes}.py` 封堵 `mine` 沙箱符号链接覆写宿主机文件、敏感 JSON 注入 LLM 提示词与审批清单绕过，并为 `_step_gaxis_action` 补齐私网/回环 URL 与受保护 `$BACMAP_HOME` 路径拦截；
  - `application/{theme_css,themes}.py` 封堵 WHATWG C0/Tab/LF 控制字符 `image-set(var(--u) 1x)` 外联绕过与 ZIP 符号链接逃逸；
  - `tasks/gates.py` 将 `_find_d4_keys` 嵌套深度 >16 改为 fail-closed 并覆盖非 `strains` 嵌套 `Mapping`；
  - `agent/llm/gateway.py` 修复 `classify_text_data_class` 在中英文无空格混排下的 `\b` 词边界绕过（确保含样本 ID、邮箱、医院标识等文本不会误判为 `D0` 发往云端 D1 端点）。
- **核心性能与精度跃升**：`GenomeObjectService.search()` 消除 `CO-ROUTINE` 实现 **108.7× 提速**；`web/wetlab.py::assert_rows_owned` 由 641 次连接压缩至 1 次只读连接；科研投稿打包由 714 次 SQLite 打开压缩至 ≤40 次；SNP 距离升级位并行、MST 升级迭代算法、BibTeX/CommonMark/AG-UI SSE 解析升级 $O(N)$ 线性时间；Fisher 精确检验改用精确整数超几何众数与抗抵消 Stirling `_log_comb`（消除 `-0.068` 浮点误差）；`snv.sqlite` 迁移 2 补齐近邻与清理索引。
- **全仓零告警、更新超时与 SQLite 会话收口**：`acp.py`/`pi_rpc.py` 在 `kill()` 与池收割时主动关闭子进程 `_transport` 消除 `BaseSubprocessTransport.__del__` 竞态告警；`pty_smoke.py` 改用 `pty.openpty()` + `subprocess.Popen(start_new_session=True)` 消除多线程 `os.forkpty()` 弃用风险；`update_cmd.py` 为重启、依赖同步与子进程迁移补齐显式超时与报错；`approval`/`ops`/`research_dag`/`wetlab`/`api_research` 缺超时直连统一迁移至 `store._sqlite.sqlite_session`。

### CheckM2 三色红绿灯基因组质控门、灵活分析跳步与生信工具/物种库升级

- **CheckM2 三色红绿灯质控门（`core/analysis/genome_qc.py`、GOM 迁移 4、`dbos_engine.py`、`SamplesView`/`SampleDetailView`/离线报告）**：按完整性与污染度实施绿（≥95% 且 ≤10%）、黄（90–95% 或 10–20%）、红（<90% 或 >20%）三档门控与 `unchecked` 回退；红灯基因组在 Stage 0 即被硬阻断，无法进入下游分型、`reanalyze`、`curate`、SNV 监测、跨实验室 `trace export` 与全部科研队列，Web 与离线 HTML 报告统一展示状态徽标与警示横幅。
- **AI 规划灵活跳步与工具参数覆盖（`AnalyzeParams.skip_steps`/`tool_params`/`input_assumptions`）**：支持按输入声明跳过 `fastp` 等预处理步骤、自定义 Flye `--min-overlap`（默认 `[auto]`）与混合组装 `_ont`/`_nanopore`/`_lr` 配对，贯通 AI 计划、MCP、Web API、CLI 与 `ChatPlanCard`。
- **物种鉴定升档治理与生信工具依赖更新**：升级 `gseek ==0.10.9`、`gspec ==0.12.0`、`gside ==0.2.7`；补齐 `gside` 多档位冲突仲裁、显式指定数据库、完整报告呈现与 GOM `create_new_version(..., organism=...)` 版本化物种更新；同步 `gspec 0.12.0` 库合并（`ab_o`/`ab_k` → `aba_ok`，以及 `kpn_ok`/`kox_ok`）、为 `SBO` 分配 `sen_sero`、`CCO` 分配 `cam_vf`，支持内置物种库一键离线初始化。
- **对话配置容错与数据库管理 UX 加固**：非法 `[llm]` 配置返回脱敏 HTTP 400 可读诊断替代 500；`AdminDatabasesView.vue` 解包 `gspec.error/1` JSON 报错并新增失败横幅关闭接口 `POST /api/v1/selection/installs/dismiss-failed`。

### FOLIO 编辑出版风控制台全面改版（冻结修订 v1.10.112）

- **FOLIO 设计系统与 Token 重构（`DESIGN.md`、`tokens.css`、`app.css`）**：以“学术专著 / 编辑出版期刊”视觉语言全面替换旧多层覆盖样式，采用暖档案纸底色（`#f6f3ec`）、深墨正文（`#16150f`）、单一朱砂红编辑强调色（`#b4371f`）、微弱纸纹质感、细线分隔替代嵌套盒子及完整 `--ink`/`--on-ink`/`--chart-1..7` 语义 token。
- **双内置主题收敛与兼容迁移（`themes.ts`、`useTheme.ts`、`themes/{light,night}.css`、`theme-init.js`、`theme-sync.js`、`generate_report.py`）**：内置主题收敛为 `light` = **FOLIO**（默认）与 `dark` = **FOLIO NIGHT**（暖炭黑 `#121110` + 朱红亮色 `#f0704f`，严格限定 `:root[data-theme="dark"]`）；移除 `ink.css`/`gray.css`/`mist.css`，保留 `gray`/`mist` 别名透明映射至 `light` 并自动迁移既有偏好，第三方主题卸载或加载失败回退至 `light`（FOLIO）；独立 HTML 报告保留 `?theme=gray` 兼容并统一渲染 FOLIO 色板。
- **本地自托管 OFL-1.1 字体与最小无头依赖（`styles/fonts.css`、`frontend/licenses/FONTS.md`、`web/app.py`、`Popover.vue`）**：通过 npm 本地打包 6 个 Latin 子集 WOFF2 字体（`Newsreader`、`Instrument Sans`、`IBM Plex Mono`，约 361 KB，OFL-1.1），`app.py` 注册 `font/woff2` MIME，中文沿用本地系统字体栈，严格满足 ADR-16 零外联；仅引入轻量无头定位工具 `@floating-ui/dom` 驱动 `Popover.vue`，全部 UI 组件保持自研。
- **全局壳层与核心组件焕新**：重做 `AppShell.vue`（220px 可折叠细线侧栏、56px 顶栏、命令面板入口、`Popover` 用户菜单）、`CommandPalette.vue`、`SettingsDialog.vue`（FOLIO/NIGHT 视觉预览卡与跟随系统）、`EmptyState.vue`（细线培养皿 SVG）、`StatusBadge.vue`、`Pager.vue`、学术斜体双名法 `SpeciesName.vue` 与其余 34 个共享组件。
- **全站 38 个视图全面迁移**：期刊头版式 `DashboardView`（刊头衬线主标题、去框化细线 KPI 数据带、8/4 布局、编号 `<figure>` 图版与实时事件流）、分屏宣言 `LoginView`（精细系统发育树与菌落图版）、全站 `.filters--toolbar` 列表页与 8/4 `.article-grid`/`.article-aside` 证据详情页、编辑部风格 AI 对话组件、点阵绘图纸风格 `.canvas-paper` 流程编排与 DAG 画布、`.settings-layout` 系统管理后台及出版级 240px 衬线 `NotFoundView` 版权页。
- **可访问性与响应式打磨**：修复移动端（390px）筛选栏折叠特异性、卡片标题窄屏折行、顶栏按钮高度对齐与中文断行孤字（`text-wrap: balance`），桌面（1440px）与移动端（390px）双主题实机截图零溢出、零资源失败。
- **测试与质量门禁**：`tests/unit/test_theme_contracts.py` 由 8 项重写并扩展至 10 项（将原 INK/MIST 契约重写为 FOLIO/NIGHT 契约，并新增 `font/woff2` MIME 与 6 文件 Latin WOFF2 校验）；报告模板版本标记由 `13` 升至 `14`（旧缓存报告下次打开自动按 FOLIO 色板重渲染），治理版本锚点推进至 `v1.10.112`，报告色板断言由 `#08090a` 更新为 FOLIO/NIGHT `--bg` 值；测试基线 4212 → 4214（4218 collected，4 env-skipped，0 failed）；`vue-tsc && vite build`、前端 16 项 Node 单测、`ruff`、`mypy`、`import-linter`（8/8）与 `mkdocs build --strict` 全绿。

### 全仓多轮五子代理深度代码质量与安全专项加固（Wave 1–10，共修复 480+ 项实证缺陷）

- **安全、RBAC 与 ADR-16 红线收口**：
  - **MCP 研究工具与计划路径限域（`interfaces/mcp/server.py`）**：对 `cloud` D2 MCP 客户端逐对象强校验 `session_effective_data_class` / `study.data_class` / `phylo|logistic` 分析级别 / `request.data_class`，彻底阻断 D3/D4 研究对象、分析结果、证据边与提案草稿外泄；MCP 计划创建/修订前置 `validate_input_path` 与受保护 `$BACMAP_HOME` 路径拦截，并在 D1 Profile 下脱敏宿主文件指纹与错误原文。
  - **LLM 端点与仲裁器 SSRF/出境边界（`agent/llm/endpoints.py`、`agent/llm/arbitration.py`）**：拦截十进制/十六进制/八进制/短写 IPv4 字面量、`localhost.`/`*.localhost`、RFC 6598 CGNAT（`100.64.0.0/10`）及非全局映射地址；校验 `LlmEndpoint.admin_url` 与 `StrataArbiter` 管理地址并禁用环境代理与 3xx 重定向。
  - **沙箱与内置对话数据分级门禁（`agent/sandbox/access.py`、`agent/llm/chat.py`、`interfaces/web/app.py`）**：修复 `allowed_roots=[]` 空放行缺陷并递归拦截子目录 `.ssh`/凭据目录与特殊文件符号链接；`_attachment_content_class` 升级为 64 KiB 全文件分块流式扫描消除 50 行/32 KB 截断绕过；`_TaskTooling.task_result` 按任务类型（`write`/`mine`/`record`）阻断 D3/D4 结果向低分级 LLM 外发；`_GaxisChatTooling` 强化任意路径敏感文件与数据分级校验；`_UiActionTooling`/`_DataCardTooling` 启用 `sequential=True` 消除多卡片并发乱序；`app.py` 自动解读工厂透传 `web_auth_enabled`。
- **SQLite 并发、崩溃安全、守护进程与运维恢复（`store/`、`tasks/`、`core/resources.py`、`interfaces/cli/{main,ops}.py`）**：
  - `purge_run_artifacts` 增加 `data/snv.sqlite::snv_profiles` 引用检查（fail-closed），`bacmap backup` 纳入 `data/snv.sqlite`、`personal.json`（`0o600`）、自定义流程模板与 `imports/**/*`；`ops.py` 的 `restore` 改为同盘暂存目录原子校验与替换，强制校验 64 位 SHA256 清单、拒绝符号链接/加密/重名 ZIP 成员与游离文件，替换前清理 `-wal`/`-shm`/`-journal` 附属文件并修复 `EventLog.prune` 的负天数与 UTC 时间戳比较。
  - `StrainGenotypeIndex` 改用 `isolation_level=None` + `_immediate()` 避免失败写毒化事务，且 `rebuild_from_gom` 权威清理已删除的 `specimen_id`；`GenomeObjectService` 增加 `RLock` 并将 `create_new_version` 收口进单事务；`register_watch` 首次自动迁移 `tasks.sqlite` 并以 `BEGIN IMMEDIATE` 去重；`IsolateService.delete` 默认在事务内校验 `strain_metadata` 与化验结果关联；`store/_sqlite.py` 统一提供百分号转义的 `sqlite_ro_uri()` 且 `schema_version()` 只读不建空库；`results_layout.py` 与 `runs.py` 封堵路径穿越与符号链接越界。
  - 修复 `tasks/notifier.py` 与 `interfaces/web/hotspot_watch.py` 在 Python 3.12 下 `self._stop` 遮蔽 `Thread._stop()` 及停止后未从全局表注销的缺陷；`interfaces/cli/main.py` 守护进程收紧 `pid <= 0`/`PermissionError`/PID 文件归属校验，将鉴权检查前移至 `_daemonize()` 之前并在应用构建就绪后再回写状态与 `ready_fd`；`core/resources.py` 修正 cgroup v2 祖先链读取、0 MB 内存宿主机回退、`bool`/非有限数及负数预留值处理。
- **生信工具解析、溯源交换包、基线门控与任务引擎加固（`workflow/`、`core/`、`tasks/`、`tools/`、`interfaces/views.py`）**：
  - 修复 `generate_cgmlst_summary.py` 与 `mst_to_newick.py` 忽略 `gmlst` 聚合 `nodes[*]["members"]` 丢株、环路递归与非连通森林问题；`run_gspec_typing.py` 与 `run_dec_typing.py` 将正常零命中 `TYPING_NO_DATA` 映射为 `no_hits`（退出码 0）；`core/utils.py` 对 `multiple_hits`/多等位冲突标记 `ambiguous`；`generate_snp_summary.py` 规范化大小写与非 ACGT 缺口；`snv_gate.py` 与 `snv_index.py` 修复 `0/0`/`NaN` 共享率回退并在 `compute_snp_addresses` 强制 `min_shared_fraction` 与非负过滤。
  - 修复 `workflow/trace_exchange.py` 查询 `genome_objects`/`payload_json` 最新版本的 cgMLST 读取逻辑、ST 归一化（`ST-11`/`ST011`→`11`）、`parse_mlst` 与 `resolve_live_skf_path` 复用及物种码大小写归一化；`core/analysis/trace_bundle.py` 与 `interfaces/web/trace.py` 补齐清单/标签白名单、解压比与共享字节上限、加密/非常规成员拒绝及 `Content-Disposition` 文件名消毒。
  - 修复 `store/baseline.py`、`tasks/gates.py` 与 `interfaces/views.py` 对 `not_*` 物种判定误匹配、样本详情符号链接越界、质控回填与非有限数处理；修复自定义流程模板校验、DBOS CAS/重跑/恢复、DAG GC 保护运行中产物与 `bio_inspect_dataset` D4 标注。
- **科研工作台统计、DAG 缓存、容器沙箱与发表门（`research/`、`agent/sandbox/`、`tasks/engine/dag_engine.py`）**：
  - `hotspot_mining.summarize_hotspot` 传入 `match_ids` 时保持排除已驳回命中；`hotspots.py` 仅在真实缺表时置空匹配，遇瞬时 SQLite 锁直接上抛防止误清热点并推进游标；`update_reference_identifiers` 对锁定 Claim 引用拒绝改写 DOI/PMID；`claim_export.render_claim_evidence` 支持渲染 P1 `session["stat"]`；`reference_import.py` 修复 UTF-8 BOM、圆括号 BibTeX、错误隔离与 RIS 续行；`ResearchRequestService.approve_request` 遵循人工覆盖并去重队列成员；发表门 G3 拒绝未复核会话。
  - `numeric_audit.py` 改用 ASCII 词边界确保紧贴中文文本的虚构数字被纳入审计；`render.py` 过滤非有限数并转义森林图 SVG 文本；`dagstore.py`/`dag_engine.py` 校验缓存命中端口与产物完整性（损坏时淘汰重算）并跨整波并行检查 checkpoint；`operators/builtin.py` 与 `agent/sandbox/__init__.py` 对 Dockerfile 参数 `shlex.quote` 转义，并修复本地 `bacmap-env:<tag>@sha256:<hex64>` 在 `PodmanRunner` 下的校验与启动。
- **报告离线安全、主题包、可视化、湿实验 CAS 与前端/CLI 契约（`tools/_scripts/generate_report.py`、`application/theme*`、`interfaces/{gvixb,web,cli}/`、`frontend/`、`docs/install.sh`）**：
  - `generate_report.py` 移除队列 HTML 中的外网 CDN `<script>`/`<link>` 严格满足离线零外联，补齐多处 HTML/SVG 与 `_js_str`（`\u003c`/`\u003e`/`\u0026`）转义；`theme_css.py`/`themes.py` 封堵 CSS `error` token、空白前缀协议绕过与流式有界 ZIP 读取；`gvixb.py` 禁止非有限数、防御异常 FASTA/GFF/TSV 并支持 `annotation.json.gz` 回退。
  - 湿实验提案与五张存储表全面启用 `allow_inf_nan=False` / `allow_nan=False`，将 `LabResultRecord` 绑定至目标主体、允许同目标多条待审化验提案，并为 `SpecimenAssign` 补齐成员目标 CAS 校验；修复 `RecordsView.vue` / `RecordBody.entry_id` 整型 422、无索引 `/api/v1/samples` 9 列排序、`echarts.ts` 生命周期泄漏、CLI JSON 输出契约与 `docs/install.sh` 测试隔离。
- **Wave 5 五域深度加固（65+ 项实证缺陷，含 5 项 P0）**：
  - **Agent Chat / 外部 RPC / LLM / 沙箱构建**：收紧 `gateway.py` `_classify_outbound_prompt` 仅对静态可信 D1 信封走 `layers` 扫描（封堵前缀与非 `layers` 键 D3/D4 出境绕过）；`AutoInterpreter` 严格校验实时 `effective_backend == "builtin"` 并显式传 `backend_id="builtin"` 防止无人值守唤起外部代理；`AcpHttpBackend` 禁用 `trust_env` 与重定向并升级为字节有界 SSE 流解析；`env_build.py` 拒绝非法代理/镜像 URL 与 Shell 元字符；`interpret.py` 将 `key_findings` 纳入 C5 分析结论门；修复 `PiRpc`/`AcpStdio` 子进程即退死循环（防冻结事件循环）、池锁泄漏与已关闭事件循环淘汰，修复 `PiRpc._agent_end_events` 跨轮失步、`EndpointLimiter` 动态降限越界与 `external.py` D3/D4 上下文/未标历史外泄。
  - **Web 鉴权 / MCP 传输 / 身份存储**：`LoginThrottle` 禁止驱逐活跃锁定键防止暴力撞库绕过；`personal.py` 密钥轮换时同步吊销全部会话与 API 令牌并支持自定义用户名；`catalog`/`stats_summary`/`api_research`/`_outcomes`/`wetlab` 统一改用百分号转义只读 `sqlite_ro_uri()`；`verify_session` 改用 `consteq` 修复非 ASCII Cookie 500；`mcp/profiles.py` 配置损坏/非字符串 fail-closed 至 D1；`mcp/confirm.py` 为 `zenity` 增加 `--no-markup` 并为 `kdialog` 加 `--`；`mcp/http.py` 补齐 IPv6 `[::1]` 方括号与非回环拦截；登录推迟审计/清限流至 `create_session` 成功后；限制 `create_api_token` `expires_days` 范围；`sample_sheets.py` 防御 0 表/畸形 XML/无限空行；`stats_summary` 修正 `knowledge_entries` 表名；`events/stream` 仅按 ASCII 数字解析 `Last-Event-ID`。
  - **Core 生信分析 / 验证器 / Workflow 脚本**：`DeterministicVerifier` 覆盖 CARD 无 `bla` 前缀关键碳青霉烯酶/ESBL（`NDM-1`/`KPC-2`/`OXA-48`/`VIM-1`/`IMP-4`/`CTX-M-15`）并拒绝负/零/Unicode ST；`nli_reflector` 支持 `O157:H7`/`O3:K6` 冒号血清型、剥离 `N/A`、识别 CARD 幻觉与中性+否定混提回填；`gside_species._is_identified` 拒绝 `Mixed/Unknown` 等非判定文本；`workflow/progress.py` 适配真实 `gmlst-typing-v1`/`gspec.report/1`/`schemes` 产物结构；`SummaryView` 防御 `inf`/`nan` 并解包 GOM 信封；`tool_selection_validate` 修复多标签物种（`VCH`/`MPN`/`SHI`）匹配；`config_validation`/`fastq_probe`/`read_mapper`/`gspec_typing`/`run_recombination`/`annotation_parse`/`verify_reference_accessions` 全面加固。
  - **科研统计 / 绘图 / 报告 / 文献**：`figure_checks.py` 用 `expat` 回调跨编码拦截 UTF-16/32 DTD/ENTITY、阻断 SMIL 动画 XSS 与 `element.tail`/多行 CSS `url()` 并前置文件体积上限；`research/config.py` `validate_package_spec` 禁止远程/VCS URL 绕过镜像白名单；`phylo.py` 修复 BEAST2 XML 重复 `id`、`+G` `gammaShape` 状态节点与 IQ-TREE2 `-B 0`；`report_dag` 接入 SVG 安全门并兼容 XML 声明头；`reporting.py` 将投稿包产物严格限域至单会话子目录并转义 Markdown/TSV；`reference_lookup`/`references`/`reference_format` 实现损坏 `config.toml` fail-closed、URL/年份校验与 BibTeX `{`/`}` 转义；`power`/`regression`/`claims`/`generic`/`hotspot_report`/`benchmarks`/`dag`/`stats`/`discovery` 补齐零格/非有限数/常量结局/传播措辞门/空 `sha256` 等边界校验。
  - **CLI / TUI / 生信工具 / 任务助手**：新增 `terminal.safe_print_json` 防止 DEL/C1 破坏 JSON 输出；修复 `store/ordering.py:sort_dicts` 丢弃字段映射（`st`→`sts`、`serotype`→`serotypes`）；修复 `StepWatcher` 在 `reanalyze` 下永久屏蔽重算产物事件；收紧 `validate_sample_name`/`_validate_sample_id`/`validate_specimen_id` 拒绝 `.`/`..`/`-`/尾随换行；修复 `bacmap imports prune` 通过 `svc.file_path()` 真正清理落盘文件并解析相对 `--home` 与修正非 dry-run 提示；修复 TUI `/approve <prefix>` 快照解析与裸 `/` 崩溃、`wetlab` 跳过空表并尊重显式 `--*-sheet`、`run_analysis.py` 空队列非零退出、`console` 短前缀审批、`quickwin` 物种模糊匹配、`_outcomes.complete_finalization` 非终态 `RUNNING` 保护、`tasks/progress` 元组索引、`pty_smoke` 回收与 `samtools mpileup` 参考路径展开。
- **Wave 6 五域深度加固（59+ 项实证缺陷，含 5 项 P0）**：
  - **Core 领域 / 应用计划 / 存储 / 任务助手**：`PathogenRegistry.resolve()` 取消盲目 3 字母回退并补齐 `ECO`/`VPA` 规范别名，彻底阻断未注册临床菌种误撞已知病原，`code_map()` 修正 `INTENTIONAL_MERGES` 子集校验；`_runtime._system_db_inconsistent()` 改用 `sqlite_ro_uri` 与 5s 超时并区分瞬时锁与真实损坏防止健康 `dbos.sqlite` 被隔离；`PlanService` 纳入 `ResearchParams.code_path` 指纹、禁用 `NaN` 序列化、先验输入再提交并加每计划提交锁阻止并发双提交；`cgmlst_projection` 消除重复 `sample_id` 假 `OUTBREAK` 并修正 `CgmlstThresholds` 相等/哈希与负阈值校验；修复 `_gmlst_env_sh_cache_dir` 多行匹配、`scan_custom_modules` 异常隔离、`KnowledgeStore.approve` 空白审阅者拦截、`dag_runner` 透传 `env` 与超时解码、`assembly_qc` 非有限数与裸 `>` FASTA 头、`tasks/params` 非有限 `alpha`/空 `advstats`、`core/utils` 负等位与 CRLF、`sample_summary` 适配 v1.10.72 面板。
  - **Snakemake 规则 / 工作流编排 / 脚本**：`collect_summary.parse_tsv` 改用 `splitlines()` 保留尾随空列（修复末行 AMR 命中丢失）并防御非字典 `qc`；`snv_surveillance` 在 `ska` 失败时保留既有距离/SNP Address/预警、尊重 `conf.enabled=False` 并透传 `min_shared_fraction`；`snp.smk` 增加 `iqtree -redo`、双样本成对树回退与 `recombination` 模块门控；`snv.smk` 补齐 `taxonomy_validate` 门控；`vendor_cgmlst_schemes` 校验方案名、传 `--cache-dir`/`--force` 并阻止匹配同名目录；`samples_registry` 支持 `UNK` 物种升级、相对 `home` 路径解析与 `flock` 并发锁；`workflow/proc.py` 捕获 `BaseException` 清理进程组并关闭管道；`WorkflowRunner` 过滤非正 `mem_mb` 并回退环境变量；全部 14 处 `.smk` 规则对 `$(dirname ...)` 与 `"$PATH"` 加引号；`run_taxonomy_validation`/`run_checkm2_qc` 改用进程组回收；`cgmlst_profiles` 拒绝显式 `FAILED`/零调用/混方案队列；`selection_path` 相对环境变量按 `project_root` 解析。
  - **CLI 命令 / 生信工具**：`tools/_common.py` 新增 `_validate_output_file` 并在 `bio_seq_ops`/`bio_fastq_qc`/`bio_seq_convert` 全面强制输入输出路径限域；`fastq_qc` 改为基于序列而非读段 ID 计算重复率并忽略空接头；`update_cmd` 校验已知 tag（拒绝 `-`/分支名）、修正降级提交差、处理 `unknown_tag` 非零退出、校验 `--repo`、`--json` 静默子进程与迁移异常捕获；`approval` 签名全字段消毒；`query_lab_results` 组合 `sample_id` 与其他筛选条件；`_search_fulltext` 复用 v1.10.72 AMR/毒力基因提取并对齐 `count`/`total`；`cli/selection` 尊重 `--selection`、JSON 错误输出与拒绝无 `--yes` 的 `--json` 写；`cli/research` 尊重 `phylo xml --alignment`、补齐 `--json` 输出与异常转换；加固 `cli/{users,specimens,evidence,config_cmd}` 及 `tools/{pipeline,tool_catalog,services}`。
  - **Web 路由 / 数据库安装 / Markdown**：`web/research` 收紧 `_safe_input_path`（拦截 `workflows`/`artifacts`/`workspaces`/`.sqlite*`/`.env*`/`config.local*`）、扩展 `_safe_research_error` 脱敏、透传 `_Templates` 注入 CSRF 令牌、校验表单 JSON 类型与 `data_class` 边界并将 `KeyError` 映射为 404；`web/chat` 在 `DELETE` 与切换后端 `PATCH` 上获取 `claim_active_run` 锁并对 `attachment_ids` 限长（20）与去重；`store/pipelines` 改用 `mkstemp` 原子写且 `web/pipelines` 对损坏 YAML 返回 422；`gvixb` 拒绝非有限 JSON 常量与布尔距离；`api_research` 捕获 `ArtifactCorruptionError`/`KeyError`/`ValueError` 返回 409/404；`web/databases` 启用 `DEVNULL`/`start_new_session`/行长截断/超时与进程组回收；`api.py`/`curate.py` 限制 SQLite 64 位整型边界；`markdown.py` 消除表分隔回溯、隔离行内代码并优先渲染链接。
  - **Vue 3 前端 / AG-UI 控制台**：`useChat.ts`/`agui.ts` 通过 `messages.value` 代理重绑流式草稿、`onOpen` 精确确认受理并保留中止草稿；移除 `ResearchStudyView`/`ResearchSessionView` 无效 `/plans/:id` 链接；5 个列表视图 `writeRoute()` 改用 `queryRecordFromRoute` 清理已移除筛选参数；`AdminPipelinesView` 增加 `canDeleteCurrent`/`validateSeq`/去重副本名/`pointercancel`/定时器清理；文献表单规整 `year`；`TaskDrawer` 监听 `initialSeq`；3 个详情页对 `view.url` 包裹 `appUrl()`；`AdminDatabasesView` 改为防重入防卸载轮询并保留非 gspec 安装任务；`KeyValueEditor` 支持对象/数组 JSON 往返；`useTheme`/`SettingsDialog` 支持删重装 CSS 驱逐与缓存刷新并阻止忙碌期误关。
- **Wave 7 五域深度加固（60 项实证缺陷，含 6 项 P0）**：
  - **任务引擎 / DBOS / 恢复 / 通知 / 资源**：`dbos_engine.py` 在 Phase 2 前与 `LockException` 重试环路响应取消、`mark_task_terminal` 用 `BEGIN IMMEDIATE` + `approval_finalizations` 守卫并发出 `awaiting_approval`（90%）而非提前 100% 完成通知、`_workflow_guard` 阻止重放 `succeeded`/`awaiting_approval`、`_step_run_reanalyze` 接入宿主机资源规划；`task_engine.py` 在 `_transition` 原子拦截待决审批提交、重启/DAG 审批清零并回填 `workflow_id`、curate 状态翻转时在事务外重试候选校验；`recovery.py` 改用 `sqlite_ro_uri`、分块 `IN`（≤500）与排除待决审批收尾；`notifications.py` 捕获 `http.client.HTTPException` 并隔离单 watch 异常；`_outcomes.py` 排除 `repairs/` 并用 `sqlite_ro_uri`；`resources.py` 独立追踪 cgroup 祖先链 `limit`/`headroom`；`_runtime.py` 隔离 `-journal`。
  - **存储层 / SQLite**：`results_layout.link_run_results` 校验样本段名、拒绝 `runs` 与符号链接目录；`import_jobs` 强校验安全 `job_id`/文件名并拒绝 NUL 与符号链接路径；`wetlab_targets._open_ro` 改用 `connect_sqlite(read_only=True)` 且不再静默吞掉 `sqlite3.Error`；`ownership`/`catalog` 跨 `samples.tsv` 校验菌株/样本归属与多样本冲突；`GenomeObjectService` 写路径改 `except BaseException:` + 事务守卫；`DatasetRegistry` 改用 `connect_sqlite` 并将候选哈希移出 `BEGIN IMMEDIATE` 锁外；`StrainGenotypeIndex` 对基因计数去重、冲突清零 `prelim=0`、`rebuild_from_gom` 批量加载身份/归属并向上传播 `IdentityConflictError`、`_append_gene_hits` 用 `_safe_float`、`sample_page` 空串排末、`species_summary` 合并 `Unknown`；`baseline` 拒绝 `passed_filter_reads=0`、复核 `gate.manifest_sha256` 并拒绝越界符号链接 summary；`runs` 改用路径边界前缀匹配并在清理隔离后复核活跃任务与独占性。
  - **生信核心 / 验证器 / 报告 / 前端视图**：`DeterministicVerifier` 在任一 AMR 面板失败或血清型状态失败/占位符（`-:-`）时判失败；`nli_reflector` 支持英文系词与中文 `是` 并过滤停用词；`ecoh_serotype_summary` 剥离 `-:-`/占位符；`trace_bundle` 强校验非对象根、拒绝 `bool` 等位与非列表 loci；`generate_report` 校验 `--sample`/`--group` 防穿越、恢复全局 `RESULTS_DIR`、支持按组分发现 `snp/*/snp_summary.json`、修复单相沙门菌抗原式（`1,4,[5],12:i:-`）、对称查距与缺失格 `—` 及原子写队列报告；`run_analysis` 改用 `summary_amr_genes`；`snv_gate` 校验顶层 `status` 与二名法/排除 `sp.`/`spp.`；前端修复 `TaskDetailView` 候选闪烁与 `useLatestRequest`、`DashboardView` DOM 变更重挂/卸载销毁、`DagView` 权限门控与密码签名框、`ResearchHotspotView` 竞态、`ChatWorkspace` 流式切换保护及 `ChatDataCard` 延时释放 Blob URL。
  - **科研统计 / 系统发育 / DAG / 文献**：`ResearchService.attach_figure`/`create_draft` 严格限域 `$BACMAP_HOME`、草稿接入质量/XSS 校验且按 `spec.kind` 选择规范 spec；`dag_engine` 将代码审核绑定至 `dag.plan_hash()` 防篡改绕过；`phylo.render_iqtree_command` 修复 `-B` 插入拆分 `-T AUTO`；`dagstore.put_artifact` 在游离归属时刷新 producer；`regression.fit_logistic` 内部标准化 + SVD 协方差反变换修复大尺度协变量病态矩阵；`numeric_audit` 覆盖千分位逗号、单位后缀（`512mg/L`/`99x`）与纯数字括号（`OR(999)`）；`claims.validate_claim` 拒绝批准含 D3/D4 证据的 Claim；`advstats` 拒绝数字开头标识符并修复 matching SMD（排除 `distance` + 空/NA 守卫）与 IPTW NA 权重过滤；`references`/`reference_format`/`reference_import` 拦截 DOI/PMID 冲突、转义 BibTeX 反斜杠、支持 `#` 拼接并优先 RIS `PM`；`reporting` 保留相对路径防同名覆盖；`hotspot_mining` 复用中文药敏状态解析且 `hotspots.promote` 返回冻结队列。
  - **Agent / 外部适配器 / MCP / Web 鉴权**：`agent/chat/external.py` + `acp.py` + `pi_rpc.py` 强制执行 ADR-16 `enforce_external_policy` 并对全部历史条目按数据分级过滤；`endpoints.build_openai_model` 禁用 3xx 重定向与环境代理；MCP `bacmap_confirm_plan_locally` 与 `bacmap_task_cancel` 对 D1 Profile 统一脱敏；ACP `_decide_permission` 拦截越界/敏感宿主读路径；`ChatAttachmentStore.save_figure` 拒绝符号链接/超大文件/敏感目录并设 `0o700`；`BuiltinChatBackend` 在 `finally` 释放客户端、传 `stop_above=ceiling`、线程化策略检查并尊重 `BACMAP_WEB_TOKEN`；Web `auth` 合并多 `Cookie` 头、拒绝重复 `Host` 头并为 `LoginThrottle` 增加单 IP 槽位上限；ACP/Pi 区分可重试传输断连与不可静默重放的超时/RPC 错误。
- **Wave 8 五域深度加固（59 项实证缺陷，含 3 项 P0）**：
  - **Core / Store 安全与并发**：`store/pipelines.py` 为 `resolve_pipeline`/`build_runtime_manifest` 新增 `allow_file_path=False` 并在 Web 任务/登记表路由强制关闭文件路径解析（封堵任意 `.yaml` 读取预言机与管理员流程绕过）；`PathogenRegistry.resolve` 收紧多词元解析阻断未知种误落回 1 词元、`cgmlst_projection` 优先 `resolve_species`；`snv_index`/`chat`/`users`/`lab_results`/`strain_metadata`/`knowledge` 全面补齐 `BEGIN IMMEDIATE`、守卫式 `ROLLBACK`、≤500 分块 `IN`、`connect_sqlite` 与 `cgmlst_reference` 方案名路径限域；`summary_schema` 过滤占位符并修正 `0`/`0.0` 组装指标丢弃。
  - **CLI / 计划服务 / 配置 / 守护进程 / 安装脚本**：`config.py` 支持动态 `BACMAP_HOME`、`debug_mode(home)`、`~` 展开与 `[ui] cli_language > BACMAP_LANG` 优先级；`PlanService` 按 `db.parent` 判定 debug、将提交锁前移至 claim 之前、重试时遇输入漂移转 `FAILED` 并将自定义流程 YAML/`.smk`、`sample_sheet_id` 与 `gaxis` 本地源纳入指纹；`main.py` 守护进程 PID 文件记录 `/proc/<pid>/stat` starttime 并校验 cmdline/home 防 PID 复用与跨实例误杀；`user create`/`passwd` 新增 `--password-stdin`，`docs/install.sh` 以 `0600` 创建日志/环境文件、一次密钥改走预保存 FD、修复 systemd `Type=simple` 前台启动与 `port_busy` FD3 误关及 `install.json` JSON 转义；`ops._promote_staged_restore` 逐级拒绝目标符号链接逃逸；`console.py` 接入 ADR-07 结构化审批签名；`update_cmd` 遇 schema 错误/重启失败以非零退出并注入 `PYTHONPATH`；`imports_cmd` 拒绝负天数与穿越/符号链接；`quickwin.run_reference_ls` 透传 `--home` 并修复 `genomes` 键展示。
  - **Vue 3 前端 / 控制台交互**：修复 `TasksView` 全量扫描报错后骨架卡死、`AdminPipelinesView` 模板切换/YAML 同步竞态与延迟撤销 Blob URL、`AssemblyQcPanel` DOM 重建后图表解绑重挂、`PlanDetailView`/`GomDetailView` 响应式 `version` 监听、`ChatPlanCard` 补齐 `plan.confirm` 权限门、`AdminUsersView` 令牌竞态锁与角色下拉失败回滚、`SampleDetailView` 非阻塞可取消运行扫描、`useChat`/`ChatView` 配置失败报错与重试、`Samples/Specimens/Isolates/TasksView` 翻页/路由清除搜索防抖定时器、5 个列表页补齐 `useLatestRequest` 与 `ResearchStudyView` 防重入及保留搜索态。
  - **Web 路由 / 湿实验导入 / 数据库安装 / 溯源 / 科研**：`wetlab` 校验 XLSX ZIP 炸弹解压体积/比例并流式限制表/列/行数；`web/imports` 按 `owner_user_id` 限域解析并统一未知/他属目标响应彻底关闭跨租户存在性与菌株计数预言机；`DatabaseInstallService` 用超时定时器在流式读取期强制终止挂起进程组并释放活跃槽；`web/trace` 线程池卸载同步比对、关闭上传句柄、对齐 multipart 参数上下界与 URL 百分号编码；`ChatOrchestrator.default_backend_id(actor)` 依据角色可用后端回落；`list_gom_objects` 下推 SQL `ORDER BY`/`LIMIT`/`OFFSET` 消除跨页错序与 5000 截断；`web/research` 经 `read_artifact` 强校验加载会话产物、校验 `rules` 对象、先验 D2 再验包并将损坏映射为 409；`hotspots` 拒绝空白标题；`create_task` 按规范去空白样本 ID 校验归属。
  - **生信工具 / Snakemake / 脚本**：`tools/cli` 与 `read_mapper` 全面执行输入/输出路径限域、`shlex` 禁用路径/输出覆盖参数及临时文件原子替换；`_validate_sample_id` 拒绝前导 `-`；`snp.smk` 新增 `bwa_index` 规则、处理 0-SNP 星状树并在双样本距跳过 `N`/缺口；`fetch_reference_genomes` 限域输出路径、`urlencode` 与原子写；`collect_summary` 暴露损坏/错误面板 `panel_status` 并原子写；`run_gspec_typing` 无条件识别 cluster JSON 报告；`run_recombination`/`gside_species`/`run_gmlst_typing` 迁移至 `run_process_group` + 超时 + 暂存原子输出；`Snakefile`/`report.smk` 防空 `custom_rules_root` 扫当前目录、校验重复/非法样本 ID 并限域自定义目标；`generate_snp_matrix` 过滤非有限 `QUAL`/短行与安全解析 GT；`kraken2_report`/`generate_cgmlst_summary`/`tools/seq` 修复非有限数、对称缺失距省略（不误填 0）与 `.gz` 自动解压。
- **Wave 9 五域深度加固（60 项实证缺陷，含 4 项 P0）**：
  - **任务引擎 / 工作流编排**：`reanalyze` 解绑硬链接元数据与流程/工具选择副本、原子落盘 `.bacmap_request.json`/`.bacmap_samples.tsv` 并在 `_step_run_reanalyze` 透传完整覆盖；`run_process_group` 注册 `SIGTERM` 进程组回收且 `_plan_task_kill` 全深度 BFS 遍历嵌套进程组；`delete_workflow` 非缺失错误 fail-closed、`reconcile_stuck_tasks` 回收已迁移库中 `workflow_id=''` 游离运行任务；`_cohort_targets` 对齐 `wants("snp")` 与 cgMLST `ToolSelection`；`reanalyze_workflow` 保留恢复 `base_run_id` 并将结果链接/摘要/入库/压缩包入 `@DBOS.step`；`assembly_long.smk` 加 `nullglob` 与非空校验、`annotation.smk` 尊重显式 `BACMAP_ANNOTATION_ENABLED`；`snv_surveillance`/`trace_exchange` 暴露 SKA2 报错并拒绝非法样本 ID/符号链接；`runner`/`samples_registry` 加并发文件锁；`notifications` 指数退避与重试上限；`progress`/`StepWatcher`/`recovery` 补齐状态守卫、6 面板下界与 `MAX_RECOVERY_ATTEMPTS_EXCEEDED`。
  - **存储 / 核心 / 报告 / Gvixb**：`gvixb` 适配 v1.10.72 `gspec/panels`、`_MST_META_KEYS` 白名单、流式 FASTA/组装上限与有效复制子长度；`store/runs.resolve_config` 改为 `deep_merge`；`snv_gate` 对 `NaN` 共享率 fail-closed 为 `0.0`；`summary_amr_panel_state` 排除毒力/质粒面板；`generate_report` 透传 `serotype`、临时文件加随机后缀并防御 `None`/非有限指标；`store/pipelines` 校验字典/损坏回退/符号链接与 `PipelineNode(allow_inf_nan=False)`；`nli_reflector` 改用 `as_uri()?mode=ro`；`fastq_probe` 捕获截断 gzip `EOFError`/`zlib.error` 并剔除 CRLF。
  - **科研工作台 / DAG / 文献**：`numeric_audit` 收紧标题前缀、`figure_checks` 解码 CSS 转义、`service`/`claims` 将 `cluster_note` 与元数据曝光纳入级别判定、`builtin` 复用共享镜像校验并清空构建目录；`dagstore` 事务化 GC 并允许回收失败/取消节点产物归属；`advstats` 补齐 `nrow(co)<2`/KM `n_used`/`na="null"`/非有限数校验；`dag_engine` 规范化 `spec.ref` 缓存键、校验生产者数据分级并在 checkpoint 前检查取消/失败；`SandboxRequest` 透传 `cpu`/`mem_gb` 且 `dag_runner._build` 接入有界进程组；`hotspots` 修复空列表/分块 `mark_seen`、仅计活跃 `unread_counts` 与事务化 `promote`；`claims` 收紧 ASCII 词边界措辞门；`reference_import` 支持无 `ER` 结束的 RIS 记录与引号感知 BibTeX 扫描（兼顾未闭合引号条目隔离）。
  - **Agent / LLM / 对话 / MCP**：`acp`/`pi_rpc`/`external` 全部透传 `home` 执行 ADR-16 策略、无 `home` fail-closed 至 `D1` 并将调试双开关上限封顶于 `ai_max`；MCP `_evidence_item_class` 解析 `session`/`package`/`run`/`report`；ACP 透传 `workdir` 并拦截 `file://` 越界与非 `file` 协议；MCP 与 Web 对话计划全量校验非 HTTP `source`/宿主机路径与普通用户 `sample_sheet_id`；MCP DAG 节点/产物强制分级封顶并剔除宿主路径；`GaxisUpstream` 增加 `_validate_path_arguments`；`external.py` 强化 `PageContext` 级别过滤与已标注会话历史隔离；`gateway` 按线程隔离代理且 `endpoints` 禁用跨循环 keepalive；`attachments` 引入 `allowed_figure_roots` 白名单；补齐 AG-UI 中途出错收尾与 Pi RPC 错误终止；脱敏 MCP 任务/数据库状态并屏蔽 `.sqlite*` 输入与 UTF-8 BOM CSV 头。
  - **Web / 鉴权 / 前端 / CLI**：`PipelineValidateBody` 保留 YAML `name:`；严格 `normalize_host` 与共享 `is_same_origin`；拒绝对跨类型 `samples`/`scope` 提交；湿实验导入建议/预览/审批与 409 冲突按 `owner_user_id` 隔离；`TaskDrawer`/`AdminPipelinesView` 补齐竞态/卸载守卫；`/api/v1/tasks` 支持服务端 `sort`/`order`；`trace`/`pipeline_cmd`/`ops` 统一改用 `safe_print_json`；修复 `AdminDatabasesView` 全局安装横幅/活动键/`gmlst.downloaded` 重算、`useTheme` CSS 元素身份守卫、`SpecimenDetailView`/`IsolateDetailView` 挂载与待决任务清理及 `ResearchClaimView` 过期文献 ID 重置。
- **Wave 10 五域深度加固（59 项实证缺陷，含 3 项 P0）**：
  - **工作流规则 / 生信工具**：`typing_amr.smk` 与 `gspec_typing.smk` 改为条件参数 `scheme_arg`/`databases_arg`/`declared_species_arg`（修复 33/43 与 22/43 物种空参数崩溃）且 `run_gspec_typing` 原子写盘；`tools/cli._parse_safe_args` 扩展禁用参数与打包短选项字母集；`qc.smk` 停止将 `kraken2_custom` 未分类读段送入 `fastp`（改为并行读段质控）；`_run_project_script`/`run_snakemake` 接入 `start_new_session` 进程组回收与 7200s 超时对齐；`snv_surveillance` 前置缺失 SKF 校验并先比对后入库防止 `snv_profiles` 脑裂；`samples_registry` 拒绝控制字符 TSV 注入；`run_analysis._cohort_members` 补齐双端读段/`wants("snp")`/cgMLST 校验与 `--sample` 单行暂存表；`services` 支持 `snp/*/snp_summary.json` 与 `load_registry()` 回退；`mst_to_newick`/`generate_snp_matrix`/`kraken2_report`/`run_gmlst_typing`/`assembly_long.smk` 补齐边界防崩。
  - **Agent / MCP / 任务引擎**：抽离共享 `PROTECTED_HOME_*` 与 `reject_protected_home_path`，`dbos_engine` 在 `_step_mine_run`/`_step_research_advstats` 注册前强制路径限域与敏感目录拦截；`_TaskTooling` 只读读取 `params_json` 并按 DAG 分级拦截外发、修正单门控结果格式；对齐 `enforce_external_policy`/`mcp._default_profile` 与调试双开关上限；`GaxisUpstream` 透传 `effective_home` 并校验 `inputs`；`dag_runner._build` 校验 tag、最小化白名单环境并启用 `--cap-drop=ALL`/`no-new-privileges`/`--pids-limit=256`；`_memory_arbiter` 过滤仅启用 `local`/`lan` 端点；`PiRpc`/`AcpHttpBackend` 修复错误后排空、工具事件顺序、递归权限路径提取与异常流收尾；MCP `dag_nodes`/`artifacts` 缺行 fail-closed 与宿主路径脱敏；`task_engine` 重启/审批补齐取消竞态 CAS。
  - **应用服务 / 存储层**：`PlanService` 将 `custom:*` 模块 `.module.yaml`/`.smk` 与默认流程 `_default.json` 纳入指纹；`baseline.recheck_candidate` 启用特征键白名单与嵌套 D4 递归扫描；`ownership`/`strain_index`/`wetlab_targets` 统一解析 `samples.tsv` 样本关联并检测冲突；`backfill_metadata` 将读操作移入 `BEGIN IMMEDIATE`；`_replace_genes_no_commit` 容忍缺失/占位基因字段同时保留非法百分比事务回滚契约；`users` 归一化 naive UTC、强制整型 `expires_days` 并在权限/改密变更时失效快照缓存；`strain_metadata` 解包 `extra`；`theme_css` 拒绝多参 `url()` 并校验 at-rule prelude；`genome_object_service` 校验 `S_ISREG` 与流式字节计数；`snv_index` 过滤自预警并保留非 `superseded` 状态。
  - **科研统计 / DAG / 文献**：`figure_checks` 增加 expat PI 拦截、拒绝外源命名空间并扩展外部 URL 属性校验；`render_env_dockerfile` 绑定 `setup.sh` SHA256；`ScriptParams.image` 校验基础镜像；`hotspot_mining` 过滤前快照完整背景并取消时间分布截断；`stats`/`outbreak` 改用精确药敏词集；`reference_import` 完善花括号/引号嵌套深度解析；`dagstore.ensure_run` 冲突更新 `state`；`advstats` 补齐 `ngrps`/`df_iptw`/NA 系数守卫；`numeric_audit` 改用显式等位基因掩码与有限数校验；`service`/`hotspot_report`/`claims` 强化会话/热点路径限域与元数据分级判定。
  - **Web / 前端**：`app.py` 报告路由增加 `_safe_results_path` 符号链接防逃逸；全量 Web API 限幅 64 位 SQLite 整型消除 500 溢出；`get_sample`/`SampleDetailView` 按 `data.read_all` 门控 `gvixb` 与运行加载；`web/research` 锚定相对输入路径并保留表单 POST 的 404/409 状态；`markdown` 逆序还原占位符；`chat_run` 同步异常释放会话锁；`confirm_plan` 空白确认人回退 `"web"`；`AppShell` 支持聊天关闭时启用 SSE；`DagView` 补齐 `useLatestRequest`、`waitForTask`/`LabResultEditor` 补齐卸载取消、`LoginDialog` 令牌输入框改为密码遮罩。
- 新增 469 项严格 Red→Fix→Green 回归测试（`test_wave1_bugfixes.py` 至 `test_wave10_*.py`），全量回归 4212 passed（4216 collected，4 env-skipped，0 failed），静态检查 `ruff`/`mypy`/`import-linter`（8/8）/`mkdocs`/`web-build` + 前端 Node 单测（16/16）全绿。

## [0.1.13] - 2026-12-18

本版本汇集 Web 控制台 INK 2.0 视觉/图标重设计与任务提交抽屉重设计、任务页 XLSX 测序数据登记表、
沙门菌/志贺菌物种码细分（冻结修订 v1.10.96–v1.10.100）、curate 提交前预览与特征库页、
gside 旧版 CLI 清理、Snakemake 多模式物种鉴定与可选 CheckM2/GTDB-Tk 验证、分类命名标准化、
全仓代码质量与 AG-UI 专项审计 P0–P2 修复，以及 P3 架构质量治理、AG-UI 能力升级、身份删除写路径收口
与 CheckM2 + gside 双门控 SKA2 增量 SNV 溯源预警、模式 A 跨实验室脱敏溯源交换包、
可定制声明式 Snakemake `analyze` 分析流程编排（v1.10.101–v1.10.111）。

### 可定制声明式 Snakemake `analyze` 分析流程与 Web 拖拽编排画布（冻结修订 v1.10.111）

- **契约化 `.smk` 模块库、本地自定义 `.smk` 扫描与 DAG 校验（`core/pipeline/definitions.py`）**：将全部内置 `.smk` 规则抽象为 17 个带输入/输出端口契约与参数模式的模块，内置 3 套只读预设（`full`、`fast-surveillance`、`qc-assembly-only`）；支持扫描本地受控目录 `$BACMAP_HOME/workflows/custom_rules/` 下的管理员自定义 `<name>.smk` + `<name>.module.yaml`（严格白名单与路径限域）；内置 Kahn 拓扑无环检查、端口类型兼容校验与 YAML 双向序列化（`bacmap.pipeline/1`）。
- **模板库存储与 Snakemake 动态编排（`store/pipelines.py`、`Snakefile`、`rules/report.smk`、`rules/snv.smk`、`collect_summary.py`、`tasks/params.py`、`dbos_engine.py`）**：`$BACMAP_HOME/config/pipelines/` 管理多套自定义 YAML 模板与默认 analyze 流程指针；任务执行期编译 `.bacmap_pipeline.json` 经 `BACMAP_PIPELINE_MANIFEST` 传入 Snakemake，动态裁剪未启用规则并安全 `include` 本地自定义 `.smk`（未自定义时默认 `full` 零行为变化）。
- **CLI & Web 管理后台可视化拖拽编排**：
  - CLI（`interfaces/cli/pipeline_cmd.py`）：新增 `bacmap pipeline list|modules|show|validate|apply|set-default|export|delete`，`bacmap task submit --type analyze` 新增 `--pipeline <模板名或YAML文件>`。
  - Web API（`interfaces/web/pipelines.py`）：新增 `/api/v1/pipelines/modules`、`/api/v1/pipelines`、`/api/v1/pipelines/{name}`、`/api/v1/pipelines/validate`、`PUT /api/v1/pipelines/{name}`、`POST /api/v1/pipelines/{name}/default` 与 `DELETE /api/v1/pipelines/{name}`（写操作 `SYSTEM_MANAGE` + CSRF）。
  - Vue 3 前端（`AdminPipelinesView.vue`、`TaskDrawer.vue`）：零新增依赖实现原生 SVG 贝塞尔连线交互画布（左侧 `.smk` 模块拖拽入画布、节点自由拖拽、从输出端口鼠标拉线到兼容输入端口并实时高亮提示、右侧节点参数/校验/YAML 双向同步、自动排版与设为默认 analyze 流程）；任务提交抽屉新增「分析流程模板」选择器。
- 新增 `tests/unit/test_custom_pipelines.py`（7 项测试，含真实 Snakemake dry-run 规则裁剪与自定义 `.smk` 调度、CLI/Web API 与前端构建契约），基线 3740 → 3747；同步双语 CLI/API 文档、冻结修订 `v1.10.111` 与证据镜像。

### 模式 A 跨实验室脱敏溯源交换包（cgMLST + SKA2 `.skf`，冻结修订 v1.10.110）

- **纯领域脱敏交换包与 cgMLST 距离引擎（`core/analysis/trace_bundle.py`）**：定义 `bacmap.trace_bundle/1` 规范（`.bacmap-trace.zip`，含 `manifest.json`、可选 `cgmlst_profile.json` 与通过双门控的 `sketch.skf`）；执行 D1/D2 标签白名单过滤（自动剥离患者/临床 D3/D4 隐私键与宿主路径）、Zip-Slip/符号链接/Zip-Bomb/未知成员拦截、SHA256 全模态完整性校验及 HierCC 规范成对 cgMLST 等位基因距离计算。
- **跨实验室导出、查询与临时只读比对（`workflow/trace_exchange.py`）**：`export_trace_bundle` 收集单株 cgMLST 谱与过门 `.skf` 原子写入 `$BACMAP_HOME/exports/trace/`（未通过 CheckM2+gside 门控的菌株绝不导出 `.skf`）；`list_exported_bundles` / `inspect_exported_bundle` / `read_exported_bundle_part` 在封闭目录内提供查询与分部件读取；`compare_trace_bundle` 在临时目录执行同 `scheme` cgMLST + 同物种/同 `profile_key` SKA2 双模态比对并合并输出 `close_match`/`related` 结论，完成后销毁临时目录，绝不写入本实验室任何主库。
- **CLI / Web / MCP 三端统一接口**：
  - CLI（`interfaces/cli/trace.py`）：新增 `bacmap trace export|list|show|compare`（支持 `--alleles`、`--tag`、`--no-skf`/`--no-cgmlst`、`--json`）。
  - Web（`interfaces/web/trace.py`）：新增 `POST /api/v1/trace/export/{sample_id}`、`GET /api/v1/trace/exports`、`GET /api/v1/trace/exports/{bundle_id}`、`GET /api/v1/trace/exports/{bundle_id}/download?part=bundle|manifest|cgmlst|skf` 及 `POST /api/v1/trace/compare`（支持 multipart 上传外部交换包或指定 `bundle_id`，`DATA_READ_ALL` + CSRF）。
  - MCP（`interfaces/mcp/server.py`）：新增 5 项 D2 只读/计算工具 `bacmap_trace_list_exports`、`bacmap_trace_inspect_export`、`bacmap_trace_compare_export`、`bacmap_trace_snv_alerts`、`bacmap_trace_snv_neighbors`（默认 cloud D1 隐藏，严格封闭在 `exports/trace/`，无写盘入口）。
- 新增 `tests/unit/test_trace_exchange.py`（8 项测试，含真实 `ska 0.5.1` + cgMLST 双实验室端到端、ST/cgMLST 候选株预筛 `prefilter=auto|cgmlst|st|none` 与 CLI/Web/MCP 全接口验证），基线 3732 → 3740；同步双语 CLI/API/MCP 文档、冻结修订 `v1.10.110` 与证据镜像。

### CheckM2 + gside 双门控 SKA2 增量 SNV 溯源预警（冻结修订 v1.10.109）

- **纯领域双门控与 SNP Address 算法（`core/analysis/snv_gate.py`）**：定义 `SnvGateConfig`（默认 `checkm2_min_completeness=90.0`、`checkm2_max_contamination=10.0`、`kmer_size=31`、`min_shared_fraction=0.8`、按物种默认预警阈值与 7 级 `[250, 100, 50, 25, 10, 5, 0]` 单链聚类 SNP Address）、`evaluate_gside_gate`、`evaluate_checkm2_gate`、`evaluate_snv_gate`、`parse_ska_distance_tsv` 与 `compute_snp_addresses`；`SummaryView` 新增可选 `checkm2` 与 `snv` 字段。
- **独立轻量 CheckM2 门控 + SKA2 建库规则（`workflow/rules/snv.smk`、`scripts/run_checkm2_qc.py`、`scripts/run_ska2_build.py`）**：
  - `checkm2_qc` 规则仅在独立 `taxonomy` 环境运行轻量 `checkm2 predict`（~8 GB 内存 + `CHECKM2DB`，不强迫 64 GB GTDB-Tk）；若开启 `taxonomy_validation=true`，自动复用 `{sample}/taxonomy/validation.json` 的 CheckM2 指标避免重复运行。
  - `snv_ska_build` 规则严格校验双门控：任一门（CheckM2 或 gside 物种鉴定）未通过时绝不调用 `ska build`、清理陈旧 `.skf` 并记录 `status="skipped_gate"`；仅双门通过的 `contigs.fasta` 生成不可变参数标签 `profile_key="ska2:<ver>:k<k>:fasta"` 的 `.skf` 草图；`checkm2`/`CHECKM2DB` 或 `ska` 尚未安装时优雅降级为 `status="skipped_tool"`（不改 `pixi.toml`，留待工具版本统一升级）。
  - `snv.smk` 纳入终报输入、排除于 prelim 初报之外，`collect_summary.py` 汇总 `steps.checkm2` 与 `steps.snv`；`config.yaml` 与 `config_validation.py` 增加 `snv.*` 校验。
- **增量 SNV 索引库、预警事件与只读 API（`store/snv_index.py`、`workflow/snv_surveillance.py`、`tasks/events.py`、`tasks/engine/dbos_engine.py`、`interfaces/web/api.py`）**：
  - 新增 `data/snv.sqlite`（v1 迁移：`snv_profiles`/`snv_distances`/`snv_alerts`，纳入 `db_inventory.py`），严格按 `(species_code, profile_key)` 隔离比较并增量计算 7 级 `snp_address`。
  - `_step_ingest_gom` 末尾接入容错入库钩子，对近缘样本写入 `snv_alerts` 并发射幂等 `EventType.SNV_ALERT`（`DataClass.D2`）。
  - 新增只读 API `GET /api/v1/snv/alerts` 与 `GET /api/v1/snv/neighbors/{sample_id}`（`Permission.DATA_READ_ALL`）。
- 新增 16 项单元测试（含真实 `ska 0.5.1` 7 株增量全链路端到端测试、低共享率误报抑制、DBOS 事件幂等与 Snakemake dry-run DAG 校验），基线 3716 → 3732；同步双语配置/API 文档、冻结修订 `v1.10.109` 与证据镜像。

### `bacmap update` 同步 `pixi.toml` 生信工具依赖

- 修复 `bacmap update` 无法把 `gmlst`/`gside`/`gspec`/`gseek`/`gmeta`/`gaxis` 同步到 `pixi.toml` 要求版本的 4 处问题：① `fetch_tags` 增加 `--force` 并对同步失败打印明确警告；② `find_pixi()` 补齐 `BACMAP_PIXI_BIN`/`PIXI_BIN`、`$PIXI_HOME/bin/pixi` 与 `~/.pixi/bin/pixi` 兜底探测，缺失时显式报错退出而非静默跳过；③ 新增 `env_tool_drift()` 扫描已安装 pixi 环境（`default` 及已装的 `taxonomy`/`recomb`/`dev`/`web`）的 `.dist-info` 元数据与 git `direct_url.json`，即使代码已在最新 tag、只要任一生信包版本/rev 偏离 `pixi.toml` 也会自动触发同步；④ `_update_deps()` 对全部已安装环境执行 `pixi install --manifest-path pixi.toml --locked`（避免改脏 `pixi.lock`），同步后打印工具版本汇总，并新增 `--sync-deps` 强制同步开关。同步双语 CLI/安装文档，新增 5 项单测（基线 3711 → 3716）。

### P3 架构质量治理、AG-UI 能力升级与身份删除写路径收口（冻结修订 v1.10.107）

- **AG-UI 第三阶段能力升级**：
  - **双向丰富页面上下文**：`PageContext` 与 `RunBody` 支持结构化 `filters`/`selected_ids`/`summary`/`data_class` 及标准 AG-UI `context`/`state`/`tools`；云端 D1 端点按密级细粒度脱敏（保留 D0/D1 路由与聚合计数，剥离 D2+ 实体与自由搜索词）并在 `STATE_SNAPSHOT` 上报 `context_redacted`；前端新增 `usePageContext.ts` 接入 Samples/Tasks/Baselines/DAG/Dashboard 5 大视图。
  - **白名单只读/预填 UI 工具（`bacmap.ui_action`）**：新增 `bacmap_ui_navigate`、`bacmap_ui_open_entity`、`bacmap_ui_prefill_task_drawer`（严守 ADR-21，绝不暴露写库或确认操作），前后端强校验内部路由安全，新增 `ChatUiActionCard.vue` 联动 Vue Router 与全局 `TaskDrawer`。
  - **实时 `STATE_DELTA` / `STEP_*` / HITL 中断续跑 / 自动解读通知**：内置后端发射 `STEP_STARTED`/`STEP_FINISHED`、RFC 6902 `STATE_DELTA` 与 `RunFinishedEvent(outcome="interrupt")`；前端零依赖实现 `applyJsonPatch`（含原型链污染防护），`ChatPlanCard.vue` 新增「确认并继续对话」（用真实登录操作者调用 `PlanService` 确认后自动续跑）；新增 `EventType.CHAT_MESSAGE`（服务端严格按 `owner_user_id` 隔离下发），后台 `auto_interpret` 完成后实时刷新打开会话或点亮未读角标。
  - **生成式领域数据卡（`bacmap.data_card`）**：新增 `bacmap_present_table`、`bacmap_present_entities` 与只读 `bacmap_preview_curate_candidate`；前端新增 `ChatDataCard.vue` 支持排序/筛选/防公式注入 CSV 导出表格、可点击实体芯片与内联 `CurateCandidatePanel` 预览。
- **P3 架构与质量治理**：补全全仓最后 21 个未标注函数并全局开启 `mypy disallow_untyped_defs = true`（255 文件 0 错）；`import-linter` 契约由 6 条扩至 8 条（纳入 `bacmap.agent.chat` 与 `core`/`store`/`tools` 域内分层）；新增 `store/_sqlite.py`（13 个 store 接入）与 `core/summary_schema.py`（`SummaryView`）；从 `web/api.py` 拆出 `web/api_research.py`；新增公共 `PlanService.resolve_plan_id()` 消除 CLI 访问 `_conn()`；清理 `auth.py`/`web/research.py` 冗余代码、`ChatView.vue` 接线重命名会话、删除孤立 `SpeciesView.vue`、`SamplesView`/`PlansView` 复用 `useTableSort`；同步 `AGENTS.md` 与 `frozen-design*.md` 正文过时表述。
- **ADR-07 身份删除写路径收口**：`tasks/records.py` 新增 `IsolateDelete`（`isolate_delete`）与 `SpecimenDelete`（`specimen_delete`）两种 `RecordKind`，`POST /api/v1/isolates/{id}/delete` 与 `POST /api/v1/specimens/{id}/delete` 统一经 `TaskType.RECORD` 提交与审计落库（保持原有 HTTP 响应与 404/409 状态码并附加 `task_id`）。
- 测试 +31 后端 pytest（`test_agui_upgrades_backend.py` 13、`test_p3_structural_contracts.py` 11、`test_p3_interfaces_plans.py` 6、`test_p3_interfaces_plans` 含 `TestIdentityDeleteRecordTasks` 等）+ 5 前端 Node 单测（总计 16 项），基线 3680 → 3711；无数据库迁移、无破坏性接口变化；`ruff`/`mypy`/`lint-imports`(8/8)/`mkdocs build` 与前端构建全绿。

### 全 tier 统一 NCBI 分类命名基准（冻结修订 v1.10.108）

- gside 新增内置 GTDB→NCBI 物种转换：`analysis/taxonomy_names.py` 与随包
  `src/gside/data/taxonomy/gtdb_ncbi_{r226,r232}_species.tsv`（基于官方 GTDB
  R226/R232 NCBI 多数交叉表的紧凑差异表）；sourmash 与 GTDB-Tk 默认将 GTDB 物种名
  转换为 NCBI 名称（`species_raw`/`classification` 保留原始 GTDB 溯源），并叠加
  `Mycoplasmoides_pneumoniae`、`Parahaemophilus_parainfluenzae`、
  `Borreliella_burgdorferi` 等当前 NCBI 重命名；mash 历史 ID 同步规范化。
- cpin `Borrelia_burgdorferi` 更新为当前 NCBI 名 `Borreliella_burgdorferi`；
  marker/ANI/mash 标签再次核对，无其他命名冲突。
- bacmap `gside_species.py` 对 gtdbtk/all 优先采用 `ncbi_species`，否则回退 gside
  已统一的 `verdict.species`；gtdbtk/all 的 `--gtdbtk-ncbi-metadata` 仍必填以获取完整
  NCBI 谱系。双语文档与配置/规则注释同步；冻结修订 v1.10.108 与证据镜像更新。

### 分类命名标准化（冻结修订 v1.10.106）

- gside marker `default` 的 48 条规则标签按当前 NCBI 分类名审计：更新
  `Mycoplasma_pneumoniae` → `Mycoplasmoides_pneumoniae`（taxid 2104）、
  `Haemophilus_parainfluenzae` → `Parahaemophilus_parainfluenzae`（taxid 729）；
  `cpin` 因含识别网/上报标签保持不动。gside `metadata.yaml` 推荐项、FASTA note 与双语文档同步。
- ANI 面板 78 个规范标签确认全部匹配当前 NCBI 科学名；mash 确认来自 RefSeq/NCBI 快照。
- bacmap `pathogens.yaml` MPN 增加 `Mycoplasmoides_pneumoniae` 为当前标签（保留旧标签迁移别名），
  `species_codes.GSIDE_MARKER_LABELS` 与测试同步。
- `gside_species.py` 顶层 `species` 改为始终遵循 gside `verdict.species`（各层原生命名，
  sourmash/GTDB-Tk 为 GTDB 命名层）；GTDB-Tk 的 GTDB 物种名不再被 NCBI 翻译覆盖，
  `ncbi_species` 仅作辅助字段保留，`gtdbtk`/`all` 的 `--gtdbtk-ncbi-metadata` 必填校验不变。
  双语文档、配置注释、冻结修订与证据镜像同步；测试基线 3678 → 3680（+2）；无数据库迁移。

### 全仓代码质量与 AG-UI 专项审计 P0–P2 修复（冻结修订 v1.10.105）

- **AG-UI 后端与协议对齐**：`DELETE /api/v1/chat/sessions/{id}` 先校验属主再查活跃与回收外部子进程（消除跨用户杀进程与 409 存在性探测）；新增 `ChatActor.internal_role` 隔离 Web `Role.ANALYST` 与内部 ADR-10 `analyst.role.yaml`；补齐 `_PlanTooling`/`_TaskTooling`/工具返回发送前分级、CSV/TSV 附件抽样分级及跨后端外部历史过滤；事件循环内同步 SQLite/DBOS 调用下沉 `asyncio.to_thread`，`ChatOrchestrator` 按应用缓存使 `_builtin_availability()` 生效；ACP/Pi `StreamReader` 上限升至 16 MiB、消除 Pi 双终态、修复 ACP 过早结束工具与 HTTP+SSE 多行帧/就绪竞态、补齐有界队列/`stdin.drain`/进程池 TTL 回收/删除会话清工作目录与 15 s SSE `: keepalive` 心跳；`agui.py` 补齐 `Step*`/`Activity*`/`MessagesSnapshot` 与错误脱敏，`RunBody` 支持 `threadId`/`runId` camelCase 别名；`auto_interpret` 解析真实 `task_type` 并复用 RBAC。
- **AG-UI 前端与控制台加固**：修复 INK 2.0 用户气泡对比度（`var(--on-accent)`）；`useChat` 引入单调 `runSeq` 消除流式结束同步覆盖竞态；区分 `TOOL_CALL_END`（运行中）与 `TOOL_CALL_RESULT`（完成）、处理 `THINKING_START/END` 自动折叠与 `TEXT_MESSAGE_START` 分段；`agui.ts` 分离解析与回调异常、忽略 keepalive、检测未收终态断流并释放 reader lock；合并 `AppShell`/`useTaskEvents` 双 `EventSource` 为单例并收口登出清理；新增 `lib/storage.ts` 统一保护 `localStorage`；修复 `ChatDrawer` 捕获阶段 `Escape` 劫持、`ChatFigureCard` `sessionId`/`broken`、`ChatPlanCard` 不可变更新与待确认刷新；加固 `markdown.ts`（语言白名单、表格滚动容器、路由拦截、缓存）并清理多视图计时器；重建 `static/console` 产物并新增 11 个 Node 原生前端单测（零新增 npm 依赖）。
- **Core / Store / Tools / Workflow 修复**：修复 `bio_variant(consensus)` `capture_output` 崩溃与 `bio_blast`/`bio_variant(query)` 8 KB 截断；修复 FASTA 登记 `"UNK"` 跳过 Tier-2 升级、沙门氏菌血清型污染 `steps.dec.shigella_serotype`、ADR-04 `BioSamtoolsInput`/`BioSeqOpsInput` 模型字段漂移、`generate_report.py` HTML 未转义及 v1.10.72 毒力/耐药/质粒面板 schema 漂移；移除 `core/` 对 `tools/`/`store/` 的逆向导入；统一 SQLite `timeout=30`/`busy_timeout=30000`、`StrainGenotypeIndex` 读前比对避免无条件写锁、`baseline.publish`/`runs.finalize_run`/`samples.tsv`/`results_layout`/`runner.deploy` 原子写与 `closing()` 泄漏修复；补齐子进程超时/进程组清理、损坏 `summary.json` 容错、`_find_orfs`/`_seq_kmer_count` 修正、SQL `IN (...)` 分批与 TOML 解析告警。
- **Tasks / Research / Application / Interfaces / Agent 修复**：`sample_sheets.py` 对 `Role.USER` 强制路径目录/后缀与跨用户文件占用校验；MCP 科研工具补路径隔离、DAG 查询补 `_owns_task`、`_default_profile()` 复核 `debug_allow_cloud_d4()`；`/api/v1/specimens/assign` 收口经 `TaskType.RECORD`；修复 DAG Checkpoint `PAUSED` 落终态与事件通知、`analyze`/`mine` DBOS `@DBOS.step()` 确定性、`PlanService.confirm()` 并发防重提与 CAS 守卫、`dag_engine` 并行波次失败竞态；统一 `gateway`/`planner` 文本分级并在 `LlmGateway.structured()` 增加发送前复核；`draft_file` 补路径隔离与 SHA-256 校验、内联 SVG 补 `sandbox` CSP、`TASK_STATE` 携带 `task_type`、停机回收后台线程与 `TaskNotifier._last` 上限。
- 测试 +75 后端 pytest（`test_agui_p0_p2_fixes.py` 25、`test_core_store_tools_workflow_p0_p2.py` 32、`test_tasks_research_interfaces_p1_p2.py` 18）+ 11 前端 Node 单测（`frontend/tests/{agui,markdown}.test.ts`），基线 3603 → 3678；无数据库迁移、无破坏性接口变化；`ruff`/`mypy`/`lint-imports`/`vue-tsc` 与前端构建全绿。

### Snakemake 物种鉴定多模式 + 可选 CheckM2/GTDB-Tk 验证（冻结修订 v1.10.104）

- `AnalyzeParams`/计划/CLI/Web API 新增 `species_mode`（`marker/ani/mash/sourmash/gtdbtk/all`）、
  `species_escalation`、`species_mode_max`、`taxonomy_validation`（省略时继承部署 `config.yaml`）；
  CLI `task submit` 增加 `--species-mode`、`--species-escalation/--no-species-escalation`、
  `--species-mode-max`、`--taxonomy-validation/--no-taxonomy-validation`，`run_analysis.py` 同步；
  Web `POST /api/v1/tasks` 仅对 `analyze` 接受这些字段（其他任务 400），提交抽屉新增「鉴定与验证」
  两列原生下拉（首项「部署默认」，未改动不发送），静态控制台重建。
- `species_identify` 经 `gside_species.py` 原样转发规范模式、`--threads`（`species_threads`，
  受顶层 `threads` 与引擎主机预算裁剪）及每档 3600 s 超时；模式或升级阶梯可达 `gtdbtk`/`all`
  时仍强制 `--gtdbtk-ncbi-metadata`（`species.smk` 与适配器双重校验，缺文件快速失败）。
- 新增 `rules/taxonomy.smk` 与 `scripts/run_taxonomy_validation.py`（澄清 v1.4.10：不重写算法，
  仅薄适配）：显式请求时在独立 `taxonomy` 环境调用 `gside validate`（CheckM2 完整度/污染 +
  GTDB-Tk 分类），写 `{sample}/taxonomy/validation.json` 并嵌入最终
  `summary.steps.taxonomy_validation`（prelim 不等待）；非零退出/缺库/缺工具让规则失败并删除
  半成品输出；helper 同步 `CHECKM2_DB`/`CHECKM2DB`、`GTDBTK_DATA_PATH`/`GTDBDB` 别名并优先使用
  taxonomy 环境 `gside`；`taxonomy_env.py` 探测独立环境（`BACMAP_TAXONOMY_BIN` 可覆盖）。
- config/校验新增 `species_threads`、`taxonomy_threads`、`taxonomy_validation`、
  `resources.checkm2_mb`（8192）、`resources.gtdbtk_mb`（65536）；`taxonomy_validate` 线程取
  `taxonomy_threads`，顺序执行的内存声明取 `max(checkm2_mb, gtdbtk_mb)`（主机预算裁剪后）。
  预检对验证/gtdbtk 模式检查 CheckM2/GTDB-Tk 数据库、NCBI metadata 文件与 taxonomy 环境工具，
  逐项报告缺失；`preflight_databases.py`/引擎预检传递任务级选项。
- 资源方案仍在任务启动时按实时 CPU 负载与可用内存计算；运行中动态调整线程/内存不受支持
  （Snakemake 资源声明是调度估计而非 cgroup 硬限制，`gside validate` 无运行中调参接口），文档
  明确需重新提交任务或启动前改部署配置。
- 测试 +27（`test_taxonomy_workflow.py` 参数/配置、阶梯判定、gside 模式/线程/超时、环境别名/
  排序、验证 helper 成功与失败清理、预检缺库/缺 metadata/工具、DAG 默认不出现与显式进入、
  CLI/Web payload/引擎转发与抽屉契约；`test_scripts_and_pipeline_fixes.py` `run_analysis.py`
  选项转发；`test_web_api.py` POST 选项透传/非法模式/非 analyze 拒绝；`test_collect_summary.py`
  验证结果嵌入），基线 3576 → 3603；双语文档、DESIGN.md、frontend/README.md 与冻结修订/证据
  镜像同步；无数据库迁移、无破坏性接口变化；lint/typecheck/contracts/docs-build 与前端构建全绿。

### pixi `taxonomy` 环境（CheckM2 + GTDB-Tk）

- `pixi.toml` 新增独立 `taxonomy` 环境（`no-default-feature = true`）：`python 3.12.*`、
  `checkm2 1.1.*`、`gtdbtk 2.9.*`，并安装 `gside ==0.2.6` / `gseek ==0.10.8`，使
  `pixi run -e taxonomy gside validate <contigs.fasta> -o <dir> --threads N` 可直接运行。
  不并入 default，避免 CheckM2 的 TensorFlow 依赖栈与 default 的 SPAdes/setuptools
  （distutils 兼容层）求解冲突；`pixi.lock` 新增该环境锁定，现有 default/dev/web/recomb
  包引用保持不变。
- 安装/配置文档同步 `pixi install -e taxonomy`、`GSIDE_PIXI_BIN`、`CHECKM2_DB`/`CHECKM2DB`
  与 `GTDBTK_DATA_PATH`/`GTDBDB` 说明；`docs/install.sh --all-envs` 帮助文本更新。新增
  `tests/unit/test_pixi_environments.py` 3 项契约（独立环境、锁文件包隔离、文档命令）；
  无数据库/API 变更，测试基线 3571 → 3574。
- `docs/install.sh`（1.4.0）交互流程新增是否安装 CheckM2 + GTDB-Tk 的询问（默认否；
  非交互默认跳过）；选择后在 `taxonomy` 独立环境执行 `pixi install ... -e taxonomy`，
  完成后打印 CheckM2 数据库下载、GTDB-Tk 参考数据官方获取地址、`CHECKM2_DB`/`CHECKM2DB`/
  `GTDBTK_DATA_PATH` 导出和 `gside validate` 命令提示。新增 `--with-taxonomy` /
  `--no-taxonomy`（`--all-envs` 自动包含该环境），并同步安装文档/README。新增 2 项安装器
  测试（非交互 dry-run 提示与 PTY 交互选择 y），测试基线 3574 → 3576。

### gside 旧版 CLI 移除与 bacmap 调用同步

- gside 移除旧命令/别名：`gside species`（改用 `gside scan`）、隐藏的 `gside db status`
  （改用 `gside db list`）、`db setup -t/--tier`（改用 `-d/--db`），以及旧模式与层前缀
  `panel`/`mash_refseq`。
- bacmap 调用方同步到最新 CLI：样本登记改调 `gside scan --mode ...`；`gside_species.py`
  直接使用规范模式 `marker/ani/mash/sourmash/gtdbtk/all`（配置/命令行校验拒绝旧别名）；
  `gtdbtk`/`all` 档强制要求 `--gtdbtk-ncbi-metadata`（`species.smk` 解析期与脚本均校验，
  缺 metadata 快速失败，不再静默回退 GTDB 标签）；Web 数据库安装改为
  `gside db setup -d <layer> -f json`；配置示例、注释、当前文档同步。
  无数据库/API 迁移；测试基线 3556 → 3571（+15：规范模式/旧别名拒绝、调用同步与 metadata 必填）。

### 特征库页与 `bacmap baseline`（冻结修订 v1.10.102）

- 新增 **特征库**页 `/console/baselines`（「证据链」分组，管理员/分析员/研究员）：KPI（当前版本、
  已发布版本数、当前纳入菌株、待签批候选）、构建中/待签批的 curate 任务（带「去签批」链接）、发布
  历史表（版本、发布时间、发布人、纳入/排除、范围、父版本、来源任务）与版本详情（`?version=N`：复用
  `CurateCandidatePanel` 的候选清单 + 病原×年份×地区×来源聚合快照）。此前发布记录除了测试之外
  在 Web/CLI 都无处可见。
- 新增只读端点 `GET /api/v1/baselines`（新→旧摘要 + `latest`）与 `GET /api/v1/baselines/{version}`
  （摘要 + 同一 `candidate_view` + 聚合统计），门控 `DATA_READ_ALL`；两者与 CLI 输出都**不包含审批
  `signature`**（签名是凭证）。`candidate_view` 迁入 `interfaces/views.py`（Web/CLI 共享的只读视图）；
  `store/baseline.py` 新增 `release_summary()` / `get_release_view()` 并让 `list_releases()` 返回
  scope/stats/父版本/来源任务。
- 新增 CLI `bacmap baseline list|ls [--json]` 与 `bacmap baseline show <version> [--json]`（只读，
  不启动引擎）。
- 提交抽屉提升为全局组件：`AppShell.vue` 经 `composables/useTaskDrawer.ts` 挂载一次，任务页行为不变
  （创建后跳详情），特征库页「构建新版本」在**当前页**打开并预填 curate（`?new=<pathogen>` 可深链接）；
  `TaskDrawer` 新增 `initial` / `initialSeq` props，`SpeciesCombobox` 暴露 `focus()`。
- 同步 `DESIGN.md` §6.10、`frontend/README.md`、双语 README / interfaces / api / cli 文档与冻结修订
  v1.10.102 及证据镜像；静态控制台重建。无数据库迁移；测试 +10（列表/详情/404/空库、角色门、CLI
  JSON 与表格输出、无子命令打印帮助、特征库页/全局抽屉源码契约），基线 3546 → 3556。

### curate 提交前预览与面板内补元数据（冻结修订 v1.10.101）

- 新增只读预览端点 `POST /api/v1/curate/preview`：直接运行 `baseline.build_candidate` + 特征库
  发布门（不建任务、不写候选库），角色门与提交 `curate` 一致（`task.submit` + CSRF，Role.USER
  403），`scope` 经 `CurateParams` 校验；为 `metadata_ok` 的排除项附带 `missing`（缺哪些必填字段）。
  新增 `GET /api/v1/tasks/{id}/baseline-candidate` 返回已持久化候选；两处共用
  `interfaces/web/curate.py::candidate_view`，测试断言同一 scope 下两端点视图逐字段一致。
- 提交抽屉的 `curate` 改为「范围 → 预览 → 提交」：新增手绘 ARIA 1.2 可搜索下拉
  `SpeciesCombobox.vue`（选项来自 `/api/v1/species`，剔除 `Unknown`，附样本/实体数；无组件库依赖）
  写 `scope.pathogen`，高级 JSON 折叠保留并与下拉双向同步；新增 `CurateCandidatePanel.vue`
  （漏斗 KPI / 发布门徽章 / 纳入·排除·代表运行三页签 / 原因筛选），交互模式下可在排除行内补录
  缺失的分离日期 / 省份（或城市）/ 样本来源（走既有 `/wetlab/isolates/{id}/metadata` 的 record
  任务，`replace=false` 合并），保存成功自动重新预览；代表运行有多个候选时行内切换（写回
  `representative_dataset`）。`empty_candidate` 时「提交 curate」禁用；预览步骤抽屉加宽到
  `min(760px, 100vw)`。任务详情页在左侧主栏（审批签名卡片之前）显示同一份冻结候选。
- 修复提交抽屉对 `curate` 也附带 `panel_databases` 的问题（`CurateParams` 是 `extra=forbid`，服务端拒绝
  “invalid curate params: panel_databases”）；筛查数据库选择现在只随 `analyze` 任务提交。
- `CurateScope` 补齐 `representative_dataset: dict[str, str]`（非空键值校验）：该字段早已由
  `build_candidate` 实现并写入文档，但类型化模型缺失，此前经 CLI（`submission.validate_task_params`）
  与计划路径提交会被 `extra_forbidden` 拒绝。
- `scope.pathogen` 匹配改为大小写与下划线/空格不敏感的子串（下拉写空格形，结果里是 gside 下划线
  标签），并接受只写到属的旧 verdict（`Salmonella` 被 `Salmonella enterica` 命中；不同种仍互不匹配）。
- `_map_workflow_outcome` 兼容单数 `gate`：curate 待审批任务的 `message` 不再落成 `{}`，
  `bacmap task show` 与 Web 详情页都能看到发布门结论。
- `baseline.metadata_db_path()` 抽出候选构建的元数据库路径解析；预览只在库已存在时读取提示，
  不为只读请求建库。
- 同步 `DESIGN.md` §6.10、`frontend/README.md`、双语 README / interfaces / tasks / api 文档与冻结修订
  v1.10.101 及证据镜像；静态控制台重建。无数据库迁移；测试 +19（预览与持久化视图一致、范围过滤、
  提示、非法 scope、404、CSRF、角色门、`CurateScope.representative_dataset`、门回退、`pathogen_matches`、
  抽屉/面板/下拉源码契约），基线 3527 → 3546。

### 任务提交抽屉仅显示已安装筛查数据库（冻结修订 v1.10.100）

- 任务提交抽屉中的「筛查数据库」通过 `/api/v1/selection/panels` 的
  `panel_options[].installed` 过滤，只显示本机已安装的 gspec 面板库；未安装库不再显示，
  也不再出现 `!` 未安装标记。管理员默认面板同样过滤为已安装项，避免隐藏的未安装库被默认
  带入任务；无已安装库时仅显示简短状态“暂无已安装数据库”，说明放在 hover title。
- 同步 `DESIGN.md`、`frontend/README.md`、双语 interfaces/tasks 文档与契约断言；静态控制台
  重建。无迁移、无接口变更，测试基线保持 3527。


### 任务提交抽屉占满窗口高度（冻结修订 v1.10.99，澄清 v1.10.98）

- 任务提交弹出页保留 AI 助手右侧栏的直角/无圆角、按钮组/chips 与 hover 提示设计，但提交
  任务不需要顶栏保持可见：去掉桌面端顶栏下偏移，统一 `top: 0; height: 100dvh` 占满整个
  窗口高度并覆盖顶栏（移动端同为全高）。同步 `DESIGN.md`、`frontend/README.md`、双语界面
  文档与契约断言；无迁移、无接口变更，测试基线保持 3527。


### 物种码细分（沙门/志贺）与任务提交抽屉重设计（冻结修订 v1.10.98）

- **物种码修正**：移除 Salmonella/Shigella 属级覆盖；纯属名保留属级码 `SAL`/`SHI`，种级按
  “属名首字母 + 种名前 2 字母”：`SEN`=肠道沙门菌（*Salmonella enterica*）、`SBO`=邦戈尔
  沙门菌（*S. bongori*）、`SDY`/`SFL`/`SBY`/`SSO`=痢疾/福氏/鲍氏/宋内志贺菌。`Shigella
  boydii` 按规则本应得 `SBO`，因 `SBO` 已按用户指定分配给邦戈尔沙门菌，故显式消歧为
  `SBY`；旧 `Shigella_EIEC` 标签继续映射 `SHI`。`pathogens.yaml` 新增 SEN/SBO/SDY/SFL/SBY/SSO
  六个条目（44 个码）：SEN 复用 `senterica_1`/`senterica_2`/`sen_sero`/`snp_group: salmonella`；
  SBO 仅登记 AMRFinder `Salmonella`（不套用肠道沙门菌分型/cgMLST）；4 个志贺菌种复用
  `ecoli_1`/`ecoli_2`/`shi_sero`/`snp_group: ecoli`；`species_canon` 保持 Salmonella/Shigella
  规范展示名并把别名解析到新码；cgMLST 阈值配置（含 fixtures）补 SEN/SDY/SFL/SBY/SSO；
  XLSX 模板/校验提示与全部双语文档、CLI/示例更新为 `--species SEN` 等（v1.10.97 中“SEN
  不可识别”的说明由本修订更正）。
- **任务提交抽屉重设计**：右侧任务提交面板改为参照 AI 助手的直角右侧栏——全主题
  `border-radius: 0`，桌面在顶栏下对齐、移动端全高，44px 紧凑顶栏；任务类型、测序数据来源
  （已登记 ID / XLSX 登记表）使用按钮组/标签页，筛查数据库改为可切换按钮 chips（含“默认”
  重置），模板下载/上传/替换/移除为按钮；删除大段内联提示文字，全部说明移入元素的 hover
  `title`（信息图标、标签、输入框、按钮、chips），内联只保留错误与加载/文件状态。静态控制台
  已重建，`DESIGN.md`、`frontend/README.md` 与双语界面前端文档同步。
- 迁移成本：无数据库迁移、无破坏性 API 变更；旧 `SAL`/`SHI` 仍作属级码兼容。新增 3 条测试
  （物种码 2 条 + 抽屉直角/hover 契约 1 条），基线 3524 → 3527；lint/typecheck/contracts/
  docs-build 与前端构建全绿。


### 任务页 XLSX 测序数据登记表与物种码说明（冻结修订 v1.10.97）

- 「任务」页新增「XLSX 模板」下载与「提交任务」抽屉内的模板下载/选择工作簿上传：服务端用
  openpyxl 生成含标准 `samples` 工作表（`sample` / `species` / `R1` / `R2` / `longread` /
  `assembly` / `isolate` / `platform` / `specimen`）与「填写说明」的模板；上传时校验并规范化
  各行（sample ID 唯一且 ≤128 字符、R1/R2 成对、至少一种输入模态、路径存在、中英文表头别名、
  文件 ≤5 MB / ≤1000 行）。物种推荐三字母码（`SAL`/`ECO`/`SHI`/`VPA` 等）；当前 gside 的
  `Salmonella_enterica`（以及 `Salmonella enterica`/`Salmonella`）归一为 `SAL`，**不识别
  `SEN`**，留空登记为 `UNK`。
- 新接口：`GET /api/v1/sample-sheet/template.xlsx`（`task.submit`）与
  `POST /api/v1/sample-sheet/import`（multipart `file` + 可选 `panel_databases`；`task.submit`
  + CSRF；普通 `user` 只能引用归属自己的既有 library/isolate/specimen）。上传把原始工作簿与
  解析结果保存到 `uploads/sample_sheets/<id>/`，并创建携带 `sample_sheet_id` 的 `analyze` 任务；
  **上传本身不写 `samples.tsv`**——登记在 `analyze_workflow` 首步 `_step_register_inputs`
  中按与目录登记相同的幂等/冲突规则合并（同内容复用、允许补空模态、修改已有文件报错），遵守
  ADR-07（写操作只经任务层）。
- `AnalyzeParams` 增加第四种互斥输入 `sample_sheet_id`（32 位十六进制，仅服务端上传接口
  生成）；`analyze_workflow` 首步识别并登记。前端 `TaskDrawer.vue` / `TasksView.vue` /
  `api.ts` 增加模板下载、工作簿选择/移除与上传反馈；静态控制台已重建。
- 文档与 CLI 示例统一改为填三字母码 `--species SAL`，明确 `SAL` 是统一沙门菌物种码、当前
  gside 的 `Salmonella_enterica` 会归一为 `SAL`、`SEN` 不可识别；同步双语 interfaces/tasks/
  data/api/cli/configuration/data-model/README/frontend README、冻结修订 v1.10.97 与证据
  §10.97；新增 6 条回归测试，基线 3518 → 3524。


### Web 控制台视觉重设计：INK 2.0 生物发光观测台（冻结修订 v1.10.96）

- 默认暗色主题 **INK** 升级为「生物发光观测台」：深海墨绿画布、荧光黄绿交互光（`#c6f36a`）、
  水青/琥珀/珊瑚数据色、编辑体衬线与等宽仪器读数；`tokens.css` 更新基础色板、完整分类图表
  色板、六态状态色、字体栈与圆角/阴影；新增限定在 `:root[data-theme="dark"]` 的
  `styles/themes/ink.css`，提供网格氛围、玻璃侧栏/顶栏、发光品牌标记、激活导航光条与弹层氛围。
- **仪表盘观测台英雄区**：纯内联 SVG 轨道环、信号脉冲与居中任务表盘（总任务），下方实时遥测
  菌株 / 基因组对象 / 待审批数量；移动端隐藏视觉仅保留宣言卡与操作按钮。物种型别面板按指标
  着色并改用渐变数据条。
- **界面外壳与登录**：侧栏新增 `GENOMIC OBSERVATORY` 副标与 **LOCAL NODE** 状态卡（指示灯、
  模式与版本），顶栏新增 `LOCAL` 信标；页面标题增加等宽眉题；登录页改为分屏编辑式展示
  （品牌宣言、原则列表、轨道图案）与聚焦访问卡，窄屏折叠为顶部横幅。
- **图标体系与显示优化**：全站页面标题新增 56px 图标磁贴（移动端 42px）；109 处卡片/分区标题补齐
  语境图标；状态徽章、计划徽章与门禁结论改用时钟 / 刷新 / 警示 / 对勾 / 叉号等状态图标（运行中
  刷新图标缓慢旋转）；任务表、首页最近任务、任务详情与待办中心新增 `.task-type-chip` 类型图标
  磁贴；侧栏导航分组与顶栏首页图标面包屑图标化；数据库管理页签/统计条、
  研究工作台与待办中心 KPI 卡片增加彩色图标磁贴；全部操作按钮、分页、表单动作与弹窗补齐图标，
  优化密集表格与审核界面的可扫描性。
- 任务提交抽屉将“样本列表”明确为「测序数据 ID（`samples.tsv` 的 `sample` 列）」，提示不能填写
  `isolate` 列或文件路径，并同步双语界面文档。
- **计划优先边界**：顶栏不提供全局「+ 新建任务」快捷入口；分析申请仍通过 AI 助手（外部 Harness
  经 MCP 或可选内置对话）起草计划、人在「计划」页确认后再生成任务；「任务」页既有的直接提交
  抽屉仅保留为 analyze/curate 的手动入口，不替代计划流程。
- **共享组件精修**：按钮、卡片、KPI、表格、筛选 chips、输入框、徽章、空态、抽屉、弹窗、Toast、
  设置主题选择器与命令面板统一新圆角/间距/悬停与焦点环；页面切换与轨道动效在
  `prefers-reduced-motion` 下静止。PAPER/MIST 继承新语义 token 与构图；CONCRETE 保留方形
  粗野主义与原有海报首页并隐藏新英雄区。
- 内置主题 ID `dark/light/gray/mist` 与第三方主题 CSS 契约不变；无数据库迁移、无 API 变更。
  重写 `DESIGN.md` 并同步双语界面/主题/README/前端文档，更新 favicon；新增 2 条主题契约测试
  （并把 `ink.css` 纳入零外联检查），测试基线 3516 → 3518。


### 后台数据库管理更新按钮（冻结修订 v1.10.95）

- `/console/admin/databases` 的 gspec、gside、gmlst 页签在安装/下载之外增加「更新」按钮：
  已安装 gspec 库执行 `gspec db fetch -d <name> --force`；已就绪 gside 默认层重新执行
  `gside db setup --tier <layer> -f json`；已下载 gmlst MLST/cgMLST/wgMLST 方案执行
  `gmlst scheme update -s <scheme> --format json`。
- 新增 `POST /api/v1/selection/databases/{name}/update`、
  `/selection/gside/{layer}/update`、`/selection/gmlst/{scheme}/update`（admin + CSRF +
  单任务并发；未安装目标 409）；后台任务携带 `action=install|update`，前端显示安装/更新进度与
  失败重试文案并刷新状态；旧接口保持兼容。
- 文档、冻结修订 `v1.10.95`、证据 §10.95 同步；测试基线 3514 → 3516（+2）。

### ADR-04 工具契约类型化落地（冻结修订 v1.10.94）

- 删除手写 `tools/schemas.py`，新增 `tools/models.py`：26 个注册工具全部声明严格 pydantic 输入模型
  （`extra="forbid"`，保留/补齐枚举、数组、范围、默认值与说明），JSON Schema 由模型生成，MCP 与
  内置 chat 统一使用模型校验参数，未知字段和非法枚举值在 SDK/工具边界被拒绝。
- 每个 `ToolSpec` 声明 `input_model` 与返回统一 `ToolResult(ok,data,error,evidence)` 的
  `typed_handler`；`tools/typed.py` 适配既有实现并提取 GOM/文件证据引用，MCP/chat 不再直接调用
  legacy handler；保留 legacy wire payload 兼容层与模块级 JSON 字符串辅助函数。
- 注册表导入期自检强制输入模型、描述与元数据完整性；工具版本升至 0.2.0；补充 typed 契约、
  非法输入与 ToolResult 回归测试。迁移成本：无数据库迁移，只影响 MCP/chat 参数严格校验。
- 文档、冻结修订 `v1.10.94`、证据 §10.94（本地日志与 `docs/concepts/frozen-evidence*.md` 镜像）
  同步；测试基线 3512 → 3514（+2）。

### 二次第一性原理审计修复（冻结修订 v1.10.93）

- **安全/数据边界**：`bio_diagnose` 改级 D2 并限制 `log_path` 在受控 Snakemake 日志目录、
  输出脱敏路径；LLM 网关发送时按分类结果再次执行数据分级/端点策略并通过 Harness 子进程
  环境/工作目录隔离；MCP `task_status`/`task_result` 校验任务归属，`bacmap_record_data`
  使用标准主体，本地计划确认展示完整计划参数/脚本/路径/输入指纹并校验计划所有者且只在
  stdio 注册，HTTP 拒绝非回环绑定，capabilities 返回只读/写入/本地确认可用性。
- **核心/任务/工作流**：物种规范名与无血清型方案判定、gmlst JSON `call_type`、NLI 矛盾率/
  全名/规范化、cgMLST 低覆盖/closest、gspec/AMR 严格 schema、资源预检与 AMRFinderPlus 选择
  一致；所有工作流取消/暂停守卫、typed submit、确定性 task_id 冲突拒绝、审批意图与幂等发布、
  reanalyze 冷产物展开/压缩、record 批次原子/幂等与 CAS、DAG 缓存 data_class 与受影响菌株事件。
- **存储/Web/前端**：run manifest 跨源校验、索引确定性重建/归属全量对账、baseline 发布门
  QC 复核与 baseline migration 2（source_task_id 幂等）、data/knowledge 迁移字面量冻结、
  research migration 19（热点命中 subject 唯一）、账户撤销线性化、聊天最新窗口/游标、
  知识库中文 FTS；Web SSE 重鉴权、统一 API 错误包裹、前端游标/等待登录/聊天状态机/分页/
  空态修复与静态控制台重建。
- **研究/文献/热点/CLI**：统计 Fisher/MH/外部验证/advstats 失败产物、研究范围/data_class/
  Claim 证据与状态 CAS、热点增量匹配/失效/迁移 19、报告/导出哈希与 Markdown 防注入、
  参考文献规范/BibTeX-RIS/DOI-PMID/在线查询 SSRF、DAG 产物数据级别/图/报告/系统发育字段、
  角色/沙箱镜像/路径/网络策略、计划器约束；CLI/TUI 备份纳入 `research/`/`artifacts/`/
  tool_selection、恢复清单校验、终端转义与签批。
- 迁移成本：research 18→19、baseline 1→2（新增列与唯一索引），无破坏性 schema 变更。
  文档、冻结修订 `v1.10.93`、证据 §10.93（含 `docs/concepts/frozen-evidence*.md` 镜像）
  同步；测试基线 3081 → 3512（+431，含 P0/P1 回归与跨模块集成/治理测试）。

## [0.1.12] - 2026-12-16

`bacmap update` 到 v0.1.12 即可获得研究编排/热点/文献工作台与全仓代码质量审计
（P0/P1/P2/P3）修复。

### 审计 P2/P3 收尾与测试质量（v1.10.92）

- **安全/所有权/并发**：登录限速有界 TTL 并覆盖全部鉴权路径；表单登出撤销服务端会话；
  研究路由逐路由 RBAC 与类型化错误映射；`/gvixb` 拒绝普通 user；selection options
  管理/精简 payload 分流；导入审批原子占用/失败回滚；湿实验生效 subject 归属与
  `isolate_create` 不重链/不认领既有无主 isolate；store 层引用增删锁定
  `approved_for_export`；DOI 统一规范化并新增 research migration 18（合并重复 DOI、
  重建 `lower(trim(doi))` 唯一索引）；在线文献查询 HTTPS 主机白名单/拒绝重定向/
  DataPolicy 校验，capabilities 暴露 `literature_online`/`literature.online`；
  研究表单路径限 home、草稿上传先限额再读并移入线程池、记录真实 actor；Markdown
  拒绝反斜杠/控制字符 URL；Web shutdown 回收聊天运行时。
- **工具/工作流**：`bio_compare_runs` 缺摘要返回 `RESULTS_MISSING`；失败重跑不复用旧
  产物；motif 严格 IUPAC；`bio_tool_selection_options` 限制 selection 路径并移除
  调用方路径参数；本地 BLAST/fastq_qc/review_flags 修复；工具注册表 28→26（移除
  `bio_add_metadata`/`bio_add_lab_result` 注册项，写工具 12→10）；Kraken 物种匹配、
  预检 selection 路径一致、gspec/DEC 超时与临时文件清理、gmlst 失败诊断、IQ-TREE
  线程/内存、cgMLST cohort 默认规则常驻、批次临时目录隔离、SNP 混合 indel 过滤、
  失败 cgMLST stub 排除、SNP plan/空 BAM 防护与 shell 路径引用。
- **存储/任务/研究/Agent/前端/测试**：排序 tiebreak、用户/密码/令牌原子与迁移备份、
  catalog owner 同步、chat 关联表迁移 11、知识库 FTS 迁移 2、索引重建/N+1/owner
  self-heal、run purge 审计先行、面板基线基因、UTC 事件；任务未知状态 fail-closed、
  DAG 单一步重放、审批/取消/恢复原子、终态化/事件/通知同事务、回调 SSRF/并发锁、
  计划事件事务化；power alpha CI、numeric audit/config/discovery/regression、共享
  表型加载、事务审批、热点/文献/DAG 各项正确性修复；LLM/ACP/Pi/角色策略/沙箱/
  harness 加固；控制台权限与 UI 修复；测试质量 12 项修复（含共享 conftest fixture
  与删除 2 个过期 `.step3` 死快照）；BibTeX 不平衡花括号严格抛 `ValueError`。
- 文档、冻结文档修订 `v1.10.92` 与证据 §10.92 同步；前端静态控制台重新构建；测试
  基线 2756 → 3081（+325）。

### 安全与研究正确性（v1.10.91）

- **安全/数据边界（审计 P0）**：Bearer API 令牌写请求不再被要求 CSRF cookie；
  废弃并忽略 `cloud_allow_d3`（cloud D3/D4 仅 debug 双开关）；聊天历史在不允许 D4 时
  不回放；ACP 权限默认拒绝且不再按标题含 `bacmap` 放行；`tool_selection.yaml` 名称/
  库/scheme 加载与工作流启动校验并对 shell 参数加引号；remote BLAST 禁用（ADR-16）；
  `bio_seq_ops`/`bio_fastq_qc`/`bio_seq_convert`/`bio_blast`/`bio_verify_result`
  改标 `write`（MCP 读/算 21→16）；`bio_cgmlst` 校验 sample_id；AMR 总结图退出 MCP
  且路径限制在 `BACMAP_HOME`；湿实验提案/导入剥离引擎参数、`engine.submit` 强制
  覆盖 `home`/`submitted_by`；投稿包限 D0–D2 且 artifact 限 `research/`，旧版 GET
  路由不再删除版本历史；isolate 补关联校验 owner；引用白名单只取已审核本地文献；
  任务通知按主体过滤；SUCCESS 内 CANCELLED 正确映射；DAG 外部状态读取改为 DBOS step；
  advstats `data_path` 校验/转义；hotspots `contains_any` 预筛改为 OR；`ops restore`
  与 `ops events --json` 修复。
- **研究正确性（审计 P1）**：Fisher 退化大表返回 1；经典 session 继承 Study
  `data_class` 并校验 cohort/plan 同 Study；计划要求 cohort 同 Study；Claim
  `rejected`/`approved_for_export` 终态不可变并在 store 层复验等级/措辞门；
  advstats `alpha` 驱动 CI、matching 必填 outcome/匹配计数修正、KM 分层中位数、
  `n_used` 使用拟合样本量；回归解析拒绝 NaN/inf 与非 0/1 结局；基准 manifest
  强制 SHA-256 且拒绝路径越界；验证器/NLI 读取全部 AMR/毒力/质粒面板与 dict MLST。
- 文档、冻结文档修订 `v1.10.91` 与证据 §10.91 同步；新增 31 个回归测试，测试基线
  2725 → 2756。

### 研究（v1.10.90）

- **研究待办中心**：新增 `GET /research/worklist` 与
  `/console/research/worklist`，聚合待审核 Claim、计划草案、热点未读、导入提案与
  任务审批；按登录主体与未读状态过滤。
- 研究页增加「待办」入口；待办项可跳转到 Claim 证据页、Study、热点、导入或任务。
- 不返回任务 params 等敏感载荷；审批门不变。
- 新增 1 个测试，测试基线 2724 → 2725。

### 研究（v1.10.89）

- **可选 DOI/PMID 在线元数据导入**：新增 `research/reference_lookup.py`，DOI 走
  Crossref、PMID 走 NCBI E-utilities（失败回退 Europe PMC）；标识符严格校验后拼入
  固定 HTTPS URL。
- **默认关闭**：仅 `BACMAP_LITERATURE_ONLINE=1` 时出网；出网载荷只有 DOI/PMID
  （D0/D1），不发送本地菌株/样本/化验/患者数据。
- **API/CLI/控制台**：新增 `POST /research/references/lookup`（禁用 403/非法 400/
  上游 502）；CLI `bacmap research reference lookup`；文献库页面增加在线查询表单。
- 导入仍走 `ReferenceService`，DOI/PMID 去重。
- 新增 6 个测试，测试基线 2718 → 2724。

### 研究（v1.10.88）

- **BibTeX/RIS 本地导入**：新增 `research/reference_import.py`，支持嵌套花括号/引号/
  `and` 作者、RIS 多记录与字段映射，自动识别格式；上限 2 MB/1000 条，缺标题条目
  记入 errors 不阻断。
- **API/CLI**：新增 `POST /research/references/import`；CLI 新增
  `bacmap research reference import`。
- **控制台**：新增 `/console/research/references` 独立文献库页面（检索、登记、批量导入、
  BibTeX/RIS/Markdown 导出），研究页增加「文献库」入口。
- 新增 4 个测试，测试基线 2714 → 2718。

### 研究（v1.10.87）

- **文献引用格式化**：新增 Vancouver/APA 文本引用、BibTeX（确定性 key，重复 key
  加 a/b 后缀）、RIS 与 Markdown 编号参考文献表。
- **导出接口/CLI**：新增 `GET /research/references/export`，支持 `claim_id`/`q`
  过滤与 `bibtex/ris/markdown/vancouver/apa`；CLI 新增
  `bacmap research reference export`。
- **Claim 证据导出**新增 Vancouver 引用列表；控制台 Claim 证据页可导出参考文献。
- 新增 4 个测试，测试基线 2710 → 2714。

### 研究（v1.10.86）

- **本地文献库**：research.sqlite 迁移 17 新增 `research_references` 与
  `research_claim_references`；支持 DOI/PMID、标题/作者/期刊/摘要检索。
- **Claim 引用**：支持 supporting/contrasting/method/background 角色；Claim 进入
  `approved_for_export` 后引用锁定（409），变更写账本。
- **API/CLI/控制台**：新增 `/research/references` 与
  `/research/claims/{id}/references`；CLI `bacmap research reference ...`；Claim 证据页
  可检索/登记/绑定/解绑并显示锁定状态。
- **导出**：Claim 证据导出新增参考文献表；投稿包仍只列已登记文献。
- 新增 4 个测试，测试基线 2706 → 2710。

### 研究（v1.10.85）

- **投稿包纳入 Claim 证据**：构建 Study 投稿包时为每个 Claim 重新导出证据快照，
  复制到 `supplementary/claim-evidence/<claim_id>.md`，并写
  `supplementary/claims.json`（状态/等级/表述/export SHA256）。
- manifest 增加 `claim_evidence` 文件项；导出失败写 blocker，不静默丢证据。
- ZIP 自动包含上述文件；导出仍不改变 Claim 状态。
- 新增 1 个测试，测试基线 2705 → 2706。

### 研究（v1.10.84）

- **Claim 证据导出**：将 Claim 的报告/会话证据、证据边与审核账本导出为 Markdown，
  落盘 `research/claims/<claim_id>/exports/`（0600），记录 SHA256 与历史。
- **API/CLI**：新增 `POST /research/claims/{id}/export`、`GET .../exports`、
  `GET .../evidence.md`；CLI 新增 `bacmap research claim export|exports`。
- **控制台**：Claim 证据页增加「导出证据」「下载导出」与导出历史。
- 导出是证据快照，不改变 Claim 状态、不自动批准。
- 新增 1 个测试，测试基线 2704 → 2705。

### 研究（v1.10.83）

- **Claim 证据审核页**：新增 `/console/research/claims/{id}`，展示报告证据
  （SHA256/Top 基因/下载）、会话证据（关联结果表）、证据边与审核账本，并支持
  在详情页提交 support/challenge/reject/approve。
- **API/CLI**：新增 `GET /research/claims/{id}/context`；CLI 新增
  `bacmap research claim show <claim_id>`。
- Study 页 Claim ID 直接链接到证据页。
- 新增 1 个测试，测试基线 2703 → 2704。

### 研究（v1.10.82）

- **通用研究会话 → Claim 草案**：`claim_from_session` 支持通用多暴露会话
  （`result.rows`），不再只支持 P1 单基因 `stat`；证据记录 session_id、run_ids、
  分析类型与完整结果。
- **API/CLI**：`POST /research/claims/from-session` 改用 pydantic body 并增加
  `research.write` 权限；CLI 新增 `bacmap research claim from-session`。
- **控制台**：会话页新增「创建 Claim 草案」表单；Study 页 Claim 表新增证据列，
  回链热点报告/会话/运行记录。
- 新增 3 个测试，测试基线 2700 → 2703。

### 研究（v1.10.81）

- **研究热点报告 → Claim 草案**：人工触发，读取最新/指定报告，创建 `proposed`
  Claim；证据记录 report_id/SHA256/查询器/命中集/挖掘摘要，并写入
  `SUPPORTED_BY report` 与 `DERIVED_FROM hotspot` 证据边。
- **审核边界不变**：Claim 仍走 support/challenge/reject/approve 人工审核门，
  绝不自动成立。
- **API/CLI/控制台**：新增 `POST /research/hotspots/{id}/claim`；热点详情增加
  Claim 草案表单（Study/类型/等级/表述，缺报告自动生成）；CLI 新增
  `bacmap research hotspot claim`。
- 新增 2 个测试，测试基线 2698 → 2700。

### 研究（v1.10.80）

- **分析计划草案可编辑**：仅 `draft` 状态允许更新 spec，自动重算 `plan_hash`；
  冻结计划返回 409，保持不可变。
- **API**：新增 `PATCH /api/v1/research/plans/{id}`（`research.write` + CSRF）。
- **控制台**：Study 页计划表显示规格摘要（暴露 × 结局），draft 计划可内联编辑 JSON。
- **CLI**：新增 `bacmap research plan update <plan_id> --spec JSON|FILE`。
- 新增 3 个测试，测试基线 2695 → 2698。

### 研究（v1.10.79）

- **命中集提升为 Study + Cohort + 计划草案**：提升时自动冻结队列，并按挖掘概览生成
  AnalysisPlan 草案——暴露变量取富集靠前的耐药基因，结局取命中集中同时有 R/S 的化验
  项目，`multiple_testing=bh`，spec 记录热点与命中来源。
- **人工复核**：计划保持 draft，需复核后冻结/执行；无可用基因时跳过计划并返回
  `plan_warnings`。
- **API/CLI/控制台**：`promote` 新增 `create_plan`（默认 true）并返回 `plan/
  plan_warnings`；CLI 新增 `--no-plan`；控制台提示计划草案。
- 新增 1 个测试，测试基线 2694 → 2695。

### 研究（v1.10.78）

- **未读状态按用户隔离**：research.sqlite 迁移 15 新增 `research_match_reads`；
  热点未读数、`unseen_only` 过滤与 `seen_at` 均按当前登录用户判定，旧版全局
  `seen_at` 作为只读兼容视为已读。
- **API**：从服务端主体取用户，`POST /seen` 只标记当前用户；不信任请求体中的用户字段。
- **CLI**：新增 `bacmap research hotspot seen`、`bacmap research match dismiss`；
  `hotspot ls/show`、`queryer ls` 支持 `--by`。
- 新增 2 个测试，测试基线 2692 → 2694。

### 研究（v1.10.77）

- **研究热点报告**：新增 Markdown 报告生成，包含热点元数据、查询器范围、挖掘概览、
  最多 500 条命中摘要与限制/警告；排除患者姓名、电话等身份字段。
- **可追溯**：research.sqlite 迁移 14 新增 `research_hotspot_reports`，记录 SHA256、
  背景模式、查询器过滤、生成者与时间；报告落盘 `research/hotspots/<id>/reports/`（0600）。
- **API/控制台**：新增 `POST /research/hotspots/{id}/report`、
  `GET .../reports`、`GET .../report.md`；热点详情增加「生成报告 / 下载报告 / 报告历史」。
- **CLI**：新增 `bacmap research hotspot report|reports`，支持 `--out`、
  `--background`、`--queryer`、`--min-matches`、`--json`。
- 新增 5 个测试，测试基线 2687 → 2692。

### 研究（v1.10.76）

- **研究热点挖掘概览**：新增 `GET /api/v1/research/hotspots/{id}/mining` 与控制台
  「挖掘概览」面板；输出物种/MLST ST/省份/样本来源/采集月份分布、耐药基因频率、
  命中集 vs 背景集（全库或同物种）的 OR/95% CI/Fisher p/BH q/lift，以及命中集内
  共现基因对。
- **边界**：纯描述性筛选，不创建 Claim、不改变证据等级、不建立因果；q 值仅用于
  排序，候选需独立数据确认。
- **CLI**：新增 `bacmap research hotspot ls|create|show|scan|mining|promote` 与
  `bacmap research queryer add|ls|update|scan|delete`，支持 `--json`、DSL 内联/文件、
  `--background all|same_species`、`--min-matches`。
- 新增 7 个测试，测试基线 2680 → 2687。

### 研究（v1.10.75）

- **新增 `researcher` 角色**：继承 analyst 的全库读取、审核/签批、湿实验写入与提案
  审核，并独享研究热点/查询器与数据挖掘（`research.hotspot_manage`/`research.mine`）。
  `data/bacmap.sqlite` 迁移 10 重建 users 表 CHECK 约束。
- **数据删除收窄为 admin-only**：analyst 与 researcher 均不再拥有
  `data.delete`；样本/菌株删除与运行产物清理仅 admin 可执行。
- **研究热点与查询器**：research.sqlite 迁移 13 新增热点、查询器、命中、事件与
  watcher 游标表；查询器只接受受控 DSL（字段/操作符白名单，`all` AND + `any` OR），
  创建时回填历史数据。
- **增量匹配**：Web 守护进程监听 `task.state` 成功事件；analyze/reanalyze 只重新
  求值该 run 内菌株，record 重新求值受影响菌株/样本；命中按
  `(queryer_id, queryer_version, subject_id, run_id)` 去重并累计未读数。
- **AI 查询构建**：自然语言经 `agent.llm.hotspot_query`（D1 载荷）翻译为 DSL，
  服务端再次白名单校验；AI 不生成 SQL、不执行脚本。
- **控制台**：新增 `/console/research/hotspots` 列表与详情页，研究页增加「研究热点」
  标签；支持预览、AI 解析、扫描、已读/忽略、命中集一键提升为 Study + Cohort。
- 新增 19 个测试，测试基线 2661 → 2680。

### 分析

- **按物种补齐分子血清型/毒素/分型库**：霍乱弧菌 `vch_oagc/vch_vf`、空肠弯曲菌
  `cje_penner/cam_vf`、肺炎链球菌 `spn_sero`、脑膜炎奈瑟菌 `nme_sero`、铜绿假单胞菌
  `pau_sero`、无乳链球菌 `sag_sero`、嗜肺军团菌 `lpn_sero/lpn_vf`、A 群链球菌
  `spy_emm`、金黄色葡萄球菌 `sau_ent/sau_spa`、艰难梭菌 `cdi_vf` 进入注册表；
  连同已有的沙门菌、DEC/志贺菌、副溶血弧菌、鲍曼、肺炎克雷伯、单增李斯特等由
  `gspec_typing` 自动路由。emm 分型按生物学归 A 群链球菌（SPY），无乳链球菌用
  `sag_sero` 荚膜分型。
- **通用毒力/耐药/质粒面板**：毒力 `vfdb/victors`、耐药
  `card/argannot/bacmet2/ncbi/megares/resfinder`、质粒 `plasmidfinder` 可在单次
  analyze 中逐库选择（`panel_databases` / `--panel-databases` / 提交抽屉），新增
  `rules/panel_screens.smk` 写 `gspec/panels/<db>.json`；summary、HTML 报告、样本详情
  与菌株索引统一消费面板结果。
- **管理员数据库管理页**：`/console/admin/databases` 设置通用面板默认值与各物种特异库，
  写入 `$BACMAP_HOME/config/tool_selection.yaml`；新增
  `GET /api/v1/selection/options|panels`、`PUT /api/v1/selection`。页面按「通用面板 /
  物种特异库」两张表重做，未安装库直接提供「安装」按钮：后台执行 `gspec db fetch`
  并轮询状态，同一时间只允许一个安装任务；页面每 4 秒刷新库状态，手工 CLI 安装完成后也会自动变为「已安装」。
- 测试基线 2629 → 2652。

### 控制台

- **研究页补齐项目创建与排版**：右侧新增「新建研究项目」表单（研究问题/病原范围/数据级别），
  创建后进入 Study 页；研究页增加「研究项目 → 队列 → 分析计划 → 研究会话 → 断言」流程提示，
  Study 页标题改用研究问题、ID 改为可复制胶囊；会话/项目/队列/计划/断言列表统一中文表头、
  长文本换行与 ID 胶囊样式。
- **移除研究 iframe 工作台**：Study 页原生支持队列（选择 run 生成成员、冻结）、分析计划
  （JSON spec、冻结、执行生成会话）、Experiment 记录、断言创建/审核与发表就绪度面板；
  `/research/workbench` 与 `/research/studies/{id}/workbench` 重定向到原生页面。
- **MIST 主题重做为多彩浅色风格**（参考图 `frontend/theme.webp`）：白卡片浮在水彩底色上，
  主色改为蓝→紫渐变（侧栏选中项、主按钮、品牌标）；状态色饱和化（运行蓝/待审批琥珀/成功
  翠绿/失败玫红/取消石板灰），徽标与状态点随之变彩；新增六色分类调色板 `--chart-1…7`，
  仪表盘分布条按指标分组上色（MLST 蓝、血清型紫、耐药琥珀、毒力玫红）、物种计数标签
  循环配色、KPI 卡片带色条与彩色图标底、数据库概览磁贴六色轮转；卡片改用中性灰影与大圆角，
  页面底色与晕染调淡，让白色卡片成为主体。
- **水彩感加强**：页面底色改为淡紫纸面，四角与下缘铺开五色湿画色晕（蓝/薰衣草/薄荷/蜜桃/
  玫瑰）并叠一层极淡斜光；卡片改为纸面质感（半透明白渐变 + 蓝紫投影），KPI 磁贴按 tone 与
  位置带浅彩底与角部晕染（数据库磁贴六色轮转、任务磁贴按状态取色），页面标题回到衬线体并在
  背后留一团色晕，卡片标题带一段水彩短线；数据表恢复隔行淡彩。图表同步柔化：柱状改为纵向
  渐变（`--chart-accent-soft` → `--accent`）、环形图扇区加圆角与更粗白隙，整体更接近手绘笔触。
- 报告页同步：`generate_report.py` 的 `data-report-theme="mist"` 调色板、统计条顶部色带、
  卡片标题色条、表头与数据条渐变全部对齐控制台（旧报告需重新生成才会更新内联 CSS）。
- 主题注册表与文档：`themes.ts` 描述改为「多彩水彩」、色板改为彩色渐变；
  `docs/guide/themes`（双语）补 MIST 说明与 `--chart-*` 调色板契约。
- 测试：新增 2 个主题契约测试（MIST 调色板/状态色齐备、主题 CSS 不得引用外部资源），
  基线 2623 → **2625**。

### 控制台

- **所有列表页支持按字段排序**（此前只有测序数据页）：物种、样本、菌株、湿实验导入、运行记录、
  数据记录、GOM、任务、计划、用户管理都能点表头排序，再点一次切换升降序，选择按页面记在
  `localStorage`。统一规则：数字按数值、文本按本地化比较、**缺失值恒排最后**（升序降序都不把
  空值顶到前面），同值按主键稳定排序（翻页不重复/不漏行）。
- 服务端：`/specimens`、`/isolates`、`/tasks`、`/records`、`/runs`、`/gom/objects`、`/imports`
  新增 `sort`/`order` 参数，字段走各接口白名单（未知字段回落默认列而非报错）；实现了
  `store/ordering.py`（SQL `order_clause` + 内存 `sort_dicts`，语义一致）。样本/菌株的排序字段
  含 enrich 出来的物种/结果数/最近分析，故先取全量过滤集 → enrich → 排序 → 切页。
- 前端：新增 `composables/useTableSort`（状态+记忆）、`components/SortableTh.vue`（表头）、
  `lib/sortRows`（内存排序），各视图接入；计划页是卡片列表，排序放在工具条下拉框。
- 文档：`docs/guide/interfaces`（双语）补「列表排序」小节，`docs/reference/api`（双语）补
  `sort`/`order` 与缺失值语义。测试基线 2607 → **2623**（新增 16 个排序契约/接口测试）。

### 智能体与工具

- 新增只读工具 **`bio_describe_schema`**（D0）：返回 `gom.sqlite` 的表/列结构与结果目录
  布局，供智能体在写只读 SQL 或 mine 脚本前先看结构；默认 `cloud` Profile（D1）也可用。
  工具注册表 27 → **28** 项，文档与测试同步。
- **mine 自动修复（有界）**：`MineParams` 新增 `max_repairs`（0–5，默认 0，关闭时行为不变）。
  脚本在沙箱失败后，引擎把错误、当前脚本与 schema 快照交给已配置的 LLM 生成完整修正脚本并
  重跑；每次尝试的脚本、诊断与 stderr 写入工作区 `repairs/attempt-N.*`，最终产物仍需 mining
  门与人工签字。修复载荷以 `input_data_class` 为上限交给 `LlmGateway`，云端 D1 下 D2+ 内容
  会 fail-closed。
- mine 的 `context.json` 增加 GOM 表/列快照；`miner` 说明书与共享操作规程要求先看
  schema/真实取值再写脚本，禁止硬编码样本清单或按固定下标切分 ID（不同部署编号规则不同）。
- `bacmap doctor` 的 LLM 行改用统一的 `config_path()`（此前写死 `$BACMAP_HOME/config.toml`，
  读不到 XDG 配置而回退到内置 `strata` 端点），并在配置不可读时降级为一行提示而不是抛错。
- 控制台对话抽屉关闭后重新打开时，消息区自动滚动到最新一条（组件重新挂载时定位到底部）。
- 测试：新增 4 个测试（schema 工具、修复提示词/清洗/留痕），并隔离测试的 XDG 配置，
  避免开发者本机 `~/.config/bacmap/config.toml` 泄漏进测试。

### 物种鉴定

- GTDB-Tk 结果默认启用 NCBI 翻译：`species.smk` 会查找
  `refs/gside/bac120_metadata.tsv.gz`（或 `BACMAP_HOME/bac120_metadata.tsv.gz`，
  可用 `BACMAP_GTDBTK_NCBI_METADATA`/`species_ncbi_metadata` 覆盖），存在时向
  `gside scan -m gtdbtk` 传入 `--gtdbtk-ncbi-metadata`。
- `gside_species.py` 在 gtdbtk/all 档优先提取 `methods.gtdbtk.result.ncbi_species`
  作为顶层 `species`（例如 GTDB 的 `Sarcina_perfringens` 报告为 NCBI 的
  `Clostridium_perfringens`）；翻译缺失时回退 GTDB `species`，并在 payload
  中保留 `ncbi_species`。
- gside 升级到 **0.2.6**（PyPI；NCBI 翻译 + gtdbtk 内存自适应默认参数 + validate 兼容修复），gseek 0.10.8；`pixi.lock` 已更新。
- 测试基线 2575 → **2586**。

### 外部工具

- 确认 **gside 0.2.6**、**gseek 0.10.8** 已是最新发布版本；升级
  **gspec 0.10.6 → 0.11.1**、**gmlst 0.6.3 → 0.6.4**。
- gspec 0.11 的 screen/typing JSON 契约、cluster/composite 结果和 gseek
  引擎路径已用真实副溶血弧菌基因组做 screen/typing 冒烟验证；bacmap 的
  `run_gspec_typing.py` 与 summary 归一结果正常。
- gmlst 0.6.4 主要是仓库布局和 MST 修复，CLI 契约不变；真实
  `vparahaemolyticus_1` MLST 冒烟结果为 PERFECT，既有 cgMLST 解析测试通过。
- 测试基线保持 2597。

### 资源调度

- 新增 `core/resources.py`：任务启动时读取 CPU 数、1 分钟负载、可用内存
  （含 cgroup 限制）和磁盘，按 `auto/low/balanced/max` 生成资源方案；
  `threads`/`cores` 只是上限，繁忙机器自动降并发，30 GB 机器不会盲目开满线程。
- 引擎把方案同时用于 Snakemake `--cores`、每规则线程上限和 `--resources
  mem_mb=...`；shovill/flye/unicycler/bakta/eggnog/cgMLST/SNP/IQ-TREE 等重规则
  声明内存需求，Snakemake 可按内存调度而不是只看线程数。
- `bacmap doctor --json` 新增 `resources` 项；任务/计划参数新增
  `resource_profile`，CLI 增加 `--resource-profile`，AI 可先查看推荐方案再提交。
- 安装器新增数据库用途档位（skip/core/standard/full）和分型物种选择，
  调用 `scripts/setup_databases.py` 安装 GSpec 核心库、AMRFinderPlus、
  所选物种 MLST/cgMLST、Bakta/eggNOG；失败保留已有数据并打印重试命令。
  安装器版本 1.3.0。
- 测试基线 2597 → 2607（+10：资源探测/限流、数据库方案/分型档位规划）。

### 构建

- 控制台构建环境 Node 固定为 26.x LTS（`pixi.toml` `nodejs = "26.*"`、`frontend/package.json`
  `engines`），避免主版本漂移导致 CI 产物校验失败；`.gitattributes` 将 `static/console/` 标为生成文件
  （`linguist-generated -diff merge=binary`），`frontend/package-lock.json` 标为生成文件。

### 组装工具链

- `shovill` 从 1.1.0 升级到 **1.4.2**（bioconda build `hdfd78af_0`；build 1 带有
  `python <3.12` 约束，与主环境 Python 3.12 冲突）。
- 为满足 Shovill 1.4.2 的 `spades >=3.14,<4` 约束，SPAdes 由 4.3.0 调整到
  **3.15.5**。
- 已验证 `shovill --check` 及双端 reads 小样本组装（25 contigs / 170 kb）；
  Python 3.12 下 SPAdes 3.15.5 经 setuptools 的 distutils 兼容层运行。
- 测试基线保持 2575。

### 主题系统

- 内置主题拆分为 `frontend/src/styles/themes/`（light/gray）与 `tokens.css`
  的 dark 基础 token，新增 `frontend/src/themes.ts` 注册表；主题元数据、排序、
  色板不再散落在设置组件和 `useTheme` 中。
- 图表颜色改为从 CSS token（`--accent`、`--chart-*`、`--st-*-dot`）读取，
  `DashboardView`/`AssemblyQcPanel` 不再按 `light/gray` 硬编码调色板。
- 新增第三方主题：管理员在设置中上传 zip（`theme.json` + `theme.css`），
  服务端校验 ID、选择器作用域、CSS 外联与体积后写入
  `$BACMAP_HOME/themes/<id>/`；所有用户可选择，普通账号不能安装。
- 新增 `/api/v1/themes` 列表/CSS/安装/删除接口；安装/删除受
  `theme.manage` 权限保护（账号模式仅 admin，旧令牌/回环仍由部署操作员管理）。
- 控制台、旧 Jinja 页面和独立 HTML 报告均跟随已安装主题；报告在请求时内联主题
  CSS，保持 sandbox CSP 与自包含。
- 新增内置浅色主题 **MIST**（`mist`）：雾面水彩风格，以柔和的雾蓝、薰衣草、
  薄荷与蜜桃色晕染为基调，卡片为纸白配细线；控制台、旧 Jinja 页面与独立 HTML
  报告同步支持，主题 ID 契约测试覆盖。
- 主题规范与安全模型见 `docs/guide/themes.md`（中英文）。测试基线 2586 → 2597
  （+11：主题包/CSS 校验/API/报告注入/主题 ID 契约）。

### 依赖与血清型

- 移除 `sistr-cmd` 依赖及 `typing_sistr` 规则、`tools.sistr` 配置和
  `serotype_engine` 注册表/路由字段；沙门菌/志贺菌/大肠埃希菌血清型统一读取
  gspec `typing.json`（`sen_sero`/`shi_sero`/`ecoh`）。
- 因 SISTR 的 `numpy<2` 约束解除，`numpy` 调整为 `>=2,<3`，当前锁定 2.5.5。
- 旧 summary 的 `sistr` 字段仅保留读取兼容；新运行不再产生 SISTR 产物。
- 测试基线保持 2575（路由断言改写，测试数不变）。

### 安装器

- 默认安装目录统一为 `~/.bacmap`（已有 `~/bacmap` 安装继续复用）。
- 源码安装默认获取**最新发布 tag**（git 按 tag 克隆；无 git 时下载 tag 归档），
  找不到 tag 才回退 `main`；`bacmap update` 的 tag 语义保持一致。
- `pixi install` 与数据库下载增加实时心跳/进度提示，避免长时间静默。
- 注释数据库改为交互询问（默认不下载），并新增 `--skip-db`；`--with-db` 仍可自动化。
- 非回环绑定强制要求 lab/accounts 模式，安装器提示 TLS/防火墙，并为外网 Host
  白名单写入 `BACMAP_WEB_ALLOWED_HOSTS="*"`（鉴权已启用，可按域名收紧）。
- `bacmap`/`bacmap-web` 入口把 pixi 环境 bin 加入 PATH；`bacmap doctor` 也会从
  当前 Python 所在环境查找 gside/gspec/gmlst/snakemake，修复“已安装却报缺失”。
- 交互式数据库菜单：skip/core/standard/full；standard/full 选择预装分型物种。
- 新增 `scripts/setup_databases.py`，可重复执行、支持 `--dry-run`/`--json`。
- 安装器版本 1.3.0。

### 文档

- `AGENTS.md` / `DESIGN.md` 仅保留英文权威版，删除 `AGENTS.zh.md` / `DESIGN.zh.md`
  副本，避免两套全文长期漂移；`docs/` 用户文档仍保持中英双语（规则 9）。

### 修复

- **测序数据列表/检索的耐药、毒力、质粒数恒为 0**：旧索引行（计数列加入前写入）的
  `n_card/n_vfdb/n_plasmid` 为 NULL，`StrainGenotypeIndex._sample_dict` 把 NULL 当 0；
  现由同一页已加载的基因列表回填计数（非 NULL 的存储值不变）。基因组大小/contigs/GC
  仍需 `bacmap results reindex --backfill-metadata` 回填。新增 2 个测试，基线 2568 → 2570。

### 控制台（Web）体验走查

- **一致性**：任务类型、物种名（仅拉丁双名斜体）、运行耗时（旧记录起止相同显示「—」）
  统一到共享格式化函数；仪表盘、运行记录、研究页去除内部实现术语（表名、ADR 编号）。
- **Ctrl/⌘K（或 `/`）快速跳转**：顶栏搜索框改为命令面板，检索页面、测序数据、样本、
  菌株、任务，支持最近访问与键盘操作；结构化筛选仍在「检索」页。
- **数据记录**：元数据由 `k=v` 文本改为逐字段编辑器（中文字段名、日期/年龄/电话就地校验）。
- **任务**：列表失败行显示一行失败原因；详情页新增「失败原因」卡片（可展开完整错误输出）
  与概要卡（状态/类型/耗时/提交人/计划/运行记录），状态徽标不再重复。
- **仪表盘**：待审批横幅内联列出待审批任务（移除重复面板）；任务状态环图显示总数；
  7 天无新任务时显示空状态；任务 KPI 去掉角落光晕，仅待审批/失败非零时着色。
- **列表**：本页全为空的列自动隐藏并说明原因（可一键显示）；运行记录逐行清理改为图标按钮，
  运行详情样本/表格/JSON 默认折叠；菌株新建表单收进按钮；计划标题包含输入目录与物种。
- **视觉与可访问性**：统一 7 级字号刻度（最小 11px）、移动端卡片标题+状态首行、页面切换与
  展开动效（遵循减少动态效果设置）、可点击表格行键盘焦点样式；axe-core 审计 41 → 0 项违规。
- **用户管理**：未启用账号登录时说明当前鉴权模式与 `BACMAP_WEB_AUTH=accounts` 的生效条件。

## [0.1.11] - 2026-11-30

仅此一项安全修复（补 v0.1.10 未覆盖的内容）：`bacmap update` 到 v0.1.11 即可获得。

### 安全：MCP 摘除落盘型 CLI 工具（v1.10.62）

- **`bio_align` / `bio_samtools` / `bio_variant` effect 修正为 `WRITE`**（冻结规则 5 违例，同
  v1.4.29 的 `bio_generate_report`）：三者向调用方指定的 `output`/`output_bam` 落盘（无根目录
  约束），并把原样 `extra_args` 拼进 bwa/minimap2/samtools/bcftools 命令行（可注入 `-o`/`-d`
  另写任意路径）。此前误标 `COMPUTE`，在 local-trusted/debug（D3+）Profile 下经 MCP 直接暴露，
  绕过 `bacmap_create_plan` 的人工确认；内置对话（`agent/llm/chat.py`）的工具面同样按 effect
  过滤，因此三者一并退出对话可调用面。改标后注册表写类工具 4→7、读/算 23→20，
  `docs/reference/tools` 与 README 双语同步。
- 未做（后续可单独立项）：把 output 限死在 `BACMAP_HOME` 下、拒绝 `extra_args` 中的
  `-o/-O/-d/--output`。三者已是 WRITE，MCP 与对话面均不可达，攻击路径已关闭。
- 测试：新增 local-trusted（D4）Profile 下 `exposed_specs`/`build_server` 不再列出三者的回归
  测试，基线 2567 → 2568。

## [0.1.10] - 2026-11-30

首个打 tag 的发布版本（此前只有日期段落的滚动记录）。本期重点：内外网交付链路
（交互式安装器 + 只跟随发布 tag 的 `bacmap update`）、控制台可用性/品牌与账号体系、
以及贯穿全期的研究编排层与湿实验数据闭环。`bacmap update` 从本版起以 `v*` tag
为唯一升级锚点。

### CLI

- 不带子命令调用命令组（`bacmap`、`bacmap task`、`bacmap start` …）等价于在该层加
  `-h`：打印该层帮助并以 `0` 退出，不再以 usage 错误退出 `2`。未知子命令、缺必填
  参数仍由 argparse 报错退出 `2`。实现集中在 `interfaces/cli/parsers.py::add_subcommands`
  （子命令组不再 `required=True`，改由本层 `func` 默认值打印帮助）。
- 测试基线 2513 → 2515（+2：缺层帮助 2 个参数化用例，未知子命令报错保留）。

### 安装

- **新增 `bacmap update`（v1.10.61，只跟随发布 tag）**：一条命令完成「代码 + 依赖 + 数据库
  schema」升级，**只认发布 tag**（`v*`，按语义版本倒序取最新），不跟踪分支 HEAD——`main`
  上未发布的提交不会被装到生产；本地 HEAD 已超过最新 tag（开发分支）时不切换、只提示；
  `--list` 列可用发布、`--tag vX.Y.Z` 装指定发布（降级给警告，schema 降级仍拒绝）、
  `--check` 只读报告（当前 tag/最新发布/落后提交/依赖变化/各库版本与待迁移条数，`--json`
  可脚本化）；切换 tag 时工作区脏则拒绝（`--force` 丢弃改动）；依赖仅在
  `pixi.toml`/`pixi.lock`/`pyproject.toml` 变化时才 `pixi install`；数据库按 `store/schema.py`
  的文件级清单逐库执行编号迁移（沿用 ADR-13 的自动备份/事务/拒绝降级）；检测到 Web
  守护进程在跑时用新代码重启（`--no-restart` 关闭）；checkout 定位顺序为
  `$BACMAP_HOME/install.json` → 源码布局 → pixi 环境布局，`--repo` 可覆盖。安装器同步写入
  `install.json`，升级提示改为 `bacmap update`。文档（CLI 参考与安装页双语）同步。
  测试基线 2551 → 2567（+16 update 契约测试）。

- **新增交互式安装器 `docs/install.sh`（发布为 <https://bacmap.dev/install.sh>）**：
  `curl -fsSL https://bacmap.dev/install.sh | bash` 一条命令装完系统与配套软件。
  ①双语（English / 中文，按 `LANG` 预选、可 `--lang` 指定）；②三种安装模式——
  **workstation**（单操作员 + 个人访问密钥，`personal`）、**lab**（多用户 RBAC +
  管理员账号，`accounts`）、**headless**（只装 MCP）；③自动装 pixi、克隆/升级仓库、
  `pixi install`、写 `~/.config/bacmap/config.toml`、生成 `~/.local/bin/{bacmap,bacmap-web}`
  入口、可选 systemd 用户单元、启动控制台并跑 `bacmap doctor`；④`curl | bash` 的 stdin
  是脚本本身，所有提示改从 `/dev/tty` 读取，无终端时给出可直接复制的 `--yes` 命令；
  ⑤`--dry-run` 只打印计划（CI/测试用），`--skip-deps` / `--with-db` / `--no-start` /
  `--uninstall` 覆盖常见场景；lab 模式的管理员密码可用 `BACMAP_ADMIN_PASSWORD` 注入，
  缺省随机生成并打印。文档（README 双语 + installation 双语）与 `scripts/setup.sh`
  的非交互定位同步更新。测试基线 2532 → 2551（本批安装器 +7；并行提交的 chat CSV 附件/长任务 gaxis/任意路径 opt-in 另 +12）。

- **会话后端下拉只在真正有多个后端时出现（v1.10.71）**：`[web.chat] mode = "builtin"` 只有
  一个后端（`bacmap 内置助手`），顶栏那个单选项下拉没有信息量，已隐藏；只有一个后端且
  不可用时，改用一行提示显示原因（如「凭据未配置」）。切到 `mode = "both"` 并配置多个
  `[[web.chat.external]]`（dsh/pi/opencode/hermes）时下拉会出现，可按会话切换后端；
  窄抽屉里的「…」弹层同样只在多后端时显示“后端”分组。
- **CONCRETE（灰色）主题页面标题回归常规字号**：`.pagehead__title` 从
  `clamp(38px, 4.6vw, 62px)` 改为 `clamp(24px, 4.6vw, 32px)`（窄屏覆盖 34–46px → 22–28px），
  保留海报体的字重/大写特征；深色与浅色主题同步为 `clamp(24px, 4.6vw, 32px)`。

- **修复「登录/登出时页面刷新 N 次」（P0，v1.10.70）**：未登录打开任意控制台页面会进入
  401 重定向放大循环——首帧 `App.vue` 在路由解析前（`route.name` 仍为空）就把 `AppShell`
  挂上，外壳立即请求 `/api/v1/stats`、`/api/v1/capabilities`，401 处理器再把当前地址
  （此时已是 `/console/login?next=…`）当 next 拼进新地址，URL 每轮多套一层编码、页面
  反复整页重载直到最终停住。三层修复：①`App.vue` 在路由解析完成前不渲染外壳；②
  `api.ts` 的 401 跳转在登录页不再触发，且 next 会剥离既有 next、超长回退首页；
  ③登录页必需的控制台静态伞文件（`/console/theme-init.js`、`/console/favicon.svg`）
  加入免鉴权白名单（此前登录页主题脚本 401）。实测：未登录 → 1 次跳转即出登录表单，
  提交后 1 次跳转到目标页，登出 1 次回到登录页。测试基线 2526 → 2532（本批 8 个新测试，无删除；含 Sprint A 的 schema、进度、凭据与本次回归）。

- **Sprint C（v1.10.69）**：①**旧研究页外壳与控制台对齐**（`templates/base.html` +
  `static/css/app.css`）：品牌改为同款环簇方块（favicon 同步）、按钮 34px/550 字重/6px 圆角、
  card 圆角 10px、顶栏 60px、内容宽 1320px、`brand__tag` 去药丸化；②**空状态文案模板化**：
  全站统一为「还没有 X / 没有匹配的 X」+「出现条件。下一步：动作。」，共改写 28 处组件文案、
  17 处内联文案与 5 个 Jinja 模板；③**表格密度切换**（设置 → 表格密度：舒适/紧凑，
  `bacmap-density` 记忆，紧凑模式行高 −10px、一屏多看 2–3 行）；**列排序记忆**
  （样本列表的排序列与方向存 `bacmap-samples-sort`，下次进入沿用）；④**导入提案列表**
  文件名改省略 + `title`（窄屏换行、类型徽章与文件名允许折行），不再撑破「类型/文件」列；
  ⑤**会话抽屉窄宽度适配**：抽屉拖到 <430px（或窄屏）时，会话/后端两个下拉收进「…」弹层
  （后端/会话/新对话 + 端点与数据上限），不再挤成「bacmap 内…」。

- **修复「左侧菜单只有任务/计划/研究能点，其它点了没反应」（P0）**：升级后浏览器缓存了旧
  SPA 壳，壳里引用的按路由 chunk 已被新构建删除，`import()` 直接 reject，路由切换中止、
  页面停在原地（控制台只有一条 `Failed to fetch dynamically imported module`）——之前
  被访问过的路由（任务/计划/研究）因 chunk 已在缓存里所以看起来正常。现在：①
  `router.onError` 捕获 chunk 加载失败并**一次性整页重载**（sessionStorage 记录目标，
  不循环），同时补上此前 `_mount_console` 的 SPA 壳 `no-cache`（已在 v1.10.63 落地），
  保证升级后不再出现壳/chunk 版本错配；②**Sprint B**：菌株、数据记录、研究两张表补整行
  点击 + Enter 打开（与任务/计划/样本/运行记录一致）；计划列表把 `hash…`、
  `mcp-stdio:cloud:mark` 这类机器标识收进行 tooltip，行内只留时间/样本数/短计划号；
  聊天抽屉在浅色/灰色主题下加描边阴影，与页面分层更清楚。

- **Sprint A（v1.10.68）**：①**移动端筛选折叠**——任务/样本页搜索框常驻，状态/时间/类型/
  物种/ST/血清型/耐药基因收进「筛选」按钮（带生效条件计数），窄屏列表不再被 4 行控件挤走；
  ②**表格列控制**——样本宽表新增「列」菜单（勾选/恢复默认，按浏览器记忆），全为 0 的
  数值列（耐药/毒力/质粒）默认折叠，表头与单元格同步收敛；③**导入页拖拽上传**——原生
  `Choose File` 换成 drop zone（拖拽/点击、文件名+大小、超 20 MB 就地报错、可换文件）；
  ④**记录页字段白名单前置**——新增 `GET /api/v1/records/schema`（metadata 26 个字段 +
  化验结果 12 个业务字段），表单下方渲染可点字段 chips，未知字段/格式错误就地拦截，
  不再等提交后才报 `unknown metadata field(s)`。测试基线 2525 → 2526（+1 schema 测试）。

- **走查第三批（v1.10.67）**：①移动端列表瘦身——任务/样本表格在 <640px 只保留关键列
  （任务 ID / 状态 / 创建时间），行高从 ~280px 降到 ~150px；计划卡片窄屏改纵向排列、
  meta 单行截断、动作贴底；②样本列表**单一物种时折叠物种列**，物种移到页头副标题
  （474 行不再重复同一个菌名）；③记录页右栏空状态从整块改一行提示；④聊天抽屉工具条
  允许收缩（后端/会话下拉不再挤爆 420px 宽度）；⑤设置弹层文案换行修正。

- **视觉收敛（v1.10.65）**：①页面标题 `--fs-display` 27px → 16px（登录页大标题 24 → 18px），
  副标题与正文维持 14px，整体更像控制台而不是营销页；②按钮风格统一——「AI 助手」去掉
  胶囊圆角、与 `.btn--ghost` 同高同圆角同底色，筛选 chip 也从 999px 改到 `--r-ctl`；
  ③图标成套化：`Icon.vue` 从 43 个扩到 75 个（Lucide MIT 路径，仍内联、零新依赖），
  导航改用领域图标（物种 `dna` / 样本 `test-tube` / 菌株 `circle-dot` / 研究 `flask-conical` /
  湿实验导入 `upload` / 运行记录 `history` / 数据记录 `database` / 系统概览 `monitor` /
  用户管理 `users`），刷新统一 `refresh-cw`，并为 36 个原先只有文字的操作按钮补上图标
  （清除/预览/通过/拒绝/撤回/编辑/删除/令牌/吊销…）。

- 测试基线 2521 → 2525（+4：`api_key_file` 优先级 / 缺 env 可读错误 / 缺文件 / 对话可用性理由）。

- **修复内置对话 `401 Invalid credential`**：`resolve_api_key()` 在环境变量缺失时
  静默把字符串 `"missing"` 当密钥发出去，服务端只回一个 `404/401`，用户无从判断。
  现在：①新增 `[llm.endpoints.<name>] api_key_file`（`0600` 单行文件，优先于
  `api_key_env`），daemon/systemd 不依赖启动 shell 的环境变量；②缺凭据时抛可执行
  错误并写进对话事件（指出具体环境变量名与 `api_key_file` 两个修法）；③
  `_builtin_availability` 把「凭据未配置」作为后端不可用理由暴露给 `/api/v1/chat/config`。

- **品牌标记换成「分子/菌落环簇」图标**：`BrandMark.vue` 用 24 个 `<circle>` 纯代码绘制
  （7 环简化版用于 16–32px，13 环完整版用于大图标，`variant` 切换），颜色跟随
  `currentColor`；侧栏与登录页品牌块改为实心主题色方块 + 白环簇（图形占 ~87%，
  `scale` 可调）；`favicon.svg` 同步为同一图形的 7 环版（同时更新 `frontend/public/`
  与构建产物 `static/console/`）。原「心电脉冲」品牌图标保留在 `Icon.vue` 的
  `activity` 名称下，供其它语义使用。

- **修复鉴权关闭时角色门禁把页面挡在登录墙外（P0）**：`BACMAP_WEB_TOKEN` 未设置
  （回环单机默认形态）时 `/auth/status` 返回 `enabled=false, authenticated=true`，
  但前端路由守卫把 `enabled=false` 也当成「未登录」，于是「运行记录 / GOM / 数据记录 /
  系统概览 / 研究 / 用户管理」点进去永远落到 `/console/login`；该页又提示「鉴权未启用，
  可直接进入控制台」并硬编码回仪表盘——目标页在默认部署下不可达。现在
  `enabled=false` 视为全权本地操作员，登录页的「进入控制台」也跟随 `next` 回到原目标。
- **AI 助手侧栏重做**：统一叫法（抽屉与独立页都叫「AI 助手」，此前导航写「AI 对话」）；
  侧栏改为浮层（≥1740px 才推挤主内容），修复 1440/1280 下打开助手把任务表「类型/时间」
  列压到断词换行的问题；可拖动改宽 360–720px 并记忆、`Esc` 关闭、打开即聚焦输入框、
  关闭后焦点回到触发按钮、窄屏全屏 sheet 并锁滚动、过渡动画遵守 `prefers-reduced-motion`；
  空状态新增能力边界（只读工具 / 写操作需控制台确认 / 端点与数据级别上限）。
- **任务列表与详情可读性**：`current_step` 由封闭枚举显示为中文（入库与门禁、初步结果
  就绪…，原文进 `title`），提交人 `actor via plan <id>@v1` 折叠为「actor · 计划 xxx v1」，
  补齐「已取消」状态筛选；任务详情的标题改为「analyze 任务 + 状态徽章」（ID 降为带复制的
  副标题），`message` 里逐样本门结论渲染成表格（样本/结论/校验项 + 汇总句），原始 JSON
  收进折叠区；终态不再显示「当前步骤」而标「结束阶段」。
- **（并发提交带来的）lint 回归顺带修复**：`interfaces/mcp/server.py` 去掉未启用的
  `# noqa: BLE001`（RUF100），使四绿门禁恢复。
- **补齐旧路径重定向**：`/specimens`、`/isolates`、`/imports`、`/species`、`/chat`、
  `/admin/users`（含详情子路径）此前直接 404 裸 JSON，现与 `/tasks` 等一致 307 到
  `/console/...`。
- **静态产物缓存策略**：SPA 壳（`/console/`、`index.html`、`theme-init.js`）改为
  `Cache-Control: no-cache, must-revalidate`，`/console/assets/*`（带内容哈希）改为
  `immutable` 长缓存；修复升级后浏览器沿用旧壳引用已删除 chunk 导致的白屏/旧 UI。
- **修复控制台首页 `/console/theme-init.js` 被当作 HTML 返回**：构建产物根下的真实
  文件（`theme-init.js`、`favicon.svg` 等）此前落入 SPA catch-all 路由，以
  `text/html` 返回并被 `X-Content-Type-Options: nosniff` 拒绝执行（首屏主题不生效）。
  现在按文件自身的 MIME 返回，仅未知路径（SPA 深链）才回退 `index.html`；路径穿越
  （`..`/`%2f`）一律回退，不会读到 `console/` 目录外的文件。
- **LLM 端点支持 `extra_headers`**：`[llm.endpoints.<name>.extra_headers]` 子表把额外
  HTTP 头注入 OpenAI 客户端，供要求会话/路由头的代理端点使用（opencode-go 缺
  `x-opencode-session` 会直接 `400 MissingSessionID`）。模型构造统一收敛到
  `agent/llm/endpoints.py::build_openai_model`（网关与内置对话共用）。
- 测试基线 2515 → 2518（+3：`extra_headers` 解析/注入 2、控制台静态文件 MIME 回归 1）。
- **走查第二批次（Sprint 1）**：①样本页 IA 重构——「新建样本 / 关联数据」从首屏移入右侧抽屉
  （`+ 新建 / 关联`），列表成为主内容；输入框不再预填示例值；未关联菌株支持搜索、全选与
  已选计数；②计划确认去仪式化——不再手抄哈希前 12 位，改为「我已核对参数与计划哈希」勾选
  （服务端仍校验 plan_hash），确认人预填登录身份，拒绝改为带必填理由的弹层；③计划列表
  改为意图行（`重分析 · 24 个样本`）+ 理由摘要 + 待确认计数筛选，去掉恒值「版本/任务」列；
  计划详情标题用人话意图；④任务列表新增时间范围筛选、ID 一键复制、行键盘可达；仪表盘
  6 张任务 KPI 与数据库卡片同构可点击（`/tasks?state=…`）；⑤样本列表表头补语义说明
  （耐药/毒力/质粒/ST/GC），ST 与血清型可下钻到检索；⑥事件时间线的逐样本门结论改走摘要句；
  `/console/chat` 初始化期间显示骨架并记录耗时读数。
- 走查批次（v1.10.63）测试基线 2518 → 2519（+1：静态产物缓存策略；旧路径重定向断言并入
  既有用例）。

## [0.1.9] - 2026-11-27

### 版本与 CLI

- 程序版本 `0.1.8` → `0.1.9`（`pyproject.toml` / `pixi.toml`）。
- 本版汇总 P0–P4：四层湿实验数据、导入/修改提案与审核、个人/组织账号、
  AI 映射建议、多用户写闭环与归属、提案保留期清理。

### 可选 gaxis 图表上游与依赖更新

- 新增可选 gaxis MCP 上游适配器：配置 `BACMAP_GAXIS_URL` 后暴露
  `bacmap_chart_*` 工具，按 gaxis 数据级别与 MCP Profile 双重裁剪；默认只允许回环/私网地址，
  公网端点需显式 `BACMAP_GAXIS_ALLOW_REMOTE=1` 且限 D0–D1；未配置或 gaxis
  不可达时静默跳过，不改变 `bacmap_*` 工具。
- gaxis 以公开 git rev 固定，避免本地路径依赖；更新 gside 0.2.4、
  gspec 0.10.6、gmlst 0.6.3、gseek 0.10.5、gmeta 0.1.2。
- 测试基线 2428 → 2432（4 个 gaxis 适配器测试）。

### 多用户湿实验写闭环（v1.10.56，P4）

- `data/bacmap.sqlite` 迁移 7 扩展 `import_jobs`：`kind`、提案载荷、目标与
  基础版本；文件导入和用户修改/删除/新建/关联提案共用审核队列。
- `user` 可对**自己可见**的数据提交修改/删除/新建/关联提案；提交人不能自审，
  审核时检测目标在提案期间是否被修改并重新校验归属。
- record 写入增加 `owner_user_id`：审核通过后只对无主 specimen/isolate/library/lab
  归属到提交人，已有 owner 不覆盖。
- 新增 `specimen_create` / `isolate_create` record 种类；Web 样本/菌株列表页
  支持新建（analyst/admin 直接创建，user 提交提案）。
- 样本/菌株详情页支持 user 提案模式，审核仍在 `/console/imports`。
- 新增 `bacmap imports list|prune`：过期 pending、清理终态提案与本机上传目录。
- 测试基线 2420 → 2428（8 个新测试）。

### 湿实验数据管理闭环（v1.10.55，P3）

- 新增 record 种类：`metadata_delete`、`specimen_metadata_delete`、
  `library_metadata_delete`、`lab_result_update`、`lab_result_delete`。
- 菌株/样本/测序数据元数据支持 `replace` 全量替换；可清空单个字段或全部字段。
- 化验结果支持部分更新和删除；测序数据附加元数据支持删除。
- 新增 `/api/v1/wetlab/...` 编辑接口；所有写入仍只提交 `record` 任务，
  仅 `analyst`/`admin` 可用并强制 CSRF。
- 样本/菌株详情页新增编辑、删除、新增化验结果与关联菌株/测序数据；
  保存后等待 record 任务终态并刷新。普通 `user` 仍只能上传提案等待审核。
- 测试基线 2413 → 2420（7 个新测试）。

### 个人模式与 AI 映射建议（v1.10.54，P2）

- 新增 `BACMAP_WEB_AUTH=personal`：`bacmap personal init` 生成一次性访问密钥
  （`bk_…`），`personal.json` 只存 scrypt 哈希（0600）；登录为内置 `owner`
  （admin，全功能）创建服务端会话。`bacmap personal status|rotate` 可查看/轮换。
- 新增 `[llm.data_policy] ai_max_data_class`（D0–D4，默认 D4）：AI 总上限，
  与端点位置、角色上限取最严值；网关每次调用复核。
- 湿实验导入页新增 **AI 映射建议**（`POST /api/v1/imports/{id}/advise`）：
  只读顾问，不写业务表/GOM；云端点仅列名与聚合统计，本地/局域网在
  上限允许 D4 时才附 3 行截断样例；网关拒绝时自动退回 D1。
- 控制台登录页支持个人模式访问密钥；预览面板展示建议、置信度与风险提示。
- 修复守护进程归属判断：`bacmap stop/start` 现在按目标进程的实际
  `BACMAP_HOME`（argv `--home` 或 `/proc/<pid>/environ`）匹配，不再把默认
  home 的 Web 实例误判为当前 home，避免跨 home 误杀。
- 测试基线 2400 → 2413（13 个新测试）。

### Web 湿实验导入提案与审核（v1.10.53，P1）

- `data/bacmap.sqlite` 迁移 6 新增 `import_jobs`；上传文件只生成本地
  `pending_review` 提案，不写 specimen/isolate/library/lab 业务数据。
- 新增 `/api/v1/imports` 上传/列表/详情/approve/reject/withdraw。
  `user` 只能看/撤回自己的提案；`analyst`/`admin` 审核通过后才提交一个
  `record` batch 任务。提交人不能自审（admin 可显式 force）。
- 上传限制 20 MB / 类型白名单，本地解析不执行宏，文件 0600 保存；
  预览只返回摘要/错误，不返回数据行。
- 控制台新增“湿实验导入”页面（所有角色可见，审核按钮仅 analyst/admin）。
- 测试基线 2398 → 2400（2 个新测试）。

### 四层湿实验存储与导入（v1.10.52）

- `data/bacmap.sqlite` 迁移 5：新增 `specimen_metadata`、`library_metadata`；
  `lab_results` 增加 `subject_type/subject_id`，旧数据回填为 isolate。
- `record` batch 支持 `specimen_metadata` / `library_metadata` 行；`bacmap record import`
  支持 specimen/isolate/library/lab 四类工作表，按 `samples.tsv` 与身份表解析链接，
  整体校验后一个任务写入。
- 样本详情显示样本级湿实验信息与样本级化验；菌株详情显示每份测序数据的元数据。
- 仍然不写 GOM；湿实验只通过 specimen/isolate/library ID 与 GOM 关联。
- 测试基线 2391 → 2398（7 个新测试）。

### Debug 双开关允许 agent.llm/MCP cloud D4（v1.10.51）

- 冻结修订 ADR-16 / C2：默认仍禁止 D3/D4→cloud；仅当
  `BACMAP_DEBUG=1`（或 `[debug].enabled=true`）且
  `BACMAP_DEBUG_ALLOW_CLOUD_D4=1`（仅环境变量）时，`agent.llm` 与 MCP `cloud`
  Profile 允许配置 D4（`local-trusted` 不受影响）。
- `LlmGateway` 在每次调用时复核双开关；配置加载时允许不代表运行期一直允许，
  开关关闭后立即 fail-closed。
- MCP `cloud` Profile 的 D4 同样需要第二开关；单独开 debug 不再自动把 MCP
  cloud 放宽到 D4。`local-trusted` 仍保持受控本地 Profile。
- 启动和每次 cloud D3/D4 调用打印醒目警告；默认关闭。
- 风险：发送到 cloud 模型的数据不可撤回；仅限受控开发机。
- 测试基线 2386 → 2391（5 个新测试）。

### 湿实验批量导入（v1.10.50）

- 新增 `bacmap record import <xlsx|csv|tsv>`：一个文件提交一个 `record` 任务
  （`kind=batch`），批量写入 `strain_metadata` / `lab_results`。
- 自动识别 `metadata`/`湿实验` 与 `lab`/`化验`/`药敏` 工作表，也可用
  `--metadata-sheet` / `--lab-sheet` 指定；支持常用中文列名。
- 菌株列可用 `strain_id`/`isolate_id`/`菌株编号`，也接受测序数据 ID 或样本编号，
  自动解析到 isolate；一个样本多个菌株时拒绝并要求改用菌株/测序数据编号。
- 元数据/化验结果支持 `extra` JSON：Excel 中不在白名单的自定义列不再丢失。
- **整体校验**：任一行缺菌株/必填列会拒绝整个文件并列出工作表与行号；
  `--dry-run` 可先预览行数、涉及菌株和字段。
- 菌株详情页在无湿实验数据时显示空状态与导入提示。
- 测试基线 2382 → 2386（4 个新测试）。

### 本地账号/RBAC + 结果索引目录（v1.10.49）

- **多用户**：新增 `BACMAP_WEB_AUTH=accounts` 与 `data/bacmap.sqlite` 迁移 4
  （`users`/`web_sessions`/`api_tokens`，`specimens`/`isolates` 增加 `owner_user_id`）。
  scrypt 密码、服务端会话哈希、登录限速；admin/analyst/user 权限由服务端强制，
  审批与计划确认使用登录主体。普通用户只能看到自己提交/归属的任务、计划、样本、
  菌株与结果；无主历史数据仅 analyst/admin 可见，可用
  `bacmap specimen assign-owner` 回填。
- **CLI**：新增 `bacmap user list/create/set-role/disable/passwd/token ...`；
  首个管理员必须在本机 shell 创建。
- **结果索引**：`strain_genotype_index` 迁移 3 增加 specimen/isolate、基因组大小、
  contigs、GC、CARD/VFDB/质粒计数、owner、analysis_date；analyze ingest 直写，
  `bacmap results reindex` 回填历史。`/api/v1/samples`、`/api/v1/species`、
  `/api/v1/specimens`、`/api/v1/isolates` 改为服务端过滤/分页。
- **控制台**：新增“物种”页与“用户管理”页；测序数据列表不再全量拉取，支持物种/
  ST/血清型/耐药基因筛选与服务端排序分页。CONCRETE 主题表格行 hover 反色时，
  行内 ghost/primary/danger 按钮、输入框、下拉框与 chip 同步反色，修复按钮“消失”；
  CONCRETE 的表单型 `meta-grid` 恢复统一 16px 间距，避免多个输入框粘连、
  焦点阴影互相覆盖。
- **DuckDB 评估**：不引入主库。SQLite 在 10 万级合成数据上深分页 <1 ms、
  物种过滤约 3 ms、全表 LIKE 约 20 ms；仅在千万级/宽表 Parquet 即席分析时再评估
  只读侧车。
- 升级动作：已有结果索引时执行 `bacmap results reindex --backfill-metadata`（只补新列、保留 GOM 关联）；全新/空索引可用 `bacmap results reindex`；启用 accounts 前
  `bacmap user create --role admin`。
- 测试基线 2367 → 2382（+15；工作区另有未提交的 gaxis 4 个测试未计入）。

### gvixb 合同与 demo 预览修复（v1.10.48）

- 修复注释圈图加载失败：gvixb 0.2 的 `gvixb.annotated-genome/v1` 要求
  `replicons[].gc` 必须是数字，而 Bakta 改名后按长度映射失败的 contig 曾输出 `null`。
  现在优先从 Bakta `.fna` 按精确 contig 读取 GC（支持冷产物 `.gz`），再回退装配
  contig 的 GC，仍未知则填 `0.0`；模型层改为非空 `float`，避免再次输出 null。
- 恢复 Demo 的 Phylo / MST 预览壳，并迁到宿主自有目录 `/static/gvixb/demo/preview.html`：
  原 `/static/gvixb/preview.html` 位于 runtime 镜像目录，gvixb 同步默认清理失效文件时
  会被误删，导致样例入口 404。`gvixb/demo/` 不受同步清理影响；fixture 本身已在
  `gvixb/demo/data/preview/`。
- 实测：15VPA0065 注释圈图（111 replicons / 4704 features）与 Phylo(320)/MST(870)
  预览页均正常渲染；431 个最新注释载荷无 `gc=null`。
- 测试：新增“同名长度用 Bakta fna 取 GC”和“预览壳随包发布”2 个用例，
  基线（HEAD 实测 2365）→ 2367。

### 物种登记：marker 未命中后升档 + 跳过项上报（v1.10.47）

- `register_fastas` 的自动识别由"单档 marker"改为**可升档**：marker 判不出时补一档 ANI
  （跨版本别名 `ani`/`panel` 自动适配），仍判不出才跳过。单档未命中不再等于丢样本。
- 新增 `SpeciesCall`（`code`/`method`/`attempts`）与 `detect_species_call()`；`detect_species()`
  保持原签名以兼容既有调用方。`attempts` 记录逐档结论，含失败原因与 ANI 命中
  （如 `ani 99.14, af 91.89`）——"该档没命中"和"该档根本没跑起来"从此可区分。
- **跳过项无条件上报**：登记阶段被跳过的文件（文件名 + 原因）写入运行日志并追加一条
  `task.step` 事件（D1：只记文件名，不含本机绝对路径）。此前只有"全部样本都失败"才会
  提到 skipped，部分失败从日志到事件到结果页全静默——28 个 FASTA 只登记 24 株就是这么发生的。
- 修复 `_gside_species_name`：ANI/mash/sourmash 走 `MethodEnvelope`，物种嵌在
  `methods.<mode>.result.species`，旧实现只看顶层，会把所有非 marker 档的判定读成 Unknown。
- 测试：`test_resource_preflight.py` 6 个、`test_cli_fasta_dir.py` 3 个（合计 9 个新用例）。

### 预检识别「未声明的分型方案」（v1.10.46）

- `PreflightReport` 新增 `decisions`：当 gmlst catalog 里存在该物种的 MLST/cgMLST 方案，但
  registry 与 `tool_selection.yaml` 都没有声明时，逐项列出（含 `gmlst scheme download <scheme>`；
  已缓存但未声明时改为提示 `bacmap selection select`）。
- 这类缺口**不触发 fail-fast**（不跑 MLST 可能是刻意选择），但此前会让 `typing_mlst` 静默写
  `NO_SCHEME`，结果与「本物种没有 MLST」完全无法区分——CAM/CDI 一批 28 株就是这样静默空的。
- 仅在物种一个分型方案都没声明时才读取 gmlst 目录（避免每次预检都拉子进程）；目录不可用时静默降级。
- `bacmap database status`（文本与 `--json`）、MCP `bacmap_database_status`（`decisions` 字段）与
  analyze/reanalyze 预检日志均透出这些待决项；任务本身仍照常运行。
- `scheme_matches_species` 由私有函数提升为公开（保留 `_scheme_matches_species` 别名）；候选过滤
  排除上游 `non-<species>` 方案（Campylobacter 的 9 个 non-jejuni/coli 方案 organism 字段同为属名，
  只靠标签会误命中）。
- 测试：`tests/unit/test_resource_preflight.py` 新增 5 个用例，基线 2346 → 2351。

### gvixb 运行时同步（v1.10.45）

- 同步 gvixb `runtime/` 发布包：新增 `mountGvixb(root, options)` 公共入口、默认外壳 DOM
  端口、单一视图注册表，以及挂载前的 schema 结构校验；静态包新增 `gvixb.js`、`shell.js`、
  `contracts/`、`views/index.js`，并清理已废弃的 `preview.html`。
- `_asset_version()` 优先读取 `gvixb/manifest.json` 的 `bundleHash`（覆盖全部发布文件），
  manifest 缺失或损坏时回退到整棵静态树的 mtime/size 哈希；修复只改 `views/mst-view.js`
  等文件时 `/gvixb-assets/<version>/` 不失效、浏览器继续用旧模块的问题。
- 宿主自有 `gvixb/demo/` 不参与同步镜像，保留不变。
- 测试基线不变 2346（本改动只同步前端静态资源与版本串解析，未新增行为测试）。

### 样本详情内嵌完整报告（v1.10.44）

- 样本详情新增「结果详情 / 完整报告」页签；「查看报告」不再新开标签，直接在当前页面
  的 iframe 中查看完整报告。
- 报告页签提供「新标签打开」「下载 HTML」两个次要入口；旧深链 `?tab=report` 直接切到
  内嵌页签。
- 内嵌模式（`?embed=1`）由服务端注入 `data-report-embed` 并隐藏报告自带的
  「返回控制台」链接，避免 iframe 里再套一层控制台；独立报告页保持原样。
- 测试：新增 embed 注入/隐藏返回链接 1 个测试，基线 2345 → 2346。

### 报告页主题跟随控制台（v1.10.43）

- 修复：直接访问 `/samples/{id}/report` 时总是默认暗色，与控制台主题（浅色/灰色）不一致。
- 控制台把解析后的主题写入 `bacmap-theme` cookie（一年、`SameSite=Lax`）；报告路由在
  没有显式 `?theme=` 时读取该 cookie 注入 `data-report-theme`，显式参数仍优先。
- 样本详情「完整报告」链接携带 `?theme=<当前主题>`，新标签打开也一致。
- 测试：新增 cookie 跟随/参数覆盖 1 个测试，基线 2344 → 2345。

### 测序数据列表全字段排序（v1.10.42）

- `/console/samples` 首次加载一次性取全量行，筛选、排序与翻页都在浏览器内完成：
  点击任意表头即时切换升/降序（箭头 + `aria-sort`），**排序不再发 HTTP 请求**。
  全部 10 列可排序：测序数据、物种、基因组大小、Contigs、GC 含量、MLST、血清型、
  CARD、VFDB、质粒；缺失值恒排最后。
- `/api/v1/samples` 同时提供 `sort`（`sample_id|genome_size|contigs|gc_pct`）与
  `order`（`asc|desc`），供 CLI/智能体/大结果集使用；未知字段/方向返回 400。
  默认 `sample_id` 升序且未显式 `offset` 时仍走游标分页（只解析本页 summary）。
- 测试：新增 API 排序/缺失值后置/非法参数 1 个测试，基线 2343 → 2344。

### 测序数据列表增加组装指标（v1.10.41）

- `/console/samples` 表格在「物种」与「MLST」之间新增三列：**基因组大小**、**Contigs**、**GC 含量**。
- `/api/v1/samples` 的每行新增 `genome_size` / `contigs` / `gc_pct`：
  优先取 `steps.assembly_contig_stats`（seqkit 聚合），回退 `steps.assembly_quast`
  （QUAST 汇总），再无 GC 时回退 `steps.assembly`（seqkit stats）；缺失显示 —。
- 报告与列表共用同一 QUAST 解析器（`assembly_qc.quast_metrics`），不再各写一套。
- 测试：新增 contig 统计优先、QUAST/seqkit 回退与 digest 集成 3 个测试，基线 2340 → 2343。

### Dashboard 菌株统计口径（v1.10.40）

- `/api/v1/stats` 新增 `strains.registered`（`data/bacmap.sqlite` 的 `isolates` 计数），
  与 `strains.total`（`gom.sqlite` 的 `strain_genotype_index`）明确区分：
  前者是"已登记"，后者是"已分析/已入库"。
- Dashboard KPI 改为「已分析菌株」，脚注显示「已登记 N · strain_genotype_index」；
  物种/型别面板提示"按已入库菌株分层，已登记未分析的样本不进入型别统计"。
- `bacmap results reindex` 可回填历史 final summary，把"有结果但未入库"的样本补进
  `strain_genotype_index`（本机实测 449 个 summary 全部回填）。
- 测试：扩展现有 `test_stats_species`（不新增用例），基线保持 2340。

### partial reanalyze：在既有 run 上补跑指定阶段（v1.10.39）

- 新增第七类任务 `reanalyze`（计划/CLI）：`samples + steps + base_run_id(optional)`。
- 阶段白名单：`mlst` / `amr` / `annotation`；未知阶段在计划期拒绝。
- 执行模型：从 base run 硬链接快照未变化产物，删除选中阶段与 summary/report，
  只重算这些目标；生成新的不可变 run（`base_run_id`/`reanalysis_steps` 入库），
  base run 保持只读，成功后 latest 别名切到新 run。
- 预检按阶段收窄：只补跑 mlst 时不要求 Bakta/eggNOG；`annotation` 阶段才检查注释库。
- 测试：新增 base run 解析、硬链接快照、阶段失效、目标、运行记录溯源、参数/计划注册
  与工作流编排 9 个测试；基线 2331 → 2340。

### 数据库预检与按任务关闭注释（v1.10.38）

- `AnalyzeParams.annotation`（默认 true）与 CLI `--annotation/--no-annotation`：按任务关闭
  Bakta/eggNOG，报告把注释步骤记为 disabled，不影响 MLST/AMR/gspec。
- 新增只读资源预检 `bacmap database status` 与 MCP 只读工具 `bacmap_database_status`（计划参数也支持 `annotation`）：
  检查 Bakta/eggNOG、AMRFinderPlus、gmlst scheme、gspec 库、SNP 参考基因组；
  缺库时打印安装命令，退出码 1。
- analyze 在进入 Snakemake 前执行同一预检，缺库秒级 FAILED；Snakemake 增加
  `database_preflight` 规则，作为直接 `snakemake` 运行的兜底。
- **不自动下载**：下载需要网络/磁盘/许可证确认，后续作为受控 fetch 阶段实现。
- 测试：新增预检解析、缺库命令、annotation 参数、CLI 状态与引擎 fail-fast 6 个测试，
  基线 2325 → 2331。

### 研究投稿包路由路径穿越修复

- `GET /research/studies/{study_id}/package` 与 `/package.zip`：`study_id` 必须匹配
  `^[A-Za-z0-9_-]+$` 且解析后父目录必须是 `research/packages`，否则返回 400；
  zip 路由先查研究对象（不存在返回 404），再清理/重建投稿包目录。此前
  `%2e%2e`/`.` 会让 zip 路由在查研究前 `rmtree` 掉 `research/` 或全部投稿包。
- 测试：新增原始路径 `%2e%2e`/`.`/`..` 穿越与未知研究不删目录的回归测试，全量实测 2241 passed。

### MST 预览页与连线参数（v1.10.37）
### gvixb 注释圈图交互修复（v1.10.37）

- 修复圈图基因点击无效：draft/circular 两条渲染路径的 `pickFor` 返回裸 record，
  而 `select`/`inspect` 按 `{type:'feature', id}` 取值；现统一返回该 payload。
- 左侧面板补齐 demo 的「圈图 / 位点」结构：contig 列表（可筛选）、基因搜索框与
  可点击的位点列表；点击列表行会选中、飞向并打开右侧详情。
- 同步 `gvixb/web/views/circular-annotation-view.js` 上游副本。
- 修复 Bakta 改写 contig 名（`contig00001` → `contig_1`）且无 `replicons.tsv` 时
  GC / GC-skew 轨道为空：按唯一长度回填组装 contig。
- Demo 底部 Phylo/MST 改为打开 `/static/gvixb/preview.html?view=…&endpoint=…`，
  使用与 `scripts/preview/preview-dev.html` 相同的 modular 预览壳（左侧统计/控件、
  右侧 Selection）；不再把分析视图嵌在 Demo 单页里。
- MST 默认参数：连线亮度 **0.15**、纵向展开 **0.7**；连线面板新增 **流光速度**、
  **流光数量**；距离上限默认 **3**，Δ=4 显示虚线且不参与流光，>4 隐藏。
- 预览页使用 gvixb `scripts/preview/` 的 `fixture-phylo-320.json`（320 taxa）与
  `fixture-mst-mlst-870.json`（870 节点 / 869 边），复制到
  `/gvixb/demo/data/preview/`；Demo 单页仍保留 `mst-isolates.json` 兼容旧视图。
- 结果页右上角新增 **Demo** 按钮，本地托管上游 demo（`/gvixb/demo/`）；gvixb 静态
  资源改为 `no-cache, must-revalidate`，升级后不再执行旧 JS（无需重启，普通刷新即生效）。
- 详情面板补齐 demo 行为：选中基因显示白色标签/引线 + 悬停提示，右侧显示长度、
  AA、GC、链、locus/COG/位置与**碱基序列 + 氨基酸翻译**；序列随注释载荷下发
  （>12 Mbp 的组装省略序列并提示）。
- 选中基因方块沿径向弹出、放大并显示为白色；不使用线框或额外光晕。
- GC/GC-skew 轨道按 demo 重做：1 kb 滑窗，GC 含量为蓝/琥珀双色带宽，GC skew 为青绿色折线。
- 移除与「功能分类 · COG」复选面板重复的「功能过滤」下拉控件，只保留侧栏分类面板。
- 移除左侧「临床高亮 · Clinical」面板（AMR/毒力计数），只保留「轨道 · Tracks」图例。
- COG 分类面板与标签显示具体含义（如 `J · 翻译/核糖体`、`T · 信号转导`），不再只显示字母。
- 选中基因保持白色高亮（方块放大 + 弹出），按要求不添加光晕。
- 新的分类调色板：信息存储（蓝/紫）、细胞过程（青/蓝）、代谢（黄/橙/橙红/黄绿）、
  功能未明（中性灰/淡紫），避免整环偏绿偏蓝；AMR/毒力保持红/橙高对比。
- 左侧补齐「功能分类 · COG」复选面板（全选/全不选/重置，含各类计数）、
  「轨道 · Tracks」与「临床高亮 · Clinical」图例；位点列表内部滚动，避免把图例挤出面板。
- 视觉对齐 demo：采用 demo 的 CAT 调色板（无 COG 的 CDS 为暗灰），
  scene-host 增加深空光晕 + 漂移尘埃。
- 运行作用域页面顶部新增「视图」选择器：当前菌株的 genome/circle + 运行内全部
  tree/mst；页面同时支持 preview 风格的 `?view=phylo&endpoint=/api/v1/gvixb/...`
  （仅同源前缀，`scripts/preview/preview-dev.html` 本身仍只属于 gvixb 开发仓库）。
- 静态资源改为整棵模块图版本化 `/gvixb-assets/<version>/...`（HTML `no-cache`）：
  旧 `gvixb-app.js`/view 模块即使此前被浏览器启发式缓存也不会再被加载。
- 模板对 CSS/JS 追加 `?v=<asset_version>`，修复旧 `gvixb-shell.css` 缓存导致 Demo
  按钮出现在左上、无样式且被 `pointer-events:none` 挡住无法点击的问题。
- 测试：新增 GC 轨道回填与 demo/no-cache 2 个测试；连同期间 CPE cgMLST cohort 4 个测试，基线 2234 → 2240。

## [0.1.8] - 2026-11-16

### 版本与 CLI

- 新增 `-V` 作为 `--version` 的等价短参数。
- 程序版本 `0.1.7` → `0.1.8`（`pyproject.toml` / `pixi.toml`）。

### 研究编排层 P1/P2：线性 DAG + 中文监测报告（v1.10.37）

- 新增**算子注册表**（`bacmap.research.operators`）：算子声明端口类型、参数模型、
  数据级别与资源；目录可导出 JSON Schema，供计划器与 UI 消费。
- 首批四个确定性算子：`cohort.from_run`、`stats.assoc`、`figure.forest`、`text.report`
  （中文监测报告，槽位渲染 + claims 证据绑定，无 LLM 行文）。
- `research` 任务新增 `analysis="dag"`：**一个 DAG = 一个 research 任务**，仍走
  `bacmap_create_plan` → 人在 CLI/Web 确认的既有闭环；`plan_hash` 覆盖 DAG JSON。
- 执行器：线性拓扑序、节点级状态、**检查点暂停/恢复**（复用 `task.resume`，
  已完成节点不重跑）、失败即停。
- 产物内容寻址（`sha256:<hex>`，`$BACMAP_HOME/artifacts/`），节点缓存与重放的基础。
- research.sqlite 迁移 11：`dag_runs` / `dag_nodes` / `dag_artifacts`。
- CLI：`bacmap research dag catalog|validate|submit|nodes|artifacts|report|resume`。
- MCP 只读工具：`bacmap_research_dag_nodes`、`bacmap_research_dag_artifacts`（D2）。
- **P2 数字审计门**：报告文本中的每个数字必须能回溯到槽位或模板常量，出现
  "凭空数字"直接拒绝生成（`research/numeric_audit.py`）；时间戳、内容哈希与
  章节号在审计前屏蔽。
- **P2 报告导出**：`bacmap research dag export <task_id> --out DIR` 输出
  `report.md` + `figure.svg` + `provenance.json`（节点状态、产物哈希、claims、审计结果）。
- **P3 计划器**：`bacmap research ask "问题"` 与 MCP `bacmap_research_plan` 把自然语言
  编译成 DAG 草案（只提案，不创建/不确认）：只看算子目录与最近 run 摘要，缺关键参数
  返回澄清问题，输出过同一套 DAG 校验并最多修复 3 轮；需配置
  `[llm.routing] planner = <端点名>`（云端点必须显式点名，D2 上限）。
- `LlmUnavailableError` 附带最后一次失败原因（如 401/模型不可用），便于定位端点问题。
- **P4 开放算子**：`script.python` 在 `--network none` 沙箱执行任意 Python（读
  `/workspace/inputs/data.json`，必须写 `/workspace/result.json`）；`env.build` 用
  Podman 按白名单镜像源构建镜像，产出 tag + digest + Dockerfile（全部进产物）。
- **P4 审核三档**：`[research.approval] code_review = always|plan|off`；`always`（默认）
  在执行代码节点前把任务置为 `awaiting_approval`，`bacmap task approve` 后自动重启工作流。
- **P4 配置**：`[research.env] allow_network/mirrors/proxy`；构建是唯一允许联网的执行
  路径，构建容器不挂载业务数据（配置参考 §10.1）。
- 算子支持**可选输入端口**（`optional_inputs`），DAG 校验按算子声明放行。
- **P5 英文 IMRAD 稿**：`text.manuscript` 复用数字槽位与审计门，输出
  Abstract/Introduction/Methods/Results/Discussion/Limitations/Data availability；
  不生成文献引用（由人工或 `write` 任务补齐）；`dag export` 按模板写成 `manuscript.md`。
- **P6 执行优化**：确定性节点**跨任务缓存**（`determinism=deterministic`，命中标记
  `cache_hit`；`script.python` 为 stochastic 不缓存）；`execution.mode=parallel` 按依赖
  分层并行执行（最多 4 并发）；`bacmap research dag replay --node` 单节点重放并比对哈希；
  `bacmap research dag gc` 回收无引用产物（默认 dry-run，保留 claims 证据）；
  `GET /api/v1/research/dag/{task_id}` 只读视图（run/nodes/artifacts）。
  缓存命中的任务仍能列出并导出复用来的产物（`list_artifacts` 合并节点引用）。
- **Web DAG 时间线**：控制台新增 `/research/dag/:task_id` 页面（任务详情页入口），
  展示节点状态/缓存命中/错误/产物预览，并支持暂停恢复与代码审核；
  新增 `GET /api/v1/research/dag/{task_id}/artifacts/{artifact_id}`（任务内可见产物）。
- 文档：`docs/guide/research-workbench.{md,zh.md}` 新增「研究编排层（P1：线性 DAG）」；
  `docs/reference/cli.{md,zh.md}` 与 `docs/reference/mcp.{md,zh.md}` 同步命令/工具面。
- 测试：新增 81 个（算子/DAG 校验/产物库/执行器/内置链路端到端/数字审计/导出/计划器/
  沙箱脚本/环境构建/审核三档/IMRAD 稿/缓存并行重放回收/DAG API/产物内容 API），
  基线 2238 → 2319。

### gmlst 0.6.2（v1.10.36）

- `pixi.toml` PyPI 依赖 `gmlst` 由 `==0.6.1` 升级为 `==0.6.2`，`pixi.lock` 同步。
- 接口复核：`gmlst scheme list -a`、`gmlst typing cgmlst -s cperfringens_2 --format json`、
  `gmlst typing mlst -s cperfringens_1 --format json`、`gmlst visual matrix/mst` 签名不变；
  bacmap 的 `parse_mlst` / `parse_cgmlst_profiles` 对 0.6.2 输出解析正常。
- 单株冒烟（24CPE1001）：cgMLST 1428/1431 位点、MLST `cperfringens_1` ST=887 PERFECT。
- `AGENTS.md` 外部工具版本同步；测试基线不变（2234）。

### 运行产物清理（v1.10.35）

- 新增 `bacmap run purge <run_id> [--dry-run] [--json]`、`POST /api/v1/runs/{id}/purge`（CSRF）
  与控制台「运行记录」列表/详情页的「清理产物」按钮。
- **只删除物理产物** `results/runs/<task_id>/`；不可变运行记录、`run_manifest.json` 哈希与
  GOM 分析对象保留，ADR-18 证据链不破。
- 安全规则：任务 `pending/running/paused/awaiting_approval` 拒绝；run 仍是某样本最新结果
  （`results/<sample>` 指向它）时拒绝；重复调用幂等；清理动作写入追加式审计表
  `run_artifact_purges`（runs.sqlite 迁移 2）。
- 测试：新增清理/幂等/最新保护/活动任务/dry-run/CLI/API 共 10 个测试，基线 2224 → 2234。

### 同名样本回填与默认样本模板清空（v1.10.34）

- 新增 `bacmap specimen backfill [--dry-run] [--json]`：把 `specimen_id` 为空的菌株
  关联到**同名样本**（不存在则创建，`origin=backfill`），并把编号回写到 `samples.tsv`
  的 `specimen` 列；幂等，只补空关联，不改已有样本编号。
- 随包 `workflow/config/samples.tsv` 模板改为**只有表头**：新部署不再预置
  `SAM-*` 等指向不存在测试夹具的样例数据（旧数据仍可正常分析）。
- 实测本机：清空 12 行 `SAM-*` 样例登记并安全删除 12 株对应空菌株；回填 214 株未关联
  菌株 + 同步 21 行既有链接，最终 235 株菌株全部关联、`samples.tsv` 无空 `specimen` 单元格。
- 测试：新增 backfill（创建/幂等/dry-run/CLI）与模板无预置行测试，基线 2219 → 2224。

### 安全删除空菌株（v1.10.33）

- 新增 `bacmap isolate delete <id>`、`POST /api/v1/isolates/{id}/delete`（CSRF）与菌株详情页
  「删除菌株」按钮。
- **只允许删除空菌株**：无 `samples.tsv` 测序数据、无元数据、无化验结果、无 GOM 对象/
  特征索引、无运行记录；有关联时返回 409 并列出计数，绝不级联删除。
- 实测空菌株可删；有库/元数据/化验/GOM/run 任一项都会拒绝。
- 测试：新增链接计数、空删/拒绝/CLI/API 测试。


### 历史结果索引回填（v1.10.32）

- 新增 `bacmap results reindex [--dry-run] [--force] [--json]`：扫描现有 final summary，
  回填 `strain_genotype_index`（Dashboard 物种/型别面板的数据源）。
- 适用于旧版本或未经过 analyze `ingest_and_gates` 的历史结果；不创建 GOM 对象、不改原始
  结果，已存在菌株默认跳过。
- 实测本机：扫描 152 个 final summary，写入 131 行；VPA 从 2 条恢复到 132 条。
- 测试：新增回填/跳过/force/dry-run 测试。


### 数据列表统一分页（v1.10.31）

- **API**：`/tasks`、`/samples`（新增 offset 模式）、`/runs`、`/gom/objects`、`/specimens`、
  `/isolates`、`/search`、`/search/identity`（样本/菌株各自分页）、`/records` 统一接受 `offset`/`limit`，返回
  `{items, total, offset, limit}`；`/tasks` 增加 `task_type` 过滤。
- **Web**：新增共用 `Pager`（每页条数、第 x/y 页、总数、首/末页）；任务、测序数据、运行记录、
  GOM、样本、菌株、数据记录、检索结果全部接入。
- **数据记录页**：从“最近 10 条 record 任务”改为分页列出全部 record 任务（新增
  `GET /api/v1/records`）。
- **兼容**：`/samples` 保留原 cursor 模式；CLI 现有 `--limit/--offset` 不变。
- 测试：新增任务/样本/检索分页契约与各列表页响应形状测试。


### 智能体任务反馈：终态/失败/周期进度（v1.10.30）

- **持久 outbox**：`tasks.sqlite` 迁移 4 新增 `task_notifications` / `task_watches`；任务提交、
  每个 step、周期进度与终态都写入通知（D1 元数据，不含可能含样本 ID/路径的 message）。
- **MCP 回调**：`bacmap_submit_task` / `bacmap_create_plan` 接受 `callback_url`，另有
  `bacmap_task_watch`；回调在 step/终态/周期进度时 POST。默认仅 loopback，局域网端点用
  `BACMAP_NOTIFY_ALLOWED_HOSTS` 放行。
- **MCP 轮询/长轮询**：`bacmap_task_notifications(after, task_id|plan_id, wait_seconds≤30)`，
  返回持久 outbox 事件与游标，适配不支持回调的 Harness。
- **进度**：`TaskStatus` 增加 `stage/progress_pct/elapsed_seconds/eta_seconds/estimated`；
  按阶段下限 + 同类型历史成功任务中位耗时估算，无历史只报阶段，不伪造百分比。
- **周期通知器**：Web/MCP 进程内后台线程每 5 秒投递回调，每 600 秒（可配置）生成一次
  进度通知；`BACMAP_TASK_NOTIFIER=0` 关闭。
- **Web**：控制台通过 SSE 监听终态，任务完成/失败/取消时弹 toast（此前无任何提示）。
- 测试：新增 outbox/回调投递/进度估算/回调白名单与 MCP 工具测试。


### 修复：组装质控 GC 百分比被重复乘 100（v1.10.29）

- `seqkit fx2tab -g` 输出已是百分数（如 `45.38`），`assembly_qc.from_seqkit_tsv`
  又乘了 100，导致概览/报告显示 `4500%+`、GC 分箱全部落入 `≥60%`。
- 已改为直接使用百分数；`views`/`report` 对旧 summary 中越界的 `gc_mean` 自动回退
  到 assembly TSV/FASTA 重算（28 个历史 summary 无需重跑分析）。
- 报告模板标记 `11 → 12`，已生成的报告首次访问自动重渲染。
- 测试：新增 seqkit 百分数回归与 `is_usable` 校验。


### 完整报告：独立页 + 目录导航 + VPAI 环图（v1.10.29）

- **独立页面**：完整报告不再以 iframe 嵌入控制台；样本页“查看报告”在新标签页打开，
  报告自带固定目录导航（窄屏折叠）、锚点书签、下载与“返回控制台”入口。
- **模板标记 10 → 11**：旧报告首次访问自动重渲染，应用新导航与新图表。
- **VPAI 环状图**：副溶血弧菌报告新增内联 SVG 环图——位点弧按覆盖率着色、内圈基因为
  present/partial/absent 刻度，附位点表；数据来自 `gspec/vpa_pai_screen.json`，
  不依赖脚本，符合报告 sandbox CSP。
- 测试：新增报告导航锚点与 PAI 环图测试；报告直链改为 200（独立页）。


### Dashboard 细节 + 参考基因组供给（v1.10.28）

- **物种与型别分布**：圆角物种胶囊改为**单一面板 + 物种 tab**（直角、tab 下划线选中态），
  切换后在同一面板内展示 MLST/血清型/耐药/毒力四个分区。
- **数据库概览**：移除「AMR 基因命中」面板，保留 8 项，按 2 行 × 4 列显示。
- **报告条形图**：报告模板标记 `9 → 10`，强制重渲染此前生成的 QUAST 报告（旧报告的
  值列仍是 `auto`，看起来条长不一致）；新模板轨道等宽。
- **参考基因组下载**：新增运维入口 `scripts/fetch_reference_genomes.py`（包装既有
  `workflow/scripts/fetch_reference_genomes.py`），默认写入
  `$BACMAP_HOME/data/reference/genomes/` 并登记 `refs/manifest.json`，支持
  `--only/--verify/--force/--strict`；安装文档与 `scripts/README.md` 补用法。


### 组装质控可视化（QUAST + seqkit，v1.10.28）

- **概览页**：样本详情原先把 QUAST 汇总当纯文本 `<pre>` 展示；现升级为可视化面板——总长 /
  contig 数 / 最长 contig / N50 / N75 / N90 / GC 指标卡，contig **长度分布**、**GC 分布**、
  **Nx 曲线**（ECharts）与最长 contig 表；原始 QUAST 文本折叠保留供溯源。
- **数据管线**：新增 `assembly_contig_stats` 规则（`seqkit fx2tab -n -l -g`）→
  `assembly/contig_stats.tsv`；`collect_summary` 聚合为 `steps.assembly_contig_stats`
  （长度/GC 分箱、0–100% Nx 点、top contigs），由 core/analysis/assembly_qc.py 统一实现。
- **报告**：组装质控新增长度/GC 分布条图与 Nx 曲线（纯内联 SVG，CSP 禁脚本），并保留既有
  QUAST 指标卡、连续性图与片段化剖面。组装质控与基因组注释拆成两个独立板块；QUAST
  条形图的值列改为固定宽度，修复同一图内条长不一致的问题。
- **旧运行兼容**：没有 `contig_stats.tsv` 时，报告/概览只读回退到 assembly FASTA；不改写
  任何历史结果；重新分析后使用完整 seqkit 统计。
- 测试：新增 assembly_qc 聚合/回退测试、报告 QUAST 可视化测试与 collect_summary 分布测试。

### 报告抗原式按物种渲染（v1.10.28）

- **问题**：报告“抗原式”固定输出 `o_antigen:h1:h2`（沙门菌格式），副溶血弧菌显示
  `O10::`/`O10:N/A:N/A`，且所有物种都带这一行。
- **修复**：报告按物种渲染——沙门菌 `O:H1:H2`；副溶血弧菌 `O:K` 且使用 OL/KL 位点
  （如 `OL10:KL4`）；大肠埃希菌 `O:H`；无抗原分型方案的物种（如李斯特菌只有血清群、
  志贺菌只有血清型名）不显示该行；`N/A` 血清群不再占位。
- **数据**：`steps.serotype` 新增 `antigen_formula` / `antigen_kind`；VPA
  `steps.vpa_serotype` 新增 `o_locus_id` / `k_locus_id` / `antigen_formula`
  （`OL10V1` → `OL10`）。`typing.json` 的 cluster 表型保留 `winner_locus` 等证据字段。
- **旧报告**：报告模板标记 `8 → 9`，首次访问自动重渲染；summary 缺位点 ID 时回退读取
  原始 `gspec/vpa_ok_screen.json`，本次的真实 VPA 运行已验证输出 `OL10:KL4`。
- 测试：新增报告抗原式 6 个用例 + SISTR 抗原式校验。

### 控制台登录体验（单令牌，v1.10.28）

- **登录页**：未登录的浏览器导航 303 到 `/console/login`（Vue 登录页，裸页面不加载导航
  外壳）；登录表单调用 `POST /api/v1/auth/login`，沿用 ADR-14 的签名会话 cookie + CSRF。
  旧服务端渲染 `/login` 保留为兼容/说明页（bearer/未启用模式仍给出说明）。
- **操作员标识与登出**：控制台顶栏显示令牌指纹（`operator-xxxxxxxx`，不泄露令牌本体）
  与登出按钮；`POST /api/v1/auth/logout` 清会话与 CSRF cookie（需 CSRF）。
- **公开路径**：`/api/v1/auth/status`、`/api/v1/auth/login`、`/console/login` 与
  `/console/assets/*` 免鉴权（登录页自身需要）；其余路径行为不变。API 401 跳转目标
  同步改为控制台登录页。
- **范围**：仍是单一部署令牌，不引入 users 表/角色；`docs/concepts/accounts.md`
  的多用户 RBAC 仍为设计稿。`/login` 既有测试保留，新增登录页/状态/登录/登出测试。

### 检索页布局修复 + Dashboard 物种优先重排

- **检索页**：血清型 / MLST ST / AMR 毒力基因输入框改为自适应宽度
  （200–240px）+ 显式行/列间距，避免 hover/focus 阴影与相邻控件贴边重叠。
- **Dashboard**：数据库概览移到「任务」之前；新增「物种与型别分布」——先列物种
  （含菌株数），选择后展示该物种的 MLST / 血清型 / 耐药 / 毒力基因 Top；移除全库
  混合的 ST/血清型/耐药统计（无生物学意义）。`strain_amr_genes` 已同时索引 CARD
  与 VFDB，统计按 `database` 拆分（耐药 Top 与毒力 Top 分开）。`/api/v1/stats`
  新增 `strains.by_species`（全库旧字段保留兼容）。
- **样本关联（Web / 智能体）**：控制台「样本」页内嵌「关联数据到样本」表单
  （新编号 + 未关联菌株多选 / 测序数据手动输入），`POST /api/v1/specimens/assign`
  （CSRF）；智能体经 `bacmap_record_data` 提交 `record.kind=specimen_assign`
  （D4/local-trusted，任务层审计写入）。
- **样本删除（安全语义）**：`SpecimenService.delete(force=)` +
  `POST /api/v1/specimens/{id}/delete`（CSRF）+ `bacmap specimen delete <id> [--force]`
  + 控制台样本详情页按钮。默认只删空样本（有关联菌株返回 409）；`--force` 先解除
  菌株关联（`specimen_id=NULL`，**不删菌株/测序数据/分析结果**）并清空
  `samples.tsv` 的 `specimen` 单元格，再删样本。权限点 `specimen.delete`
  预留给后续多用户 RBAC（当前仓库尚无 users/角色实现，`docs/concepts/accounts.md`
  仍为设计稿）。
- **VPAI 全位点保留（修正“只剩一个 PAI”的观感）**：`gspec/typing.json` 的 cluster
  库条目此前只保留 `best_locus` + `loci_count`，PAI 这类一个基因组可携带多个位点的
  集合型库看起来像“只剩 VPaI-4”。现在 `run_gspec_typing` 把 `vpa_pai_screen.json`
  的全部位点（locus/label/type/coverage/identity + present/partial/absent 基因数）
  归一进 `databases.<db>.loci`，`core.analysis.gspec_typing` 原样透传到 summary。
  注意：这**不是 gspec 缺陷**——gspec 的 cluster JSON 本来就给出全部 `loci`，是
  bacmap 适配层此前只取 best。
- 测试：新增物种分层统计测试、记录任务 specimen_assign 测试、Web 关联/删除接口
  测试、删除 store/registry/CLI 测试、cluster 全位点保留测试。

### 身份模型 P2：Web/API 样本与菌株读取界面

- **API**：`GET /api/v1/specimens`（列表，含菌株数）、`GET /api/v1/specimens/{id}`
  （样本 + 菌株 + 各菌株测序数据）、`GET /api/v1/isolates`（列表）、
  `GET /api/v1/isolates/{id}`（菌株 + 样本 + 测序数据 + 湿实验元数据/化验）。全部只读，复用
  views 层；`/api/v1/samples` 语义不变（测序数据分析结果）。
- **控制台**：新增「样本」「菌株」页；样本详情列出菌株与测序数据入口，菌株详情显示
  所属样本与测序数据；原「样本」页更名为「测序数据」（library），导航与页面文案同步。
- **统一检索**：「样本检索」更名为「检索」，一次查询样本（背景信息）、菌株（湿实验
  元数据）与测序数据（分析结果）；新增 `GET /api/v1/search/identity?q=`。
- **菌株湿实验信息**：菌株详情展示 `strain_metadata`（元数据，如省份/病人年龄等）与
  `lab_results`（化验结果）；语义分工——测序数据=分析结果，菌株=湿实验元数据，
  样本=背景信息。
- 测试：新增 specimens/isolates API 测试（列表/详情/归属/404、统一检索、湿实验）。

### gspec 依赖升级 0.10.5（PyPI 发布版，移除本地路径依赖）

- `pixi.toml`：`gspec = { path = "../gspec" }` → `gspec = "==0.10.5"`。此前本地
  路径依赖会让 `pixi.lock` 绑死本机 checkout，CI 需克隆同级仓库且随上游漂移
  （v1.10.25 的 CI 即因此失败）；改为发布版后 CI 恢复可复现。
- **复核（ADR-20 升级清单）**：`gspec screen`（`--db`/`-f json`/`-o`/`-D`）与
  `gspec typing`（`-f json`/`-o`/`-D`）签名不变；bacmap 侧 JSON 解析（screen
  `files[].hits`、typing `schemes`/`serotype`）契约未变；全量测试通过。
- CI：移除 `ci.yml`（3 处）与 `docs-pages.yml`（1 处）的 `../gspec` 同级克隆步骤。

### 身份模型 P1：样本（specimen）与菌株分离

- **新层级**：`specimen（样本）→ isolate（菌株）→ library（测序数据）→ run（分析执行）`；
  样本可产出 0..N 个菌株，也可直接测序（mNGS/tNGS 属下一大版本）。
- **存储**：`data/bacmap.sqlite` 新增 `specimens` 表与 `isolates.specimen_id`（迁移 3，
  只追加）；`samples.tsv` 追加 `specimen` 列（`sample` 列语义仍为测序数据 ID，
  管线规则不变），旧表自动升级。
- **迁移**：旧库每株 isolate 生成影子样本（`specimen_id = isolate_id`，`origin=legacy`，
  1:1），查询/报告/策展行为不变；真实样本编号后续补录。
- **补录入口**：`bacmap specimen list|show|import|assign`（编号可空；导入 TSV 支持
  `specimen` + `dataset`/`sample`/`isolate` 列）；注册时同步 isolate↔specimen。
- 文档：数据模型/数据指南/术语表双语更新（specimen/isolate/library/run）。

### 代码质量与边界加固批次（任务恢复/取消、Web 安全、连接生命周期、契约收口）

- **任务引擎正确性（P0）**：
  - `reconcile_stuck_tasks` 不再把 DBOS `SUCCESS` 工作流误判为中断——`SUCCESS`
    是"已完成但未对账"的正常中间态，交由 `_reconcile_running` 按工作流载荷落
    `succeeded`/`awaiting_approval`/`failed`；仅 `ERROR`/`CANCELLED` 记为
    `interrupted`。修复服务重启时机窗口内已完成任务被篡改为 `failed` 并绕过
    审批门的问题。
  - `resume()` 按存储的 `task_type` 分发工作流（与 `submit()` 共用
    TaskType→workflow 表），不再硬编码 `analyze_workflow`——`curate`/`mine`/
    `write`/`research` 任务恢复不再串错工作流。
  - 取消改为进程组定向终止：`WorkflowRunner.run()` 以 `start_new_session=True`
    起独立进程组，取消时按 `runs/{task_id}` 定位目标 snakemake 的 PID/PGID，
    `SIGTERM` → 宽限 → 同组 `SIGKILL`；与调用方同组的遗留进程降级为
    PID+子孙树处理。移除对 `bakta`/`diamond`/`emapper.py`/`gmlst` 的全局
    `pgrep -x` 按名强杀——并发任务与同机外部生信作业不再被误杀。
  - `resolve_task_id` 前缀校验小写十六进制，`%`/`_` 不再触发 LIKE 通配。
- **Web/MCP 安全边界（P1）**：
  - `[[web.agent_embed]]` URL 改用 `urlsplit` 校验：仅 http/https +
    回环主机 + 无凭据，非法/越界端口在配置加载期拒绝；CSP `frame-src`
    收 `scheme://host[:port]` 纯 origin（此前查询串里的 token 会泄露进
    响应头，且 `;` 可注入 CSP 指令）；合法 IPv6 `[::1]` 不再被误拒。
  - 样本报告的 prelim/重渲染分支与最终分支统一走同一出口：sandbox CSP +
    `frame-ancestors 'self'` + `X-Frame-Options: SAMEORIGIN` + 主题注入 +
    非 embed 重定向，prelim iframe 不再被浏览器默认 DENY 拦截。
  - `/research` 同源可嵌策略并入纯 ASGI `SecurityHeadersMiddleware`
    （`sameorigin_prefixes`），移除最外层 `BaseHTTPMiddleware`——SSE 等
    长连接不再被包两层；`/gvixb` 不在 iframe 使用，移出白名单。
  - Bearer/CSRF/会话比较统一为共享 `consteq`：线字节对 UTF-8 编码期望
    常量时间比较，非 ASCII 头部不再 `UnicodeDecodeError`/`TypeError` → 500。
  - `markdown.py` 拒绝 `//host` 协议相对链接；`http(s)`/`mailto:`/`#`/站内
    相对路径不变。
  - MCP `DEFAULT_PROFILE` 惰性求值（运行时读取当前 debug/home 配置，测试
    monkeypatch 仍生效）；技能资源改用实例 `engine.home` 而非导入期
    `BACMAP_HOME`。
- **资源与架构契约（P2）**：
  - `DbosTaskEngine`/`KnowledgeStore` 的 `_conn` 改为真正关闭连接的
    contextmanager（`timeout=30`）；`runs.py`/`recovery.py`/`migrations.py`/
    `cli/ops.py` 统一 `contextlib.closing`——SSE 轮询等长连接不再泄漏
    SQLite 句柄；`reconcile_stuck_tasks` 读取异常与"工作流缺失"分路径，
    sqlite 读错不再被记为 interrupted。
  - `genome_object_service` 文件库只走编号迁移（不再每实例重复执行 DDL），
    `:memory:` 例外按迁移语句顺序直建；`strain_index` 删除重复 `_DDL`，
    upsert 主行与 AMR 行纳入同一事务。
  - import-linter 新增 `bacmap.research` 层契约（不得依赖 agent/tasks/
    application/interfaces），source 清单补齐既有遗漏子包；新增全仓 AST
    白名单测试兜底"LLM 仅 agent.llm、DBOS 仅 tasks.engine、MCP 仅
    interfaces.mcp/store.knowledge/agent.llm"，新模块漏检不再静默放行。
  - LLM 路由失败关闭：`LlmConfig.resolve` 隐式回退跳过 cloud 端点——
    `[llm.routing]` 未点名的 purpose 宁可返回 None（上层降级），不再把
    数据静默发给云端点（ADR-16 面：漏配即数据出境事故）；显式路由的
    云端点仍正常过 DataPolicy。`structured()` 对 TypeError/AttributeError/
    KeyError/NameError 等编程错误立即失败（重试无意义），瞬时错误保留
    MAX_RETRIES 重试。
- **前端契约对齐（P2）**：
  - `Capabilities` 类型补 `agent_embeds`，移除 `AppShell`/`AgentEmbedView`
    的 `as unknown as` 双断言；`TaskState` 增加 `paused`，任务详情页
    新增暂停/恢复操作，仪表盘状态环图计入 paused。
  - `/api/v1/capabilities` 的 `plannable_task_types` 由
    `["analyze","curate"]` 修正为与 `PlannableTask`/MCP 一致的
    `["analyze","curate","mine","write","research"]`。
  - `LegacyEmbedView` iframe 路由参数 `encodeURIComponent` 编码，注释
    与实际 sandbox 声明对齐。
- **健壮性（P3）**：
  - `standardized_mean_difference` 要求每组 ≥2 个观测（单样本 `ddof=1`
    除零不再产 NaN）。
  - `results_layout` gzip/gunzip 写临时文件后 `os.replace`，别名软链改
    同目录临时链接原子切换；`expand_run_artifacts` 只解压压缩冷目录与
    明确的 quast/annotation `.json.gz`，不再递归误解压原生 `.gz`。
- **测试**：新增 SUCCESS 恢复、进程组定向杀、resume 类型分发、URL 绕过、
  `//` 链接、AST 边界、云端点不回退、SMD 边界、前缀校验等回归用例，
  测试基线 2120 → 2138 passed；
  文档（api/interfaces/mcp 双语）与冻结文档修订记录同步。

### VPA 毒力标记回退 VFDB 筛查（vpa_vf 库缺失时，过渡措施）

- **背景**：gspec 官方目录当前没有 `vpa_vf` 库；**新版 gspec 将提供该库**，
  届时自动走主路径，此回退不再触发。
- gspec 库筛查无 `vpa_vf` 命中时，`steps.vpa_virulence`（tdh/trh/tlh）回退到
  同一运行的 VFDB screen 命中（实测 100% identity），避免"有结果却不显示"；
  溯源写 `database: vfdb`。`virulence_marks` 抽取为
  `virulence_marks_from_genes` 供两处复用。

### 部署本地配置覆盖 config.local.yaml（修复注释库路径被重部署清空）

- **现象**：`24VPA0275` 的运行在 `bakta_annotate` 失败，
  `Bakta database not found: $BACMAP_HOME/refs/bakta/db-light`；而分型/AMR/QUAST
  等前置结果都已产出（物种 *V. parahaemolyticus*、ST3、`blaCARB-22`/`tet(35)`）。
- **根因**：`deploy()` 在包内容变化时 rmtree 部署目录后重拷模板，只保留
  `config/samples.tsv` 与 `.snakemake`；部署侧对 `config/config.yaml` 的修改
  （Bakta/eggNOG 库路径）被静默清空，注释因此退回默认库路径。
- **修复**：模板新增 `config/config.local.yaml`（占位 `{}`）；Snakefile 在主配置
  之后叠加它（Snakemake 深合并，后者覆盖前者）；`deploy()` 将其加入保留清单，
  升级重部署不再丢部署侧设置。
- **测试**：`tests/unit/test_deploy_local_config.py`（保留性、模板占位、加载顺序）。

### cgMLST / tgMLST 结果统一为 JSON

- **产物**：`typing_cgmlst_batch` 改用 `gmlst typing cgmlst --format json`，
  批量合并产物为 `cgmlst/.batch/<scheme>/cgmlst_combined.json`；拆分规则写
  `typing/cgmlst.json`（逐样本 `gmlst-typing-v1`）。`typing_tgmlst` 同样输出
  `typing/tgmlst.json`。失败/无方案写同构占位 JSON（`FAILED`/`NO_SCHEME`）。
- **队列**：`cgmlst_cohort_profiles` 从逐样本 JSON 读取并派生合并
  `cgmlst_profiles.tsv` 仅供 `gmlst visual matrix/mst` 使用（外部工具输入）；
  距离矩阵/MST/summary 结果仍为 JSON。
- **解析**：`parse_cgmlst_profiles/profile` 接受原生 JSON（dict 或文本）与旧
  TSV（参考库 `reference_profiles.tsv` 与旧运行目录继续可用）；按
  `call_type`/`allele_ids` 分类 exact/novel/partial/missing/ambiguous。
  入库、报告、服务与 CLI 目标路径统一为 `cgmlst.json`（旧 `cgmlst.tsv` 回退）。
- 文档：结果目录布局标注 mlst/cgmlst/tgmlst JSON。

### eggNOG 默认档位改为 fast

- `workflow/config/config.yaml` 的 `tools.annotation.eggnog.sensmode` 默认值
  `mid-sensitive` → `fast`（`iterate: false` 不变）。
- 依据（同株、同 12 线程、4.5k 蛋白）：`fast` 99 s vs `mid-sensitive` 3,151 s
  （约 32 倍）；注释量 4,290 vs 4,342（−1.2%），共有条目的 COG 类别一致率
  100%（4,289/4,290）。cohort 筛查用 fast；追远源同源/新功能再上调档位。
- 安装文档（中/英）同步实测口径，并写明如何改回 `mid-sensitive`/`sensitive`。
- 运维提醒：deploy() 在包内容变化时会重写部署副本的 `config/config.yaml`，
  部署本地设置（Bakta/eggNOG 库路径）需重新填写；本次已重新部署并回填。

### 修复运行记录耗时恒为 0、任务终态延迟落库

- **根因 1（运行记录时间）**：`runs.create_run` 在管线跑完之后才被调用，
  `started_at` 由 `default_factory` 取"登记此刻"，`finished_at` 紧接着写入，
  于是每轮运行耗时恒为几十毫秒（实测 `058bbbde…` 37 ms、`34a14fef…` 34 ms，
  真实耗时分别是 4 min 33 s、2 h 02 min）。
  现在 `_step_run` 在 step 内记录真实执行区间（DBOS 记忆化，重放安全），
  经 `params["_run_times"]` 传入 `_step_create_run`；`create_run` 新增
  `started_at`/`finished_at` 入参并落库，缺失时退回提交时间。step 签名保持
  单参，测试 monkeypatch 契约不变。
- **根因 2（终态延迟）**：任务终态只在 `DbosTaskEngine.status()` 被读取时才对账
  写入——工作流 00:26:34 已 SUCCESS，`tasks.sqlite` 直到 06:21 有人打开界面
  才变 succeeded，运行记录因此显示错误的结束时间。新增 `mark_task_terminal`
  + `_step_mark_terminal`：工作流结束（含输入登记失败、目录无样本、snakemake
  失败等早退路径）时条件写终态并记 `task.state` 事件；`status()` 对账保留为
  崩溃/恢复兜底，条件更新保证终态不被降级。
- **测试**：新增 `tests/unit/test_run_record_times.py`（7 项：真实区间落库、
  缺省回退、终态写入/幂等/失败消息）；`test_tasks_engine`、`test_gom_ingest`、
  `test_mcp_interface`、`test_record_tasks`、`test_workflow_fasta_entry` 全绿。
- 注意：`submitted_at` 只注入 analyze 任务参数——record 等任务对 params 做
  `extra="forbid"` 严格校验，不能夹带额外字段。

### MLST 结果统一为 JSON（typing/mlst.json）

- **产物**：`typing_mlst` 规则改用 `gmlst typing mlst --format json`，输出
  `typing/mlst.json`（`gmlst-typing-v1` schema，含 scheme/ST/得分/等位基因调用
  与状态）；失败/无方案时写同构占位 JSON（`status=FAILED`/`NO_SCHEME`），
  不再输出 TSV。与 gspec screen/typing 的 JSON 结果布局一致——机器读 JSON，
  人读表格由报告/CLI 从 JSON 渲染。
- **消费侧**：`parse_mlst` 同时接受归一 dict、gmlst 原生 JSON 与旧 TSV 文本
  （旧运行目录兼容）；`collect_summary` 内嵌归一结构（st/scheme/alleles，
  含 score/status 时保留）；视图/报告/校验/GOM payload 统一走该解析。
  校验器改为从顶层 `scheme` 取方案名（旧 TSV 的 alleles 内嵌仍兼容）。
- 文档：结果目录布局标注 `typing/mlst.json`。

### Web 控制台 DNS rebinding 防护（安全）

- `create_app` 在任何模式下挂 `HostAllowlistMiddleware`：`Host` 只接受回环名、绑定地址
  （通配绑定时为本机主机名）与 `BACMAP_WEB_ALLOWED_HOSTS`，否则 `400`——此前无令牌的
  回环控制台可被 DNS rebinding 网页读取全部数据并提交/审批任务。`*` 仅在启用鉴权时生效。
- `verify_csrf` 在无鉴权时不再一律放行：拒绝浏览器跨站请求（`Sec-Fetch-Site`、外站或
  `null` Origin/Referer 且无 `X-CSRF-Token` 头）。CLI/脚本（无这些头）不受影响。

### 修复 Bakta v6 schema 变更导致特征计数为 0

- **根因**：`core/annotation_parse.py` 从 Bakta JSON 的 `stats` 取
  rRNA/tRNA/tmRNA/ncRNA/CRISPR/sORF/pseudogene 计数与 `coding_density`；
  Bakta v6 的 `stats` 只剩 `size/gc/n_ratio/n50/n90/coding_ratio`——报告
  「Bakta 特征计数」因此全为 0、`coding_density` 为 null。
- **修复**：v6 布局下按 `features[].type` 统计（`ncrna-region` 不计入 ncRNA），
  假基因按 `features[].pseudogene` 标记计数，`coding_density` 取
  `coding_ratio × 100`；v5 的 `stats` 计数保持优先（旧运行目录不受影响）。
- **回归**：对现有 20 个 run 的 Bakta v6 JSON 全量重算——tRNA 79–87、
  rRNA 11–16、CRISPR 0–4、pseudogenes 3–11、coding_density 87–88%，
  与报告预期一致。新增 v6/v5 两个单测。
- 注意：已生成的 `annotation.json`/summary 里存的是旧值，需要 expand 冷产物后
  重跑注释汇总才会刷新（方法见报告相关文档）。

### 守护进程健壮性（承接 stop/restart）

- **启动握手**：`start web -D` / `restart` 的父进程等待子进程引擎初始化完成，
  失败时打印日志末尾并以非 0 退出（此前 DBOS 初始化失败也返回 0，只留日志）。
- **pidfile 丢失兜底**：按 `/proc` 识别同一 BACMAP_HOME 的守护进程（含
  `restart` 派生的），`stop` 可停止、`start` 会给出明确指引而不是再起第二个实例；
  启动前增加端口占用守卫。
- **DBOS 系统库半迁移自愈**：迁移中途 I/O 失败会留下"表已建、版本未记录"的库，
  重试永久失败；启动时检测该签名并隔离为 `dbos.sqlite.corrupt-<ts>` 后重建
  （tasks.sqlite 与结果目录不受影响）。

### `bacmap stop` / `bacmap restart`（后台 Web 守护进程生命周期）

- **新增顶层命令**：`bacmap stop [web]` 优雅停止 `start web -D` 守护进程
  （SIGTERM → `--timeout` 后 SIGKILL；幂等，未运行/陈旧 PID 文件也返回 0 并清理）；
  `bacmap restart [web]` 停止后按上次启动参数重新拉起。
- **启动参数持久化**：守护启动时记录 `$BACMAP_HOME/web.daemon.json`
  （host/port/token_env），`restart` 直接复用，端口与令牌环境变量无需重输；
  `--host/--port/--token-env` 可覆盖。
- **僵尸 PID 视为已死**：`_pid_alive` 读 `/proc/<pid>/stat` 排除僵尸态，
  避免崩溃残留的 PID 文件挡住启动/停止判定。
- 文档：CLI 参考、界面指南与 README 双语同步（原“用 kill 停止”的手工说明替换为命令）。

### 报告 QUAST 组装质控可视化（v1.10.25 模板 content=8）

- **指标卡 + 图表替代原始 TSV 文本块**：组装质控一节渲染为 8 张关键指标卡
  （总长度 / contigs / 最大 contig / N50 / N90 / auN / GC / N's per 100 kbp，带
  L50/L90 与阈值计数提示）、「组装连续性」条形图（最大 contig、auN、N50、N90
  占总长度的比例）与「片段化剖面」（≥0/1k/5k/10k/25k/50k bp 各阈值的 contig
  数与长度占比）；原始 QUAST 表折叠保留供溯源。纯 CSS 实现，符合报告沙箱
  CSP（禁脚本）；两种文本布局（纵向 report.tsv / 横向 transposed_report.tsv）
  均可解析。
- **模板版本标记 7 → 8**：旧报告首次访问自动重渲染（`_REPORT_MARKER`）。
- 文档：`docs/guide/results(.zh).md` 报告一节同步。

### gside 0.2.4（依赖升级）

- `pixi.toml`：`gside ==0.2.3` → `==0.2.4`。gmlst 0.6.1 / gseek 0.10.5 已是 PyPI 最新；
  gspec 走本地路径依赖（`../gspec`，领先 PyPI 0.10.2），无需动作。
- **复核（ADR-20 升级清单：CLI 签名 + 解析器 + 冒烟）**：`gside scan <contigs> --mode`
  签名不变；0.2.4 把模式名归一为 canonical（`panel`→`ani`、`mash_refseq`→`mash`），
  legacy 名仍被归一接受——`gside_species.py` 适配器发送的 legacy 名与解析的 JSON
  契约（顶层 `tool/version/verdict/methods`，`methods.marker.*`、
  `verdict.{species,confidence,basis}`）逐字段核对不变；`verdict.basis` 值改为
  canonical 名，仅影响展示拼接（`method` 字段），无键名分支。数据库目录布局重组
  与 `db list/status` JSON 变更不影响 bacmap（`bio_db_*` 尚未实现，无调用方）。
- **冒烟**：微型 FASTA 实跑 `gside scan --mode marker`（无库环境）——exit 0、
  JSON 顶层键与 `verdict.basis=['marker']` 如期；legacy `-m panel` / `-m mash_refseq`
  均归一通过；`gside_species.py` 适配器按"全档无 verdict → Unknown + 诊断"路径
  正常降级。测试基线不变。

## [0.1.7] - 2026-11-12

### 沙门菌血清型迁移到 gspec sen_sero_sistr（SISTR 退役）

- **pathogens.yaml**：SAL `serotype_engine: sistr` → `gspec_screens: [sen_sero_sistr]`——
  血清型由 gspec sen_sero_sistr 库（serotype/2 schema）承担，与志贺 shi_sero/
  大肠 ecoh/弧菌 vpa_ok 同一通用 gspec_typing 通道。SISTR CLI 规则保留但
  不再对沙门菌生效。实测 26SAL0501 → Indiana。
- **pixi.toml**：`gspec` 从 `==0.10.2`（PyPI）改为 `{ path = "../gspec" }`
  （本地 0.10.3，含 serotype/2 支持；等 PyPI 发版后改回版本钉）。
- **collect_summary**：新增沙门菌 gspec 血清型读取段；无 SISTR 输入时不再报
  not_applicable。样本列表流式兼容（prelim 回退）与 SPA `<base href>` 修复。

### bug 修复：iframe 高度 / 报告按钮缺失 / 别名自愈 / status() 列缺失

- **iframe 塌缩**：智能体内嵌与旧工具嵌入页改 `height: max(720px, calc(100vh - 210px))`
  （低矮容器如 DSH 侧栏下 100vh 会塌缩，固定地板兜底；报告 iframe 已有 760px 地板）。
- **"完整报告"按钮缺失**：按钮此前依赖 HTML 已存在——被中断批次的样本
  （ECO/SAL 群，prelim 抢占别名后中断、无最终 HTML）永远看不到按钮。
  改为"有 summary 即可进"（最终 HTML 缺失时路由按需重渲染，只有 prelim
  summary 时按需生成 prelim 报告）；报告路由优先最终 summary 重渲染再落回 prelim。
- **别名自愈 `repair_flat_aliases`**（启动恢复第三步）：别名指向的 run 缺
  最终报告且存在含报告的更完整 run 时重指（实测 26OTH0027 从残缺 1719d5c3
  → 完整 52a21bfc）。
- **`status()` IndexError**：debug 自动审批分支的 SELECT 缺 `current_step` 列。
- **test_tasks_openpath 环境免疫**：debug 下审批门自动通过——引用门测试的
  REJECT 断言随本地配置漂移；autouse fixture 钉死（同 test_web_* 三件套）。

### 控制台内嵌智能体对话（DSH / Hermes / opencode）

- **单窗口工作流**：`config.toml` 的 `[[web.agent_embed]]` 声明本机智能体
  web UI（回环地址 only，ADR-16；云托管前端不可嵌入），控制台侧边栏出现
  "智能体对话"分组，`/agent/:idx` 以 iframe 内嵌。实测三端：DSH（3080，
  browser-trust token 需写进 URL）、Hermes Dashboard（56791）、opencode
  serve（49374）——三者均未设 frame 拦截头，直接可嵌。Pi 为 TUI 无 web 面，
  暂不可嵌。
- **CSP 精确放行**：配置 origin 注入 `frame-src`（default-src 'self' 会拦
  跨源 iframe）；`SecurityHeadersMiddleware` 参数化（MCP HTTP 侧不受影响）。
- **鉴权测试环境免疫**（三个文件）：开发机 `[debug] enabled` 下 Web 免
  鉴权——test_web_interface / test_web_api / test_web_auth 增加 autouse
  fixture 钉死 debug_mode，防止 401/CSRF 断言随本地配置漂移。
- gmlst **最小生成树已由 gvixb 接入**（`/gvixb/runs/{run_id}/mst/{group}`，
  3D 渲染 `cgmlst/<group>/mst_payload.json`）——跑一次含 cgmlst 队列的
  analyze 后即可点亮。

### 研究工作台主题贯通（嵌入页三态跟随）

### 研究工作台主题贯通（嵌入页三态跟随）

- **为什么是独立页**：研究工作台是 Jinja 时代的服务端渲染表单流（study/
  cohort/claim/实验/打包，CSRF+POST 闭环），早于 Vue 控制台重设计；完整
  Vue 化（10+ 表单流）为后续路线图，当前经 LegacyEmbedView 沙箱嵌入。
- **主题打通**：legacy `static/css/app.css` 为变量驱动（225 处 var()）——
  新增 `html[data-theme="light"|"gray"]` 令牌覆盖（与控制台 tokens 逐值
  镜像，gray 含网格纸背景）；`base.html` 引入外置同源 `theme-sync.js`
  （内联脚本会被 CSP `script-src 'self'` 拦截）从**同源共享 localStorage**
  读取 `bacmap-theme`；嵌入 iframe 补 `allow-scripts` 并按主题 key 化
  （切换主题即重载跟随）。Playwright 三态实测：gray=#deded8 /
  light=#f9fafb / dark=#08090a。
- **鉴权测试环境免疫**：开发机开 `[debug] enabled`（D4 调试）时 Web 免
  鉴权——`test_web_interface` 增加 autouse fixture 钉死 debug_mode，
  防止 401 断言随本地配置漂移（gvixb 合入后的唯一失败项即此因，非 gvixb）。

### gvixb 3D 可视化集成

- **结果启动的 3D 视图**：从控制台样本/运行/GOM 页面打开线性组装图、Bakta/eggNOG
  注释圈图、SNP/cgMLST 进化树与 gmlst 原始 MST（`/gvixb/...` 结果页 + three.js 本地
  静态资源，零外联）。
- **只读适配器** `interfaces/gvixb.py`：按 run 物理目录读真实产物，任务未成功不暴露
  入口；固定文件白名单 + 符号链接越界拒绝；样本"最新结果"入口是独立标注的 latest
  scope，不复用历史运行接口。
- **当前产物布局适配**：菌株名产物（`{sample}.fasta`、`{sample}.gff3`、
  `{sample}.emapper.annotations`）优先，旧命名回退；v1.10.20 冷产物压缩（注释目录
  `.gz`）透明解压；AMR/VFDB 坐标来自 gspec screen JSON（旧 abricate TSV 回退）。
- **API**：`/api/v1/gvixb/runs/{run_id}/manifest` 等 7 个只读端点；样本/运行/GOM
  详情端点附 `gvixb` / `gvixb_views` 入口字段供控制台渲染。

### 流式两阶段分析（prelim 先行，注释垫底）

- **管线顺序澄清**：DAG 由 bacmap 固定（rules/*.smk 声明式依赖），LLM 不参与排程。
- **两阶段执行**：引擎先跑 prelim 目标（物种/MLST/血清型/AMR/质粒——分钟级，
  实测 ~4 分钟出首屏）→ 产出 `<sample>_summary.prelim.json` + 建立扁平别名 →
  web 即可查看初步报告（按需生成 `_report.prelim.html`，标注"注释进行中"）；
  再跑最终目标（QUAST/Bakta/eggNOG 自然垫底）→ 完整 summary/报告自动升级。
- **collect_summary** 适配无注释输入（prelim 标记 + annotation.status=pending）；
  **sample_detail** 最终缺失回退 prelim（digest.prelim 供前端提示）；
  报告路由 prelim 回退 + 幂等缓存；前端"完整报告"页签接受 prelim 并带徽标。
- 重试逻辑抽取 `_run_targets_with_retry`（两阶段共用，含陈旧锁自愈）。
- 实测：14:01 提交 → 14:05 首屏可见 → 14:24 完整报告（succeeded，26MB 压缩）。

### 中断任务自动恢复 + 用户暂停/恢复

- **根因**：DBOS 恢复线程按 `application_version` 过滤 PENDING 工作流——
  断电重启叠加代码升级后版本哈希漂移，旧版本中断工作流成为**永久孤儿**
  （任务行 running、无进程执行，实测）。修复：`_runtime` 启动后经
  `recovery.py` ①收养旧版本本地 PENDING 工作流（改版本号 + 主动触发恢复，
  步骤输入为 JSON 标量跨版本安全）②对账卡死任务行（running × 工作流终态/
  缺失 → failed，提示 resume）。**实战验证**：重启 web 后孤儿任务
  3777ad63 的 snakemake 自动在同一 run 目录续跑（已完成规则跳过）。
- **用户暂停/恢复**：`bacmap task pause/resume <id>` + Web API
  `POST /tasks/{id}/pause|resume`。pause 在步骤边界收场（不强杀当前
  snakemake 规则）；resume 清旧工作流后以同一 task_id 重建，
  `--rerun-incomplete` 在同一 run 目录从已完成规则继续。新增 PAUSED 任务态。
- **陈旧 snakemake 锁自愈**：SIGKILL 残留的 `.snakemake/locks` 永不自愈
  （实测恢复链路卡死于此）——锁冲突重试前探测本机无 snakemake 进程即
  清除锁并立即重试；并发 analyze 合法持锁仍走退避。
- **实战闭环**：断电中断任务 3777ad63（跨版本孤儿 × 陈旧锁双重卡死）经
  cancel → resume 重建 → 锁自愈 → 16 核续跑 → 全流程 succeeded；产物含
  菌株命名组装文件（MLST FILE=26OTH0027、ST 1025）、gspec/typing 全
  JSON、自动压缩 31MB。
- 测试基线 2038 → 2044。

### 分型产物 JSON 化 + 组装文件以菌株命名 + 防唤醒守卫

- **gspec typing screen 产物 JSON 化**：gene 库（ecoh/shi_sero/vpa_* 等）的
  screen 中间产物从 TSV 改为 `gspec/<db>_screen.json`（gspec.report/1，含
  工具版本/参数 provenance）；`gspec typing` 所需表格由 JSON 派生到临时
  文件、用完即删——结果目录不再残留机器难读的 TSV。原则：程序读 JSON，
  人读表格（报告 HTML 已是表格形态）。
- **组装文件以菌株命名**：`assembly/contigs.fasta` → `assembly/<sample>.fasta`，
  下游所有结果的 FILE 字段（MLST/amrfinder/QUAST/gspec）不再统一显示
  "contigs"。读取层双路径兼容旧 run。
- **取消防唤醒守卫**：DBOS 重启恢复会唤醒已取消的任务（实测发生过）——
  工作流入口与管线结束后查询 tasks.sqlite，cancelled/failed 即刻以
  CANCELLED 终态收场；顺带修复守卫插入时损坏的 `@DBOS.workflow()` 装饰器
  （曾致 analyze 工作流注册失败）。
- **CONCRETE 输入框走查修复**：静息态黑框 → 暖灰细线（悬停加深，黑框+
  硬阴影保留为焦点签名态）；聚焦三重黑环（全局 outline 与控件焦点态叠加）
  消除；检索页 meta-grid 黑色网格线移除（`:has(.meta-item)` 限定数据格场景）。
- 崩溃恢复实证：SIGKILL 全进程树后重启，任务自动从断点续跑（步骤级 +
  规则级双断点）；旧中断批次同样被唤醒（已按需取消）。

### 沙门菌 MLST 方案错配修复（数据完整性 P0）

- **错误**：`pathogens.yaml` 沙门菌 `mlst_scheme: salmonella_2`——该方案实为
  cgMLST（2750 位点，pubmlst），套在 7 基因 MLST 步骤上导致 **ST 全部 N/A**
  （旧 run 1719d5c3 的 20 株沙门样本全部污染）。正确方案为 `senterica_1`
  （Achtman 7 基因，enterobase）。
- **修复**：改为 `senterica_1` 并下载安装；真实样本验证 26SAL0518 →
  **ST 8334**（aroC 173/dnaN 788/hemD 125/hisD 206/purE 40/sucA 174/thrA 165）。
- **防再犯守卫**（`test_pathogen_scheme_types.py`）：从 gmlst 方案目录读取类型，
  断言所有物种 `mlst_scheme` 类型=mlst 且 7 位点、`cgmlst_scheme` 类型=cgmlst；
  回归锁死沙门=senterica_1。全物种核验通过（志贺/大肠 ecoli_1、弧菌
  vparahaemolyticus_1、李斯特 lmonocytogenes_1 均正确）。
- **同类全面核查**：amrfinder_organism（Salmonella/Escherichia 均合法）、
  serotype_engine（sistr/ecoh）、gspec_screens（vpa_*/shi_sero/eco_*/lmo_sero
  均已安装）、snp_group 参考组均无错配。
- 旧 run 数据不可变保留；重跑沙门批次即可获得正确 MLST。

### run 冷产物自动压缩

- **动机**：单株 analyze 结果 ~89MB，其中 ~85MB 是 Bakta 导出（embl 14M + gbff 13M +
  gff3/ffn/fna/faa）、合并 annotation.json（12M）与 eggNOG 中间表（6.8M）——运行期
  消费后 Web/报告/GOM 路径不再读取。
- **方案**：`analyze` 收尾新增 `_step_compact`：冷产物 gzip（实测 89MB → 26MB，压掉
  ~70%）；热路径（summary.json、gspec/*.json、报告 HTML、MLST、QUAST 表、contigs）
  保持明文。幂等。CLI：`bacmap run compact/expand <run_id>`（存量 run 补压/恢复）。

### figures4papers 作图技能（部署期安装）

- `scripts/install_figure_skill.py`：把 figures4papers 的 scientific-figure-making
  技能（CC BY-NC 4.0，pin commit）装到 `$BACMAP_HOME/skills/figure-maker/`。
  MCP 以 `skill://bacmap/figure-maker/**` 发布（SKILL.md + api/patterns/tutorials
  参考），writer/miner 说明书指引模型按其出版级样式作图。**仓库不内嵌上游内容**
  （许可不兼容，部署期下载；限非商业场景）。

### 研究工具页纳入控制台（消除孤立页）

- 旧 Jinja 研究工具（高级工作台 / 系统发育 BEAST 规格 / Logistic / Study 打包与
  操作台）经新增 `LegacyEmbedView` 以沙箱 iframe 嵌入控制台外壳；ResearchView 的
  三个跳出链接改为站内路由。`/research` 前缀响应放宽为 `frame-ancestors 'self'`
  （外站仍不可嵌，与样本报告策略一致）。

### 输入登记符号链接误判修复

- **假碰撞根因**：`shigapass_run/26OTH0027.fasta -> ../26OTH0027.fna` 这类外部工具
  留下的符号链接被递归扫描当成独立输入；复合校验和含文件名，同一物理文件的两个
  名字必然"不同"→ 误报 `dataset id collision`（且 `new_path` 显示 resolve 后
  路径，与 existing path 相同，极具迷惑性）。**修复**：① `scan_fasta_dir` 按
  `resolve()` 去重，每个物理文件只登记一次；② `_guard_collision` 兜底——新文件
  resolve 后与登记路径同一物理文件即幂等放行。真实数据目录复验：24 株全部
  幂等复用、零冲突。同一基因组多次分析的既有语义（`--samples` 复用）不受影响。

### 仪表盘一行三栏布局（CONCRETE 优化）

- **AMRFinderPlus 数据库升级 2026-08-07.1 → 2026-10-29.1**（NCBI 最新）：
  下载到 `$BACMAP_HOME/data/db/amrfinderplus/2026-10-29.1`（实体目录，不再依赖
  mamba 环境的符号链接；pixi 环境内存放会在环境重建时丢失）；工作流规则按
  sorted-latest 自动选用新版本，Bakta db6 的 `amrfinderplus-db/latest` 已重新
  指向。软件端 4.2.7 已是 bioconda 最新。
- **eggnog-mapper 2.1.13 升级受阻记录**：bioconda 的 2.1.13–2.1.15 构建均要求
  python <3.12，与 bacmap 的 3.12 冲突，无法经 conda 解出；2.1.12 为当前可解
  最高版本（约束收紧为 `>=2.1.12,<2.1.13` 并注明原因，防误升破坏环境）。
  2.1.13 对 bacmap 无功能差异（DB 同为 5.0.2、diamond 接口不变）。
- "最近 7 天任务 / 任务状态分布 / 最近任务"三个面板合并为一行（5:4:7 三栏、
  等高对齐；≤1180px 降为两栏 + 最近任务独占一行，≤760px 单栏堆叠）。
- "最近任务"改为分页（每页 5 条，上一页/下一页 + 页码指示），任务 ID 下附
  创建时间，表格改紧凑行高。
- 数据库概览扩展为 9 张可点击导航卡（新增"计划"、研究子计数、化验覆盖菌株数），
  悬停显示箭头直达对应页面（菌株/样本/GOM/研究/计划/知识库/运行/记录）。

### gspec screen 改为 JSON 主输出 + vpara 残留清理

- **merge_annotation SyntaxError 修复**：`merge_annotation.py` 顶部的
  `from __future__ import annotations` 与 Snakemake `script:` 指令的 preamble
  注入冲突（preamble 拼在文件最前 → `__future__` 不再是首条语句 → 编译期
  SyntaxError，无 traceback、极难定位）。该雷自 v1.10.14 注释落地即潜伏，
  首次启用注释时引爆。已移除该行并新增回归测试锁定所有 `script:` 指令
  脚本禁止 `from __future__ import`（`test_workflow_script_future.py`）。
- **注释全链路实测（16 核）**：Bakta full ~8 分钟 + eggNOG mid-sensitive
  ~3.5 分钟 + gspec screens 秒级 + merge/summary 2.6 秒 ≈ **12.5 分钟/基因组**，
  注释率 97.65%（4502 CDS），COG 全 20 类、GO 5412、KEGG KO 3367、Pfam 2874。
- **JSON 主输出**：card / vfdb / plasmidfinder 三条 screen 规则改为
  `gspec screen -f json -o gspec/<kind>.json`（规则更名 `gspec_screen_*`），
  保留 schema / 工具版本 / 参数等 provenance；数值字段（%IDENTITY 等）恢复类型。
  新增共享解析层 `core.utils.parse_gspec_report` / `load_screen_hits`：JSON 优先、
  旧运行目录的 `amr/abricate_*.tsv` 布局自动回退（报告对历史 run 仍可重渲染）。
  collect_summary / generate_report / sample_steps 同步。
- **vpara_virulence 残留清理**（回应 run 记录“参考数据库=vpara_virulence”的错象）：
  志贺菌分析流程本身正确（gspec shi_sero）；错在部署期登记表
  `refs/manifest.json` 只有一条 v1.4.41 删规则时漏清的 `gspec:vpara_virulence`
  条目，被 ADR-18 证据链机械记入每个 run。已删除 `config.yaml databases`
  的 vpara_virulence 条目与 `refs/gspec/vpara_virulence/` 目录，并按
  `pathogens.yaml` 实际引用重建登记表（card/vfdb/plasmidfinder/shi_sero/
  eco_dec/ecoh/lmo_sero/vpa_ok/vpa_vf/vpa_pai + ncbi-amrfinderplus，
  含 sha256 与版本日期）。此后 run 记录的 ref_databases 如实反映在用库。
- **eggNOG 快速档实测**：mid-sensitive + 关闭迭代 + 8 线程下 diamond 阶段
  ~4.5 分钟/基因组（此前 sensitive+迭代 >53 分钟未完成）；Bakta full ~8 分钟。

### 注释数据库就位 + eggNOG 速度档位

- **`bacmap start web -D/--daemon`**：守护进程方式后台启动 Web 控制台（双 fork
  脱离会话）。PID 写入 `$BACMAP_HOME/web.pid`，stdout/stderr 追加到
  `$BACMAP_HOME/web.log`；已在运行（PID 存活）时拒绝二次启动，陈旧 PID 自动放行。
  停止：`kill $(cat $BACMAP_HOME/web.pid)`。默认仍为前台运行。
- **cores 修复**：`task_engine` 不再给每个任务写死 `cores=8`；缺省时引擎读部署
  `config.yaml` 的 `threads` 作为 snakemake `--cores`（16 核工作站不再被截断到 8）。
  显式传 `cores` 仍优先生效。
- **annotation 配置读取修复**：`annotation.smk` 此前在 config 顶层找 `annotation`，
  实际它嵌在 `tools:` 下——注释配置从未生效，一直靠默认值运行；现改为
  `config.tools.annotation`（与 `tools.quast` 同级同源）。
- **eggNOG 速度档位**：`annotation.smk` 的 eggnog 规则新增 `sensmode` / `iterate` /
  `usemem` 配置项（工作流 `config.yaml` 的 `tools.annotation.eggnog` 段）。默认
  `mid-sensitive` + 关闭迭代（实测 sensitive+迭代在 8 线程上仅 diamond 阶段就
  >50 分钟/基因组，不可用）；极限灵敏度可改回 `sensmode: "sensitive"` +
  `iterate: true`。`usemem: true` 让 diamond 库常驻内存。
- **线程默认 8 → 16**：匹配 16 核工作站；小机器可在 config.yaml 调回。
- **eggNOG 上游域名修复记录**：eggnog-mapper ≤2.1.13 的
  `download_eggnog_data.py` 使用已失效的 `eggnogdb.embl.de`（NXDOMAIN）；需改为
  `eggnog5.embl.de`（或用 Cloudflare 镜像 `downloads.eggnogdb.org`，速度快 ~25x）。
- **AMRFinderPlus DB 版本兼容**：amrfinder 4.2.7 要求 DB ≥ 2025-09-22.2，Bakta
  db6 自带的 2024-12-18.1 过旧会导致 Bakta AMR 专家系统失败（exit 1）；将
  `<bakta-db>/amrfinderplus-db/latest` 指向新版 DB（如 2026-08-07.1）即可修复。

### DSH 控制台嵌入修复 + 报告可视化与 AI 解读

- **DSH 挂载修复**：`tools/dsh-bacmap-console` 现在把控制台固定在 `/bacmap/console/`，
  运行时注入 `__BACMAP_MOUNT__` / `__BACMAP_ROUTER_BASE__`，并让前端 API、登录跳转、
  报告 iframe/下载与研究产物链接统一经 `appUrl()` 加挂载前缀。此前根路径 `/` 会被
  SPA 路由解析成 `/console/bacmap/console/`，导致报告 404；现在控制台与内嵌完整报告
  都能在 DSH iframe 中显示。报告页不再注入代理 shim，消除 sandbox script 报错。
- **报告可视化**：样本报告新增 KPI 摘要条、AMR 类别分布与高置信耐药基因条形图、
  VFDB 毒力基因条形图、质粒复制子表、Bakta 特征/eggNOG COG 功能分类图，以及可折叠的
  完整基因明细表。全部用 HTML/CSS 实现，适配报告的沙箱 CSP（无脚本）。
- **AI 解读章节**：`bio_verify_result` 传入 `interpretation_text` 时，NLI Reflector
  无论是否触发人审都会持久化解读文本；报告新增“AI 解读与 NLI 自检”，展示解读正文、
  矛盾率、可验证/佐证 claims 与矛盾明细。无 LLM 时只显示确定性结果，不伪造解读。
- 回归：新增 NLI 报告章节测试 1 项；测试基线 2006 → 2007。
- **文档站修复**：5 个文档文件名带隐藏换行符（`glossary.zh.md\n` 等）导致 mkdocs
  nav 找不到页面，已改名修复；补齐 glossary / accounts / gbrain / gene-investigation
  四页英文版（此前只有中文版）；tutorial 存根页删除手写语言链接（改用 i18n 插件
  顶部语言切换）。`docs-build` 现在零告警。

### gside 模式升级 + CONCRETE 灰色主题

- **gside 模式参数同步**：`gside_species.py` 接受 gside 0.2.4 的 canonical
  `marker/ani/mash/sourmash/gtdbtk/all`，兼容旧别名
  `simple/panel/skani_gtdb/mash_refseq/standard`；在 gside 0.2.3 CLI 上自动映射为
  `marker/panel/mash_refseq/sourmash/gtdbtk/all`。`species_mode` 默认改为 `marker`，
  升级阶梯加入 gtdbtk；CLI/服务层同步接受新名称。
- **CONCRETE 灰色主题**：前端新增第三套 Swiss/brutalist 灰色模板（网格纸、硬边框、
  Helvetica 大标题、等宽数据、分屏海报式仪表盘首页、三态主题菜单）；暗色与浅色保留。
  图表、主题菜单与样本 HTML 报告同步（报告支持 `?theme=gray`）。
- 宋门菌血清型暂继续使用 SISTR；gspec `sen_sero_sistr` 的 serotype/2 支持发布后再迁移。
- **报告可见性/校验修复**：样本报告统一读取 `steps.serotype.value`（gspec shi_sero/ecoh），
  Deterministic Verifier 接受非沙门菌的 `N/A` serogroup；注释关闭时不再渲染空的
  Bakta/eggNOG 章节。`BACMAP_ANNOTATION_ENABLED=0` 的禁用占位规则改为 Snakemake `run:`
  块，避免脚本注入失败；真实样本 `26OTH0027` 重新分析后报告返回 200。

### 志贺菌血清型迁移到 gspec `shi_sero`

- **SHI registry 改路由**：`core/pathogens.yaml` 从 `serotype_engine: shigatyper` 改为
  `gspec_screens: [shi_sero]`；`report_inputs` 不再请求读段级 `shigella_serotype.json`，
  assembly 直入样本也不会再把 ShigaTyper 放进 DAG。
- **gspec 直接判组装子**：`shi_sero` 是 marker-set 血清型库，`gspec_typing` 对
  `assembly/contigs.fasta` 执行 screen + typing；`collect_summary` 将
  `schemes.serotype` 归一为 `steps.serotype.value` / `steps.dec.primary_serotype`
  （方法 `gspec shi_sero`），GOM 菌株索引、前端和报告统一读取。
- **旧 gspec 数据目录修复**：`shi_sero` 在 gspec 0.10.2 之前安装的副本缺少
  `serotype.json`，会报 `TYPING_NO_SCHEME`。已备份旧库并用
  `gspec db setup -d shi_sero` 重建；升级后需确认该文件存在。
- **删除 ShigaTyper 旧路径**：移除 `shigella_serotype` 规则、
  `run_shigatyper.py`、pixi `shigatyper` 依赖及其 7 个专属测试；志贺菌血清型只保留
  gspec `shi_sero`。
- **真实数据验证**：`26OTH0027`（assembly 直入）由 `shi_sero` 判定为
  `S. flexneri 3a`；失败任务中的 `PosixPath / float` 不再出现。
- 回归：新增 gspec shi_sero 适配 3 项、collect_summary 1 项、strain_index 1 项、
  sample_summary 1 项、FASTA DAG 1 项；删除 8 个 ShigaTyper 专属测试，净基线
  2002 → 2001（2009 → 2001）。

### 细菌基因组注释（QUAST → Bakta → eggNOG-mapper）

- **`workflow/rules/annotation.smk` 替换占位实现**：组装后先跑 QUAST
  （`assembly/qc` 报告），再跑 Bakta 基因注释（JSON/GFF3/FAA/TSV）与
  eggNOG-mapper 功能分类（COG/GO/KEGG/CAZy/Pfam），合并为
  `annotation/annotation.json`。
- 新增 `core/annotation_parse.py`：Bakta stats/CDS 与 eggNOG `#query` 表解析、
  COG/GO/KEGG 计数、Bakta 特征与 eggNOG query 关联；`collect_summary.py`
  的 annotation 段增加 `status`/`bakta`/`eggnog`，并容忍无 identity 的注释特征。
- 依赖新增 `bakta >=1.12`、`eggnog-mapper >=2.1.12`（conda）与
  `quast >=5.2`（PyPI）；AMRFinderPlus 升级到 `>=4.2.7`，既作为 Bakta 1.12
  内部 AMR 专家系统依赖，也保留直接 `amrfinder` 规则用于 AMR 基因 + 点突变检出。
  gspec `ncbi` 提供同一 Reference Gene Catalog 的存在性筛查（不含点突变）；
  `abricate` 依赖移除（CARD/VFDB/PlasmidFinder 早已由 gspec screen 承担）。
  数据库不随 `pixi install` 下载，新增
  `scripts/setup_annotation_dbs.py`，默认写入 `$BACMAP_HOME/refs/`，可用
  `BACMAP_BAKTA_DB` / `BACMAP_EGGNOG_DATA_DIR` 覆盖。
- `BACMAP_ANNOTATION_ENABLED=0` 时写 `disabled` 占位，不伪造注释结果；
  ADR-20 不再等待 gspec 注释子命令（冻结文档 v1.10.14）。
- 测试基线 2006 → 2015（+9：Bakta/eggNOG 解析合并 4、collect_summary 1、
  DAG 启用/关闭 2、报告注释章节 2）。

### Web 控制台重设计（Vue 3 + Vite SPA）

- 新增 `frontend/`：Vue 3 + Vite + TypeScript 控制台，构建产物提交在
  `src/bacmap/interfaces/web/static/console/`，由 FastAPI 托管；运行期零 Node（ADR-01）。
- `/` 重定向到 `/console/`；原 Jinja 任务台保留 `/legacy`。控制台包含仪表盘
  （KPI、7 天趋势、状态环图、待审批）、任务列表/提交抽屉/详情/审批/事件时间线、
  计划确认/拒绝、样本列表/详情（基因/注释/HTML 报告）、运行记录与来源比较、
  数据记录表单、GOM 对象/版本/载荷、研究会话（统计/图/产物/证据链）与
  Study/Cohort/Plan/Claim 只读总览、系统概览、样本检索。
- 新增 `/api/v1` 端点：`POST /tasks`、`POST /tasks/{id}/approve`、
  `POST /records/{kind}`、`GET /overview`、`GET /search`、`GET /samples/{id}`；
  `GET /tasks/{id}` 返回完整元数据。任务提交者由服务端固定为 `web`，不接受客户端伪造。
- 新增 pixi `web` 环境（仅 Node，独立求解避免主环境 libzlib 冲突）与
  `web-install`/`web-build`/`web-dev` 任务；CI 增加 web job 重建产物并校验一致性。
- 视觉延续 `DESIGN.md` 暗色 Linear 风格；ECharts 按需加载，无 3D、无 CDN/webfont。
- 测试基线 2000 → 2006（+6：SPA 根重定向/静态资源、任务提交、审批校验、
  概览/检索、记录提交）。

### Web 控制台续作（样本 / GOM / 研究）

- 新增样本列表与详情页：`GET /api/v1/samples/{id}` 返回 digest、完整 steps 与
  报告就绪标记；详情页展示物种/MLST/血清型、CARD/VFDB/质粒基因、Bakta/eggNOG
  注释摘要与 QUAST 报告，并链接 HTML 报告。
- 新增 GOM 对象列表/详情：类型筛选、版本、菌株、载荷键与 JSON 载荷。
- 新增研究总览与会话详情：会话、Study/Cohort/Plan/Claim 只读表格；会话详情展示
  统计表、OR/CI/p、标准图、报告/论文 Markdown、产物列表与 ledger；支持新建会话。
- 侧栏导航增加研究、样本、GOM；高级研究工具（系统发育、logistic、对象写操作）
  仍保留旧版 `/research`。
- 测试基线 2015 → 2016（+1：样本详情 API）。

### Web 收官：全宽布局、数据库仪表盘、报告主题、旧 UI 移除

- 内容区改为 **full width**（不再居中限宽），顶部搜索框与内容右边缘对齐；仪表盘改为
  全宽纵向堆叠，不再使用双列 grid。
- 仪表盘新增数据库概览：菌株总数、GOM 对象、AMR 基因命中、样本报告、研究会话、
  知识库条目、运行记录、化验结果，以及物种/血清型/MLST/AMR Top 分布。
- 单样本 HTML 报告改为与 Web 面板一致的暗色主题（token、卡片、状态徽章、等宽读数），
  移除 emoji 标题；打印时切换为浅色。
- 新增 **浅色主题模板**（TailAdmin 风格：浅灰画布、白卡片、细边框、柔和阴影），
  顶栏太阳/月亮按钮切换，`localStorage` 持久化；图表与 HTML 报告随主题同步
  （报告支持 `?theme=light`）。
- 报告内嵌到样本详情的“完整报告”页签（沙箱 iframe），不再单独打开页面；直接访问
  `/samples/{id}/report` 会 307 回 `/console/samples/{id}?tab=report`，`?download=1`
  仍为附件。旧模板报告（无 `bacmap-report` 版本标记）首次访问时自动重渲染为暗色主题。
- 仪表盘对 `/api/v1/stats` 失败降级：任务区独立加载，数据库统计显示不可用提示而非全 0。
- 移除旧 Jinja 任务台：删除旧任务/计划/记录/运行/GOM/样本/搜索/概览模板与 HTML 路由，
  旧路径 307 到 `/console/...`；仅保留登录、样本 HTML 报告和高级研究页（Jinja）。
- 依赖升级：`gside ==0.2.3`、`gspec ==0.10.2`、`gseek ==0.10.5`、`gmlst ==0.6.1`，
  新增 `gmeta ==0.1.0`（mNGS 可选依赖）。
- 新增 `GET /api/v1/stats`；测试基线 2016 → 1995（-21：删除旧 HTML 页面/表单测试，
  API 覆盖保留），报告内嵌/主题/检索/DAG 回归净基线 2002 → 2001（删除 8 个 ShigaTyper 旧测试，新增 7 个 shi_sero/gspec 测试），v1.10.18 +5（共 2006）。

## [0.1.5] - 2026-11-09

### 长读/混合组装规则（PLAN #4）

- **新增 `workflow/rules/assembly_long.smk`**：三条组装规则，按 samples.tsv
  输入形态自动路由：
  - `assembly_flye`：纯长读组装——ONT R10.4.1 SUP → `--nano-hq`（Q20+ 默认），
    旧 R9.4 可配 `ont_mode: raw`；PacBio HiFi → `--pacbio-hifi`；
    基因组大小由 flye 2.9+ 自动估计（`genome_size` 可选配置）
  - `assembly_unicycler`：混合组装（短读骨架 + 长读补洞/桥接）
  - `assembly_trycycler`：多组装器一致性合并（高级路径）
- **samples.tsv 新增 `longread` 列**：长读 FASTQ 路径（自动检测或手动填写），
  位于 R2 与 assembly 之间；旧版表自动升级、行数据对齐
- **`_scan_unpaired_longreads`**：目录扫描时自动检测未配对且中位读长 ≥1kb
  的文件为长读（排除已配对的短读），探测平台填入 `platform` 列
- **Snakefile 路由**：`_contigs_src()` 按输入形态分派到
  shovill/flye/unicycler/直接 FASTA，下游规则无差别消费 `contigs.fasta`
- config 新增 `flye`（minlen/ont_mode/genome_size）、`unicycler`（mode）、
  `trycycler`（min_identity，百分比）参数
- **依赖**：pixi conda 新增 `flye >=2.9.5`、`unicycler >=0.5.1`；trycycler 的
  conda 包目前要求 Python <3.11（bacmap 为 3.12），未随默认环境安装，规则保留为
  需另行提供可执行文件的高级路径
- 测试基线：1989 → 2000（+11：长读检测/纯长读登记/混合自动检测/平台探测/
  向后兼容/PacBio 识别/短读不误判，以及 4 个 DAG 路由测试：flye 省略
  --genome-size、PacBio 标志、混合→unicycler、platform=trycycler 路由）

## [0.1.4] - 2026-11-09

### CLI 基础设施（PLAN #12/#13/#17/#18/#19）

- **`bacmap stats`**：全库统计汇总——任务/计划/运行/GOM/化验/知识库/研究会话/
  文件大小，`--json` 支持（PLAN #18）
- **`bacmap detect <dir>`**：FASTQ 平台探测（读长启发式：Illumina/ONT/PacBio/unclear），
  纯标准库 gzip 支持，多文件多数投票（PLAN #4）
- **`bacmap species list|resolve`**：物种注册表查询——3 字母码、显示名、gside
  标签、MLST 方案、SNP 组；按码/名称/标签过滤（PLAN #13）
- **`bacmap reference list`**：参考基因组清单与就绪状态（PLAN #19）
- **`bacmap completion bash|zsh`**：shell 补全脚本输出（PLAN #12）
- **`bacmap ops`** 命令组：doctor/backup/restore/results/events 收纳为二级命令，
  旧顶层命令保留兼容（PLAN #17）
- **plan 前缀解析**：`plan show/confirm/reject` 支持短前缀（同 task 命令）
- **sample 分页**：`sample ls --limit/--offset`（PLAN #15）

### i18n 双语言变量（PLAN #1）

- `[ui] language`（全局默认）+ `[ui] cli_language`（CLI 专用覆盖）
- 环境变量优先级：`BACMAP_CLI_LANG` > `BACMAP_LANG` > `cli_language` > `language`
- 新增 `system_language()` 函数（供 Web/TUI 使用，不读 CLI 覆盖）

### 安装与硬件需求（PLAN #2/#10）

- **`scripts/setup.sh`**：一键安装脚本（curl 可执行）——检查 pixi → 克隆 → install → doctor
- **`docs/getting-started/llm-install.md`**：LLM 可执行安装指令（贴给任意智能体即装）
- 安装文档双语增加硬件需求表：最低 8核16G / 工作站 16核64G / 服务器 64核256G
  （GTDB-Tk full-tree）+ 本地 LLM 配置（5060Ti 16G+64G / 2×DGX Spark）
- 一键安装命令写入安装文档

### 计划流程图 SVG（PLAN #3）

- `plan show --diagram out.svg`：任务流→SVG 流程图（确定性渲染、离线无依赖）
- 任务框（类型+摘要）→ 箭头 → 结尾状态节点

### 架构设计文档（PLAN #5/#8/#11/#14）

- **`docs/concepts/flexible-workflow.zh.md`**：两层弹性模型——固定层（registry 驱动
  的确定性监测流程）+ 弹性层（AI 生成临时 smk → 人审 → 沙箱执行 → 一次性归档）
- **`docs/concepts/gbrain.zh.md`**：GBrain 双核心——长期知识库 + 知识图谱
- **`docs/concepts/accounts.zh.md`**：三模式用户管理——单用户/多用户（角色+审核）/多系统（联邦）
- **`docs/guide/gene-investigation.zh.md`**：基因调查编排——六步端到端方案

### 术语表与嵌入指南（PLAN #16/#20）

- **`docs/concepts/glossary.zh.md`**：isolate/sample/task/plan/参考基因组等核心概念定义
- **agent-plans §10**：bacmap 控制台嵌入各 harness——DSH（已实现）/ Hermes（Desktop
  plugin）/ Pi（glimpseui WebView）+ 远程部署（SSH 隧道/token/VPN）

### 仓库整理

- `scripts/README.md` 更新（安装+数据准备分区）
- 参考基因组管理链、物种命名流转链写入术语表

### 下版本预告（0.2.0）

- Vue 3 + Vite SPA 前端重设计（TresJS/Three.js + ECharts + D3.js）
- flye/unicycler/trycycler smk 组装规则（长读/混合组装路径）

- 测试基线：1959 → 1989（+30：fastq_probe/species/completion/stats/plan_flow/i18n_config）

### 仓库整理（configs/、tools/、scripts/、开发文档出库）

- 配置模板集中到 `configs/`（`config.example.toml` 移入；`pyproject.toml`
  force-include 与 `bacmap config path/init` 的源码树解析路径同步，打包路径不变）。
- 新增 `tools/dsh-bacmap-console`：DSH Web 侧栏内嵌 bacmap 控制台的本地 bundle
  （`/bacmap` 前缀反向代理剥除 X-Frame-Options/CSP frame-ancestors、URL 重写、
  经 DSH 连接鉴权放行；bacmap 未运行时给出提示页）。
- 新增 `scripts/`：数据准备辅助脚本（`renamefq.py`——FASTQ 配对重命名、
  `extract_genes.sh`——GFF 基因区间提取、`json2tsv.py`——NCBI JSON 扁平化，
  含 README）；非运行时组成部分，入库前手动执行。
- 新增 `docs/tutorial/`：长教程区（mkdocs nav 新增 Tutorials 节）。首篇
  「本地 Strata + DeepSeek 后端」教程（中文全文 335 行：个人电脑量化模型部署 →
  NCBI 沙门菌 ~100 株下载 → analyze/mine/write 全流程）；配英文摘要页
  （双语制，全文以中文为权威）。
- `PLAN-agent-research.md` 移入 `dev/`（该方案 P0–P5 全部完成，转为本地归档，
  不再随仓库分发；`dev/` 按规则不入库）。

### P4 完成：高级统计外部化（ADR-22）+ 研究任务类型（ADR-23）

### Research 证据链（自 feat/agent-research-bridge 并入）

### 投稿包导出分析结果（自 feat/agent-research-bridge 并入）

- 投稿包新增 `supplementary/analyses.json` 与 `analyses.tsv`，包含 Study 下所有
  `research_analyses` 结果与 hash；manifest 增加 `analyses` 摘要列表。
- 投稿包详情页显示 Supplementary analyses 表。

### 分析结果对象化（自 feat/agent-research-bridge 并入）

- 新增 migration 10 `research_analyses`：保存 analysis_id、类型、输入路径 + SHA-256、
  params、result、`result_sha256`、作者/时间，并自动写 `ANALYSIS_OF` 证据边。
- Web stats 表单可填 Study 自动保存；phylo 页面新增“保存到 Study”；
  `/research/studies/{id}/analyses` 与 `/research/analyses/{id}` 查看历史/详情。
- CLI：`research analysis list|show|save`；stats 命令支持 `--study`。
- MCP 只读：`bacmap_research_analyses`、`bacmap_research_analysis`。
- 测试基线：1868 → 1873（1 skipped：gapit live smoke）。

### Research 证据链

- 研究对象自动写入 `evidence_edges`：cohort/plan/session/claim/experiment/checklist/package/
  request 与 study 的关系；session 的 cohort/plan 来源；experiment 与 plan 的关系。
- Edge 幂等；Study/Session 页面显示证据链表；MCP `bacmap_research_evidence` 与 CLI
  `research evidence` 可读取。

- **新增第六任务类型 `research`**（ADR-23，冻结）：类型化 `ResearchParams`
  （`analysis=session|advstats`），**仅经计划执行**（`bacmap_create_plan` → 人工
  确认 → 引擎）；`PlannableTask`/MCP `plannable_task_types`/`[plans.auto_confirm]
  task_types` 同步纳入；advstats 数据表进入计划输入指纹（确认时数据已变则冲突）。
  - `session`：从既有 run 创建确定性 AMR 关联草案（P1 薄链路，引擎内执行）；
  - `advstats`（ADR-22，冻结）：类型化 `AnalysisSpec`（方法/列名，未知字段拒绝）
    → bacmap **确定性渲染 R 脚本**（`mixed_logistic`=lme4 glmer、`iptw`=WeightIt+
    survey、`matching`=MatchIt、`survival_km`=survfit+survdiff、`cox`=coxph+cox.zph）
    → `bacmap-stats:r45` 镜像沙箱拟合（数据零拷贝只读挂载、无网络）→ 归一
    `bacmap.advstats_result/1`。脚本非 agent 编写：**计划确认即授权，无挖掘门**；
    spec/脚本/输出 SHA-256 入 research ledger。
- **新增 `research/advstats.py`**（渲染器/归一器）与 `docker/stats/r45` 构建资产
  （R 4.5 + lme4/survival/MatchIt/WeightIt/survey/jsonlite）；主环境零统计模型依赖。
- **CLI `bacmap research advstats render`**：渲染确定性 R 脚本供提交前人工审阅。
- 新增 ADR-22/ADR-23 与 v1.10.11 修订记录（中英）；AGENTS.md（六类任务）、
  research-workbench §12 / cli / mcp 双语同步。
- 真实镜像冒烟：`bacmap-stats:r45` 容器内 Cox 拟合 120 例模拟队列
  （n=120、events=71、tx HR=1.386 p=0.179、PH 全局 p=0.173），spec/script
  SHA-256 与镜像名入 ledger。
- 合并 `feat/agent-research-bridge` 增量 6 提交（见上）；跳过其内置
  IPTW/KM/matching 实现（与 ADR-22 冲突，容器外部化为唯一路径）。
- 测试基线：1908 → 1959（advstats/research 计划 + bridge 增量用例）。

### P4 第一片：样本量/把握度与外部验证（确定性）

- **`bacmap research stats power`**：两比例比较的事先样本量/把握度（正态近似，
  纯标准库 `statistics.NormalDist`，无连续性校正并如实注明）。三种输入：
  `--p1/--p2` 显式比例、`--baseline/--odds`（OR 推导暴露组比例）、`--session`
  （以既有会话观察比例为设计假设，结果标注 `design_input_from_session` 且明示
  **不是事后功效**）；给 `--n1/--n2` 则返回达到的把握度。极端比例（<0.05/>0.95）
  或每组 n<30 输出 `caution` 提示精确法。输出 `bacmap.power_two_proportions/1`。
- **`bacmap research stats validate`**：外部验证——推导队列 vs 验证队列两个 2×2
  关联的 Woolf 齐性检验（Q 统计量、χ² df=1、固定合并 OR、各队列 OR/CI 带 0.5
  校正）。文档明确"一致 ≠ 复现成功（验证队列可能把握度不足）"。
  输出 `bacmap.external_validation/1`。
- **MCP `bacmap_research_power`**（D2 只读计算）：与 CLI 同一编排（`power.compute`）
  ——数值/session 参数，无路径，数据不出站。
- STROBE 草案 item 10 note 指向 `stats power`；docs（research-workbench/cli/mcp
  双语）与 PLAN P4 同步。
- 测试基线：1886 → 1908（power 自洽/单调/换算 + session/validate 端到端 + CLI）。

### P1 收官（skills 目录约定）与 P2 B 档图片真实镜像实测

- **`bacmap agent install --with-skills` 按各 harness 实测约定直写 skills**：
  Hermes `~/.hermes/skills/<role>/SKILL.md`（项目级 `./.hermes/skills` 需先
  `hermes skills trust`）、Pi `~/.pi/agent/skills/<role>/`、OpenCode/generic 走
  跨 agent 约定 `~/.agents/skills/<role>/`；DSH/Codex 无经验证的文件系统 skills
  机制，保持 `.bacmap/skills/` 便携副本（DSH 经 MCP resources / `--inline-roles`）。
- 真机验证：用户级安装后 `hermes skills list` 枚举到全部 6 个 bacmap 角色
  （analyst/curator/epidemiologist/literature/miner/writer，source=local，enabled）。
- `HarnessSpec` 新增按 scope 的 `skills` 目录声明；doctor 沿 manifest 校验实际路径。
- **B 档图片 mine 真实镜像实测通过**（PLAN P2）：本地
  `podman --cgroup-manager=cgroupfs build -t bacmap-figures:py312`（镜像
  `e25aa46bf9e6`，matplotlib 3.10.0）→ mine 计划（driver 从 `context.json` 自动
  发现挂载的 figure_spec）→ 沙箱渲染 `figure_custom.pdf`（12,963 字节）→ 挖掘门
  人工签字 → `bacmap research figure attach` 登记完整 provenance（spec/data/code/
  output 四哈希 + `bacmap.figure_artifact/1` manifest）。`docker/figures/README.md`
  补充 rootless Podman 无 systemd 会话时的 cgroupfs 构建方法。
- **`attach` 产物质量门（PDF/PNG/SVG 校验，P2 收官）**：新增
  `research/figure_checks.py`（纯标准库）——PDF 检查文件头/页数/字体嵌入（无
  `/FontFile*` 且非 Type3 内联字形即拒；matplotlib 默认 Type3 与 fonttype 42 通过）；
  PNG 检查签名/chunk CRC/IHDR 色彩类型与 pHYs 密度（低于契约 dpi 或缺 pHYs 即拒，
  ppm 整数比较对齐 matplotlib 11811=300dpi 生态约定）；SVG 检查良构并拒绝
  DTD/ENTITY（规避 XML 实体攻击面）。被拒产物给出可操作的重导出提示；真实沙箱
  PDF/SVG 产物实证通过。
- 文档 `docs/guide/agent-plans`、`docs/guide/research-workbench` 双语同步；
  **PLAN P1/P2 全部完成**。
- 测试基线：1867 → 1886（质量门用例；四门 + docs-build 全绿）。
- 测试基线：1863 → 1867（harness skills 目录约定用例）。

### 工作流面向全病原注册表泛化与按物种校验（v1.10.10）

- **删除 `vpara.smk` 与打包私有库链路**（`build_gspec_db.py`、
  `refs/vpara_virulence.fasta`、部署期建库）：VPA 毒力标记（tdh/trh/tlh）改用官方
  gspec catalog 的 `vpa_vf` 库，O/K 血清型用 `vpa_ok`；registry VPA 默认库改为
  `[vpa_vf, vpa_ok, vpa_pai]`。种以下判定全部经 registry + 官方 gspec 库路由，
  **无逐菌专用 smk 规则与占位文件**，pipeline 面向 pathogens.yaml 全部登记病原菌。
- **删除 ECO ecoh 占位规则**：O/H 能力状态/表型统一出自 `gspec/typing.json`
  （`ecoh_serotype_summary` 归一）；VPA 血清型 unavailable 语义由 collect_summary
  按物种生成；`routing.report_inputs` 移除逐菌专用文件输入。
- **Deterministic Verifier 按物种路由**（修复非沙门菌假阴性）：MLST 期望位点取自
  gmlst TSV 的 SCHEME 列（已登记方案用其位点表；未登记方案按实际位点全量校验，
  绝不套用别种位点表——此前对 VPA 套用沙门菌位点致全 missing）；serotype 尊重
  `sistr_status=not_applicable`。
- **HTML 报告修复**：基本信息"物种判定"读 gside `species` 键（旧 `verdict` 键兼容，
  此前 VPA 显示 N/A 而 Verifier 实为通过）；Contigs 数列索引（此前显示 "DNA"）；
  MLST alleles 展示剔除 file/scheme 元列。
- **`run_gspec_typing` 对 no_scheme gene 库保留 screen 基因命中**（gspec ≥0.10 的
  screen JSON 无 genes 键，从 hits/TSV 归一）——毒力存在性判定只依赖 screen。
- 真实单株验证：VPA 组装 → ST1762、tlh⁺/tdh⁻/trh⁻（vpa_vf）、O3:KUT（vpa_ok，
  O high/K low）、报告与 Verifier 四项全过。
- 冻结设计新增 v1.10.10 修订记录；AGENTS.md 已知占位表同步。
- 测试基线：1860 → 1863。

### Hermes / DSH 真实数据端到端验证与沙箱挂载修复

- **Hermes 0.23.0 全链路实测通过**（无头 `-z`，智谱端点）：MCP 连接（29 工具）、
  `.hermes.md` 指导注入、只读 research 工具（figure_recipes 可见 forest/strobe_flow
  experimental）、analyze 计划 → 人工确认 → 8 株真实副溶血弧菌组装 `succeeded`
  （MLST ST423/1762/1784/2157/2128/2799、CARD/毒力基因谱）、结果汇总引用
  plan/task/run 标识。agent 在 cloud Profile 下自纠 D3→D2，从未自行确认计划。
- **mine 开放路径实测通过**：rootless Podman 沙箱执行 → `mine_report.json` 产出 →
  挖掘门 `awaiting_approval` → 人工签字（`task approve`）→ `succeeded`。
- **修复沙箱挂载覆盖 bug**：`mine.input_paths` 指向 `home/results`（或 `gom.sqlite`）
  时，数据集挂载与规范挂载在 `build_access` 内同 key 互相覆盖，导致容器内
  `/data/results` 缺失。现同源数据集复用规范 guest 路径并在 `context.json` 中指向
  真实可读路径；新增回归测试（tests/unit/test_datasets.py）。
- **DSH 0.2.2-rc.1 浏览器对话层实测通过**：`cordis.patch.yml` 插件合成（`--dump-config`）
  + 实例经 `pixi run` 拉起 bacmap MCP；用户 Web 会话中模型成功调用
  `bacmap_capabilities`，会话记录证实全部 29 个工具（含 research 系列）注入模型
  上下文（模型"列举不全"是回复行为，非链路问题）。文档（agent-plans 双语）改推
  `pixi run` 包装启动 MCP；§9 验证表更新并记录"仓库移动后 pixi 环境入口 shebang
  失效"的重建方法。
- 测试基线：1858 → 1860。

### 图片 recipe 第二批：builtin SVG 可执行 + 确定性渲染 + B 档模板

- **`forest` 与 `strobe_flow` recipe 从 planned 升为 experimental（builtin SVG）**：
  森林图（效应量 + 95% CI，log 轴 + OR=1 无效应虚线）与 STROBE 流程图（run 名册 →
  排除“无基因型/可用表型” → 分析 n，计数全部由 `runs.sqlite` 与 session 统计派生）。
  builtin renderer 只消费 `FigureSpec`，不回读数据库，同一 spec 恒得同一图。
- **`bacmap research figure render <session> --recipe <id>`**：用 builtin recipe 确定性
  渲染 session 图片，写出 `research/<session>/figure_<recipe>.svg`，登记 `figure`
  产物并写 `figure.rendered` ledger（recipe/renderer/output+spec hash）；拒绝 planned
  与非 builtin recipe（容器/pixi/host 仍走沙箱 + `figure attach`）。幂等可重复渲染。
- **`bacmap research figure template [--output FILE]`**：输出 B 档自定义图脚本模板
  （自包含：仅标准库 + matplotlib、不导入 bacmap、校验 `spec.style.formats` 允许的
  输出格式、打印 provenance 摘要），配合 `mine` 沙箱与 `figure attach` 使用。
- **research.sqlite 迁移 v6**：`research_artifacts` 主键从 (session_id, kind) 扩为
  (session_id, kind, path)，一个 session 可同时保留多张标准图（association_bar 与
  forest 等）；迁移前自动备份旧库。
- 投稿包按源文件名复制产物，修复同 kind 同后缀产物互相覆盖的问题。
- `heatmap`/`pca`/`volcano`/`tree_rectangular` 仍为 planned：容器 recipe 待 CI 发布
  固定镜像后启用，不假装已运行。
- 文档：`docs/guide/research-workbench`（recipe 表、figure render/template 章节）、
  `docs/reference/cli` 双语同步；`PLAN-agent-research.md` P2 勾选更新。
- 测试基线：1838 → 1858。

### Checklist 编辑与签字

- Study 页新增 STROBE checklist 编辑器：逐项 status/evidence/note、保存草稿、签字确认、
  重置；签字要求没有 `missing` 项（migration 8 `checklist_reviews`）。
- 投稿包合并编辑后的 checklist，并在 manifest 记录 `checklist_review` 状态。
- 测试基线：1852 → 1857（1 skipped：gapit live smoke）。

### Markdown 渲染与投稿包历史

- Session 页安全渲染报告/论文草案 Markdown（转义原始 HTML、限制链接协议）。
- 投稿包版本化：migration 7 `submission_packages`；Study 页/`/packages` 历史、
  详情页与 ZIP 下载；记录 package_id、label、created_at、文件数、blockers、
  manifest SHA-256。
- 测试基线：1843 → 1852（1 skipped：gapit live smoke）。

### Figure 迭代（Web）

- Session 页新增 **Figure 迭代** gallery：上传 SVG/PNG/PDF 草稿（≤10 MiB）、保存反馈、
  最终 attach 或拒绝；草稿记录 SHA-256、作者与状态（migration 6）。
- 只有 final 草稿进入投稿包；最终 attach 复用 `figure_custom` + provenance manifest。
- CLI：`research figure drafts|feedback|finalize|reject`；MCP 只读
  `bacmap_research_figure_drafts`（D2）。
- 测试基线：1838 → 1843 passed（1 skipped：gapit live smoke；当前环境已切 gspec）。

### Web Phylo / Logistic 页面

- 新增 `/research/phylo`：alignment profile → PhyloPlan → 校验 → BEAST2 XML 下载 /
  IQ-TREE 命令；支持 dates、partition 候选与可选 `beast -validate`。
- 新增 `/research/stats`：CSV/TSV 路径 + outcome/predictors → 多变量 logistic
  OR/CI/p 表格、诊断与 JSON。
- 研究首页新增两个工具入口；结果页面保留输入与隐藏 profile/plan JSON，可连续操作。
- 测试基线：1834 → 1838。

### Cohort builder（Web）

- Study 页新增 Cohort builder：从 `runs.sqlite` 选择 run/样本，复选框生成 members；
- 创建前预览重复 isolate/dataset、缺失 run、成员/去重计数；预检不通过时阻止创建；
- 支持 cohort 名称与 rules JSON；创建后回到 Study 页；
- 保留原有 members JSON 表单作为高级兜底。
- 测试基线：1831 → 1834。

### 研究请求（Agent → 人）与 Web 收件箱

- 新增 `bacmap.research_request` 草案：MCP `bacmap_research_request` 只写
  `research.sqlite`，不创建 Study/Cohort/Plan、不执行分析；`bacmap_research_requests`
  只读列出。
- Web 研究首页新增“研究请求收件箱”：人工可编辑 members/plan spec 后“确认并创建”，
  自动创建 Study → 冻结 Cohort → 冻结 Plan → 可选 session；也可拒绝并记录原因。
- CLI：`bacmap research request create|list|show|approve|reject`。
- 冻结设计新增 v1.10.9：MCP 只提议草案，执行/写对象仍由人工在 Web 确认。
- 测试基线：1824 → 1831。

### Research Web 工作台完善

- 研究首页：run 下拉选择、Study 关联、Cohort/Plan 可选绑定、研究说明；创建 session 时
  直接写入完整来源链。
- Session 页：标准图/自定义图 gallery、FigureSpec 表、自定义图 provenance（renderer/
  spec/data/code/output hash）、全部产物下载、研究说明、Study/Cohort/Plan 链接。
- Study 页：关联 session 缩略图、STROBE 草案（met/partial/missing）、投稿包查看与 ZIP
  下载。
- 新增投稿包页面与 `/package.zip`；通用 artifact 下载路由。
- 测试基线：1818 → 1824。

### 研究功能实测修正

- `bacmap research create` 支持 `--study/--cohort/--plan`，session 可绑定完整来源链；
  `figure attach` 支持 `--recipe`，agent 自定义图默认登记为 `custom`（此前会沿用
  `association_bar`，provenance 不准确）。
- 真实 Pi + Podman 研究链路通过：Study/Cohort/Plan/Claim/Experiment → G0–G3 →
  FigureSpec/recipe/draft/attach → logistic → PhyloProfile/Plan/BEAST2 XML → 投稿包。
- 测试基线：1816 → 1818。

### Podman 沙箱兼容性

- Rootless Podman 在无可用 systemd 会话时，`mine` 沙箱自动以
  `--cgroup-manager=cgroupfs` 重试一次；同时将 `USER`/`LOGNAME` 对齐到真实账户，
  修复 `$USER` 异常导致的 subuid/subgid 解析失败。真实 Pi + Podman 冒烟通过
  （mine 脚本产出 `podman_ok.txt`，挖掘门签字后任务 `succeeded`）。
- 测试基线：1812 → 1816。

### Agent 桥接与发表级图片契约（`feat/agent-research-bridge`）

#### 新增
- **`bacmap agent list|export|install|doctor`**：为用户自选的 agent harness 生成薄适配
  文件（Hermes/Pi/DSH/Codex/OpenCode/generic）。事实来源仍是 bacmap 的 MCP instructions、
  `bacmap_role_<role>` prompts 与 `skill://bacmap/<role>/SKILL.md` resources；安装文件带
  `.bacmap-agent.json` 清单与 hash，`doctor` 检测缺失、篡改与版本漂移。
- **Pi 实测修正**：`bacmap agent install --inline-skills/--inline-role` 把角色正文内联到
  指导文件；静态安装文件不再硬编码 `Profile=cloud/D1`（以运行中 server instructions 为准）。
  Pi 1.5.0 `--print` 模式不会自动注入 skills/MCP resources，内联是已验证的可用路径。
- **外部角色说明书**：`build_system_prompt(role, audience="external")` 不再把
  `role.yaml` 的内部权限字段说成强制，明确外部 agent 的实际权限由 MCP Profile 决定；
  MCP prompts 改用 external 版本。
- **发表级图片契约**：新增 `bacmap.figure_spec/1`（数据、统计量、来源 ID、样式/期刊约束）
  与 `bacmap.figure_artifact/1`（spec/data/code/output SHA-256）。会话自动保存
  `figure_spec.json`；`bacmap research figure spec|attach` 与只读 MCP 工具
  `bacmap_research_figure_spec` 暴露契约；自定义图脚本走既有 `mine` 沙箱 + 人工签字。
- **研究统计与投稿包**：`bacmap research stats logistic`（确定性 IRLS：系数、OR、95% CI、
  p 值、事件/收敛/分离诊断）与 `bacmap research package`（STROBE 草案、发表门 blocker、
  artifact 复制与 SHA-256、数据/代码可用性声明）；只读 MCP 工具
  `bacmap_research_logistic`（D3）与 `bacmap_research_reporting_checklist`（D2）。
  混合效应/IPTW/匹配/生存分析仍为后续，不允许 agent 伪造。
- **系统发育参数规划**：`bacmap research phylo profile|plan|validate|xml|iqtree`；
  `PhyloProfile` 统计 taxa/位点/缺失/可变/信息位点与日期，`PhyloPlan` 类型化模型/时钟/
  先验/链长/seed，`validate` 强制边界，`xml` 从版本化模板渲染 BEAST2 XML 并记录
  plan/XML/alignment hash；支持 HKY/GTR、+G、strict clock、constant coalescent。
  只读 MCP 工具 `bacmap_research_phylo_profile`/`bacmap_research_phylo_plan`（D3，仅
  local-trusted）。AI 负责规划，XML 由 bacmap 渲染，人确认后工作流执行。
- **图片 recipe 运行时**：recipe 声明 `builtin`/`container`/`pixi`/`host`；
  `bacmap research figure runtimes` 检查 Apptainer/Podman、pixi 或 host R/Python 是否可用。
  R/ggtree 与 matplotlib 走 `bacmap-figures:r4`/`py312` 容器，主环境不引入 R 依赖。
- **图片草稿迭代**：`bacmap research figure draft` 把中间图复制到 `research/<session>/drafts/`
  并写入 ledger（hash + note）；最终图仍用 `figure attach` 登记完整 provenance。
- **图片运行时资产**：新增 `docker/figures/py312` 与 `r4` Dockerfile（matplotlib/seaborn、
  R/ggtree/ggplot2）及构建说明；发布镜像仍属 CI/部署步骤。
- **style brief**：`FigureStyle` 增加 `journal`/`panel_layout`/`palette_colors`/`reference_note`；
  示例图只提取风格描述，不复制、下载或再分发原图；草稿迭代后只登记最终图。
- **版本化图片 recipe 注册表**：`bacmap research figure recipes` 与只读 MCP 工具
  `bacmap_research_figure_recipes`；`association_bar` 为 stable，`forest`/`heatmap`/`pca`/
  `volcano`/`tree_rectangular`/`strobe_flow` 为 planned，`custom` 为沙箱兜底。建树与渲染
  分离：树推断走 IQ-TREE/Gubbins 工作流，`tree_rectangular` 只负责渲染 Newick。
- 文档：`docs/guide/agent-plans`、`docs/reference/cli`、`docs/guide/research-workbench`、
  `docs/reference/mcp` 双语更新；新增分支方案 `PLAN-agent-research.md`。

#### 变更
- MCP server instructions 统一由 `agent/instructions.py` 生成，并指向角色 prompts/resources。
- `ArtifactKind` 增加 `figure_spec`、`figure_custom`、`figure_manifest`。
- 测试基线：1761 → 1857（新增 agent harness/CLI、figure spec/attach 与 recipe 用例）。

### 物种→工具参考数据用户覆盖层（`tool_selection.yaml`）

#### 新增
- **`tool_selection.yaml` 用户覆盖层**：`core/pathogens.yaml` 继续作为包内默认值，
  用户/项目选择写入 `$BACMAP_HOME/config/tool_selection.yaml`（schema `bacmap.tool_selection/1`），
  按工具分节：`gspec`（`mode`/`databases`）与 `gmlst`（`mode`/`modes`/`schemes`），
  支持 `replace`/`extend`、物种级与单样本覆盖（优先级 sample > species > registry）。
  旧 `db_selection.yaml`（`bacmap.db_selection/1`）自动翻译为 gspec-only 并告警。
- **`bacmap selection options|select|show|validate`**：统一查看/编辑 gspec 库与 gmlst
  模式/scheme；`bacmap db ...` 保留为 gspec-only 别名。校验未知库名/scheme、
  mode/scheme 类型不匹配、未下载 scheme、cgmlst/wgmlst 冲突、license、cluster-on-reads。
- **只读 MCP 工具 `bio_tool_selection_options`**（L1/READ/D0）：AI 获取同一份选项文档；
  写路径仍是本地 CLI 或任务，AI 不直接落盘。
- **gmlst 覆盖层接线**：`typing_mlst`/`typing_cgmlst` 从 `effective_gmlst` 取 mode/scheme，
  未选时写 `N/A`（不再用 `salmonella_2`/`ecoli_2` 兜底）；新增 `typing_tgmlst` 规则；
  cgMLST cohort 组要求组内 scheme 一致，混合 scheme 的组跳过。
- **cluster 库分流**：`run_gspec_typing.py` 按 catalog `kind` 选择 `gspec screen --format json`
  （cluster，typing 已在 screen 内完成）或 `screen` + `gspec typing`（gene），绝不对 cluster TSV
  跑 `gspec typing`。
- **VPA O/K 表型**：`vpa_ok` 的 `o_group`/`k_group`/`serotype` 并入 `steps.vpa_serotype`
  （占位规则保留兼容；gspec 结果优先，带 `source: gspec:vpa_ok`）。

#### 变更
- `gspec_typing` 规则新增 `species_id.json` 输入：DAG 解析期合并用户覆盖层，运行时由 gside
  verdict 选物种码；`Unknown`/低置信度不路由物种特异库（通用 AMR/VF 仍运行）。
- `pathogens.yaml` 默认值不变（VPA 仍为 `vpara_virulence`）；`vpa_ok`/`vpa_pai` 通过覆盖层按需启用。
- 运行记录新增 `tool_selection_effective` 与 `tool_selection_sha256`（旧 `db_selection_*` 兼容读取）。
- 文档双语同步：`docs/reference/configuration`（新增 §13）、`docs/reference/cli`、
  `docs/reference/tools`、`docs/reference/mcp`、README；架构冻结文档新增 v1.10.8 修订记录
  （ADR-03 扩展）。
- 测试基线：1703 → 1761（新增 tool_selection 模型/校验/CLI/MCP 工具与工作流路由用例）。

### CLI：长驻界面统一为 `bacmap start <iface>` + 显示语言设置
- **破坏性变更**：顶层接口命令 `bacmap mcp|web|tui|console` 移除，统一为
  `bacmap start mcp|web|tui|console`（不留别名）。一次性命令（overview/task/
  plan/record/run/gom/isolate/sample/search/doctor/backup/restore/results/events/
  config/research）保持顶层不变。`python -m bacmap.interfaces.mcp` 模块入口不变。
- Hermes/Pi/DSH 等外部客户端配置需同步：`args` 由 `["mcp"]` 改为
  `["start", "mcp"]`（shell 形式 `bacmap mcp` → `bacmap start mcp`）。
- **新增显示语言**：`config.toml` 新增 `[ui] language`（`en` | `zh`，默认 `en`），
  环境变量 `BACMAP_LANG` 显式设置时优先（与 `BACMAP_DEBUG` 同构）；CLI 帮助、
  提示与错误文案按语言输出，JSON 输出不受影响。非法取值确定性回落 `en`。
- 全部 CLI 模块文案双语化（`interfaces/i18n.py::T(en, zh)`）；`bacmap --help`
  尾注区分"长驻界面"与"一次性命令"两组。
- 文档同步：README 双语、getting-started/guide/concepts/operations/reference
  中英文页面（含 `docs/reference/cli.md` 重构与 `configuration.md` 新增 §12）；
  `config.example.toml` 新增 `[ui]` 段。
- 测试基线：1703 → 1708（`start` 入口/旧命令拒绝/语言切换与回落/配置解析新增
  用例；原中文文案断言改为显式 `BACMAP_LANG=zh` 下断言）。

### 外部工具依赖升级（gside / gspec / gmlst / gseek）
- PyPI 依赖升级：`gside 0.1.4 → 0.2.2`、`gspec 0.5.6 → 0.6.8`、
  `gmlst 0.5.5 → 0.6.1`；新增 `gseek ==0.10.4`（gside 0.2+ 依赖，gspec/gmlst
  可选引擎共用）。
- 适配 gspec 0.6 数据库重命名：`ecoli_dec → eco_dec`、`lm_doumith → lmo_sero`。
- 补齐 Listeria MLST 声明 `lmonocytogenes_1`，并修复未声明物种静默回退
  `salmonella_2` 的问题；无 scheme 时如实输出 `scheme=none / ST=N/A`。
- CLI 签名复核与真实单株 analyze 冒烟通过：gside 0.2.2 鉴定
  *E. coli*（high）、gmlst 0.6.1 得 ecoli_1 ST795、gspec 0.6.8 eco_dec 得
  EPEC_atypical（high），ecoh 如实 `no_scheme`，分析门 pass。
- 注意：gspec 0.6.7 起 `ecoh`/`ncbi`/`resfinder` 不再随 wheel 捆绑，需要时在安装期
  `gspec db fetch -d ...`。

### 配置模板与分层配置路径
- 新增根目录模板 `config.example.toml`，并纳入发行包。
- 新增 `bacmap config init|path`：默认写 `$BACMAP_HOME/config.toml`，`--user` 写
  XDG 用户配置目录，`--project` 写当前目录（源码检出已 gitignore）。
- 配置解析顺序：`BACMAP_CONFIG` > `$BACMAP_HOME/config.toml` >
  `~/.config/bacmap/config.toml`；项目内配置必须显式指定，不由源码位置自动推导。
- LLM、MCP Profile、auto-confirm、debug 与 backup 统一改走 `config_path()`；
  备份包含实际生效的外部配置文件。
- 测试基线：1693 → 1703。

### Debug 模式配置文件开关
- 新增 `[debug] enabled = true`：无需每个命令前缀 `BACMAP_DEBUG=1`。
- 优先级：显式 `BACMAP_DEBUG` > 配置文件；`BACMAP_DEBUG=0` 可临时关闭配置开启的 debug。
- 配置缺失/解析错误/非 `true` 一律视为关闭；doctor 对配置开启同样输出 `debug=warn`。
- 测试基线：1689 → 1693。

### 计划自动确认策略放宽
- `[plans.auto_confirm]` 新增 `task_types`、`max_tasks`、`allow_directory_ingestion`、
  `allow_scripts`、`allow_drafts`；默认行为保持不变（仅已登记样本的 analyze）。
- 管理员可显式放开目录摄入、mine 脚本与 write 草稿，支持智能体自动迭代；
  计划修订同样应用预授权。
- 策略非法或任务不满足条件时 fail-closed 回到人工确认；模型/Harness 仍不能自证确认。
- 任务门不消失：curate 发布、mine 签字、write 导出与复核仍可能要求人工处理。
- 测试基线：1684 → 1689。

### 智能体接入文档与 MCP 操作规程
- MCP server instructions 现在明确写入操作边界：分析/写入先 `bacmap_create_plan`、
  人工确认、不得用 Harness shell 运行生信工具或读取原始序列、结论引用样本/task/run
  标识；无需用户每轮粘贴长提示词。
- 文档新增持久指令/Hook 方案：Hermes `.hermes.md`/`AGENTS.md`、Pi
  `APPEND_SYSTEM.md`、DSH `$DSH_HOME/AGENTS.md`。
- 补全 Hermes / Pi / DSH 的安装、stdio/HTTP 配置、模型凭据与验证命令；说明独立
  conda 环境与 Harness 环境解耦，`conda run --no-capture-output` 的 stdio 接法。
- 测试：新增 MCP instructions 边界断言；测试基线 1683 → 1684。

### 代码质量审计循环（第 1–3 轮，无严重问题）
- 第 1 轮（debug/research 面）：`benjamini_hochberg` 拒绝 `[0,1]` 外的 p 值；
  `associate_counts` 拒绝负格子并在 n>2000 时明示正态近似；`event_period`
  拒绝 00/13 月；Web Study 页的 Cohort/Plan 下拉只列已冻结对象。
- 第 2 轮（API/文档面）：`OutbreakAnalyzeRequest.events` 增加上限 10000；
  README/installation/development 的测试基线陈旧值统一刷新。
- 第 3 轮（运维面）：`bacmap doctor` 在 `BACMAP_DEBUG=1` 时输出 `debug=warn`
  （此前只显示沙箱 direct，不提示治理限制已放宽）。
- 连续 3 轮未发现严重问题，按停止条件结束；全量验证见证据 §10.79。
- 测试基线：1678 → 1683。

### 开发调试模式（BACMAP_DEBUG）
- 新增 `BACMAP_DEBUG=1`：开发机放宽 Web 鉴权/CSRF、计划确认、任务审批、四道门、
  MCP Profile 数据级别、Research Claim/发表门与沙箱回退；所有入口打印警告。
- 硬边界不变：D3/D4 仍不得发往 cloud LLM 端点（ADR-16）；默认不设置时全部 fail-closed。
- 新增 13 项测试：显式放宽面 + 默认拒绝 + 数据红线边界。
- 测试基线：1665 → 1678。

### P2 收尾 + 暴发事件挖掘 + 真实队列敏感性 + P3 第一片
- Web `/research` 与 Study 页补齐 Study/Cohort/Plan/Experiment/Claim 创建、冻结、审核和
  G0–G3 发表门展示，不再只能走 API/CLI。
- 新增 `research/outbreak.py`：按已记录地点+日期精度聚类，区分聚集/散在与未知日期，
  对 clustered/source/lineage 做 BH 校正分类关联；不推断传播方向。OSF n78q3 真实数据
  得到 71 个上下文聚类、145 聚集/31 散在事件；来源效应明确标注为采样混杂。
- BV-BRC L1 基准加入真实队列敏感性：Mantel–Haenszel 分层、留一范围与 E-value。
  KPC crude 113.7→MH 33.9、NDM 28.0→7.87、OXA-48 4.03→2.48、CTX-M 0.70→0.71。
- 新增 `research/discovery.py`（P3 第一片）：仅 screening 数据、预算/最小 n/FDR 排序、
  停止原因、拒绝确认性输入、不创建 Claim；CLI/API 增加 `outbreak`/`sensitivity`/`explore`。
- 测试基线：1649 → 1665。

### 冻结文档 v1.10.1：P2 真实数据基准与统计评审
- P2 真实数据基准：BV-BRC *K. pneumoniae*/meropenem L1 关联基准（方向先验、BH q、
  Intermediate 计数）、OSF n78q3 L2 队列表型覆盖摘要、数据集 manifest SHA-256/行数校验。
- 新增 Benjamini–Hochberg FDR 与 Mantel–Haenszel/Greenland–Robins 分层统计。
- P2 Experiment 账本与发表门：`success`/`failed`/`negative`/`deviated` 追加式记录，
  绑定冻结计划哈希；`publication-readiness` 实现 G0–G3（冻结来源、Claim 门、D0–D2、
  可复现执行）。过门仍需人工评审。
- P2 CLI 对象生命周期：`bacmap research study|cohort|plan|claim|experiment|publication`
  支持创建/预检/冻结/执行/审核/发表检查；JSON/文件参数通用。
- 测试基线：1632 → 1649。

### 冻结文档 v1.10.0：Research Workbench P1
- 新增 `research/` 模块与 `research.sqlite`：从既有 run 生成确定性 AMR 关联
  （2×2、OR/95% CI、Fisher 检验、诊断）、SVG 图、报告与论文草案。
- 新增治理 Profile（open-test/research/publication）、CLI `bacmap research`、
  Web `/research`、`/api/v1/research`、只读 MCP 研究工具。
- P2 核心对象：Study/Cohort/AnalysisPlan/Claim/evidence_edges，含冻结哈希、
  Claim 最低等级/措辞门、冻结计划执行 P1 AMR 配方、对象列表/账本 API、
  L0 AMR 基准、Cohort 预检、session→Claim、Web study 页面。
- 不改变 GOM/Snakemake/DBOS/五类任务；P2–P5 见
  `dev/next-phase-research-workbench-plan.md`。
- 测试基线：1610 → 1632。

### 文档站重构：按软件文档结构重写（中英双语）
- 信息架构改为 Home / Getting Started / Guide / Concepts / Operations / Reference /
  Development；新增概念、参考、开发章节与各节 landing page。
- 内容按当前代码校准：五类任务、`bacmap_record_data`、计划归属、run 级结果隔离、
  DBOS 检查点备份、`samples.tsv` 相对路径与 ID 规则等。
- 大量补充可复制示例（CLI/JSON/TOML/MCP/API）与概念解释；README 同步重写。
- 中文页面统一为 `.zh.md`，顶部语言切换由 `mkdocs-static-i18n` 提供。

### 冻结文档 v1.9.3：并发 run 隔离 + DBOS 检查点备份
- analyze 的 summary/门/报告/cgMLST/队列入库只读 `results/runs/<task_id>/`；
  报告脚本内部支持 `--results-dir`。
- `bacmap backup` 纳入 `dbos.sqlite`，恢复后运行中任务可继续。
- 测试基线：1606 → 1610。

### 冻结文档 v1.9.2：20 轮巡检修复
- 结果迁移自动覆盖旧扁平样本与 snp/cgmlst 实体目录，升级后首次运行不再失败；
  另修复 sample id/证据链路径、预授权范围、计划归属、引用门回退、审核不可覆盖、
  数据集级别去重、Web 409/scope/重定向与工作流错误可读性。
- 测试基线：1571 → 1606。

### 冻结文档 v1.9.1：巡检修复（R1–R7）
- 结果迁移绝不删除既有运行目录；旧行缺 checksum 时重算比对；
  auto_confirm 配置非法时安全回退。
- 连续 3 轮无新问题结束（范围见 dev/code-review-log.md）。
- 测试基线：1568 → 1571。

### 冻结文档 v1.9.0：计划确认三通道
- 计划返回 `confirm_url`；新增本地弹窗确认（stdio，`local-dialog`）；
  `[plans.auto_confirm]` 低风险预授权（默认关，仅 analyze）。
- 教程 §3.4 与配置文档同步。
- 测试基线：1562 → 1568。

### 冻结文档 v1.8.5：自然语言排障
- `bacmap_task_status` 在云端 Profile 返回脱敏 `failure`（类别/建议/修复命令）；
  `failure_diagnostics` 增补 `sandbox_unavailable`。
- 教程新增“出问题时，先跟它说”一节（中英）。
- 测试基线：1559 → 1562。

### 冻结文档 v1.8.4：自然语言数据管理 + 教程智能体优先
- 新增 MCP `bacmap_record_data`（local-trusted）：智能体可经任务层录入元数据/化验/知识库。
- 教程重写为智能体优先（中英），CLI 退到兜底小节。
- 测试基线：1556 → 1559。

### 冻结文档 v1.8.3：curate 代表运行（I3）
- 同一 isolate 多个 dataset 只纳入一次：默认最新分析，可显式指定；
  `representative_runs` / `superseded` 记录选择与依据。
- `scope.strains` 可用 isolate 或 dataset；元数据按 isolate 查找。
- 测试基线：1552 → 1556。

### 冻结文档 v1.8.2：I3 第一片（isolate 注册表）
- 新增 `isolates` 表与 `bacmap isolate ls|show`；登记自动同步 isolate，
  `EVO-001-P037` 自动解析 lineage/passage。
- 测试基线：1545 → 1552。

## [0.1.2] - 2026-10-26

### 冻结文档 v1.8.1：run 级结果目录（P2 方案 A）
- 物理结果改为 `results/runs/<task_id>/...`，历史运行永不覆盖；
  `results/<sample>`、`results/snp`、`results/cgmlst` 为最新运行符号链接。
- 新增 `bacmap results migrate [--dry-run]`：旧扁平目录迁入 `runs/legacy-*` 后立即替换为链接。
- 视图/工具/GOM 入库路径不变（跟随链接）。
- 测试基线：1537 → 1545。

## [0.1.1] - 2026-10-26

### 冻结文档 v1.8.0：身份模型 I1（登记冲突修复）
- **修复**：同名不同内容的样本不再被静默复用——按内容 SHA256 判定，哈希不同立即报错；同内容仍幂等。
- **新增**：`samples.tsv` v3（`isolate`/`platform`/`checksum`，v2 自动升级）；
  命名约定 `<isolate>__<platform>[__<date>]`，支持一株多测。
- **裁定记录**：传代=每代一个 isolate + lineage；P2 落地后旧目录立即删除；P1 存储优化暂缓。
- **测试基线**：1529 → 1537。

### 冻结文档 v1.7.1：证据可见性
- 新增 `bacmap run ls|show|compare`、`bacmap gom ls|show`；`/api/v1/runs`、`/runs/{id}`、
  `/runs/{id}/compare`、`/gom/objects`；Web **运行** 与 **GOM** 页面（含来源比较）。

### 冻结文档 v1.7.2：开放路径入计划 + 运维命令 + 文档站
- **计划**：`mine`/`write` 成为可计划类型（脚本/成稿全文进入哈希并在确认页展示；
  `mine` 输入路径建计划时记录指纹）；MCP 与能力协商同步。
- **运维**：`bacmap doctor` / `backup` / `restore` / `events prune`；SQLite 一致快照备份、
  zip-slip 防护与恢复后完整性检查。
- **文档**：新增双语 `docs/operations*.md`，更新 mkdocs 导航、README 索引与 usage 章节；
  实战教程补充"第 9 章 溯源（GOM + 公共近缘基因组）"与"第 10 章 数据挖掘（可签字代码示例）"。
- **测试基线**：1510 → 1529。

### 冻结文档 v1.7.0：数据记录入口（新增 `record` 任务）
- **新增**：CLI `bacmap record metadata|lab|knowledge-import|knowledge-approve` 与 Web `/records`
  （元数据/化验/知识库三个表单 + 审核）。所有写入经任务层（ADR-07），留任务与事件审计。
- **任务类型**：新增第五类 `record`（ADR-06 修订）；不进计划、不经 MCP（D4 写）。
  `knowledge_import` 只入暂存，`knowledge_approve` 后引用门才认可。
- **修复**：`StrainMetadataService`/`LabResultService` 先连接后建目录导致的
  `unable to open database file`（父目录不存在时）。
- **测试基线**：1489 → 1510。

### 冻结文档 v1.6.1：v1.7 四项
- **清理**：删除仅内置助手使用的死代码——`agent/intent.py`、`agent/sandbox/tool.py`、
  `agent/llm/tools.py`、gateway 的 `run_agent*`/流式与工具智能体（550→203 行）、CLI `_stream_respond`。
- **新增**：MCP `bacmap_capabilities`（版本、Profile/数据级别、可计划任务、推荐写入路径、
  `tasks_extension: unsupported_by_sdk`）。
- **MCP Tasks**：Python SDK 2.3.0 仍未实现官方扩展，继续用显式任务句柄（语义待迁移）。
- **Harness**：Hermes 0.17.0+52045 全链路通过；需 `CMAKE_POLICY_VERSION_MINIMUM=3.5` 与
  `hermes auth add zai`（隔离运行时不读环境变量）。
- **ACP**：按记录暂不实现（与 ADR-21 冲突、无具体消费者）；SDK 0.12.1 可用但不加依赖。
- **测试基线**：1500 → 1489（净删除死代码测试 + 新增能力/移除断言）。

### 冻结文档 v1.6.0：移除内置会话助手（ADR-21 落地）
- **破坏性变更**：CLI `ask`/`chat`、Web `/assistant`、TUI 对话与计划确认全部移除。
  对话请用外部 Harness（Hermes / Pi / DSH）经 MCP；计划在 `bacmap plan` 或 Web `/plans` 确认。
- **TUI 重写为任务台**：任务/样本侧栏、操作日志、命令输入、leader 和弦、签批两步确认、
  失败回显、`/result` `/search` `/analyze` `/curate` 保留；输入框只接受斜杠命令。
  顺带修复 Input 吞掉 leader 可打印键的真实缺陷（新增回归测试）。
- **删除**：`agent/session.py`、`interfaces/assistant.py`、assistant 角色与说明书；
  MCP prompts 由 7 个角色变为 6 个。任务内智能体（解读、sandbox 工具）保留。
- **迁移**：`data/bacmap.sqlite`（元数据 + 检验）、`data/knowledge.sqlite`（知识库 + FTS）
  纳入按文件迁移；菌株基因型索引确认与 GOM 同库，作为 `gom.sqlite` 迁移 2。
- **文档**：usage / installation / README 双语同步；`docs/harnesses*.md` 更新实测版本
  （Pi 1.4.0、Hermes 0.17.0+52045、DSH 0.2.1-rc.2）。
- **测试基线**：1546 → 1500（功能删除导致的合法调整，见冻结文档 v1.6.0 记录）。

### 冻结文档 v1.5.2：事件、API、MCP 任务控制

> 本节及以下 v1.5.x 标题均为**架构文档修订版本**，不是程序版本；程序版本仍为 0.1.0（早期开发）。

- **新增 · 领域事件日志**：`tasks.sqlite` 迁移 3 新增 `events` 表；计划与任务关键转换写事件；
  任务 `current_step` 现随管线步骤更新（此前提交后不变）。
- **新增 · `/api/v1`**：capabilities、tasks（含 cancel）、plans（含 confirm/reject）、events（轮询 + SSE，
  `Last-Event-ID` 续传）、samples（游标分页）。cookie 模式状态变更须 `X-CSRF-Token`。
- **新增 · MCP**：`bacmap_task_cancel`（仅本客户端任务）、`bacmap_task_result`（运行 ID + 门结论，
  cloud 下只给计数）、`skill://bacmap/<role>/SKILL.md` 资源（带 sha256）。
- **变更 · cloud Profile**：`bacmap_task_status` 不再回传任务消息（`message_withheld: true`）。
- **变更 · 废弃提示**：CLI `ask`/`chat`（stderr）、TUI 帮助、Web `/assistant` 显示 ADR-21 迁移提示；
  内置助手移除推迟到 v1.6（三个 Harness 完成真实对话联调后）。
- **工程**：`runs.sqlite`、`baseline.sqlite`、`gom.sqlite`（按文件清单）纳入编号迁移；`bacmap.__version__` 取安装元数据（与 `pyproject.toml` 同源，程序版本保持 0.1.0）。
- **文档**：新增 `docs/harnesses.md`（Hermes / Pi / DSH 接入、按系统账户隔离、实测记录，双语）。

### 冻结文档 v1.5.1：版本化计划闭环
- **新增 · 计划工具（MCP）**：`bacmap_create_plan` / `bacmap_revise_plan` / `bacmap_get_plan`——
  外部 Harness 只能建/改/查计划，MCP 不提供确认工具。
- **新增 · 可信确认面**：CLI `bacmap plan ls|show|confirm|reject`；Web `/plans`（列表、完整参数、
  确认/拒绝，cookie 模式带 CSRF）。确认绑定 `(plan_id, version, plan_hash)`，修订使旧版本失效，
  输入目录变化即冲突，重复/并发确认只提交一次（确定性 task_id）。
- **新增 · 类型化任务参数**（`tasks/params.py`）与应用服务层 `bacmap.application`；
  `tasks.sqlite` 迁移 2 新增 `plans` 表；`TaskEngine.submit` 新增可选 `task_id`（显式 ID 幂等）。
- **工程**：import-linter 增至 5 条契约（应用层不得导入接口层/智能体层）。

### 冻结文档 v1.5.0：M0 安全基线，新增 ADR-21“交互智能体外置”
- **破坏性变更 · MCP 数据级别 Profile**：每个 MCP 实例绑定 Profile。默认 `cloud` 只暴露输出级别
  ≤ `[llm.data_policy].cloud_max_data_class`（默认 D1）的工具；`local-trusted`（至 D4）须在
  `config.toml` 设 `[mcp] allow_local_trusted = true` 并以 `bacmap mcp --profile local-trusted` 启动，
  未开启即拒绝启动。此前 D3/D4 工具对任意 MCP 客户端可见可调（ADR-16 缺口）。
- **破坏性变更 · 提交者身份服务端认定**：`bacmap_submit_task` 删除 `submitted_by` 参数，
  提交者记为 `mcp-stdio:<profile>:<OS 账户>` / `mcp-http:<profile>`。
- **修复 · CLI 任务层外写**：`task submit --fasta-dir/--fastq-dir` 不再自行写 `samples.tsv`，
  目录参数交给任务引擎登记（ADR-07）；目录不存在时 CLI 立即报错。
- **工程 · ADR-02 契约化**：import-linter 增至 4 条契约（LLM 库 / DBOS / MCP SDK 边界），修复
  `agent/session.py`、`agent/sandbox/tool.py` 直接导入 pydantic-ai 的违例（经 `agent/llm/tools.py`）；
  新增 AST 边界测试覆盖 `mcp.client` 与命名空间包 `workflow`。
- **工程 · schema 迁移机制**（ADR-13）：新增 `store/migrations.py`（`PRAGMA user_version`、单事务、
  迁移前备份、拒绝降级），`tasks.sqlite` 纳管为版本 1。
- **方向 · ADR-21**：对话交互外置给 Hermes / Pi / DSH；内置会话助手（TUI 对话、Web `/assistant`、
  `ask`/`chat`）进入废弃期；确认与审批留在 bacmap CLI/Web。

### 安全（2026-10 代码质量评估整改）
- **沙箱 shell 白名单结构性绕过修复**（`agent/sandbox/tool.py`）：①命令分段正则补上**换行符**——此前
  `ls\nrm -rf …` 因首段白名单整段放行；②禁用清单新增**隐藏执行语法**（命令替换 `$(...)`、反引号、
  进程替换 `<(...)`、`find -exec/-execdir`、`system(...)`）——引号拼接（`cu""rl`）不再绕过表面积黑名单；
  ③`_SHELL_DESCRIPTION` 如实降级承诺：白名单是**意图分类**而非安全边界（python 等图灵完备命令天然可任意
  计算），真正边界是容器后端 `--network none` + 只读挂载，直通模式仅限受控开发环境。
- **Web 非回环绑定 fail-fast**（对齐 MCP HTTP）：未设 `BACMAP_WEB_TOKEN` 且 `--host` 非回环地址时
  拒绝启动（此前静默无鉴权暴露任务提交/审批签名给整个网段）。回环免鉴权单机形态不变。
- **助手计划确认强制点**：`PlannedTask.requires_confirmation` 此前无任何代码消费。现
  `execute_plan` 增加 `confirmed` 参数——含需确认任务的计划未经确认**拒绝提交**
  （`PlanNotConfirmedError`）；Web 确认按钮 / CLI `Confirm.ask`、`--yes` / TUI `Ctrl+Y` 为确认事实来源。
- **Web 助手确认界面展示完整任务参数**（`script`/`input_paths`/`sandbox_image` 此前对用户不可见，
  人工确认形同虚设）；并修复会话表并发竞态（LRU 淘汰加锁、计划原子取出防双击重复提交、
  执行中也刷新活跃时间）。
- 登录 token 比较改 UTF-8 bytes 常量时间比较（非 ASCII 输入不再触发未捕获 500）。

### 修复（正确性/资源）
- **GOM `create()` 并发契约**：不可变检查移入 `BEGIN IMMEDIATE` 事务内 + `IntegrityError` 兜底转换
  为 `GOMImmutableError`——并发写者不再以裸 `sqlite3.IntegrityError` 冒泡，`dbos_engine` 的幂等重跑
  契约在并发下仍成立。
- **连接泄漏两处**：`search_samples` 的 `StrainGenotypeIndex`（手动双 `close` 无 finally，异常路径泄漏）
  改 `with` 管理（`StrainGenotypeIndex` 新增上下文管理器）；`_ensure_task_object` 同样改 `with`。
- mine 产物清单推导、GOM"最新版本"SQL 子查询（×4）、`EventType` Literal/frozenset 双写——三处
  复制粘贴消除（单一事实来源）；`register_file_artifact` 的 sha256 格式校验前置（不再先白读大文件）。

### 变更（工程/工具链）
- **ruff 收紧**：select 扩至 `B`/`C90`/`SIM`/`RUF`/`S`（max-complexity=15），修复全部 178 项违规
  （含 F821 未定义名、W605 无效转义、恒真断言等真问题）；已知复杂度热点（`create_app`/`samtools_op`/
  `seq_ops`/`_extract_genotype`）带 noqa 标注列入重构清单。
- **mypy 收紧**：`bacmap.core.*`/`bacmap.store.*` 启用 `disallow_untyped_defs`（领域层函数签名完整标注）。
- **覆盖率基线**：新增 `[tool.coverage]` 配置（忽略 Snakemake 脚本/遗留迁移脚本）与
  `pixi run -e dev coverage` 任务，门槛见 `pyproject.toml`（只升不降）。
- `DbosTaskEngine.approve()` 类型专属副作用拆为模块级终态化函数 + 分发表
  （新增任务类型注册即可，不再改长 if 链）；reject 的任务消息如实为 `rejected by …`（原为误导性的
  `approved by …`）。
- `search_samples` 拆分为编排层 + `_search_structured`/`_search_fulltext`（原 138 行 6 层嵌套）；
  未捕获异常统一由 `@tool_handler` 转错误信封（错误前缀从 `Search failed:` 统一为
  `search_samples failed:`，不再双层兜底）。
- **巧合代码消除**：`snp_tree`/`_load_cgmlst_profile_payload` 的 `max(objs, key=version)` 跨
  object_id 比较无意义（碰巧与 `list_by_type` 的 created_at DESC 排序一致）——改为显式取排序首个。
- **`dbos_engine`**：`init_dbos` 的 check-then-set 加锁（Web 线程池 + CLI 并发不双 launch）；
  `_fastqs` 改 `csv.DictReader`（表头校验 + 转义处理，替代魔法列索引）；`status()` 的
  工作流状态映射提取为纯函数 `_map_workflow_outcome`（可单测，新增 5 个 case）。
- **Web**：`/logout` 补 CSRF 校验（跨站不得强制登出）；`task_detail`/`task_fragment` 双胞胎路由
  合并渲染；`BACMAP_WEB_AUTH` 非法值从静默回退改为 warning 日志。
- **GOM**：`close()` 后再调用给出可定位的 `sqlite3.ProgrammingError`（原为裸 `AttributeError`）；
  三个逐字相同的 ID 生成函数合一（`_new_uuid`，公共名保留）。
- **LLM 路由**：`LlmConfig.resolve` 对漏配路由的 purpose 回退首个 enabled 端点时打 warning
  （cloud 端点 + 默认 D0 的意外外发面，ADR-16）。
- **双层错误兜底移除**：`query_metadata`/`add_metadata`/`query_lab_results`/`add_lab_result` 的
  内层 try/except 与 `@tool_handler` 重复且错误前缀不一致，统一交装饰器兜底；
  `search_samples`/`review_flags` 共用 `_parse_limit`；工具错误消息统一英文。

### 安全（遗留修复，第四轮 A1-A3）
- **`bio_generate_report` effect 修正为 `WRITE`**（冻结规则 5 的实锤违例）：报告生成会向
  `results/` 落盘 HTML/PDF（三处 `write_text`），此前误标 `COMPUTE` 而暴露在 MCP 只读面。
  改标后从 MCP 摘除；内部调用（`_step_report`）与 CLI/TUI/Web 不受影响。docs/tools 双语同步。
- **GOM 保留前缀防护**：`GenomeObject` 模型边界拒绝 `__gom_*` 前缀的 payload 键——此前
  用户 payload 携带同名键会在写入时被静默覆盖、读出时被静默剥离（无检测的数据损坏）。
- **工具错误信封收敛**：`tool_handler` 兜底只返回异常**类型名**（原文常含宿主绝对路径，
  经 MCP 进入客户端与 LLM 上下文）；完整堆栈保留在服务日志。

### 变更（重构收尾，第三轮）
- **`dbos_engine.py` 拆分**（1044 → 715 行）：DBOS 生命周期 → `_runtime.py`（40 行）；
  审批副作用 + 工作流状态映射 → `_outcomes.py`（103 行）；`DbosTaskEngine` 类 →
  `task_engine.py`（261 行，submit 内延迟导入 workflow——保持测试对 dbos_engine 模块的
  monkeypatch 契约且无顶层循环导入）。dbos_engine 只留 step/workflow 编排核（step 与可注入
  辅助、workflow 与 step 必须同模块：DBOS 恢复语义 + 测试 patch 点），其余旧名全部
  re-export——`from bacmap.tasks.engine.dbos_engine import X` 的既有路径不变。
- **`create_app` 拆分**（290 行单闭包工厂 → 组装器 + 4 个路由工厂）：`_build_auth_routes`/
  `_build_sample_routes`/`_build_task_routes`/`_build_assistant_routes`，各 <15 复杂度；
  提交表单解析（`_submit_task_payload`）与审批构造（`_approval_from_form`）独立可测。
- **复杂度热点清零**（C901 noqa 全部移除）：`samtools_op`（24）拆出 `_samtools_build_cmd` +
  必要参数前置校验；`seq_ops`（25）拆为 8 个 `_seq_*` 操作函数 + `_SEQ_OPERATIONS` 分发表
  （新增操作只注册即可）；`_extract_genotype`（20）拆为血清型/MLST/AMR/质粒四个独立提取器。
  **全仓无超线函数**（mccabe 上限 15）。

### 新增
- **深度挖掘执行**：内置助手可调用 `sandbox_run`（ADR-11 L2）执行 Python 脚本并产出图表
  （PNG/CSV）；可反复调用迭代，成熟脚本再作为 `mine` 任务经挖掘门/人工签字进入报告。
  沙箱后端 Apptainer/Podman；无后端且 `BACMAP_ALLOW_UNSANDBOXED=1` 时受控直通，否则显式报错。
- **TUI 视觉语言**：注册 `bacmap-dark`/`bacmap-light` 语义主题，CSS 全用语义槽；Header 显示
  LLM 端点；会话日志配色与主题一致。
- **异步会话**：网关 `run_agent_async`/`structured_async`；只读工具异步 + 线程卸载；
  TUI `Esc` 真正取消在途 LLM 请求。
- **LLM 驱动的会话助手（三端统一）**：`agent/session.py`（多轮、只读工具、结构化 `AnalysisPlan`，
  ADR-10 规划型 + ADR-11 开放路径）。简单需求规划为 `analyze`/`curate`（Snakemake 路径）；
  深度挖掘规划为 `mine`（LLM 写脚本、沙箱执行，可多步）或 `write`。写操作**分级确认**后经同一任务引擎提交；
  无 LLM 时降级到显式子命令/表单（C3）。新增 `assistant` 角色三文件。
  - CLI：`bacmap ask "<需求>"`（一次性）、`bacmap chat`（多轮）。
  - TUI：对话页即助手（规划 → `Ctrl+Y`/按钮确认 → 提交）。
  - Web：`/assistant` 页（多轮会话保存在服务端 + 确认提交按钮）。
- 网关新增 `run_agent`（带工具智能体，ADR-08 Tool Output 模式），与 `structured` 共用端点/数据分级/角色校验。
- **CLI 扩展**：`bacmap tui|console|overview|task {ls,show,submit,approve,cancel}|sample {ls,show}|search`，
  查询类子命令支持 `--json`。写操作与 Web/MCP 走同一套门与审批。
- **全屏 TUI（Textual，会话优先重构）** `bacmap tui`：状态头（LLM 端点）+ 可折叠侧栏
  （任务/样本）+ 会话区 + 计划提示 + 输入框 + 按键提示栏。参考 opencode TUI 的 leader 和弦
  （`Ctrl+X` 后 `n/l/s/m/t/h/q`）与命令面板（`Ctrl+P`）、hermes agent 的 REPL 语义（`Esc` 中断、
  斜杠命令）。直接键：`Ctrl+B` 侧栏、`Ctrl+R` 刷新、`Ctrl+L` 清屏、`Ctrl+Y` 确认计划；
  斜杠命令 `/help /new /clear /tasks /samples /search /model /analyze /curate /quit`。
- **交互式菜单** `bacmap console`（rich）：面向偏好引导式操作的用户。
- **共享视图层** `interfaces/views.py`：Web / CLI / TUI 三端复用同一只读视图逻辑。
- **MCP Streamable HTTP 传输（ADR-12）**：`bacmap mcp --transport http`（仅绑 127.0.0.1 或 unix socket，强制 Bearer token，DNS-rebinding 防护）；stdio 仍为默认。
- **Web 可选鉴权（ADR-14）**：`BACMAP_WEB_TOKEN` 配置后全站 Bearer 校验，用于局域网访问。
- **`bio_compare_runs` 运行比较工具（ADR-18）**：比较同一样本两次运行的来源与结果，归因差异，来源相同而结果不同判为 `NOT_REPRODUCIBLE`（注册表 23→24；MCP 暴露 22→23）。
- 统一控制台命令 `bacmap`（`mcp` / `web` / `version` 子命令，`[project.scripts]` 注册）。
- 项目四件套：README.md、CHANGELOG.md、AGENTS.md、LICENSE（MIT）。
- 文档分层：项目说明 `docs/`（架构冻结文档，随仓库发布）；开发调研 `dev/`
  （证据与辩论记录，仅本地阅读，已 gitignore 不提交）。
- 三份用户文档：`docs/installation.md` / `configuration.md` / `usage.md`
  （含 SSH 隧道远程访问方案）。
- **文档全面双语化（英文为默认语言）**：README 与全部 docs 提供 EN + `.zh.md`
  双版本，顶部语言切换链接，跨链同语言互指；新增工具参考 `docs/tools.md`（24 工具
  全参数，源自运行时注册表）；冻结架构文档补全量英译 `architecture-frozen-v1.md`（英文）
  （中文版为权威，英文版为参考翻译）。
- Web 任务台现代化重设计：DESIGN.md 设计系统（257 行契约）+ 858 行本地 CSS，
  Linear 式暗色操作台、六态语义徽章、轮询守卫修复、零外联（ADR-16）。
- 只读系统概览页 `/overview`：端点/路由/数据策略/版本/路径/沙箱/任务分布。
- analyze 任务末尾自动生成模板化 HTML 报告（§2 注①：确定性路径，报告失败降级为 error 信封不拖垮任务）。
- Web 结果查询界面：`/samples` 样本列表、`/samples/{id}` 单株详情（检出基因 + 报告入口）、`/samples/{id}/report` 报告文件服务、`/search` 关键词与结构化检索。
- gmlst senterica_2 方案 vendor 完成（20GB 编译库）+ 单株 typing 冒烟（3002-locus 谱）。
- V3 全子项收口：意图分类 99/100（prompt 复合句改进，两轮独立复测同分）、
  工具调用参数 45/46、挖掘样例 3/3、许可证确认、IQ3_XXS 单档+仲裁裁决。

### 变更
- **清理 gside 已覆盖的专项占位规则（冻结文档 v1.4.10）**：删除
  `species_ani`/`species_sourmash`（alternate 物种鉴定档，gside `all` 已含多法仲裁）、
  `taxonomy.smk`、`vpara_targets`；Snakefile 移除 `_ALT_*`/`_STANDARD_ACTIVE` 档位门控
  （`.smk` 11→10）。物种/分类学鉴定收敛为单一 `species_identify`（gside）。
- **vpara_virulence 换装 gspec（ADR-20，冻结文档 v1.4.9）**：删除内联 blastn 筛查，
  改用 gspec 自定义库 `vpara_virulence`（tdh/trh/tlh）；部署期
  `workflow/scripts/build_gspec_db.py` 自动建库于 `$BACMAP_HOME/refs/gspec/` 并登记
  `refs/manifest.json`；规则输出归一化为既有 `virulence.json` 契约，新增
  tool/database/hits 溯源字段；打包参考序列 `workflow/refs/vpara_virulence.fasta`。
- gmlst 0.1.1 → **0.5.5**（PyPI；`typing cgmlst -s --format tsv` / `visual matrix|mst` 接口兼容）。
- 架构文档升至 **v1.4.8**：用户裁定取消 Hermes 插件通道，接入方式仅保留 MCP
  （`bacmap.adapters` 包、`hermes_agent.plugins` entry-point、Hermes 侧插件全部移除）。

### 修复
- 运行记录封存加固：`run_manifest.json` 的 `manifest_sha256` 改为**可复算的规范 JSON 哈希**（键排序、无空白），并原子写入；新增 `verify_run_manifest`。
- 引用门：知识库侧标识符归一（`PMID:` 前缀/方括号/DOI 大小写），消除 `PMID:123` ↔ `[123]` 的误拒。
- GOM：FTS5 `rowid` 显式对齐 `genome_objects.rowid`（原依赖两表自增巧合）。
- 任务提交：先落任务行再启动工作流（`SetWorkflowID` 确定性映射），启动失败回滚为 FAILED，杜绝孤儿工作流；`current_step` 按任务类型写入（此前恒为 analyze）；引擎层补样本 ID 校验。
- 工具注册表：导入期自检元数据缺失/陈旧、schema 名字不一致、重复注册（快速失败）。
- MCP/Web：提交接口收敛到 analyze/curate（mine/write 需 script/draft，经内建智能体或 Web 开放路径），拒绝空任务。
- 本地流行特征库：候选扫描不再硬编码 `SAM-*`，覆盖任意样本 ID（与 bio_list_samples/Web 一致）。
- LLM 网关：补齐 ADR-09 档位强制（端点档位低于角色 min_model_tier 即拒绝）；智能体缓存键纳入 instructions。
- Snakemake 部署：`project_root` 重写标记缺失时快速失败（原先静默留错路径）。
- ADR-18 运行记录：`seeds`/`nondeterministic_steps` 支持 config.yaml 声明。
- ADR-03 路径合规：`bio_list_samples` / `bio_diagnose` / `bio_cgmlst` 及运行记录
  的 `env_lock_sha256` 不再由源码位置推导，统一经 `BACMAP_HOME`（`DEPLOYED_WORKFLOWS_DIR`
  /`DATA_DIR`/`env_lock_path()`）解析；删除失效的 `_PROJECT_ROOT`、`_scripts_dir`、`core/db.py`。
- ADR-17 资源仲裁接线：analyze 的内存密集步骤前经 `StrataArbiter.heavy_step()`（`[llm.resources]` 配置）；
  此前仲裁器仅存于测试、生产路径未生效。
- ADR-16 红线加固：`cloud_max_data_class` 配置层钳制到 D2，D3/D4 直接拒绝。
- ADR-08/§4.5 配置解析：补全 `LlmEndpoint` 的能力/管理字段（`supports_tools_with_schema`
  /`constrained_decoding`/`request_timeout_s`/`admin_url`），修复按文档编写的 config.toml 被 `extra=forbid` 拒绝。
- 安全：MCP `bacmap_submit_task` 与 Web 提交对样本 ID 做白名单校验（路径遍历防护）；MCP HTTP 报告路由同理。
- ADR-18 运行记录封存：`finalize_run` 落盘 `run_manifest.json`（表与文件同源、写入 `finished_at` 并重算哈希），此前 `write_manifest` 生产从不调用。
- ADR-20/18 `ref_databases`：部署期登记 `$BACMAP_HOME/refs/manifest.json`，其数据库（名称/版本/校验值）写入每次运行记录。
- MCP stdio 入口按 mcp 2.x API 重写（原 1.x `create_initialization_options` 从未可用）。
- 清理失效资源：`schemas.py` 中已删工具（validate_taxonomy/annotate/vpa_serotype/species_compare/db_setup/db_status）的 6 段死 schema；工具描述与 docs/tools 中残留的 `skill_view('hermes_bacmap:...')`（插件通道 v1.4.8 已删）改为 MCP 角色 prompt 指引。
- DBOS 系统库 URL 按 dbos 3.2 `system_database_url` 字段配置，
  绝对路径锚定 `$BACMAP_HOME/dbos.sqlite`（旧配置被静默忽略导致库落 CWD）。
- pixi.toml 自声明 editable 安装（`bacmap = { path = ".", editable = true }`），
  任意 CWD 均可 `import bacmap`。

## [0.1.0] - 2026-10-10

首个里程碑：hermes-bacmap 插件 → standalone 系统迁移**全部 10 步完成**。

### 新增
- Snakemake 9.27 工作流迁移（QC/组装/分型/AMR/毒力/报告，pixi 环境运行）。
- 工具注册表（29 → 23 工具，随外部化裁定逐步收缩）与 pydantic 参数模型。
- DBOS 任务引擎（analyze/curate/mine/write，断点恢复 + 审批流）。
- 六道门（分析结论、发布、MCP 直写、任务写、挖掘签字、引用门）全部实测拦截。
- MCP 服务器（20 个只读工具 + bacmap_submit_task/bacmap_task_status）与 Web 任务页。
- 智能体层：意图分类（Strata 实测 95/100）、沙箱执行器、LLM 网关（数据分级门控）。
- 本地流行特征库（baseline_releases）与 cohort MST（gmlst visual）。

### 变更（架构裁定，冻结文档 v1.4 → v1.4.8）
- v1.4.5：血清型扫描与判定整体迁入 gspec，bacmap `core/typing` 删除。
- v1.4.7：物种鉴定五模块外移 gside，4 个物种类工具删除；血清型三模块彻底放弃。
- v1.4.7：genome_annotator 外移（annotation 规则 `pending_external_tool` 占位）。
- v1.4.8：插件通道取消，仅保留 MCP。

### 验证
- V1 12 株金标准 ✅（3 项 MLST 方案演化 DIFF 已归因）
- V8 三次重跑 SHA256 一致 ✅；V10 gside 10/12（2 项 marker 法原理边界已归因）✅
- V11 六道门 ✅；V3 意图分类 95/100 ✅；V4 Hermes MCP 22 工具 ✅
- 测试基线 945 passed / 1 skipped；ruff、import-linter 契约全绿。
