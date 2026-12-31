# Frozen design evidence mirror

This committed mirror tracks recent revision evidence sections (§10.75 onward); the local
`dev/research-framework-evidence.md` remains the working log referenced by AGENTS.md rule 1.
The revision table in [Frozen Design](frozen-design.md) is the summary of all revisions.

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

## §10.93 second first-principles audit remediation (v1.10.93, 2026-12-16)

### Decision

- Close the P0/P1/P2/P3 findings of the second 20-module first-principles evaluation without
  weakening any frozen decision (ADR-16 data red line, ADR-20 externalised bioinformatics, ADR-21
  trusted confirmation surfaces become stricter).
- Add two append-only migrations: research 18→19 (deduplicate hotspot matches and create the
  subject-level unique index) and baseline 1→2 (`baseline_releases.source_task_id` + unique index,
  idempotent publish by task).
- Freeze published data/knowledge migrations as immutable literals in `store/schema.py`; expose
  the frozen evidence mirror under `docs/concepts/frozen-evidence(.zh).md` and validate revision
  table uniqueness/order/title/evidence coverage in tests.

### Implementation evidence

- Security/data boundaries: `bio_diagnose` reclassified D2 and confined to controlled Snakemake
  logs with path redaction; LLM gateway send-time classification/endpoint policy re-check and
  harness env/cwd isolation; MCP task status/result ownership, standard record-data actor,
  full-content/owner-checked local plan dialog registered on stdio only, non-loopback HTTP bind
  rejection, and read-only/local-confirmation availability in `bacmap_capabilities`.
- Core/tasks/workflow: species canonicalisation and no-serotype gates, gmlst JSON `call_type`
  semantics (partial/closest), NLI contradiction-rate/full-name/normalisation fixes, cgMLST
  low-coverage/closest handling, strict gspec/AMR report schema, resource/AMRFinderPlus
  preflight parity, cancellation/pause guards on every workflow, typed submit and deterministic
  task-id conflicts, approval intents/idempotent baseline publish, mining/artifact manifests,
  reanalyze cold-artifact expansion and compaction, atomic/idempotent record batches with CAS,
  DAG cache data_class and affected-strain events.
- Store/web/frontend: cross-source run-manifest verification, deterministic index rebuild and
  full owner reconciliation, baseline gate QC recheck, frozen migration literals, linearised
  account revocation, latest-window/cursor/ordered chat messages, Chinese knowledge FTS, SSE
  re-authentication, CSRF/ownership/RBAC/threadpool and unified API error envelope; frontend
  event cursors, task waits, login redirects, mount prefixes, chat state machine, pagination and
  UI states; static console rebuilt.
- Research/literature/hotspots/CLI: Fisher/MH/external-validation/advstats failure artifacts,
  effective research scope/data_class, Claim evidence/state CAS, frozen plan hashing, hotspot
  incremental matching/staleness/unique subject matches, hash-verified reports/exports and
  Markdown injection guards, reference formatting/BibTeX-RIS/DOI-PMID/online-lookup SSRF,
  DAG artifact data classes/figure validation/report direction/phylo fields, role/sandbox
  image/path/network policies, planner constraint validation; CLI/TUI backups include
  `research/`/`artifacts/`/tool_selection, verify restore manifests, escape terminal output and
  sign approvals.
- Cross-module integration: research migration 19 dedupe/backward compatibility, record CAS
  metadata, affected-strain TASK_STATE payload, advstats failure ledger/result persistence,
  baseline gate v2 QC recheck, figure spec data/source validation and route/CLI export selection.

### Verification

- Full pytest suite, lint, typecheck, import-linter contracts (6/6), docs-build and frontend
  rebuild: green.
- Test baseline 3081 → 3512 (new `test_phase0_*`, `test_phase1_*`, `test_phase2_*` suites and
  updated regression fixtures).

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

## §10.106 Taxonomy nomenclature standardization (v1.10.106, 2026-12-23)

### Decision

- The gside default marker database uses current NCBI taxon names; `cpin` is intentionally
  exempt because it includes identification-network/reporting labels beyond NCBI species names.
