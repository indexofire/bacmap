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

## §10.96 INK 2.0 bioluminescent observatory console redesign (v1.10.96, 2026-12-18)

### Decision

- Refresh the default web console from a generic dark instrument look to a distinctive
  award-caliber "bioluminescent observatory" design system without changing ADR-01/14/16
  boundaries, theme IDs, APIs, or data flows.
- Keep all built-in themes functional: INK is the signature default; PAPER/MIST inherit the
  refreshed semantic layout; CONCRETE retains its square brutalist system and poster hero.

### Implementation evidence

- Base tokens (`frontend/src/styles/tokens.css`): deep blue-green ink palette (`#060a09` canvas,
  `#090f0e` panel, `#0d1513` surface), chartreuse accent `#c6f36a` with dark `--on-accent`
  `#0a1206`, aqua/amber/coral/violet data hues, full categorical chart palette `--chart-1..7`,
  refreshed six-state status triples, display/editorial/mono font stacks, `--r-card: 18px`,
  `--r-lg: 24px`, `--r-ctl: 10px`, glow-focused shadows and `--focus-ring`.
- INK theme sheet (`frontend/src/styles/themes/ink.css`, imported in `frontend/src/main.ts`,
  every rule scoped to `:root[data-theme="dark"]`): atlas-grid canvas wash, glass sidebar/top bar,
  gradient brand mark, active-nav light bar, LOCAL NODE card, page-head overline, luminous KPI
  tiles and per-database data rails, card/table/badge/input polish, overlay atmosphere, login
  showcase glow and reduced-motion overrides.
- Shared base refresh (`frontend/src/styles/app.css`): brand lockup/sub-label, sidebar node,
  top-bar LOCAL beacon, page-head rhythm, buttons/cards/KPI/table/chip/input/empty/modal/drawer/
  toast geometry, and the dashboard observatory hero (`.dash-hero`, inline SVG orbit + live
  task dial/telemetry, responsive stack and mobile visual hiding), all driven by semantic tokens.
- Dashboard (`frontend/src/views/DashboardView.vue`): live orbital hero (total tasks, strains,
  GOM objects, pending approvals) and restyled species-first typing panel with per-metric data
  hues and gradient bars. Login (`frontend/src/views/LoginView.vue`): split editorial showcase
  (brand, headline, local/deterministic/human-signed principles, orbit) + focused access card,
  compact banner on narrow screens. Shell (`frontend/src/components/AppShell.vue`): brand
  sub-label, LOCAL NODE card, top-bar LOCAL beacon, version default fix. `SettingsDialog.vue`,
  `CommandPalette.vue`, `themes.ts` (INK "生物发光观测台", gradient swatch, v2.0.0) and
  `public/favicon.svg` updated.
- Theme coexistence: `gray.css` hides `.dash-hero`, keeps square brutalist controls/species
  panel/sidebar node and its own `.gray-hero`; `mist.css`/`light.css` add `--on-accent` and
  `--focus-ring` and inherit the refreshed base. Theme IDs stay `dark/light/gray/mist`.
- Docs/tests: `DESIGN.md` rewritten for INK 2.0 tokens/components; bilingual
  `docs/guide/interfaces*`, `docs/guide/themes*`, `README*`, `frontend/README.md`, `CHANGELOG.md`
  synced. `tests/unit/test_theme_contracts.py` adds INK token and dark-scope signature contracts
  and includes `ink.css` in the no-external-assets loop.

### Iconography and display pass (second user review)

- User feedback asked for more icons and display optimization rather than colour-only changes.
  A unified icon system was added across the console using inline SVG glyphs:
  `components/Icon.vue` gains book-open, flame, clipboard-list, home and arrow-up/down icons.
- Page heads: every view's title block starts with a 56px `.pagehead__icon` route-specific icon
  tile (dashboard, tasks, plans, database, flask-conical, book-open, flame, test-tube, etc.);
  CSS indents the title rail and shrinks the tile to 42px on mobile; CONCRETE gets a square
  black/white icon tile.
- Titles/navigation: contextual icons were added to 109 card/section titles where missing; sidebar
  nav groups carry icons (dashboard/dna/monitor/terminal); top-bar breadcrumb root has a home icon;
  every `.btn` action lacking an icon was filled in across views/components (form, approval,
  scan, cancel, retry, pager, dialogs, etc.).
- Data display: `StatusBadge.vue` and `PlanBadge.vue` now render state icons (clock,
  refresh-cw spinning slowly, alert-circle, check-circle, x-circle, ban, shield-check, history,
  alert-triangle), TaskDetail verdict badges reuse `verdictIcon()`, and `taskTypeIcon()` in
  `lib/format.ts` powers `.task-type-chip` icon tiles in TasksView, Dashboard recent tasks,
  TaskDetail summary and ResearchWorklist approvals. Admin database tabs/stat strips, Research
  and Worklist KPI tiles use coloured icon tiles; dashboard hero telemetry labels gain 10px icons.
- Review follow-up: the top-bar `+ 新建任务` shortcut was removed after user review — it
  promoted direct task submission outside the plan-first workflow. Task creation remains
  AI-assistant/MCP plan → `/plans` human confirmation; the pre-existing `/tasks` drawer stays
  only as the manual analyze/curate escape hatch.
- Tests/build: frontend rebuilt with `pixi run -e web web-build`; visual QA screenshots cover
  dashboard, tasks, research, worklist, admin databases, login and mobile; lint/typecheck/
  contracts/docs-build/targeted theme+governance+web tests green.

### Verification

- Frontend rebuilt (`pixi run -e web web-build`); committed static console updated.
- Full suite 3518 passed (+2); ruff lint, mypy typecheck, import-linter contracts (6/6),
  docs-build and frontend build green.
- Test baseline 3516 → 3518 (+2).

## §10.97 Web XLSX sample-sheet registration and species-code clarification (v1.10.97, 2026-12-18)

### Decision

- Add a Web Tasks-page workflow for registering new sequencing data: download an XLSX
  template (`GET /api/v1/sample-sheet/template.xlsx`), fill rows with the `samples.tsv`
  columns, and upload the workbook (`POST /api/v1/sample-sheet/import`) to create one
  `analyze` task. Keep registration inside the task workflow (ADR-07): upload validates and
  stores the sheet without writing `samples.tsv`.
- Clarify species input for CLI/Web: `SAL` is the canonical 3-letter code for Salmonella;
  current gside `Salmonella_enterica` / `Salmonella enterica` and legacy `Salmonella` all
  resolve to `SAL`, while `SEN` is not a bacmap species code. Update CLI/docs examples to
  `--species SAL` and show canonical codes in the XLSX template.

### Implementation evidence

- `interfaces/web/sample_sheets.py` (new): `build_template_xlsx()` generates the `samples`
  sheet (9 standard columns: sample/species/R1/R2/longread/assembly/isolate/platform/specimen)
  and a Chinese `填写说明` sheet covering species codes, pairing, paths, merge rules and the
  no-direct-write behavior; `parse_sample_sheet_bytes()` selects the data sheet, normalises
  English/Chinese header aliases, collects per-row errors, and calls the shared
  `normalise_sample_sheet_row()`; `denied_owned_targets()` enforces Role.USER ownership for
  existing libraries/isolates/specimens; `save_sample_sheet_upload()` stores
  `uploads/sample_sheets/<id>/{original.xlsx,rows.json,meta.json}` (0600, upload limit 5 MB,
  1000 rows); `build_sample_sheet_routes()` registers the template download and upload routes
  with `task.submit`, CSRF and upload validation.
