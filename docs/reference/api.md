# HTTP API (`/api/v1`)

The Web server exposes a versioned JSON API under the same authentication as the HTML console. It is
a **trusted operator surface**: a token holder can submit, cancel, confirm and approve. Do not give
the Web token to an external agent; agents use MCP.

## 1. Authentication

### Bearer mode (default)

```bash
export BACMAP_WEB_TOKEN="$(openssl rand -hex 24)"
bacmap start web --host 127.0.0.1 --port 8800
curl -H "Authorization: Bearer $BACMAP_WEB_TOKEN" http://127.0.0.1:8800/api/v1/tasks
```

### Cookie mode (single token)

```bash
export BACMAP_WEB_AUTH=cookie
bacmap start web
# browser: /login → signed session cookie + bacmap_csrf cookie
```

### Personal mode (access key)

```bash
bacmap personal init                    # shown once: bk_…
export BACMAP_WEB_AUTH=personal
bacmap start web
# browser: /console/login → access key
# scripts/API: deployment token still works as Authorization: Bearer <BACMAP_WEB_TOKEN>
```

The access key is stored as a scrypt hash in `$BACMAP_HOME/personal.json` (0600);
sign-in yields a server-side session for the built-in `owner` (admin, full access).

### Local accounts

```bash
bacmap user create admin --role admin   # local shell, first administrator
export BACMAP_WEB_AUTH=accounts
bacmap start web
# browser: /console/login → username + password
# scripts/API clients: bacmap user token create alice → Authorization: Bearer bm_...
```

See [Multi-user accounts](../concepts/accounts.md) for roles and data visibility. A `user`
can only read tasks/plans/specimens/results it submitted or owns.

State-changing requests then need:

```http
X-CSRF-Token: <value of the bacmap_csrf cookie>
Origin: http://127.0.0.1:8800
```

## 2. Endpoints

| Method | Path | Purpose |
|---|---|---|
List endpoints accept `offset`/`limit` and return `{items, total, offset, limit}`; `/samples` keeps cursor mode for compatibility while the console uses offset.

**Sorting.** The list endpoints `/samples`, `/specimens`, `/isolates`, `/tasks`, `/records`, `/runs`, `/gom/objects` and `/imports` also accept `sort=<field>&order=asc|desc`. Fields are whitelisted per endpoint (see the tables below); an unknown field falls back to that endpoint's default column instead of failing. Ordering is stable (ties break on the primary key) and **missing values always sort last**, in both directions — nothing is silently pushed to the top. Unnoticeable-in-UI details: `/specimens` and `/isolates` sort on the enriched columns too (`species`, `n_results`, `last_analysis`, `n_libraries`), which is why those two endpoints enrich the full filtered set before slicing the page.

