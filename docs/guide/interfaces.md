# Interfaces: Web, CLI, TUI and JSON API

All four interfaces use the same task engine, gates and audit trail. Use whichever fits the moment;
you can start a task in one and approve it in another.

## 1. Web console

The dashboard leads with a live **observatory hero** (orbital task dial + strain/genome-object/
pending telemetry), the database overview, then tasks, then a **species-first** typing section
(choose a species to see its MLST/serotype/AMR/virulence distributions; whole-database mixes are
not shown). The default UI is the **Vue 3 console** at `/console/` (Vite build); `/` redirects
there. The old Jinja task console has been removed: legacy paths (`/tasks`, `/plans`, `/samples`,
`/gom`, …) return 307 redirects to their `/console/...` equivalents. The SPA is served as prebuilt
static assets: no Node/Bun is needed at runtime (ADR-01); Node is only used when rebuilding the
frontend. Page heads open with a route-specific icon tile; card/section titles, navigation
groups, status and plan badges, gate verdicts, task-type chips, database tabs, stat strips and
research/worklist KPI tiles are icon-led, and every action button carries an icon. The top bar
includes a home-icon breadcrumb root, making dense tables and review queues faster to scan.
Task creation stays **plan-first**: an AI assistant (external Harness via MCP, or the optional
built-in chat) drafts a plan that a human confirms on `/plans` or via CLI; the Tasks page
`提交任务` drawer remains the explicit manual `analyze`/`curate` entry point and does not replace
plans. The top bar deliberately has no global “新建任务” shortcut.

The console ships two curated built-in themes under the **FOLIO** Editorial Research Journal
design system: the theme picker in **Settings** switches instantly (including system preference)
and persists the choice in `localStorage` (`bacmap-theme`). **FOLIO** (`light`, default) pairs
warm archival paper (`#f6f3ec`) with deep ink typography (`#16150f`), a single vermilion accent
(`#b4371f`), self-hosted Latin/mono typography (zero remote network requests, ADR-16), unboxed
hairline KPI ribbons, asymmetric 8/4 reading layouts, and drafting-paper pipeline/DAG canvases.
**FOLIO NIGHT** (`dark`) translates the same editorial hierarchy onto warm charcoal (`#121110`)
with a luminous vermilion accent (`#f0704f`). Legacy `gray` and `mist` theme IDs remain reserved
aliases that map transparently to `light`. Charts and sample HTML reports follow the theme:
console links pass the current theme id, and direct report URLs fall back to the `bacmap-theme`
cookie set by the console. Administrators can install global third-party themes from **Settings**;
see [Console Themes](themes.md) for the package format and CSS contract.

**Sortable lists**: every list view in the console (species, specimens, isolates, sequencing
data, imports, runs, records, GOM, tasks, plans, users) sorts by clicking a column header —
clicking again flips the direction. The choice is remembered per page in `localStorage`
(`bacmap-<page>-sort`). Ordering follows one rule everywhere: numbers compare numerically,
text compares locale-aware, and **rows with a missing value always sort last**, in both
directions. Paginated endpoints sort server-side (`sort`/`order` query parameters, see the
[JSON API reference](../reference/api.md)); fully loaded lists sort in the browser. Times in
the **Plans** view are chosen from the toolbar selector instead of a header.

**Console login**: the default is a single deployment token (`BACMAP_WEB_TOKEN` +
`BACMAP_WEB_AUTH=cookie`, stored in `$BACMAP_HOME/web.env`, 0600). The login page is a split
editorial showcase (brand statement and orbital motif) beside a focused access card, collapsing
to a compact banner on narrow screens. For a shared workstation set
`BACMAP_WEB_AUTH=accounts`, create the first administrator locally with
`bacmap user create <name> --role admin`, then log in at `/console/login` with username/password.
See [Multi-user accounts](../concepts/accounts.md) for roles and data visibility. Without a token,
auth stays disabled on loopback; in `bearer` mode the login page explains that browsers must switch
to cookie mode. The legacy server-rendered `/login` page is kept as a fallback/explanation page.

```bash
bacmap start web                            # 127.0.0.1:8800 by default
bacmap start web --host 127.0.0.1 --port 8800

# Rebuild the console after frontend changes (development only)
pixi run -e web web-install
pixi run -e web web-build
```

Console routes:

| Route | Purpose |
|---|---|
| `/console/` | dashboard: observatory hero (live task dial and telemetry), database overview, tasks (KPIs, 7-day trend, status, approvals), then species-first typing stats |
| `/console/tasks` | task list, filters and submit drawer; failed tasks show a one-line failure reason under the current step (in the status cell on mobile) |
| `/console/tasks/{id}` | task detail, event timeline, approval card, cancel; a 「概要」 card on the right summarizes state/type/duration/submitter/plan/run record; failed tasks get a 「失败原因」 callout at the top (one-line reason + collapsible full error output) |
| `/console/plans`, `/console/plans/{id}` | agent-proposed plans, full parameters, confirm/reject |
| `/console/chat` | Full-page AI assistant (session list + workspace); the top-right 「AI 助手」 button opens the same workspace as a drawer: drag to resize 360–720px (width remembered), `Esc` closes, full-screen sheet on narrow viewports, and it only pushes the page at ≥1740px (otherwise it floats above it) |
| `/console/specimens`, `/console/specimens/{id}` | specimens, their isolates and libraries; an inline form links unassigned isolates/datasets to a specimen; the detail page can delete a specimen (empty by default, or unlink its isolates first — isolates/data are kept) |
| `/console/isolates`, `/console/isolates/{id}` | isolate entities, specimen link and libraries; the detail page can delete an empty isolate (linked data blocks deletion) |
| `/console/samples`, `/console/samples/{id}` | libraries (sequencing data): the list shows species, genome size, contig count and GC per library; every column header sorts (sorting/filtering/paging are all server-side); optional columns that are empty across the current page are auto-hidden with a one-line note and a one-click restore; the detail page adds per-library results/annotation, a visual assembly-QC panel (QUAST KPIs, contig length/GC distributions, Nx curve) and a “full report” tab that embeds the report, with new-tab/download shortcuts |
| `/console/runs`, `/console/runs/{id}` | immutable run records and source comparison; list/detail can purge physical artifacts (admin only; record and GOM are kept; latest/active runs are refused) |
| `/console/records` | metadata, lab result, knowledge import/approval forms; metadata is a field-by-field editor (Chinese-labelled dropdown + quick-add chips) — dates must be YYYY-MM-DD, age an integer 0–150, phone digits and `+ - ( )` only, with inline errors blocking submit |
| `/console/gom`, `/console/gom/{id}` | GOM objects, immutable versions and payload |
| `/console/baselines` | local epidemiological feature library (ADR-19): KPIs (current version, releases, included strains, pending candidates), pending curate candidates awaiting signature, release history table, version detail (`?version=N`: the same candidate panel as preview/approval plus the pathogen × year × region × source snapshot) and **Build new version**, which opens the submission drawer on this page with `curate` preselected; `?new=<pathogen>` deep-links the same (admin/analyst/researcher) |
| `/console/research` | research sessions and Study/Cohort/Plan/Claim overview |
| `/console/research/sessions/{id}` | research statistics, figure, artifacts and ledger |
| `/console/research/studies/{id}` | Study, cohorts, plans and claims (read-only) |
| `/console/research/worklist` | research worklist (claims/plans/hotspots/imports/tasks) |
| `/console/research/references` | local reference library, BibTeX/RIS import and export |
| `/console/research/hotspots` | research hotspots and unread match counts |
| `/console/research/claims/{id}` | Claim evidence (report/session, edges, ledger, review) |
| `/console/research/hotspots/{id}` | queryers, preview, incremental matches and promote-to-Study |
| `/console/overview` | system overview (versions, paths, policy, sandbox) |
| `/console/search` | unified search: specimens (background), isolates (wet-lab metadata) and libraries (analysis results) |
| `/console/admin/databases` | database management (admin): three tabs — gspec (generic virulence/AMR/plasmid panels and species-specific databases), gside (concrete default/named databases) and gmlst (MLST/cgMLST schemes); uninstalled items have Install/Download buttons and installed/ready/downloaded items have Update buttons (background tool command, page polls every 4s, manual CLI installs also update); saves to `$BACMAP_HOME/config/tool_selection.yaml` |
| `/console/admin/users` | user management (admin) |
| `/research` | advanced research tooling (phylogenetics, logistic, object writes; Jinja) |
| `/samples/{id}/report` | standalone report page with sticky section navigation and “back to console”; `?download=1` for attachment, `?theme=<id>` for a built-in or installed report theme (falls back to the console theme cookie; `?embed=1` hides the standalone back links for the console tab) |
| `/api/v1/*` | JSON API (see [HTTP API reference](../reference/api.md)) |

