# 配置参考

配置由**环境变量 + 一个 TOML 文件**组成（不是 YAML），另有一个可选的 YAML 覆盖层用于
按工具选择参考数据（§13）。数据路径绝不从源码树推导（ADR-03）。当配置文件不存在时，
使用内置默认值。

配置模板：仓库根目录的 [`config.example.toml`](https://github.com/indexofire/bacmap/blob/main/config.example.toml)，
或运行：

```bash
bacmap config init          # 写入 $BACMAP_HOME/config.toml
bacmap config init --user   # 写入 ~/.config/bacmap/config.toml
bacmap config init --project # 写入当前目录 config.toml（源码检出已 gitignore）
bacmap config path          # 显示当前实际读取的文件
```

配置文件解析顺序：

1. `BACMAP_CONFIG` 显式指定的文件；
2. `$BACMAP_HOME/config.toml`（已存在的旧形态继续兼容）；
3. `$XDG_CONFIG_HOME/bacmap/config.toml`，未设置 XDG 时为
   `~/.config/bacmap/config.toml`；
4. 都不存在时使用内置默认值。

项目内 `config.toml` 不会被自动发现；这是有意的（ADR-03）。复制模板到项目根目录后，
运行前设置：

```bash
export BACMAP_CONFIG="$PWD/config.toml"
```

## 1. 环境变量

| 变量 | 默认值 | 含义 |
|---|---|---|
| `BACMAP_HOME` | `~/.local/share/bacmap` | 数据根目录 |
| `BACMAP_CONFIG` | 见解析顺序 | 显式配置文件路径；适合项目内临时配置 |
| `BACMAP_DATA_DIR` | `$BACMAP_HOME/data` | 元数据/参考数据库 |
| `BACMAP_DB_PATH` | `$DATA_DIR/bacmap.sqlite` | 菌株元数据 + 化验结果 |
| `BACMAP_GOM_DB` | `$BACMAP_HOME/gom.sqlite` | GOM、数据集、菌株索引 |
| `BACMAP_RUNS_DB` | `$BACMAP_HOME/runs.sqlite` | 运行记录 |
| `BACMAP_RESULTS_DIR` | `$BACMAP_HOME/results` | 结果 |
| `BACMAP_WORKFLOWS_DIR` | `$BACMAP_HOME/workflows` | 已部署的工作流 |
| `BACMAP_WORKFLOW_STATE_DIR` | `$BACMAP_HOME/workflow_state` | Snakemake 状态/日志 |
| `BACMAP_REFS_DIR` | `$BACMAP_HOME/refs` | 外部数据库 + manifest |
| `BACMAP_ENV_LOCK` | `$BACMAP_HOME/pixi.lock` | 计入运行记录的环境锁 |
| `BACMAP_WEB_URL` | `http://127.0.0.1:8800` | 计划 `confirm_url` 的基地址 |
| `BACMAP_TASK_NOTIFIER` | `1` | `0` 关闭周期任务通知 |
| `BACMAP_TASK_PROGRESS_INTERVAL_S` | `600` | 周期进度间隔（秒） |
| `BACMAP_NOTIFY_ALLOWED_HOSTS` | — | 额外允许的回调主机（loopback 始终允许） |
| `BACMAP_MCP_TOKEN` | — | MCP HTTP 的 bearer token |
| `BACMAP_WEB_TOKEN` | — | Web/API 的 bearer token |
| `BACMAP_WEB_AUTH` | `bearer` | `bearer`、`cookie`、`personal`（访问密钥）或 `accounts`（本地账号 + admin/researcher/analyst/user 角色） |
| `BACMAP_WEB_SECRET` | 由 token 派生 | 旧 cookie 模式的 HMAC 密钥（accounts 模式使用服务端随机会话） |
| `BACMAP_WEB_COOKIE_SECURE` | 关 | `1` 给 cookie 加上 `Secure` |
| `BACMAP_WEB_ALLOWED_HOSTS` | — | Web 控制台额外接受的 `Host` 名（逗号分隔；反向代理/局域网域名）；回环名与绑定地址始终放行；`*` 仅在启用 Web 鉴权时关闭校验 |
| `BACMAP_LANG` | — | CLI 显示语言覆盖（`en`/`zh`）；优先于 `[ui].language` |
| `BACMAP_TOOL_SELECTION` | — | 显式 `tool_selection.yaml` 覆盖层路径（§13） |
| `BACMAP_DB_SELECTION` | — | 旧版 gspec-only 覆盖层路径（加载时翻译为 `tool_selection.yaml`） |
| `BACMAP_LITERATURE_ONLINE` | 关 | 可选 DOI/PMID 元数据查询（Crossref/PubMed/Europe PMC）；出网仅标识符（D0/D1）；默认关闭 |
| `BACMAP_RESEARCH_PROFILE` | `research` | Research Workbench 默认治理 Profile（`open-test`/`research`/`publication`） |
| `BACMAP_DEBUG` | 关 | **仅开发**：显式覆盖 `[debug].enabled`；`1` 开启，`0` 关闭。关闭 Web 鉴权/CSRF、计划确认、任务审批、门、MCP Profile 限制、Research Claim/发表门与沙箱回退。默认仍阻止 D3/D4→cloud；仅与 `BACMAP_DEBUG_ALLOW_CLOUD_D4=1` 同开时才允许 cloud 配置到 D4。 |
| `BACMAP_DEBUG_ALLOW_CLOUD_D4` | 关 | **危险调试开关**：仅在 `BACMAP_DEBUG` 开启时生效；同时允许 `agent.llm` 与 MCP `cloud` Profile 的 D4；`local-trusted` 不受影响。默认关闭，仅环境变量（不写入 config.toml）。数据发出后不可撤回。 |
| `BACMAP_BENCHMARK_DATA` | — | Research 科学基准的本地公共数据快照；可指向单个数据集目录，或包含 `bvbrc_kpn_meropenem`/`osf_n78q3` 的父目录 |
| `BACMAP_ALLOW_UNSANDBOXED` | 关 | `1` 允许直接执行（仅开发） |
| `CHECKM2_DB` / `CHECKM2DB` | — | CheckM2 数据库目录；预检/验证同时接受两个名字并同步别名（gside validate 读取 `CHECKM2DB`；两者同时设置时预检优先 `CHECKM2DB`） |
| `GTDBTK_DATA_PATH` / `GTDBDB` | — | GTDB-Tk 参考数据目录；两个别名均可接受并同步（gside 先读 `GTDBTK_DATA_PATH`，再读 `GTDBDB`） |
| `BACMAP_TAXONOMY_BIN` | — | 显式指定独立 `taxonomy` 环境的 `bin` 目录；否则自动探测同级 `.pixi/envs/taxonomy/bin` 或 `~/.pixi`/`~/.bacmap` 回退路径 |
| `BACMAP_GTDBTK_NCBI_METADATA` | — | 供 `gtdbtk`/`all` 做 NCBI 翻译的 GTDB `bac120_metadata.tsv.gz` 路径（默认 `$BACMAP_HOME/refs/gside/bac120_metadata.tsv.gz`）；模式或升级阶梯可调用 `gtdbtk`/`all` 时必填；提供完整 NCBI 谱系与 `ncbi_species`（bacmap 优先采用；gside 也默认将 GTDB 物种转换为 NCBI） |
| `BACMAP_SPECIES_ESCALATION` / `BACMAP_TAXONOMY_VALIDATION` | — | 任务引擎为每次 analyze 注入的 `1`/`0` 布尔覆盖；通常通过任务选项或工作流配置设置 |

`--home` 按命令覆盖 `BACMAP_HOME`。`--token-env` 更改 Web/MCP
token 所在的环境变量名。

## 2. `config.toml` 概览

```toml
[llm.data_policy]
cloud_max_data_class = "D1"
ai_max_data_class = "D4"

[llm.endpoints.strata]
location = "local"
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3.8-flash-next-iq3_xxs"

[llm.routing]
interpretation = "strata"

[llm.resources]
co_located = true
min_free_ram_gb_for_heavy_steps = 24.0

[ui]
language = "en"

[mcp]
allow_local_trusted = false

[debug]
enabled = false

[plans.auto_confirm]
enabled = false
task_types = ["analyze"]
max_samples = 20
max_tasks = 10
allow_directory_ingestion = false
allow_scripts = false
allow_drafts = false
```

## 3. LLM 端点

端点兼容 OpenAI 协议。多个端点可以并存；`[llm.routing]` 按名称把用途映射到
端点。

### 3.1 端点键

| 键 | 默认值 | 说明 |
|---|---|---|
| `location` | `local` | `local` / `lan` / `cloud`；cloud 受数据分级约束 |
| `base_url` | 必填 | OpenAI 兼容的 base URL |
| `model` | 必填 | 模型名称 |
| `kind` | `openai_compatible` | 保留 |
| `tier` | `T2` | 能力档位；角色声明最低要求 |
| `max_concurrency` | `1` | 每端点信号量（本地模型通常需要 1） |
| `api_key_env` | — | 存放密钥的环境变量**名** |
| `api_key_file` | — | 密钥文件路径（`0600`，单行）；与 `api_key_env` 同时声明时**文件优先**，用于 daemon/systemd 这类拿不到 shell 环境的场景 |
| `enabled` | `true` | 不删除即可停用 |
| `supports_tools_with_schema` | `false` | 端点能力元数据 |
| `constrained_decoding` | `false` | 能力元数据 |
| `request_timeout_s` | `300` | 每请求超时 |
| `admin_url` | — | Strata `/load` `/unload` 管理端点 |
| `extra_headers` | `{}` | 额外 HTTP 头（子表），供代理类端点使用；如 opencode-go 要求 `x-opencode-session`，缺头直接 `400` |

### 3.2 路由

```toml
[llm.routing]
interpretation = "deepseek"          # 由 agent/interpret.py 使用
```

如果某个用途没有路由，则使用第一个已启用的端点，并记录一条警告。请显式固定路由，
以避免意外的云端外发。

### 3.3 数据策略

```toml
[llm.data_policy]
cloud_max_data_class = "D1"   # 默认 D1 或 D2；D3/D4 仅 debug 双开关时允许
ai_max_data_class = "D4"      # AI 总上限（D0–D4）；组织模式可收紧
```

网关在发送前比较载荷分级，超过上限时抛出 `DataClassViolationError`。
`cloud_max_data_class` 无法通过配置提高到 D2 以上（debug 双开关除外）。
`ai_max_data_class` 是跨端点的总上限，实际生效级别取
min(AI 总上限, 端点位置策略, 角色 `max_data_class`)；设为 D2 后本地端点也会
拒收 D3/D4，导入映射顾问自动退回仅 schema/聚合。

### 3.4 资源（ADR-17）

```toml
[llm.resources]
co_located = true
min_free_ram_gb_for_heavy_steps = 24.0
```

当模型与流水线共享同一主机时，重型步骤可以请求卸载模型。若模型运行在
别处，请设置 `co_located = false`。

## 4. MCP

```toml
[mcp]
allow_local_trusted = false   # 必须是布尔 true 才能启动 --profile local-trusted
```

MCP 服务器默认使用 `cloud` Profile。Profile 的上限同样是
`cloud_max_data_class`。见 [MCP 参考](mcp.zh.md)。

## 4.1 开发调试模式

调试模式也可以持久写入配置文件，不必每次导出环境变量：

```toml
# $BACMAP_HOME/config.toml
[debug]
enabled = true
```

优先级：`BACMAP_DEBUG` 显式设置 > `[debug].enabled`。因此配置文件开启后，可以用
`BACMAP_DEBUG=0` 临时关闭：

```bash
BACMAP_DEBUG=0 bacmap doctor
```

配置文件开启是**持久状态**；`bacmap doctor` 会输出 `debug=warn`。生产环境不得开启。
默认不放宽 ADR-16 数据红线：D3/D4 仍不得发往 cloud LLM 端点。仅在额外设置 `BACMAP_DEBUG_ALLOW_CLOUD_D4=1` 时，`agent.llm` 与 MCP `cloud` Profile 才允许 cloud D4；`local-trusted` 不受此例外影响。

## 5. 计划

默认关闭自动确认；开启后仍按下方条件 fail-closed。

```toml
[plans.auto_confirm]
enabled = false
task_types = ["analyze"]       # 可选：analyze / curate / mine / write
max_samples = 20               # analyze 且使用 samples 列表时的上限
max_tasks = 10                 # 单个计划任务数上限（硬上限也是 10）
allow_directory_ingestion = false
allow_scripts = false
allow_drafts = false
```

默认策略与 v1.9 兼容：仅自动确认满足以下条件的 `analyze` 计划：

- 引用非空的、已登记的 `samples` 列表；
- 不使用 `fasta_dir`/`fastq_dir`；
- 样本数量不超过 `max_samples`。

管理员可显式放宽用于自动迭代：

| 配置 | 放宽内容 | 仍然保留的安全边界 |
|---|---|---|
| `task_types` | 允许自动确认的任务类型 | 未列出的类型仍需人工确认 |
| `allow_directory_ingestion` | 自动确认目录直入 analyze | 输入指纹仍会在确认前复核 |
| `allow_scripts` | 自动确认 `mine` 计划 | 脚本仍在无网络沙箱执行，产物仍过挖掘门 |
| `allow_drafts` | 自动确认 `write` 计划 | 引用门仍强制，导出仍需人工签 |
| `max_tasks` | 多任务计划 | 超过上限 fail-closed |

`mine` 必须同时配置 `task_types` 包含 `mine` 与 `allow_scripts = true`；
`write` 必须同时包含 `write` 与 `allow_drafts = true`。任何配置值非法都会回退为
“需要人工确认”。自动确认的审计 actor 为 `policy:auto-confirm`。

例：全自动 analyze + mine 迭代（管理员显式选择）：

```toml
[plans.auto_confirm]
enabled = true
task_types = ["analyze", "mine"]
max_samples = 100
allow_directory_ingestion = true
allow_scripts = true
```

注意：任务内的审批门不因此消失。`curate` 发布、`mine` 产物签字、`write` 导出、
分析结论复核仍可能进入 `awaiting_approval`，需要人在 bacmap 的可信界面处理。

## 6. 样本注册

`samples.tsv` 是数据文件，不是 `config.toml`：

```tsv
sample	species	R1	R2	longread	assembly	isolate	platform	checksum
SAM-001	SEN	gs/SAM-001/SAM-001_R1.fastq.gz	gs/SAM-001/SAM-001_R2.fastq.gz			SAM-001	ilm	<sha256>
ONT-ONLY-001	VPA			gs/ONT-ONLY-001/ONT-ONLY-001.fastq.gz		ONT-ONLY-001	ont	<sha256>
```

列语义、命名、冲突与注册见[数据与身份](../guide/data.zh.md)。
`longread` 存放 ONT/PacBio FASTQ：单独存在走 flye，与 `R1`/`R2` 同时存在走 unicycler 混合组装。
在 `--fastq-dir` 目录登记时，与短读同前缀的长读文件（如 `S1.fastq.gz`、`S1_ont.fastq.gz`、
`S1_nanopore.fastq.gz`、`S1_lr.fastq.gz`）会自动合并到同一混合样本行；ONT 探测优先识别
FASTQ 头特征（UUID / `runid=` / `ch=`），避免已过滤 `<1kb` 的 Nanopore 读长被误判为 PacBio HiFi。
Flye 默认不传 `--min-overlap`（交由 Flye 自动选择 `[auto]`），可在 `config.local.yaml`
的 `tools.flye.min_overlap` 或单任务 `tool_params.flye` 中覆盖。

## 7. 目录与数据库布局

```text
$BACMAP_HOME/
├── config/               # config.toml、可选的 tool_selection.yaml
├── data/                 # bacmap.sqlite, knowledge.sqlite
├── results/runs/<task_id>/...
├── workflows/bacmap/     # 已部署的 DAG + samples.tsv
├── workflow_state/       # logs/state
├── gs/                   # 原始输入（约定）
├── workspaces/<task_id>/ # mine 工作区
├── runs/<run_id>/run_manifest.json
├── refs/manifest.json
├── tasks.sqlite
├── dbos.sqlite
├── runs.sqlite
├── gom.sqlite
└── baseline.sqlite
```

## 8. 外部数据库

每次运行的记录都会读取 `refs/manifest.json`：

```json
{"databases": [
  {"name": "gspec:card", "version": "3.2.6", "checksum": "sha256:..."},
  {"name": "gmlst:senterica_2", "version": "2026-09", "checksum": "sha256:..."}
]}
```

文件缺失或格式错误时得到空列表；bacmap 不会猜测版本。

工作流级默认值在部署目录的 `workflows/bacmap/config/config.yaml`（可由
`config.local.yaml` 覆盖）：`species_mode`（单档或 `+` 多档组合，如 `marker+ani`）、`species_escalation`、`species_mode_max`、
`species_db`（单个/逗号分隔字符串或 YAML 选择器列表，如 `["marker:cpin", "ani:default"]`）、`species_ncbi_metadata`、`species_threads`、`taxonomy_validation`、
`taxonomy_threads`、`resources.checkm2_mb` 与 `resources.gtdbtk_mb`。逐任务 analyze 选项
（CLI/API/计划/Web 抽屉/流程编排 `species` 节点）优先于这些默认值；详见
[物种鉴定与组装验证](../guide/tasks.zh.md#species-identification-and-assembly-validation)。

同一 `config.yaml` 还包含 `genome_qc` 与 `snv` 配置段：

#### `genome_qc`（CheckM2 红/黄/绿三档基因组质控门）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `genome_qc.enabled` | `null` | `null` 时自动跟随 `snv.enabled`（默认开启）；可显式设为 `true`/`false` 独立开关 |
| `genome_qc.block_red_downstream` | `true` | 红色基因组是否硬阻断进入同次下游规则及 `reanalyze`/`curate`/SNV/trace/Research/热点 |
| `genome_qc.green_min_completeness` | `95.0` | 绿灯（通过）最低完整度（%） |
| `genome_qc.green_max_contamination` | `10.0` | 绿灯（通过）最高污染度（%） |
| `genome_qc.yellow_min_completeness` | `90.0` | 黄灯（风险）下限完整度（%）；低于该值判为红灯（未通过） |
| `genome_qc.yellow_max_contamination` | `20.0` | 黄灯（风险）上限污染度（%）；高于该值判为红灯（未通过） |

#### `snv`（CheckM2 + gside 双门控 SKA2 增量 SNV 溯源预警）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `snv.enabled` | `true` | 启用 `checkm2_qc` 与 `snv_ska_build` 规则（不阻塞 prelim 初报） |
| `snv.kmer_size` | `31` | `ska build` 使用的奇数 split k-mer 长度（范围 `[15, 63]`） |
| `snv.threads` | `4` | `ska build` 线程数 |
| `snv.checkm2_min_completeness` | `90.0` | 允许进入 SKA2 的 CheckM2 最低完整度（%） |
| `snv.checkm2_max_contamination` | `10.0` | 允许进入 SKA2 的 CheckM2 最高污染度（%） |
| `snv.min_shared_fraction` | `0.8` | 触发近缘 SNV 预警所需的最低共享位点比例 |
| `snv.alert_snp_threshold` | `10` | 默认近缘 SNV 预警阈值（SNP 数） |
| `snv.alert_thresholds` | `{SAL: 5, SEN: 5, ECO: 10, KPN: 15, VPA: 15, LMO: 7}` | 按物种覆盖的近缘 SNV 预警阈值 |

仅当 `contigs.fasta` 同时通过 CheckM2 质控与 gside 物种鉴定门（已识别物种，非 `UNK`）时才会执行
`ska build`；任一门未通过则记为 `status="skipped_gate"` 且不生成 `.skf` 草图。当开启
`taxonomy_validation=true` 时，`checkm2_qc` 自动复用 `{sample}/taxonomy/validation.json` 中的
CheckM2 指标避免重复运行；`ska2`（`ska`）已随默认 `pixi` 运行环境一并安装，若在自定义环境中尚未安装
`checkm2`/`CHECKM2DB` 或 `ska`，阶段仍会优雅降级为 `status="skipped_tool"` 而不会中断分析流程。

## 9. Web 与 API 鉴权

```bash
export BACMAP_WEB_TOKEN="$(openssl rand -hex 24)"
export BACMAP_WEB_AUTH=cookie          # 可选的浏览器登录
export BACMAP_WEB_SECRET="..."         # 可选的显式 HMAC 密钥
export BACMAP_WEB_COOKIE_SECURE=1      # 位于 TLS 之后
bacmap start web --host 127.0.0.1 --port 8800
```

- 非回环主机且无 token 时拒绝启动。
- Bearer 模式用于 API 客户端；浏览器无法设置该请求头。
- Cookie 模式增加控制台登录页 `/console/login`（Vue）、签名的 `HttpOnly` 会话，以及 POST 的 CSRF；
  登录后顶栏显示操作员令牌指纹与登出按钮。旧 `/login` 页面保留为兼容/说明页。
- `BACMAP_WEB_URL` 控制计划的 `confirm_url`（默认回环）。
- `$BACMAP_HOME/web.env`（0600）可持久化 `BACMAP_WEB_TOKEN` 与
  `BACMAP_WEB_AUTH=cookie`，`bacmap restart` 自动加载；已存在的环境变量优先。

任务通知：Web/MCP 进程内的通知器负责投递 `callback_url` POST，并按 `BACMAP_TASK_PROGRESS_INTERVAL_S` 写入周期进度。回调默认只允许 loopback；局域网智能体需在 `BACMAP_NOTIFY_ALLOWED_HOSTS` 列出主机。`BACMAP_TASK_NOTIFIER=0` 可关闭后台通知器。

## 10. 沙箱

| 设置 | 默认值 | 说明 |
|---|---|---|
| backend | Apptainer → Podman | 运行时自动检测 |
| 镜像 | `mine.sandbox_image`，默认 `docker://python:3.12-slim` | 每个计划单独指定；没有环境变量 |
| `BACMAP_ALLOW_UNSANDBOXED` | 关 | 直接在宿主机执行；仅开发 |
| 网络 | 无 | 由容器后端强制 |
| 挂载 | results/GOM/datasets 只读 | 仅声明的输入路径 |

不支持 Docker。没有可用后端时，`mine` 会以 `sandbox_unavailable` 失败。
Rootless Podman 在没有可用 systemd 会话时会自动用 `--cgroup-manager=cgroupfs` 重试一次；
沙箱同时把 `USER`/`LOGNAME` 对齐到真实账户，确保 subuid/subgid 范围可解析。镜像需先在本地存在
（运行前 pull）。

### 10.1 `[research]`：研究编排层（P4）

```toml
[research.env]
allow_network = false          # true 才允许 env.build 拉包/构建
mirrors = []                   # 镜像源白名单（构建仅使用这些源）
proxy = ""                     # 可选 HTTP(S) 代理

[research.approval]
code_review = "always"         # always | plan | off
```

| 设置 | 默认值 | 说明 |
|---|---|---|
| `env.allow_network` | `false` | 关闭时 `env.build` 直接拒绝；分析节点始终 `--network none` |
| `env.mirrors` | `[]` | 非空才允许联网构建；PIP/apt 源由它决定 |
| `env.proxy` | `""` | 构建容器的 HTTP(S) 代理 |
| `approval.code_review` | `always` | `always`=自写脚本需单独签字；`plan`=计划确认即授权；`off`=不额外审核（仅 debug/自担风险） |

约束：这三个值只能由本机用户改配置文件；MCP 与外部 Harness 没有修改入口。
`open-test`/`research`/`publication` 的既有门不受影响。

## 11. 校验与失败行为

- 类型化段中的未知 TOML 键会被拒绝（pydantic `extra="forbid"`）。
- `cloud_max_data_class` 高于 D2 是解析错误（debug 双开关除外）。
- `ai_max_data_class` 必须是 D0–D4；超过当前上限的 AI 载荷在发送前被拒绝。
- 无效的 `plans.auto_confirm` 策略（`max_samples`/`max_tasks`/`task_types`/开关）会禁用自动确认（故障安全）。
- 比代码更新的数据库会被拒绝；请恢复匹配的备份，而不是降级。
- `config.toml` 只能包含密钥环境变量的名称，绝不能包含密钥本身。

## 12. 显示语言

| 设置 | 默认值 | 说明 |
|---|---|---|
| `[ui].language` | `en` | CLI 帮助与提示文案的语言；`en` 或 `zh`（大小写不敏感） |
| `BACMAP_LANG` | — | 环境变量覆盖；优先于配置文件 |

非法或缺失的取值确定性回落 `en`（与 `[debug]` 的容错口径一致）。该设置只影响
CLI 帮助、提示与消息——数据、报告与 JSON 输出不受影响。

## 13. 工具参考数据选择（`tool_selection.yaml`）

`core/pathogens.yaml` 是包内的物种→参考数据默认映射，**用户不直接编辑**；本地选择写入
YAML 覆盖层，升级时不会丢失：

| 层 | 位置 |
|---|---|
| 包内默认值 | `core/pathogens.yaml`（gspec 库、gmlst scheme） |
| 用户/项目覆盖层 | `$BACMAP_HOME/config/tool_selection.yaml`、`BACMAP_TOOL_SELECTION`、工作流 `tool_selection` 键，或 `bacmap selection --selection PATH` |
| 运行时物种判定 | `species/species_id.json`（gside；仅工作流） |

覆盖层解析顺序：显式路径 → `BACMAP_TOOL_SELECTION` → 旧 `BACMAP_DB_SELECTION` →
`$BACMAP_HOME/config/tool_selection.yaml` → `$BACMAP_HOME/config/db_selection.yaml`。旧文件
（`bacmap.db_selection/1`）按 gspec-only 别名读取并在加载时告警。

Schema `bacmap.tool_selection/1`：

```yaml
schema: bacmap.tool_selection/1
defaults:                        # 可选：条目省略 `mode` 时的合并模式
  gspec: {mode: extend}          # extend（默认）| replace
  gmlst: {mode: extend}
species:
  VPA:
    gspec:
      mode: extend               # registry 默认 + 列出的库
      databases: [vpa_ok, vpa_pai]
    gmlst:
      mode: replace
      modes: [mlst]              # mlst | cgmlst | wgmlst | tgmlst
      schemes: {mlst: vparahaemolyticus_1}
samples:
  S42:
    gspec: {databases: [vpa_ok]} # 样本条目替换物种列表
meta:                            # 可选：`selection select` 写入的来源信息
  generated_by: cli
  generated_at: "2026-11-07T00:00:00+00:00"
  approved_by: operator
```

优先级为 **sample > species > registry**。`gspec.databases` 默认扩展 registry 列表，除非
`mode: replace`；`gmlst.modes` 与 `gmlst.schemes` 默认按 key 合并，除非 `mode: replace`。
未知物种码、库名或 scheme 名都是校验错误——不做任何猜测。scheme 必须在 gmlst catalog 中
存在（配合 `--downloaded-only` 时还要求已缓存）。

用确定性 CLI 查看与写入；流水线本身绝不调用 LLM：

```bash
bacmap selection options --tool all --json   # catalog 行 + 当前选择
bacmap selection show --diff                 # 生效映射与 registry 的差异
bacmap selection validate                    # 未知 / 未下载 / 类型不匹配条目
bacmap selection select --tool gmlst --species VPA --modes mlst --schemes mlst=vparahaemolyticus_1
bacmap db ...                                # gspec-only 别名（--tool gspec）
```

`bacmap selection options --json` 与只读 MCP 工具 `bio_tool_selection_options` 返回同一份
选项文档，因此智能体可以提议选择、由人工确认。运行记录保存 `tool_selection_effective` 与
`tool_selection_sha256`（旧 `db_selection_*` 名称仍可读取）。
