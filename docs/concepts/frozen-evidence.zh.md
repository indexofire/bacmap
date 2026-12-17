# 冻结设计证据镜像

本可提交镜像跟踪近期修订证据小节（§10.75 起）；本地 `dev/research-framework-evidence.md` 仍是 AGENTS.md 规则 1 所指的工作日志，全部修订摘要见[冻结设计](frozen-design.zh.md)修订表。
# Research framework evidence

## §10.75 researcher role + research hotspots (v1.10.75, 2026-12-13)

### Decision

- Add `researcher` as a first-class role: analyst review surface + exclusive
  research-hotspot/queryer management and data mining.
- Data deletion is admin-only. `analyst` and `researcher` no longer receive
  `data.delete`.
- A hotspot owns 1..N queryers. Queryers are controlled DSL only; AI translates
  natural language to DSL and never executes SQL or code.
- On a successful analyze/reanalyze/record task, only affected strains are
  re-evaluated; matches are deduplicated and surfaced as unread counts.

### Implementation evidence

- `store/users.py` + `store/schema.py` migration 10: users CHECK constraint
  includes `researcher`; table rebuilt in one transaction with data preserved.
- `interfaces/web/rbac.py`: new `RESEARCH_HOTSPOT_MANAGE` / `RESEARCH_MINE`
  permissions; researcher permission set; analyst delete removed.
- `research/hotspots.py`: field registry, DSL validation/evaluation, preview,
  hotspot/queryer store, backfill, dedup, promote-to-Study/Cohort.
- `research/store.py` migration 13: hotspots, queryers, matches, events, watcher
  cursor.
- `agent/llm/hotspot_query.py`: D1 natural-language → DSL translation, followed by
  server-side `validate_dsl`.
- `interfaces/web/hotspot_watch.py`: task.state watcher; analyze/reanalyze use the
  run's strain_ids, record resolves affected strains/specimens.
- Vue: `ResearchHotspotsView.vue`, `ResearchHotspotView.vue`, research-page tab.

### Verification

- `pixi run -e dev test`: 2680 passed (baseline 2661 + 19 new tests).
- `pixi run -e dev lint`, `typecheck`, `contracts`, `docs-build`: green.
- Manual smoke: DSL preview/backfill/dedup/unread/promote; watcher with a fake
  analyze event and run; API permission checks for admin/researcher/analyst/user.

### Boundaries / follow-ups

- Binary lab outcomes only; no literature retrieval, gene-polymorphism workflow,
  or automatic Claim creation in this version.
- No arbitrary SQL or script execution. Query fields are a fixed registry.

## §10.76 hotspot mining overview + CLI (v1.10.76, 2026-12-13)

### Decision

- Add a descriptive mining summary on top of hotspot matches: distributions,
  gene enrichment vs background, temporal trend and co-occurring gene pairs.
- Add CLI parity for hotspots/queryers.

### Implementation evidence

- `research/hotspot_mining.py`: `summarize_hotspot` reuses `associate_counts` and
  `benjamini_hochberg`; background is all indexed strains excluding matches, or
  only species present in the match set; warns on empty/truncated background.
- `GET /research/hotspots/{id}/mining` (`research.read`) and Vue mining panel.
- `bacmap research hotspot ...` and `bacmap research queryer ...` handlers/parser.

### Verification

- `pixi run -e dev test`: 2687 passed (2680 + 7).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.
- Manual CLI smoke: create hotspot, add queryer/backfill, mining JSON, promote.

## §10.77 hotspot reports (v1.10.77, 2026-12-13)

### Decision

- Turn a hotspot's current match set + mining overview into a reproducible Markdown
  report with SHA256 and history.
- Report must exclude patient identity fields and remain a descriptive screening artifact.

### Implementation evidence

- `research/hotspot_report.py`: render/generate/list/read; path confinement under
  `research/hotspots`; 0600 file mode.
- research.sqlite migration 14: `research_hotspot_reports`.
- API: POST report (`research.mine`), list/read (`research.read`).
- Vue: Generate/Download/History on the hotspot detail page.
- CLI: `bacmap research hotspot report|reports`.

### Verification

