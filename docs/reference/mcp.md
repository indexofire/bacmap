# MCP reference

bacmap runs an MCP server with stdio (default) or Streamable HTTP. Clients launch the process and
receive tools, prompts and resources. Conversation and model choice are the client's concern;
bacmap exposes domain tools and a human confirmation boundary.

## 1. Transports and authentication

| Transport | Command | Auth |
|---|---|---|
| stdio | `bacmap start mcp` | OS process boundary; actor `mcp-stdio:<profile>:<user>` |
| HTTP | `bacmap start mcp --transport http --host 127.0.0.1 --port 8765` | mandatory bearer token |
| unix socket | `bacmap start mcp --transport http --uds /run/bacmap-mcp.sock` | mandatory bearer token |

```bash
export BACMAP_MCP_TOKEN="$(openssl rand -hex 24)"
bacmap start mcp --transport http --host 127.0.0.1 --port 8765
# client: http://127.0.0.1:8765/mcp, Authorization: Bearer <token>
```

HTTP refuses to start without a token, and refuses a non-loopback `--host` (bind `127.0.0.1`,
`::1`, `localhost`, or use `--uds`); DNS-rebinding protection only allows configured hosts
(loopback by default).

`--read-only` removes task/plan/record write tools; only read/compute and capabilities remain.

## 2. Profiles

One profile per server instance, fixed at launch:

```bash
bacmap start mcp                          # cloud (default)
bacmap start mcp --profile local-trusted  # requires [mcp] allow_local_trusted = true
```

| Profile | Tool output ceiling | Task message | Task result |
|---|---|---|---|
| `cloud` | `[llm.data_policy].cloud_max_data_class` (D1 default, max D2) | withheld | gate counts |
| `local-trusted` | D4 | full | per-sample verdicts |

The client cannot escalate. Use two instances (different ports/tokens) if needed.

## 3. Tools

Exact visibility depends on the profile; `bacmap_capabilities` reports the effective ceiling and
plannable types.

### 3.1 Capabilities

```json
// bacmap_capabilities → (abridged)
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

`read_only` is true when the server was started with `--read-only` (write/plan tools absent);
`local_confirmation_available` is true only on stdio non-read-only instances.

### 3.2 Plans

| Tool | Arguments | Returns |
|---|---|---|
| `bacmap_create_plan` | `tasks: PlannableTask[]`, `rationale?: string` | plan with `plan_id`, `version`, `state`, `plan_hash`, `confirm_url`, `next_step` |
| `bacmap_revise_plan` | `plan_id`, `tasks`, `rationale?` | new version; old version superseded |
| `bacmap_get_plan` | `plan_id`, `version?` | plan state, tasks, hash, `task_ids` |
| `bacmap_confirm_plan_locally` | `plan_id`, `version` | stdio only; opens a local dialog with the full plan parameters/rationale/input fingerprints, only for the client that created the plan; the click is the confirmation |

Task shapes:

```json
{"task_type":"analyze","samples":["SAM-001"]}
{"task_type":"analyze","fasta_dir":"/abs/dir","species":"VPA"}
{"task_type":"analyze","fastq_dir":"/abs/dir","species":"SEN"}
{"task_type":"curate","scope":{"pathogen":"Salmonella"}}
{"task_type":"mine","objective":"...","script":"...","input_paths":["/abs/data"],"input_data_class":"D3","sandbox_image":"docker://python:3.12-slim","max_repairs":2}
{"task_type":"write","objective":"...","draft":"...","known_citations":[]}
```

Rules:

- `analyze` needs exactly one of `samples`/`fasta_dir`/`fastq_dir`;
- directory paths must be absolute; `mine.input_paths` must be absolute;
- a plan holds at most 10 tasks;
- `mine.script` ≤20k characters; `write.draft` ≤40k;
- read/revise is limited to the creating client;
- the model cannot confirm; by default `confirm_url` points to the Web plan page. With an explicit `[plans.auto_confirm]` policy the server may confirm automatically.

### 3.3 Tasks

| Tool | Arguments | Notes |
|---|---|---|
| `bacmap_submit_task` | `task_type` (`analyze`/`curate`), `samples?`, `scope?`, `callback_url?` | compatibility direct submission; optional loopback callback for step/progress/finished POSTs |
| `bacmap_task_status` | `task_id` | state, step, message (redacted under cloud), failure block; own tasks only |
| `bacmap_task_result` | `task_id` | `finished`, `run_id`, gates/counts; own tasks only |
| `bacmap_task_cancel` | `task_id` | only tasks this client submitted or its own plan |
| `bacmap_task_watch` | `task_id`, `callback_url` | register a callback for an existing task (same ownership rule) |
| `bacmap_task_notifications` | `after?`, `task_id?`, `plan_id?`, `wait_seconds?` | durable outbox poll; `wait_seconds` 0–30 long-polls for the next event |

```json
// bacmap_task_status → (cloud, failed)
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

