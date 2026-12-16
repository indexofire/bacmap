# Research Workbench（P1）

Research Workbench 把一个已有的分析 run 转换成**可复核的研究草案**：统计、图、报告和论文骨架。
P1 刻意保持窄而确定：只做一个 AMR 关联示例，不调用 LLM，不采集新数据。

> 状态：P1 薄链路。`open-test` 下产物标记 **TEST/UNVERIFIED**，
> `research`/`publication` 下标记 **REVIEW REQUIRED**；都不是可发表结论。

## 1. 它做什么

输入：

- `runs.sqlite` 中的 `run_id`；
- `gom.sqlite` 中 `strain_amr_genes` 的基因名；
- `data/bacmap.sqlite` 中 `lab_results` 的检测名。

输出：

- 基因存在/缺失 × 耐药/敏感的 2×2 表；
- OR 与 95% CI；
- Fisher 精确检验 p 值与诊断；
- `figure.svg`、`report.md`、`manuscript.md`；
- `research.sqlite` 中的 session、stat、artifact、ledger 记录。

```text
$BACMAP_HOME/research/<session_id>/
├── figure.svg
├── report.md
└── manuscript.md
```

## 2. 它不做什么

- 不做因果/机制结论；
- 不做 lineage/群体结构校正（P2）；
- 不做外部队列/验证（P2）；
- 不用 LLM 生成文本（P1 是确定性）；
- 不标记 publication-ready；
- 不发起新测序或新数据入库。

## 3. CLI

```bash
bacmap research list

# open-test 草案（TEST/UNVERIFIED）
bacmap research create \
  --run-id 9a31c2... \
  --gene blaKPC-33 \
  --test-name meropenem \
  --profile open-test

bacmap research show rs-0123456789ab
bacmap research artifact rs-0123456789ab report
bacmap research artifact rs-0123456789ab manuscript
```

`--json` 输出机器可读结果。`BACMAP_RESEARCH_PROFILE` 设置默认 Profile；安全默认是
`research`，`open-test` 用于开发。

P2 对象生命周期也可从 CLI 操作（参数接受 JSON 或文件）：

```bash
bacmap research study create --question "blaKPC 是否与 meropenem 耐药相关？" --pathogen KPN
bacmap research cohort create --study <study_id> --members cohort_members.json --name discovery
bacmap research cohort freeze <cohort_id>
bacmap research plan create --study <study_id> --cohort <cohort_id> \
  --spec '{"run_id":"...","gene":"blaKPC","test_name":"meropenem"}'
bacmap research plan freeze <plan_id>
bacmap research experiment record --plan <plan_id> --status success --run-id <run_id>
bacmap research claim create --study <study_id> --type association \
  --wording "blaKPC 与 meropenem 耐药相关" --level E2
bacmap research claim review <claim_id> --decision approve
bacmap research publication <study_id>
```

`cohort create` 接受 OSF fixture 的 `{"members": [...]}` 形式。发表检查会列出每个门的
blockers；`ready=true` 仍需人工评审。

## 4. Web

运行 `bacmap start web` 后打开 **研究 / Research**。Web 是主要的结果查看界面：

0. 右侧「新建研究项目」填写研究问题、病原范围与数据级别，创建 Study；创建后进入项目页（也可用 `bacmap research study create`）；
1. 从下拉框选择 run（没有 run 时才手填 `run_id`）；
2. 填基因/表型、选择治理 Profile，可选关联 Study/Cohort/Plan，并填写研究说明；
3. session 页显示 2×2 表、诊断、标准图与自定义图、`FigureSpec`、自定义图 provenance
   manifest，以及带 SHA-256 的可下载产物；
4. Study 页显示 G0–G3、带缩略图的关联 session、STROBE 草案（met/partial/missing）和
   投稿包入口；
5. 研究首页还提供 **系统发育规划**（`/research/phylo`：profile → plan → BEAST2 XML /
   IQ-TREE 命令）与 **Logistic 回归**（`/research/stats`：CSV/TSV → OR/CI/p 表）；
6. Study 页还提供 **Cohort builder**：用复选框选择 run/样本，预览重复 isolate/dataset 与
   缺失 run，然后直接创建 cohort，不必手写 members JSON；
7. session 页还有 **Figure 迭代** gallery：上传草稿、保存反馈、最终 attach 或拒绝；
8. session 页安全渲染 report/manuscript Markdown（原始 HTML 转义）；
9. Study 页与 `/research/studies/{id}/packages` 保存**投稿包历史**：每次构建记录
   package_id、label、created_at、文件数、blockers 与 manifest SHA-256；可查看
   manifest/checklist 或下载 ZIP；
10. stats/phylo 结果可保存为 **analysis 对象**并按 Study 列出；
11. Study/Session 页显示 **证据链**（`evidence_edges`）；
12. Study 页提供 **STROBE checklist 编辑器**：逐项编辑 status/evidence/note，保存草稿或
    签字（签字要求没有 `missing` 项）；
13. 投稿包页显示 manifest、checklist、文件与数据/代码可用性，并提供 ZIP 下载。

自然语言研究指令由外部 agent 经 MCP 处理（Pi/Hermes/DSH）；agent 可读取研究对象并提议
下一步，写入目前仍在 Web/CLI/API。Web 保持为人工审核与结果查看界面。

### 研究项目与会话的关系

- **Study（研究项目）**：研究问题与治理边界（病原范围、数据级别、状态）；一个项目可以有
  0 个或多个会话、队列、计划和断言。
- **Cohort（队列）**：锁定参与研究的 run/样本集合，必须冻结后才能建计划。
- **AnalysisPlan（分析计划）**：绑定冻结队列与分析规格，冻结后带确定性哈希。
- **Research session（研究会话）**：一个具体的执行草案——从某个 run、基因与表型生成
  2×2 统计、图、报告和论文骨架；创建时选择「关联 Study」即可归入项目。
- **Claim（断言）**：研究结论，需证据等级与人工审核。

因此：创建 Study 后**不是必须立刻创建会话**；如果只是先登记研究问题，可以保持空项目。
要做具体的 AMR 关联分析时，再从研究页「新建研究会话」选择 run/基因/表型并关联该项目。
若目标是发表级流程，建议按 Study → Cohort（冻结）→ Plan（冻结）→ Session → Experiment →
Claim → publication-readiness 的顺序推进。

## 通用关联会话

研究页「新建研究会话」有两种模式：

- **快速单基因**：保留 P1 的单 run × 单基因 × 单表型快照；
- **通用关联**：选择 Cohort（成员可跨多个 run），填写一个或多个暴露变量与结局表型，
  生成多组 2×2 结果并做 Benjamini–Hochberg 校正。

暴露变量支持：

| kind | 含义 | 示例 |
|---|---|---|
| `gene` | AMR/毒力基因存在性 | `blaKPC-33` |
| `plasmid` | PlasmidFinder 复制子存在性 | `IncF` |
| `serotype` | 菌株索引中的血清型 | `O3:K6` |
| `mlst_st` | MLST ST | `ST11` |
| `species` | 物种 | `Klebsiella_pneumoniae` |
| `metadata` | 湿实验元数据字段的取值 | `sample_source=clinical` |

结局目前是 `lab_results` 中的二分类药敏检测；一个会话可以填多个检测。CLI 示例：

```bash
bacmap research create \
  --analysis-type association \
  --cohort <cohort_id> \
  --spec '{
    "cohort_id":"<cohort_id>",
    "exposures":[{"kind":"gene","name":"blaKPC-33"},
                 {"kind":"metadata","name":"sample_source","value":"clinical"}],
    "outcomes":[{"test_name":"meropenem"},{"test_name":"ciprofloxacin"}],
    "multiple_testing":"bh"
  }'
```

