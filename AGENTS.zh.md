# AGENTS.md — 面向 AI 编码代理的工作指南

> English version (default): [AGENTS.md](AGENTS.md). 两版同步修改。

bacmap：本地病原菌基因组分析系统（单工作站、数据不出网、MCP-only 接入）。
本文件告诉任何在此仓库工作的 AI 代理：规则是什么、命令是什么、边界在哪里。

## 黄金规则（违反任何一条即返工）

1. **冻结文档是宪法**：`docs/concepts/frozen-design.zh.md`（v1.10.18）中标"冻结"的决策，
   修改必须在该文档第 10 节新增一条 `v1.10.x` 修订记录（原因、证据、迁移成本），
   并同步 `dev/research-framework-evidence.md` 的对应 §10.x 证据小节。
2. **依赖方向契约（ADR-02）**：`core/store/tools` 不得导入
   `agent/tasks/interfaces/workflow`；LLM 库只在 `agent.llm`、DBOS 只在 `tasks.engine`、
   MCP SDK 只在 `interfaces.mcp`/`store.knowledge`/`agent.llm`。import-linter（6 条契约）
   + `tests/unit/test_import_boundaries.py` 强制，改 imports 后跑
   `pixi run -e dev contracts`。
3. **类型安全**：禁止 `as any` / `@ts-ignore` 等价物（`# type: ignore`、
   静默 except、伪造可选性）。pydantic 模型在信任边界，内部用类型标注表达不变量。
4. **数据红线（ADR-16）**：D3/D4 永不出本地网络；cloud LLM 端点默认 D1、
   管理员最多放宽 D2。任何新代码涉及外发数据必须过 `DataPolicy` 检查。
5. **写操作唯一入口**：MCP 只暴露 read/compute 工具 + `bacmap_submit_task`；
   新工具的 `effect` 与 `output_data_class` 必须如实标注，写类工具不得直接注册进 MCP；
   MCP 按实例 Profile 裁剪数据级别（默认 `cloud`），提交者身份由服务端认定（v1.5）。
6. **生信分析外部化（ADR-20）**：只依赖基因组的分析一律外部工具
   （gside=物种鉴定、gspec=基因筛查/血清型、gmlst=MLST/cgMLST/MST），
   bacmap 只做编排、适配与"需结合本地数据的判定"。不要在 bacmap 里写生信算法。