`bacmap_create_plan` also accepts `callback_url`; the watch follows the plan and covers every
task it submits. Callbacks receive JSON with D1 metadata only — `task_id`, `kind`
(`submitted|step|progress|finished`), `state`, `step`, `progress_pct`, `seq`, `plan_id`; the
task message is deliberately omitted (it may contain sample IDs/paths, D2). Use
`bacmap_task_status`/`bacmap_task_result` for details.

Callback hosts are restricted to loopback by default; set `BACMAP_NOTIFY_ALLOWED_HOSTS` for a
local-network agent endpoint. Periodic progress is emitted every
`BACMAP_TASK_PROGRESS_INTERVAL_S` (default 600 s) and is an estimate from the stage plus the
median duration of previous tasks of the same type; `estimated=false` means only the stage floor
is known.

### 3.4 Records (`local-trusted` only)

`bacmap_record_data` submits a `record` task. Arguments:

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

The call returns `{"task_id": "...", "kind": "...", "state": "running"}` under the same
server-determined actor as other task submissions; follow it with `bacmap_task_status`.

### 3.5 Research Workbench (P1)

| Tool | Arguments | Notes |
|---|---|---|
| `bacmap_research_capabilities` | none | P1 capabilities; available on every profile |
| `bacmap_research_sessions` | `limit?` | D2; only if the profile allows D2 |
| `bacmap_research_session` | `session_id` | D2; stat table, diagnostics and artifact paths |
| `bacmap_research_figure_spec` | `session_id` | D2; exact figure contract (data, statistics, source IDs, style) |
| `bacmap_research_figure_recipes` | `executable_only?` | D2; versioned figure recipes and their status |
| `bacmap_research_figure_drafts` | `session_id` | D2; figure drafts, notes, feedback and status (read-only) |
| `bacmap_research_phylo_profile` | `alignment`, `dates_file?` | D3; local-trusted only; alignment summary |
| `bacmap_research_phylo_plan` | `alignment`, `goal?`, `dates_file?` | D3; local-trusted only; typed ML/BEAST2 plan |
| `bacmap_research_logistic` | `data_path`, `outcome`, `predictors` | D3; local-trusted only; multivariable logistic regression |
| `bacmap_research_power` | `p1?`, `p2?`, `baseline?`, `odds_ratio?`, `n1?`, `n2?`, `alpha?`, `power?`, `ratio?`, `session_id?` | D2; a priori sample size / achieved power for two proportions |
| `bacmap_research_plan` | `question`, `max_data_class?` | D2; question → DAG draft (proposal only, no submission) |
| `bacmap_research_dag_nodes` | `task_id` | D2; node-level states of a research DAG (read-only) |
| `bacmap_research_dag_artifacts` | `task_id` | D2; content-addressed artifacts of a research DAG (read-only) |

Research tasks (ADR-23): `bacmap_create_plan` accepts `task_type=research`
(`analysis=session|advstats|dag`); advanced statistics are externalised from typed specs
(ADR-22); research DAGs are documented in `docs/guide/research-workbench` §20.
| `bacmap_research_reporting_checklist` | `study_id` | D2; deterministic STROBE draft |
| `bacmap_research_request` | question, run_ids?, gene?, test_name?, analysis?, ... | D2+; writes a draft request only; human approves in Web |
| `bacmap_research_requests` | `status?`, `limit?` | D2+; list request drafts |
| `bacmap_research_evidence` | `identifier` | D2; evidence edges for a study/session/object |
| `bacmap_research_analyses` | `study_id`, `analysis_type?`, `limit?` | D2; persisted analysis results |
| `bacmap_research_analysis` | `analysis_id` | D2; one persisted analysis result |

Research creation and custom figure attachment are CLI/Web/API only; MCP is read-only for
research sessions. Custom figures are attached with `bacmap research figure attach` after the
script has run through the `mine` sandbox.
P1 output is `TEST/UNVERIFIED` (open-test) or `REVIEW REQUIRED`.