通用会话的产物是 `report.md` 与 `manuscript.md`，结果表在会话页直接展示；不再强制生成
单基因标准图。当前仍不做谱系/混杂校正，这类多变量分析应使用研究页的高级 stats/advstats
或后续的 DAG 算子。

## 研究待办中心（v1.10.90）

`/console/research/worklist` 汇总研究者的待办：

- proposed/supported Claim（待证据审核）；
- draft AnalysisPlan（待编辑/冻结）；
- 有未读命中的热点（按用户）；
- 待审核的导入提案；
- 等待审批的任务。

`GET /api/v1/research/worklist` 返回同样的数据与计数；按登录主体过滤，只列出其可处理的项。

## 研究热点与查询器（v1.10.75）

研究热点是一个持续关注的研究问题，下面挂 1–N 个**查询器**。`researcher`（与 `admin`）
可以创建热点、执行挖掘；`analyst` 可以查看研究数据，但不能创建热点或把命中提升为 Study。

- Web：`/console/research/hotspots`（研究页也有「研究热点」标签）。
- 查询器是**受控 DSL**：字段来自固定 registry（物种/ST/血清型、耐药基因、质粒、
  湿实验元数据、化验结果、组装指标）；AI 只把自然语言翻译成 DSL，不生成 SQL、
  不执行任意代码。
- 创建查询器时对历史数据做一次回填。之后 Web 守护进程监听 `task.state` 的
  `succeeded` 事件：`analyze`/`reanalyze` 只重新求值该 run 内的菌株，`record`
  重新求值受影响的菌株/样本。命中按“查询器版本 + 菌株 + run”去重，并以未读数提示。
  未读状态**按用户隔离**（`research_match_reads`）；API 返回的 `seen_at` 是当前用户的
  阅读时间，旧版全局 `seen_at` 视为已读。一个 researcher 标记已读不会影响另一个人的未读数。

```json
{
  "all": [
    {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM", "blaKPC"]},
    {"field": "province", "op": "in", "value": ["广东", "广西"]},
    {"field": "collection_date", "op": "gte", "value": "2025-01-01"},
    {"field": "lab_interpretation", "op": "eq", "value": "R"}
  ]
}
```

`contains_any` / `contains_all` / `contains_none` 对基因/质粒列表做子串匹配；
文本/日期/数字支持 `eq`、`ne`、`in`、`gte`、`lte`、`contains`。`all` 内为 AND，
`any` 内为 OR，两组之间再取 AND。

「提升为 Study」会用当前命中集创建 Study + Cohort，并生成一份**分析计划草案**：
队列自动冻结，暴露变量取富集靠前的耐药基因，结局取命中集中同时有 R/S 的化验项目；
请先复核/编辑再冻结；Study 页可直接编辑草案 JSON，冻结后不可变。`create_plan=false`
（CLI `--no-plan`）可跳过计划草案。API：

```
GET/POST /api/v1/research/hotspots
GET      /api/v1/research/hotspots/fields
POST     /api/v1/research/hotspots/preview
POST     /api/v1/research/hotspots/translate
GET      /api/v1/research/hotspots/{id}
POST     /api/v1/research/hotspots/{id}/queryers
POST     /api/v1/research/hotspots/{id}/scan
POST     /api/v1/research/hotspots/{id}/promote
POST     /api/v1/research/queryers/{id}/scan
```

第一版只做确定性本地求值：不允许任意 SQL、脚本或自动生成 Claim；
文献检索与基因多态性工作流留到后续版本。

### 挖掘概览（v1.10.76）

`GET /api/v1/research/hotspots/{id}/mining`（以及 `bacmap research hotspot mining`）把当前
命中集整理为描述性概览：

- 物种、MLST ST、省份、样本来源、采集月份分布；
- 化验项目的 R/S/I 计数（用于生成计划草案的二分类结局）；
- 命中集 vs 背景集（`all` 全库或 `same_species` 同物种）的耐药基因频率；
- 对至少命中 `min_matches` 次的基因给出 OR、95% CI、Fisher p、BH q 与相对背景的 lift；
- 命中集内共现的基因对（描述性，不做组合显著性）；
- 背景为空、索引缺失或背景被截断时给出警告。

```bash
bacmap research hotspot create --title "碳青霉烯耐药" --question "是否出现新的 NDM/KPC 组合？"
bacmap research queryer add <hotspot_id> --name "NDM" \
  --dsl '{"all":[{"field":"amr_gene","op":"contains_any","value":["blaNDM"]}]}'
bacmap research hotspot mining <hotspot_id> --background same_species --json
bacmap research hotspot promote <hotspot_id>
```

输出只是筛选性概览：不创建 Claim、不改变证据等级、不建立因果；候选应在独立数据上确认。

### 研究热点报告（v1.10.77）

热点可以把当前命中集生成可复现的 Markdown 报告：

```bash
bacmap research hotspot report <hotspot_id> --background same_species --out hotspot.md
bacmap research hotspot reports <hotspot_id>
```

`POST /api/v1/research/hotspots/{id}/report` 渲染报告，写入
`$BACMAP_HOME/research/hotspots/<hotspot_id>/reports/<report_id>.md`（0600），并在
`research_hotspot_reports` 记录 SHA256、背景模式、查询器过滤与生成者。
`GET /api/v1/research/hotspots/{id}/report.md` 返回最新报告（也可指定 `report_id`）。

报告包含热点元数据、查询器范围、方法、基因富集、分布、时间趋势、共现基因对、
最多 500 条命中菌株以及限制/警告；刻意不写入患者姓名、电话等身份字段。它是筛选性
产物，不是论文、不是临床结论，也不替代人工复核。

### 从报告创建 Claim 草案（v1.10.81）

研究者可以把热点报告转成 **Claim 草案**（绝不自动成立）：

- Claim 的证据记录 report_id + SHA256，并写入 `SUPPORTED_BY` / `DERIVED_FROM` 证据边；
- 进入 Study 的 `proposed` 队列，等待人工审核；
- 表述、Claim 类型（observation/association/…）与证据等级（默认 E0）可编辑；
  没有报告时会自动生成。

```bash
bacmap research hotspot claim <hotspot_id> --study <study_id> \
  --wording "观察到 NDM 富集" --level E1
```

Claim 审核门不变：必须由人 support/challenge/reject/approve。

### 本地文献库与引用锁定（v1.10.86）

Claim 引用由本地文献库支撑（只存元数据，不抓取全文）：

```bash
bacmap research reference add --title "NDM 监测" --doi 10.1000/x   --authors "Zhang et al." --journal "JCM" --year 2025
bacmap research reference ls --q NDM
bacmap research reference link <claim_id> <reference_id> --role supporting
bacmap research reference for-claim <claim_id>
```

- 文献按 DOI/PMID 去重。
- Claim 引用角色：`supporting/contrasting/method/background`。
- Claim 进入 `approved_for_export` 后引用**锁定**（增删返回 409）。
- Claim 证据导出与投稿包只列已登记文献。
- Claim 证据页可检索/登记/绑定/解绑文献，并显示锁定状态。

文献可格式化为 Vancouver/APA 文本，或导出 BibTeX/RIS/Markdown：

```bash
bacmap research reference export --claim <claim_id> --format bibtex --out refs.bib
bacmap research reference export --format ris --q NDM
```

Claim 证据导出会为已绑定文献增加 Vancouver 引用列表；控制台 Claim 证据页可直接导出。
BibTeX key 是确定性的（作者+年份+标题词），重复 key 依次加 `a`、`b` 后缀。

### 文献库页面与 BibTeX/RIS 导入（v1.10.88）

`/console/research/references` 是独立本地文献库页面（检索、手工登记、批量导入、导出）。
BibTeX/RIS 在本地解析（不联网），按 DOI/PMID 去重，上限 2 MB / 1000 条；缺标题条目记入
错误但不阻断其余条目。