- Layer-native nomenclature is preserved end to end: marker/ANI/mash use NCBI names (ANI verified
  current; mash is a RefSeq snapshot); sourmash and GTDB-Tk use GTDB names. The optional GTDB-Tk
  NCBI translation is auxiliary (`ncbi_species`) and never replaces the primary GTDB call.
- bacmap registers the renamed MPN label while accepting the old label for migration; marker
  labels are verified against NCBI Datasets taxonomy offline as part of this change.

### Implementation evidence

- gside `data/db/D1_marker/default/marker_rules.yaml`: audited all 48 rule labels against NCBI
  Datasets taxonomy; renamed `Mycoplasma_pneumoniae` → `Mycoplasmoides_pneumoniae` (taxid 2104)
  and `Haemophilus_parainfluenzae` → `Parahaemophilus_parainfluenzae` (taxid 729);
  `metadata.yaml` recommendations/control docs and FASTA notes updated; `cpin` unchanged.
  `src/gside/cli.py` close-species complex includes the new label (legacy kept); unit tests
  (`test_multigene_units.py`, `test_species_name_units.py`, `test_sourmash_units.py`,
  `test_gtdbtk_units.py`) pin default labels, ANI naming, and GTDB sourmash/gtdbtk output.
- gside ANI panel: 78 canonical labels in `data/db/D2_ani/default/metadata.tsv` all matched
  current NCBI scientific names (`datasets summary taxonomy taxon`); mash sketch IDs confirmed
  RefSeq-derived snapshot (`Parahaemophilus_parainfluenzae` historical ID still present).
- bacmap: `src/bacmap/core/pathogens.yaml` MPN labels
  `[Mycoplasmoides_pneumoniae, Mycoplasma_pneumoniae]`; `src/bacmap/core/species_codes.py`
  `GSIDE_MARKER_LABELS` updated. `src/bacmap/workflow/scripts/gside_species.py` `_reported_species`
  now returns `verdict.species`; tests in `test_gside_species.py` assert GTDB species stays primary
  with `ncbi_species` retained, `test_species_codes.py`/`test_phase0_core_correctness.py` pin the
  new MPN label and legacy alias. `species.smk`/config comments and bilingual docs updated;
  metadata remains required for gtdbtk/all because `ncbi_species` is still populated.

### Verification

- gside targeted tests (marker nomenclature, sourmash/gtdbtk GTDB naming) green; full gside suite
  and ruff/format/pyright/mkdocs checks run before handoff.
- bacmap targeted tests (`test_species_codes`, `test_phase0_core_correctness`,
  `test_gside_species`, `test_phase2_governance`) green; baseline 3678 → 3680 (+2 regression
  tests); no database migration.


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

## §10.108 NCBI taxon-naming baseline across all gside tiers (v1.10.108, 2026-12-24)

### Decision

- NCBI taxon naming is the common baseline for every gside tier and bacmap's species adapter.
  GTDB-native layers (`sourmash`, `gtdbtk`) convert species names to NCBI defaults; raw GTDB
  provenance remains in `species_raw` / `classification`.
- Current NCBI renames are applied centrally; marker/cpin/ANI/mash database labels are aligned
  to current NCBI names where a conflict was found.

### Implementation evidence

- gside `src/gside/analysis/taxonomy_names.py` + `src/gside/data/taxonomy/gtdb_ncbi_r226_species.tsv`
  (3,166 entries) and `gtdb_ncbi_r232_species.tsv` (4,075 entries): compact differences from
  official GTDB R226/R232 NCBI-majority crosswalks; `gtdb_to_ncbi_species()` converts GTDB
  species before canonicalization and selects release from `RS226`/`R232`.
- gside `species_name.py`: current NCBI aliases (`Mycoplasmoides_pneumoniae`,
  `Parahaemophilus_parainfluenzae`, `Borreliella_burgdorferi`); `sourmash_identifier.py`
  converts `species`/`gather_partition` to NCBI and preserves raw GTDB in `species_raw`;
  `gtdbtk_identifier.py` converts `species` to NCBI with raw `species_raw`/`classification`
  preserved; `--gtdbtk-ncbi-metadata` remains optional full NCBI lineage. `cpin`
  `Borrelia_burgdorferi` → `Borreliella_burgdorferi`; marker/ANI/mash re-audited.
