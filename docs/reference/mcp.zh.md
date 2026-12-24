# MCP 参考

bacmap 运行一个 MCP 服务器，支持 stdio（默认）或 Streamable HTTP。客户端启动该进程，
并获得工具、提示词与资源。对话与模型选择由客户端负责；bacmap 只暴露领域工具与人工确认边界。

## 1. 传输与鉴权

| 传输 | 命令 | 鉴权 |
|---|---|---|
| stdio | `bacmap start mcp` | 操作系统进程边界；actor 为 `mcp-stdio:<profile>:<user>` |
| HTTP | `bacmap start mcp --transport http --host 127.0.0.1 --port 8765` | 强制 bearer token |
| unix socket | `bacmap start mcp --transport http --uds /run/bacmap-mcp.sock` | 强制 bearer token |

```bash
export BACMAP_MCP_TOKEN="$(openssl rand -hex 24)"
bacmap start mcp --transport http --host 127.0.0.1 --port 8765
# 客户端：http://127.0.0.1:8765/mcp，Authorization: Bearer <token>
```

HTTP 在没有 token 时拒绝启动，并拒绝非回环 `--host`（只能绑定 `127.0.0.1`、`::1`、
`localhost`，或改用 `--uds`）。DNS 重绑定防护只允许已配置的主机（默认回环）。

`--read-only` 移除任务/计划/记录的写工具；只保留读/计算与 capabilities。

## 2. Profile

每个服务实例一个 Profile，启动时固定：

```bash
bacmap start mcp                          # cloud（默认）
bacmap start mcp --profile local-trusted  # 要求 [mcp] allow_local_trusted = true
```

| Profile | 工具输出上限 | 任务消息 | 任务结果 |
|---|---|---|---|
| `cloud` | `[llm.data_policy].cloud_max_data_class`（默认 D1，最大 D2） | 不下发 | 门计数 |
| `local-trusted` | D4 | 完整 | 逐样本判定 |

客户端无法提权。如有需要，请使用两个实例（不同端口/token）。

## 3. 工具

具体可见性取决于 Profile；`bacmap_capabilities` 会报告实际生效的上限与
可计划的任务类型。

### 3.1 Capabilities

```json
// bacmap_capabilities → （节选）
{
  "server": "bacmap",
  "bacmap_version": "0.1.13",
  "api": "mcp",
  "profile": "cloud",
  "max_data_class": "D1",
  "read_only": true,
  "write_paths_available": false,
  "local_confirmation_available": false,
  "plannable_task_types": ["analyze", "reanalyze", "curate", "mine", "write", "research"],
  "recommended_write_path": "bacmap_create_plan -> user confirms in bacmap CLI/Web -> bacmap_get_plan -> bacmap_task_status",
  "long_running": "explicit task handles; callback_url or bacmap_task_notifications long-poll",
  "tasks_extension": "unsupported_by_sdk"
}
```

`read_only` 为 true 表示以 `--read-only` 启动（无写入/计划工具）；`local_confirmation_available`
仅在非只读的 stdio 实例上为 true。

### 3.2 计划

| 工具 | 参数 | 返回 |
|---|---|---|
| `bacmap_create_plan` | `tasks: PlannableTask[]`、`rationale?: string` | 含 `plan_id`、`version`、`state`、`plan_hash`、`confirm_url`、`next_step` 的计划 |
| `bacmap_revise_plan` | `plan_id`、`tasks`、`rationale?` | 新版本；旧版本被取代 |
| `bacmap_get_plan` | `plan_id`、`version?` | 计划状态、任务、哈希、`task_ids` |
| `bacmap_confirm_plan_locally` | `plan_id`、`version` | 仅 stdio；打开本地对话框展示完整计划参数/理由/输入指纹，仅创建计划的客户端可用；点击即确认 |

任务形状：

