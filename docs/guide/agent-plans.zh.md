# 智能体与计划

用户使用自然语言与大语言模型交互直接使用外部智能体 Harness。Harness 经 MCP 访问 bacmap；
确定性管线、门以及**可信确认界面**都留在 bacmap 内。默认没有内置对话；可选启用 `[web.chat]` 原生控制台对话（见 0.3 节）。

```text
Hermes / Pi / DSH / Codex / any MCP client
        │  MCP: tools, prompts, resources
        ▼
bacmap MCP server ── profile (cloud | local-trusted)
        │
        ├─ read/compute tools (profile-filtered)
        ├─ plan tools: create / revise / get
        ├─ task tools: submit / status / result / cancel
        └─ record tool (local-trusted only)
                 │
                 ▼
        task engine + gates + audit
                 ▲
                 │ human confirmation (Web / CLI / local dialog)
              you
```

## 0. 最小操作序列（照抄即可）

1. 让客户端启动 `bacmap start mcp`（配置见 §3）；
2. 在对话里给出目标与**绝对路径**：
   > 用标准管线分析 `/data/run42` 下的八套副溶血性弧菌 reads。
3. 智能体调用 `bacmap_create_plan`，返回 `plan_id`、`version`、`plan_hash` 和 `confirm_url`；
4. **你**确认这个确切版本：点击 `confirm_url`、让智能体调用本机对话框，或执行：
   ```bash
   bacmap plan confirm <plan_id> --version <version> --hash <前12位>
   ```
5. 继续追问：
   > 运行到哪一步了？完成后汇总血清型和耐药，并列出需要复核的样本。

智能体不能替你确认；这是设计边界，不是故障。完整示例见[教程](../getting-started/tutorial.zh.md)。

## 0.1 不必每次粘贴规则：持久指令 / Hook

bacmap MCP 服务器在初始化时会返回一段 **server instructions**，已经写明：

- 分析/写入先 `bacmap_create_plan`；
- 计划由人确认，智能体不能确认；
- 不要用 Harness 自己的 shell/文件工具运行 `snakemake`/`gside`/`gspec`/`gmlst`；
- 不要读取原始序列，只传绝对路径或样本 ID；
- 结果用 `bacmap_get_plan` / `bacmap_task_status` / `bacmap_task_result` 跟踪；
- 结论引用样本、task、run 标识。

支持 MCP instructions 的客户端会自动把它纳入上下文。若你的客户端没有这样做，或你想更强制一点，用该客户端的**持久指令/自动注入机制**，而不是每轮粘贴。

### Hermes

Hermes 会自动注入项目上下文文件。在启动 Hermes 的工作目录放：

```text
.hermes.md        # Hermes 专用，可随项目继承
AGENTS.md         # 跨客户端通用（当前目录）
```

写入：

```markdown
# bacmap 操作规则

- bacmap 相关分析只调用 mcp__bacmap__* 工具。
- 写入/分析先 bacmap_create_plan；把 plan_id/version/plan_hash/confirm_url 给用户，等待人工确认。
- 禁止用 shell 运行 snakemake/gside/gspec/gmlst；禁止读取 FASTQ/FASTA 原文。
- 用户提供绝对路径或样本 ID；由 bacmap 本地执行。
- 跟踪用 bacmap_get_plan/bacmap_task_status；结论引用 task_id/run_id。
```

验证是否注入：新会话直接问“你操作 bacmap 的规则是什么”。用
`hermes --ignore-rules` 可以临时关闭上下文注入做对照。

### Pi

Pi 支持全局与项目级持久系统指令：

```text
~/.pi/agent/APPEND_SYSTEM.md     # 全局追加
<project>/.pi/APPEND_SYSTEM.md   # 项目级（需项目信任）
<project>/AGENTS.md              # 常规上下文
```

推荐把上面同一段“bacmap 操作规则”放进 `~/.pi/agent/APPEND_SYSTEM.md`。修改后在会话内执行
`/reload`，或重开 Pi。

### DSH

DSH 的 agent-instructions 插件会读取：

```text
$DSH_HOME/AGENTS.md              # 全局指令；DSH_HOME 未设置时为 ~/.dsh
<workspace>/AGENTS.md            # 工作区指令
```

把同一段规则写入其中一个文件，然后开新会话。会话日志的第一条
`source.kind=agent-instructions` 消息应包含这段文本；也可用
`dsh <profile> --dump-config` 确认 `@deepseek-ai/dsh-agent-instructions` 已启用。