| GET | `/api/v1/capabilities` | API version, bacmap version, plannable types, features, `literature_online` opt-in flag (`features` includes `literature.online` when enabled) |
| GET | `/api/v1/auth/status` | auth mode, login state and operator fingerprint (public) |
| POST | `/api/v1/auth/login` | single-token: token → cookie; accounts: username/password → server-side session (public) |
| POST | `/api/v1/auth/logout` | clear session + CSRF cookies (CSRF-protected) |
| GET | `/api/v1/themes` | installed third-party console themes (public local metadata) |
| GET | `/api/v1/themes/{id}/theme.css` | validated theme CSS (public local asset) |
| POST | `/api/v1/themes` | install a theme zip (`theme.manage`, admin; multipart; CSRF) |
| DELETE | `/api/v1/themes/{id}` | remove a theme (`theme.manage`, admin; CSRF) |
| GET | `/api/v1/overview` | system overview (versions, paths, policy, sandbox, counts) |
| GET | `/api/v1/selection/options` | analysis database catalog + current defaults (`task.submit`; non-admin gets the slim panel payload without install jobs/selection path/catalog hashes; full admin payload requires `system.manage`) |
| GET | `/api/v1/selection/panels` | generic virulence/AMR/plasmid panel options (`task.submit`) |
| PUT | `/api/v1/selection` | save administrator defaults (`system.manage`, admin; CSRF) |
| GET | `/api/v1/selection/installs` | current/recent database install/update jobs (admin; each job reports `tool` and `action=install|update`) |
| GET | `/api/v1/selection/gside` | gside layer status (marker/ani/mash/sourmash/gtdbtk, admin) |
| POST | `/api/v1/selection/gside/{layer}/install` | background `gside db setup -d <layer>` (admin; CSRF; one job at a time) |
| POST | `/api/v1/selection/gside/{layer}/update` | background refresh of an installed gside default layer with `gside db setup -d <layer>` (admin; CSRF; 409 if not installed) |
| GET | `/api/v1/selection/gmlst` | gmlst scheme catalog and download status (admin) |
| POST | `/api/v1/selection/gmlst/{scheme}/install` | background `gmlst scheme download -f json <scheme>` (admin; CSRF; one job at a time) |
| POST | `/api/v1/selection/gmlst/{scheme}/update` | background `gmlst scheme update -s <scheme> --format json` for a downloaded scheme (admin; CSRF; 409 if not downloaded) |
| GET | `/api/v1/selection/status` | lightweight status poll: installed/indexed per gspec database + install/update jobs (admin; called every 4s, also reflects manual CLI installs) |
| POST | `/api/v1/selection/databases/{name}/install` | run `gspec db fetch -d name` in the background and return 202 + job; one job at a time (admin; CSRF) |
| POST | `/api/v1/selection/databases/{name}/update` | run `gspec db fetch -d name --force` for an installed database and return 202 + job (admin; CSRF; 409 if not installed) |
| GET | `/api/v1/stats` | database statistics (tasks/runs/GOM/strains/serotypes/MLST/AMR/research/knowledge) |
| GET | `/api/v1/samples?cursor=&limit=` | completed-sample page (only the page is parsed) |
| GET | `/api/v1/samples/{id}` | sample digest + full steps + report-ready flag + gvixb latest-result links |
| GET | `/api/v1/specimens?limit=` | specimen list (with isolate counts) |
| GET | `/api/v1/specimens/{id}` | specimen + isolates + libraries + specimen-level wet-lab metadata/labs |
| GET | `/api/v1/isolates?limit=` | isolate list (specimen link, library counts) |
| GET | `/api/v1/isolates/{id}` | isolate + specimen + libraries (with library metadata) |
| POST | `/api/v1/specimens/assign` | link isolates/datasets to a specimen (CSRF; creates the specimen) |
| POST | `/api/v1/specimens/{id}/delete` | delete a specimen (admin only; `force: true` unlinks isolates first; isolates/data are kept) |
| POST | `/api/v1/isolates/{id}/delete` | delete an empty isolate (admin only; linked libraries/metadata/lab/GOM/runs block deletion; 409) |
| GET | `/api/v1/search?q=&serotype=&mlst_st=&amr_gene=` | sample search by keyword/serotype/ST/gene |
| GET | `/api/v1/search/identity?q=` | unified search: specimens and isolates |
| GET | `/api/v1/tasks?limit=` | recent tasks |
| POST | `/api/v1/tasks` | submit analyze/curate (`task_type`, `samples`, `scope`; Web XLSX sheets use the sample-sheet upload route instead); `analyze` also accepts optional `species_mode` (single tier `marker|ani|mash|sourmash|gtdbtk|all` or `+` combination such as `marker+ani`), `species_escalation`, `species_mode_max`, `species_db` (list of `[LAYER:]NAME_OR_PATH` selectors), and `taxonomy_validation` (omitted = deployment config; rejected for other task types) |
| GET | `/api/v1/sample-sheet/template.xlsx` | download the sequencing-data registration XLSX template (`task.submit`; columns `sample/species/R1/R2/longread/assembly/isolate/platform/specimen` plus a `填写说明` sheet) |
| POST | `/api/v1/sample-sheet/import` | upload a filled XLSX sheet (multipart `file`, optional `panel_databases`; `task.submit` + CSRF) → validates rows/paths/species, stores the upload under `uploads/sample_sheets/<id>/`, and creates a single `analyze` task carrying `sample_sheet_id`; registration merges into `samples.tsv` in the task's first step |
| GET | `/api/v1/tasks/{id}` | task status and metadata |
| POST | `/api/v1/tasks/{id}/approve` | approval signature (accounts mode derives `approver` from the login) |
| POST | `/api/v1/tasks/{id}/cancel` | cancel a non-terminal task |
| POST | `/api/v1/tasks/{id}/pause` | pause a running task (interrupted workflows resumable) |
| POST | `/api/v1/tasks/{id}/resume` | resume a `paused`/`failed(interrupted)`/`cancelled` task in the same run directory |
| POST | `/api/v1/curate/preview` | preview a `curate` candidate before submitting (v1.10.101; read-only compute, no task; `scope` validated by `CurateParams`; same role gate as submitting `curate`, `task.submit` + CSRF) |
| GET | `/api/v1/tasks/{id}/baseline-candidate` | the stored `curate` candidate view (same shape as the preview; 404 for non-curate tasks or before the candidate is written) |
| GET | `/api/v1/baselines` | released baseline versions, newest first (`items[]`, `latest`); summaries only — never the approval `signature` (`data.read_all`) |
| GET | `/api/v1/baselines/{version}` | one released version: `release` summary + the same candidate `view` as preview/approval + aggregated `stats` (404 when missing; `data.read_all`) |
| POST | `/api/v1/records/{kind}` | record task (`metadata`/`lab`/`knowledge-import`/`knowledge-approve`) |
| GET | `/api/v1/plans?limit=` | latest version of each plan |
| GET | `/api/v1/plans/{id}?version=` | plan detail |
| POST | `/api/v1/plans/{id}/confirm` | confirm + submit |
| POST | `/api/v1/plans/{id}/reject` | reject |
| GET | `/api/v1/events?after=&limit=&task_id=&plan_id=` | event poll (`last_seq` page cursor + `max_seq` for SSE start) |
| GET | `/api/v1/events/stream?after=&timeout=` | SSE stream (resumes from `Last-Event-ID`) |
| GET | `/api/v1/runs?limit=&sort=&order=` | run records (`run_id`/`task_id`/`workflow`/`started_at`/`finished_at`/`baseline_version`/`task_state`/`usable`; failed/incomplete runs stay for audit) |
| GET | `/api/v1/runs/{id}` | run detail + gvixb views |
| GET | `/api/v1/runs/{id}/compare?other=` | provenance comparison |
| POST | `/api/v1/runs/{id}/purge` | delete a run's physical artifacts (admin only; record/GOM kept; 409 for active or latest runs) |
| GET | `/api/v1/gom/objects?type=&limit=` | latest GOM objects |
| GET | `/api/v1/gom/objects/{id}?version=` | GOM object + linked gvixb views |
| GET | `/api/v1/snv/alerts?species_code=&status=&limit=` | read-only close-SNV surveillance alerts from `snv.sqlite` (`data.read_all`) |
| GET | `/api/v1/snv/neighbors/{sample_id}?max_snps=&limit=` | read-only SKA2 SNV profile (gate status, `snp_address`) and nearest same-species/same-`profile_key` neighbors (`data.read_all`) |
| POST | `/api/v1/trace/export/{sample_id}` | export a desensitized `.bacmap-trace.zip` bundle (`cgmlst_profile.json` + gate-passed `sketch.skf`) into `exports/trace/` (`data.read_all` + CSRF) |
| GET | `/api/v1/trace/exports?limit=` | list exported traceability bundles in `exports/trace/` with cgMLST & SKF metadata (`data.read_all`) |
| GET | `/api/v1/trace/exports/{bundle_id}?include_alleles=&max_alleles=` | SHA256-verify and inspect one exported bundle's cgMLST profile and SKF metadata (`data.read_all`) |
| GET | `/api/v1/trace/exports/{bundle_id}/download?part=bundle\|manifest\|cgmlst\|skf` | download the full `.bacmap-trace.zip` or its `cgmlst_profile.json` / `sketch.skf` part (`data.read_all`) |
| POST | `/api/v1/trace/compare` | ephemeral read-only `cgMLST + SKA2` comparison via multipart `.bacmap-trace.zip` upload or JSON `{"bundle_id": "..."}`, with optional ST/cgMLST candidate `prefilter=auto\|cgmlst\|st\|none` & `prefilter_cgmlst_max` (never modifies local DB; `data.read_all` + CSRF) |
| GET | `/api/v1/pipelines/modules` | list built-in `.smk` modules and scanned local `workflows/custom_rules/` custom modules with port & parameter contracts (`task.submit`) |
| GET | `/api/v1/pipelines` | list built-in and custom `analyze` pipeline templates plus active `default` name (`task.submit`) |
| GET | `/api/v1/pipelines/{name}` | fetch one pipeline definition (nodes/edges), DAG validation result, and YAML (`task.submit`) |
| POST | `/api/v1/pipelines/validate` | live-validate a canvas graph or YAML text for DAG acyclicity and port compatibility (`task.submit` + CSRF) |
| PUT | `/api/v1/pipelines/{name}` | create or update a custom `analyze` pipeline template (admin `system.manage` + CSRF; refuses built-in names) |
| POST | `/api/v1/pipelines/{name}/default` | set the system default `analyze` pipeline template (admin `system.manage` + CSRF) |
| DELETE | `/api/v1/pipelines/{name}` | delete a custom pipeline template (admin `system.manage` + CSRF; refuses built-in or active default) |
| GET | `/api/v1/gvixb/runs/{run_id}/manifest` | gvixb views available for a run |
| GET | `/api/v1/gvixb/runs/{run_id}/genome/{dataset}` | historical draft assembly payload |
| GET | `/api/v1/gvixb/samples/{dataset}/genome` | latest-result draft assembly payload |
| GET | `/api/v1/gvixb/runs/{run_id}/annotated-genome/{dataset}` | historical Bakta/eggNOG circle payload |
| GET | `/api/v1/gvixb/samples/{dataset}/annotated-genome` | latest-result circle payload |
| GET | `/api/v1/gvixb/runs/{run_id}/tree/{snp}/{group}` | SNP tree payload (`gvixb.phylogeny/v2`); `cgmlst` returns 410 (use the MST endpoint — the cgMLST Newick is an MST serialised as Newick, not a phylogeny) |
| GET | `/api/v1/gvixb/runs/{run_id}/mst/{group}` | gmlst MST payload enriched with loci and per-sample ST/scheme from `cgmlst_profiles.tsv` |