### 3.6 `bio_*` tools

The 26 registry tools are documented in [Tool registry](tools.md). Under `cloud`, only tools within
the data ceiling are registered; under `local-trusted`, all 16 read/compute tools are available.
The 10 `write` tools (including `bio_analyze_pathogen`, `bio_generate_report`, the output-writing
`bio_align`/`bio_samtools`/`bio_variant`/`bio_seq_ops`/`bio_fastq_qc`/`bio_seq_convert`/`bio_blast`,
and `bio_verify_result`) are never exposed directly; use tasks/plans/records. The AMR-summary
figure tool that writes exported tables/figures is likewise chat-only, not an MCP tool.

### 3.7 Optional gaxis chart tools

When `BACMAP_GAXIS_URL` is configured (and optionally `BACMAP_GAXIS_TOKEN`), bacmap exposes a
local/LAN gaxis MCP service as thin `bacmap_chart_*` tools (chart reproduction, figure recipes,
render-from-data, and so on). If it is unset or unreachable, the adapter silently skips and
bacmap behaviour is unchanged.

- Tools are filtered by both the data class declared by gaxis and the active MCP profile ceiling;
  tools above the ceiling are never registered and are checked again at call time.
- Only loopback/private/link-local gaxis endpoints are allowed by default; a public endpoint
  requires `BACMAP_GAXIS_ALLOW_REMOTE=1` and is limited to D0–D1 profiles.
- The adapter does not alter any `bacmap_*` tool, plan confirmation, or evidence chain.
- gaxis is not part of bacmap's default analysis path; it is an optional chart upstream.

## 4. Prompts, resources, and trace query tools

### Cross-lab traceability & SNV surveillance tools (D2, read/compute only)

Exposed whenever the instance Profile allows `DataClass.D2` (hidden under default `cloud` D1
profile; available in `--read-only` and full modes under `local-trusted` or D2-relaxed profiles).
All bundle operations are strictly confined to `$BACMAP_HOME/exports/trace/` and never write to the
local database or leak host paths:

| Tool | Effect | Purpose |
|---|---|---|
| `bacmap_trace_list_exports` | READ | List exported `.bacmap-trace.zip` bundles with cgMLST & SKF metadata |
| `bacmap_trace_inspect_export` | READ | Verify SHA256 and inspect one bundle's cgMLST profile (optional alleles) & SKF metadata |
| `bacmap_trace_compare_export` | COMPUTE | Run ephemeral read-only `cgMLST + SKA2` comparison of a staged/exported bundle against local DB (supports `prefilter=auto\|cgmlst\|st\|none` & `prefilter_cgmlst_max`) |
| `bacmap_trace_snv_alerts` | READ | Query local CheckM2+gside-gated SKA2 close-SNV alerts (`snv.sqlite`) |
| `bacmap_trace_snv_neighbors` | READ | Query a local sample's SNV profile, 7-tier `snp_address`, and nearest neighbors |

### Role prompts and skill resources

| Kind | Name | Purpose |
|---|---|---|
| Prompt | `bacmap_role_<role>` | global principles + permission boundary + SKILL guidance |
| Resource | `skill://bacmap/<role>/SKILL.md` | raw SKILL.md, metadata includes `sha256` |

Roles: analyst, curator, miner, literature, writer, epidemiologist. Fetch the role prompt before
performing domain work.

## 5. Errors

MCP tool failures return JSON envelopes rather than transport errors where possible:

```json
{"code": "validation_error", "error": "directory not found: /data/run42"}
{"code": "not_found", "error": "no such task: ..."}
{"code": "conflict", "error": "plan hash mismatch ..."}
{"code": "forbidden", "error": "only the MCP client that created this plan may revise it"}
```

Unknown tools are rejected by the SDK. Data-class violations are refused at registration and again
at call time.

## 6. Minimal client conversation

```text
1. bacmap_capabilities {}
2. bacmap_create_plan {"tasks":[{"task_type":"analyze","samples":["SAM-001"]}]}
3. (show confirm_url to the user; user confirms in Web/CLI)
4. bacmap_get_plan {"plan_id":"..."}                  # → state=submitted, task_ids
5. bacmap_task_status {"task_id":"..."}               # poll
6. bacmap_task_result {"task_id":"..."}               # gate summary + run_id
```

The client never receives a tool that confirms a plan or signs an approval.