- `workflow/samples_registry.py`: `normalise_sample_sheet_row()` (sample ID regex/128-char
  cap, species resolution to 3-letter codes via `resolve_species`, path resolution relative to
  `BACMAP_HOME` plus existence check, R1/R2 pairing, at least one modality, isolate/specimen/
  platform validation and tab/newline rejection), `_sheet_species()`, `_sheet_paths()`,
  `_merge_sheet_row()`, `register_sample_sheet_rows()` (merge new rows or reuse/merge existing
  rows via `_merge_registration` with identical-content reuse, empty-modality completion and
  changed-file collision rejection) and `register_sample_sheet_file()` (reads saved
  `rows.json` by validated 32-hex id).
- `tasks/params.py`: `AnalyzeParams.sample_sheet_id` (`^[0-9a-f]{32}$`) as the fourth mutually
  exclusive input; `species` remains directory-only. `interfaces/web/payloads.py`:
  `submit_task_payload(..., sample_sheet_id=...)` validates analyze-only/hex/exclusivity.
  `tasks/engine/dbos_engine.py`: `analyze_workflow` triggers `_step_register_inputs` for
  `sample_sheet_id`, and the step calls `register_sample_sheet_file` with the task owner.
- Frontend: `api.ts` adds `importSampleSheet(file, panelDatabases)`; `TaskDrawer.vue` adds
  template download and XLSX selection/preview/remove controls (5 MB client check, disables
  manual IDs while a sheet is selected, uploads instead of `submitTask`); `TasksView.vue` adds
  the header template download link; static console rebuilt.
- Bilingual docs synced: `docs/guide/interfaces*`, `docs/guide/tasks*`, `docs/guide/data*`,
  `docs/reference/api*`, `docs/reference/cli*`, `docs/getting-started/configuration*`,
  `docs/concepts/data-model*`, `README*`, `frontend/README.md`, `CHANGELOG.md`; frozen
  revision table v1.10.97 and evidence mirror updated.
- Tests (`tests/unit/test_sample_sheet_import.py`, 6): template download headers/sheets/
  instructions; upload → analyze task with `sample_sheet_id`/panels/owner payload and
  workflow-step registration (species normalised to `SAL`, checksum computed, idempotent
  replay, no `samples.tsv` before the task step); rejection of unpaired R1, unknown species
  `SEN`, non-XLSX extension without creating tasks/uploads; registry idempotency and
  content-collision error; `AnalyzeParams` sample_sheet_id exclusivity/validation; Role.USER
  CSRF requirement and ownership denials for another user's library/isolate/specimen with a
  clean new-sample upload succeeding and leaving `samples.tsv` untouched.

### Verification

- Full suite 3524 passed (+6); ruff lint, mypy typecheck, import-linter contracts (6/6),
  docs-build and frontend build green.
- Test baseline 3518 → 3524 (+6). No database migration or breaking API change.

## §10.98 Salmonella/Shigella species-code split and task-submission drawer redesign (v1.10.98, 2026-12-18)

### Decision

- Correct species-code taxonomy: keep genus-level codes `SAL` (Salmonella) and `SHI`
  (Shigella) for bare genus labels, and distinguish species by the rule "genus initial +
  first two species-letters": `SEN` (S. enterica), `SBO` (S. bongori), `SDY`/`SFL`/`SSO`
  (Shigella dysenteriae/flexneri/sonnei). Explicit override `SBY` resolves the rule collision
  between Shigella boydii and Salmonella bongori (the user assigned `SBO` to S. bongori).
- Redesign the Web task-submission drawer to follow the AI assistant dock: no rounded corners,
  button-group/chip form UI, and all explanatory copy moved from inline paragraphs to element
  hover (`title`) tooltips.

### Implementation evidence

- `core/species_codes.py`: removed `_GENUS_OVERRIDES`; added `_OVERRIDES` `("shigella","eiec")→SHI`
  and `("shigella","boydii")→SBY`; single-token genus now yields first-3-letter genus code (SAL/SHI)
  while species labels compute genus initial + first 2 species letters (SEN/SBO/SDY/SFL/SSO).
- `core/pathogens.yaml`: added 6 species entries (44 total): SEN (`Salmonella_enterica`, senterica_1/
  senterica_2/AMRFinder Salmonella/sen_sero/snp_group salmonella/plan full), SBO (`Salmonella_bongori`,
  AMRFinder Salmonella; no enterica typing/snp group), SHI labels `[Shigella, Shigella_EIEC]`, and
  SDY/SFL/SBY/SSO (`Shigella_*`, ecoli_1/ecoli_2/AMRFinder Escherichia/shi_sero/snp_group ecoli/plan).
  `resolve_species` resolves all new labels and codes; `snp_groups` membership derives SAL+SEN and
  SHI+ECO+four Shigella species.
- `core/analysis/species_canon.py`: special canonical map keeps Salmonella/Shigella umbrella names for
  new codes (`SEN/SBO→Salmonella`, `SDY/SFL/SBY/SSO→Shigella`) while explicit aliases point to the
  new codes; NLI/verifier/gates behavior remains compatible. `cgmlst_projection._is_ssonnei` recognizes
  code `SSO`; `workflow/config/config.yaml` and `tests/fixtures/workflow_config.yaml` add thresholds for
  SEN and the four Shigella codes.
- `interfaces/web/sample_sheets.py`: template/species instructions and examples now show SEN/SBO/SAL
  and SDY/SFL/SBY/SSO (including the SBY collision note); `workflow/samples_registry.py` unknown-species
  message updated.
- Frontend `TaskDrawer.vue`: `drawer--task` square right dock (desktop aligned below top bar, mobile
  full height; global app.css `.drawer.drawer--task` border-radius 0 across themes), compact 44px
  bar with icon/title/close; task type radio buttons (测序分析/基线构建), data-source tabs (已登记 ID /
  XLSX 登记表), XLSX template link + upload/replace/remove buttons + file chip, screening-database
  toggle chips grouped by category with reset-default button; all long hints removed from visible
  layout and placed in `title` hover tooltips on info icons, labels, inputs, buttons and chips; inline
  text reserved for errors/loading/file status. Static console rebuilt.
- Docs/tests: bilingual `docs/guide/interfaces*`, `docs/guide/tasks*`, `docs/guide/data*`,
  `docs/getting-started/configuration*`, `docs/concepts/data-model*`, `glossary*`,
  `docs/reference/configuration*`, CLI/agent/MCP examples, `README*`, `DESIGN.md`,
  `frontend/README.md`, CHANGELOG, frozen revision v1.10.98/evidence mirror. Tests:
  `test_species_codes.py` +2 species-code tests; `test_theme_contracts.py` +1 task-drawer
  square/hover contract; golden registry/code expectations and FASTA detection/XLSX tests updated
  for SEN/44 codes.

### Verification

- Full suite 3527 passed (+3); ruff lint, mypy typecheck, import-linter contracts (6/6),
  docs-build and frontend build green.
- Test baseline 3524 → 3527 (+3). No database migration or breaking API change; legacy `SAL`/`SHI`
  remain valid genus fallback.