```json
{"task_type":"analyze","samples":["SAM-001"]}
{"task_type":"analyze","fasta_dir":"/abs/dir","species":"VPA"}
{"task_type":"analyze","fastq_dir":"/abs/dir","species":"SEN"}
{"task_type":"curate","scope":{"pathogen":"Salmonella"}}
{"task_type":"mine","objective":"...","script":"...","input_paths":["/abs/data"],"input_data_class":"D3","sandbox_image":"docker://python:3.12-slim","max_repairs":2}
{"task_type":"write","objective":"...","draft":"...","known_citations":[]}
```

规则：

- `analyze` 需要 `samples`/`fasta_dir`/`fastq_dir` 中恰好一项；
- 目录路径必须为绝对路径；`mine.input_paths` 必须为绝对路径；
- 一个计划最多包含 10 个任务；
- `mine.script` ≤20k 字符；`write.draft` ≤40k；
- 读取/修订仅限创建该计划的客户端；
- 模型无法确认；默认 `confirm_url` 指向 Web 计划页面。管理员显式配置 `[plans.auto_confirm]` 时，服务端可按策略自动确认。

### 3.3 任务

| 工具 | 参数 | 说明 |
|---|---|---|
| `bacmap_submit_task` | `task_type`（`analyze`/`curate`）、`samples?`、`scope?`、`callback_url?` | 兼容性直接提交；可选 loopback 回调，接收 step/进度/终态 POST |
| `bacmap_task_status` | `task_id` | 状态、步骤、消息（cloud 下脱敏）、failure 块；仅限本客户端任务 |
| `bacmap_task_result` | `task_id` | `finished`、`run_id`、门/计数；仅限本客户端任务 |
| `bacmap_task_cancel` | `task_id` | 仅限本客户端提交的任务或其自己的计划 |
| `bacmap_task_watch` | `task_id`、`callback_url` | 为已提交任务注册回调（同样归属校验） |
| `bacmap_task_notifications` | `after?`、`task_id?`、`plan_id?`、`wait_seconds?` | 持久 outbox 轮询；`wait_seconds` 0–30 长轮询下一条事件 |

```json
// bacmap_task_status → （cloud，失败）
{
  "task_id": "3f9c...",
  "state": "failed",
  "current_step": "pipeline",
  "message": "",
  "message_withheld": true,
  "failure": {
    "kind": "sandbox_unavailable",
    "suggested_fix": "安装 Apptainer 或 Podman 后重试；直通模式仅用于受控开发",
    "recovery_commands": ["pixi global install podman"]
  }
}
```

`bacmap_create_plan` 也接受 `callback_url`；watch 跟随计划，覆盖其提交的全部任务。回调
JSON 只含 D1 元数据——`task_id`、`kind`（`submitted|step|progress|finished`）、`state`、
`step`、`progress_pct`、`seq`、`plan_id`；任务 message 不含在内（可能含样本 ID/路径，D2）。
详情请用 `bacmap_task_status` / `bacmap_task_result`。

回调主机默认只允许 loopback；局域网智能体端点需设置 `BACMAP_NOTIFY_ALLOWED_HOSTS`。
周期进度默认每 `BACMAP_TASK_PROGRESS_INTERVAL_S`（600 秒）一条，按阶段 + 同类型历史任务
中位耗时估算；`estimated=false` 表示只有阶段下限。

### 3.4 记录（仅 `local-trusted`）

`bacmap_record_data` 提交一个 `record` 任务。参数：

```json
{"kind":"metadata","strain_id":"HZCPE-01","sample_id":"HZCPE-01",
 "fields":{"isolation_date":"2026-10-12","province":"Guangdong","sample_source":"food"}}

{"kind":"lab_result","strain_id":"HZCPE-01","category":"mic",
 "test_name":"meropenem","result":"0.25","unit":"mg/L","interpretation":"S"}

{"kind":"knowledge_import","title":"Paper","identifier":"PMID:12345678","entry_kind":"literature"}

{"kind":"knowledge_approve","entry_id":7}

{"kind":"specimen_assign","specimen_id":"A03-SN-001",
 "isolates":["A03-ISO-01"],"datasets":["A03-ISO-01__ilm__20261012"]}
```

