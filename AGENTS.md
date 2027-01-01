# AGENTS.md — Working guide for AI coding agents

bacmap: a local pathogen genomics analysis system (single workstation, data never
leaves the network, MCP-only access).
This file tells any AI agent working in this repository: what the rules are, what
the commands are, and where the boundaries lie.

## Golden rules (violating any one means rework)

1. **The frozen document is the constitution**: decisions marked "frozen" in
   `docs/concepts/frozen-design.zh.md` (v1.10.112) may only be changed by adding a
   new `v1.10.x` revision entry in section 10 of that document (reason, evidence,
   migration cost), and by synchronizing the corresponding §10.x evidence
   subsection in `dev/research-framework-evidence.md` (local working log) plus
   the committed mirror `docs/concepts/frozen-evidence.md` / `.zh.md`.
2. **Dependency-direction contracts (ADR-02)**: `core/store/tools` must not import
   `agent/tasks/interfaces/workflow`; LLM libraries only in `agent.llm`, DBOS only
   in `tasks.engine`, the MCP SDK only in `interfaces.mcp`/`store.knowledge`/`agent.llm`.
   import-linter (8 contracts) + `tests/unit/test_import_boundaries.py` enforce this;
   after changing imports run `pixi run -e dev contracts`.
3. **Type safety**: no `as any` / `@ts-ignore` equivalents (`# type: ignore`,
   silent excepts, faked optionality). pydantic models sit at trust boundaries;
   use type annotations to express invariants internally.
4. **Data red lines (ADR-16)**: D3/D4 never leave the local network; cloud LLM
   endpoints default to D1, and an administrator may relax them at most to D2.
   Any new code that sends data out must pass the `DataPolicy` check.
5. **Single entry point for writes**: MCP exposes only read/compute tools +
   `bacmap_submit_task`; a new tool's `effect` and `output_data_class` must be
   annotated truthfully, and write-type tools must not be registered directly into
   MCP. MCP trims data levels per instance Profile (default `cloud`); the
   submitter identity is determined server-side (v1.5).
6. **Bioinformatics analysis is externalized (ADR-20)**: analyses that depend only
   on the genome are always external tools (gside = species identification,
   gspec = gene screening/serotyping, gmlst = MLST/cgMLST/MST); bacmap only does
   orchestration, adaptation, and "judgments that need local data". Do not write
   bioinformatics algorithms inside bacmap.