## §10.99 Full-window-height task submission drawer (v1.10.99, 2026-12-18)

### Decision

- Clarify v1.10.98's task-drawer layout: keep the AI-assistant-style square right dock and
  button-group / hover-tooltip UI, but make the task-submission popup occupy the full window
  height (`top: 0; height: 100dvh`), covering the top bar, because task submission does not need
  the top toolbar to stay visible.

### Implementation evidence

- `frontend/src/components/TaskDrawer.vue`: removed desktop `top: var(--topbar-height)` offset
  and `calc(100dvh - var(--topbar-height))` height; `.drawer--task` is now `top: 0; height: 100dvh`
  at every viewport (mobile media override removed). Square corners/controls, compact header,
  button groups/chips and hover-only hints remain unchanged.
- `tests/unit/test_theme_contracts.py`: extended the existing task-drawer contract test to assert
  `top: 0;` and `height: 100dvh;` in the source (no new test count).
- Docs: `DESIGN.md`, `frontend/README.md`, bilingual `docs/guide/interfaces*`, CHANGELOG,
  frozen revision v1.10.99/evidence mirror.

### Verification

- Frontend rebuilt; ruff lint, mypy typecheck, import-linter contracts (6/6), docs-build and
  affected theme/contract tests green. No database migration or API change; test baseline stays
  3527.

## §10.100 Task drawer shows only installed screening databases (v1.10.100, 2026-12-18)

### Decision

- The Web task-submission drawer must list only screening (gspec panel) databases that are
  already installed/downloaded locally. Uninstalled databases are hidden rather than shown with
  warning markers, and admin defaults are filtered to installed entries so a hidden missing
  library cannot be silently submitted.

### Implementation evidence

- `frontend/src/components/TaskDrawer.vue`: added `installedPanelGroups` computed from
  `panel_options.filter(option => option.installed)`, dropping groups with no installed
  libraries; `loadPanels()` filters admin defaults `Object.values(data.panels).flat()` through
  the installed set before selecting; template iterates `installedPanelGroups`, removed
  `is-missing`/`!` markers, added distinct loading/error/empty statuses (`暂无已安装数据库`
  with hover explanation). `panelTitle` now describes installed databases only.
- `tests/unit/test_theme_contracts.py`: existing TaskDrawer contract extended to assert
  `installedPanelGroups`, installed filtering and removal of `is-missing`.
- Docs: `docs/guide/interfaces*`, `docs/guide/tasks*`, `DESIGN.md`, `frontend/README.md`,
  CHANGELOG, frozen revision v1.10.100/evidence mirror.

### Verification

- Frontend rebuilt; ruff lint, mypy typecheck, import-linter contracts (6/6), docs-build and
  theme/contract tests green. No database migration or API change; test baseline stays 3527.

## §10.101 curate pre-submit preview and inline metadata fixing (v1.10.101, 2026-12-19)

### Decision

- A `curate` candidate is a pure read over `results/` + strain metadata, so the Web console previews
  it before any task exists. `POST /api/v1/curate/preview` runs `baseline.build_candidate` plus the
  baseline release gate and returns the same view the approval page shows later
  (`GET /api/v1/tasks/{id}/baseline-candidate`): what you preview is what you sign. The preview is
  read-only (no task, no `baseline_candidates` write) and does not bypass gates — publishing still
  goes only through the `curate` task → release gate → human signature (ADR-07/19).
- Submission is blocked only on `empty_candidate`; every other gate verdict may still be submitted
  (the task layer re-evaluates the gate).
- Excluded rows failing `metadata_ok` are fixed inline in the panel through the existing
  `/wetlab/isolates/{id}/metadata` record task with `replace=false` (merge, no new write path).
- `CurateScope` gains the `representative_dataset` field that `build_candidate` already implemented.

### Implementation evidence

- `src/bacmap/interfaces/web/curate.py` (new): `candidate_view()` trims the manifest to a
  whitelisted view (counts, gate, excluded with reasons, superseded, representative runs with
  `alternatives`, strains with feature subset), optional `missing` hints via a read-only metadata
  lookup that never creates the metadata DB; `build_curate_routes()` wires both endpoints with
  `_require_csrf`, `require_permission(TASK_SUBMIT)`, the Role.USER 403 gate and `CurateParams`
  scope validation. Wired in `api.py` next to the other route families.
- `src/bacmap/store/baseline.py`: `metadata_db_path()` extracted; `pathogen_matches()` implements
  the case- and underscore/space-insensitive substring with legacy genus-only verdict acceptance,
  used by `build_candidate`'s scope filter.
- `src/bacmap/tasks/params.py`: `CurateScope.representative_dataset: dict[str, str]` with
  non-empty key/value validation.
- `src/bacmap/tasks/engine/_outcomes.py`: `_map_workflow_outcome` falls back to the singular
  `gate` when `gates` is absent (curate awaiting-approval message was `{}` before).
- `frontend/src/components/SpeciesCombobox.vue`, `CurateCandidatePanel.vue`,
  `frontend/src/lib/combobox.ts` (new); `TaskDrawer.vue` curate branch is scope → preview →
  submit with step indicator, two-way synced advanced JSON, widened preview drawer;
  `TaskDetailView.vue` shows the stored candidate in the main column right before the approval-signature card; `api.ts`/`types.ts`
  gain `previewCurate`, `taskBaselineCandidate`, `CurateCandidateView`.
- Tests: `tests/unit/test_web_curate_preview.py` (+18: preview == persisted view, scope filtering,
  string JSON scope, missing hints, no-DB hints without creating the DB, bad scope 400,
  non-curate/unknown/no-candidate 404, Role.USER 403 / analyst 200, CSRF in accounts mode,
  `CurateScope.representative_dataset` accept/reject, singular/plural gate fallback,
  `pathogen_matches` ×4); `tests/unit/test_theme_contracts.py` (+1 drawer/panel/combobox/detail
  contract).
- Headless-chromium smoke against a temporary home (copy of six real results): drawer → curate →
  preview → inline metadata save → record task → automatic re-preview moved the row out of
  `metadata_ok`; zero runtime exceptions.
- Docs: bilingual README / `docs/guide/interfaces` / `docs/guide/tasks` / `docs/reference/api`,
  `DESIGN.md` §6.10, `frontend/README.md`, CHANGELOG, frozen revision v1.10.101/evidence mirror.

### Verification

- Frontend rebuilt; ruff lint, mypy typecheck, import-linter contracts (6/6), docs-build green.
  No database migration; two new read-only endpoints; test baseline 3527 → 3546 (+19).

## §10.102 Feature-library page and `bacmap baseline` (v1.10.102, 2026-12-19)

### Decision

- The local epidemiological feature library gets a home in the console: `/console/baselines`
  (证据链 group, admin/analyst/researcher) shows released versions, pending curate candidates and a
  per-version detail, and starts a new build in place. Read-only endpoints and a CLI command group
  back it. Publishing is unchanged (curate task → release gate → human signature).
- The approval `signature` is a credential: no Web or CLI output includes it; only `created_by`.
- The feature library aggregates every user's strains, so the endpoints are gated by
  `DATA_READ_ALL` and the route by the manager roles.

### Implementation evidence