7. **测试基线不得回退**：当前 2570 passed。删测试来"通过"是最严重违规。
   （v1.6.0 基线由 1546 调整为 1500、v1.6.1 再调整为 1489：前者因 ADR-21 移除内置会话助手时其专属测试随之删除，后者为清理仅被该助手使用的死代码；
   v0.2.0 移除旧 Jinja 任务台时删除其专属 HTML 页面/表单测试，基线由 2016 调整为 1995（API 覆盖保留）；
   v1.10.17 shi_sero 迁移新增 7 个测试、删除 8 个 ShigaTyper 专属测试，净基线 2002 → 2001；v1.10.18 gside 模式、灰色主题与报告校验新增 5 个测试，基线 2006；v1.10.19 DSH 挂载修复、报告可视化与 AI/NLI 章节新增 1 个测试，基线 2007；v1.10.20 daemon/cores 修复 + gspec JSON 迁移 + merge Annotation `__future__` 修复新增 14 个测试，基线 2021；v1.10.21 登记链接去重、研究页嵌入、figures4papers 技能与 run 冷产物压缩新增 7 个测试，基线 2028；v1.10.22 沙门 MLST 方案守卫与取消防唤醒守卫新增 10 个测试，基线 2038；v1.10.22 中断恢复（跨版本收养 + 暂停/恢复）新增 6 个测试，基线 2044；v1.10.23 流式两阶段（prelim 先行/注释垫底）新增 4 个测试，基线 2048；
   gvixb 3D 可视化集成（rebase 到 v1.10.23 基线）新增 12 个测试 + 冷产物压缩/旧布局回退 1 个测试，基线 2061；v1.10.24 智能体内嵌（配置/CSP/capabilities）新增 7 个测试，基线 2068；v1.10.24 别名自愈新增 3 个测试，基线 2071；
   报告 QUAST 质控可视化新增 2 个测试，基线 2073；`bacmap stop`/`restart` 新增 8 个测试，基线 2081；守护进程加固（握手/孤儿发现/DBOS 半迁移自愈）新增 13 个测试，基线 2094；Bakta v6 特征计数修复新增 2 个测试，基线 2096；Web 控制台 DNS rebinding 防护新增 4 个测试，基线 2100；MLST JSON 迁移（解析/消费方）新增 5 个测试，基线 2105；cgMLST/tgMLST JSON 迁移新增 3 个测试，基线 2108；运行记录真实耗时区间新增 7 个测试，基线 2115；部署本地配置覆盖（config.local.yaml）新增 3 个测试，基线 2118；VPA 毒力 VFDB 回退新增 2 个测试，基线 2120；v1.10.25 代码质量加固批次（恢复/取消/Web 边界/连接生命周期/契约兜底/前端类型）新增回归测试，基线 2138；身份模型 P1（specimens 表 + 影子迁移 + CLI）新增 17 个测试，基线 2155；身份模型 P2（Web/API 样本/菌株读取）新增 2 个测试，基线 2157；Dashboard 物种分层/VFDB 毒力拆分/样本关联/样本删除/集群全位点保留新增 16 个测试，基线 2173；控制台登录体验（Vue 登录页/状态/JSON 登录/登出 + 免鉴权路径）新增 4 个测试，基线 2177；报告抗原式按物种 + 组装质控可视化（seqkit/Nx/长度与 GC 分布）新增 14 个测试，基线 2191；完整报告独立页/目录导航/VPAI 环图 + 组装质控 GC 百分比修复新增测试，基线 2200；智能体任务反馈（outbox/回调/进度/Web toast）新增 6 个测试，基线 2206；数据列表统一分页（API offset/total + Web Pager + identity 分页）新增 5 个测试，基线 2211；历史结果索引回填（results reindex）新增 2 个测试，基线 2213；安全删除空菌株（isolate delete：链接计数/拒绝/CLI/API）新增 6 个测试，基线 2219；同名样本回填（specimen backfill：创建/幂等/dry-run/CLI）与模板无预置行新增 5 个测试，基线 2224；运行产物清理（purge：幂等/最新保护/活动任务/CLI/API）新增 10 个测试，基线 2234；CPE cgMLST cohort 目标守卫新增 4 个测试，基线 2238；gvixb 圈图 GC 轨道回填与 demo/no-cache 新增 2 个测试，基线 2240；研究编排层 P1-P6（算子注册表/类型化 DAG/内容寻址产物/线性执行器/检查点/中文报告算子/数字审计门/报告导出/自然语言计划器/沙箱脚本算子/环境构建/审核三档/IMRAD 稿/缓存并行重放回收/DAG API/Web 时间线）新增 82 个测试，基线 2240 → 2322；研究投稿包路由路径穿越修复新增 3 个测试，基线 2322 → 2325；数据库预检与按任务关闭注释新增 6 个测试，基线 2325 → 2331；partial reanalyze（base 解析/快照/阶段目标/记录/编排）新增 9 个测试，基线 2331 → 2340；测序数据列表组装指标（基因组大小/contigs/GC）新增 3 个测试，基线 2340 → 2343；列表按组装指标动态排序（sort/order + 缺失值后置）新增 1 个测试，基线 2343 → 2344；报告主题跟随控制台 cookie（显式参数优先）新增 1 个测试，基线 2344 → 2345；样本详情内嵌完整报告（embed 隐藏返回链接）新增 1 个测试，基线 2345 → 2346；gvixb 进化树 v2 载荷（SNP 队列元数据白名单/矩阵/距离）与 cgMLST 树入口撤下（307/410）新增 9 个测试，基线 2346 → 2355；gvixb 合同修复（注释 GC 必为数字、恢复 demo 预览页）新增 2 个测试，基线 2365 → 2367；Web 控制台原生 AG-UI 对话 P1（内置 pydantic-ai 后端 + 双形态 Vue 界面 + 多用户会话隔离）新增 28 个测试，基线 2432 → 2460（v1.10.57 gaxis 上游 +4、v1.10.58 前另有递进，详见冻结文档修订表）；Web 对话 P2 外部智能体适配器（DSH/OpenCode/Hermes/Pi 统一 AG-UI）新增 18 个测试，基线 2460 → 2478；管线步级实时推送（StepWatcher 产物监听含 reanalyze since 过滤 + 事件用户域过滤 + 渐进结果卡）新增 23 个测试，基线 2478 → 2501；里程碑自动解读（auto_interpret：扫描/授权/去重 + 迁移 9）新增 10 个测试，基线 2501 → 2511；外部智能体加固（pi 模型错误浮现 + 子进程池收割）新增 2 个测试，基线 2511 → 2513；本地账号/RBAC 与结果索引目录（users/sessions/tokens、owner 可见性、服务端分页/物种聚合）新增 15 个测试，基线 2367 → 2382；湿实验批量导入（batch record/extra 字段/XLSX-CSV 解析/列名映射/身份解析/空状态）新增 4 个测试，基线 2382 → 2386；Debug 双开关（cloud D4 配置/运行期复核/MCP cloud/无端点策略）新增 5 个测试，基线 2386 → 2391；四层湿实验存储/导入（specimen/library metadata、lab subject、四表导入、详情展示、删除清理）新增 7 个测试，基线 2391 → 2398；Web 导入提案/审核（import_jobs、上传/列表/approve/reject/withdraw、user 自带审核隔离）新增 2 个测试，基线 2398 → 2400；个人模式 hash-key 与 AI 映射建议（personal.json/owner 会话、ai_max_data_class、只读 advise）新增 12 个测试，基线 2400 → 2412；守护进程 home 归属修复新增 1 个测试，基线 2412 → 2413；湿实验管理闭环（replace/delete/lab update、/wetlab API、详情页编辑）新增 7 个测试，基线 2413 → 2420；多用户写闭环（编辑/新建提案、归属传递、迁移 7、imports prune）新增 8 个测试，基线 2420 → 2428；可选 gaxis 图表上游新增 4 个测试，基线 2428 → 2432；CLI 命令组缺子命令改为打印该层帮助（等价 -h，退出 0，未知子命令仍退出 2）并抽出 `interfaces/cli/parsers.py`，新增 2 个测试，基线 2513 → 2515（同批把 `test_missing_subcommand_rejected`/`test_start_without_target_rejected` 两个旧断言改写为新语义，非删除）；