Command palette: press `Ctrl/⌘K` anywhere (or `/` when focus is not in an input) to open the
“search or jump” palette; the topbar search button and the mobile search icon open it too.
Results are grouped into pages, sequencing data, specimens/isolates and tasks (↑/↓ to move,
Enter to open, Esc to close, hover selects); with an empty query it shows recently visited
pages, and the last item is always “search this in the search page”.

List pages (libraries, isolates, specimens) auto-hide optional columns that are empty across
the current page, with a one-line note above the table and a 「显示」 button to bring them back;
the library column choice persists in the browser, while isolate/specimen expansion is
session-only.

Console static assets: `/console/assets/*` are content-hashed and cached as `immutable`; the SPA shell (`/console/`, `index.html`, `theme-init.js`) revalidates on every load (`no-cache`), so an upgrade never serves an old shell pointing at deleted chunks. Legacy paths (`/tasks`, `/specimens`, `/isolates`, `/imports`, `/species`, `/chat`, `/admin/users`, `/admin/databases`, …) 307-redirect to `/console/...`.

The sample detail page has two tabs: **details** and **full report**. The report tab embeds the
same standalone HTML in a same-origin iframe; “open in new tab” and “download HTML” remain
available. Opened on its own, the report ships a sticky section navigation (mobile: a collapsible
TOC), anchor links and a “back to console” entry; in embed mode those back links are hidden.
Reports generated by the old template (without the `bacmap-report` version marker) are re-rendered
on first access.

The report includes KPI summary cards, AMR class distribution and high-confidence gene bars,
VFDB virulence genes, plasmid replicons, Bakta/eggNOG annotation and COG categories when
available, a circular VPAI structure map for *V. parahaemolyticus*, and collapsible full gene tables.
**AI interpretation**: an external harness/analyst reads the summary, produces
`interpretation_text`, and calls `bio_verify_result` with it; the NLI Reflector checks factual
consistency and persists the text, so the report shows “AI interpretation & NLI self-check”
(passed or needs human review). Without an LLM the report contains deterministic results only.
Data list pages (tasks, runs, GOM, specimens, isolates, records, search) share the same
server-side pagination controls (page size, page x/y, total). The records page lists all record
tasks with paging instead of only the latest ten. The sequencing-data list also uses
server-side pagination and sorting (`sort`/`order` parameters, missing values sort last).

Strain counts use two explicit measures: **analyzed strains** is `strains.total` from
`strain_genotype_index` (the source of the species/typing breakdown), while **registered
strains** is `strains.registered` (the `isolates` table). A registered sample only enters
the typing stats after an analyze run has produced and ingested a final summary; run
`bacmap results reindex` to backfill historical summaries.

The dashboard degrades gracefully when `/api/v1/stats` fails: tasks still load and database
statistics show an unavailable message instead of zeroes.

The SPA polls `/api/v1/tasks/{id}` every two seconds while a task is non-terminal. All assets
(CSS, JS, icons, favicon) are local; no CDN or webfont is used (offline-friendly).

For `curate` tasks the detail page shows the candidate list in the main column, right before the approval-signature card
(v1.10.101; data from `GET /api/v1/tasks/{id}/baseline-candidate`, the same view as the pre-submit
preview): what you check before signing is exactly the candidate the release gate hash-bound. The
candidate is frozen — editing metadata here does not change this release; submit a new `curate`.

The **特征库** page (`/console/baselines`, v1.10.102, 证据链 group, admin/analyst/researcher) is the
home of the released feature library: KPIs (current version, number of releases, included strains,
pending candidates), the curate tasks that are building or awaiting signature (with a “go sign”
link), the release history (version, published at, created by, included/excluded, scope, parent,
source task) and a version detail that reuses the candidate panel plus the pathogen × year × region
× source snapshot. **Build new version** opens the submission drawer *on this page* with `curate`
preselected; `?new=<pathogen>` deep-links the same and `?version=N` a release. The approval
`signature` is never shown — only who published.

### Submitting a task

The form accepts **registered dataset IDs**, separated by ASCII commas or newlines:

```text
SAM-TYP-001, SAM-TYP-002
```

Paths and natural-language requests are rejected. In the drawer `curate` is a three-step
**scope → preview → submit** flow (v1.10.101):

1. **Scope**: the pathogen combobox lists only species with local analysis results (from
   `/api/v1/species`, with sample and isolate counts; `Unknown` is omitted) and writes the choice
   into `scope.pathogen`; the collapsed “Advanced scope JSON” area still accepts the full scope:

   ```json
   {"pathogen": "Salmonella", "strains": ["HZCPE-01"], "representative_dataset": {"HZCPE-01": "SAM-0012"}}
   ```