7. **The test baseline must not regress**: currently 4771 passed (4782 collected, 11 env-skipped; 4779 passed / 3 env-skipped with default-env bio tools on PATH). Deleting tests
   to "pass" is the most serious violation.
   (v1.6.0 adjusted the baseline from 1546 to 1500, and v1.6.1 further to 1489:
   the former because removing the built-in conversational assistant under ADR-21
   removed its dedicated tests with it, the latter for cleaning up dead code used
   only by that assistant;
   v0.2.0 removed the old Jinja task console and deleted its dedicated HTML
   page/form tests, adjusting the baseline from 2016 to 1995 (API coverage retained);
   the v1.10.17 shi_sero migration added 7 tests and deleted 8 ShigaTyper-specific
   tests, net baseline 2002 → 2001; v1.10.18 gside modes, gray theme and report
   validation added 5 tests, baseline 2006; v1.10.19 DSH mounting fix, report
   visualization and AI/NLI chapters added 1 test, baseline 2007; v1.10.20
   daemon/cores fix + gspec JSON migration + merge Annotation `__future__` fix
   added 14 tests, baseline 2021; v1.10.21 registration-link dedup, research-page
   embedding, figures4papers skill and run cold-artifact compression added 7
   tests, baseline 2028; v1.10.22 Salmonella MLST scheme guard and
   cancel-wake-up guard added 10 tests, baseline 2038; v1.10.22 interruption
   recovery (cross-version adoption + pause/resume) added 6 tests, baseline 2044;
   v1.10.23 streaming two-phase (prelim first / annotation deferred) added 4
   tests, baseline 2048;
   gvixb 3D visualization integration (rebased onto the v1.10.23 baseline) added
   12 tests + 1 test for cold-artifact compression/legacy-layout fallback,
   baseline 2061; v1.10.24 agent embedding (config/CSP/capabilities) added 7
   tests, baseline 2068; v1.10.24 alias self-healing added 3 tests, baseline 2071;
   report QUAST QC visualization added 2 tests, baseline 2073; `bacmap stop`/`restart`
   added 8 tests, baseline 2081; daemon hardening
   (handshake/orphan discovery/DBOS half-migration self-healing) added 13 tests,
   baseline 2094; Bakta v6 feature-count fix added 2 tests, baseline 2096; Web
   console DNS rebinding protection added 4 tests, baseline 2100; MLST JSON
   migration (parser/consumers) added 5 tests, baseline 2105; cgMLST/tgMLST JSON
   migration added 3 tests, baseline 2108; real elapsed-time intervals in run
   records added 7 tests, baseline 2115; deployment-local config overrides
   (config.local.yaml) added 3 tests, baseline 2118; VPA virulence VFDB fallback
   added 2 tests, baseline 2120; the v1.10.25 code-quality hardening batch
   (resume/cancel/Web boundaries/connection lifecycle/contract backstop/frontend
   types) added regression tests, baseline 2138; identity model P1 (specimens
   table + shadow migration + CLI) added 17 tests, baseline 2155; identity model
   P2 (Web/API sample/isolate reads) added 2 tests, baseline 2157; Dashboard
   species stratification/VFDB virulence split/sample linkage/sample
   deletion/cluster full-locus retention added 16 tests, baseline 2173; console
   login experience (Vue login page/status/JSON login/logout + auth-free paths)
   added 4 tests, baseline 2177; per-species report antigen typing + assembly QC
   visualization (seqkit/Nx/length and GC distributions) added 14 tests, baseline
   2191; standalone full-report page/table-of-contents navigation/VPAI ring chart
   + assembly QC GC-percentage fix added tests, baseline 2200; agent task
   feedback (outbox/callback/progress/Web toast) added 6 tests, baseline 2206;
   unified data-list pagination (API offset/total + Web Pager + identity
   pagination) added 5 tests, baseline 2211; historical results index backfill
   (results reindex) added 2 tests, baseline 2213; safe deletion of empty
   isolates (isolate delete: link counting/refusal/CLI/API) added 6 tests,
   baseline 2219; same-name specimen backfill (specimen backfill:
   create/idempotent/dry-run/CLI) and templates without preset rows added 5
   tests, baseline 2224; run artifact purging (purge: idempotent/latest-run
   protection/active tasks/CLI/API) added 10 tests, baseline 2234; CPE cgMLST
   cohort target guard added 4 tests, baseline 2238; gvixb ring-chart GC-track
   backfill and demo/no-cache added 2 tests, baseline 2240; the research
   orchestration layer P1-P6 (operator registry/typed DAG/content-addressed
   artifacts/linear executor/checkpoints/Chinese report operators/numeric audit
   gates/report export/natural-language planner/sandbox script
   operators/environment builds/three-tier review/IMRAD manuscripts/cached
   parallel replay recycling/DAG API/Web timeline) added 82 tests, baseline 2240
   → 2322; research submission-package route path-traversal fix added 3 tests,
   baseline 2322 → 2325; database preflight and per-task annotation shutdown
   added 6 tests, baseline 2325 → 2331; partial reanalyze (base
   resolution/snapshot/stage targets/records/orchestration) added 9 tests,
   baseline 2331 → 2340; assembly metrics in the sequencing-data list (genome
   size/contigs/GC) added 3 tests, baseline 2340 → 2343; dynamic list sorting by
   assembly metrics (sort/order + missing values last) added 1 test, baseline
   2343 → 2344; report theme following the console cookie (explicit parameter
   wins) added 1 test, baseline 2344 → 2345; full report embedded in sample
   detail (embed hides the back link) added 1 test, baseline 2345 → 2346; gvixb
   phylogenetic-tree v2 payload (SNP queue metadata whitelist/matrix/distances)
   and cgMLST tree entry removal (307/410) added 9 tests, baseline 2346 → 2355;
   gvixb contract fix (annotation GC must be numeric, restore the demo preview
   page) added 2 tests, baseline 2365 → 2367; Web console native AG-UI chat P1
   (built-in pydantic-ai backend + dual-form Vue UI + per-user session isolation)
   added 28 tests, baseline 2432 → 2460 (v1.10.57 gaxis upstream +4, further
   increments before v1.10.58 — see the frozen document's revision table); Web
   chat P2 external-agent adapters (DSH/OpenCode/Hermes/Pi unified AG-UI) added
   18 tests, baseline 2460 → 2478; pipeline step-level realtime push (StepWatcher
   artifact watching with reanalyze-since filtering + event user-domain filtering
   + progressive result cards) added 23 tests, baseline 2478 → 2501; milestone
   auto-interpretation (auto_interpret: scan/authorize/dedup + migration 9) added
   10 tests, baseline 2501 → 2511; external-agent hardening (pi model errors
   surfaced + subprocess-pool reaping) added 2 tests, baseline 2511 → 2513; local
   accounts/RBAC and results-index catalogue (users/sessions/tokens, owner
   visibility, server-side pagination/species aggregation) added 15 tests,
   baseline 2367 → 2382; wet-lab batch import (batch record/extra fields/XLSX-CSV
   parsing/column-name mapping/identity resolution/empty states) added 4 tests,
   baseline 2382 → 2386; Debug dual switches (cloud D4 config/runtime
   recheck/MCP cloud/no-endpoint policy) added 5 tests, baseline 2386 → 2391;
   four-layer wet-lab storage/import (specimen/library metadata, lab subject,
   four-table import, detail display, deletion cleanup) added 7 tests, baseline
   2391 → 2398; Web import proposals/review (import_jobs,
   upload/list/approve/reject/withdraw, per-user review isolation) added 2 tests,
   baseline 2398 → 2400; personal-mode hash-key and AI mapping suggestions
   (personal.json/owner sessions, ai_max_data_class, read-only advise) added 12
   tests, baseline 2400 → 2412; daemon home-ownership fix added 1 test, baseline
   2412 → 2413; wet-lab management loop (replace/delete/lab update, /wetlab API,
   detail-page editing) added 7 tests, baseline 2413 → 2420; multi-user write
   loop (edit/create proposals, ownership propagation, migration 7, imports
   prune) added 8 tests, baseline 2420 → 2428; optional gaxis chart upstream
   added 4 tests, baseline 2428 → 2432; CLI command groups without a subcommand
   now print that level's help (equivalent to -h, exit 0; unknown subcommands
   still exit 2) and `interfaces/cli/parsers.py` was extracted, adding 2 tests,
   baseline 2513 → 2515 (the same batch rewrote the two old assertions
   `test_missing_subcommand_rejected`/`test_start_without_target_rejected` to the
   new semantics — a rewrite, not a deletion);
   v1.10.62 bio_align/bio_samtools/bio_variant relabeled WRITE (write-type tools
   4→7, MCP-exposed 23→20) added 1 test, baseline 2567 → 2568; console UX
   walkthrough (sample-list NULL counts falling back to gene lists) added 2
   tests, baseline 2568 → 2570; the installer default directory moved to `~/.bacmap`
   and git became optional (source-archive fallback), adding 1 test, baseline
   2570 → 2571; installer UX (latest release tag, live dependency progress, opt-in
   database download, accounts for non-loopback binds, shim PATH/doctor fixes)
   added 4 tests, baseline 2571 → 2575; console static root files (theme-init.js/favicon.svg)
   served with real MIME types (fixing nosniff refusal to execute) and LLM endpoint
   `extra_headers` added 3 tests, baseline 2515 → 2518; Web console walkthrough
   (route gating P0 with auth disabled, AI-assistant sidebar rework, task
   table/detail readability, legacy-path redirects, SPA shell cache policy) added
   1 test, baseline 2518 → 2519; task progress exposed in list/get
   (progress_pct/elapsed/eta) 1 + LLM credential `api_key_file` and readable
   missing-credential errors 4 tests, baseline 2519 → 2521 → 2525; Sprint A
   (mobile filter collapse, table column control, import dropzone, records field
   whitelist `/api/v1/records/schema`) added 1 test, baseline 2525 → 2526; login
   401 redirect-amplification-loop fix (first-frame shell/login-page 401/api
   umbrella-file whitelist) added 1 test, baseline 2526 → 2527; interactive
   installer `docs/install.sh` (bilingual/three modes/tty prompts/dry-run) added 7
   contract tests + `bacmap update` (tag semantics: semantic-version
   ordering/upgrade and downgrade/ahead does not switch/dirty working
   tree/dependency detection/migration manifest) added 16 tests (+2 parametrized
   cases, actual 2560 → 2567); same-batch parallel commits (chat CSV
   attachments/long-task gaxis/arbitrary-path opt-in) added another 12 tests,
   baseline 2532 → 2551; this batch (brand icons/three walkthrough rounds/Sprint
   A–C/login-loop fix) added 8 tests in total with no deletions, actual baseline
   2526 → 2532; gside 0.2.6 / GTDB-Tk NCBI translation added 11 tests, baseline
   2575 → 2586; the console theme system (built-in `styles/themes/` registry,
   admin-installed third-party zip themes with scoped-CSS validation, report/legacy
   sync) added 11 tests, baseline 2586 → 2597; host-aware resource governor and
   installer database profiles added 10 tests, baseline 2597 → 2607; sortable columns across
   every console list (shared `useTableSort`/`SortableTh`/`sortRows` plus `sort`/`order` on seven
   list endpoints, missing values always last) added 16 tests, baseline 2607 → 2623; the MIST
   theme rewrite (colourful palette, `--chart-*` tokens, no external assets) added 2 contract
   tests, baseline 2623 → 2625; v1.10.72 species serotyping/toxin databases, configurable
   virulence/AMR/plasmid panels, the admin database page and background gspec
   install jobs added 21 tests, baseline 2625 → 2652; v1.10.73 generic research
   sessions (multi-run/cohort, multi-exposure/outcome, BH) added 5 tests, baseline
   2652 → 2657; v1.10.73 run usability filtering (task_state/usable + picker)
   added 1 test, baseline 2657 → 2658; v1.10.74 gside/gmlst database management
   (status + background install/download) added 3 tests, baseline 2658 → 2661;
   v1.10.75 researcher role (users migration 10), admin-only data deletion and
   research hotspots/queryers with incremental matching added 19 tests, baseline
   2661 → 2680; v1.10.76 hotspot mining overview (distributions/gene enrichment/
   temporal trend) and hotspot/queryer CLI added 7 tests, baseline 2680 → 2687;
   v1.10.77 hotspot reports (Markdown + SHA256 + history + API/CLI/UI) added 5
   tests, baseline 2687 → 2692; v1.10.78 per-user hotspot unread state added 2
   tests, baseline 2692 → 2694; v1.10.79 hotspot promotion to Study + Cohort
   + draft AnalysisPlan added 1 test, baseline 2694 → 2695; v1.10.80 draft
   AnalysisPlan editing (update API/CLI/Study page, frozen immutable) added 3
   tests, baseline 2695 → 2698; v1.10.81 hotspot report → Claim draft (human-
   triggered evidence chain) added 2 tests, baseline 2698 → 2700; v1.10.82
   generic session → Claim draft + evidence backlinks added 3 tests, baseline
   2700 → 2703; v1.10.83 Claim evidence review page (context API/UI/CLI) added 1
   test, baseline 2703 → 2704; v1.10.84 Claim evidence export (Markdown/SHA256/
   history/API/CLI) added 1 test, baseline 2704 → 2705; v1.10.85 submission
   packages include Claim evidence exports added 1 test, baseline 2705 → 2706;
   v1.10.86 local literature registry + Claim citation lock added 4 tests,
   baseline 2706 → 2710; v1.10.87 reference formatting + BibTeX/RIS/Markdown
   export added 4 tests, baseline 2710 → 2714; v1.10.88 BibTeX/RIS local import
   + standalone reference library page added 4 tests, baseline 2714 → 2718;
   v1.10.89 optional DOI/PMID online metadata import (off by default, identifiers
   only) added 6 tests, baseline 2718 → 2724; v1.10.90 research worklist added 1
   test, baseline 2724 → 2725; v1.10.91 audit P0/P1 security and research
   correctness fixes (CSRF bearer exemption, ADR-16 cloud D3/history/remote BLAST,
   write-effect corrections MCP read/compute 21→16, engine-param stripping,
   package D0–D2/artifact confinement, citation whitelist, notification owner
   filter, DAG replay steps, research state machine/statistics fixes) added 31
   regression tests, baseline 2725 → 2756; v1.10.92 audit P2/P3 and test-quality
   close-out batch (tool registry 28→26, tool/workflow/store/task/research/DAG/
   agent/web/frontend hardening, migrations data 11/knowledge 2/research 18,
   test-quality fixture/assertion fixes and removal of two stale tracked `.step3`
   snapshots) added 325 tests, baseline 2756 → 3081; v1.10.93 second
   first-principles audit remediation (bio_diagnose D2/path confinement, LLM
   send-time gate, harness isolation, MCP task ownership/local-confirm/HTTP
   loopback/capabilities, core species/NLI/cgMLST/gspec fixes, task/workflow
   guards/idempotency/CAS, store/web/frontend/research/hotspot/reference/DAG
   fixes, baseline migration 2/research migration 19, frozen revision table
   governance and evidence mirror) added 431 tests, baseline 3081 → 3512; v1.10.94 ADR-04 typed tool contract (26 tools pydantic input models + model-generated schemas + ToolResult typed handlers; schemas.py removed; legacy wire compatibility kept) added 2 tests, baseline 3512 → 3514; v1.10.95 admin database update actions (gspec fetch --force / gside setup / gmlst scheme update, admin API endpoints, console update buttons and polling) added 2 tests, baseline 3514 → 3516; v1.10.96 INK 2.0 bioluminescent observatory console redesign (new tokens/ink.css, observatory dashboard hero, LOCAL NODE card, split login, shared component polish; other built-in themes preserved) added 2 theme-contract tests, baseline 3516 → 3518; v1.10.97 Web Tasks-page XLSX sample-sheet registration (template download/upload, shared row normalisation/merge inside the analyze workflow first step, `sample_sheet_id`, Role.USER target-ownership/CSRF checks, species code `SAL` / gside `Salmonella_enterica` clarification) added 6 tests, baseline 3518 → 3524; v1.10.98 Salmonella/Shigella species-code split (genus SAL/SHI, species SEN/SBO/SDY/SFL/SBY/SSO with SBY collision override for Shigella boydii, registry entries/thresholds/canonical aliases/docs) and task-submission drawer redesign (square AI-assistant-style right dock, button-group/chip controls, hover-only hints) added 3 tests (2 species-code + 1 drawer contract), baseline 3524 → 3527; v1.10.99 full-window-height task drawer clarification (top: 0 / height: 100dvh, covers top bar) 0 new tests, baseline stays 3527; v1.10.100 task drawer screening databases filtered to installed-only (defaults filtered too) 0 new tests, baseline stays 3527; v1.10.101 Web curate preview-first flow (read-only `POST /api/v1/curate/preview` + `GET /api/v1/tasks/{id}/baseline-candidate` sharing one `candidate_view`, drawer scope → preview → submit with hand-rolled species combobox and shared candidate panel, inline metadata fixing via the existing wetlab record path, `CurateScope.representative_dataset`, normalised `pathogen` matching and the singular `gate` message fallback) added 19 tests (18 API/scope/matching + 1 drawer/panel/combobox contract), baseline 3527 → 3546; v1.10.102 feature-library page `/console/baselines` (release history + pending curate candidates + version detail reusing the candidate panel + in-place “build new version” via the global `useTaskDrawer`), read-only `GET /api/v1/baselines[/{version}]` and `bacmap baseline list|show` (never exposing the approval signature; `candidate_view` moved to `interfaces/views.py`) added 10 tests (9 API/CLI + 1 page/drawer contract), baseline 3546 → 3556; v1.10.103 gside legacy CLI removal and caller sync added 15 tests, baseline 3556 → 3571; pixi `taxonomy` environment (CheckM2 + GTDB-Tk isolated from default) added 3 tests, baseline 3571 → 3574; interactive installer CheckM2/GTDB-Tk choice + database download guidance added 2 tests, baseline 3574 → 3576; workflow species-identification modes (`marker/ani/mash/sourmash/gtdbtk/all`, optional escalation) + optional CheckM2/GTDB-Tk validation (`taxonomy_validate` rule in the isolated taxonomy env, per-task/CLI/Web/plan options, preflight DB/metadata/tool checks, thread/memory budgets, task-drawer 鉴定与验证 controls) added 27 tests, baseline 3576 → 3603; v1.10.105 full-codebase quality & AG-UI P0–P2 remediation (AG-UI backend ownership-first delete, Web Role.ANALYST vs internal roledef separation, ADR-16 tool-result/attachment/cross-backend egress gates, event-loop SQLite/DBOS offload, 16 MiB StreamReader/pool eviction/keepalive/AG-UI wire alignment; frontend INK 2.0 bubble contrast, useChat runSeq sync guard, TOOL_CALL_END vs RESULT, hardened SSE/markdown, unified EventSource, safe localStorage, 11 Node unit tests; bio_variant consensus crash & 8 KB stdout truncation fixes, UNK escalation, ADR-04 model parity, report XSS escaping, v1.10.72 schema alignment, SQLite busy_timeout/closing/atomic writes, core ADR-02 decoupling; XLSX/MCP path confinement, MCP DAG ownership & dual-switch, DBOS checkpoint PAUSED & step determinism, PlanService CAS, unified LLM text classification, draft/SVG CSP & thread/FD cleanup) added 75 backend tests (+11 frontend Node tests), baseline 3603 → 3678; v1.10.106 taxonomy nomenclature standardization (gside marker default NCBI labels audited/renamed, ANI/mash confirmed, bacmap MPN current+legacy labels, gside_species always reports layer-native/GTDB verdict species while retaining auxiliary ncbi_species) added 2 tests, baseline 3678 → 3680; v1.10.107 P3 structural governance, AG-UI capability upgrades & identity-delete RECORD closure (rich bidirectional page context & `usePageContext()`, allowlisted read-only/prefill UI tools `bacmap.ui_action`, live RFC 6902 `STATE_DELTA`/`STEP_*`/HITL `RunFinishedEvent(outcome="interrupt")` confirm-and-resume, `EventType.CHAT_MESSAGE` owner-isolated auto-interpret push, generative `bacmap.data_card` tables/entity chips/curate preview; repo-wide `mypy disallow_untyped_defs`, `import-linter` 6→8 contracts, centralized `store/_sqlite.py`, typed `core/summary_schema.py`, `web/api_research.py` split, `PlanService.resolve_plan_id()`, frontend P3 cleanup + 5 new Node tests; `IsolateDelete`/`SpecimenDelete` `RecordKind` closing ADR-07 on `/isolates/{id}/delete` & `/specimens/{id}/delete`) added 31 backend tests (+5 frontend Node tests, 16 total), baseline 3680 → 3711; v1.10.108 NCBI taxonomy naming baseline across all gside tiers/bacmap adapter (0 new tests, baseline stays 3711); `bacmap update` pixi/bio-tool drift detection, `--force` tag fetch, `~/.pixi/bin/pixi` fallback, multi-env `--locked` sync & `--sync-deps` added 5 tests, baseline 3711 → 3716; v1.10.109 CheckM2 + gside dual-gated SKA2 incremental SNV surveillance (`core/analysis/snv_gate.py`, `store/snv_index.py` `snv.sqlite` v1, standalone `checkm2_qc` reusing `validation.json` + `snv_ska_build` rules, `snv.*` config 90%/10% defaults with graceful `skipped_tool` degradation, `workflow/snv_surveillance.py`, 7-tier SNP Address, `EventType.SNV_ALERT` hook, read-only `/api/v1/snv/alerts` & `/api/v1/snv/neighbors/{sample_id}`) added 16 tests (incl. real ska 0.5.1 E2E), baseline 3716 → 3732; v1.10.110 Mode A cross-lab desensitized traceability bundles (`core/analysis/trace_bundle.py`, `workflow/trace_exchange.py` cgMLST + gate-passed SKA2 `.skf` `.bacmap-trace.zip` export/inspect/ephemeral compare, CLI `bacmap trace export|list|show|compare`, Web `/api/v1/trace/*` incl. part download & multipart compare, MCP `bacmap_trace_*` 5 read/compute D2 tools, plus ST/cgMLST candidate prefiltering `prefilter=auto|cgmlst|st|none`) added 8 tests (incl. two-lab real ska 0.5.1 + cgMLST E2E & prefilter), baseline 3732 → 3740; v1.10.111 customizable declarative Snakemake analyze pipelines (`core/pipeline/definitions.py` 17 built-in `.smk` modules + local `workflows/custom_rules/` scanner + DAG/port validator + 3 presets, `store/pipelines.py`, dynamic `BACMAP_PIPELINE_MANIFEST` pruning & custom `.smk` inclusion in `Snakefile`/`report.smk`/`snv.smk`/`dbos_engine.py`, CLI `bacmap pipeline` + `--pipeline`, Web `/api/v1/pipelines/*` + Vue 3 SVG drag-and-drop `AdminPipelinesView.vue` & `TaskDrawer` template selector) added 7 tests (incl. real Snakemake dry-run pruning & custom `.smk` scheduling), baseline 3740 → 3747; Waves 1–3 continuous multi-agent deep code-quality & security audit remediation (83 confirmed defects verified Red→Fix→Green across pipeline/SNV/trace-bundle guards, SQLite concurrency/crash-safety/backup `data/snv.sqlite`/atomic `IsolateService.delete` & `StrainGenotypeIndex` immediate transactions & `GenomeObjectService` RLock atomic versioning, `gmlst`/`gspec`/`SKA2`/`SNP` bio-parser edge cases, DBOS/reanalyze/recovery/DAG GC hardening, ADR-16 MCP D3/D4 research & plan path-oracle closure, LLM endpoint/StrataArbiter SSRF & egress boundaries, sandbox empty-allowlist & nested credential blocking, full-stream attachment scanning & `_TaskTooling`/`_GaxisChatTooling` ceilings, research hotspot/citation-lock/BibTeX-RIS/Gate-G3/P1 claim-export fixes, CLI JSON/error contracts, Vue 3/ECharts lifecycle & unindexed sample sorting, plus deterministic `sequential=True` AG-UI card tools and installer/test hermeticity) added 83 regression tests across `test_wave1_bugfixes.py`, `test_wave2_*.py`, and `test_wave3_*.py`, baseline 3747 → 3826 passed (3830 collected, 4 env-skipped, 0 failed); Wave 4 continuous five-subagent deep audit remediation (33 confirmed defects verified Red→Fix→Green across Python 3.12 `Thread._stop` shadowing & registry eviction in `tasks/notifier.py` and `interfaces/web/hotspot_watch.py`, daemon lifecycle/PID/auth/ready-handshake/restart hardening in `interfaces/cli/main.py`, transient SQLite lock preservation in `research/hotspots.py`, cgroup-v2/OOM/NaN host resource detection in `core/resources.py`, atomic staged `ops.py` backup/restore with full manifest verification & `EventLog.prune` UTC instant comparisons, cold-artifact/run-record confinement & percent-encoded read-only `sqlite_ro_uri()`, `trace_exchange`/`trace_bundle` GoM schema + ST normalization + zip-bomb/header hardening, `baseline`/`gates`/`views` `not_*` verdict & symlink confinement, `research` CJK numeric-audit boundaries, SVG finite/XSS guards, DAG cache integrity & parallel checkpoint checks, `PodmanRunner` digest & Dockerfile quoting, `generate_report.py` XSS & offline zero-CDN compliance, `theme_css`/`themes` parser & streaming zip caps, `gvixb` finite/FASTA/gzip hardening, and `wetlab` NaN/Inf + subject-binding + `SpecimenAssign` member-target CAS) added 32 regression tests across `test_wave4_daemon_ops_store_bugfixes.py`, `test_wave4_trace_baseline_dag_bugfixes.py`, and `test_wave4_report_theme_gvixb_wetlab_bugfixes.py`, baseline 3826 → 3858 passed (3862 collected, 4 env-skipped, 0 failed); Wave 5 continuous five-subagent deep audit remediation (65+ confirmed defects including 5 P0s verified Red→Fix→Green across Agent/LLM/RPC: `gateway.py` `_classify_outbound_prompt` ADR-16 envelope validation, `AutoInterpreter` builtin-only TOCTOU & external-harness guard, `AcpHttpBackend` `trust_env=False`/`follow_redirects=False` & byte-bounded SSE framing, `env_build.py` URL/shell-metacharacter checks, `interpret.py` C5 gating of `key_findings`, `PiRpc`/`AcpStdio` dead-subprocess infinite-spawn-loop & pool-lock/closed-loop fixes, `PiRpc` `_agent_end_events` drain loop, `EndpointLimiter` `_in_use` tracking, `external.py` D3/D4 `PageContext`/history filter; Web/Auth/MCP/Store: `LoginThrottle` unblocked-only eviction, `personal` rotation session/token revocation & custom username, `sqlite_ro_uri()` across `catalog`/`stats_summary`/`api_research`/`_outcomes`/`wetlab`, `verify_session` `consteq`, `mcp/profiles.py` fail-closed `_ai_max_ceiling`, `mcp/confirm.py` `--no-markup`/`--`, `mcp/http.py` IPv6 `[::1]` & host validation, login `create_session` ordering, `create_api_token` `expires_days` bounds, `sample_sheets.py` empty/malformed XLSX guards, `stats_summary` `knowledge_entries`, `events/stream` ASCII `Last-Event-ID`; Core/Verify/WF: `DeterministicVerifier` CARD beta-lactamase patterns & positive ASCII STs, `nli_reflector` colon serotypes/N/A/CARD/mixed-negation backfill, `gside_species._is_identified`, `workflow/progress.py` real schemas, `SummaryView` finite/GOM unwrapping, `tool_selection_validate` multi-label `scheme_matches_species`, `config_validation` finite checks, `fastq_probe`/`read_mapper`/`gspec_typing`/`run_recombination`/`annotation_parse`/`verify_reference_accessions`; Research: `figure_checks` cross-encoding expat DTD/SMIL/tail/multiline-CSS & pre-read caps, `config.validate_package_spec` no-URL guard, `phylo` unique BEAST2 IDs/`+G` state/IQ-TREE `-B 0`, `report_dag` SVG safety gate, `reporting` per-session artifact confinement & Markdown/TSV escaping, `reference_lookup`/`references`/`reference_format` fail-closed TOML/URL/year/BibTeX escaping, `power` zero-cell/inf-ratio/partial-n, `regression` constant-outcome/sparse-non-events/finite SMD, `claims` ASSOCIATION transmission gate & study-ref data_class, `generic` `multiple_testing`/index dedup, `hotspot_report` empty sha256 & truncation order, `benchmarks`/`dag`/`stats`/`discovery`; CLI/TUI/Tools: `terminal.safe_print_json`, `ordering.sort_dicts` mapped field, `StepWatcher` reanalyze overwrite, `\A...\Z` sample/specimen validators, `imports_cmd` `svc.file_path` + resolved `--home` + real-run output, TUI `/approve` prefix & bare `/`, `wetlab` empty-sheet skip & explicit `--*-sheet`, `run_analysis` empty-cohort exit, `console` prefix approval, `quickwin` substring species filter, `_outcomes` non-terminal `RUNNING`, `tasks/progress` tuple indexing, `pty_smoke` reap, `tools/cli` `mpileup` ref expand) added 70 regression tests across `test_wave5_*.py`, baseline 3858 → 3928 passed (3932 collected, 4 env-skipped, 0 failed); Wave 6 continuous five-subagent deep audit remediation (59+ confirmed defects including 5 P0s verified Red→Fix→Green across Core/App/Store/Tasks, Snakemake/Workflows, CLI/Bio Tools, Web Routes/Databases/Markdown, and Vue 3/AG-UI Frontend) added 52 regression tests across `test_wave6_*.py`, baseline 3928 → 3980 passed (3984 collected, 4 env-skipped, 0 failed); Wave 7 continuous five-subagent deep audit remediation (60 confirmed defects including 6 P0s verified Red→Fix→Green across Tasks Engine/DBOS/Recovery/Notifications/Resources, Store/SQLite, Bio/Verifiers/Reports/Frontend, Research/Stats/Phylo/DAG/References, and Agent/External Adapters/MCP/Web Auth) added 58 regression tests across `test_wave7_*.py`, baseline 3980 → 4038 passed (4042 collected, 4 env-skipped, 0 failed); Wave 8 continuous five-subagent deep audit remediation (59 confirmed defects including 3 P0s verified Red→Fix→Green across Core/Store: `resolve_pipeline(allow_file_path=False)` closing Web arbitrary YAML read/admin pipeline bypass, `cgmlst_projection`/`PathogenRegistry` multi-token species resolution without 1-token false positives, `snv_index`/`chat`/`users`/`lab_results`/`strain_metadata`/`knowledge` `BEGIN IMMEDIATE` + guarded `ROLLBACK` + ≤500 chunking + `connect_sqlite` + `cgmlst_reference` scheme confinement + `summary_schema` placeholders & `is not None`; CLI/App/Config/Daemon/Installer: dynamic `BACMAP_HOME` & `debug_mode(home)` + `PlanService` home-scoped debug/locking/FAILED-on-retry-drift/custom-pipeline+sheet+gaxis fingerprinting, daemon pidfile starttime + `/proc` identity verification, `user create --password-stdin` & `install.sh` 0600 secrets/pre-tee FD/foreground systemd unit/FD3-safe `port_busy`/JSON-escaped `install.json`, `ops._promote_staged_restore` target symlink guard, `console` typed approval signatures, `update_cmd` schema-error & restart-failure exits + `PYTHONPATH`, `imports_cmd` negative-days & traversal/symlink guard, `config` `expanduser`/`cli_language` precedence & `quickwin.run_reference_ls` `--home`; Frontend Vue 3: `TasksView` `viewLoading`, `AdminPipelinesView` `useLatestRequest`/validation race/deferred Blob revoke, `AssemblyQcPanel` detached-DOM remount, `PlanDetailView`/`GomDetailView` reactive `version`, `ChatPlanCard` `plan.confirm` gate, `AdminUsersView` token guards & role-select rollback, `SampleDetailView` non-blocking cancellable runs, `useChat`/`ChatView` `configError` + retry, search-debounce clearing across 4 list views, `useLatestRequest` across 5 list views, `ResearchStudyView` `act` lock & search preservation; Web Routes/API: XLSX ZIP-bomb & streaming row/col/sheet caps, `imports` `owner_user_id`-scoped lookup closing cross-tenant oracle, `DatabaseInstallService` timer-enforced streaming timeout, `trace_compare` threadpool offload/upload close/bounds/percent-encoding, `ChatOrchestrator.default_backend_id(actor)`, `list_gom_objects` SQL `ORDER BY`/`LIMIT`/`OFFSET` without 5000 cap, `research` `read_artifact` SHA256/confinement + `cohort_builder` dict validation + `package_detail` D2-first/409 integrity, `hotspots` whitespace title rejection, `create_task` canonical stripped sample ownership; Bio Tools/Workflows/Snakemake: `tools/cli` & `read_mapper` path/flag confinement & staged atomic outputs, `_validate_sample_id` leading-hyphen rejection, `snp.smk` `bwa_index` & 0-SNP star tree + N/gap-skipping 2-taxa tree, `fetch_reference_genomes` confinement/`urlencode`/atomic writes, `collect_summary` `panel_status` & atomic write, `run_gspec_typing` cluster-schema detection, `run_recombination`/`gside_species`/`run_gmlst_typing` `run_process_group`/timeout/staged atomic writes, `Snakefile`/`report.smk` non-empty `custom_rules_root`/duplicate-unsafe samples/target confinement, `generate_snp_matrix` finite QUAL/short-row/safe-GT, `kraken2_report` finite/safe-reads, `generate_cgmlst_summary` symmetric omit-missing distances, `tools/seq` gzip support) added 57 regression tests across `test_wave8_*.py`, baseline 4038 → 4095 passed (4099 collected, 4 env-skipped, 0 failed); Wave 9 continuous five-subagent deep audit remediation (60 confirmed defects including 4 P0s verified Red→Fix→Green across Tasks Engine/Workflow Runner: `reanalyze` unlinking hardlinked run metadata + decoupling `.bacmap_pipeline.json`/`tool_selection.yaml` + atomic `.bacmap_request.json`/`.bacmap_samples.tsv` + `_step_run_reanalyze` overrides, `run_process_group` SIGTERM child-group cleanup & `_plan_task_kill` nested process-group BFS, `delete_workflow` fail-closed & `reconcile_stuck_tasks` unbound running rows, `_cohort_targets` `wants("snp")`/cgMLST `ToolSelection` alignment, `prepare_reanalysis(resumed=True)` + `@DBOS.step` wrapping in `reanalyze_workflow`, `assembly_long.smk` `nullglob`/non-empty guards, `annotation.smk` explicit `BACMAP_ANNOTATION_ENABLED`, `snv_surveillance`/`trace_exchange` detailed SKA2 error surfacing & safe sample IDs, `runner.py` `_deploy_lock` & `samples_registry` `_samples_table_lock`, `notifications` exponential backoff & retry cap, `_progress` running-state guard/`StepWatcher` lock/`progress` 6 panel floors, `recovery` `MAX_RECOVERY_ATTEMPTS_EXCEEDED`; Store/Core/Reports/Gvixb: `gvixb` v1.10.72 `gspec/panels` + bounded `_read_text` + `_MST_META_KEYS` allowlist + streaming FASTA/assembly caps + effective replicon lengths, `resolve_config` `deep_merge`, `snv_gate` NaN `shared_fraction=0.0`, `summary_amr_panel_state` virulence/plasmid exclusion, `generate_report` `serotype` forwarding/atomic temp tokens/safe numeric & None guards, `pipelines` dict/YAML/symlink hardening + `PipelineNode(allow_inf_nan=False)`, `nli_reflector` `as_uri()?mode=ro`, `fastq_probe` gzip EOFError/zlib & CRLF; Research/DAG/Literature: `numeric_audit` heading prefix tightening, `figure_checks` CSS escape decoding, `service`/`claims` `cluster_note` & `_required_metadata_data_class`, `builtin` shared base/URL validator & clean `build` dir, `dagstore` `BEGIN IMMEDIATE` GC & failed/cancelled producer reclaim, `advstats` `nrow(co)<2`/KM `n_used`/JSON `na="null"`/finite checks, `dag_engine` canonical `spec.ref` cache key & producer data-class validation + stop-before-checkpoint, `SandboxRequest` cpu/mem forwarding & bounded `run_process_group` build, `hotspots` empty/chunked `mark_seen` + active-only `unread_counts` + atomic `promote`, `claims` ASCII word-boundary wording gate, `reference_import` RIS unclosed `TY` flush & quote-aware `_read_braced` with unclosed-quote fallback; Agent/LLM/Chat/MCP: `enforce_external_policy` `home` threading + fail-closed `D1` + `ai_max` cap, MCP `_evidence_item_class` session/package/run/report resolution, ACP `workdir` threading + `file://` URI/scheme/sensitive-file checks, MCP & Web chat plan path/sheet confinement, MCP DAG `data_class` ceiling & host-path stripping, `GaxisUpstream` `_validate_path_arguments`, `external.py` `PageContext` ceiling & tagged-session history isolation, `gateway` thread-scoped agents & `endpoints` `max_keepalive_connections=0`, `attachments` `allowed_figure_roots` allowlist, AG-UI mid-stream error closing & Pi RPC error termination, MCP task-status/database-status scrubbing & `research_plan` error mapping, BOM CSV headers & `.sqlite*` input guard; Web/Auth/Frontend/CLI: `PipelineValidateBody` YAML name preservation, strict `normalize_host`, shared `is_same_origin`, cross-type `samples`/`scope` rejection, `owner_user_id` scoping on import advise/preview/approve & 409 conflict redaction, `TaskDrawer`/`AdminPipelinesView` stale-request guards, `/api/v1/tasks` server-side `sort`/`order`, `trace`/`pipeline_cmd`/`ops` `safe_print_json`, `AdminDatabasesView` global install banners/activeKey/recomputed `gmlst.downloaded`, `useTheme` CSS identity guard, `SpecimenDetailView`/`IsolateDetailView` pending-task & unmount guards, `ResearchClaimView` stale `referenceId` reset) added 61 regression tests across `test_wave9_*.py`, baseline 4095 → 4156 passed (4160 collected, 4 env-skipped, 0 failed); Wave 10 continuous five-subagent deep audit remediation (59 confirmed defects including 3 P0s verified Red→Fix→Green across Workflow/Bio Tools: conditional `scheme_arg` in `typing_amr.smk` and `databases_arg`/`declared_species_arg` in `gspec_typing.smk` + atomic `_write_json_atomic`, `tools/cli._parse_safe_args` expanded flag & bundled short-letter blocklist, `qc.smk` parallel `kraken2_prefilter` without feeding `--unclassified-out` into `fastp`, `_run_project_script`/`run_snakemake` `start_new_session` process-group termination + 7200s alignment, `snv_surveillance` missing-SKF guard & compare-before-upsert preventing split-brain, `samples_registry` TSV cell control-char validation, `run_analysis._cohort_members` paired-reads/`wants("snp")`/cgMLST selection & `--sample` staged 1-row TSV, `services` `snp/*/snp_summary.json` scan & `load_registry()` cgMLST scheme fallback, `mst_to_newick` finite-weight/atomic write, `generate_snp_matrix` missing-GT skip, `kraken2_report`/`run_gmlst_typing`/`assembly_long.smk` fixes; Agent/MCP/Tasks: shared `PROTECTED_HOME_*`/`reject_protected_home_path` + `dbos_engine` `_step_mine_run`/`_step_research_advstats` path confinement, `_TaskTooling` `params_json`/DAG data-class gate & single-gate formatting, `enforce_external_policy`/`mcp._default_profile` ceiling alignment, `GaxisUpstream` `effective_home` & `inputs` path check, `dag_runner._build` tag validation + minimal allowlisted env + container hardening flags, `_memory_arbiter` local/lan filtering, `PiRpc` error drain & toolcall event order, `AcpHttpBackend` recursive permission-path extraction & error stream close, MCP `dag_nodes`/`artifacts` fail-closed scrubbing, `task_engine` restart/approve cancel-race CAS; App/Store: `PlanService` custom-pipeline `.module.yaml`/`.smk` & `_default.json` fingerprinting, `baseline.recheck_candidate` feature allowlist + nested D4 scan, `ownership`/`strain_index`/`wetlab_targets` `samples.tsv` specimen resolution & conflict detection, `backfill_metadata` read inside `BEGIN IMMEDIATE`, `_replace_genes_no_commit` safe gene/placeholder coercion preserving invalid-percentage rollback, `users` naive-UTC normalization/int `expires_days`/snapshot invalidation, `strain_metadata` `extra` unpacking, `theme_css` multi-arg `url()` & at-rule prelude checks, `genome_object_service` `S_ISREG` & streamed byte count, `snv_index` self-alert/state preservation; Research/DAG/Literature: `figure_checks` expat PI + foreign-namespace + external URL attrs, `render_env_dockerfile` `setup.sh` sha256 binding, `ScriptParams.image` validation, `hotspot_mining` pre-filter background snapshot & unclipped temporal distribution, exact AST phenotype tokens, `reference_import` braced/quoted quote-depth handling, `dagstore.ensure_run` state upsert, `advstats` `ngrps`/`df_iptw`/NA-coef guards, `numeric_audit` explicit gene-allele masking & finite checks, `research/service`/`hotspot_report`/`claims` session/hotspot path confinement & metadata data-class enforcement; Web/Frontend: `_safe_results_path` symlink guard, 64-bit SQLite integer clamping across API routes, `get_sample`/`SampleDetailView` `data.read_all` gating, `web/research` relative-path anchoring & 404/409 form-error mapping, `markdown` reverse placeholder restore, `chat_run` sync-error lock release, `confirm_plan` blank confirmer default, `AppShell` SSE with chat off, `DagView` `useLatestRequest`, `waitForTask` `shouldCancel` + `LabResultEditor` unmount cleanup, `LoginDialog` password-masked token input) added 56 regression tests across `test_wave10_*.py`, baseline 4156 → 4212 passed (4216 collected, 4 env-skipped, 0 failed); v1.10.112 FOLIO editorial console redesign (two built-in themes FOLIO/FOLIO NIGHT with gray/mist aliases, self-hosted OFL Latin+mono WOFF2 fonts, full view/component migration, report template marker 13 → 14 for automatic FOLIO re-rendering of cached reports) rewrote the INK/MIST theme contracts into FOLIO/NIGHT contracts plus woff2 MIME/asset checks (a rewrite, not a deletion), advanced the governance revision pin to v1.10.112, and updated the report palette assertion from `#08090a` to the FOLIO/NIGHT `--bg` values, adding 2 tests, baseline 4212 → 4214 passed (4218 collected, 4 env-skipped, 0 failed); chat LLM config validation error handling & backend selection fix (converting invalid `[llm]` `ValidationError`/`ValueError`/`KeyError`/`OSError` into path-safe HTTP 400 with actionable reason instead of bare 500 `Internal Server Error`, normalizing `data_class` case, fixing `useChat` default/fallback backend selection and inline unavailable-backend banner) added 6 tests, baseline 4214 → 4220 passed (4224 collected, 4 env-skipped, 0 failed); flexible AI-planned `analyze` step omission & typed tool overrides (`AnalyzeParams.skip_steps`/`tool_params`/`input_assumptions`, `effective_r1`/`effective_r2` clean-data fastp bypass across `shovill`/`unicycler`/`snp_calling`, Flye `--min-overlap` `[auto]` default with `min_overlap=0` reset & `corr`/`iterations`/`meta`, `definitions.py` direct `reads -> assembly` bypass & QC/assembly node params, ONT header-aware `fastq_probe` + hybrid `_ont`/`_nanopore`/`_lr` directory pairing, AI/MCP/Web API/CLI/PlanCard wiring) added 15 tests (incl. real Snakemake dry-runs), baseline 4220 → 4235 passed (4239 collected, 4 env-skipped, 0 failed); CheckM2 3-tier traffic-light genome QC gate (`core/analysis/genome_qc.py` green ≥95%/≤10%, yellow 90–95%/10–20%, red <90% or >20%, unchecked fallback; `genome_qc:` workflow config + validation; Stage 0 pre-gate in `dbos_engine.py` blocking red FASTA/assembled genomes from all downstream workflow rules, `EventType.GENOME_QC_ALERT`, GOM Migration 4 `qc_status`/`checkm2_completeness`/`checkm2_contamination`/`qc_reasons`, hard-blocking red genomes across `reanalyze`, `curate`/baseline, SNV surveillance, cross-lab `trace export`, Research cohorts/generic/hotspots, `analysis_claims` gate; Web `/api/v1/samples` `qc_status` filter/sort, SamplesView/SampleDetailView/LIVE WIRE badges & warning banners, offline HTML report QC banner/badge) added 7 tests, baseline 4235 → 4242 passed (4246 collected, 4 env-skipped; 4243 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); GOM `create_new_version(..., organism=...)` & outer-filtered `_list_latest` so versioned species updates preserve v1 immutability while querying latest `organism` cleanly added 1 test, baseline 4242 → 4243 passed (4247 collected, 4 env-skipped; 4244 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); database install UX hardening (`humanize_job_message` unwrapping `gspec.error/1` JSON errors, `POST /api/v1/selection/installs/dismiss-failed`, success toast & dismissible failed banner & checked-but-uninstalled hint on `AdminDatabasesView.vue`) added 2 tests, baseline 4243 → 4245 passed (4249 collected, 4 env-skipped; 4246 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); Wave 11 first-principles 20-subagent full-stack audit remediation (100+ confirmed P1/P2 bugs & bottlenecks reproduced 2x and verified Red→Fix→Green across Core taxonomy/CheckM2/SNV gates/tool selection/pipeline/gspec typing/verifiers/NLI/fastq_probe/interval merging, Store ownership/wetlab_targets batching/dataset fingerprints/strain_index red-QC & LIKE & single-row owner sync/snv_index/pipelines symlink confinement/GOM indexed `_list_latest`, Bio tools/CLI confinement/report serotype & panel failure alerts/streaming `seq_stats`/`fastq_qc`, Snakemake rules & config validation & workflow scripts/bit-parallel SNP distances/iterative MST/trace_exchange RO & red-QC, DBOS reanalyze manifest & taxonomy env & workflow_id bind race & `SPECIES_CONFLICT`/`SNV_ALERT` `task_id` & hot-path reconciliation/recovery batching, Application plans/themes/CSS depth/gates/reanalyze/DAG cross-task hash & fractional podman limits, Research plasmid generic/red-QC cohorts/symlink-root confinement/numeric_audit/claims/tx self-deadlock/SVG CSS bypasses/Fisher tail/multi-scale logistic/advstats/power/DagStore GC tombstoning/hotspot mining & outbreak grouping, Agent LLM/chat/sandbox/interpret/AG-UI SSE & ACP permissions & external policy & Pi RPC framing & auto_interpret/attachments, MCP multi-instance debug isolation & ADR-16 scrubbing & ASGI header copy & views/stats_summary/gvixb, Web LoginThrottle/species_db path confinement/async SQLite auth offload/samples fallback/wetlab batching/databases JSON tail/pipelines alias-bomb DoS/research error mapping/hotspot_watch, CLI/installer/ops/daemon pre-bind socket/`safe_print_json`/`sqlite_ro_uri`, and Vue 3 `useChat`/`useTaskEvents`/`events`/`sortRows`/`usePolling`/`useTheme`/components/views lifecycle & LIVE WIRE tail window) added 158 backend tests (+20 frontend Node tests, 43 total) across `tests/unit/test_wave11_*_bugfixes.py` and `frontend/tests/wave11_s{18,19,20}.test.{ts,mjs}`, baseline 4274 → 4432 passed (4436 collected, 4 env-skipped; 4433 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); Wave 12 first-principles 20-subagent full-stack audit remediation (100 confirmed P0/P1/P2 bugs & bottlenecks reproduced 2x and verified Red→Fix→Green across Core taxonomy/CheckM2/SNV gates/trace_bundle/pathogen_registry/read_mapper POSIX bundled flags/live `skani`/`kma`/`sourmash` engine backends/NLI word boundaries & newline negation/assembly_qc single-pass/config non-table guard, Store import_jobs symlink & payload ops/dataset TOCTOU & `O_NOFOLLOW`/users single-snapshot auth & throttled token touch & UTC purge/personal `os.link` atomic init/wetlab_targets & lab_results RO snapshots/results_layout red-QC alias preservation/baseline D4 scan & RO feature prefetch/strain_index O(1) WAL+SHM fingerprint & authoritative QC rebuild/runs symlink & `BEGIN IMMEDIATE` finish_run/snv_index Migration 2 neighbor & cleanup indexes, Tools P0 `cli.py` GNU `getopt_long` prefix & positional injection guard/mpileup FD & hang & bgzip VCF fix/nested-session Snakemake pgrp kill/streaming atomic gzip `seq_convert`/report non-finite & services corrupt-JSON hardening, Snakemake `samples_registry` multi-user RBAC & shared lock/clonal `iqtree` fallback/preflight reanalyze & whitespace guards/legacy hybrid merge, Workflow `trace_exchange` `json_valid` & disk red-QC & symlink/7-adapter `run_process_group`/streaming `generate_snp_matrix` & `generate_cgmlst_summary`/preflight & taxonomy & gmlst & recombination & reference-fetch hardening, Tasks DBOS launch-failure singleton cleanup/cancel-pause-submit CAS/CWD-seeded pgrp kill/mine workspace hygiene/specimen-isolate `HotspotWatcher` resolution/notifications drain & backoff & non-blocking HTTP & memoized ownership/progress & notifier thread lifecycle/dag_engine cancel & LRU/dag_runner limits & env & Dockerfile confinement/params & records validation, Research isolate-only `generic` cohorts/D4 Plan→Claim & `_home_path` confinement/atomic non-destructive `render_figure` & `packages` tx + 714→≤40 SQLite opens/SVG CSS comment-string bypass/advstats `O_NOFOLLOW` & cap/hotspots chunk temporal order & tx/references single-tx batch import/phylo XML & NumPy & `beast -validate` pgrp, Agent P0 `reject_protected_home_path` ancestor check & sandbox cgroup retry/builtin chat multi-home & D1 numeric PII & path scrubbing/StrataArbiter cross-caller lease/LlmGateway client & loop cleanup/harnesses `O_NOFOLLOW` & doctor/Starlette `_FinalizingStreamingResponse`/ACP & Pi pgrp kill & permission paths & URL query redaction/non-blocking `shutdown_chat_runtime` & `AutoInterpreter` claim-before-dedup, MCP `gvixb` & `skill://` symlink confinement/async `bacmap_task_notifications` & `gaxis` & `amr_figure` ADR-16 private-only/confirm `allow_scripts`/RO WAL `views` & `stats_summary`/UDS host validation, Web `sample_sheets` TSV-only RBAC & 409/curate `DATA_READ_ALL` & batched RO preview/per-path report locks & home-scoped `RESULTS_DIR`/indexed cursor pagination/linear CommonMark `markdown`/phylo download & `imports` SHA256 confinement/`hotspot_watch` specimen & RO/pipelines JSON-only param validation, CLI `_daemonize` FD closure & pre-stop restart validation/5 symlink escapes & RO `results_reindex`/`install.sh` bash 3.2 & atomic secrets/TUI exclusive workers & PTY reap/wetlab & strict RFC `safe_print_json`, and Vue 3 `useTaskEvents`/`useChat`/`safeNextPath`/`useBreadcrumbs`/`markdown`/5 components & 10 views unmount/stale/RBAC guards; rewrote `test_curate_preview_closes_metadata_service_connection` in-place to verify strictly read-only `connect_sqlite` closure and scoped `test_w11_s15_5` SQLite spy to `str(home)`) added 154 backend tests (+15 frontend Node tests, 58 total) across `tests/unit/test_wave12_*_bugfixes.py` and `frontend/tests/wave12_s{18,19,20}.test.{ts,mjs}`, baseline 4432 → 4583 passed (4590 collected, 7 env-skipped; 4587 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); Wave 13 first-principles 20-subagent full-stack audit remediation (100 confirmed P0/P1/P2 bugs & bottlenecks reproduced 2x including 5 P0 security defects verified Red→Fix→Green across Core `species_code` collision & GTDB `unwrap_gtdb_taxon`/`DEC` hard-conflict & 2-letter splits/`genome_qc` cached unchecked-yellow vs red/`pathogen_registry` `snp_groups.ref` traversal & inode cache/`tool_selection` deterministic ordering/`preflight_resources` reanalyze leaf-stages & `_gmlst_scheme_path` traversal & `apply_skip_steps` `snv_ska` preservation/`DeterministicVerifier` & `ecoh_serotype_summary` & `load_screen_hits` traversal/`fastq_probe` 4-line ONT validation/`annotation_parse` finite+comment/`quast_metrics`+`SummaryView`, Store `SpecimenService`/`IsolateService` cross-user RBAC & TSV-linked isolation/`DatasetRegistry` `BEGIN IMMEDIATE` stale re-hash/`StrainMetadataService` JSON-type `extra` & `patient_age`/`migrations._backup` 0600 mode/`pipelines.py` symlink+depth+UTF-8/`GenomeObjectService.search()` 108.7x index optimization & immutability/`catalog.py` torn snapshots & BOM/`strain_index` genotype rebuild & owner sync/`sample_summary` traversal & symlink, Tools `cli.py` URI+`bcftools @FILE`+FIFO confinement/`bio_seq_stats` `histogram_bins` DoS bound/D0 host-path & `list_reference_genomes` & `gmlst --` injection/`bio_cgmlst` O157:H7 verdict & *S. sonnei* caveat & `_gom_summaries_for_runs`/`_run_cmd` pgrp & `samtools_op` full output & BLAST stale DB, Snakemake `assembly_unicycler`/`flye` stale outdir & read-only FASTA/`WorkflowRunner`+`species.smk` GTDB-Tk memory/`Snakefile` manifest+deep-merge+`annotation=False`/`samples_registry` BOM & TOCTOU/`assembly_stats`+`progress.py`, Workflow `snv_surveillance`+`trace_exchange` CheckM2 red-QC & `species_id.json` hard-conflict & SHA256 fallback & backward-compatible monkeypatch shim/`run_gspec_typing`+`run_dec_typing` unlink & `run_recombination` symlink/`gside_species._is_identified` error statuses/`kraken2_report`/`mst_to_newick`/`run_checkm2_qc`/`snp_pipeline` `PATH` hygiene/`merge_annotation`/`vendor_cgmlst_schemes`, Tasks P0 `mine` sandbox symlink host-overwrite & LLM secret exfil, P0 `_step_gaxis_action` ADR-16 public URL & protected-home exfil, `recovery.py` cancelled/unbound/finalizing guards, `wait_record_task` double-write lock safety, `_step_run_reanalyze` env leak, P0 `theme_css.py` WHATWG C0 URL egress & `themes.py` symlink escape, P0 `gates._find_d4_keys` fail-open depth>16 & non-strains Mapping PHI leak, `plans.py` lock-offload/partial-submit `task_ids`/`flock`/symlink fingerprint, `EventLog` finite JSON & overflow, Research `safe_entity_root` symlink confinement & atomic packages/packages D4 & Claim inline rows/library-keyed CheckM2 red-QC/atomic `render_figure` & signed STROBE checklist/`numeric_audit`+`config.py`+`plan_flow`+`render_forest_svg`/`figure_checks` single-pass CSS tokenizer & `xml:base` & scoped child `xmlns=""`/`builtin._validated_env_image`/exact hypergeometric mode & Stirling `_log_comb`/concurrent `hotspots`/O(N) `reference_import`, Agent P0 `gateway.classify_text_data_class` CJK Unicode `\b` bypass & host-path detection/`chat.py` route+query scrubbing/`endpoints.py` NAT64-SIIT SSRF & `StrataArbiter`/`LlmGateway` finalizer leak/`PlannerConstraints`/ACP toolCall sandbox/`ChatAttachmentStore` symlink+quota/`agent_embed`+`config.py` validation/pooled ACP+Pi cleanup/`validate_figure_ref` NaN, MCP `confirm` `auto_confirm` & `profiles` `ai_max_data_class=0`/`mcp/server.py` `sub/link/..` & `file://` & RO `trace_snv_*`/`_security.py` CSP injection & path normalization/`gaxis`+`amr_figure` root protection/`views`+`stats_summary`+`gvixb` `.fasta.gz` bomb, Web `sample_sheets` XLSX ZIP-bomb cap & anti-oracle confinement/`api.py` 4400-digit `Last-Event-ID` & INT64 & bool & `assign_specimen`/`app.py` `POST /login` mode/`web/pipelines`+`api_research`+`trace`+`themes`+`imports`+`gvixb` symlink confinement/`wetlab.assert_rows_owned` 641→1 RO conn, CLI `wetlab._lookup_tables` tenant isolation/`install.sh` symlink secret leak & port wraparound/`ops`+`selection`+`pipeline_cmd`/TUI shutdown & `pty_smoke` pgrp/`update_cmd` pre-checkout & timeout/`main._run_restart` pre-stop auth/`console.py` EOF+approver+TOCTOU, and Vue 3 `router.beforeEach` 15-route auth gate/`api.ts` non-JSON+CSRF/`useChat` cross-session plan & O(N) SSE/`useTheme`/`fmtRelative`/`useEventFeed`/`useTaskEvents`/5 shared components & 15 views NaN/RBAC/race/unmount fixes; updated `test_w4_s3_2` to real `SKFDATA` SHA-256, isolated `test_w5_s5_10` DBOS workflow teardown, and scoped 3 `test_wave11_research_agent_bugfixes.py` `sqlite3.connect` spies to `str(home)` with zero test deletions) added 159 backend tests (+15 frontend Node tests, 73 total) across `tests/unit/test_wave13_*_bugfixes.py` and `frontend/tests/wave13_s{18,19,20}.test.{ts,mjs}`, baseline 4583 → 4738 passed (4749 collected, 11 env-skipped; 4746 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); post-Wave-13 zero-warning, timeout & SQLite hardening (`acp.py`/`pi_rpc.py` subprocess `_transport` cleanup + `test_chat_external.py` `TestClient` lifespan context closing all `BaseSubprocessTransport.__del__` warnings, `pty_smoke.py` `pty.openpty()` + `subprocess.Popen(start_new_session=True)` eliminating multi-threaded `os.forkpty()` warning, `test_wave10_web_frontend_bugfixes.py` client-level `client.cookies` eliminating Starlette deprecation warnings, `update_cmd.py` explicit timeouts on `restart_daemon`/`_update_deps`/`_run_migrations_subprocess`, consolidating 9 timeout-less `interfaces/` `sqlite3.connect` sites onto `store._sqlite.sqlite_session`, and syncing `CHANGELOG.md`) added 7 tests in `tests/unit/test_post_wave13_hardening.py`, baseline 4738 → 4745 passed (4756 collected, 11 env-skipped; 4753 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed, 0 warnings); `ska2 = "0.5.*"` added to `pixi.toml` default `[dependencies]` & `pixi.lock` (`default`/`dev` environments), `bacmap doctor` `ska2` check, bilingual installation/configuration doc sync and pixi/doctor contract tests added 2 tests, baseline 4745 → 4747 passed (4758 collected, 11 env-skipped; 4755 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); structural decomposition of the two largest mega-modules (`agent/llm/chat.py` 3210 → 1060 lines into 5 cohesive modules `_chat_context.py`, `_chat_task_tools.py`, `_chat_gaxis_tools.py`, `_chat_ui_tools.py`, `chat.py`; `tasks/engine/dbos_engine.py` 4988 → 1970 lines into 7 cohesive modules `_analyze_pipeline.py`, `_ingest_helpers.py`, `_mine_helpers.py`, `_research_gaxis_helpers.py`, `_record_ops.py`, `_reanalyze_helpers.py`, `dbos_engine.py` preserving all 7 `@DBOS.workflow()` & 32 `@DBOS.step()` module identities and monkeypatch seams) plus `store/_sqlite.py::_enable_wal_mode` concurrent first-open DELETE→WAL `SQLITE_BUSY` retry fix added 6 tests (`tests/unit/test_module_decomposition_contracts.py` + `tests/unit/test_post_wave13_hardening.py`), baseline 4747 → 4753 passed (4764 collected, 11 env-skipped; 4761 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); Batch 2 structural decomposition of the next three largest mega-modules (`interfaces/web/api.py` 2672 → 264 lines into 7 cohesive modules `_api_common.py`, `_api_auth_users.py`, `_api_meta.py`, `_api_selection.py`, `_api_tasks_plans.py`, `_api_identity_evidence.py`, `api.py`; `research/hotspots.py` 2975 → 1001 lines into 4 modules `_hotspot_dsl.py` zero-SQLite, `_hotspot_subjects.py`, `_hotspot_store.py`, `hotspots.py`; `research/store.py` 2882 → 598 lines into 6 modules `_store_migrations.py`, `_store_rows.py`, `_store_sessions.py`, `_store_cohort_helpers.py`, `_store_evidence_mixin.py`, `store.py`) added 6 architectural contract tests in `tests/unit/test_module_decomposition_contracts.py`, baseline 4753 → 4759 passed (4770 collected, 11 env-skipped; 4767 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); Batch 3 structural decomposition of the next three largest mega-modules (`interfaces/mcp/server.py` 2549 → 219 lines into 5 cohesive modules `_server_security.py` zero-MCP-SDK, `_tools_tasks.py`, `_tools_research.py`, `_tools_trace.py`, `server.py`; `research/service.py` 2358 → 57 lines into 6 modules `_service_common.py`, `_service_figures.py`, `_service_sessions.py`, `_service_objects.py`, `_service_requests.py`, `service.py`; `interfaces/cli/research.py` 2680 → 315 lines into 7 modules `_research_common.py`, `_research_sessions_figures.py`, `_research_phylo_stats.py`, `_research_objects.py`, `_research_hotspots_refs.py`, `_research_parsers.py`, `research.py` preserving all monkeypatch seams) added 6 architectural contract tests in `tests/unit/test_module_decomposition_contracts.py`, baseline 4759 → 4765 passed (4776 collected, 11 env-skipped; 4773 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed); Batch 4 structural decomposition of the final three >2,000-line modules (`store/strain_index.py` 2203 → 420 lines into 5 cohesive modules `_strain_extract.py` zero-SQLite, `_strain_owners.py`, `_strain_queries.py`, `_strain_rebuild.py`, `strain_index.py`; `tools/_scripts/generate_report.py` 2533 → 877 lines into 5 modules `_report_primitives.py`, `_report_sections.py`, `_report_cohort.py`, `_report_pdf.py`, `generate_report.py`; `interfaces/cli/main.py` 2324 → 262 lines into 5 modules `_main_common.py`, `_main_daemon.py`, `_main_commands.py`, `_main_parsers.py`, `main.py` preserving all monkeypatch seams — eliminating every >2,000-line Python file across `src/bacmap/`) added 6 architectural contract tests in `tests/unit/test_module_decomposition_contracts.py`, baseline 4765 → 4771 passed (4782 collected, 11 env-skipped; 4779 passed / 3 env-skipped with default-env bio tools on PATH, 0 failed);
   legitimate adjustments caused by feature removal must be documented in the
   frozen document's revision log and the CHANGELOG; tests of retained features
   must not be deleted under this pretext.)