- bacmap `src/bacmap/workflow/scripts/gside_species.py`: `_reported_species()` prefers
  `methods.gtdbtk.result.ncbi_species` for gtdbtk/all, else gside `verdict.species` (now NCBI);
  `species.smk`/`config.yaml` comments and bilingual docs updated; metadata remains required for
  gtdbtk/all full NCBI lineage. Tests: updated expectations in `test_gside_species.py`, plus
  existing `test_species_codes.py`/`test_phase0_core_correctness.py` MPN/NBCI alias closures.
- Audit notes: GTDB maps were regenerated against current NCBI names (for example
  `Raoultella_ornithinolytica`/`planticola` → `Klebsiella_ornithinolytica`/`planticola`);
  GTDB merges Shigella into Escherichia coli (no `s__Shigella` species), so sourmash/gtdbtk
  report `Escherichia_coli` for Shigella genomes while marker/ANI/mash keep NCBI
  `Shigella`/`Shigella_*`; gside arbitration marks disagreement on that pair as
  `scope=complex` / `same_genomic_species_complex` (documented in gside modes/json-contract).

### Verification

- gside: full suite (GSIDE_DB_DIR=repo data/db) 1027 passed / 35 skipped (final count updated in
  gside AGENTS), 100% coverage, ruff/format/pyright/mkdocs strict green.
- bacmap: targeted `test_gside_species.py`, `test_species_codes.py`,
  `test_phase0_core_correctness.py`, `test_taxonomy_workflow.py`, `test_phase2_governance.py`
  green; `mypy`/contracts/mkdocs/docs-build green; no database/API migration; baseline stays
  3711 (assertions updated, no test count change).

---

## §10.109 CheckM2 + gside dual-gated SKA2 incremental SNV surveillance (v1.10.109, 2026-12-24)

### Background & Design Decisions

1. **Why SKA2 with a CheckM2 + gside dual gate**: Assembly FASTAs (`contigs.fasta`) can drop minor alleles and distort pairwise distances under mixed/contaminated assemblies, so gating SKA2 (`ska build`, split k-mer `k=31`) behind both CheckM2 completeness/contamination QC and gside species identification ensures only clean, taxonomically verified assemblies enter the incremental SNV index. Using external `ska2` (ADR-20) produces compact `.skf` sketches at O(1) per sample and incrementally computes same-species/same-`profile_key` distances and 7-tier single-linkage SNP Addresses upon ingestion without rebuilding a phylogeny on every isolate.
2. **Standalone lightweight `checkm2_qc` reusing `validation.json`**: `taxonomy_validate` runs both CheckM2 (8 GB) and GTDB-Tk (64 GB + ~100 GB DB), which is too heavy for routine per-sample SNV gating. A standalone `checkm2_qc` rule runs `checkm2 predict` alone in the isolated `taxonomy` env and automatically reuses `{sample}/taxonomy/validation.json` when `taxonomy_validation=true` so CheckM2 never runs twice.
3. **Configurable defaults & graceful degradation**: `config.yaml` adds `snv.*` (`checkm2_min_completeness=90.0`, `checkm2_max_contamination=10.0`, `kmer_size=31`, `min_shared_fraction=0.8`, per-species thresholds). Failing either gate records `status="skipped_gate"` without invoking `ska`; missing `checkm2`/`CHECKM2DB` or `ska` degrades gracefully to `status="skipped_tool"` (`ska2` is intentionally not added to `pixi.toml` yet).

### Implementation Summary