v1.10.62 bio_align/bio_samtools/bio_variant 改标 WRITE（写类 4→7、MCP 暴露 23→20）新增 1 个测试，基线 2567 → 2568；控制台 UX 走查（样本列表 NULL 计数回退基因列表）新增 2 个测试，基线 2568 → 2570；控制台静态产物根文件（theme-init.js/favicon.svg）按真实 MIME 返回（修 nosniff 拒绝执行）与 LLM 端点 `extra_headers` 新增 3 个测试，基线 2515 → 2518；Web 控制台走查（鉴权关闭时的路由门禁 P0、AI 助手侧栏重做、任务表/详情可读性、旧路径重定向、SPA 壳缓存策略）新增 1 个测试，基线 2518 → 2519；任务进度出库（list/get 带 progress_pct/elapsed/eta）1 个 + LLM 凭据 `api_key_file` 与缺凭据可读错误 4 个测试，基线 2519 → 2521 → 2525；Sprint A（移动端筛选折叠、表格列控制、导入拖拽区、记录字段白名单 `/api/v1/records/schema`）新增 1 个测试，基线 2525 → 2526；登录 401 重定向放大循环修复（首帧外壳/登录页 401/api 伞文件白名单）新增 1 个测试，基线 2526 → 2527；交互式安装器 `docs/install.sh`（双语/三模式/tty 提示/dry-run）新增 7 个契约测试 + `bacmap update`（tag 语义：语义版本排序/升级与降级/ahead 不切换/脏工作区/依赖判定/迁移清单）新增 16 个测试（+2 参数化用例，实际 2560 → 2567）；同批并行提交（chat CSV 附件/长任务 gaxis/任意路径 opt-in）另有 12 个测试，基线 2532 → 2551；本批（品牌图标/三轮走查/Sprint A–C/登录循环修复）合计新增 8 个测试且无删除，实际基线 2526 → 2532；
   功能删除导致的合法调整，需在冻结文档修订记录与 CHANGELOG 中写明；不得借机删除保留功能的测试。）
8. **dev/ 目录不入库**：开发调研资料（证据/辩论）仅本地阅读（已 gitignore），
   架构等项目说明文档放 docs/ 并随仓库提交。
9. **文档双语制与及时同步**：英文为默认语言（README.md、docs/<name>.md），
   中文版带 `.zh.md` 后缀；站点由 `mkdocs-static-i18n` 在页面顶部提供中英切换
   （`/` 与 `/zh/`），源文件不再手写语言链接。仓库根目录的 `AGENTS.md` 与 `DESIGN.md`
   遵循同一方案（英文为默认版，中文在 `.zh.md`），两版必须同步修改。
   改文档时两版同步改，
   架构冻结文档以中文版（`docs/concepts/frozen-design.zh.md`）为权威（英文版为参考翻译）。
