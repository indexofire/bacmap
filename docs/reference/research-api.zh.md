# Research API（P1）

所有路由在 `/api/v1/research` 下，鉴权与 Web 控制台相同。研究内容是 **D2**（单株 AMR/表型），
只对允许 D2 的 Profile 开放。

## 待办中心

```http
GET /api/v1/research/worklist
```

返回 `{claims, plans, hotspots, imports, task_approvals, totals}`：proposed/supported Claim、
draft 计划、有未读命中的热点（按用户）、待审核导入提案与等待审批的任务。需要
`research.read`；各部分按登录主体可处理的项过滤。

## 能力

```http
GET /api/v1/research/capabilities?profile=open-test
```

```json
{
  "profile": "open-test",
  "statuses": ["complete_test", "review_required", "reviewed"],
  "artifacts": ["figure", "report", "manuscript"],
  "description": "P1 Research Workbench: ..."
}
```

## 会话

```http
GET  /api/v1/research/sessions?limit=50
POST /api/v1/research/sessions
GET  /api/v1/research/sessions/{session_id}
GET  /api/v1/research/sessions/{session_id}/ledger
```

创建请求：

```json
{
  "run_id": "9a31c2...",
  "gene": "blaKPC-33",
  "test_name": "meropenem",
  "profile": "open-test"
}
```

响应（节选）：

```json
{
  "session": {
    "session_id": "rs-0123456789ab",
    "run_id": "9a31c2...",
    "gene": "blaKPC-33",
    "test_name": "meropenem",
    "profile": "open-test",
    "status": "complete_test",
    "label": "TEST/UNVERIFIED",
    "data_class": 2
  },
  "stat": {
    "table": {
      "gene_pos_resistant": 6,
      "gene_pos_susceptible": 1,
      "gene_neg_resistant": 2,
      "gene_neg_susceptible": 7
    },
    "odds_ratio": 21.0,
    "ci_low": 1.8,
    "ci_high": 244.0,
    "p_value": 0.04,
    "n": 16,
    "diagnostics": []
  },
  "artifacts": [
    {"kind": "figure", "path": ".../figure.svg", "sha256": "..."},
    {"kind": "report", "path": ".../report.md", "sha256": "..."},
    {"kind": "manuscript", "path": ".../manuscript.md", "sha256": "..."}
  ]
}
```

## 通用关联会话（多 run / 多暴露 / 多表型）

`POST /api/v1/research/sessions` 也接受通用 `spec`（不再要求单基因/单表型）：

```json
{
  "analysis_type": "association",
  "cohort_id": "cohort-...",
  "study_id": "study-...",
  "profile": "research",
  "spec": {
    "cohort_id": "cohort-...",
    "exposures": [
      {"kind": "gene", "name": "blaKPC-33"},
      {"kind": "metadata", "name": "sample_source", "value": "clinical"},
      {"kind": "serotype", "name": "serotype", "value": "O3:K6"}
    ],
    "outcomes": [{"test_name": "meropenem"}, {"test_name": "ciprofloxacin"}],
    "multiple_testing": "bh"
  }
}
```

- 数据范围：`cohort_id`（推荐，Cohort 成员可跨 run）或 `run_ids` / `run_id`；
- 暴露类型：`gene`、`plasmid`、`serotype`、`mlst_st`、`species`、`metadata`；
- 元数据/分类暴露必须给 `value`；基因/质粒用存在性；
- 结局是 `lab_results` 中的二分类药敏检测名；
- `multiple_testing` 为 `bh`（默认）或 `none`。

响应新增 `result.rows`，每行是一组 2×2 关联（暴露、结局、OR/CI、p、BH q、n）；
`stat` 仍只用于兼容旧的单基因会话。通用会话产物为 `report.md` 与 `manuscript.md`。

## 产物

```http
GET /api/v1/research/sessions/{session_id}/figure.svg
GET /api/v1/research/sessions/{session_id}/report.md
GET /api/v1/research/sessions/{session_id}/manuscript.md
```

`figure.svg` 为 `image/svg+xml`；报告为 `text/markdown`。同一 session 的产物不可变；新分析创建新
session。

## 研究热点与查询器

读操作需要 `research.read`；热点/查询器写操作需要 `research.hotspot_manage`；
扫描与命中转化需要 `research.mine`。accounts 模式下这些权限属于 `researcher` 与
`admin`；`analyst` 可读，但不能创建或挖掘。