调用以与其他任务提交相同的服务端主体返回 `{"task_id": "...", "kind": "...", "state": "running"}`；
随后用 `bacmap_task_status` 跟踪。

### 3.5 Research Workbench（P1）

| 工具 | 参数 | 说明 |
|---|---|---|
| `bacmap_research_capabilities` | 无 | P1 能力；所有 Profile 可用 |
| `bacmap_research_sessions` | `limit?` | D2；仅允许 D2 的 Profile |
| `bacmap_research_session` | `session_id` | D2；统计表、诊断与产物路径 |
| `bacmap_research_figure_spec` | `session_id` | D2；精确图片契约（数据、统计量、来源 ID、样式） |
| `bacmap_research_figure_recipes` | `executable_only?` | D2；版本化图片 recipe 及其状态 |
| `bacmap_research_figure_drafts` | `session_id` | D2；图片草稿、说明、反馈与状态（只读） |
| `bacmap_research_phylo_profile` | `alignment`、`dates_file?` | D3；仅 local-trusted；比对摘要 |
| `bacmap_research_phylo_plan` | `alignment`、`goal?`、`dates_file?` | D3；仅 local-trusted；类型化 ML/BEAST2 计划 |
| `bacmap_research_logistic` | `data_path`、`outcome`、`predictors` | D3；仅 local-trusted；多变量 logistic 回归 |
| `bacmap_research_power` | `p1?`、`p2?`、`baseline?`、`odds_ratio?`、`n1?`、`n2?`、`alpha?`、`power?`、`ratio?`、`session_id?` | D2；两比例的事先样本量/把握度 |
| `bacmap_research_plan` | `question`、`max_data_class?` | D2；问题 → DAG 草案（只提案，不提交） |
| `bacmap_research_dag_nodes` | `task_id` | D2；研究 DAG 的节点状态（只读） |
| `bacmap_research_dag_artifacts` | `task_id` | D2；研究 DAG 的内容寻址产物清单（只读） |

研究任务（ADR-23）：`bacmap_create_plan` 接受 `task_type=research`
（`analysis=session|advstats|dag`）；高级统计经类型化规格外部化（ADR-22），
研究 DAG 见 `docs/guide/research-workbench` §20。
| `bacmap_research_reporting_checklist` | `study_id` | D2；确定性 STROBE 草案 |
| `bacmap_research_request` | question、run_ids?、gene?、test_name?、analysis? 等 | D2+；只写请求草案，由 Web 人工确认 |
| `bacmap_research_requests` | `status?`、`limit?` | D2+；列出请求草案 |
| `bacmap_research_evidence` | `identifier` | D2；study/session/对象的证据链 |
| `bacmap_research_analyses` | `study_id`、`analysis_type?`、`limit?` | D2；持久化分析结果 |
| `bacmap_research_analysis` | `analysis_id` | D2；单条持久化分析结果 |

研究创建与自定义图片登记当前只经 CLI/Web/API；MCP 对研究会话只读。自定义图片在脚本经
`mine` 沙箱执行后用 `bacmap research figure attach` 登记。P1 产物为 `TEST/UNVERIFIED`
（open-test）或 `REVIEW REQUIRED`。

### 3.6 `bio_*` 工具

26 个注册工具记录在[工具注册表](tools.zh.md)中。在 `cloud` 下，只有数据级别在
上限之内的工具会被注册；在 `local-trusted` 下，全部 16 个读/计算工具可用。10 个
`write` 工具（含 `bio_analyze_pathogen`、`bio_generate_report`、输出落盘的
`bio_align`/`bio_samtools`/`bio_variant`/`bio_seq_ops`/`bio_fastq_qc`/`bio_seq_convert`/
`bio_blast`，以及 `bio_verify_result`）永不直接暴露；请使用任务/计划/记录。写导出表/图的
AMR 总结图工具同样仅在对话内可用，不作为 MCP 工具。

### 3.7 可选 gaxis 图表工具