### 什么时候用真正的 Hook？

只有当你想**机械强制**（例如拦截 shell 调用、改写提示词、记录审计事件）时才用 Hook/插件。
对“不要绕过 bacmap”这种操作规程，持久指令 + bacmap 服务端计划门已经足够：即使模型被提示
注入误导，它也没有确认计划或签门的权限。

## 0.2 可安装的指导文件（`bacmap agent`）

角色说明与操作规程由 bacmap 自己提供：MCP server instructions、`bacmap_role_<role>`
prompts 与 `skill://bacmap/<role>/SKILL.md` resources。若客户端不会自动注入，生成
harness 适配文件即可，不要手工复制文本：

```bash
bacmap agent list                              # 支持的 harness
bacmap agent export --harness pi               # 打印指导文件
bacmap agent export --harness hermes --format mcp-config
bacmap agent install --harness pi --scope project
bacmap agent install --harness generic --with-skills
bacmap agent install --harness pi --inline-skills
bacmap agent doctor
```

- `install` 幂等；除非 `--force`，否则拒绝覆盖用户文件；
- `.bacmap-agent.json` 记录生成的文件及其 hash；
- `doctor` 报告缺失/被修改的文件以及 bacmap 版本漂移；
- `--with-skills` 按 2026-11 实测的各 harness 目录约定直写：Hermes
  `~/.hermes/skills/<role>/`（项目级 `./.hermes/skills` 需先 `hermes skills trust`）、
  Pi `~/.pi/agent/skills/<role>/`、OpenCode/generic 走跨 agent 约定
  `~/.agents/skills/<role>/`；DSH/Codex 无经验证的 skills 目录，保持
  `.bacmap/skills/<role>/SKILL.md` 便携副本（DSH 用 MCP resources 或
  `--inline-roles`）；
- `--inline-skills`（或重复 `--inline-role ROLE`）把角色正文追加到指导文件。适用于不会把
  skills/resources 注入模型上下文的 harness（Pi 的 `--print` 模式是已实测例子）；
- MCP 配置片段由 `--format mcp-config` 打印，不会自动写入。

这些文件是**指导，不是权限**。实际权限由 MCP Profile 决定；计划门、写边界与数据分级
始终在服务端（ADR-12/16/21）。

## 0.3 Web 控制台原生 AG-UI 对话（`[web.chat]`，无需 iframe）

除外部 Harness 之外，bacmap Web 控制台可选启用**原生对话界面**（AG-UI 事件协议，
SSE 流式，不依赖任何 iframe/外部资产）。默认 `off`，显式开启：

```toml
# $BACMAP_HOME/config.toml
[llm.routing]
chat = "strata"            # 指向任一 enabled 端点（见 [llm.endpoints]）

[web.chat]
mode = "builtin"
```

- **多用户友好**：`builtin` 模式下服务端只配置一次 `[llm.*]`，所有登录用户即可对话。
  会话按用户严格隔离（跨用户访问一律 404），`Role.USER` 的可用工具收敛为 D0 只读
  加本人限定的 `bacmap_my_samples` / `bacmap_my_tasks` / `bacmap_task_status`。
- **计划确认不出控制台**：对话中创建的计划渲染为原生确认卡，确认/拒绝走与
  `/plans` 页面、CLI 相同的 `PlanService`（校验 plan_hash + version）；
  `user` 不能确认计划，只能等待 analyst/researcher/admin。
- **双形态界面**：任意页面右上角「AI 助手」开合侧栏（可附带当前页实体上下文，如样本/任务/计划），
  以及独立全页 `/chat`（同一叫法「AI 助手」，会话列表 + 完整工作区）。侧栏可拖动改宽
  360–720px 并记忆；`Esc` 关闭、打开即聚焦输入框、关闭后焦点回到触发按钮；窄屏为全屏
  sheet（锁滚动），≥1740px 时推挤主内容、中间宽度浮层覆盖，因此不会把表格列压断。
  空状态直接列出能力边界：只读工具、写操作需在控制台确认、端点与数据级别上限。
- 外部条目 URL 与 `agent_embed` 同纪律：仅回环 http(s)、不得含凭据。

**代理类端点要先配请求头**：部分 OpenAI 兼容服务（例如 opencode-go）要求额外的
会话/路由头，缺头会直接 `400`（opencode-go 报 `MissingSessionID`）。用端点子表声明：