可选在线元数据查询**默认关闭**。设置 `BACMAP_LITERATURE_ONLINE=1` 后才允许向
Crossref / NCBI E-utilities / Europe PMC 查询 DOI/PMID。出网载荷只有标识符（D0/D1），
不发送菌株、样本、化验或患者数据；标识符在写 URL 前严格校验，上游失败返回 `502`。
控制台通过 `/api/v1/capabilities` 的 `literature_online` 标志禁用/启用该表单；未开启时显示开启提示。


```bash
bacmap research reference import refs.bib --format bibtex
bacmap research reference import refs.ris --format ris
```




### 从研究会话创建 Claim 草案（v1.10.82）

关联到 Study 的会话也可以生成 Claim 草案，包含通用多暴露会话（不再只支持 P1 单基因
路径）。证据记录 session_id、run_ids、分析类型与完整关联结果；Claim 进入同一
`proposed` 队列。

```bash
bacmap research claim from-session <session_id> --wording "NDM 与美罗培南耐药相关"
```

Study 页的 Claim 证据列会链接回产生它的热点报告、研究会话或运行记录。

### Claim 证据审核页（v1.10.83）

在 Study 页点击 Claim ID 会打开独立证据页：

- 报告证据：report id/SHA256/背景模式、KPI、Top 基因富集与下载链接；
- 会话证据：会话链接、数据范围与关联结果表；
- 证据边（`SUPPORTED_BY`、`DERIVED_FROM` 等）与 Claim 账本；
- 人工审核表单（support/challenge/reject/approve + 意见）。

```bash
bacmap research claim show <claim_id> [--json]
```

证据页可导出 Markdown 快照（`claim export`），包含 Claim、报告证据、会话结果表、
证据边与账本。导出文件写入 `$BACMAP_HOME/research/claims/<claim_id>/exports/`（0600），
记录 SHA256 与历史，便于归档或作为投稿附件。

```bash
bacmap research claim export <claim_id> --out claim-evidence.md
bacmap research claim exports <claim_id>
```







## 5. JSON API

```bash
TOKEN=...
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/research/capabilities | jq .

curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"run_id":"9a31...","gene":"blaKPC-33","test_name":"meropenem","profile":"open-test"}' \
  http://127.0.0.1:8800/api/v1/research/sessions | jq .

curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/research/sessions/<session_id> | jq .
```

完整端点见 [Research API](../reference/research-api.zh.md)。

## 6. MCP

MCP Profile 允许 D2 时暴露：

- `bacmap_research_capabilities`（所有 Profile，包括 `cloud`/D1）
- `bacmap_research_sessions`、`bacmap_research_session`
- `bacmap_research_request`、`bacmap_research_requests`（仅草案提案——见 §13）
- `bacmap_research_power`、`bacmap_research_reporting_checklist`、`bacmap_research_evidence`
- `bacmap_research_figure_spec`、`bacmap_research_figure_recipes`、`bacmap_research_figure_drafts`
- `bacmap_research_analyses`、`bacmap_research_analysis`、`bacmap_research_logistic`、`bacmap_research_phylo_profile`、`bacmap_research_phylo_plan`

`cloud`（D1）只拿到 capabilities；session 内容是 D2，不注册。MCP 上唯一的研究写入是
**请求草案**（`bacmap_research_request`）；会话/Study/Cohort/Plan 的创建仍在 CLI/Web/API，
需人确认。用外部 Agent（DSH）驱动的端到端教程见 §19。

## 7. 治理 Profile

| Profile | 状态 | 标签 | 含义 |
|---|---|---|---|
| `open-test` | `complete_test` | `TEST/UNVERIFIED` | 快速开发；自动通过的测试产物 |
| `research` | `review_required` | `REVIEW REQUIRED` | 使用前应人工复核 |
| `publication` | `review_required` | `REVIEW REQUIRED` | P1 尚未实现发表门 |

`open-test` **不会**放宽 D3/D4 数据边界，只放宽本确定性 P1 管线的产物审批。

## 8. 证据与限制

session ledger 记录创建时的 run、gene、test、profile。统计表与诊断可由命名 run 加本地
GOM/化验库复现。P2 核心对象（Study → Cohort → AnalysisPlan → Claim）已可通过 API 使用：

- `POST /api/v1/research/studies`
- `POST /api/v1/research/cohorts` + `/{id}/freeze`
- `POST /api/v1/research/plans` + `/{id}/freeze`
- `POST /api/v1/research/claims` + `/{id}/review`
- `POST /api/v1/research/cohorts/preview`（重复/缺失 run）
- `POST /api/v1/research/plans/{id}/run`（P1 AMR 配方）
- `POST /api/v1/research/experiments`（成功/失败/阴性/偏离账本）
- `GET /api/v1/research/studies/{id}/publication-readiness`（G0–G3）
- `POST /api/v1/research/claims/from-session`（会话 → association Claim）
- `GET /api/v1/research/benchmarks/amr`（L0 合成基准）
- `GET /api/v1/research/benchmarks/bvbrc-amr`（L1 真实数据基准）
- `GET /api/v1/research/benchmarks/osf-cohort`（L2 队列/表型摘要）
- `GET /api/v1/research/benchmarks/verify?dataset=...`（SHA-256 + 行数校验）

Cohort 必须先冻结才能建计划，且必须属于同一 Study；计划带确定性哈希。会话继承所关联
Study 的 `data_class`（含旧版单基因路径），并拒绝来自其他 Study 的 cohort/plan 关联。
Claim 记录类型、证据等级与审核状态；Claim 审核有最低等级/措辞门（association E2、
transmission E3+时间/流调、causal E3+设计、mechanism E4+功能证据）；`rejected` 与
`approved_for_export` 是终态，不能再次转换。Web `/research/studies/{id}` 页面列出该研究的
cohort/plan/claim。

统计层同时提供：

- Benjamini–Hochberg FDR 多重比较校正（`benjamini_hochberg`）；
- Mantel–Haenszel 分层合并 OR 与 Greenland–Robins CI（`mantel_haenszel`）；
- 稀疏格子诊断，以及 Intermediate/零格子的显式处理。

每次实际执行可记录为 **Experiment**（`success`/`failed`/`negative`/`deviated`），绑定冻结
计划哈希；偏离必须写说明。Experiment 追加式写入，并进入 ledger。`publication-readiness`
评估四个确定性门：

| 门 | 要求 |
|---|---|
| G0 | 已冻结 Cohort + 已冻结 Plan，且哈希有效 |
| G1 | 至少一个 supported/approved Claim；approved Claim 通过等级/措辞门；无未处理的 challenged Claim |
| G2 | Study 与关联 session 均为 D0–D2 |
| G3 | 至少一个 success/negative Experiment，计划哈希匹配且有 run ID |

过门是必要条件，**不是充分条件**：仍需人工发表评审，且 P2 尚不包含投稿包导出器。

### 真实数据科学基准

仓库只带**代码与清单**，不带数据。公开快照放在
`$BACMAP_HOME/benchmarks/<dataset>/`（或设置 `BACMAP_BENCHMARK_DATA`）：

| 层级 | 数据集 | 验证什么 |
|---|---|---|
| L0 | 合成 2×2 | OR/CI/Fisher/BH 正确性 |
| L1 | BV-BRC *K. pneumoniae* / meropenem | 真实基因型–表型关联回归、混杂识别 |
| L2 | OSF n78q3 暴发 + colistin | 表型缺失、队列构成、阴性结果处理 |

用 `bacmap research benchmark amr|bvbrc|osf|verify-bvbrc|verify-osf` 或 API 运行。
快照 manifest 必须只列出数据集目录内的文件并为每个文件提供有效 SHA-256；缺失哈希、
越界路径、大小/行数不匹配都会使校验失败。
L1 刻意保留 CTX-M 作为**负相关/混杂示例**：crude OR 小于 1 不能被改写成保护机制。
L2 报告 37.6% 的 colistin 表型覆盖率，并保留原研究的 GWAS 阴性结果。