```http
GET /api/v1/research/hotspots?limit=100&include_archived=false
POST /api/v1/research/hotspots
```

```json
{"title": "碳青霉烯耐药", "question": "是否出现新的 NDM/KPC 组合？", "tags": ["AMR"]}
```

```http
GET /api/v1/research/hotspots/fields
```

返回受控字段目录（`key`、`label`、`kind`、`ops`、`source`）。客户端不得编造字段；
服务端对未知字段/操作符返回 `400`。

```http
POST /api/v1/research/hotspots/preview
```

```json
{"dsl": {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]}}
```

返回 `{count, scanned, fields, items, warnings}`，不写任何数据。

```http
POST /api/v1/research/hotspots/translate
```

```json
{"question": "找广东的肺炎克雷伯菌，携带 NDM 或 KPC，且对美罗培南耐药"}
```

LLM 只生成 DSL；响应为 `{dsl, explanation, warnings}`，且 DSL 仍要经过服务端白名单
校验。没有可用 LLM 端点时返回 `503`，客户端应回退到结构化编辑器。

```http
GET    /api/v1/research/hotspots/{hotspot_id}
PATCH  /api/v1/research/hotspots/{hotspot_id}
POST   /api/v1/research/hotspots/{hotspot_id}/queryers
PATCH  /api/v1/research/queryers/{queryer_id}
DELETE /api/v1/research/queryers/{queryer_id}
POST   /api/v1/research/queryers/{queryer_id}/scan
POST   /api/v1/research/hotspots/{hotspot_id}/scan
GET    /api/v1/research/hotspots/{hotspot_id}/matches?unseen_only=true
POST   /api/v1/research/hotspots/{hotspot_id}/seen
POST   /api/v1/research/matches/{match_id}/dismiss
POST   /api/v1/research/hotspots/{hotspot_id}/promote
GET    /api/v1/research/hotspots/unread
```

未读/已读状态按用户隔离：命中响应里的 `seen_at` 是当前用户的阅读时间，
`unseen_only=true` 按当前用户过滤，旧版全局 `seen_at` 视为已读。`POST /seen` 只标记
当前用户的命中，不影响其他用户。

提升接口（`POST /research/hotspots/{id}/promote`）接受
`{match_ids?, question?, create_plan: true}`：创建 Study + Cohort；当 `create_plan` 为真且
至少有一个耐药基因时，自动冻结队列并创建 AnalysisPlan 草案，暴露变量取富集靠前的基因，
结局取命中集中同时有 R/S 的化验项目。响应包含 `plan` 与 `plan_warnings`；计划仍是草案，
需人工复核后才能冻结/执行。`PATCH /research/plans/{id}` 可更新草案 spec（重算
`plan_hash`）；已冻结计划返回 `409`。

创建查询器会做一次历史回填。之后 Web 守护进程只对每个成功的
`analyze`/`reanalyze`/`record` 任务涉及的菌株重新求值；命中按
`(queryer_id, queryer_version, subject_id, run_id)` 去重。提升操作会用当前命中集
创建 Study + Cohort。

```http
GET /api/v1/research/hotspots/{hotspot_id}/mining?background=all|same_species&min_matches=2
```

返回当前命中集的描述性挖掘概览：

```json
{
  "n_matches": 12,
  "n_unique_strains": 12,
  "n_background": 480,
  "genes": {
    "distribution": [{"name": "blaNDM-5", "count": 9, "pct": 75.0}],
    "enrichment": [{
      "gene": "blaNDM-5", "in_matches": 9, "match_pct": 75.0,
      "in_background": 4, "background_pct": 0.8,
      "odds_ratio": 361.0, "ci_low": 42.0, "ci_high": 3100.0,
      "p_value": 1e-9, "q_value": 2e-8, "lift": 93.75
    }]
  },
  "gene_pairs": [{"genes": ["blaKPC-2", "blaNDM-5"], "count": 4, "pct": 33.3}],
  "species": [], "mlst_st": [], "province": [], "sample_source": [], "temporal": [],
  "warnings": [],
  "guard": "Descriptive screening only..."
}
```

`background=all` 以全库中未命中的菌株为背景；`background=same_species` 只保留命中集
出现的物种。q 值为基因间 Benjamini–Hochberg 校正，仅用于排序；该接口不创建 Claim、
不改变证据等级。

```http
POST /api/v1/research/hotspots/{hotspot_id}/report
```