- `src/bacmap/store/baseline.py`: `release_summary()` (strips `signature`, parses scope/stats),
  `get_release_view()` (summary + manifest + stats + manifest hash), `list_releases()` extended
  additively (scope/stats/parent/source task; existing callers read `version` only).
- `src/bacmap/interfaces/views.py`: `candidate_view` moved here from `web/curate.py` as the
  interface-layer shared read-only view (Web endpoints and CLI `baseline show` use the same function).
- `src/bacmap/interfaces/web/curate.py`: `GET /baselines` (newest first, `latest`) and
  `GET /baselines/{version}` (summary + candidate view + stats), both `DATA_READ_ALL`, 404 when
  missing/never published.
- `src/bacmap/interfaces/cli/main.py`: `bacmap baseline list|ls [--json]`, `bacmap baseline show
  <version> [--json]` (read `baseline.sqlite` under `--home`; no engine start).
- Frontend: `composables/useTaskDrawer.ts` (global drawer state, `openTaskDrawer({taskType, scope,
  onCreated})`), `TaskDrawer` mounted once in `AppShell.vue` with `initial`/`initialSeq` props and
  `applyInitial()`, `TasksView.vue` switched to the composable (behaviour unchanged),
  `views/BaselinesView.vue` (KPIs, pending card, history table, `?version=N` detail reusing
  `CurateCandidatePanel` + aggregate `<details>` table, `?new=<pathogen>` deep link), route
  `/baselines` (manager roles), nav item in 证据链.
- Tests: `tests/unit/test_web_baselines.py` (+9: list newest-first without signature/path leak,
  detail shares candidate view and stats, 404, empty home, Role.USER 403 / analyst 200, CLI list
  JSON + table, show JSON + missing, show table, group help); `tests/unit/test_theme_contracts.py`
  (+1 baselines page / global drawer / router / nav contract).
- Headless-chromium smoke on a temporary home: baselines page empty state → Build new version opens
  the drawer with curate preselected → inline metadata fix → submit → notice with task link →
  release appears in history → 查看 shows the version detail (`?version=1`); tasks page still opens
  the global drawer; zero runtime exceptions.
- Docs: bilingual README / `docs/guide/interfaces` / `docs/reference/api` / `docs/reference/cli`,
  `DESIGN.md` §6.10, `frontend/README.md`, CHANGELOG, frozen revision v1.10.102/evidence mirror.

### Verification

- Frontend rebuilt; ruff lint, mypy typecheck, import-linter contracts (6/6), docs-build green.
  No database migration; two read-only endpoints, one CLI command group; baseline 3546 → 3556 (+10).

## §10.103 gside legacy CLI removal and bacmap caller sync (v1.10.103, 2026-12-22)

### Decision

- gside's canonical interface is the only public CLI: `scan` (with canonical
  `marker/ani/mash/sourmash/gtdbtk/all` modes and canonical `-d LAYER:NAME` prefixes),
  `db list|setup|add|check|index` and `db setup -d`. The compatibility aliases `species`,
  `db status`, `db setup -t/--tier`, `panel` and `mash_refseq` were removed rather than
  carried indefinitely for downstream callers.
- bacmap is a thin adapter and must call that interface directly: no legacy mode mapping,
  no legacy command fallback, and no version-conditional aliases.

### Implementation evidence

- gside: removed `species_alias`/`db_status_cmd` from `src/gside/cli.py`, the
  `-t/--tier` option, `MODE_ALIASES`/`_SETUP_MODE_TO_TIER` legacy entries,
  `_LEGACY_TIER_NAMES`/`run_db_command` from `db.py`, `_FAMILY_ALIAS` from
  `db_registry.py`, and `_MODE_ALIASES` from `ani_identifier.py`; tests now assert the
  removed commands/options/modes are rejected (`test_scan_units.py`, `test_cli_units.py`,
  `test_ani_units.py`, `test_db_layers_units.py`, `test_db_registry_units.py`,
  `test_db_units.py`). Current en/zh docs, README and AGENTS updated.
- bacmap: `workflow/samples_registry.py` now invokes `gside scan --mode <tier>` and drops
  the `ani`/`panel` alias ladder; `workflow/scripts/gside_species.py` uses canonical
  `MODES = marker/ani/mash/sourmash/gtdbtk/all` in the ladder, `_db_for_mode` and argparse
  choices (legacy names rejected), and requires `--gtdbtk-ncbi-metadata` whenever a mode
  involves `gtdbtk` or `all` (no silent GTDB fallback; checked before any gside call);
  `workflow/rules/species.smk` resolves the metadata path and fails at DAG time when the
  configured mode/escalation can invoke `gtdbtk`/`all` without the metadata file;
  `workflow/config_validation.py` and `tools/_scripts/run_analysis.py` accept canonical
  modes only; `interfaces/web/databases.py` runs `gside db setup -d <layer> -f json`.
  Config comments, `species.smk` comments, fixtures and current docs
  (`docs/concepts/architecture*`, `docs/reference/api*`, `docs/getting-started/installation*`)
  synced.
- Tests: `tests/unit/test_gside_species.py` (canonical ladder + db routing + legacy mode
  rejection + metadata requirement/guard), `test_cli_fasta_dir.py` (`gside scan` invocation),
  `test_database_install.py` (`db setup -d marker`), `test_phase1_workflow_fixes.py` (config
  rejects legacy modes), `test_workflow_fasta_entry.py` (dry-run rejects gtdbtk/all without
  metadata); net baseline 3556 → 3571 (+15).

### Verification

- `ruff check`, `mypy`, `lint-imports` contracts (6/6) and `mkdocs build` green; full pytest
  baseline 3556 → 3571; no database migration and no API/JSON contract change (gside's
  documented pin remains 0.2.6 because all callers now use its canonical CLI).
- Field check of the other layers' naming provenance: ANI uses curated NCBI/RefSeq
  `metadata.tsv` names (snapshot), mash derives labels from RefSeq sketch IDs
  (`Genus_species_GCF_...`, snapshot), sourmash uses GTDB rs226 lineages (GTDB names, not
  NCBI); no built-in NCBI↔GTDB synonym table exists in gside, so GTDB-vs-NCBI aliases
  remain explicit exceptions unless GTDB-Tk's NCBI translation supplies `ncbi_species`.

## §10.104 Snakemake species modes and optional CheckM2/GTDB-Tk validation (v1.10.104, 2026-12-22)

### Decision

- `species_mode` must support the canonical gside modes `marker`, `ani`, `mash`, `sourmash`,
  `gtdbtk` and `all` (not only `marker`), with optional escalation bounded by
  `species_mode_max`; the mode/escalation choices are per-analyze-task options that fall back
  to deployed workflow config.
- CheckM2 + GTDB-Tk assembly/taxonomy validation is explicitly requestable per analyze task
  (`taxonomy_validation`) and stays out of the default environment: it runs `gside validate`
  from the isolated `taxonomy` pixi env. Result goes to `{sample}/taxonomy/validation.json` and
  is embedded in the final summary as `steps.taxonomy_validation` (never prelim).
- Threads and memory are explicit: `species_threads` / `taxonomy_threads` are capped by the
  host-aware thread budget; `taxonomy_validate` declares the larger of `checkm2_mb` and
  `gtdbtk_mb` because the tools run sequentially. Resource plans remain start-time estimates
  from live load/free RAM; runtime retuning is not offered (Snakemake resource declarations
  are scheduling estimates, not cgroup limits, and gside validate has no runtime tuning API).