2. **Preview**: “Next: preview candidate” calls `POST /api/v1/curate/preview` (read-only compute; no
   task is created), the drawer widens and shows the candidate panel: funnel KPIs (scanned /
   included / excluded / superseded), the release-gate verdict and problems, and three tabs
   (included / excluded / representative runs). Excluded rows filter by reason (metadata / other);
   rows failing `metadata_ok` can be **fixed inline** (missing isolation date / province or city /
   sample source) through the existing `/wetlab/isolates/{id}/metadata` record task (merged, other
   fields untouched), after which the preview refreshes automatically; isolates with several
   candidate datasets get an inline switch (written back to `representative_dataset`).
3. **Submit**: when nothing can be included (`empty_candidate`) “Submit curate” is disabled with a
   hint to fix metadata first; otherwise the task is submitted and the stored candidate waits for
   approval (the release gate is evaluated again in the task layer).

`scope.pathogen` matching ignores case and underscore/space differences (the combobox writes
`Vibrio parahaemolyticus`, results carry `Vibrio_parahaemolyticus`); a legacy genus-only verdict
(`Salmonella`) is also matched by `Salmonella enterica` — the candidate is deliberately widened and
the approver checks the recorded species.

Enter values from the **`sample` column** of
`$BACMAP_HOME/workflows/bacmap/config/samples.tsv` (the dataset/library ID, not the `isolate`
column or a file path), separated by ASCII commas or newlines. Use a plan (from an agent) for
`mine`/`write`; the form deliberately exposes only `analyze` and `curate`. Directory input
(`fasta_dir` / `fastq_dir`) is not available in the Web drawer; register it via CLI, MCP or a plan.
The drawer follows the AI assistant right-dock style: a square, full-window-height pane (no
rounded corners; it covers the top bar because task submission needs no visible toolbar); task
type, data source and screening databases are button groups/chips, and explanatory notes live in
element hover tooltips instead of inline paragraphs. The screening-database chips list only
locally installed gspec panel databases; uninstalled databases stay hidden (install them from
**Database management** first), and administrator defaults are filtered to installed databases.
For `analyze`, the **鉴定与验证** section adds four compact selects — species mode
(`marker`/`ani`/`mash`/`sourmash`/`gtdbtk`/`all`), escalation on/off, escalation maximum, and
CheckM2 + GTDB-Tk validation on/off. Every select defaults to **部署默认**, meaning the option is
omitted from `POST /api/v1/tasks` and the deployed workflow config applies; only explicit changes
are sent as `species_mode`, `species_escalation`, `species_mode_max` and `taxonomy_validation`.

#### Register new sequencing data with an XLSX sheet

The Tasks page has `XLSX 模板` / `下载 XLSX 模板` buttons (served by
`GET /api/v1/sample-sheet/template.xlsx`). Fill the `samples` sheet with the `samples.tsv`
column names (`sample`, `species`, `R1`, `R2`, `longread`, `assembly`, `isolate`, `platform`,
`specimen`), then choose the workbook in the `提交任务` drawer. The drawer uploads it to
`POST /api/v1/sample-sheet/import` (multipart `file`, optional `panel_databases`) and creates
an `analyze` task; its sample IDs and panel choices come from the upload.

- `sample` is the library ID (`A-Z a-z 0-9 . _ -`, at most 128 characters; not `.`/`..`) and
  must be unique within the workbook.
- `species` accepts a 3-letter code or a gside label/name, or blank (`UNK`). Codes follow
  "genus initial + first two species letters" (single-token genus = genus first 3 letters):
  genus-level `SAL` (Salmonella) and `SHI` (Shigella); species-level `SEN` (S. enterica),
  `SBO` (S. bongori), `SDY`/`SFL`/`SBY`/`SSO` (S. dysenteriae/flexneri/boydii/sonnei; `SBY`
  resolves the `SBO` collision with S. bongori), plus `ECO`, `VPA`, …. Current gside labels
  `Salmonella_enterica`/`Salmonella_bongori`/`Shigella_flexneri` resolve to `SEN`/`SBO`/`SFL`.
- Give paired `R1`+`R2`, `longread`, or `assembly` (at least one; `R1` and `R2` must be
  paired). Paths may be absolute (recommended) or relative to `$BACMAP_HOME` and must exist
  on this machine.