- `pixi run -e dev test`: 2692 passed (2687 + 5).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.
- Manual CLI: report generation with `--out`, history listing.

## §10.78 per-user unread state (v1.10.78, 2026-12-13)

### Decision

- Unread/read state must be per researcher; one user marking matches read must not
  hide them from another.
- Legacy global `seen_at` remains read-compatible.

### Implementation evidence

- research.sqlite migration 15: `research_match_reads(match_id, user_id, seen_at)`.
- `HotspotStore`: per-user unread counts, unseen filter, `mark_seen`, dismiss read row.
- API uses `actor(request)`; CLI uses `--by`.
- Tests: unit per-user read isolation; API two-researcher isolation; CLI `seen`.

### Verification

- `pixi run -e dev test`: 2694 passed (2692 + 2).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.79 promote to draft plan (v1.10.79, 2026-12-13)

### Decision

- Hotspot promotion should produce an executable starting point, not just a Study/Cohort.
- The generated AnalysisPlan stays draft; a human reviews exposures/outcomes before freezing.

### Implementation evidence

- `hotspot_mining.py` adds `lab_tests` R/S/I counts.
- `HotspotService.promote(create_plan=True)` freezes the cohort and creates a plan from
  top enriched genes + binary lab outcomes; records source hotspot/matches.
- API body/response, CLI `--no-plan`, and console toast updated.
- Test: promote creates plan/spec/outcomes; `create_plan=False` skips.

### Verification

- `pixi run -e dev test`: 2695 passed (2694 + 1).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.80 draft plan editing (v1.10.80, 2026-12-13)

### Decision

- The hotspot-generated AnalysisPlan must be reviewable/editable before freezing.
- Frozen plans remain immutable.

### Implementation evidence

- Store `update_plan` recomputes `plan_hash` and writes `plan.updated`.
- API `PATCH /research/plans/{id}` with `research.write` + CSRF.
- Study page draft editor + spec summary.
- CLI `research plan update`.

### Verification

- `pixi run -e dev test`: 2698 passed (2695 + 3).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.81 report → Claim draft (v1.10.81, 2026-12-13)

### Decision

- Researchers can turn a hotspot report into a Claim draft; nothing is automatic.
- The report id + SHA256 are evidence; the normal Claim review gate remains mandatory.

### Implementation evidence

- `HotspotService.create_claim_draft`: report evidence, ClaimType/EvidenceLevel validation,
  `SUPPORTED_BY report` / `DERIVED_FROM hotspot` edges.
- API `POST /research/hotspots/{id}/claim` (`research.mine` + CSRF).
- Study/hotspot UI form and CLI `research hotspot claim`.
- Tests: unit claim evidence/edges; API researcher/analyst/user permissions.

### Verification

- `pixi run -e dev test`: 2700 passed (2698 + 2).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.82 generic session → Claim draft (v1.10.82, 2026-12-13)

### Decision

- Generic association sessions must be able to produce Claim drafts, not only P1 stat sessions.
- The Study Claim table should link evidence back to the report/session/run.

### Implementation evidence

- `claim_from_session`: `stat` or `result.rows`; evidence records session/run ids and result.
- API pydantic body + `research.write`; CLI `research claim from-session`.
- Session page Create-Claim form; Study page evidence column.
- Tests: generic session claim (unit), API permission, CLI smoke.

### Verification

- `pixi run -e dev test`: 2703 passed (2700 + 3).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.83 Claim evidence review (v1.10.83, 2026-12-13)

### Decision

- Reviewers must see the full evidence (report/session, edges, ledger) before deciding.

### Implementation evidence

- `ResearchObjectService.claim_context`: claim + edges + ledger + report/session payload.
- API `GET /research/claims/{id}/context` (`research.read`).
- Vue `/console/research/claims/:id`: evidence cards, edges/ledger, review form.
- CLI `research claim show`.

### Verification

- `pixi run -e dev test`: 2704 passed (2703 + 1).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.84 Claim evidence export (v1.10.84, 2026-12-13)

### Decision

- Reviewed Claim evidence must be exportable as an immutable snapshot for archiving/submission.
- Export never changes Claim status or auto-approves.

### Implementation evidence