这些是观察性 L1/L2 基准，不是金标准因果真值，不能支持因果、机制或传播 Claim。

### 真实队列敏感性分析

BV-BRC L1 基准现在同时报告 crude 与 Mantel–Haenszel 分层调整估计（按现有最精确元数据
`geo_loc_name` → `isolation_source` → `testing_standard` 分层），以及留一层敏感性和 E-value。
当前快照结果：

| 靶点 | Crude OR | MH OR (95% CI) | 留一范围 |
|---|---:|---|---|
| OXA-48 | 4.03 | 2.48 (1.60–3.85) | 1.89–2.96 |
| KPC | 113.7 | 33.9 (21.1–54.5) | 26.2–36.6 |
| NDM | 28.0 | 7.87 (4.97–12.47) | 4.93–8.33 |
| CTX-M | 0.70 | 0.71 (0.56–0.91) | 0.53–0.94 |

KPC/NDM 在分层后明显衰减，说明 crude 估计受混杂影响；CTX-M 仍为负，保留为反例，
不能解释成保护机制。

### 暴发与散在事件挖掘

`research/outbreak.py` 按**已记录**的地点 + 日期精度聚类，并对“聚集 vs 散在”、研究来源、
谱系做分类关联挖掘。它不调用变异、不建树、不推断传播方向。OSF n78q3（176 个有表型事件）：

- 71 个上下文聚类；145 个事件聚集，31 个散在；
- 来源挖掘出现强研究效应（如 Pitt OR 11.4、BH q 0.0016；UHL OR 0.35、q 0.0031），
  这是**采样/来源混杂**，不是生物学结论；
- 传播 Claim 仍需外部分型 + 时间/流调证据。

```bash
bacmap research outbreak --events dev/benchmark-data/osf_n78q3/outbreak_events.json
bacmap research sensitivity --table 70,60,30,20 \
  --strata '[["A",30,20,5,2],["B",25,25,10,8],["C",15,15,15,10]]'
```

### P3 候选探索（第一片）

`research/discovery.py` 在显式预算下对 screening 关联排序。它拒绝确认性数据，不创建 Claim，
每个候选都标注需要独立确认。评分综合 FDR、效应量和样本量，并记录停止原因。

```bash
bacmap research explore --study study-... --cases cases.json \
  --max-tests 200 --max-candidates 20 --min-n 20 --max-q 0.05
```

这是 P3 的起点，不是完整自动探索：Explorer/Verifier/Critic 编排、对抗陷阱和持久化候选账本
仍待建设。

## 9. 设计边界

P1 复用：

- `runs.sqlite`：run 成员；
- `gom.sqlite::strain_amr_genes`：基因型；
- `data/bacmap.sqlite::lab_results`：表型；
- `research.sqlite`：研究对象；
- 现有 Web/API/MCP/CLI/DBOS 边界。

不改变 GOM、Snakemake、DBOS 或五类任务。

## 10. 发表级图片


### R/Python 运行时

Recipe 声明自己在哪里运行；分析过程中不要临时安装 R/Python 包。

| 运行时 | 适用 | 方式 |
|---|---|---|
| `builtin` | SVG/确定性 recipe | 在 bacmap 内运行 |
| `container` | R/ggtree、matplotlib、seaborn | Apptainer/Podman 镜像（`bacmap-figures:r4`、`bacmap-figures:py312`） |
| `pixi` | 离线/无容器机器 | 可选的 `figures` pixi 环境，包版本固定 |
| `host` | 仅开发 | 现有 `Rscript`/Python；不可复现 |

检查可用性：

```bash
bacmap research figure runtimes
```

容器镜像是可复现的默认方案：镜像 digest 随产物记录。主 bacmap 环境保持精简；R 与绘图库
不会变成分析流水线的运行时依赖。如果 recipe 需要镜像中没有的包，把它加入镜像构建并升级
recipe 版本——绝不在运行时 `install.packages()`。

### 用示例图迭代

用户可以指向一篇论文的图或描述版式。Agent 不得复制图片，而是把风格提取为
`FigureSpec.style` 中的 **style brief**：

- `journal`：目标期刊或空；
- `panel_layout`：`single`、`2x2`、`top-bottom` 等；
- `palette_colors`：用户明确要求时的 hex 值；
- `reference_note`：人工描述（“Lancet 风格森林图，无网格线”）；
- `width_mm`、`height_mm`、`dpi`、`font_family`、`font_size_pt`。

循环是：`FigureSpec` + style brief + recipe → 渲染草稿 → 用户反馈 → 更新 brief/recipe 参数
→ 重新渲染。草稿作为中间产物记录；只有确认后的图才按 hash 登记。参考图本身绝不进入仓库，
也不由 bacmap 再分发。


### Recipe 库

创建 session 时关联 study/cohort/plan，figure spec 与投稿包才能带上完整来源链：

```bash
bacmap research create --run-id run-1 --gene blaKPC-33 --test-name meropenem \
  --profile research --study <study_id> --cohort <cohort_id> --plan <plan_id>
```

`bacmap research figure recipes` 列出版本化 recipe。只有状态为 `stable`/`experimental`
且带 entrypoint 的 recipe 才可执行；`planned` 只记录路线图，绝不假装已运行。

| Recipe | 语言 | 状态 | 用途 |
|---|---|---|---|
| `association_bar` | SVG | stable | P1 2×2 关联条形图 |
| `forest` | SVG | experimental | 效应量 + 95% CI（log 轴 + 无效应线） |
| `strobe_flow` | SVG | experimental | 队列纳入/排除流程图（STROBE 第 13 条） |
| `heatmap` | Python/matplotlib+seaborn | planned | 带注释矩阵 |
| `pca` | Python/matplotlib | planned | 排序图 |
| `volcano` | Python/matplotlib | planned | 效应 vs FDR |
| `tree_rectangular` | R/ggtree | planned | 渲染 Newick 树 |
| `custom` | Python | experimental | 沙箱中的 agent 自定义兜底 |

规则：

1. 有稳定 recipe 能表达结果时，优先用 recipe；
2. `tree_rectangular` 只负责渲染；建树（IQ-TREE/Gubbins、模型、bootstrap、生根）是独立的
   工作流步骤，绝不是 AI 临时写脚本；
3. `planned` recipe 尚不可用，不得假装已运行；`heatmap`/`pca`/`volcano`/
   `tree_rectangular` 等容器 recipe 待 CI 发布固定镜像后启用；
4. 没有合适 recipe 时才用 `custom` 沙箱脚本，并按 hash 登记；
5. 不要复制论文中的图。已发表图只能作为人工提供的风格参考；把想法翻译成 recipe/spec，
   绝不复现原图。


图片与统计遵循同一条规则：数字来自 bacmap；叙事与自定义版式可以来自 agent。

| 档 | 谁生成 | 用途 | 来源记录 |
|---|---|---|---|
| **A. 确定性标准图** | bacmap（`FigureSpec` + 固定 renderer） | 2×2 条形图、森林图、流程图 | spec/data/output SHA-256 |
| **B. 自定义发表图** | agent 写脚本，在 `mine` 沙箱执行 | 期刊定制面板、特殊标注 | spec/data/code/output SHA-256 + 人工签字 |
| **C. Paper skill** | agent 指导 | 选图、配色、图注、期刊格式 | 仅指导 |

### 确定性渲染：figure render

三个 builtin SVG recipe（`association_bar`、`forest`、`strobe_flow`）不需要任何外部
运行时，直接由 bacmap 从 session 的 FigureSpec 确定性渲染：

```bash
bacmap research figure render rs-0123456789ab --recipe forest
bacmap research figure render rs-0123456789ab --recipe strobe_flow
```