```toml
[llm.endpoints.opencode-go]
location = "cloud"
base_url = "https://opencode.ai/inference/go/openai/v1"
model = "deepseek-v4.1-flash"
api_key_env = "OPENCODE_GO_PI_API_KEY"   # 只写环境变量名

[llm.endpoints.opencode-go.extra_headers]
"x-opencode-session" = "bacmap-web-chat"
```

cloud 端点仍受 ADR-16 约束：默认上限 D1（对话可用，D2 的样本级结果由工具层
withhold）；确需 D2 时由管理员在 `[llm.data_policy] cloud_max_data_class = "D2"` 显式放开。
cloud D3/D4 仍仅 debug 双开关允许（`cloud_allow_d3` 已废弃并被忽略）。持久化聊天历史
没有逐条数据级别标注，仅当当前数据策略上限允许 D4 时才回放给模型；cloud/默认或收紧后的
本地上限不会重放旧轮次。
改完 `[web.chat]` / `[llm.*]` 必须重启 Web 进程，配置只在启动时读一次。

### 接入外部 Harness（`mode = "external" | "both"`）

四个 Harness 已内置协议适配，子进程按会话持久复用，bacmap 计划/任务结果自动提取为
原生确认卡。单用户可纯 `external`；想内置 + 外部并存用 `both`：

```toml
[web.chat]
mode = "both"               # 或 "external"（只用外部代理）
default_backend = "dsh"

# DSH —— stdio（默认命令可省略）或 HTTP 服务（dsh --profile acp serve）
[[web.chat.external]]
id = "dsh"
name = "DSH"
protocol = "dsh"
# command = ["dsh", "--profile", "acp"]     # 省略则自动解析（含 npx 回退）
# url = "http://127.0.0.1:3080"            # 配 url 走 HTTP+SSE
# api_key_env = "DSH_ACP_TOKEN"            # 可选 HTTP Bearer（环境变量名）
allowed_roles = ["admin", "analyst"]

# Pi —— pi --mode rpc（JSONL stdio）
[[web.chat.external]]
id = "pi"
name = "Pi"
protocol = "pi-rpc"
allowed_roles = ["admin"]

# OpenCode —— opencode acp
[[web.chat.external]]
id = "opencode"
name = "OpenCode"
protocol = "opencode"
allowed_roles = ["admin"]

# Hermes —— hermes-acp / hermes-acp-http
[[web.chat.external]]
id = "hermes"
name = "Hermes"
protocol = "hermes"
# url = "http://127.0.0.1:8642"
allowed_roles = ["admin", "analyst"]
```

要点：

- 外部 Harness 需自行配置 bacmap MCP（见第 1–3 节）才能调 bacmap 工具；bacmap 侧只做
  协议桥接与卡片提取。
- ACP 权限请求只自动放行显式只读操作（`kind = "read"`）；标题含 `bacmap` 不再视为只读，
  破坏性 shell/写操作默认拒绝（无 reject 选项时显式取消）。
  `auto_approve_permissions = true` 才全部自动放行——代理永不悬挂。
- `allowed_roles` 服务端强制：`user` 看不到也跑不了外部后端。


数据分级不变：云端端点上限照旧受 ADR-16 约束，对话内容按端点位置裁剪（D2 消息脱敏与
MCP 一致）。

外部后端的模型调用失败（如 pi 的 `stopReason: error`）会浮现为带 provider/model 信息的可见错误，而不是无声的空回复。

### 0.3.1 管线步级实时推送

#### 里程碑自动解读

当 `[web.chat.builtin].auto_interpret_milestones = true`（默认）且对话开启时，
Web 进程内的后台线程监听 `task.state` 的 `succeeded` 事件，在每个链接了该任务
且使用 **builtin** 后端的会话里自动执行一次简短的无人值守解读。external 后端
（DSH/Pi/OpenCode/Hermes）绝不会在无人值守时被唤起。每个（会话, 任务）对最多
解读一次——去重记账先于执行写入，失败不重试（避免无人时空烧 token）。
授权沿用会话属主：accounts 模式实时查询属主角色，已禁用/已删除用户直接跳过。


分析运行期间，不需要等整条管线跑完：引擎在执行 Snakemake 时以监听线程轮询产物目录，
物种鉴定、组装质控、MLST、血清型/基因型、耐药/毒力/质粒筛查、初步与最终汇总等
**每完成一步即写一条步级结果事件**（轻量摘要，不含大对象）。前端随之渐进点亮：