- `research/claim_export.py`: Markdown renderer, SHA256, path confinement, history.
- research.sqlite migration 16: `research_claim_exports`; `claim.exported` ledger.
- API export/list/download; Claim page export/history; CLI `claim export|exports`.
- Tests: export content/SHA256/history; API/download and user 403; CLI `--out`.

### Verification

- `pixi run -e dev test`: 2705 passed (2704 + 1).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.85 Claim evidence in submission packages (v1.10.85, 2026-12-13)

### Decision

- Every Study submission package should carry the current Claim evidence snapshots.

### Implementation evidence

- `build_submission_package` re-exports each claim, copies to
  `supplementary/claim-evidence/<claim_id>.md`, writes `supplementary/claims.json`.
- Manifest entries `kind=claim_evidence`; export failures become blockers.
- Existing package supplementary test updated to include `claims.json`; new test
  verifies the claim evidence file/content.

### Verification

- `pixi run -e dev test`: 2706 passed (2705 + 1).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.86 local literature + citation lock (v1.10.86, 2026-12-13)

### Decision

- Start P5 with a local metadata registry, not external scraping.
- Claims may cite only registered references; approved-for-export Claims lock citations.

### Implementation evidence

- research.sqlite migration 17: references + claim reference links.
- `ReferenceService`: dedup/search/link/unlink/lock/ledger.
- API routes, CLI commands, Claim evidence page references card.
- Claim export references table; tests for dedup/search/link/lock.

### Verification

- `pixi run -e dev test`: 2710 passed (2706 + 4).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.87 reference formatting/export (v1.10.87, 2026-12-13)

### Decision

- Format/export local references for manuscripts and submission packages.
- Pure deterministic formatting; no network fetching.

### Implementation evidence

- `reference_format.py`: Vancouver/APA/BibTeX/RIS/Markdown, deterministic keys.
- API `/research/references/export` with claim/q filters; CLI `reference export`.
- Claim evidence export Vancouver citations; Claim page export link.
- Tests: formatting/escaping/duplicate keys; API/CLI export.

### Verification

- `pixi run -e dev test`: 2714 passed (2710 + 4).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.88 BibTeX/RIS import + reference page (v1.10.88, 2026-12-13)

### Decision

- Complete the local literature workflow with bulk import and a standalone library page.
- Local parsing only; no network.

### Implementation evidence

- `reference_import.py`: BibTeX/RIS parsers, auto-detect, limits, per-entry errors.
- Import deduplicates via `ReferenceService.add_reference`.
- API `POST /research/references/import`; CLI `reference import`.
- Vue `/console/research/references` page + research page link.
- Tests: parse BibTeX/RIS, dedup, errors, API/CLI.

### Verification

- `pixi run -e dev test`: 2718 passed (2714 + 4).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.89 optional online DOI/PMID lookup (v1.10.89, 2026-12-13)

### Decision

- Provide online metadata lookup only as an explicit opt-in (default off).
- Send only DOI/PMID identifiers; no local research data.

### Implementation evidence

- `reference_lookup.py`: Crossref/E-utilities/Europe PMC, strict ID validation,
  fixed HTTPS URLs, timeout/response caps, disabled/upstream errors.
- API `/research/references/lookup`; CLI `reference lookup`; Vue lookup form.
- Tests: disabled-by-default, DOI/PMID/fallback, invalid IDs, API 403/400, CLI.

### Verification

- `pixi run -e dev test`: 2724 passed (2718 + 6).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.90 research worklist (v1.10.90, 2026-12-13)

### Decision

- Provide a single researcher entry point for pending review/approval work.

### Implementation evidence

- API `GET /research/worklist`: claims/plans/hotspots/imports/tasks + totals.
- Per-user hotspot unread; task params not exposed.
- Vue `/console/research/worklist`; research page entry.
- Test: seeded claim/plan/hotspot/import/task; analyst 200, user 403.

### Verification

- `pixi run -e dev test`: 2725 passed (2724 + 1).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.


## §10.91 audit P0/P1 security and research correctness fixes (v1.10.91, 2026-12-16)

### Decision