```json
{"queryer_id": null, "background": "same_species", "min_matches": 2}
```

渲染 Markdown 报告，写入
`$BACMAP_HOME/research/hotspots/<hotspot_id>/reports/<report_id>.md`（0600），记录
SHA256，返回 `{report_id, sha256, path, summary, download_url, ...}`。需要
`research.mine`（researcher/admin）与 CSRF。

```http
GET /api/v1/research/hotspots/{hotspot_id}/reports?limit=20
GET /api/v1/research/hotspots/{hotspot_id}/report.md[?report_id=...]
```

列出报告历史，或返回最新/指定 Markdown（附件下载）。读取需要 `research.read`。
报告不包含患者身份字段，是描述性筛选产物，不创建 Claim。

```http
POST /api/v1/research/hotspots/{hotspot_id}/claim
```

```json
{"study_id": "study-...", "claim_type": "observation",
 "wording": "观察到 NDM 富集", "evidence_level": "E1",
 "report_id": "hreport-..."}
```

在 Study 中创建一条 **proposed** Claim，证据记录 report_id + SHA256，并写入
`SUPPORTED_BY`/`DERIVED_FROM` 证据边。需要 `research.mine`（researcher/admin）+ CSRF。
省略 `report_id` 时使用最新报告；无报告返回 `404`。Claim 仍走正常人工审核门，
绝不会自动批准。




## 错误

```json
{"code": "not_found", "error": "no such run: ..."}
{"code": "validation_error", "error": "run_id, gene and test_name are required"}
```

| Code | HTTP |
|---|---|
| `validation_error` | 400 |
| `not_found` | 404 |
| `conflict` | 409 |

## CSRF

Cookie 模式下，`POST /research/sessions` 需要 `X-CSRF-Token`，值等于 `bacmap_csrf` cookie。
Web 表单会自动带上。

## P2 研究语义对象

```http
GET  /api/v1/research/studies
POST /api/v1/research/studies
GET  /api/v1/research/studies/{study_id}

POST /api/v1/research/cohorts/preview
POST /api/v1/research/cohorts
POST /api/v1/research/cohorts/{cohort_id}/freeze

POST /api/v1/research/plans
POST /api/v1/research/plans/{plan_id}/freeze
POST /api/v1/research/plans/{plan_id}/run
POST /api/v1/research/experiments
GET  /api/v1/research/experiments?study_id=&plan_id=
GET  /api/v1/research/studies/{study_id}/publication-readiness

POST /api/v1/research/claims
POST /api/v1/research/claims/from-session
POST /api/v1/research/claims/{claim_id}/review

GET  /api/v1/research/cohorts?study_id=
GET  /api/v1/research/cohorts/{cohort_id}
GET  /api/v1/research/plans?study_id=
GET  /api/v1/research/plans/{plan_id}
GET  /api/v1/research/claims?study_id=
GET  /api/v1/research/claims/{claim_id}
GET  /api/v1/research/ledger?object_type=&object_id=
GET  /api/v1/research/benchmarks/amr
GET  /api/v1/research/benchmarks/bvbrc-amr
GET  /api/v1/research/benchmarks/osf-cohort
GET  /api/v1/research/benchmarks/verify?dataset=bvbrc_kpn_meropenem|osf_n78q3

POST /api/v1/research/outbreak/analyze
POST /api/v1/research/explore
```

创建 Study：

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"question":"blaKPC-33 是否与耐药相关？","pathogen_scope":"KPN","data_class":2}' \
  http://127.0.0.1:8800/api/v1/research/studies
```

创建并冻结 Cohort：

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"study_id":"study-...","name":"discovery","rules":{"qc":true},
       "members":[{"isolate_id":"I1","dataset_id":"D1","run_id":"R1"}]}' \
  http://127.0.0.1:8800/api/v1/research/cohorts

curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/research/cohorts/<cohort_id>/freeze
```

创建并冻结 Plan：

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"study_id":"study-...","cohort_id":"cohort-...","spec":{"endpoint":"mic"}}' \
  http://127.0.0.1:8800/api/v1/research/plans

curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/research/plans/<plan_id>/freeze
```

创建并审核 Claim：

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"study_id":"study-...","claim_type":"association",
       "wording":"blaKPC-33 与耐药相关","evidence_level":"E2",
       "evidence":{"stat":"s1"}}' \
  http://127.0.0.1:8800/api/v1/research/claims

curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"decision":"support","message":"reviewed"}' \
  http://127.0.0.1:8800/api/v1/research/claims/<claim_id>/review
```