输出写入 `research/<session>/figure_<recipe>.svg`，登记为 `figure` 产物并写
`figure.rendered` ledger（recipe、renderer、output/spec hash）。渲染器只读 FigureSpec，
不回读数据库，因此同一 spec 永远得到同一张图。`strobe_flow` 的计数全部派生自
`runs.sqlite` 的 run 名册与 session 统计（纳入 → 无基因型/表型排除 → 分析 n），
不接收人工或 agent 输入的数字。重复渲染同一 recipe 幂等覆盖；同一 session 可以
同时保留多张标准图（v6 起 `research_artifacts` 以 session+kind+path 为主键）。

容器/pixi/host 运行时的 recipe 不能用 `render`：`render` 会明确拒绝（例如 `volcano`
仍是 planned，`custom` 走沙箱），提示改走沙箱 + `figure attach` 路径。

### B 档脚本模板：figure template

`custom` 兜底不必从零写起。模板是一个自包含脚本（仅标准库 + matplotlib，不导入
bacmap，因此能在 `bacmap-figures:py312` 镜像里运行）：

```bash
bacmap research figure template --output figure_script.py
```

模板演示了契约的全部要求：数字只读 `figure_spec.json`；输出格式必须在
`spec.style.formats` 内（违反即退出）；尺寸/字体/DPI 取自 `spec.style`；结束打印
provenance 摘要。配合 `mine` 开放路径的典型用法：

1. `bacmap research figure spec <session> > figure_spec.json` 导出契约；
2. 把模板与契约交给 mine 任务（无网络、只读挂载，镜像 `bacmap-figures:py312`）；
3. 产出后先 `figure draft` 记录草稿，人工认可再
   `bacmap research figure attach <session> --path figure.pdf --code figure_script.py`。

模板只证明格式与 provenance 流程；能否达到期刊排版仍需人工判断。能用确定性
recipe 表达的图不要用脚本重画。

每个 session 都保存 `figure_spec.json`；读取方式：

```bash
bacmap research figure spec rs-0123456789ab
```

或经 MCP 的 `bacmap_research_figure_spec`（D2）。契约包含精确的表格与统计量、来源 ID
（`session_id`、`run_id`、`stat_sha256`、`plan_id`）、样式约束（宽高、dpi、格式、
色盲友好配色）以及图注约束。

自定义图片渲染完成后登记来源：

```bash
bacmap research figure draft rs-0123456789ab --path draft.svg --note "first pass"
bacmap research figure attach rs-0123456789ab \
  --path figure.pdf --code plot.py
```

`attach` 会拒绝来自其他 session 的契约、契约不允许的输出格式，以及缺失的脚本。
`figure_custom` 与 `figure_manifest` 产物记录 `spec_sha256`、`data_sha256`、
`code_sha256` 与 `output_sha256`。
v1.4.42 起 `attach` 还做**产物质量门**（纯标准库、确定性）：PDF 检查文件头、
页数与字体嵌入（声明字体却无 `/FontFile*` 亦非 Type3 内联字形 → 拒绝；matplotlib
默认 Type3 与 fonttype 42 均合法）；PNG 检查结构/CRC、色彩类型与 pHYs 密度
（低于契约 dpi 或缺 pHYs → 拒绝）；SVG 检查 XML 良构并拒绝 DTD/ENTITY。被拒产物
会给出可操作的重导出提示。

自定义脚本必须走既有开放路径（`mine` 计划：无网络、只读挂载、挖掘门 + 人工签字）；
沙箱镜像需包含绘图栈（例如 matplotlib 或 R）。能用确定性 renderer 表达的标准图，
不要用 AI 重画。

## 11. 系统发育规划（ML 与 BEAST2）

建树仍是工作流步骤。AI 从确定性 profile 规划参数；bacmap 校验计划并渲染 BEAST2 XML。
AI 绝不把自由文本 XML 直接写进运行。

```bash
bacmap research phylo profile --alignment core.fasta [--dates dates.tsv] --json
bacmap research phylo plan --profile profile.json --goal bayesian --json
bacmap research phylo validate --profile profile.json --plan plan.json
bacmap research phylo xml --profile profile.json --plan plan.json \
  --alignment core.fasta -o beast.xml --validate
bacmap research phylo iqtree --plan plan.json --alignment core.fasta
```

- `PhyloProfile`：taxa、位点数、缺失/模糊、可变与信息位点、日期、告警；确定性、只读。
- `PhyloPlan`：替换模型、速率异质性、时钟模型、树先验、链长、burn-in、采样间隔、seed、
  外群、分区以及 AI 的理由。
- AI 可以修改计划；`validate` 强制边界（链长、burn-in、外群、profile hash）。`xml` 用
  版本化模板渲染，记录 plan/XML/alignment hash，并可运行 `beast -validate`。
- BEAST2 模板 v1 支持 HKY/GTR、可选 `+G`、strict clock 与 constant coalescent。
  relaxed clock、birth-death/Yule 先验与分区会被明确拒绝；自定义 XML 走 `mine` 开放路径
  （hash + 人工签字）。
- BEAUti 替代：AI 选参数并解释权衡，bacmap 渲染/校验 XML，人确认后由工作流运行。

MCP（仅 local-trusted，D3）：`bacmap_research_phylo_profile` 与
`bacmap_research_phylo_plan`。

## 12. 回归与投稿包

### 多变量 logistic 回归

```bash
bacmap research stats logistic --data cohort.csv --outcome resistant \
  --predictors gene_present,age,lineage --json
```

实现为确定性 IRLS（不依赖 scipy）：系数、OR、Wald 95% CI、双侧 p 值与诊断（事件数、
收敛、分离告警）。缺失/非法行、非有限预测值或非 0/1 结局（如 `0.5`）会被丢弃并计数。

MCP（仅 local-trusted，D3）：`bacmap_research_logistic`。

### 高级统计（ADR-22：容器外部化）

混合效应 logistic、IPTW、倾向评分匹配、KM/log-rank、Cox **不在 bacmap 内实现**
（主环境无统计模型库），而是一律经 `research` 计划（ADR-23）外部化执行：

```json
// bacmap_create_plan 任务形态
{"task_type": "research", "analysis": "advstats", "method": "cox",
 "data_path": "/abs/cohort.csv", "time": "days", "event": "died",
 "predictors": ["tx", "age"]}
```

链路：类型化规格 → bacmap **确定性渲染 R 脚本**（可先
`bacmap research advstats render --method cox ...` 审阅）→ 人在 bacmap 确认计划 →
`bacmap-stats:r45` 镜像沙箱内拟合（数据表零拷贝只读挂载、无网络）→
结果归一为 `bacmap.advstats_result/1`（估计/CI/p/诊断；失败原因原样回传）。
脚本非 agent 编写：**计划确认即授权，无挖掘门**；spec/脚本/输出 SHA-256 入
research ledger，数据表变化会使计划确认冲突。镜像本地构建：

```bash
podman --cgroup-manager=cgroupfs build -t bacmap-stats:r45 docker/stats/r45
```

方法与 R 引擎：`mixed_logistic`（lme4 glmer）、`iptw`（WeightIt+survey）、
`matching`（MatchIt 1:1 nearest；必须提供结局列）、`survival_km`（survfit+survdiff）、
`cox`（coxph+cox.zph）。`alpha` 决定渲染脚本的 CI 水平（`qnorm(1-alpha/2)` /
`confint(level=1-alpha)`）；`n_used` 是实际入模样本量（模型观测数、匹配行数或 Cox `fit$n`），
`events` 仍单独报告。确定性验证器/NLI 事实提取也会读取所有 AMR/毒力/质粒面板库与归一后的
dict MLST 结果。

### 研究会话任务（ADR-23：research 计划类型）

`research` 计划也可直接创建确定性 AMR 关联草案（等价 CLI `research create`，但经
计划确认与任务审计）：