## 3. Examples

### Capabilities

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/capabilities | jq .
```

### Poll tasks

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8800/api/v1/tasks?limit=20" | jq '.items[] | {task_id,state,current_step}'

curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/tasks/3f9c2a1b | jq .
```

### Submit and approve a task

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_type":"analyze","samples":["SAM-TYP-001"]}' \
  http://127.0.0.1:8800/api/v1/tasks | jq '{task_id,state}'

curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"approver":"jane","decision":"approve","signature":"jd-2026-11-09"}' \
  http://127.0.0.1:8800/api/v1/tasks/<task_id>/approve | jq '{state,message}'
```

### Search and overview

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8800/api/v1/search?q=Salmonella&mlst_st=11" | jq '.items[] | {sample_id,verdict,st}'
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/overview | jq '{sandbox,versions,cloud_max_data_class}'
```

### Confirm a plan (bearer mode)

```bash
curl -s -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"version":1,"plan_hash":"c1d2e3f4a5b6","confirmer":"jane"}' \
  http://127.0.0.1:8800/api/v1/plans/9a3f2c1b7d4e4f60/confirm | jq .
```

Cookie-session mode adds `-H "X-CSRF-Token: $CSRF"` and a cookie jar; `Authorization: Bearer`
requests (deployment or account API token) carry no cookie and do not require a CSRF token.