10. **功能变更必须同步文档**：新增或修改功能（工具、路由、任务行为、CLI、
    配置项）的同一批改动中，必须更新受影响文档——README 双语，以及
    `docs/getting-started|guide|concepts|operations|reference` 中对应的中英文页面
    （页面结构见 `mkdocs.yml` 的 nav）。
    提交前自查：这个行为变化用户能在文档里读到吗？读不到就先补文档。
    涉及冻结决策的另走第 1 条修订流程。

## 命令速查

```bash
pixi install                    # 运行时环境（default）
pixi run -e dev test            # pytest —— 注意必须 -e dev（default 无 pytest）
pixi run -e dev lint            # ruff（src + tests）
pixi run -e dev typecheck       # mypy（src/bacmap，ADR-02/规则 3）
pixi run -e dev contracts       # import-linter
pixi run -e web web-install     # Vue 控制台 npm ci（首次/锁文件变化）
pixi run -e web web-build       # 重建 static/console（产物随仓库提交）
pixi shell                      # 激活后可用 bacmap / gside / gspec / gmlst / snakemake
bacmap mcp --read-only          # 只读 MCP 服务器（安全冒烟；默认 cloud Profile）
```

教训（真实踩坑）：`pixi run test`（不带 `-e dev`）会落到系统 Python 的 pytest，
报 `No module named 'dbos'` 式收集错误——不是代码坏了，是环境用错。

## 代码结构导览（src/bacmap/）

| 子包 | 职责 | 关键约束 |
|---|---|---|
| `core/` | 领域模型、表定义 | 最底层，不依赖任何上层 |
| `store/` | GOM/知识库持久化 | 只依赖 core |
| `tools/` | 工具注册表 + 27 个 bio_* 工具 | 只依赖 core/store |
| `workflow/` | Snakemake 规则（12 个 .smk）与脚本 | pending_gspec 占位等外部工具；物种鉴定整体交 gside |
| `tasks/` | DBOS 任务引擎、门、特征库 | 唯一导入 dbos 的模块（ADR-02）；六类任务（analyze/curate/mine/write/record/research，ADR-23） |
| `agent/` | 意图分类、LLM 网关、任务内智能体（解读）、沙箱、仲裁 | 仅 `agent.llm` 导入 pydantic-ai |
| `application/` | 应用服务（v1.5）：`PlanService` 版本化计划、统一错误 | 不得导入 interfaces/agent |
| `research/` | 研究工作台：会话库、研究对象（Study/Cohort/Plan/Claim）、回归与统计适配 | 不得导入 agent/tasks/application/interfaces（ADR-02 契约） |
| `interfaces/` | mcp/（MCPServer）、web/（FastAPI + /api/v1 + Vue 3 控制台）、cli/（bacmap 命令）、tui/（Textual 任务台）、views.py（共享只读视图） | 最上层 |

前端源码在 `frontend/`（Vue 3 + Vite + TS）；构建产物落
`src/bacmap/interfaces/web/static/console/`。Node 只在 `web` pixi 环境构建期使用，
运行期由 FastAPI 托管静态文件（ADR-01：不引入运行时 Node）。

## v1.6 方向（ADR-21，改动前必读）

- 面向用户的对话交互由外部 Harness（Hermes / Pi / DSH）经 MCP 承担；**内置会话助手已于 v1.6.0 移除**
  （CLI ask/chat、Web /assistant、TUI 对话与计划确认）。不要重建对话 UI；任务内 pydantic-ai 智能体（解读、sandbox）保留。
- 计划确认与审批只在 bacmap 自有界面（Web/CLI）完成；MCP elicitation、Harness 工具审批不是确认证据。
  外部智能体的写入路径是 `bacmap_create_plan` → 人在 `bacmap plan confirm` 或 Web `/plans` 确认
  （`application/plans.py::PlanService` 是 CLI/Web/MCP 共用实现，不要在接口层另写一套）。
- 计划/任务关键转换写领域事件（`tasks/events.py`）；对外 JSON 接口放 `/api/v1`（`interfaces/web/api.py`），
  错误用 `application/errors.py` 的统一码。