```json
{"task_type": "research", "analysis": "session",
 "run_id": "5468...", "gene": "CARB-23", "test_name": "meropenem",
 "profile": "open-test"}
```

### 样本量与把握度（事先设计）

两比例比较（P1 关联设计的推广）的正态近似，纯标准库、确定性：

```bash
# 设计新研究：暴露/非暴露组预期耐药比例 → 每组所需 n
bacmap research stats power --p1 0.65 --p2 0.45 --power 0.8

# 以基线比例 + 目标 OR 表达（p1 自动推导）
bacmap research stats power --baseline 0.2 --odds 4

# 已有设计 → 达到的把握度
bacmap research stats power --p1 0.65 --p2 0.45 --n1 130 --n2 130

# 以某会话的观察比例作为设计假设（明示标注，不是事后功效）
bacmap research stats power --session rs-0123456789ab
```

输出为 `bacmap.power_two_proportions/1`：每组 n/总量、比例、alpha/power/ratio 与
告警（极端比例 <0.05/>0.95 或每组 n<30 时提示改用精确法）。**把握度是设计输入**：
比例应来自先验知识或既有会话的设计假设，绝不能把待检验数据的事后功效当证据
（session 模式的 `achieved_power_at_current_n` 仅为描述性字段）。

MCP（D2，只读计算）：`bacmap_research_power`。

### 外部验证（Woolf 齐性检验）

比较推导队列与独立验证队列的两个 2×2 关联是否一致：

```bash
bacmap research stats validate --derivation rs-aaa --validation rs-bbb
```

输出 `bacmap.external_validation/1`：各队列 OR/95% CI（0.5 校正）、固定合并 OR、
Q 统计量与 χ²(df=1) p 值、一致/异质性结论。注意：**一致性 ≠ 复现成功**——验证队列
可能把握度不足（配 `stats power` 评估）；异质性则不得直接合并，需解释差异来源。

### 投稿包

```bash
bacmap research package <study_id> --out ./submission --json
```

包含：

- `submission_manifest.json`——研究、发表门、blocker、文件 hash、数据/代码可用性声明；
- `strobe_checklist.json` / `strobe_checklist.md`——确定性 STROBE 草案，含 met/partial/
  missing 与 evidence ID；
- `artifacts/<session_id>/...`——会话图片、报告、论文草案，带 SHA-256 复制；
- `supplementary/analyses.json` + `analyses.tsv`——持久化分析结果及 hash；manifest 同时
  包含 `analyses` 摘要列表；
- `supplementary/claim-evidence/<claim_id>.md` + `supplementary/claims.json`——当前 Claim
  证据快照（报告/会话、证据边、账本）及 SHA-256；每次构建投稿包都会重新取快照，
  因此包内反映构建时已审核的证据。

清单只是草案，不是发表批准。叙述性条目（摘要、讨论、局限性、外推性、资助/利益冲突）在
人工完成前保持 `missing`。门通过是必要条件，不是充分条件。投稿包仅限 D0–D2：为 D3/D4
Study（或 session）构建或下载投稿包会被拒绝；只会复制解析路径位于 `$BACMAP_HOME/research`
内的产物。旧版 GET 投稿包页面在临时目录构建，不再删除版本化投稿包历史。

MCP（D2，只读）：`bacmap_research_reporting_checklist`。


## 13. 研究请求（Agent → 人）

自然语言指令可以先落成**草案请求**，而不是直接执行：

1. Agent 调用 MCP `bacmap_research_request`，提交问题、run ID、基因/表型、分析类型、
   可选 members/plan spec 与说明。它只写 `research.sqlite` 的草案，不创建
   Study/Cohort/Plan，也不执行任何分析；
2. Web **研究请求收件箱** 列出 proposed 请求；人工检查/修改 members 与 plan spec，
   点击 **确认并创建**；
3. bacmap 创建 Study → 冻结 Cohort → 冻结 Plan → 可选 session，并把 ID 回写到请求；
4. **拒绝** 把请求标记为 rejected 并记录原因。

CLI 兜底：

```bash
bacmap research request create --question "..." --run-id run-1 \
  --gene blaKPC-33 --test-name meropenem --analysis association
bacmap research request list
bacmap research request approve <request_id> --note "approved"
bacmap research request reject <request_id> --note "not needed"
```

MCP（D2+，local-trusted）：`bacmap_research_request`、`bacmap_research_requests`。


## 14. 图片迭代

草稿是一等对象，带反馈与最终确认门：

1. 在 session 页上传 SVG/PNG/PDF 草稿（≤10 MiB），填写说明；
2. **Figure 迭代** gallery 显示草稿、SHA-256、作者与状态；
3. 每个草稿可保存反馈；草稿保持 `draft`；
4. **最终 attach** 把草稿转为自定义图（`figure_custom` + provenance manifest）；
   **拒绝** 标记为 rejected。

只有 final 的草稿进入投稿包。草稿上传仅 Web；Agent 可经 MCP
（`bacmap_research_figure_drafts`）列出草稿与反馈，但不能最终确认。

CLI 兜底：

```bash
bacmap research figure drafts <session_id>
bacmap research figure feedback <draft_id> --text "use colorblind palette"
bacmap research figure finalize <draft_id> --recipe custom [--code plot.py]
bacmap research figure reject <draft_id> --note "wrong layout"
```


## 15. Markdown 渲染与投稿包历史

Session 页用安全 Markdown 子集渲染 `report.md` 与 `manuscript.md`（标题、列表、表格、
代码、粗体/斜体、链接）。原始 HTML 一律转义；链接仅允许 http(s)、mailto 与相对路径。

投稿包按 `research/packages/<study_id>/<package_id>/` 版本化，并写入 `research.sqlite`：

- `GET /research/studies/{study_id}/packages`——历史；
- `POST /research/studies/{study_id}/packages`——生成新投稿包（可选 label）；
- `GET /research/packages/{package_id}`——manifest、checklist、文件、blockers；
- `GET /research/packages/{package_id}/download.zip`——ZIP 下载。

旧的 `/research/studies/{study_id}/package` 保留为快速重建视图。


## 16. Checklist 编辑与签字

`/research/studies/{study_id}/checklist` 允许人工编辑确定性 STROBE 草案：

- 逐项 status（`met`/`partial`/`missing`/`not_applicable`）、evidence、note；
- **保存草稿** 把 overrides 写入 `checklist_reviews`（migration 8）；
- **签字确认** 要求没有 `missing` 项，并记录 reviewer/time/note；
- **重置** 删除 overrides，回到自动草案。

构建投稿包时会合并当前 overrides，manifest 携带编辑后的 checklist 与
`checklist_review` 状态。签字是报告辅助，不替代 G0–G3 或人工发表评审。


## 17. 证据链

研究对象会自动写入 `evidence_edges`：

| Edge | 含义 |
|---|---|
| `cohort --COHORT_OF--> study` | cohort 属于 study |
| `plan --PLAN_OF--> study` / `plan --PLANS_COHORT--> cohort` | plan 来源 |
| `session --PART_OF--> study` / `USES_COHORT` / `GENERATED_BY` | session 来源 |
| `claim --CLAIM_OF--> study` / `SUPPORTED_BY--> session` | claim 证据 |
| `experiment --EXPERIMENT_OF--> study` / `TESTS--> plan` | 执行账本 |
| `checklist --CHECKLIST_OF--> study` | checklist 编辑/签字 |
| `package --PACKAGE_OF--> study` | 投稿包 |
| `request --REQUEST_OF--> study` | 已确认研究请求 |

Edge 幂等（`ensure_edge`），在 Study/Session 页面显示，并可经 MCP
`bacmap_research_evidence` 或 CLI `bacmap research evidence <identifier>` 读取。


## 18. 持久化分析结果