### Implementation evidence

- `src/bacmap/core/analysis/species_modes.py` (canonical mode tuple/Literal, gtdbtk ladder
  detection) and `taxonomy_env.py` (isolated env lookup via `BACMAP_TAXONOMY_BIN`/sibling/homedir
  plus `PATH`/`GSIDE_PIXI_BIN` ordering and CHECKM2/GTDB alias sync).
- `tasks/params.py` `AnalyzeParams` adds optional `species_mode`, `species_escalation`,
  `species_mode_max`, `taxonomy_validation`; `workflow/config/config.yaml` + `config_validation.py`
  add `species_threads`, `taxonomy_threads`, `taxonomy_validation`, `resources.checkm2_mb` and
  `resources.gtdbtk_mb` with validation.
- `workflow/rules/species.smk` + `scripts/gside_species.py`: canonical mode forwarding,
  `--threads`/`--timeout` plumbing, 3600 s per-tier timeout, metadata path check for
  gtdbtk/all and escalation ladder; `gside scan` incl. `ani`/`mash`/`sourmash`.
- New `workflow/rules/taxonomy.smk` + `scripts/run_taxonomy_validation.py`: `gside validate`
  thin adapter, taxonomy-env gside preference, alias sync, non-zero/partial failure removes
  output and exits non-zero; `Snakefile` includes it; `report.smk` adds validation only to final
  summary conditionally; `scripts/collect_summary.py` writes `steps.taxonomy_validation`.
- Task engine/CLI/Web/plan wiring: `dbos_engine._run_snakemake` writes the request manifest,
  passes `species_mode`/`species_mode_max` as config overrides and boolean overrides as
  `BACMAP_SPECIES_ESCALATION`/`BACMAP_TAXONOMY_VALIDATION` env vars; `preflight_databases.py`
  and engine preflight pass options; `core/pipeline/resources.py` preflight checks taxonomy
  DBs/tools and NCBI metadata; CLI `task submit` flags, `run_analysis.py` flags, Web
  `TaskSubmitBody`/`submit_task_payload`/`create_task`, plus frontend `TaskDrawer` 鉴定与验证
  selects and `api.ts` fields (static console rebuilt).
- Tests (+27): `tests/unit/test_taxonomy_workflow.py` (params/config, ladder detection, gside
  modes/threads/timeout, taxonomy env aliases/ordering, validation script success/failure
  cleanup, preflight missing DBs/tools/metadata, DAG default absence + env request inclusion,
  CLI/Web payload/engine forwarding, drawer contract), `test_scripts_and_pipeline_fixes.py`
  (`run_analysis.py` forwarding), `test_web_api.py` (POST forwarding/invalid/non-analyze),
  `test_collect_summary.py` (validation embedding); baseline 3576 → 3603.
- Docs: bilingual `docs/guide/tasks`, `docs/reference/{cli,api,configuration}`,
  `docs/guide/interfaces`, READMEs, `DESIGN.md` §6.11, `frontend/README.md`, CHANGELOG,
  frozen revision v1.10.104/evidence mirror; no database migration and no breaking API change.

### Verification

- `ruff check`, `mypy`, import-linter contracts (6/6), `mkdocs build`, frontend build and full
  pytest (3603 passed) green.


## §10.105 Full-codebase quality and AG-UI P0–P2 remediation (v1.10.105, 2026-12-23)

### Motivation

A 5-subagent read-only audit across the backend AG-UI stack, Vue 3 console, foundational
`core`/`store`/`tools`/`workflow` layers, orchestration/research/interfaces layers and
automated quality gates identified P0–P2 security, protocol, concurrency and correctness gaps.

### Key changes

- **AG-UI backend (`agent/chat/*`, `agent/llm/chat.py`, `interfaces/web/chat.py`)**:
  - Ownership check before active-run check and external subprocess teardown in
    `DELETE /api/v1/chat/sessions/{id}`; `ChatActor.internal_role` prevents Web `Role.ANALYST`
    from colliding with internal `analyst.role.yaml`.
  - ADR-16 send-time gates on `_PlanTooling`, `_TaskTooling.task_result`, registry/`gaxis`
    tool outputs, bounded CSV/TSV attachment content inspection and cross-backend external
    history replay filtering.
  - Offloaded blocking SQLite/DBOS calls via `asyncio.to_thread`; cached `ChatOrchestrator`
    on `app.state` so `_builtin_availability()` executes in production; raised ACP/Pi
    `StreamReader` limit to 16 MiB; enforced single terminal event in Pi RPC; fixed ACP tool
    lifecycle & HTTP+SSE multiline frames/readiness; added bounded queues, `stdin.drain()`,
    pool TTL/size eviction, session-delete temp-workspace cleanup and 15 s SSE keepalives.
  - Extended `agui.py` with `Step*`, `Activity*`, `MessagesSnapshot` and `sanitize_error_message`;
    added `threadId`/`runId` camelCase aliases on `RunBody`; resolved real `task_type` and RBAC
    checks in `auto_interpret.py`.
- **AG-UI frontend (`frontend/src/*`, `frontend/tests/*`)**:
  - Fixed INK 2.0 user bubble contrast (`var(--on-accent)`), `useChat` monotonic `runSeq`
    sync race, `TOOL_CALL_END` (running) vs `TOOL_CALL_RESULT` (done), `THINKING_START/END`
    auto-collapse, multi-part text separation, SSE truncation detection and reader cleanup.
  - Unified duplicate `/api/v1/events/stream` `EventSource` connections into `useTaskEvents`
    with logout cleanup; wrapped `localStorage` via `lib/storage.ts`; fixed `ChatDrawer`
    bubble-phase `Escape` and pointer listener cleanup; fixed `ChatFigureCard`/`ChatPlanCard`;
    hardened `markdown.ts`; rebuilt `static/console` and added 11 zero-dependency Node tests.
- **Core / Store / Tools / Workflow**:
  - Fixed `bio_variant(consensus)` `capture_output` crash, 8 KB stdout truncation in
    `bio_blast`/`bio_variant(query)`, FASTA `"UNK"` escalation bypass, Salmonella serotype
    polluting `steps.dec`, ADR-04 input model drift, HTML report XSS escaping, v1.10.72 panel
    schema drift and upward imports in `core/`.
  - Standardized SQLite `timeout=30`/`busy_timeout=30000`/`closing()`, read-only diff before
    `BEGIN IMMEDIATE` in `StrainGenotypeIndex`, atomic writes for `baseline.publish`,
    `runs.finalize_run`, `samples.tsv`, `results_layout` and `runner.deploy`, subprocess
    timeouts/cleanup, corrupt summary guard, `_find_orfs`/`_seq_kmer_count`, chunked SQL `IN`
    and TOML parse warnings.
- **Tasks / Research / Application / Interfaces / Agent**:
  - Added `Role.USER` path/owned-file confinement in `sample_sheets.py`, MCP research path
    confinement, MCP DAG `_owns_task`, `_default_profile()` `debug_allow_cloud_d4()` check and
    `TaskType.RECORD` routing for `/api/v1/specimens/assign`.
  - Fixed DAG checkpoint `PAUSED` terminal transition, `@DBOS.step()` determinism in
    `analyze`/`mine`, `PlanService.confirm()` concurrency/CAS guard, parallel DAG wave
    settlement, unified `classify_text_data_class` + `LlmGateway.structured()` send-time gate,
    `draft_file` path/SHA-256 checks, inline SVG `sandbox` CSP, `task_type` in `TASK_STATE`
    events, shutdown thread cleanup and bounded `TaskNotifier._last`.