- `isolate` defaults to `sample`, `platform` defaults to `unknown`, and `specimen` is optional.
- Limits: 5 MB and 1000 data rows; unknown columns are ignored, and common English/Chinese
  header aliases (`测序数据ID`, `物种`, `组装文件`, …) are normalised.

Uploading stores the workbook and parsed rows under
`$BACMAP_HOME/uploads/sample_sheets/<id>/` but does **not** write `samples.tsv`. The created
`analyze` task merges the rows in its first workflow step (`_step_register_inputs`) using the
same idempotent collision rules as directory registration, then runs the standard pipeline.
Existing rows are reused when paths/content match and may gain a previously empty modality;
changing an already registered file is rejected. With `BACMAP_WEB_AUTH=accounts`, a `user`
principal may only reference existing libraries, isolates and specimens owned by that user.

### Approval

When a task reaches `awaiting_approval`, the detail page shows an approval card. The approver name,
decision and signature are recorded in the `approvals` table and emitted as an event. Signing is one
of the human-only actions; agents cannot do it.

## 2. CLI

```bash
bacmap --version
bacmap overview [--json]
bacmap doctor [--json]
bacmap task list|show|submit|approve|cancel
bacmap plan list|show|confirm|reject
bacmap record metadata|lab|knowledge-import|knowledge-approve
bacmap run list|show|compare
bacmap gom list|show
bacmap isolate list|show
bacmap sample ls|show
bacmap search [--query ...] [--serotype ...] [--st ...] [--gene ...]
bacmap results migrate [--dry-run]
bacmap events prune --days N
bacmap backup --out FILE [--with-results]
bacmap restore --from FILE [--force]
bacmap start mcp     # MCP server
bacmap start web     # Web console
bacmap start tui     # task console
bacmap start console  # numbered menu
```

Query commands accept `--json`; task/plan IDs accept unique prefixes, so the 12 characters shown by
`task list` work directly.

### Submit and follow an analysis

```bash
bacmap task submit --type analyze --samples SAM-TYP-001
# => task_id

bacmap task list
bacmap task show 3f9c2a1b
bacmap task show 3f9c2a1b --json | jq .state
```

Register a directory instead of hand-editing samples.tsv:

```bash
bacmap task submit --type analyze --fasta-dir /data/genomes
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN
```

### Curate the local baseline

```bash
bacmap task submit --type curate --scope '{"pathogen":"Salmonella"}'
bacmap task show <task_id>          # ends in awaiting_approval
bacmap task approve <task_id> \
  --approver "Jane Doe" --decision approve --signature "jd-2026-10-30"
```

### Confirm an agent plan

```bash
bacmap plan list
bacmap plan show <plan_id>                 # full tasks, hash, input fingerprints
bacmap plan confirm <plan_id> --version 1 --hash <first 12+ chars>
bacmap plan reject <plan_id> --version 1 --reason "wrong sample"
```

If `--hash` is omitted, `plan confirm` prints the plan and asks interactively; scripts should pass
the hash explicitly.

### Records

```bash
bacmap record metadata --strain-id HZCPE-01 \
  --field isolation_date=2026-10-12 --field province=Guangdong --field sample_source=food
bacmap record lab --strain-id HZCPE-01 --category mic \
  --test-name meropenem --result 0.25 --unit mg/L --interpretation S
bacmap record knowledge-import --title "O3:K6 outbreak" --identifier PMID:12345678
bacmap record knowledge-approve 7
```

Each command submits a `record` task; check it with `bacmap task show`.

### Exit codes and JSON

- `0` success, `1` check failed / operation failed, `2` argument error (argparse).
- `--json` prints one JSON document; diagnostics go to stderr.
- `bacmap doctor` exits `1` only when a check has status `fail`.

## 3. TUI task console

```bash
bacmap start tui
```

The TUI is a dashboard plus explicit operations; there is **no chat**.

| Key | Action |
|---|---|
| `Enter` | run the current slash command |
| `Esc` | cancel a pending approval / focus the input |
| `Ctrl+B` | toggle the sidebar |
| `Ctrl+R` | refresh |
| `Ctrl+L` | clear the log |
| `Ctrl+Y` | confirm a pending signature |
| `Ctrl+G` then `i/l/s/m/t/a/h/q` | focus input / tasks / samples / endpoint / theme / approve / help / quit |

Slash commands:

```text
/help
/clear
/tasks
/samples
/search <keyword>
/model
/result <sample>
/approve <task-id> [signature]
/analyze <sample>
/curate [scope-json]
/quit
```