- Fix the high-severity findings from the 20-module read-only code audit without changing
  the frozen governance model: tighten data boundaries, write classification, ownership
  checks and research state integrity. No new schema migration is introduced.

### Implementation evidence

- Web/auth: Bearer tokens are exempt from cookie CSRF; session cookies still require
  double-submit + origin checks.
- ADR-16: `cloud_allow_d3` is ignored (debug double switch only); chat history is not
  replayed under a D1-D3 ceiling; remote BLAST is disabled; AMR figure tool removed from
  MCP and path-confined; submission packages are limited to D0-D2 with research-confined
  artifacts and non-destructive legacy GET routes.
- Writes/ownership: five mislabeled tools corrected to `write` (MCP read/compute 21→16);
  `cgmlst_traceback` validates sample IDs; wet-lab proposals/imports strip engine keys and
  `engine.submit` overrides `home`/`submitted_by`; isolate linking enforces owner match;
  notifications are owner-filtered; citation gate ignores caller `known_citations`.
- Engine/research correctness: CANCELLED-in-SUCCESS maps to CANCELLED; DAG external state
  reads are DBOS steps; advstats data_path escaping, alpha CIs, matching outcome/counts,
  KM medians and n_used fixed; Fisher degenerate large tables return 1; sessions inherit
  Study data_class and validate cohort/plan binding; plans require same-Study cohorts;
  Claim terminal states are immutable and revalidated in the store; regression parsing
  rejects non-finite/non-binary rows; benchmark manifests require SHA-256 and reject
  traversal; verifier/NLI read all panel databases and dict MLST.
- CLI/ops: `ops restore` reads the ops parser destination and `ops events` registers
  `--json`.

### Verification

- `pixi run -e dev test`: 2756 passed (2725 + 31 new regression tests).
- `lint`, `typecheck`, `contracts`, `docs-build`: green.

## §10.92 audit P2/P3 and test-quality close-out (v1.10.92, 2026-12-16)

### Decision

- Close every remaining P2/P3 and cross-module finding from the 20-module read-only code
  audit, including test-quality gaps, without weakening the v1.10.91 security boundaries.
  Three append-only migrations are added: data 10→11 (`chat_session_tasks` + unique
  `api_tokens.token_id`), knowledge 1→2 (legacy FTS rebuild), research 17→18
  (case-insensitive normalized DOI uniqueness, merging duplicates and migrating claim links).

### Implementation evidence

- Security/ownership: bounded TTL login throttling across all auth paths; logout revokes
  server sessions; explicit research-route RBAC and typed error mapping; `/gvixb` denied to
  ordinary users at middleware and route level; selection options split admin/slim payloads;
  import approval claim/rollback; lab-result subject ownership and isolate-create ownership;
  store-level citation lock; normalized DOI migration; online lookup host allowlist,
  redirect rejection and DataPolicy enforcement plus `literature_online` capability flag;
  research path confinement/upload limit/actor provenance; Markdown backslash/control URL
  rejection; FastAPI shutdown reaps chat runtime.
- Tools/workflow: registry reduced to 26 tools (two unreachable wet-lab writes retired);
  compare-runs missing-summary fix, stale-artifact guard, strict IUPAC motifs, selection
  path restriction, BLAST/fastq_qc/review_flags hardening; Kraken species matching, shared
  preflight selection resolver, tool-timeout/temp cleanup, gmlst failure diagnostics,
  IQ-TREE resource limits, always-defined cgMLST cohort rules, per-job temp dirs, SNP
  indel filtering, failed-profile exclusion, SNP plan/empty-BAM guards and shell quoting.
- Store/tasks: deterministic ordering, atomic users/password/token operations, safe backups,
  catalog identity/owner propagation, normalized chat links, newer-schema refusal, FTS
  rebuild, index rebuild/N+1 fixes, purge fail-closed and audit-first, panel baseline genes,
  dataset kind dedupe, artifact version/UTC events; fail-closed unknown task outcomes, DAG
  single-step replay, atomic approve/cancel/resume/terminalization, transactional events and
  notifications, callback SSRF/locking, DBOS runtime checks, reanalyze/mining-gate fixes;
  plan state changes and domain events share one transaction.
