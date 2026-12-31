# CLI 参考

`bacmap` 可执行文件有两类顶层入口：

- **`start`**，启动一个接管终端或绑定端口的长驻界面：
  `bacmap start mcp|web|tui|console`；各界面保留自己的参数；
- **`stop` / `restart`**，后台 Web 守护进程（`bacmap start web -D`）的生命周期管理；
- **命令**，执行一次操作后退出：`overview`、`task`、`plan`、`record`、`run`、
  `gom`、`config`、`imports`、`isolate`、`specimen`、`sample`、`search`、`user`、`personal`、
  `selection`、`research`、`agent`、`stats`、`detect`、`species`、`reference`、`database`、
  `doctor`、`backup`、`restore`、`results`、`events`、`ops`、`completion`、`update`。

`--version` 打印程序版本。

## `bacmap update`（升级）

```text
bacmap update [--check] [--list] [--tag TAG] [--repo PATH] [--force]
              [--skip-deps] [--sync-deps] [--no-restart] [--dry-run] [--json] [--home H]
```

只跟随**发布 tag**（`v*`，按语义版本倒序取最新），不跟踪分支 HEAD——`main` 上未发布的提交不会被安装。

- `--check`：只读报告当前 tag/提交、最新发布、是否落后、依赖是否变化、各库版本与待迁移条数（`--json` 可脚本化）；
- `--list`：列出可用发布 tag（当前所在 tag 标 `*`）；
- `--tag vX.Y.Z`：安装指定发布（允许降级，会打印警告；schema 降级仍被拒绝）；
- 本地 HEAD 已超过最新 tag（开发分支）时**不做任何切换**，只提示；
- 工作区有未提交改动时拒绝切换（`--force` 丢弃改动后切换）；
- 依赖在 `pixi.toml` / `pixi.lock` / `pyproject.toml` 变化、已安装的核心生信工具（`gmlst`/`gside`/`gspec`/`gseek`/`gmeta`/`gaxis`）版本偏离 `pixi.toml` 要求、或显式传 `--sync-deps` 时执行 `pixi install --locked`（同步 `default` 以及本机已安装的 `taxonomy`/`recomb`/`dev`/`web` 等全部环境，并兜底探测 `~/.pixi/bin/pixi`；`--skip-deps` 跳过）；
- 数据库逐库执行已声明的编号迁移（ADR-13：迁移前自动备份、IMMEDIATE 事务、拒绝降级）；
- 检测到 Web 守护进程在跑时用新代码重启（`--no-restart` 关闭）；
- checkout 定位顺序：`$BACMAP_HOME/install.json`（安装器写入）→ 源码布局 → pixi 环境布局，可用 `--repo` 显式指定。

不带子命令调用某个命令组（`bacmap`、`bacmap task`、`bacmap start` …）等价于在该层加
`-h`：打印该层帮助并以 `0` 退出，让下一步始终可见。真正写错（未知子命令、缺必填参数）
仍由 argparse 报错，退出码 `2`，错误信息进 stderr。

| 常用参数 | 含义 |
|---|---|
| `--home DIR` | 本次命令覆盖 `BACMAP_HOME` |
| `--json` | 输出单个 JSON 文档（查询命令） |
| `--by ACTOR` | 任务/记录提交的审计主体（默认 `cli`） |
| `--limit N` | 限制列表条数 |
| `--type TYPE` | 过滤 GOM 对象（`sample`、`analysis`、`report`、`task`…） |

## 显示语言

CLI 帮助与提示文案跟随显示语言：环境变量 `BACMAP_LANG`（`en` | `zh`）优先于
`config.toml` 的 `[ui] language`；内置默认 `en`。见[配置参考](configuration.zh.md)。

## `bacmap start mcp`

```text
bacmap start mcp [--home H] [--read-only] [--profile {cloud,local-trusted}]
                 [--transport {stdio,http}] [--host H] [--port 8765]
                 [--uds PATH] [--token-env ENV]
```

- 默认使用 stdio；HTTP 为 Streamable HTTP，且要求 bearer token。
- HTTP 只绑定回环地址（`127.0.0.1`、`::1`、`localhost`）或 unix socket（`--uds`）；
  任何非回环 `--host` 启动时直接拒绝（ADR-12）。
- `--read-only` 移除任务/计划的写工具。
- `local-trusted` 要求 `[mcp] allow_local_trusted = true`。