- **Tests (+75 backend pytest + 11 frontend Node tests)**:
  `tests/unit/test_agui_p0_p2_fixes.py` (25),
  `tests/unit/test_core_store_tools_workflow_p0_p2.py` (32),
  `tests/unit/test_tasks_research_interfaces_p1_p2.py` (18),
  `frontend/tests/{agui,markdown}.test.ts` (11); baseline 3603 → 3678.

### Verification

- `ruff check src tests`, `mypy src/bacmap`, `lint-imports` (6/6), `vue-tsc --noEmit && vite build`,
  `node --test frontend/tests/{agui,markdown}.test.ts` (11/11), `mkdocs build` and regression
  pytest suites (3678 collected; 0 regressions) green.

## §10.106 分类命名标准化（v1.10.106，2026-12-23）

### 决策

- gside 默认 marker 数据库采用当前 NCBI 分类名；`cpin` 因包含识别网/上报标签而不在本次
  NCBI 种名统一范围内。
- 各层保持原生命名体系：marker/ANI/mash 使用 NCBI 名称（ANI 已核对为当前 NCBI 名；mash
  为 RefSeq 快照）；sourmash 与 GTDB-Tk 使用 GTDB 名称。GTDB-Tk 的可选 NCBI 翻译仅作辅助字段
  `ncbi_species`，不替换主物种判定。
- bacmap 注册新的 MPN 标签并保留旧标签作为迁移别名；marker 标签按 NCBI Datasets 分类离线核对。

### 实施证据

- gside `data/db/D1_marker/default/marker_rules.yaml`：48 条规则标签全部按 NCBI Datasets
  taxonomy 审计；更新 `Mycoplasma_pneumoniae` → `Mycoplasmoides_pneumoniae`（taxid 2104）、
  `Haemophilus_parainfluenzae` → `Parahaemophilus_parainfluenzae`（taxid 729）；
  `metadata.yaml` 推荐区/控制文档与 FASTA note 同步；`cpin` 未改动。`src/gside/cli.py`
  近似种复合集加入新标签（保留旧名）；单元测试（`test_multigene_units.py`、
  `test_species_name_units.py`、`test_sourmash_units.py`、`test_gtdbtk_units.py`）固定默认标签、
  ANI 命名与 GTDB sourmash/gtdbtk 输出。
- gside ANI 面板：`data/db/D2_ani/default/metadata.tsv` 的 78 个规范标签全部匹配当前 NCBI
  科学名（`datasets summary taxonomy taxon`）；mash sketch ID 确认来自 RefSeq 快照
  （仍保留 `Parahaemophilus_parainfluenzae` 历史 ID）。
- bacmap：`src/bacmap/core/pathogens.yaml` MPN 标签改为
  `[Mycoplasmoides_pneumoniae, Mycoplasma_pneumoniae]`；`src/bacmap/core/species_codes.py`
  `GSIDE_MARKER_LABELS` 同步。`src/bacmap/workflow/scripts/gside_species.py` 的
  `_reported_species` 改为返回 `verdict.species`；`test_gside_species.py` 断言 GTDB 物种名保持
  为主结果并保留 `ncbi_species`，`test_species_codes.py`/`test_phase0_core_correctness.py`
  固定新的 MPN 标签与旧别名。`species.smk`/配置注释与双语文档同步；gtdbtk/all 仍强制 metadata
  以保留辅助 `ncbi_species`。

### 验证

- gside 定向测试（marker 命名、sourmash/gtdbtk GTDB 命名）通过；完整 gside 测试与
  ruff/format/pyright/mkdocs 在交付前执行。
- bacmap 定向测试（`test_species_codes`、`test_phase0_core_correctness`、`test_gside_species`、
  `test_phase2_governance`）通过；测试基线 3678 → 3680（+2 回归测试）；无数据库迁移。


## §10.107 P3 governance, AG-UI capability upgrades and identity-delete RECORD closure (v1.10.107, 2026-12-24)

### Motivation

Following the v1.10.105 P0–P2 remediation and v1.10.106 nomenclature standardization, this batch delivers the planned P3 structural
governance improvements, third-phase AG-UI workbench capabilities, and ADR-07 write-path
closure for isolate and specimen deletion.

### Key changes

- **AG-UI capability upgrades**:
  - Bidirectional rich page context (`PageContext` `filters`/`selected_ids`/`summary`/`data_class`,
    standard `RunBody` `context`/`state`/`tools`, fine-grained D1 redaction + `context_redacted`
    in `STATE_SNAPSHOT`, frontend `usePageContext.ts` across Samples/Tasks/Baselines/DAG/Dashboard).
  - Allowlisted read-only/prefill UI tools (`bacmap.ui_action`: `ui_navigate`, `ui_open_entity`,
    `ui_prefill_task_drawer` via `ChatUiActionCard.vue`, preserving ADR-21).
  - Live `STEP_*`, RFC 6902 `STATE_DELTA` (zero-dependency `applyJsonPatch` with prototype-pollution
    guard), HITL `RunFinishedEvent(outcome="interrupt")` with `ChatPlanCard` confirm-and-resume,
    and owner-isolated `EventType.CHAT_MESSAGE` live refresh/unread notifications for `auto_interpret`.
  - Generative `bacmap.data_card` (`ChatDataCard.vue`: sortable/filterable CSV-safe tables,
    clickable entity chips, and read-only inline `CurateCandidatePanel` preview).
- **P3 structural governance**:
  - Annotated final 21 functions and enabled repo-wide `mypy disallow_untyped_defs = true`.
  - Expanded `import-linter` 6→8 contracts (`bacmap.agent.chat` in LLM/MCP contracts plus
    `core` below `store`/`tools` and `store` below `tools`).
  - Added centralized `store/_sqlite.py` (13 store modules) and typed `core/summary_schema.py`
    (`SummaryView`), extracted `interfaces/web/api_research.py` from `api.py`, added public
    `PlanService.resolve_plan_id()` removing CLI `_conn()` access, cleaned `auth.py`/`web/research.py`,
    deleted orphaned `SpeciesView.vue`, wired `renameSession` UI, unified `useTableSort` in
    `SamplesView`/`PlansView`, and synced `AGENTS.md` and frozen-design body notes.
- **ADR-07 identity-delete RECORD closure**:
  - Added `IsolateDelete` (`isolate_delete`) and `SpecimenDelete` (`specimen_delete`) to
    `tasks/records.py` and `dbos_engine.py`, routing `POST /api/v1/isolates/{id}/delete` and
    `POST /api/v1/specimens/{id}/delete` through `TaskType.RECORD` with `task_id` audit trail.
- **Tests (+31 backend pytest + 5 frontend Node tests)**:
  `tests/unit/test_agui_upgrades_backend.py` (13),
  `tests/unit/test_p3_structural_contracts.py` (11),
  `tests/unit/test_p3_interfaces_plans.py` (6 + `TestIdentityDeleteRecordTasks`),
  `frontend/tests/agui.test.ts` (+5, 16 frontend Node tests total); baseline 3680 → 3711.