配置 `BACMAP_GAXIS_URL`（以及可选的 `BACMAP_GAXIS_TOKEN`）后，bacmap 会以薄适配器
方式把本地/局域网的 gaxis MCP 服务挂成 `bacmap_chart_*` 工具（复现图表、图表配方、
从数据渲染等）。未配置或 gaxis 不可达时静默跳过，bacmap 行为不变。

- 工具按 gaxis 声明的数据级别与当前 MCP Profile 上限双重裁剪；超出上限的工具不会注册，
  调用时还会再检查一次。
- 默认只允许回环/私网/链路本地 gaxis 地址；公网端点需显式
  `BACMAP_GAXIS_ALLOW_REMOTE=1`，且只在 D0–D1 Profile 下可用。
- gaxis 适配器不改变任何 `bacmap_*` 工具，也不绕过计划/确认/证据链。
- gaxis 本身不在 bacmap 的默认分析路径；它只是可选的图表上游。

## 4. 提示词、资源与溯源查询工具

### 跨实验室溯源与 SNV 预警只读工具（D2，只读/计算）

当实例 Profile 允许 `DataClass.D2` 时暴露（默认 `cloud` D1 Profile 下隐藏；`local-trusted` 或
放宽至 D2 的 Profile 在 `--read-only` 与完整模式下均可用）。所有交换包操作严格限定在
`$BACMAP_HOME/exports/trace/` 内，绝不写库、不泄露宿主绝对路径：

| 工具名 | 效果 | 用途 |
|---|---|---|
| `bacmap_trace_list_exports` | READ | 列出已导出的 `.bacmap-trace.zip` 交换包及 cgMLST/SKF 元数据 |
| `bacmap_trace_inspect_export` | READ | 校验 SHA256 并查询单个交换包的 cgMLST 谱（可选位点编号）与 SKF 元数据 |
| `bacmap_trace_compare_export` | COMPUTE | 对 `exports/trace/` 中的交换包执行临时只读 `cgMLST + SKA2` 双模态比对（支持 `prefilter=auto\|cgmlst\|st\|none` 与 `prefilter_cgmlst_max` 预筛候选株） |
| `bacmap_trace_snv_alerts` | READ | 查询本地 CheckM2+gside 门控 SKA2 近缘 SNV 预警（`snv.sqlite`） |
| `bacmap_trace_snv_neighbors` | READ | 查询单株 SNV 档案、7 级 `snp_address` 与同物种最近邻 |

### 角色提示词与技能资源

| 类型 | 名称 | 用途 |
|---|---|---|
| 提示词 | `bacmap_role_<role>` | 全局原则 + 权限边界 + SKILL 指引 |
| 资源 | `skill://bacmap/<role>/SKILL.md` | 原始 SKILL.md，元数据包含 `sha256` |

角色：analyst、curator、miner、literature、writer、epidemiologist。执行领域工作前
先获取角色提示词。

## 5. 错误

在可能的情况下，MCP 工具失败会返回 JSON 信封，而不是传输层错误：

```json
{"code": "validation_error", "error": "directory not found: /data/run42"}
{"code": "not_found", "error": "no such task: ..."}
{"code": "conflict", "error": "plan hash mismatch ..."}
{"code": "forbidden", "error": "only the MCP client that created this plan may revise it"}
```

未知工具会被 SDK 拒绝。数据分级违规在注册时和调用时都会被拒绝。

## 6. 最小客户端对话

```text
1. bacmap_capabilities {}
2. bacmap_create_plan {"tasks":[{"task_type":"analyze","samples":["SAM-001"]}]}
3. （把 confirm_url 展示给用户；用户在 Web/CLI 中确认）
4. bacmap_get_plan {"plan_id":"..."}                  # → state=submitted, task_ids
5. bacmap_task_status {"task_id":"..."}               # 轮询
6. bacmap_task_result {"task_id":"..."}               # 门摘要 + run_id
```

客户端永远不会拿到可以确认计划或签署审批的工具。