- 对话流中的任务引用卡下方实时列出已完成步骤及关键结果（物种、ST、血清型、命中数）；
- 任务详情页新增「分析步骤进度」面板（页面刷新后由持久事件回填，不丢失）；
- 多用户部署下，`user` 角色只能收到**自己提交任务**的事件——服务端按提交者过滤，
  他人样本标识不会泄露（其余全库视图仍对 `user` 硬拒绝）。

事件是观察、不是真相：任务/计划状态仍以任务表为准。

## 1. 启动 MCP 服务器

```bash
# stdio: the harness launches the process
bacmap start mcp

# read-only: no task/plan write tools at all
bacmap start mcp --read-only

# local-trusted (D4): must be enabled in config.toml first
bacmap start mcp --profile local-trusted

# Streamable HTTP: bearer auth is mandatory
export BACMAP_MCP_TOKEN="$(openssl rand -hex 24)"
bacmap start mcp --transport http --host 127.0.0.1 --port 8765
```

`--profile` 在启动时固定；客户端无法自行提升权限。两个 Profile 请使用不同的端口/令牌。

## 2. Profile 与数据分级

| Profile | 工具输出上限 | 开启方式 |
|---|---|---|
| `cloud`（默认） | `[llm.data_policy].cloud_max_data_class`，默认 D1，最多 D2 | 无需配置 |
| `local-trusted` | 最高 D4（序列、元数据、化验结果） | `[mcp] allow_local_trusted = true` **且** `--profile local-trusted` |

```toml
# $BACMAP_HOME/config.toml
[mcp]
allow_local_trusted = true
```

仅当 Harness 对接本地/内网模型时才使用 `local-trusted`。在 `cloud` 下，任务消息会被隐去（它们
可能含有样本 ID/路径），但 `bacmap_task_status` 会返回一个脱敏的 `failure` 块，包含失败类型、
建议修复方式与恢复命令。

## 3. 客户端安装与配置

### 3.0 先安装 Harness（三者任选）

三者都与 bacmap 环境解耦，可以装在系统、npm、pipx 或各自的独立 conda 环境中；它们不需要
看见 `snakemake`、`gside`、`gspec`、`gmlst`。

**Hermes**

```bash
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash
hermes --version
```

**Pi**（内置 MCP 需 ≥0.99；Node ≥22.19）

```bash
curl -fsSL https://pi.dev/install.sh | sh
# 或：npm install -g --ignore-scripts @earendil-works/pi-coding-agent
pi --version
```

**DeepSeek Harness / DSH**

```bash
npx @deepseek-ai/dsh web
# 默认 Web UI: http://127.0.0.1:3080
```

### 3.1 bacmap 可执行文件的位置

当前官方发布形态是 pixi：

```text
/path/to/bacmap/.pixi/envs/default/bin/bacmap
```

未来提供独立 conda 包后，可安装成：

```bash
conda create -n bacmap -c conda-forge -c bioconda bacmap
```

stdio 客户端不要依赖自己的 PATH。推荐两种接法：

**直接指向可执行文件（pixi / conda env 的 bin）**

```text
command: /opt/conda/envs/bacmap/bin/bacmap
args: ["start", "mcp"]
```

**用 conda run 启动（确保 PATH 来自该环境）**

```text
command: conda
args: ["run", "--no-capture-output", "-n", "bacmap", "bacmap", "start", "mcp"]
```

`--no-capture-output` 很重要：MCP stdio 必须原样透传，不能被 conda 缓冲/包裹。

HTTP 模式则先在 bacmap 环境内启动服务，客户端只需要 URL 和 token，完全不需要生信工具：

```bash
conda run --no-capture-output -n bacmap bacmap start mcp \
  --transport http --host 127.0.0.1 --port 8765
```

### Hermes

配置 MCP 服务器。推荐经 `pixi run`（或 `conda run`）启动：任务执行会调用
`snakemake`，裸的控制台入口脚本不会把环境 bin 放进 harness 的 PATH。

```yaml
# ~/.hermes/config.yaml
mcp_servers:
  bacmap:
    command: pixi
    args: ["run", "--manifest-path", "/path/to/bacmap/pixi.toml", "-e", "default",
           "bacmap", "start", "mcp"]
    # 本地/内网模型且已开启 [mcp] allow_local_trusted = true 时：
    # args: [..., "bacmap", "start", "mcp", "--profile", "local-trusted"]
```

模型凭据属于 Hermes，不属于 bacmap。按 Hermes 自己的方式配置（通常是 `/login`、`/model`
或 `hermes auth add ...`），然后验证：