```bash
bacmap start mcp
bacmap start mcp --read-only
bacmap start mcp --profile local-trusted
export BACMAP_MCP_TOKEN="$(openssl rand -hex 24)"
bacmap start mcp --transport http --host 127.0.0.1 --port 8765
bacmap start mcp --transport http --uds /run/bacmap-mcp.sock
```

## `bacmap start web`

```text
bacmap start web [--home H] [--host 127.0.0.1] [--port 8800] [--token-env BACMAP_WEB_TOKEN]
```

默认绑定回环地址。非回环主机且无 token 时拒绝启动。
`Host` 头须为回环名、绑定地址（`0.0.0.0`/`::` 时为本机主机名）或列在
`BACMAP_WEB_ALLOWED_HOSTS` 中；其它主机名（如 `--host 0.0.0.0` 后用局域网 IP 访问）返回
`400`（DNS rebinding 防护）。

```bash
bacmap start web
BACMAP_WEB_TOKEN=secret bacmap start web --host 0.0.0.0 --port 8800
BACMAP_WEB_ALLOWED_HOSTS=192.168.1.20,bacmap.lab.example BACMAP_WEB_TOKEN=secret \
  bacmap start web --host 0.0.0.0
BACMAP_WEB_AUTH=cookie BACMAP_WEB_TOKEN=secret bacmap start web
```

`-D/--daemon` 以后台守护进程方式运行（PID 写 `$BACMAP_HOME/web.pid`，日志
`$BACMAP_HOME/web.log`），用 `bacmap stop` / `bacmap restart` 管理。

## `bacmap stop` / `bacmap restart`

```text
bacmap stop    [web] [--home H] [--timeout 10]
bacmap restart [web] [--home H] [--timeout 10] [--host H] [--port P] [--token-env ENV]
```

停止/重启后台 Web 守护进程。`stop` 幂等：会清理陈旧 PID 文件，未运行时同样返回 0；
先 SIGTERM，`--timeout` 秒后仍未退出则 SIGKILL。`restart` 先停止（若在运行），再用上次
守护启动时记录的参数（`$BACMAP_HOME/web.daemon.json`）重新拉起——端口与 token 环境变量
无需重输；`--host/--port/--token-env` 可覆盖记录值。

```bash
bacmap start web -D --port 8899
bacmap restart            # 仍是 8899 端口
bacmap stop
```

## `bacmap start tui` / `bacmap start console`

```bash
bacmap start tui
bacmap start console
```

TUI 按键与斜杠命令见[界面](../guide/interfaces.zh.md)。`console` 是
带编号的菜单。

## `bacmap overview`

```bash
bacmap overview
bacmap overview --json
```

只读摘要：版本、路径、数据策略、端点、沙箱、任务计数。

## `bacmap task`

```text
bacmap task list|ls [--limit N] [--home H] [--json]
bacmap task show <task_id> [--json]
bacmap task submit --type {analyze,reanalyze,curate}
                    (--samples IDS | --fasta-dir DIR | --fastq-dir DIR)
                    [--species CODE] [--scope JSON] [--annotation|--no-annotation]
                    [--species-mode MODE]
                    [--species-escalation|--no-species-escalation]
                    [--species-mode-max {marker,ani,mash,sourmash,gtdbtk,all}]
                    [--species-db [LAYER:]NAME_OR_PATH ...]
                    [--taxonomy-validation|--no-taxonomy-validation]
                    [--panel-databases DB1,DB2,...]
                    [--resource-profile auto|low|balanced|max] [--by ACTOR] [--json]
bacmap task approve <task_id> --approver NAME --decision {approve,reject}
                    --signature SIG [--comment TEXT]
bacmap task cancel <task_id>
```

示例：

```bash
bacmap task list
bacmap task show 3f9c2a1b
bacmap task submit --type analyze --samples SAM-001,SAM-002
bacmap task submit --type analyze --fasta-dir /data/genomes --species VPA
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN
bacmap task submit --type analyze --samples SAM-001 --no-annotation
bacmap task submit --type analyze --samples SAM-001 --resource-profile low
bacmap task submit --type analyze --samples SAM-001 --panel-databases vfdb,victors,resfinder
bacmap task submit --type analyze --samples SAM-001 --species-mode ani
bacmap task submit --type analyze --samples SAM-001 --species-mode marker+ani --species-db marker:cpin --species-db ani:default
bacmap task submit --type analyze --samples SAM-001 --species-mode all
bacmap task submit --type analyze --samples SAM-001 --species-escalation --species-mode-max gtdbtk
bacmap task submit --type analyze --samples SAM-001 --taxonomy-validation
# 在既有 run 上只补跑 MLST；生成新的不可变 run
bacmap task submit --type reanalyze --samples SAM-001 --steps mlst
bacmap task submit --type reanalyze --samples SAM-001 --steps mlst --base-run <run_id>
bacmap task submit --type curate --scope '{"pathogen":"Salmonella"}'
bacmap task approve 3f9c2a1b --approver "Jane" --decision approve --signature "jd-2026-10-30"
bacmap task cancel 3f9c2a1b
```