### Reject a plan

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"version":1,"reason":"wrong sample"}' \
  http://127.0.0.1:8800/api/v1/plans/9a3f2c1b7d4e4f60/reject
```

### Events and SSE

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8800/api/v1/events?after=120" | jq .

curl -N -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8800/api/v1/events/stream?after=120"
```

SSE frames use `id: <seq>`, `event: <type>`, `data: <json>`. Reconnect with `Last-Event-ID` or
`after=`. A keepalive comment is sent while idle.

### Run comparison

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8800/api/v1/runs/<run_a>/compare?other=<run_b>" | jq .
```

### gvixb manifest

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/gvixb/runs/<run_id>/manifest | jq .
```

A `circle:<dataset>` entry means the Bakta/eggNOG sidecar layout exists for that dataset. Detailed
contracts, browser URLs and troubleshooting are in [gvixb 3D
visualization](../guide/visualization.md).

## 4. Errors

```json
{"code": "validation_error", "error": "..."}
{"code": "not_found", "error": "..."}
{"code": "conflict", "error": "..."}
```

| Code | HTTP |
|---|---|
| `validation_error` | 400 |
| `not_found` | 404 |
| `conflict` | 409 |

Authentication failures are 401; CSRF failures are 403. The API returns JSON, not HTML.

## 5. Notes

- `limit` is clamped (tasks/plans 200, GOM 500, runs 200).
- Events are coordination aids, not truth; after a disconnect, re-read tasks/plans.
- Plans are versioned; always confirm the `(version, plan_hash)` you reviewed.
- The API is not a substitute for MCP in agent integrations.