确定性结果可以保存为一等对象并关联 Study：

- logistic / power / external-validation / advanced-statistics 结果（Web 表单可填
  Study 自动保存；CLI 支持 `--study`；容器化 advstats 经 `research` 计划另行留痕）；
- 系统发育 profile/plan/XML（Web 的“保存到 Study”动作；CLI 通用保存）。

每条记录包含 `analysis_id`、类型、标题、输入路径 + SHA-256、params、result JSON、
`result_sha256`、作者/时间，以及 `ANALYSIS_OF` 证据边。

```bash
bacmap research analysis list --study <study_id>
bacmap research analysis show <analysis_id>
bacmap research analysis save --study <study_id> --type phylo --result result.json \
  --input alignment.fasta --title "core alignment"
```

Web：`/research/studies/{study_id}/analyses` 与 `/research/analyses/{analysis_id}`。
MCP（只读）：`bacmap_research_analyses`、`bacmap_research_analysis`。

## 19. 教程：用外部 Agent（DSH）发起研究

本节回答两个最常被问的问题：**怎么在 DSH 里和 bacmap 交流？** 以及 **什么才算一个研究项目？**

### 19.1 一次性接入

在你实际使用的 DSH Profile 里注册 MCP 服务器（`$DSH_HOME` 默认 `~/.dsh`；每个
`profiles/<name>/` 目录各有一份副本，改你实际启动的那个）：

```yaml
# $DSH_HOME/profiles/<profile>/cordis.patch.yml
- insert:
  - id: mcp-bacmap
    name: '@deepseek-ai/dsh-mcp-client'
    config:
      serverName: bacmap
      transport: stdio
      command: pixi
      args: ['run', '--manifest-path', '/path/to/bacmap/pixi.toml', '-e', 'default',
             'bacmap', 'start', 'mcp', '--profile', 'local-trusted']
      failOnStartupError: true
```

Harness 背后的模型是云端 LLM 时应使用 `--profile cloud`（默认），DSH 接
`deepseek-account` 就属于这一类：cloud Profile 默认 D1、管理员最多放宽到 D2
（`[llm.data_policy] cloud_max_data_class = "D2"`）；D3/D4 永不出本地网络（ADR-16）。
研究会话内容是 D2，管理员把 cloud 上限放宽到 D2 后即可见。**只有对接本地/内网模型时**
才使用 `--profile local-trusted`（D4）——它需要 `[mcp] allow_local_trusted = true`，
且不得与云端端点搭配使用。

然后安装角色指引并检查接线：

```bash
bacmap agent install --harness generic --with-skills   # DSH 走 generic + .bacmap/skills
bacmap agent doctor
dsh tui --dump-config
```

连通性检查：让 Agent“列出 bacmap 的研究能力”——它应调用 `bacmap_research_capabilities`
（所有 Profile 都可见）。

### 19.2 检索还是研究：你的问题属于哪一种？

| 你想要 | 性质 | 工具 / 入口 |
|---|---|---|
| “哪些菌株携带基因 X？” | **检索**（只读） | `bio_search_samples`（`organism` + `amr_gene`）、`bio_query_lab_results`、`bio_query_metadata` |
| “基因 X 与表型 Y 在队列里是否关联？” | **研究**（统计） | `bacmap_research_request` → 人确认 → 会话（2×2、OR/CI、Fisher p、图、报告） |

查询本身不是研究项目；当队列变成**带治理 Profile、可评审、需人签字**的统计命题时，才是研究项目。

### 19.3 `run_id` 是必须的吗？

P1 会话确实必填 `run_id + gene + test_name`，但 run 只是**队列选择器**，不是被分析的对象：

```python
strain_ids = _run_strains(home, run_id)       # 圈定进入分析的菌株
genes      = _gene_present(home, strain_ids)  # 基因存在性：strain_amr_genes（GOM 全库）
phenos     = _phenotypes(home, strain_ids)    # 表型：lab_results（全库）
```

实际含义：

- 沙门菌都在**同一次批量 analyze** 里 → 这个 `run_id` 就等于“数据库中所有沙门菌”，直接用；
- 菌株分散在**多次运行** → 用 `run_ids` / `members` + `pathogen_scope` 提交研究请求
  （Study/Cohort 线，§13），或先提交一个批量 analyze 任务形成单一队列 run。

### 19.4 端到端对话示例

```text
1. “搜索所有携带 blaCTX-M-55 的沙门菌，给出它们的环丙沙星药敏结果”
   → bio_search_samples { organism: "Salmonella", amr_gene: "blaCTX-M-55" } + bio_query_lab_results

2. “这个队列够做关联检验吗？”
   → bacmap_research_power

3. “发起研究请求：blaCTX-M-55 携带 vs 环丙沙星耐药，沙门菌范围，run 用 <run_id>”
   → bacmap_research_request（只写 `proposed` 草案）

4. 人工步骤：Web → 研究请求收件箱 → 审阅 members/plan spec → 确认并创建
   → Study → 冻结 Cohort → 冻结 Plan → 会话（2×2 / OR / 图 / 报告）
```

### 19.5 必须知道的边界

1. **提案不是执行**。`bacmap_research_request` 只写草案；确认发生在 bacmap 自有界面
   （Web 收件箱、`bacmap research request approve`、`/api/v1`）。MCP elicitation 或 Harness
   工具审批不算确认证据（ADR-21）。
2. **P1 能力范围**：每次会话一个 AMR 关联、确定性统计、无 LLM 生成文本、不采新数据。
   `open-test` 输出标 `TEST/UNVERIFIED`；`research` / `publication` 为 `REVIEW REQUIRED`。
3. **数据前置**：已存在的 run（`runs.sqlite`）、`strain_amr_genes` 中的基因（`gom.sqlite`）、
   `lab_results` 中的表型。缺了就先跑 analyze 或补录药敏。

## 20. 研究编排层（P1：线性 DAG）

> 状态：P1（2026-11）。设计见 `dev/PLAN-research-orchestration.md`。
> P1 已落地执行器（算子 + DAG + 产物 + 检查点），P2 落地中文监测报告、
> 数字审计门与导出，P3 落地**计划器**（问题 → DAG 草案）。LLM 行文与环境构建
> 仍属后续阶段。

### 20.1 一个 DAG = 一个 research 任务

DAG 不是新任务类型，而是 `research` 任务的第三种分析方式（`analysis="dag"`）。
它仍走既有计划闭环：**创建计划 → 人在 `bacmap plan confirm` 确认 → 引擎执行**。
确认绑定 `(plan_id, version, plan_hash)`；`plan_hash` 覆盖 DAG 规范 JSON、
算子版本与输入指纹。

```json
{
  "schema": "bacmap.research.dag/1",
  "nodes": [
    {"id": "cohort", "op": "cohort.from_run@1.0", "params": {"run_id": "<run_id>"}},
    {"id": "assoc", "op": "stats.assoc@1.0",
     "params": {"gene": "blaCTX-M-15", "test_name": "meropenem"},
     "inputs": {"cohort": "cohort.cohort"}},
    {"id": "forest", "op": "figure.forest@1.0", "params": {},
     "inputs": {"table": "assoc.table"}},
    {"id": "report", "op": "text.report@1.0", "params": {},
     "inputs": {"table": "assoc.table", "figure": "forest.figure"}}
  ],
  "checkpoints": ["assoc"]
}
```

`inputs` 即边：`"<节点>.<端口>"`。端口类型不匹配、缺输入、有环、检查点无产物
都会在**确认前**被拒绝。

### 20.2 CLI