8. **The dev/ directory is not committed**: development research material
   (evidence/debates) is read locally only (already gitignored); architecture and
   other project documentation goes in docs/ and is committed with the repository.
9. **Documentation languages with timely sync**: user-facing documentation is
   bilingual — English is the default (README.md, docs/<name>.md), Chinese
   versions carry the `.zh.md` suffix, and the site switches languages via
   `mkdocs-static-i18n` (`/` and `/zh/`). The root `AGENTS.md` and `DESIGN.md`
   are **English-only canonical** developer documents; do not create translated
   copies that can drift. When editing user-facing docs, change both language
   versions in sync; the frozen architecture document is authoritative in
   Chinese (`docs/concepts/frozen-design.zh.md`) — the English version is a
   reference translation.
10. **Feature changes must update documentation in the same batch**: when adding
    or changing features (tools, routes, task behavior, CLI, configuration
    options), the same batch of changes must update the affected documentation —
    both README languages, and the corresponding Chinese and English pages under
    `docs/getting-started|guide|concepts|operations|reference` (see the nav in
    `mkdocs.yml` for the page structure).
    Self-check before committing: can a user read about this behavior change in
    the documentation? If not, write the docs first.
    Changes touching frozen decisions additionally follow the revision process of
    rule 1.

## Command cheatsheet