```bash
hermes mcp test bacmap
hermes
```

连接成功后工具名形如 `mcp__bacmap__bacmap_create_plan`。

### Pi（内置 MCP 需 ≥0.99）

推荐用 CLI 写入配置：

```bash
pi mcp add bacmap -- /path/to/bacmap start mcp
# 本地可信 Profile：
pi mcp add bacmap -- /path/to/bacmap start mcp --profile local-trusted

pi mcp list
pi
```

等价 JSON：

```json
// ~/.pi/agent/mcp.json
{"mcpServers": {"bacmap": {
  "command": "/path/to/bacmap",
  "args": ["start", "mcp"],
  "description": "Local pathogen genomics workstation"
}}}
```

模型用 Pi 的 `/login` 与 `/model` 配置。MCP 状态在会话内用 `/mcp` 查看。

### DeepSeek Harness（DSH）

DSH 通过插件连接 MCP。补丁文件**按 profile 分层**：`$DSH_HOME/profiles/<profile>/cordis.patch.yml`
（如 `~/.dsh/profiles/tui/`、`~/.dsh/profiles/web/`、`~/.dsh/profiles/dsh-tui/` 各一份），
在用哪个 profile 就改哪份；常用几个就都加上。新增条目必须包在 `insert:` 下；裸条目会被当作补丁并跳过。

```yaml
# $DSH_HOME/profiles/<profile>/cordis.patch.yml
# 每个 profile 一份；DSH_HOME 未设置时为 ~/.dsh
- insert:
  - id: mcp-bacmap
    name: '@deepseek-ai/dsh-mcp-client'
    config:
      serverName: bacmap
      transport: stdio
      command: pixi
      args: ['run', '--manifest-path', '/path/to/bacmap/pixi.toml', '-e', 'default',
             'bacmap', 'start', 'mcp']
      # 本地可信 Profile：
      # args: [..., 'bacmap', 'start', 'mcp', '--profile', 'local-trusted']
      failOnStartupError: true
```