- `src/bacmap/core/analysis/snv_gate.py`, `src/bacmap/core/summary_schema.py`: pure-domain gate config, dual-gate evaluation, `ska distance` TSV parser, 7-tier single-linkage SNP Address clustering, and optional `checkm2`/`snv` fields on `SummaryView`.
- `src/bacmap/store/snv_index.py`, `src/bacmap/interfaces/cli/db_inventory.py`: `data/snv.sqlite` (v1: `snv_profiles`, `snv_distances`, `snv_alerts`) with strict `(species_code, profile_key)` isolation.
- `src/bacmap/workflow/rules/snv.smk`, `scripts/run_checkm2_qc.py`, `scripts/run_ska2_build.py`, `Snakefile`, `rules/report.smk`, `scripts/collect_summary.py`, `config/config.yaml`, `config_validation.py`, `snv_surveillance.py`.
- `src/bacmap/tasks/events.py`, `src/bacmap/tasks/engine/dbos_engine.py`, `src/bacmap/interfaces/web/api.py`: idempotent `EventType.SNV_ALERT` (`DataClass.D2`) and read-only `GET /api/v1/snv/alerts`, `GET /api/v1/snv/neighbors/{sample_id}`.

### Verification

- Added `tests/unit/test_snv_checkm2_ska2.py` (16 tests including real `ska 0.5.1` 7-isolate incremental E2E, low-`shared_fraction` false-alert suppression, DBOS event idempotency, and real Snakemake dry-run DAG checks); baseline 3716 → 3732.
- `ruff check`, `mypy src/bacmap`, `lint-imports` (8/8 contracts), `mkdocs build`, and targeted/regression tests all green.

---

## §10.110 Mode A cross-lab desensitized traceability bundles (v1.10.110, 2026-12-24)

### Background & Design Decisions

1. **Dual-fingerprint desensitized bundle (`cgMLST + SKA2 .skf`)**: For networked laboratory traceback without exporting D3/D4 clinical PII or raw FASTQs, each isolate exports to `.bacmap-trace.zip` (`bacmap.trace_bundle/1`) containing `manifest.json`, `cgmlst_profile.json` (low-sensitivity broad screening), and CheckM2+gside gate-passed `sketch.skf` (SNP-level resolution), with SHA256 digests and D1/D2 whitelisted tags.
2. **Ephemeral read-only comparison**: Lab B unpacks the received bundle in a temporary directory, compares both same-scheme cgMLST profiles and same-`(species_code, profile_key)` SKA2 sketches, returns combined `close_match`/`related` hits, and deletes the temporary directory immediately without mutating `gom.sqlite` or `snv.sqlite`.
3. **Unified CLI, Web, and MCP interfaces**: CLI `bacmap trace export|list|show|compare`; Web `/api/v1/trace/export/{sample_id}`, `/api/v1/trace/exports[/{id}[/download]]`, `/api/v1/trace/compare`; MCP 5 D2 read/compute tools (`bacmap_trace_*`, hidden under default cloud D1 and strictly confined to `exports/trace/`).

### Verification

- Added `tests/unit/test_trace_exchange.py` (7 tests covering PII tag stripping, zip-slip/SHA256 tamper rejection, HierCC cgMLST distance, real `ska 0.5.1` + cgMLST two-lab E2E, CLI, Web part-download + multipart upload compare, and MCP D1/D2 enforcement across all 5 tools); baseline 3732 → 3739.
- `ruff check`, `mypy src/bacmap` (262 files), `lint-imports` (8/8 contracts), and `mkdocs build` all green.

---

## §10.111 Customizable declarative Snakemake `analyze` pipelines & Web drag-and-drop canvas (v1.10.111, 2026-12-24)

### Background & Design Decisions

1. **Contract-typed `.smk` modules + local custom `.smk` extension**: Abstracts existing Snakemake rules into 17 typed-port module specs and scans admin-placed local custom modules under `$BACMAP_HOME/workflows/custom_rules/` (`<name>.smk` + `<name>.module.yaml`, with strict filename/path confinement and no Web code uploads).
2. **Named template library + system default + per-task override**: Stores named YAML templates and active default pointer under `$BACMAP_HOME/config/pipelines/` alongside 3 read-only built-in presets (`full`, `fast-surveillance`, `qc-assembly-only`). Compiled into `.bacmap_pipeline.json` (`BACMAP_PIPELINE_MANIFEST`) so Snakemake dynamically prunes excluded rules and includes validated custom `.smk` files.
3. **Zero-dependency Vue 3 + SVG drag-and-drop canvas**: `/admin/pipelines` (`AdminPipelinesView.vue`) supports dragging `.smk` modules onto the canvas, dragging nodes, mouse output-to-input port wiring with real-time compatibility feedback, auto-layout, parameter/YAML sync, and setting the default `analyze` pipeline, paired with a pipeline selector in `TaskDrawer.vue`.