```bash
pixi install                    # runtime environment (default)
pixi run -e dev test            # pytest — note: must use -e dev (default env has no pytest)
pixi run -e dev lint            # ruff (src + tests)
pixi run -e dev typecheck       # mypy (src/bacmap, ADR-02/rule 3)
pixi run -e dev contracts       # import-linter
pixi run -e web web-install     # Vue console npm ci (first time/lockfile changes)
pixi run -e web web-build       # rebuild static/console (artifacts committed with the repo)
pixi shell                      # once activated: bacmap / gside / gspec / gmlst / snakemake
bacmap mcp --read-only          # read-only MCP server (safe smoke test; default cloud Profile)
```

Hard-earned lesson (a real pitfall): `pixi run test` (without `-e dev`) falls back
to the system Python's pytest and fails collection with `No module named 'dbos'`-style
errors — the code is not broken, the environment is wrong.

## Code structure tour (src/bacmap/)

| Subpackage | Responsibility | Key constraints |
|---|---|---|
| `core/` | Domain models, table definitions | Bottom layer, depends on nothing above it |
| `store/` | GOM/knowledge-base persistence | Depends only on core |
| `tools/` | Tool registry + 26 bio_* tools | Depends only on core/store |
| `workflow/` | Snakemake rules (16 .smk) and scripts | External tools (gside/gspec/gmlst/Bakta/eggNOG); species identification entirely delegated to gside |
| `tasks/` | DBOS task engine, gates, feature store | The only module importing dbos (ADR-02); seven task types (analyze/curate/mine/write/record/research/reanalyze, ADR-23/v1.10.39) |
| `agent/` | Intent classification, LLM gateway, in-task agents (interpretation), sandbox, arbitration | Only `agent.llm` imports pydantic-ai |
| `application/` | Application services (v1.5): `PlanService` versioned plans, unified errors | Must not import interfaces/agent |
| `research/` | Research workbench: session store, research objects (Study/Cohort/Plan/Claim), regression and statistics adapters | Must not import agent/tasks/application/interfaces (ADR-02 contract) |
| `interfaces/` | mcp/ (MCPServer), web/ (FastAPI + /api/v1 + Vue 3 console), cli/ (bacmap commands), tui/ (Textual console), views.py (shared read-only views) | Top layer |