### Verification

- `ruff check src tests`, `mypy src/bacmap` (repo-wide `disallow_untyped_defs`),
  `lint-imports` (8/8), `vue-tsc --noEmit && vite build`, `node --test` (16/16),
  `mkdocs build` and regression pytest suites (3711 collected) green.

## §10.108 全 tier 统一 NCBI 分类命名基准（v1.10.108，2026-12-24）

### 决策

- gside 所有 tier 与 bacmap 物种适配层统一以 NCBI 分类命名为基准；GTDB 源数据层
  （sourmash、gtdbtk）默认转换为 NCBI 物种名，同时在 `species_raw`/`classification`
  保留原始 GTDB 溯源。
- 当前 NCBI 重命名集中应用；marker/cpin/ANI/mash 数据标签核对并更新到当前 NCBI 名称。

### 实施证据

- gside `src/gside/analysis/taxonomy_names.py` + `src/gside/data/taxonomy/gtdb_ncbi_r226_species.tsv`
  （3,166 条）与 `gtdb_ncbi_r232_species.tsv`（4,075 条）：来自官方 GTDB R226/R232 NCBI
  多数交叉表的紧凑差异表；`gtdb_to_ncbi_species()` 在规范化前转换 GTDB 物种名，并按
  `RS226`/`R232` 选择版本。
- gside `species_name.py`：当前 NCBI 别名（`Mycoplasmoides_pneumoniae`、
  `Parahaemophilus_parainfluenzae`、`Borreliella_burgdorferi`）；`sourmash_identifier.py`
  将 `species`/`gather_partition` 转为 NCBI 并在 `species_raw` 保留原始 GTDB；
  `gtdbtk_identifier.py` 将 `species` 转为 NCBI 并保留 `species_raw`/`classification`；
  `--gtdbtk-ncbi-metadata` 为可选完整 NCBI 谱系。`cpin` 的 `Borrelia_burgdorferi` →
  `Borreliella_burgdorferi`；marker/ANI/mash 复核无其他冲突。
- bacmap `src/bacmap/workflow/scripts/gside_species.py`：`_reported_species()` 对
  gtdbtk/all 优先取 `methods.gtdbtk.result.ncbi_species`，否则取 gside `verdict.species`
  （已是 NCBI）；`species.smk`/`config.yaml` 注释与双语文档同步；gtdbtk/all 仍要求 metadata
  以提供完整 NCBI 谱系。测试更新 `test_gside_species.py` 断言。
- 审计说明：GTDB 映射表按当前 NCBI 名称重建（例如 `Raoultella_ornithinolytica`/`planticola`
  → `Klebsiella_ornithinolytica`/`planticola`）；GTDB 将志贺菌并入大肠埃希菌（无
  `s__Shigella` 物种），因此 sourmash/gtdbtk 对志贺菌基因组报告 `Escherichia_coli`，
  marker/ANI/mash 保留 NCBI `Shigella`/`Shigella_*`；gside 仲裁将该类分歧标为
  `scope=complex` / `same_genomic_species_complex`（已写入 gside modes/json-contract 文档）。

### 验证

- gside 全量测试（GSIDE_DB_DIR=仓库 data/db）1027 passed / 35 skipped，100% 覆盖率，
  ruff/format/pyright/mkdocs strict 全绿。
- bacmap 定向测试 `test_gside_species.py`、`test_species_codes.py`、
  `test_phase0_core_correctness.py`、`test_taxonomy_workflow.py`、`test_phase2_governance.py`
  通过；mypy/契约/mkdocs 通过；无数据库/API 迁移；基线保持 3711。

---

## §10.109 CheckM2 + gside 双门控 SKA2 增量 SNV 溯源预警（v1.10.109，2026-12-24）

### 背景与设计决策

1. **为什么选择 SKA2 + 组装子双门控**：`contigs.fasta` 虽在杂合/混株污染场景下会丢失次要等位基因并易受污染污染源干扰，但在通过 CheckM2 完整度/污染度质控门与 gside 物种鉴定门后，使用外部 `ska2`（split k-mer `k=31`）可为每株菌以 O(1) 成本生成极小 `.skf` 草图，并在入库时按同物种同不可变 `profile_key` 增量执行 `ska merge`/`ska distance` 与 7 级单链聚类 SNP Address 计算，在不每次重跑系统发育树的前提下提供近缘聚集预警（ADR-20）。
2. **独立轻量 `checkm2_qc` 与 `validation.json` 复用**：既有 `taxonomy_validate` 规则串行调用 CheckM2（8 GB）与 GTDB-Tk（64 GB + ~100 GB 库），不适合作为默认每株必跑门控；因此拆出独立 `checkm2_qc` 规则在 `taxonomy` 隔离环境中仅执行 `checkm2 predict`，并在 `taxonomy_validation=true` 时自动复用 `validation.json` 中的 CheckM2 结果避免重复计算。
3. **默认阈值与优雅降级**：`config.yaml` 新增 `snv.*`（默认 `checkm2_min_completeness=90.0`、`checkm2_max_contamination=10.0`、`kmer_size=31`、`min_shared_fraction=0.8`、按物种默认预警阈值）；任一门未通过记 `skipped_gate` 且绝不调用 `ska`；工具或数据库缺失时优雅降级记 `skipped_tool`（不阻断主流程，且暂不向 `pixi.toml` 添加 `ska2`）。

### 实现清单

- `src/bacmap/core/analysis/snv_gate.py`、`src/bacmap/core/summary_schema.py`：纯领域门控配置、双门判定、`ska distance` 解析、7 级 SNP Address 单链聚类与 `SummaryView` 可选 `checkm2`/`snv` 字段。
- `src/bacmap/store/snv_index.py`、`src/bacmap/interfaces/cli/db_inventory.py`：`data/snv.sqlite`（v1：`snv_profiles`/`snv_distances`/`snv_alerts`），按 `(species_code, profile_key)` 严格隔离比较。
- `src/bacmap/workflow/rules/snv.smk`、`scripts/run_checkm2_qc.py`、`scripts/run_ska2_build.py`、`Snakefile`、`rules/report.smk`、`scripts/collect_summary.py`、`config/config.yaml`、`config_validation.py`、`snv_surveillance.py`。
- `src/bacmap/tasks/events.py`、`src/bacmap/tasks/engine/dbos_engine.py`、`src/bacmap/interfaces/web/api.py`：`EventType.SNV_ALERT`、`DataClass.D2` 幂等预警事件与只读 `GET /api/v1/snv/alerts`、`GET /api/v1/snv/neighbors/{sample_id}`。

### 验证

- 新增 `tests/unit/test_snv_checkm2_ska2.py`（16 项单测，含真实 `ska 0.5.1` 7 株增量全链路端到端、低共享率误报抑制、DBOS 事件幂等及真实 Snakemake dry-run DAG 校验）；基线 3716 → 3732。
- `ruff check`、`mypy src/bacmap`、`lint-imports`（8/8 契约）、`mkdocs build` 及定向/回归测试全绿。

---

## §10.110 模式 A 跨实验室脱敏溯源交换包（v1.10.110，2026-12-24）

### 背景与设计决策