### Verification

- Added `tests/unit/test_custom_pipelines.py` (7 tests covering presets/YAML roundtrip, cycle/port/missing-input validation, custom `.smk` scanning & traversal rejection, real Snakemake dry-run pruning & custom rule scheduling, CLI/Web API, and built frontend assets); baseline 3740 → 3747.
- `ruff check`, `mypy src/bacmap` (266 files), `lint-imports` (8/8 contracts), `mkdocs build`, and `vue-tsc && vite build` all green.

---

## §10.112 FOLIO Editorial Research Journal Web console redesign (v1.10.112, 2026-12-26)

### Background & Design Decisions

1. **FOLIO visual language & two-theme convergence**: Confirmed via `ask_question` to replace the layered legacy themes with a unified academic-monograph editorial aesthetic (**FOLIO**). Built-in themes converge to two curated options: `light` = **FOLIO** (default: warm archival paper `#f6f3ec`, deep ink `#16150f`, single vermilion accent `#b4371f`, defined on `:root` in `tokens.css` with `themes/light.css`) and `dark` = **FOLIO NIGHT** (warm charcoal `#121110`, accent `#f0704f`, strictly scoped to `:root[data-theme="dark"]` in `themes/night.css`). Legacy `ink.css`/`gray.css`/`mist.css` are removed while `gray` and `mist` remain reserved aliases in `BUILTIN_THEME_IDS` (`dark`, `light`, `gray`, `mist`, `system`) mapping transparently to `light` with automatic migration of saved preferences; third-party theme removal/load failure falls back to `light` (FOLIO); standalone HTML reports continue accepting `?theme=gray` with one unified FOLIO light report palette.
2. **Self-hosted OFL-1.1 Latin/mono fonts & zero remote requests (ADR-16)**: Bundles 6 Latin-subset WOFF2 files locally via `@fontsource-variable/newsreader`, `@fontsource-variable/instrument-sans`, and `@fontsource/ibm-plex-mono` (~361 KB total; OFL-1.1 license text in `frontend/licenses/FONTS.md`; `font/woff2` registered in `src/bacmap/interfaces/web/app.py`), keeping local system stacks for CJK and zero network font fetches. Adds only `@floating-ui/dom` (used by `Popover.vue`) while keeping all UI components self-authored.
3. **Full 38-view & 34-component migration**: Migrated `DESIGN.md`, `tokens.css`, `app.css`, `AppShell`, Front Page `DashboardView`, split editorial `LoginView`, `.filters--toolbar` list pages, 8/4 `.article-grid`/`.article-aside` evidence details, editorial AG-UI chat suite, `.canvas-paper` drafting-paper `AdminPipelinesView`/`DagView` canvases, `.settings-layout` admin views, italic binomial `SpeciesName`, and monumental serif 404 colophon, including mobile collapsible filter and zero-overflow responsive fixes.

### Verification

- Rewrote and expanded `tests/unit/test_theme_contracts.py` from 8 → 10 tests (replacing INK/MIST contracts with FOLIO/NIGHT contracts plus `font/woff2` MIME and 6-file Latin WOFF2 asset checks — a rewrite, not a deletion); bumped the report template marker `13` → `14` (cached reports auto re-render with the FOLIO palette), advanced the governance revision pin to `v1.10.112`, and updated the report palette assertion from `#08090a` to the FOLIO/NIGHT `--bg` values; full pytest baseline 4212 → 4214 (4218 collected, 4 env-skipped, 0 failed).
- `vue-tsc --noEmit && vite build` (0 errors, 6 Latin `.woff2` assets), frontend Node tests (16/16), `ruff check src tests`, `mypy src/bacmap`, `lint-imports` (8/8 contracts), and `mkdocs build --strict` all green, verified by headless Chromium desktop (1440px) and mobile (390px) screenshots across both themes (0 overflows, 0 failed resources, all `.woff2` HTTP 200 `font/woff2`).