研究工具带 D2 数据：`cloud` 下需管理员把 `[llm.data_policy] cloud_max_data_class`
放宽到 `"D2"`（默认 D1）才会出现；`--profile local-trusted`（D4）只用于本地/内网模型，
不得与云端端点搭配（ADR-16）。DSH 发起研究的端到端教程见
[研究工作台 §19](research-workbench.zh.md#19-agentdsh)。

检查组合结果：

```bash
dsh <profile> --dump-config
```

启动：

```bash
npx @deepseek-ai/dsh web
```

工具名形如 `mcp__bacmap__bacmap_create_plan`。模型在 DSH 的
**Settings → Models** 中配置。

### Codex

```toml
# ~/.codex/config.toml
[mcp_servers.bacmap]
command = "/path/to/bacmap"
args = ["start", "mcp"]
```

### OpenCode

```json
// opencode.json
{"mcp": {"bacmap": {
  "type": "local",
  "command": ["/path/to/bacmap", "start", "mcp"],
  "enabled": true}}}
```

### Streamable HTTP（推荐多客户端/隔离部署）

先在 bacmap 环境内启动服务：

```bash
export BACMAP_MCP_TOKEN="$(openssl rand -hex 24)"
bacmap start mcp --transport http --host 127.0.0.1 --port 8765
```

Hermes：

```yaml
mcp_servers:
  bacmap:
    url: http://127.0.0.1:8765/mcp
    headers:
      Authorization: "Bearer ${BACMAP_MCP_TOKEN}"
```

Pi：

```bash
pi mcp add bacmap \
  --url http://127.0.0.1:8765/mcp \
  --bearer-token-env-var BACMAP_MCP_TOKEN
pi mcp list
```

DSH：

```yaml
- insert:
  - id: mcp-bacmap
    name: '@deepseek-ai/dsh-mcp-client'
    config:
      serverName: bacmap
      transport: streamable-http
      url: http://127.0.0.1:8765/mcp
      headers:
        Authorization: "Bearer ${BACMAP_MCP_TOKEN}"
      failOnStartupError: true
```

HTTP 模式下 Harness 完全不需要 bacmap 的 conda/pixi 环境；它只访问本机 URL。若要同时提供
`cloud` 与 `local-trusted`，分别启动两个端口并使用不同 token。

## 4. 工具暴露了什么

确切可见性取决于 Profile。先询问服务器：

```json
// call bacmap_capabilities
{
  "server": "bacmap",
  "bacmap_version": "0.1.13",
  "api": "mcp",
  "profile": "cloud",
  "max_data_class": "D1",
  "read_only": false,
  "write_paths_available": true,
  "local_confirmation_available": true,
  "plannable_task_types": ["analyze", "reanalyze", "curate", "mine", "write", "research"],
  "recommended_write_path": "bacmap_create_plan -> user confirms in bacmap CLI/Web -> bacmap_get_plan -> bacmap_task_status",
  "long_running": "explicit task handles (bacmap_task_status polling)",
  "tasks_extension": "unsupported_by_sdk"
}
```

| 分组 | 工具 |
|---|---|
| 能力协商 | `bacmap_capabilities` |
| 读/算 | Profile 上限内的 `bio_*` 工具（例如 `bio_get_result`、`bio_search_samples`、`bio_compare_runs`、序列/计算类工具） |
| 计划 | `bacmap_create_plan`、`bacmap_revise_plan`、`bacmap_get_plan` |
| 计划确认（仅 stdio） | `bacmap_confirm_plan_locally` |
| 任务 | `bacmap_submit_task`、`bacmap_task_status`、`bacmap_task_result`、`bacmap_task_cancel` |
| 记录（仅 local-trusted） | `bacmap_record_data` |
| 说明 | prompts `bacmap_role_<role>`、资源 `skill://bacmap/<role>/SKILL.md`（带 `sha256` 元数据） |

`bacmap_submit_task` 是 `analyze`/`curate` 的兼容入口；推荐的写入路径是计划。
`bacmap_task_cancel` 只对本客户端直接提交、或通过其自身计划提交的任务有效。

## 5. 计划 → 确认 → 运行循环

### 5.1 创建

```json
// bacmap_create_plan arguments
{
  "tasks": [
    {"task_type": "analyze", "fasta_dir": "/data/run42", "species": "VPA"}
  ],
  "rationale": "batch 42 assembled genomes"
}
```

响应（有删节）：

```json
{
  "plan_id": "9a3f2c1b7d4e4f60",
  "version": 1,
  "state": "awaiting_confirmation",
  "plan_hash": "c1d2e3f4a5b6...",
  "inputs": {"/data/run42": "files-v1:sha256:..."},
  "confirm_url": "http://127.0.0.1:8800/plans/9a3f2c1b7d4e4f60?version=1",
  "next_step": "Ask the user to review and confirm ... You cannot confirm it."
}
```

可计划的任务形态：

```json
{"task_type": "analyze", "samples": ["SAM-001"], "annotation": false}
{"task_type": "reanalyze", "samples": ["SAM-001"], "steps": ["mlst"]}
{"task_type": "analyze", "fasta_dir": "/abs/dir"}
{"task_type": "analyze", "fastq_dir": "/abs/dir", "species": "SAL"}
{"task_type": "curate", "scope": {"pathogen": "Salmonella"}}
{"task_type": "mine", "objective": "...", "script": "print('hi')", "input_paths": ["/abs/data"]}
{"task_type": "write", "objective": "...", "draft": "text [PMID:12345678]", "known_citations": []}
```

一个计划最多包含 10 个任务。输入路径在创建时生成指纹，并在确认时重新校验；发生变化即为冲突。

### 5.2 确认（人或服务端预授权）

三种渠道：

1. **Web 链接**（默认）：`confirm_url` → 计划页面 → **Confirm and submit**。
2. **本机对话框**（stdio）：让智能体调用 `bacmap_confirm_plan_locally`；zenity/kdialog
   对话框会展示完整计划参数（脚本/草稿、路径、输入指纹）、理由与 ID/版本/哈希；仅创建该计划的
   客户端可用，点击即确认（`actor=local-dialog`）。
3. **预授权**（管理员，可选）：默认仅限已登记样本的 analyze 计划；也可通过
   `task_types` / `allow_directory_ingestion` / `allow_scripts` / `allow_drafts`
   显式放宽到自动迭代（`actor=policy:auto-confirm`）。

CLI 备用方式：

```bash
bacmap plan list
bacmap plan show 9a3f2c1b7d4e4f60
bacmap plan confirm 9a3f2c1b7d4e4f60 --version 1 --hash c1d2e3f4a5b6
bacmap plan reject 9a3f2c1b7d4e4f60 --version 1 --reason "wrong sample"
```

不变式：

- 确认绑定 `(plan_id, version, plan_hash)`；修订会使旧版本失效；
- 一次性：重复确认只会提交同一组确定性任务 ID 一次；
- 模型无法确认；MCP elicitation 与客户端工具审批不被接受；
- 计划按创建它的 MCP 客户端隔离：其他客户端调用 `bacmap_get_plan` / `bacmap_revise_plan` /
  `bacmap_confirm_plan_locally` 都会得到 `forbidden`；
- 任务状态/结果/取消/回调监听/通知均限于本客户端直接提交或经自身计划提交的任务。

### 5.3 轮询

```json
// bacmap_get_plan
{"plan_id": "9a3f2c1b7d4e4f60", "version": 1}
// → state=submitted, task_ids=["..."]
```

```json
// bacmap_task_status
{"task_id": "..."}
// → {"state": "running", "current_step": "pipeline", ...}
```

确认之后，任务以 `submitted_by="<confirmer> via plan <id>@v1"` 提交。

### 5.4 不再空轮询：完成与进度反馈

计划确认后任务可能运行数小时；v1.10.30 提供两种反馈方式：

1. **回调 URL**——在 `bacmap_create_plan` 传入 `callback_url`（watch 覆盖该计划提交的全部
   任务），或在 `bacmap_submit_task` / `bacmap_task_watch` 传入。bacmap 在 `submitted`、
   `step`、`progress`、`finished` 时 POST JSON，只含 D1 元数据：`task_id`、`state`、`step`、
   `progress_pct`、`seq`、`plan_id`。默认只允许 loopback；局域网端点需设置
   `BACMAP_NOTIFY_ALLOWED_HOSTS`。
2. **持久 outbox 轮询**——`bacmap_task_notifications(after=cursor, task_id=... 或 plan_id=...,
   wait_seconds=30)` 返回下一批事件；下次调用传回返回的 `cursor`。可选长轮询（最多 30 秒）
   让智能体低成本等待，然后向用户汇报进度。

进度是估计值：当前阶段下限 + 已耗时/同类型历史成功任务中位耗时（`estimated=true`）。无历史
时只报阶段下限（`estimated=false`）；终态恒为 100。通知不包含任务 message（可能含样本
ID/路径，D2）——需要详情时调用 `bacmap_task_status`。

## 6. 开放路径审阅

`mine` 与 `write` 计划在确认时会展示**完整的**脚本/草稿；它们是计划哈希的一部分。确认前请先阅读。
`mine` 在沙箱内离线运行；产物仍需通过挖掘门和人的签字。

## 7. 数据边界与部署

MCP Profile 只保护流经 MCP 的数据。Harness 自带 Shell/文件工具，因此对于使用云端模型的 Harness：

1. 用专用的操作系统账户运行 bacmap，`BACMAP_HOME` 权限设为 `0700`；
2. 以该账户运行 `bacmap start mcp --transport http`（以及 `bacmap start web`），只绑定回环地址；
3. 只把 MCP 的 URL/令牌交给 Harness，绝不给 Web 令牌。

bacmap 无法控制被复制进 Harness 工作区的文件，也无法控制模型提供方如何处理它收到的内容。

## 8. 故障排查

| 现象 | 检查项 |
|---|---|
| Harness 看不到任何工具 | `bacmap_capabilities`；确认进程正在运行，且 Profile 符合预期 |
| D3/D4 相关工具报“tool not found” | 受 cloud Profile 上限限制；改用 `local-trusted` 并配合本地模型 |
| `bacmap_get_plan` 返回 `forbidden` | 该计划属于另一个 MCP 客户端；请使用同一个客户端，或新建计划 |
| `confirm_url` 无法访问 | 检查 `BACMAP_WEB_URL` / 启动 `bacmap start web`；或改用 CLI 确认 |
| 确认冲突 | 输入在创建计划之后发生了变化；请让智能体修订计划并重新确认 |
| 任务一直停在 `awaiting_approval` | 必须由人签署该门；智能体无法代签 |
| `sandbox unavailable` | 安装 Apptainer/Podman；直通模式仅限开发 |
| 任务失败信息被脱敏 | 受 cloud Profile 限制；改用 `local-trusted`，或在本地查看 `bacmap task show` |

## 9. 已验证的客户端（2026-11）

| Harness | 版本 | 发现 | 计划往返 |
|---|---|---|---|
| Hermes | 0.23.0 | `hermes mcp test bacmap` | 创建 → 人工确认 → 读回 `submitted` + task ID |
| Pi | 1.4.0（内置 MCP ≥0.99） | `pi mcp list` | 同上 |
| DSH | 0.2.2-rc.1 | 插件会拉起 MCP 服务器 | MCP 插件层已验证；浏览器对话层待人工实测 |

2026-11 真实数据实测（8 株副溶血弧菌组装，Hermes 无头 `-z` + CLI 确认）：analyze 计划
确认后执行至 `succeeded`；只读工具汇总各株 MLST/AMR；`mine` 计划在 rootless Podman
沙箱执行、产出 `mine_report.json` 并停在挖掘门，人工签字（`task approve`）后
`succeeded`。期间 agent 在 cloud Profile 下自纠 `input_data_class` D3→D2，且从未
尝试自行确认计划。

上游变通：

- **Hermes 使用全新的 `HERMES_HOME`**：`python-olm` 在 CMake ≥4 下构建失败；首次启动时设置
  `CMAKE_POLICY_VERSION_MINIMUM=3.5`。该隔离运行时在你用
  `hermes auth add zai --type api-key --api-key <key>` 添加之前，不会读取
  `ZAI_API_KEY`/`GLM_API_KEY`。
- **仓库移动后的 pixi 环境**：仓库改名/移动后，conda 入口脚本（`snakemake`、`bedtools`
  等）的 shebang 仍指向旧绝对路径（`bad interpreter`）。`pixi clean --environment
  default && pixi install` 重建即可。MCP 经 `pixi run` 启动（见 §3）也能保证任务执行时
  环境 bin 在 PATH。
- **DSH**：新增条目必须包在 `insert:` 下；裸条目会被当作补丁并跳过。Web UI 首次启动打印
  带 `?token=…` 的 URL；浏览器之外的 curl 会撞上 browser-trust 限制，属预期行为。
- **Pi**：如果看不到 MCP 工具，请检查 `pi --version`（≥0.99）。

自动化测试套件用真实的 MCP 客户端覆盖了 stdio 计划往返；上表记录的是使用智谱编码套餐端点的、
由模型驱动的人工检查。

## 10. 把 bacmap 控制台嵌入 Harness（PLAN #20）

bacmap Web 与 Harness 分窗口使用没问题，但有些用户希望只开一个窗口。各 Harness 的机制不同：

### DSH：侧边栏 bundle（已实现）

`tools/dsh-bacmap-console` 是 DSH bundle，把 bacmap Web 控制台嵌入 DSH 侧边栏。它在
`/bacmap/console/` 下反向代理 `http://127.0.0.1:8800`（移除 `X-Frame-Options` 并把 CSP
`frame-ancestors` 放宽到 `'self'`），同时设置 SPA router base、为运行时报告/API URL 加挂载
前缀。控制台与内嵌的完整报告都能在 DSH iframe 内显示；需要时也可直接打开 `/bacmap/console/`。

```bash
# bundle 已在 bacmap 仓库内；链接到 DSH profile：
ln -s /path/to/bacmap/tools/dsh-bacmap-console ~/.dsh/profiles/web/node_modules/@local/
```

### Hermes：Desktop 插件面板

Hermes Desktop 支持用插件包内的 `desktop/plugin.js` 注册自定义侧边栏面板。bacmap 面板需要：

1. 在 `plugin.yaml` 注册 `bacmap_console` 面板；
2. 在 `desktop/plugin.js` 创建指向 `http://127.0.0.1:8800` 的 `<iframe>`（可能需要调整 CORS，
   或使用 Hermes 内置代理）；
3. 面板会与 Hermes 内置面板并列显示。

这需要 Hermes Desktop（CLI/TUI 版本不支持）。

### Pi：glimpseui WebView 窗口

Pi 扩展可用 [`glimpse`](https://github.com/hazat/glimpse) 原生 WebView 打开 bacmap Web 浮窗，
并支持双向 JSON 通信；安装：`pi install npm:glimpseui`。示例 TypeScript 代码见英文版。

### 远程部署（bacmap 在服务器、智能体在本机）

1. **SSH 隧道**（最简单）：`ssh -L 8800:localhost:8800 server`，Web 与 MCP 都经 localhost 访问；
2. **带令牌的直连 HTTP**：在局域网暴露 `bacmap start web`（设置 `BACMAP_WEB_TOKEN`），
   Harness 的 MCP 配置指向 `http://server:8765/mcp` 并携带令牌；
3. **VPN/WireGuard**：整网可达，无需额外配置。

DSH 反向代理同样适用于远程 bacmap——把代理目标从 `localhost:8800` 改成服务器地址即可。