Cohort 冻结计算规范快照哈希；Plan 需要已冻结 Cohort 并带确定性哈希。
`POST /research/plans/{id}/run` 在计划 spec 含 `run_id`/`gene`/`test_name` 时执行 P1 AMR
配方，并把 session 关联到 study/cohort/plan。

Claim 审核支持 `support`、`challenge`、`reject`、`approve`。support/approve 前有最低门：

- association → E2+；
- transmission → E3+，且有时间/流行病学证据；
- causal → E3+，且有实验/干预设计；
- mechanism → E4，且有功能证据；
- association/observation 的措辞不得使用因果/机制/传播语言。

`POST /research/cohorts/preview` 不写库地报告重复 isolate/dataset 与缺失 run。
`POST /research/claims/from-session` 把已关联 Study 的 P1 会话转成 association Claim 草案，
证据中携带 stat 表与 run。

## Experiment 与发表门

每次实际执行都应绑定冻结计划记录（追加式；偏离必须写说明）：

```http
POST /api/v1/research/experiments
GET  /api/v1/research/experiments?study_id=&plan_id=
```

```json
{
  "plan_id": "plan-...",
  "status": "success",
  "run_ids": ["run-..."],
  "outcome": {"n": 965},
  "deviation": ""
}
```

`status` 取 `success`/`failed`/`negative`/`deviated`。记录保存计划的哈希，后续计划修订不会与
已执行版本混淆。

```http
GET /api/v1/research/studies/{study_id}/publication-readiness
```

返回 `ready` 与四个门：

- **G0** 已冻结 Cohort 与已冻结 Plan，哈希有效；
- **G1** 至少一个 supported/approved Claim 通过等级/措辞门，且无未处理的 challenged Claim；
- **G2** Study 与关联 session 在 D0–D2；
- **G3** success/negative Experiment 与计划哈希匹配并带 run ID。

`ready=true` 是必要条件而非充分条件；仍需人工发表评审。

`GET /research/benchmarks/amr` 运行 L0 AMR 2×2 基准（positive/null/negative）。

## 科学基准（真实数据）

真实数据快照不入库。把 `BACMAP_BENCHMARK_DATA` 指向数据集目录（或包含
`bvbrc_kpn_meropenem`/`osf_n78q3` 的父目录），或放到 `$BACMAP_HOME/benchmarks/`。

```http
GET /api/v1/research/benchmarks/bvbrc-amr
GET /api/v1/research/benchmarks/osf-cohort
GET /api/v1/research/benchmarks/verify?dataset=bvbrc_kpn_meropenem
```

- `bvbrc-amr` 返回每个靶点的 2×2、OR、95% CI、Fisher p、BH q、方向，并按预设方向给出
  `passed`（碳青霉烯酶为正；CTX-M 作为混杂示例预期非正）。
- `osf-cohort` 返回表型覆盖率、研究来源构成、折点计数与明确限制；不重算变异或谱系。
- `verify` 按数据集 `manifest.json` 校验每个文件的 SHA-256 与最小行数；快照被替换会返回
  `ok=false`。

数据目录不存在时两者都返回 `available=false`，这不是错误。

## 暴发事件挖掘与候选探索

```http
POST /api/v1/research/outbreak/analyze
```

```json
{
  "events": [
    {"case_id": "A", "event_date": "2020-01-02", "location": "Ward1",
     "source": "outbreak-A", "phenotype": "Resistant", "lineage": "L1"}
  ],
  "min_count": 5
}
```

返回地点+日期精度聚类、聚集/散在计数，以及 BH 校正后的分类关联。它**不推断传播**；
传播需要外部分型 + 时间/流调证据。

```http
POST /api/v1/research/explore
```

```json
{
  "study_id": "study-...",
  "role": "screening",
  "cases": [{"exposure": "KPC", "outcome": "meropenem", "table": [20, 2, 2, 20]}],
  "budget": {"max_tests": 200, "max_candidates": 20, "min_n": 20, "max_q": 0.05}
}
```

只对 screening 数据排序候选。`role` 非 `screening` 会被拒绝；候选只是提议，不会创建
Claim 或改变证据等级。

## 文献与 Claim 引用