- 接 Harness 的步骤与实测记录见 `docs/guide/agent-plans.md`（含 Hermes 0.17 全新 data root 引导失败的上游问题）。
- SQLite 表结构变更一律走 `store/migrations.py` 的编号迁移（只追加，不改已发布迁移）；
  不再新增裸 `CREATE TABLE IF NOT EXISTS` 式建表。

## 外部工具依赖（pixi [pypi-dependencies]）

- `gside ==0.2.4`、`gspec ==0.10.6`、`gmlst ==0.6.3`、`gseek ==0.10.5`：PyPI 发布版
- `gmeta ==0.1.2`：mNGS 宏基因组分析与监测报告（可选依赖，不进入默认分析路径）
- `gaxis`（git rev `3db0d47`）：可选图表 MCP 上游，仅配置 `BACMAP_GAXIS_URL` 时暴露
  `bacmap_chart_*` 工具；未安装/未配置时静默跳过
- 升级这些工具后必须复核：CLI 接口签名 + bacmap 侧解析器 + V10 式单株冒烟
- 长读组装：`flye >=2.9.5`、`unicycler >=0.5.1` 已加入 conda 依赖（0.1.5）；
  `trycycler` 因 conda 包要求 Python <3.11（bacmap 为 3.12）需另行安装，规则保留为高级路径
- 注释：`bakta >=1.12`、`eggnog-mapper >=2.1.12`（conda）与 `quast >=5.2`（PyPI）；
  AMRFinderPlus 升级到 `>=4.2.7`，既作为 Bakta 1.12 内部 AMR 专家系统依赖，也保留
  直接 `amrfinder` 规则用于 AMR 基因 + 点突变检出；gspec `ncbi` 提供同一
  Reference Gene Catalog 的存在性筛查（不含点突变）。旧 `abricate` 依赖已移除
  （相关规则早已改为 `gspec screen`）。
  数据库用 `scripts/setup_annotation_dbs.py` 下载，路径可用 `BACMAP_BAKTA_DB` /
  `BACMAP_EGGNOG_DATA_DIR` 覆盖；`BACMAP_ANNOTATION_ENABLED=0` 可关闭注释

## 已知占位（等外部能力就绪后替换）

| 位置 | 占位值 | 等待 |
|---|---|---|
| `workflow/rules/dec_shigella.smk` 血清型 | `pending_gspec` | gspec 血清型子命令 |
| `collect_summary.py` VPA 毒力（tdh/trh/tlh） | 无 `vpa_vf` 命中时回退 VFDB screen（`database: vfdb`） | gspec 新版提供 `vpa_vf` 库 |

> 物种与分类学鉴定已整体由 gside 承担（`species_identify` 规则 + `species_mode` 档位），
> 原 `species_ani`/`species_sourmash`/`taxonomy`/`vpara_targets` 占位规则已删除（v1.4.10）。
> v1.4.41 起 `vpara.smk` 亦已删除：VPA 毒力标记（tdh/trh/tlh）用官方 gspec `vpa_vf`
> 库、O/K 血清型用 `vpa_ok`，与其它物种一样经通用 `gspec_typing` 规则 + registry
> 库清单路由——pipeline 面向 `core/pathogens.yaml` 全部登记病原菌，不再有逐菌
> 专用 smk 规则与打包私有库。
> 高级统计（混合效应/IPTW/匹配/生存）自 v1.10.11 起外部化（ADR-22）：bacmap 从
> 类型化规格渲染 R 脚本、在 `bacmap-stats:r45` 镜像沙箱执行；主环境无统计模型库。

## 工作流（改动前必读）

1. 动手前读冻结文档中对应 ADR 条款；不确定是否冻结 → 当作冻结处理。
2. 完成后：`pixi run -e dev test && pixi run -e dev lint && pixi run -e dev typecheck && pixi run -e dev contracts`
   四绿才算完（CI `.github/workflows/ci.yml` 同序执行）；涉及行为变化的补证据小节（evidence §10.x，编号顺延）；
   按第 10 条同步文档后跑一次 `pixi run -e dev docs-build` 确认文档站可构建。
3. 提交信息跟随仓库风格（简短祈使句）；不主动 commit/push，除非用户明示。
4. 版本号：`vX.Y.Z`（冻结架构文档修订）与程序版本（`pyproject.toml`/`pixi.toml`）互相独立。
   文档修订不要顺手改程序版本；程序版本由用户裁定后显式升级（当前 0.1.11）。