1. **双指纹脱敏交换包（`cgMLST + SKA2 .skf`）**：网络化实验室协作时，严禁外发 D3/D4 临床隐私或原始 FASTQ。单株导出为 `.bacmap-trace.zip`（`bacmap.trace_bundle/1`），仅包含 `manifest.json`、`cgmlst_profile.json`（低敏广域初筛）与通过 CheckM2+gside 双门控的 `sketch.skf`（单碱基 SNP 精查），附全成员 SHA256 与 D1/D2 白名单标签。
2. **临时只读比对（绝不污染接收方主库）**：接收实验室 B 收到交换包后在临时目录解包，并行比对本地同 `scheme` cgMLST 与同 `(species_code, profile_key)` SKA2 `.skf`，合并输出 `close_match`/`related` 结果后立刻销毁临时目录，不写入本地 `gom.sqlite` 或 `snv.sqlite`。
3. **CLI / Web / MCP 三端一致查询接口**：CLI 提供 `bacmap trace export|list|show|compare`；Web 提供 `/api/v1/trace/export/{sample_id}`、`/api/v1/trace/exports[/{id}[/download]]` 与 `/api/v1/trace/compare`；MCP 提供 5 项 D2 只读/计算工具（默认 cloud D1 隐藏、严禁写盘、封闭于 `exports/trace/`）。

### 验证

- 新增 `tests/unit/test_trace_exchange.py`（7 项测试：PII 标签剥离、Zip-Slip/SHA256 篡改防护、HierCC cgMLST 距离、真实 `ska 0.5.1` + cgMLST 双实验室端到端、CLI/Web 下载与 multipart 比对、MCP D1/D2 隔离与 5 工具实测）；基线 3732 → 3739。
- `ruff check`、`mypy src/bacmap`（262 文件）、`lint-imports`（8/8 契约）、`mkdocs build` 全绿。

---

## §10.111 可定制声明式 Snakemake `analyze` 流程与 Web 拖拽画布（v1.10.111，2026-12-24）

### 背景与设计决策

1. **契约化 `.smk` 模块 + 本地自定义 `.smk` 扩展**：把现有 Snakemake 规则抽象为 17 个带强类型输入/输出端口契约的模块节点，同时支持扫描管理员放置于 `$BACMAP_HOME/workflows/custom_rules/` 的自定义 `<name>.smk` + `<name>.module.yaml`（严格白名单与路径限域，绝不经 Web 接收代码上传）。
2. **多套命名模板库 + 全站默认 + 逐任务覆盖**：`$BACMAP_HOME/config/pipelines/` 存储自定义 YAML 模板与默认指针；内置 `full`、`fast-surveillance`、`qc-assembly-only` 只读预设；CLI `bacmap pipeline` 与 `task submit --pipeline`、Web 后台与 `TaskDrawer` 统一消费同一份 `bacmap.pipeline/1` 契约，经 `BACMAP_PIPELINE_MANIFEST` 在 Snakemake 运行期动态裁剪规则并 `include` 自定义 `.smk`。
3. **零外部依赖 Vue 3 + SVG 拖拽连线画布**：在 `/admin/pipelines`（`AdminPipelinesView.vue`）实现模块拖拽入画布、节点自由拖拽、输出→输入端口鼠标拉线建立路径、实时端口兼容性高亮、自动排版、右侧参数检查器与 YAML 双向同步。

### 验证

- 新增 `tests/unit/test_custom_pipelines.py`（7 项测试：预设/YAML 往返、DAG 环/端口/必选输入校验、本地自定义 `.smk` 扫描与路径穿越拒绝、真实 Snakemake dry-run 裁剪与自定义规则调度、CLI/Web API 与前端构建契约）；基线 3740 → 3747。
- `ruff check`、`mypy src/bacmap`（266 文件）、`lint-imports`（8/8 契约）、`mkdocs build` 及 Vue `vue-tsc && vite build` 全绿。

---

## §10.112 FOLIO 编辑出版风 Web 控制台全面改版（v1.10.112，2026-12-26）

### 背景与设计决策

1. **FOLIO 视觉体系与双内置主题收敛**：通过 `ask_question` 确定以“学术专著 / 编辑出版期刊（FOLIO）”替代旧多套叠加主题。内置主题收敛为 2 套：`light` = **FOLIO**（默认：暖档案纸 `#f6f3ec`、深墨 `#16150f`、朱砂红强调 `#b4371f`，定义于 `tokens.css` 的 `:root` 与 `themes/light.css`）及 `dark` = **FOLIO NIGHT**（暖炭黑 `#121110`、强调 `#f0704f`，全部样式限定在 `themes/night.css` 的 `:root[data-theme="dark"]`）。删除 `ink.css`/`gray.css`/`mist.css`，保留 `gray`/`mist` 为保留别名自动映射至 `light`（`BUILTIN_THEME_IDS` 保留 `dark`/`light`/`gray`/`mist`/`system`）；第三方主题删除或加载失败回退至 `light`（FOLIO）；独立 HTML 报告继续接受 `?theme=gray` 并与 `light`/`mist` 共用 FOLIO 报告色板。
2. **本地自托管 OFL-1.1 字体与零外联（ADR-16）**：引入 `@fontsource-variable/newsreader`、`@fontsource-variable/instrument-sans` 与 `@fontsource/ibm-plex-mono` 仅打包 6 个 Latin 子集 WOFF2 文件（约 361 KB，OFL-1.1 许可存 `frontend/licenses/FONTS.md`，`src/bacmap/interfaces/web/app.py` 注册 `font/woff2` MIME），中文沿用系统字体栈，保证离线零外网请求；仅新增无头定位库 `@floating-ui/dom`（用于 `Popover.vue`），其余全部组件保持自研。
3. **全站 38 视图与 34 共享组件迁移**：分批完成 `DESIGN.md`、`tokens.css`、`app.css`、`AppShell`、期刊头版式 `DashboardView`、宣言分屏 `LoginView`、全站 `.filters--toolbar` 列表与 8/4 `.article-grid`/`.article-aside` 证据详情、编辑部风格 AI 对话组件、`.canvas-paper` 点阵绘图纸 `AdminPipelinesView`/`DagView` 画布、`.settings-layout` 系统管理页、斜体拉丁双名法 `SpeciesName` 与出版级 404 版权页，并补齐移动端筛选折叠与窄屏响应式零溢出修复。

### 验证

- `tests/unit/test_theme_contracts.py` 由 8 项重写并扩展至 10 项（将原 INK/MIST 契约重写为 FOLIO/NIGHT 契约，并新增 `font/woff2` MIME 与 6 文件 Latin WOFF2 产物契约；属契约重写而非删测）；报告模板版本标记由 `13` 升至 `14`（旧缓存报告下次打开自动按 FOLIO 色板重渲染），治理版本锚点推进至 `v1.10.112`，报告色板断言由 `#08090a` 更新为 FOLIO/NIGHT `--bg` 值；全量 pytest 基线 4212 → 4214（4218 collected，4 env-skipped，0 failed）。
- `vue-tsc --noEmit && vite build`（0 错、6 个 Latin `.woff2`）、前端 Node 单测（16/16）、`ruff check src tests`、`mypy src/bacmap`、`lint-imports`（8/8 契约）与 `mkdocs build --strict` 全绿，并通过桌面（1440px）与移动端（390px）双主题无头浏览器实机截图验收（零溢出、零资源失败、全部 `.woff2` 返回 HTTP 200 `font/woff2`）。