Frontend source lives in `frontend/` (Vue 3 + Vite + TS); build artifacts land in
`src/bacmap/interfaces/web/static/console/`. Node is only used at build time in the
`web` pixi environment; at runtime FastAPI serves the static files (ADR-01: no
runtime Node).

## v1.6 direction (ADR-21, revised v1.10.58–v1.10.59, read before making changes)

- User-facing conversational interaction is supported through two coexisting
  channels: external Harnesses (Hermes / Pi / DSH / OpenCode) via MCP, and
  (under the v1.10.58–v1.10.59 limited relaxation of ADR-21) the opt-in Web
  console native AG-UI chat (`[web.chat]`, default `off`, supporting both the
  built-in `pydantic-ai` backend and external ACP/Pi adapters with per-user
  session isolation). The legacy v1.5 conversational surfaces (CLI `ask`/`chat`,
  Web `/assistant`, TUI chat) were removed in v1.6.0; the in-task pydantic-ai
  agents (interpretation, sandbox) remain retained.
- Plan confirmation and approval happen strictly in bacmap's own Web/CLI
  interfaces (`application/plans.py::PlanService` is the single implementation
  shared by CLI/Web/MCP — do not write another one at the interface layer);
  MCP elicitation and Harness tool approval are never confirmation evidence.