- Research/DAG: power alpha CIs, numeric-audit tokenization, config/discovery/regression
  fixes, shared lab phenotype loader, transactional approval, cohort/plan/session validation,
  collision-resistant figures; hotspot prefilter/lab/unread/queryer-report fixes, SSRF/DOI,
  BibTeX escaping, cross-run match dedup, mining paging/background fixes; forest plot,
  figure links, operator determinism/version pinning, dagstore rerun/atomic writes,
  PNG/FASTA/sandbox cleanup, unified renderers and ledger data_class resolution.
- Agent/frontend/tests: shared LLM ceiling/limiter/timeout/retry/config validation/streaming
  deltas; ACP/Pi lifecycle/cancel/EOF/cursor/card/attachment/shutdown fixes; role.yaml
  policy enforcement wired into chat registry tools/plan task types, interpretation, and
  miner sandbox fs_scope/task type/network; sandbox process-group/container cleanup and
  image/access checks; console conservative auth gating, role-gated actions, chat draft
  isolation, hotspot match pagination, safe links/401 handling/sort tiebreak/shared auth,
  evidence levels, assistant page context and literature lookup guard; all 12 test-quality
  findings fixed (including shared conftest fixtures, strict BibTeX unbalanced-brace
  ValueError, and removal of two stale tracked `.step3` snapshots).

### Verification

- `pixi run -e dev pytest --collect-only -q`: 3081 tests collected.
- Full suite, lint, typecheck, import-linter contracts (6/6), docs-build and frontend build:
  green; frontend static console rebuilt.



## §10.93 二次第一性原理审计修复（v1.10.93，2026-12-16）

### 决策

- 关闭 20 模块二次第一性原理评估的 P0/P1/P2/P3 发现，不削弱任何冻结决策（ADR-16 数据红线、ADR-20 外部生信分析、ADR-21 可信确认面反而更严格）。
- 追加两个只增迁移：research 18→19（热点命中按 subject 去重并建立唯一索引）、baseline 1→2（`baseline_releases.source_task_id` 与唯一索引，按任务幂等发布）。
- 在 `store/schema.py` 将已发布 data/knowledge 迁移冻结为不可变字面量；在 `docs/concepts/frozen-evidence(.zh).md` 提交证据镜像，并用测试校验修订表唯一/升序/标题/证据覆盖。

### 实现证据

- 安全/数据边界：`bio_diagnose` 改级 D2 且限制日志路径到受控 Snakemake 日志并脱敏路径；LLM 网关发送时复核分类与端点策略、Harness 子进程隔离环境变量与工作目录；MCP 任务状态/结果归属校验、record-data 标准主体、本地计划确认弹窗展示完整计划并校验所有权且只在 stdio 注册、HTTP 拒绝非回环绑定、capabilities 返回 read_only 与本机确认可用性。
- 核心/任务/工作流：物种规范名与无血清型门、gmlst JSON `call_type`（partial/closest）、NLI 矛盾率/全名/规范化修复、cgMLST 低覆盖/closest、gspec/AMR 报告严格 schema、资源与 AMRFinderPlus 预检一致、所有工作流取消/暂停守卫、typed submit 与确定性 task_id 冲突、审批意图/幂等发布、挖掘/产物 manifest、reanalyze 冷产物展开与压缩、record 原子/幂等批次与 CAS、DAG 缓存 data_class 与 affected_strain 事件。
- 存储/Web/前端：run manifest 跨源校验、索引确定性重建/归属全量对账、baseline 门 QC 复核、迁移字面量冻结、账户撤销线性化、聊天最新窗口/游标/顺序、知识库中文 FTS、SSE 重鉴权、CSRF/所有权/RBAC/线程池与统一 API 错误包裹；前端事件游标、任务等待、登录回跳、挂载前缀、聊天状态机、分页与 UI 状态；静态控制台重建。
- 研究/文献/热点/CLI：Fisher/MH/外部验证/advstats 失败产物、研究生效范围/data_class、Claim 证据与状态 CAS、冻结计划哈希、热点增量匹配/失效/subject 唯一、报告/导出哈希校验与 Markdown 防注入、参考文献/BibTeX-RIS/DOI-PMID/在线查询 SSRF、DAG 产物数据级别/图校验/报告方向/系统发育字段、角色/沙箱镜像/路径/网络策略、计划器约束校验；CLI/TUI 备份纳入 `research/`/`artifacts/`/tool_selection、恢复清单校验、终端转义与签批。
- 跨模块集成：research migration 19 去重/兼容、record CAS 元数据、affected_strain_ids TASK_STATE 载荷、advstats 失败账本/结果落盘、baseline 门 v2 QC 复核、figure spec 数据/来源校验与 CLI/UI 导出选择。