```http
GET    /api/v1/research/references?q=NDM&limit=100
POST   /api/v1/research/references
POST   /api/v1/research/references/lookup
POST   /api/v1/research/references/import
GET    /api/v1/research/references/export?format=bibtex|ris|markdown|vancouver|apa&claim_id=...
GET    /api/v1/research/references/{reference_id}
GET    /api/v1/research/claims/{claim_id}/references
POST   /api/v1/research/claims/{claim_id}/references
DELETE /api/v1/research/claims/{claim_id}/references/{reference_id}
```

文献元数据：`title`（必填）、`doi`、`pmid`、`authors`、`journal`、`year`、`abstract`、
`url`、`source`；DOI/PMID 去重，`POST` 返回 `{reference_id, ..., deduplicated}`。
Claim 绑定体为 `{"reference_id": "...", "role": "supporting|contrasting|method|background"}`。
写操作需要 `research.write` + CSRF，读需要 `research.read`。Claim 进入
`approved_for_export` 后绑定/解绑返回 `409`（引用锁定）。

`GET /research/references/export` 以 `bibtex`/`ris`/`markdown`/`vancouver`/`apa` 返回附件；
传 `claim_id` 只导出该 Claim 绑定文献，传 `q` 导出检索结果；未知格式返回 `400`。

`POST /research/references/import` 接受 `{"text": "...", "format": "auto|bibtex|ris"}`
（上限 2 MB / 1000 条），返回 `{parsed, imported, deduplicated, errors, references}`。
本地解析，DOI/PMID 去重复用已有记录；需要 `research.write` + CSRF。

`POST /research/references/lookup` 接受 `{"doi": "..."}` 或 `{"pmid": "..."}`，从 Crossref /
NCBI E-utilities / Europe PMC 导入元数据。默认关闭；设置 `BACMAP_LITERATURE_ONLINE=1`
才启用，`GET /api/v1/capabilities` 以 `literature_online`（并在 `features` 中列出
`literature.online`）报告该开关，控制台据此禁用/启用查询表单。出网只有标识符（D0/D1）；
禁用返回 `403`，标识符非法 `400`，上游失败 `502`，重复返回 `deduplicated: true`。

## 从会话创建 Claim

```http
GET  /api/v1/research/claims/{claim_id}/context
POST /api/v1/research/claims/from-session
```

```json
{"session_id": "rs-...", "wording": "NDM 与美罗培南耐药相关", "evidence_level": "E2"}
```

为关联到 Study 的会话创建 `proposed` association Claim。同时支持 P1 单基因路径
（`stat`）与通用多暴露会话（`result.rows`）；证据记录 `session_id`、run ids、分析类型
与结果载荷。需要 `research.write` + CSRF；仍走人工审核门。

```http
POST /api/v1/research/claims/{claim_id}/export
GET  /api/v1/research/claims/{claim_id}/exports
GET  /api/v1/research/claims/{claim_id}/evidence.md[?export_id=...]
```

`POST` 将 Claim 证据写成 Markdown 快照，落盘
`$BACMAP_HOME/research/claims/<claim_id>/exports/<export_id>.md`（0600），记录 SHA256，
返回 `{export_id, sha256, path, download_url}`；需要 `data.export` + CSRF。`GET` 列出
历史或返回最新/指定 Markdown（附件），需要 `research.read`。

`GET /research/claims/{id}/context`（`research.read`）返回 Claim 及其证据边、账本、
关联热点报告（id/SHA256/摘要/下载 URL）和/或会话（含 `result.rows`），供审核页使用。

## 研究 DAG（P6）

```http
GET /api/v1/research/dag/{task_id}
```

返回研究 DAG 任务的只读视图：

```json
{
  "run": {"task_id": "...", "dag_hash": "...", "state": "succeeded", ...},
  "nodes": [{"node_id": "assoc", "op": "stats.assoc@1.0", "state": "succeeded", "cache_hit": 0}],
  "artifacts": [{"artifact_id": "sha256:...", "type": "Table", "size_bytes": 471, ...}]
}
```

- 任务不存在（且无节点记录）→ `404`；
- 只读，不触发执行；鉴权与其它 `/api/v1` 路由一致；
- 供 Web 时间线与外部集成使用。

```http
GET /api/v1/research/dag/{task_id}/artifacts/{artifact_id}
```

返回单个产物的内容 `{artifact_id, type, value}`。只允许读取**该任务可见**的产物
（本任务产出或节点引用/缓存复用），否则 `404`。