- Key plan/task transitions write domain events (`tasks/events.py`); external JSON
  interfaces go in `/api/v1` (`interfaces/web/api.py`), and errors use the unified
  codes from `application/errors.py`.
- Steps and hands-on notes for connecting Harnesses are in
  `docs/guide/agent-plans.md` (including the upstream issue where Hermes 0.17 fails
  to bootstrap a fresh data root).
- SQLite schema changes always go through the numbered migrations in
  `store/migrations.py` (append only, never modify published migrations); do not add
  new bare `CREATE TABLE IF NOT EXISTS`-style table creation.

## External tool dependencies (pixi [pypi-dependencies])

- `gside ==0.2.7`, `gspec ==0.12.0`, `gmlst ==0.6.4`, `gseek ==0.10.9`: PyPI
  releases
- `ska2 = "0.5.*"` (bioconda, default `[dependencies]`): static Rust binary (`ska`)
  for CheckM2 + gside dual-gated incremental SNV surveillance and Mode A cross-lab
  traceability bundles (`default` and `dev` environments)
- `gmeta ==0.1.2`: mNGS metagenomic analysis and surveillance reports (optional
  dependency, not in the default analysis path)
- `taxonomy` pixi environment (isolated, `no-default-feature`): `checkm2 1.1.*`,
  `gtdbtk 2.9.*`, `gside ==0.2.7`, and `gseek ==0.10.9` for `gside validate`; never merge into
  `default` (CheckM2 TensorFlow conflicts with default SPAdes/setuptools)