`/approve` performs a two-step confirmation: the hint bar shows the task and signature; `Ctrl+Y`
submits, `Esc` cancels.

## 4. Interactive console

```bash
bacmap start console
```

A numbered menu for users who prefer prompts over subcommands. It uses the same engine and gates;
it is not a separate implementation.

## 5. JSON API (`/api/v1`)

The Web server also exposes a versioned JSON API under the same authentication. It is a **trusted
operator surface**: whoever holds the Web token can approve and confirm. Never give that token to an
external harness — harnesses use MCP.

```bash
TOKEN=...                         # BACMAP_WEB_TOKEN
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/tasks | jq .

curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"version":1,"plan_hash":"c1d2e3f4a5b6...","confirmer":"jane"}' \
  http://127.0.0.1:8800/api/v1/plans/<plan_id>/confirm
```

Full endpoint and error reference: [HTTP API](../reference/api.md).

## 6. Remote access and authentication

`bacmap start web` binds to `127.0.0.1` by default. For remote access, use an SSH tunnel:

```bash
ssh -L 8800:127.0.0.1:8800 user@workstation
# then open http://127.0.0.1:8800 locally
```

To run the console in the background (survives the terminal), use daemon mode:

### Embedding a local agent chat (DSH / Hermes / opencode)

Instead of keeping bacmap and your agent harness in two windows, embed the
harness's own web UI as a console sidebar page (loopback only, ADR-16 — cloud
frontends cannot be embedded):

```toml
# config.toml
[[web.agent_embed]]
name = "DSH"
url = "http://127.0.0.1:3080/?token=<dsh-browser-trust-token>"

[[web.agent_embed]]
name = "Hermes"
url = "http://127.0.0.1:56791"      # hermes dashboard

[[web.agent_embed]]
name = "opencode"
url = "http://127.0.0.1:49374"      # opencode serve
```

Restart `bacmap start web` — a "智能体对话" sidebar group appears with one
page per entry (`/agent/<n>`). URLs must be http/https loopback addresses
(`127.0.0.1`/`localhost`/`::1`) without embedded credentials — invalid
entries are rejected at config load; a valid entry's
`scheme://host[:port]` origin (no path or query string, so tokens never
leak into response headers) is added to the web CSP `frame-src` allowlist
automatically, while non-loopback entries are skipped. Verified against
DSH (needs its browser-trust token in the URL), the Hermes dashboard and
`opencode serve`. Pi is TUI-only (no web UI to embed).

```bash
bacmap start web -D            # or --daemon
# PID file: $BACMAP_HOME/web.pid · log: $BACMAP_HOME/web.log
bacmap stop                    # graceful stop (SIGTERM, SIGKILL after --timeout)
bacmap restart                 # stop + start again with the last options
```

Starting again while a live daemon is running is refused (stale PID files are ignored).
`bacmap restart` reuses the host/port/token-env recorded at the last daemon start; pass
`--host`/`--port`/`--token-env` to override.

If you bind a non-loopback address, bacmap refuses to start without a token:

```bash
export BACMAP_WEB_TOKEN="$(openssl rand -hex 24)"
bacmap start web --host 0.0.0.0 --port 8800
```

The console only answers requests whose `Host` is a loopback name, the bind address (the
machine's hostname for `0.0.0.0`/`::`) or a name in `BACMAP_WEB_ALLOWED_HOSTS`
(comma-separated); anything else gets `400`. Add the LAN IP or DNS name you browse to, or the
name a reverse proxy forwards:

```bash
export BACMAP_WEB_ALLOWED_HOSTS=192.168.1.20,bacmap.lab.example
```

Three auth modes:

- `bearer` (default): API clients send `Authorization: Bearer <token>`; browsers cannot set this
  header, so the HTML console returns a short 401 explanation (use an SSH tunnel).
- `cookie`: set `BACMAP_WEB_AUTH=cookie`; log in at `/login`; the session cookie is signed and
  `HttpOnly`, and every state-changing POST needs a CSRF token. Add
  `BACMAP_WEB_COOKIE_SECURE=1` behind TLS.
- `accounts`: set `BACMAP_WEB_AUTH=accounts`; local accounts with admin/researcher/analyst/user roles.
  A `user` only sees data it submitted or owns. Create the first administrator with
  `bacmap user create`.

The MCP HTTP transport is separate: it always requires `BACMAP_MCP_TOKEN` (or `--token-env`) and is
covered in [Agents & plans](agent-plans.md).