只有 `analyze`/`curate` 可以从 CLI 提交。`mine`/`write` 仅支持计划；`record` 有
自己的命令。物种/验证选项（`--species-mode` 支持单档或 `+` 多档组合、`--species-escalation`、`--species-mode-max`、
`--species-db`、`--taxonomy-validation`）仅适用于 `analyze`；省略时继承部署工作流配置。详见
[物种鉴定与组装验证](../guide/tasks.zh.md#species-identification-and-assembly-validation)。

## `bacmap baseline`

```text
bacmap baseline list|ls [--home H] [--json]
bacmap baseline show <version> [--home H] [--json]
```

本地流行特征库（ADR-19 `baseline_releases`）的只读视图：`list` 列出全部已发布版本（新→旧：版本、
发布时间、发布人、纳入/排除数、范围）；`show` 显示单个版本的纳入菌株与聚合统计快照
（病原 × 年份 × 地区 × 来源）。两者都**不输出审批 `signature`**。Web 控制台的**特征库**页
（`/console/baselines`）展示同样的数据，另有待签批候选与「构建新版本」入口。

```bash
bacmap baseline list
bacmap baseline show 2 --json
```

## `bacmap plan`

```text
bacmap plan list|ls [--limit N]
bacmap plan show <plan_id> [--version N]
bacmap plan confirm <plan_id> [--version N] [--hash PREFIX]
bacmap plan reject <plan_id> --version N --reason TEXT
```

`--hash` 接受至少 12 个十六进制字符的唯一前缀。未提供时，`confirm` 会打印计划
并交互式询问。`reject` 只对未确认的计划有效。

```bash
bacmap plan show 9a3f2c1b7d4e4f60
bacmap plan confirm 9a3f2c1b7d4e4f60 --version 1 --hash c1d2e3f4a5b6
bacmap plan reject 9a3f2c1b7d4e4f60 --version 1 --reason "wrong sample"
```

## `bacmap record`

```text
bacmap record metadata --strain-id ID [--sample-id ID] [--field k=v ...] [--by ACTOR]
bacmap record lab --strain-id ID --category CAT --test-name NAME --result VALUE
                  [--unit U] [--method M] [--interpretation I] [--standard S]
                  [--tested-date D] [--tested-by WHO] [--lab LAB] [--notes TEXT]
bacmap record knowledge-import --title TITLE [--authors A] [--year Y] [--source S]
                               [--identifier ID] [--content TEXT]
                               [--entry-kind {literature,method,report}]
bacmap record knowledge-approve <entry_id>
bacmap record import <file.xlsx|file.csv|file.tsv>
                    [--specimen-sheet NAME] [--isolate-sheet NAME]
                    [--library-sheet NAME] [--lab-sheet NAME]
                    [--lab-subject {auto,isolate,specimen}]
                    [--dry-run] [--by ACTOR] [--json]
```

`record import` 把一个工作簿中的元数据/化验行合并为一个 `record` 任务（`kind=batch`）
提交；先整体校验，任一行缺菌株/必填列即拒绝。列名与示例见
[数据与身份](../guide/data.zh.md#5)。


## `bacmap user`

```text
bacmap user list|ls [--home H] [--json]
bacmap user create <username> --role {admin,researcher,analyst,user} [--password P] [--display-name N]
bacmap user set-role <username> {admin,analyst,user}
bacmap user disable <username> [--enable]
bacmap user passwd <username> [--password P]
bacmap user token create <username> [--name N] [--expires-days D] [--json]
bacmap user token list <username> [--json]
bacmap user token revoke <username> <token-id>
```

本地账号只存于 `$BACMAP_HOME/data/bacmap.sqlite`。首个管理员必须在本机 shell 创建
（Web 无匿名注册入口）；密码省略时交互输入。启用账号模式：

```bash
bacmap user create admin --role admin
export BACMAP_WEB_AUTH=accounts
bacmap start web
```

API 令牌以 `bm_...` 开头，只显示一次，用于脚本/API 客户端（本机 CLI 不需要）；角色随账号。普通用户的
数据可见性见[多用户与角色](../concepts/accounts.zh.md)。

## `bacmap imports`

```text
bacmap imports list|ls [--status STATUS] [--kind import|edit] [--limit N] [--json]
bacmap imports prune [--days 30] [--dry-run] [--json]
```

`list` 查看文件导入与用户修改提案；`prune` 把超过保留期的 `pending_review`
标记为 `expired`，删除更早的终态提案及其本机上传目录（`--dry-run` 只报告）。
审核仍通过 Web `/console/imports` 或 API 完成。

## `bacmap personal`

```text
bacmap personal init [--rotate] [--json]
bacmap personal status [--json]
bacmap personal rotate [--json]
```

个人模式（单用户、全功能）的访问密钥管理。`init` 生成 `bk_...` 并创建内置
`owner`（admin），密钥只显示一次；`personal.json` 只存 scrypt 哈希（0600）。
轮换后旧密钥立即失效。启用：

```bash
bacmap personal init
export BACMAP_WEB_AUTH=personal
bacmap start web
```

## `bacmap specimen`

```text
bacmap specimen list|ls [--limit N] [--home H] [--json]
bacmap specimen show <specimen_id> [--home H] [--json]
bacmap specimen import <map.tsv> [--by {dataset,isolate}] [--dry-run]
bacmap specimen assign --specimen ID [--dataset D ...] [--isolate I ...]
bacmap specimen backfill [--dry-run]
bacmap specimen delete <specimen_id> [--force]
bacmap specimen assign-owner <specimen_id> <username>
bacmap specimen assign-owner <specimen_id> --clear
```

样本（specimen）是唯一送检编号，下辖 0..N 个菌株，每个菌株可有多次测序数据。
编号可为空（外部未提供时先留白），后续用 `import`/`assign` 补录。

`backfill` 把所有未关联菌株关联到**同名样本**（不存在则创建，`origin=backfill`），
并把编号回写到 `samples.tsv` 的 `specimen` 列；幂等，只补空关联，`--dry-run` 只预览数量。

```bash
bacmap specimen assign --specimen A03-SN-001 --dataset 26SAL0501 --dataset 26SAL0501__ont
bacmap specimen delete A03-SN-001            # 仅空样本；有关联菌株时报错
bacmap specimen delete A03-SN-001 --force    # 先解除菌株关联（不删菌株/测序数据）再删
```

`delete` 只删除样本本身（编号/来源/备注）并清空 `samples.tsv` 的 `specimen` 单元格；
菌株、测序数据与分析结果一律保留。

## `bacmap research`

```text
bacmap research list|ls [--limit N] [--json]
bacmap research show <session_id> [--json]
bacmap research create --run-id ID --gene NAME --test-name NAME
                       [--profile open-test|research|publication]
                       [--study ID] [--cohort ID] [--plan ID]
                       [--by ACTOR] [--json]
bacmap research artifact <session_id> {figure|report|manuscript|figure_spec|figure_custom|figure_manifest}
bacmap research figure recipes [--executable-only] [--json]
bacmap research figure runtimes [--json]
bacmap research figure spec <session_id> [--json]
bacmap research figure render <session_id> [--recipe ID] [--by ACTOR] [--json]
bacmap research figure template [--output FILE] [--json]
bacmap research figure draft <session_id> --path FILE [--note TEXT]
bacmap research figure drafts <session_id>
bacmap research figure feedback <draft_id> --text TEXT
bacmap research figure finalize <draft_id> [--recipe ID] [--code FILE]
bacmap research figure reject <draft_id> [--note TEXT]
bacmap research figure attach <session_id> --path FILE [--code FILE] [--spec FILE]
                              [--renderer agent-script|bacmap-deterministic] [--recipe ID]

bacmap research phylo profile --alignment FILE [--dates FILE] [--partitions A,B]
bacmap research phylo plan --profile FILE [--goal ml|bayesian]
bacmap research phylo validate --profile FILE --plan FILE
bacmap research phylo xml --profile FILE --plan FILE --alignment FILE -o XML [--validate]
bacmap research phylo iqtree --plan FILE --alignment FILE [--prefix P]

bacmap research stats logistic --data FILE --outcome COL --predictors A,B
bacmap research stats power --p1 P --p2 P [--alpha A] [--power P] [--ratio R]
                             [--baseline P --odds OR] [--n1 N --n2 N]
                             [--session ID] [--home DIR] [--json]
bacmap research stats validate --derivation ID --validation ID [--alpha A] [--json]
bacmap research advstats render --method M --data FILE [--outcome C] [--treatment C]
                                [--predictors A,B] [--confounders A,B] [--group C]
                                [--time C] [--event C] [--output FILE]
bacmap research package <study_id> --out DIR

bacmap research ask "QUESTION" [--max-class 2] [--no-checkpoints] [--out FILE]
bacmap research dag catalog [--json]
bacmap research dag validate FILE [--json]
bacmap research dag submit FILE [--rationale TEXT] [--home DIR] [--json]
bacmap research dag nodes <task_id> [--home DIR] [--json]
bacmap research dag artifacts <task_id> [--home DIR] [--json]
bacmap research dag report <task_id> [--home DIR]
bacmap research dag export <task_id> --out DIR [--home DIR] [--json]
bacmap research dag replay <task_id> --node ID [--home DIR] [--json]
bacmap research dag gc [--keep-days N] [--apply] [--home DIR] [--json]
bacmap research dag resume <task_id> [--home DIR]

bacmap research request create --question TEXT [--run-id ID]... [--gene NAME]
                              [--test-name NAME] [--analysis association|logistic|phylo|figure]
bacmap research request list [--status proposed|approved|rejected]
bacmap research request show <request_id>
bacmap research request approve <request_id> [--members JSON] [--spec JSON]
bacmap research request reject <request_id> [--note TEXT]

bacmap research evidence <identifier>

bacmap research analysis list --study ID [--type TYPE]
bacmap research analysis show <analysis_id>
bacmap research analysis save --study ID --type TYPE --result FILE [--params FILE]
                                 [--input PATH]... [--title TEXT] [--note TEXT]

bacmap research reference add --title TEXT [--doi D] [--pmid P] [--authors A]
                               [--journal J] [--year Y] [--abstract TEXT] [--url U]
bacmap research reference ls|list [--q TEXT] [--limit N]
bacmap research reference show <reference_id>
bacmap research reference link <claim_id> <reference_id> [--role supporting|...]
bacmap research reference unlink <claim_id> <reference_id>
bacmap research reference for-claim <claim_id>
bacmap research reference lookup [--doi DOI] [--pmid PMID]

bacmap research reference import <file> [--format auto|bibtex|ris]
bacmap research reference lookup [--doi DOI] [--pmid PMID]

bacmap research reference import --text TEXT [--format auto|bibtex|ris]

bacmap research reference export [--claim ID] [--q TEXT]
                                 [--format bibtex|ris|markdown|vancouver|apa]
                                 [--out FILE]

bacmap research study create --question TEXT [--pathogen SCOPE] [--data-class 0-4]
bacmap research study ls|list [--limit N]
bacmap research study show <study_id>

bacmap research hotspot ls|list [--limit N] [--include-archived]
bacmap research hotspot create --title TEXT [--question TEXT] [--tags A,B]
bacmap research hotspot show <hotspot_id> [--match-limit N]
bacmap research hotspot scan <hotspot_id>
bacmap research hotspot mining <hotspot_id> [--background all|same_species]
                                 [--queryer ID] [--min-matches N]
bacmap research hotspot promote <hotspot_id> [--question TEXT] [--no-plan]

bacmap research hotspot report <hotspot_id> [--background all|same_species]
                                 [--queryer ID] [--min-matches N] [--out FILE]
bacmap research hotspot reports <hotspot_id> [--limit N]

bacmap research hotspot seen <hotspot_id> [--match-id ID ...] [--by USER]
bacmap research match dismiss <match_id> [--by USER]

bacmap research hotspot claim <hotspot_id> --study ID --wording TEXT
                               [--type observation|association|...] [--level E0-E4]
                               [--report REPORT_ID]

bacmap research queryer add <hotspot_id> --name NAME --dsl JSON|FILE [--no-backfill]
bacmap research queryer ls|list <hotspot_id>
bacmap research queryer update <queryer_id> [--name NAME] [--dsl JSON|FILE]
                                 [--active|--inactive]
bacmap research queryer scan <queryer_id>
bacmap research queryer delete <queryer_id>

bacmap research cohort create --study ID --members FILE [--name NAME] [--rules JSON]
bacmap research cohort preview --study ID --members FILE
bacmap research cohort freeze <cohort_id>
bacmap research cohort ls|list [--study ID]

bacmap research plan create --study ID --cohort ID --spec JSON|FILE
bacmap research plan update <plan_id> --spec JSON|FILE
bacmap research plan freeze <plan_id>
bacmap research plan run <plan_id>

bacmap research claim export <claim_id> [--out FILE]
bacmap research claim exports <claim_id> [--limit N]

bacmap research claim show <claim_id>

bacmap research claim from-session <session_id> --wording TEXT [--level E2]

bacmap research claim create --study ID --type association --wording TEXT --level E2
bacmap research claim review <claim_id> --decision support|challenge|reject|approve
bacmap research claim ls|list [--study ID]

bacmap research experiment record --plan ID --status success|failed|negative|deviated
                                   [--run-id ID ...] [--outcome JSON] [--deviation TEXT]
bacmap research experiment ls|list [--study ID] [--plan ID]
bacmap research publication <study_id> [--json]

bacmap research benchmark {amr|bvbrc|osf|verify-bvbrc|verify-osf} [--data DIR]

bacmap research outbreak --events FILE [--min-count N]
bacmap research sensitivity --table a,b,c,d [--strata JSON|FILE]
bacmap research explore --study ID --cases FILE
                        [--max-tests N] [--max-candidates N] [--min-n N] [--max-q Q]
```

P1 从已有 run 生成确定性 AMR 关联草案。`open-test` 产物为 `TEST/UNVERIFIED`；
`research`/`publication` 为 `REVIEW REQUIRED`。

P2 增加完整对象生命周期：Study → 冻结 Cohort → 冻结 AnalysisPlan → Experiment 账本 →
Claim 审核 → `publication-readiness`（G0–G3）。`--members`、`--spec`、`--rules`、
`--evidence`、`--outcome` 接受内联 JSON 或 JSON 文件；`cohort create` 也接受完整的
`cohort_members.json`（读取其中的 `members` 数组）。

## `bacmap selection`

```text
bacmap selection path [--selection PATH] [--home H] [--json]
bacmap selection options [--tool gspec|gmlst|all] [--species CODE] [--datadir DIR]
                         [--selection PATH] [--downloaded-only] [--home H] [--json]
bacmap selection show [--species CODE] [--selection PATH] [--diff] [--home H] [--json]
bacmap selection validate [PATH] [--datadir DIR] [--downloaded-only] [--home H] [--json]
bacmap selection select [--tool gspec|gmlst|all] [--species CODE] [--databases A,B]
                        [--modes mlst,cgmlst] [--schemes mlst=NAME,cgmlst=NAME]
                        [--from-json FILE] [--from-yaml FILE] [--selection PATH]
                        [--mode extend|replace] [--yes] [--dry-run] [--home H] [--json]
```

查看与编辑 `tool_selection.yaml` 覆盖层（见
[配置 §13](configuration.zh.md#13-tool_selectionyaml)）：

- `path` 显示实际解析到的覆盖层路径（显式 → 环境变量 → home；不会创建文件）；
- `options` 合并实时 catalog（gspec `db list --json`、gmlst `scheme list -f json`）与当前
  选择，输出一个 JSON 文档——与只读 MCP 工具 `bio_tool_selection_options` 返回的文档相同；
- `show` 显示生效的物种映射；`--diff` 与 registry 默认值比较；
- `validate` 拒绝未知库/scheme、mode/scheme 类型不匹配、未下载 scheme、cgmlst/wgmlst
  冲突、对读段使用 cluster 库以及 license 违规；校验失败退出码 `1`；
- `select` 通过交互、命令行参数或 `--from-json`/`--from-yaml` 构造选择，校验后原子写入
  （`.bak` 保留上一份文档）；`--dry-run` 只打印不写盘。

`bacmap db ...` 是固定 `--tool gspec` 的同一套解析器，保留为 gspec-only 别名：
`bacmap db path|options|show|validate|select`。

```bash
bacmap selection options --tool all --json | jq '.species[0]'
bacmap selection show --diff
bacmap selection select --tool gspec --species VPA --databases vpa_ok,vpa_pai
```

## `bacmap agent`

```text
bacmap agent list [--json]
bacmap agent export --harness NAME [--format instructions|mcp-config|skill] [--role ROLE] [--json]
bacmap agent install --harness NAME [--scope project|user] [--target DIR]
                      [--with-skills] [--inline-skills] [--inline-role ROLE]
                      [--force] [--json]
bacmap agent doctor [--target DIR] [--json]
```

为用户自选的 agent harness 生成薄适配文件。事实来源仍在 bacmap（MCP instructions、
角色 prompts 与 `skill://` resources）；安装出的文件是指导，不是权限。

- `list` 列出支持的 harness 及其配置格式；
- `export` 打印指导文件、MCP 配置片段或某个角色的 `SKILL.md`；
- `install` 写入 harness 指导文件与 `.bacmap-agent.json`；幂等，且除非 `--force`
  否则拒绝覆盖用户文件；`--with-skills` 同时写 `.bacmap/skills/<role>/SKILL.md`；
- `doctor` 校验文件 hash，并在内容或 bacmap 版本不一致时告警。

## `bacmap config`

```text
bacmap config init [--user|--project] [--force]
bacmap config path [--json]
```

- 默认写入 `$BACMAP_HOME/config.toml`；
- `--user` 写入 `$XDG_CONFIG_HOME/bacmap/config.toml`（默认 `~/.config/bacmap/config.toml`）；
- `--project` 写入当前目录 `config.toml`；源码检出中该文件已被 gitignore，使用时设置
  `BACMAP_CONFIG="$PWD/config.toml"`；
- 模板来自仓库根目录 `config.example.toml`；
- `path` 显示当前实际读取的配置文件。

## `bacmap run`

```text
bacmap run list|ls [--limit N] [--json]
bacmap run show <run_id> [--json]
bacmap run compare <run_a> <run_b> [--json]
bacmap run purge <run_id> [--dry-run] [--json]
```

`purge` 只删除运行的物理产物（`results/runs/<task_id>/`），保留不可变运行记录、
`run_manifest.json` 哈希与 GOM 对象；任务仍在运行或该 run 仍是某样本最新结果时拒绝；
`--dry-run` 只统计文件数与大小。


```bash
bacmap run compare 4f2c... 9a31...
```

## `bacmap gom`

```text
bacmap gom list|ls [--type TYPE] [--limit N] [--json]
bacmap gom show <object_id> [--version N] [--json]
```

对象类型：`sample`、`analysis`、`report`、`workflow`、`plugin`、`knowledge`、`task`。

## `bacmap isolate`

```text
bacmap isolate list|ls [--json]
bacmap isolate show <isolate_id> [--json]
bacmap isolate delete <isolate_id> [--home H] [--json]
```

`delete` 只允许删除**空菌株**（无测序数据、元数据、化验结果、GOM 对象/索引、运行记录）；
否则拒绝并列出关联计数；绝不级联删除。

## `bacmap sample`

```text
bacmap sample ls [--json]
bacmap sample show <sample_id> [--json]
```

`sample` ID 即 dataset ID；输出取自最新的摘要。

## `bacmap search`

```text
bacmap search [--query TEXT] [--serotype TEXT] [--st ST] [--gene GENE]
              [--home H] [--json]
```

```bash
bacmap search --query Salmonella
bacmap search --serotype Typhimurium --st 19 --gene blaCTX-M-15
```

## `bacmap database`

```text
bacmap database status [--samples IDS] [--annotation|--no-annotation] [--home H] [--json]
```

analyze 的只读数据库预检：Bakta/eggNOG（可关闭）、AMRFinderPlus、gmlst scheme、gspec 库与
SNP 参考基因组。它不会下载；缺库时打印安装命令并以退出码 `1` 结束。

除 `missing` 之外，输出还包含 `decisions`（v1.10.46）：它列出「catalog 里有、但本物种在
registry/`tool_selection.yaml` 里从没声明」的分型方案。这类缺口**不会**让任务失败（不跑 MLST
可能是刻意选择），但必须让人看见——否则该步骤会写成 `NO_SCHEME`，结果里和「本物种没有 MLST」
完全无法区分。每项都带 `gmlst scheme download` 命令，以及「已缓存但未声明」时改用
`bacmap selection select` 的提示。

## `bacmap doctor`

```text
bacmap doctor [--json]
```

检查 home、数据库、沙箱、LLM、磁盘与工具。仅 `fail` 时退出码为 `1`。

## `bacmap backup` / `bacmap restore`

```text
bacmap backup --out FILE [--with-results]
bacmap restore --from FILE [--home DIR] [--force]
```

见[运维](../operations/index.zh.md)。

## `bacmap results`

```text
bacmap results migrate [--dry-run]
bacmap results reindex [--dry-run] [--force] [--backfill-metadata] [--json]
```

`migrate` 把遗留的扁平结果目录移入 `runs/legacy-<name>/` 并用链接替换。`reindex` 从现有
final summary 回填 `strain_genotype_index`（适用于未经过当前 analyze/ingest 路径的历史结果），
包括物种/型别、组装指标、AMR 计数以及 samples.tsv 中的 specimen/isolate/owner；
已存在的菌株默认跳过，`--force` 覆盖；不创建 GOM 对象、不修改原始结果。
`--backfill-metadata` 只更新新增列（specimen/isolate、组装指标、AMR 计数、owner），
保留已有 object_id/分型/GOM 关联；v1.10.49 升级后建议执行一次。

## `bacmap pipeline`

```text
bacmap pipeline list|ls [--json]
bacmap pipeline modules [--json]
bacmap pipeline show <name_or_yaml> [--yaml] [--json]
bacmap pipeline validate <name_or_yaml> [--json]
bacmap pipeline apply <file.yaml> [--name NAME] [--set-default] [--json]
bacmap pipeline set-default <name> [--json]
bacmap pipeline export <name> [-o FILE]
bacmap pipeline delete <name> [--json]
```

定义、校验与管理声明式 Snakemake `analyze` 分析流程模板（`bacmap.pipeline/1`，存储于
`$BACMAP_HOME/config/pipelines/`）：

- 内置只读预设（`full`、`fast-surveillance`、`qc-assembly-only`）开箱即用；管理员可保存
  自定义 YAML 模板并将任意合法模板设为默认 `analyze` 流程。
- 管理员放置于本地受控目录 `$BACMAP_HOME/workflows/custom_rules/` 的自定义 `.smk` 模块
  （配对 `<name>.smk` + `<name>.module.yaml`）会被自动发现并纳入 DAG 端口与路径安全校验。
- 逐任务覆盖：`bacmap task submit --type analyze --pipeline <模板名或YAML文件> ...`。

## `bacmap trace`

```text
bacmap trace export <sample_id> [-o PATH] [--lab CODE] [--no-cgmlst] [--no-skf] [--tag K=V ...] [--json]
bacmap trace list|ls [--limit N] [--json]
bacmap trace show <bundle_id_or_path> [--alleles] [--max-alleles N] [--json]
bacmap trace compare <bundle_path_or_id> [--max-cgmlst N] [--max-snps N] [--top-n N] [--prefilter auto|cgmlst|st|none] [--prefilter-cgmlst-max N] [--json]
```

跨实验室脱敏溯源交换包（模式 A，`.bacmap-trace.zip`）：

- `export` 打包指定菌株的 cgMLST 等位基因谱（`cgmlst_profile.json`）与通过 CheckM2+gside
  双门控的 SKA2 `.skf` 草图（`sketch.skf`），附带 SHA256 校验清单与 D1/D2 白名单标签
  （`year`/`region`/`source_type`/`serotype`/`note`，自动丢弃 D3/D4 隐私键），默认写入
  `$BACMAP_HOME/exports/trace/`（或 `-o PATH`）。
- `list` / `show` 查询并校验已导出的交换包文件（展示 cgMLST 方案/位点、可选 `--alleles` 及
  SKF `profile_key`/大小）。
- `compare` 对收到的外部交换包执行**临时只读**双模态比对（同 `scheme` 的 cgMLST + 同物种同
  `profile_key` 的 SKA2），完成后销毁临时目录，绝不写入本地 `gom.sqlite` 或 `snv.sqlite`。
  默认 `--prefilter auto` 会先按 cgMLST 位点差（`<= --prefilter-cgmlst-max`，默认 `100`）粗筛
  SKA2 候选菌株；无 cgMLST 时自动退化为按同 `mlst_st` 筛选（同时保留本地未分型株防止漏检），
  也支持 `--prefilter none` 做同物种全量比对。

## `bacmap events`

```text
bacmap events prune --days N [--json]
```

`--days 0` 删除所有事件。门审批与运行记录不受影响。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 操作失败，或 `doctor` 发现 `fail` |
| 2 | 参数解析错误 |