```bash
bacmap research dag catalog                 # 已注册算子
bacmap research dag validate dag.json       # 校验（不执行）
bacmap research dag submit dag.json         # 创建计划（一个 research 任务）
bacmap plan confirm <plan_id>               # 人确认 → 提交执行
bacmap research dag nodes <task_id>         # 节点状态
bacmap research dag artifacts <task_id>     # 产物清单
bacmap research dag report <task_id>        # 打印中文监测报告
bacmap research dag export <task_id> --out DIR  # 导出 report.md + figure.svg + provenance.json
bacmap research dag replay <task_id> --node ID # 单节点重放并比对产物哈希
bacmap research dag gc [--keep-days N] [--apply] # 清理无引用产物（默认 dry-run）
bacmap research dag resume <task_id>        # 从检查点继续

bacmap research ask "问题..." [--max-class 2] [--no-checkpoints] [--out dag.json]
```

### 20.3 检查点（半自动研究）

`checkpoints` 里的节点执行完，任务转入 `paused` 并保留产物；查看后再
`bacmap research dag resume <task_id>` 继续。恢复时已完成节点不会重跑
（`dag_nodes` 记录为证），适合"先看关联结果，再决定要不要出图/成文"。

### 20.4 产物与证据

- 产物内容寻址：`sha256:<hex>`，落 `$BACMAP_HOME/artifacts/<aa>/<sha256>.json`；
- 同一内容重复写入幂等，节点缓存与重放依赖这一点；
- `text.report` 返回 `slots`（数字槽位）与 `claims`（含证据 artifact id）；
- **数字审计门**已启用：报告文本中的每个数字必须能回溯到槽位或模板常量，
  出现"凭空数字"直接拒绝生成（`numeric_audit.py`）；
- 当前报告由模板确定性渲染，**无 LLM 行文**；`dag export` 同时输出
  `provenance.json`（节点状态、产物哈希、claims、审计结果）。

### 20.5 P1 算子

| 算子 | 输入 → 输出 | 说明 |
|---|---|---|
| `cohort.from_run@1.0` | — → Cohort | 从既有 run 取菌株集合 |
| `stats.assoc@1.0` | Cohort → Table | 2×2 关联（OR/95% CI/p） |
| `figure.forest@1.0` | Table → Figure | 森林图 SVG |
| `text.report@1.0` | Table + Figure → Text | 中文监测报告（槽位渲染） |
| `text.manuscript@1.0` | Table + Figure? → Text | 英文 IMRAD 稿（数据成文） |
| `script.python@1.0` | Artifact? → Artifact + Text | 沙箱内任意 Python（无网络） |
| `env.build@1.0` | — → Env | 按白名单源构建镜像（Podman） |

### 20.6 边界

1. **线性执行**：P1 只支持 `execution.mode="linear"`；并行与分支在 P2。
2. **无嵌套**：节点不得内嵌 DAG；需要"子研究"时新建计划并引用父产物。
3. **无计划器**：DAG 目前手写；自然语言生成在 P3。
4. **数据级别**：算子声明 `data_class`，DAG 声明的上限不得低于任一节点；越界在
   校验期拒绝（ADR-16）。
5. **任意代码/装软件**：P1 尚未开放（`script.*` / `env.build` 属 P4-P5）；当前只有
   四个确定性算子。

### 20.7 计划器（P3）

```bash
bacmap research ask "这批沙门菌里 blaCTX-M-15 与美罗培南有没有关联？给我一份监测报告" \
  --out /tmp/dag.json
bacmap research dag submit /tmp/dag.json
bacmap plan confirm <plan_id>
```

- 计划器只拿到**算子目录 + 最近 run 摘要**（run_id/菌株数/时间），不接触样本明细；
- 缺关键参数（基因、药物、run_id）时返回澄清问题，**不猜**；
- 输出过与手写 DAG 相同的校验；失败自动修复最多 3 轮；
- 只输出草案，不创建计划、不确认；MCP 对应工具 `bacmap_research_plan`；
- 需要 `[llm.routing] planner = <端点名>`（云端点必须显式点名，数据级别上限 D2）。

### 20.8 开放算子与环境构建（P4）

**`script.python`**（`data_class=3`，`approval=code`）：

- 脚本读取 `/workspace/inputs/data.json`（上游有 `data` 端口时），
  必须把 JSON 结果写到 `/workspace/result.json`；
- 容器内 `--network none`，只能访问工作区；
- 代码全文进入 DAG 参数，计划确认页可见；`code_review=always` 时执行前还要单独签字。

**`env.build`**（`data_class=0`，`approval=code`）：

- 参数：`base` / `apt` / `pip` / `script` / `tag`；
- 必须配置 `[research.env] allow_network=true` 且 `mirrors` 非空，否则直接拒绝；
- 产出镜像 tag + digest + 渲染出的 Dockerfile（全部进产物，可审计）；
- 构建是**唯一**允许联网的执行路径；构建容器不挂载任何业务数据。

**审核三档**：`[research.approval] code_review = always|plan|off`（配置参考 §10.1）。
`always`（默认）在执行代码节点前把任务置为 `awaiting_approval`，
`bacmap task approve <id>` 后自动重启工作流；`plan` 以计划确认为准；`off` 不额外审核。

```json
{
  "schema": "bacmap.research.dag/1",
  "data_class": 3,
  "execution": {"mode": "linear", "on_failure": "fail_fast"},
  "nodes": [
    {"id": "cohort", "op": "cohort.from_run@1.0", "params": {"run_id": "<run_id>"}},
    {"id": "assoc", "op": "stats.assoc@1.0",
     "params": {"gene": "blaCTX-M-15", "test_name": "meropenem"},
     "inputs": {"cohort": "cohort.cohort"}},
    {"id": "custom", "op": "script.python@1.0",
     "params": {"code": "import json; json.dump({'n': 1}, open('/workspace/result.json','w'))", "objective": "自定义统计"},
     "inputs": {"data": "assoc.table"}}
  ]
}
```

### 20.9 英文 IMRAD 稿（P5）

`text.manuscript` 把同一批统计产物写成英文稿：Abstract / Introduction / Methods /
Results / Discussion / Limitations / Data availability。与中文报告共用**数字槽位**与
**数字审计门**，因此稿中的每个数字同样可回溯到 Table 产物。

- 不生成文献引用：References 由人工或既有 `write` 任务（引用门）补齐；
- `dag export` 会按模板命名：`imrad-*` → `manuscript.md`，否则 `report.md`；
- 图可选：没有 Figure 输入时省略图注。

```bash
bacmap research dag export <task_id> --out ./submission
# submission/manuscript.md
# submission/figure.svg
# submission/provenance.json
```

### 20.10 缓存、并行、重放与回收（P6）

- **节点缓存**：`determinism=deterministic` 的算子按
  `(算子版本, 参数, 输入产物 id)` 做键；跨任务命中时节点标记 `cache_hit=1` 并复用产物。
  `script.python` 声明为 stochastic，不进入缓存。缓存命中的任务仍能列出/导出复用来的产物。
- **并行执行**：`"execution": {"mode": "parallel"}` 时按依赖分层，同层节点并发执行
  （最多 4 个）；检查点在整层完成后暂停。
- **单节点重放**：`bacmap research dag replay <task_id> --node <id>` 用同一算子/参数/输入
  重算一次，比对产物哈希（确定性算子应完全一致）。
- **产物回收**：`bacmap research dag gc [--keep-days N] [--apply]`；默认 dry-run。
  只删除**未被节点输出或 claims 证据引用**的产物。
- **Web 时间线**：控制台 `/console/research/dag/<task_id>`（任务详情页「DAG 时间线」按钮进入）
  展示节点状态、缓存命中、错误与产物预览；暂停/待审批时可直接恢复或批准代码。
- **只读 API**：`GET /api/v1/research/dag/{task_id}` 返回 run / nodes / artifacts；
  产物内容经 `.../artifacts/{artifact_id}` 读取（仅限该任务可见产物）。

```bash
bacmap research dag replay <task_id> --node assoc
bacmap research dag gc --keep-days 30 --apply
```