- `gaxis` (git rev `d6d8821`): optional charting MCP upstream, exposes
  `bacmap_chart_*` tools only when `BACMAP_GAXIS_URL` is configured; silently
  skipped when uninstalled/unconfigured
- After upgrading these tools you must re-verify: CLI interface signatures +
  bacmap-side parsers + a V10-style single-strain smoke test
- Long-read assembly: `flye >=2.9.5`, `unicycler >=0.5.1` have been added to the
  conda dependencies (0.1.5); `trycycler` requires separate installation because
  its conda package requires Python <3.11 (bacmap is on 3.12) — the rule is kept as
  an advanced path
- Annotation: `bakta >=1.12`, `eggnog-mapper >=2.1.12` (conda) and `quast >=5.2`
  (PyPI); AMRFinderPlus upgraded to `>=4.2.7`, serving both as Bakta 1.12's internal
  AMR expert-system dependency and as the direct `amrfinder` rule for AMR gene +
  point-mutation detection; gspec `ncbi` provides presence screening against the
  same Reference Gene Catalog (no point mutations). The old `abricate` dependency
  has been removed (the relevant rules were switched to `gspec screen` long ago).
  Databases are downloaded with `scripts/setup_annotation_dbs.py`; paths can be
  overridden with `BACMAP_BAKTA_DB` / `BACMAP_EGGNOG_DATA_DIR`;
  `BACMAP_ANNOTATION_ENABLED=0` disables annotation