### 验证

- 完整 pytest、lint、typecheck、import-linter 契约（6/6）、docs-build 与前端重建：全绿。
- 测试基线 3081 → 3512（新增 `test_phase0_*`、`test_phase1_*`、`test_phase2_*` 套件与更新回归夹具）。

## §10.94 ADR-04 typed tool contract migration (v1.10.94, 2026-12-17)

### Decision

- Implement the frozen ADR-04 tool contract for all 26 tools: pydantic input models,
  model-generated JSON Schema, and `ToolResult(ok, data, error, evidence)` typed handlers.
- Remove hand-written `tools/schemas.py`; preserve a wire-compatible layer for existing MCP/chat
  clients and module-level JSON helpers until external consumers migrate.

### Implementation evidence

- `tools/models.py`: strict models (`extra="forbid"`) for all 26 tools, enums/ranges/arrays/
  defaults/descriptions, plus `TOOL_DESCRIPTIONS`.
- `tools/spec.py`: `ToolSpec.call`, `input_json_schema`, `ToolResult.wire_payload`, extended
  `ToolContext` for sync MCP/chat invocations; legacy adapters marked deprecated.
- `tools/registry.py` + `tools/typed.py`: every spec exposes typed `input_model` and
  `typed_handler`, self-checks reject missing/legacy models and stale metadata; adapter extracts
  GOM/file evidence refs; tool version bumped to 0.2.0.
- `interfaces/mcp/server.py` and `agent/llm/chat.py`: MCP/chat use typed models and
  model-generated schemas (unknown fields rejected, enum/array/range constraints enforced);
  legacy wire payload preserved for client compatibility.
- Tests: registry contract/typed call/validation coverage added in `test_tool_spec.py`; MCP
  unknown-field rejection asserted; old schema assertions moved to model schemas; docs updated.

### Verification

- Full suite, lint, typecheck, import-linter contracts (6/6), docs-build: green.
- Test baseline 3512 → 3514 (+2); tool version 0.2.0 documented in reference tools.

## §10.95 admin database update actions (v1.10.95, 2026-12-17)

### Decision

- Add explicit Update actions to `/console/admin/databases` for installed/ready/downloaded
  targets, with particular coverage for gmlst MLST/cgMLST/wgMLST downloaded schemes.
- Keep the existing single-concurrency job service and additive API surface: jobs carry
  `action=install|update`; updates use the upstream tools' own refresh commands.

### Implementation evidence

- `interfaces/web/databases.py`: `InstallJob.action`, `start(..., action=...)`, commands:
  gspec `db fetch -d NAME --force`, gside `db setup --tier LAYER -f json`, gmlst
  `scheme update -s NAME --format json`; success/failure messages and active-slot conflict label
  include the action.
- `interfaces/web/api.py`: `POST /selection/databases/{name}/update`,
  `/selection/gside/{layer}/update`, `/selection/gmlst/{scheme}/update` with CSRF, admin
  permission, catalog/readiness validation (409 when not installed/downloaded) and 202 job.
- Frontend `AdminDatabasesView.vue`, `api.ts`, `types.ts`: per-row Update button with loading/
  retry labels, install/update banners, action-keyed job lookup; static console rebuilt.
- Bilingual docs: `docs/reference/api*.md`, `docs/guide/interfaces*.md`, `docs/guide/tasks*.md`.
- Tests: `test_database_install.py` covers all three update commands and job metadata;
  `test_web_interface.py` covers update endpoints and action payloads.

### Verification

- Full suite, lint, typecheck, import-linter contracts (6/6), docs-build and frontend build:
  green.
- Test baseline 3514 → 3516 (+2).