## Known placeholders (replaced once external capabilities land)

| Location | Placeholder value | Waiting for |
|---|---|---|
| `collect_summary.py` VPA virulence (tdh/trh/tlh) | falls back to VFDB screen when no `vpa_vf` hit (`database: vfdb`) | a new gspec release providing the `vpa_vf` library |

> Species and taxonomic identification are entirely handled by gside
> (`species_identify` rule + `species_mode` levels); the former
> `species_ani`/`species_sourmash`/`taxonomy`/`vpara_targets` placeholder rules
> were deleted (v1.4.10).
> Since v1.4.41 `vpara.smk` has also been deleted: VPA virulence markers
> (tdh/trh/tlh) use the official gspec `vpa_vf` library, O/K serotyping uses
> `vpa_ok`, and like other species they are routed through the generic
> `gspec_typing` rule + registry library manifest — the pipeline targets all
> pathogens registered in `core/pathogens.yaml`, with no per-organism dedicated
> smk rules or bundled private libraries anymore.
> Advanced statistics (mixed effects/IPTW/matching/survival) have been externalized
> since v1.10.11 (ADR-22): bacmap renders R scripts from typed specs and executes
> them sandboxed in the `bacmap-stats:r45` image; the main environment has no
> statistical-modeling libraries.

## Workflow (read before making changes)

1. Before starting, read the corresponding ADR clause in the frozen document; if
   unsure whether something is frozen → treat it as frozen.
2. When done: `pixi run -e dev test && pixi run -e dev lint && pixi run -e dev typecheck && pixi run -e dev contracts`
   — all four green means done (CI `.github/workflows/ci.yml` runs them in the same
   order); for behavior changes add an evidence subsection (evidence §10.x, numbered
   consecutively); after syncing documentation per rule 10, run
   `pixi run -e dev docs-build` once to confirm the documentation site builds.
3. Commit messages follow the repository style (short imperative sentences); do not
   commit/push proactively unless the user explicitly asks.
4. Version numbers: `vX.Y.Z` (frozen architecture document revisions) and the
   program version (`pyproject.toml`/`pixi.toml`) are independent of each other.
   Do not casually change the program version when revising the document; the
   program version is explicitly bumped only at the user's discretion (currently
   0.1.13).
