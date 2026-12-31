**English** | [简体中文](README.zh-CN.md)

# bacmap

A local pathogen-genomics workstation: deterministic analysis, a durable task engine with gates and
an immutable evidence chain, and an MCP server for external AI agents. Data stays on the machine.

Frozen design: [docs/concepts/frozen-design.md](docs/concepts/frozen-design.md) (English reference;
the [Chinese version](docs/concepts/frozen-design.zh.md) is authoritative, revision **v1.10.100**).
Program version: **0.1.13**.

## Operating in natural language (the intended entry point)

bacmap **has no built-in chat window by default**: the conversation happens in an external agent (Hermes, Pi,
DeepSeek Harness or any MCP client), while bacmap exposes tools, plans and evidence over MCP.
Optionally, `[web.chat] mode = "builtin"` enables a native AG-UI chat inside the Web console
(drawer on any page plus a full `/chat` page, per-user isolated sessions, inline plan
confirmation cards) — no iframe, no external assets; see
[Agents & plans](docs/guide/agent-plans.md). The
minimal sequence is five steps:

1. install and check the environment: `pixi install && pixi shell && bacmap doctor`;
2. configure that agent to start `bacmap start mcp` (config snippets are in
   [Agents & plans](docs/guide/agent-plans.md));
3. state the goal and an **absolute path** in the chat, for example:
   > Analyse the eight *V. parahaemolyticus* read sets in `/data/run42` with the standard pipeline.
4. the agent returns a **plan** (parameters, version, hash and a confirmation link). Only **you**
   can confirm it: open the Web link, approve the local dialog, or run
   `bacmap plan confirm` in a terminal;
5. after confirmation, keep asking in natural language:
   > Where is the run? When it finishes, summarise serotype and AMR, and list the samples I need
   > to review.

For the complete dialogue walkthrough see the [tutorial](docs/getting-started/tutorial.md). If you
came looking for “commands to memorise first”, that is not the intended path; the CLI is the
fallback and operations surface.


## What it does

- **Deterministic pipeline** — Snakemake 9 runs QC → assembly → QUAST assembly QC →
  Bakta annotation → eggNOG-mapper functional classification → species → typing/AMR → report.
  Short reads assemble with shovill, ONT/PacBio long reads with flye (`--nano-hq`/`--pacbio-hifi`),
  and hybrid input with unicycler. Species identification, gene screening/serotyping and
  MLST/cgMLST are delegated to
  [gside](https://github.com/indexofire/gside), `gspec` and `gmlst` (ADR-20).
- **Five task types** — `analyze`, `curate`, `mine`, `write`, `record`. Every write goes through the
  task layer; open-path scripts/drafts require a human-confirmed plan.
- **Durable execution** — DBOS workflows checkpoint every step, so a crash resumes from the last
  completed step; Snakemake resumes from `.snakemake`.
- **Gates + human sign-off** — analysis claims, baseline release, mining and citation gates; agents
  can propose, humans confirm plans and sign releases.
- **Immutable evidence** — run-scoped results, `runs.sqlite` records, manifests with hashes/tool
  versions/seeds, and versioned GOM objects.
- **MCP-only agent access** — 16 read/compute registry tools plus plan/task/record tools, filtered by a fixed
  `cloud` (default) or `local-trusted` data-class profile. Optional gaxis upstream exposes
  `bacmap_chart_*` figure tools when configured. No built-in chat (ADR-21).
- **Interfaces** — Vue 3 console at `/console/` (**FOLIO** editorial research journal default
  light theme and **FOLIO NIGHT** dark theme with self-hosted OFL Latin/mono typography, front-page
  dashboard, split manifesto login, drafting-paper pipeline/DAG canvases, plus admin-installed
  third-party themes, charts, approvals, Ctrl/⌘K command palette), CLI, TUI, JSON API `/api/v1`,
  MCP (stdio /
  Streamable HTTP). The Tasks page can download an XLSX sequencing-data registration template
  (`sample/species/R1/R2/longread/assembly/isolate/platform/specimen`) and upload the filled
  workbook to create an `analyze` task; registration still runs inside the task's first workflow
  step. Species codes are 3-letter: genus `SAL` (Salmonella)/`SHI` (Shigella); species `SEN`
  (Salmonella enterica), `SBO` (Salmonella bongori), `SDY`/`SFL`/`SBY`/`SSO` (Shigella
  dysenteriae/flexneri/boydii/sonnei; `SBY` avoids the `SBO` collision with S. bongori). Current
  gside `Salmonella_enterica`/`Shigella_flexneri` labels resolve to `SEN`/`SFL`. The task
  submission drawer follows the AI assistant square right-dock style with button-group controls
  and hover-only hints. `curate` in the drawer is a scope → preview → submit flow: a pathogen
  combobox, a read-only candidate preview (`POST /api/v1/curate/preview`) with funnel KPIs, exclusion
  reasons, inline metadata fixing and representative-run switching, and submission blocked while
  nothing can be included; the task detail page shows the same frozen candidate in the main column, right before the approval-signature card. The **特征库** page (`/console/baselines`) lists released feature-library versions (KPIs, pending candidates, history, per-version candidate panel + aggregate snapshot) and starts a new build in place; `bacmap baseline list|show` is the CLI counterpart. Neither ever shows the approval signature.
- **Personal mode or local accounts** — `BACMAP_WEB_AUTH=personal` uses a one-time access
  key (`bacmap personal init`) for a single-user full-feature workstation; `accounts` adds
  admin/researcher/analyst/user roles where a `user` only sees tasks, plans and data it submitted
  or owns, `researcher` adds research hotspots and data mining, and data deletion is admin-only;
  edits/deletes/creates go through the same review queue. Single-token mode remains the default.
  See [accounts](docs/concepts/accounts.md).
- **Research hotspots** — a hotspot owns one or more controlled-DSL queryers; new analyses
  re-evaluate only the affected strains, append deduplicated matches and surface unread
  counts, and a match set can be promoted to a Study + Cohort. Natural-language questions
  are translated to the DSL by the LLM layer and re-validated server-side; no arbitrary SQL.
  See [research hotspots](docs/guide/research-workbench.md#research-hotspots-and-queryers-v11075).
- **gvixb integration** — result-launched linear assemblies, annotated Bakta/eggNOG circles,
  SNP phylogenies and original gmlst MSTs from the console's sample, run and GOM pages, with
  local assets and run-scoped reads.

## Quick start

```bash
curl -fsSL https://bacmap.dev/install.sh | bash   # interactive: en/zh, workstation | lab | headless
```

Prefer to wire it yourself:

```bash
git clone <repo> bacmap && cd bacmap
pixi install            # runtime environment (Python 3.12 + bioinformatics tools)
pixi shell
bacmap --version        # 0.1.13
bacmap config init      # optional: create config from config.example.toml
bacmap doctor           # health check
bacmap start web        # http://127.0.0.1:8800/console/
bacmap start web -D      # daemon mode (pid/log in $BACMAP_HOME)
bacmap stop               # stop the daemon
bacmap restart            # restart with the last options
```

Optional tools stay out of the default environment: `pixi run -e recomb ...` provides Gubbins,
and `pixi install -e taxonomy` / `pixi run -e taxonomy gside validate ...` provides CheckM2 +
GTDB-Tk validation in an isolated environment. The interactive installer asks whether to install
it and prints database download commands when selected. Species identification can be requested per
analyze task in any `marker`/`ani`/`mash`/`sourmash`/`gtdbtk`/`all` mode (with optional escalation),
and `--taxonomy-validation` adds the CheckM2 + GTDB-Tk summary; omitted options follow the deployed
workflow config. See [Installation](docs/getting-started/installation.md#5-reference-databases) and
[Tasks & gates](docs/guide/tasks.md#species-identification-and-assembly-validation).

The console accepts only loopback/bind-address `Host` headers (DNS-rebinding protection); add
LAN or reverse-proxy names via `BACMAP_WEB_ALLOWED_HOSTS`.

First analysis:

```bash
bacmap task submit --type analyze --samples SAM-TYP-001
bacmap task list
bacmap task show <task_id>
```

Agent flow:

```bash
bacmap start mcp --profile local-trusted     # or plain `bacmap start mcp` for cloud
bacmap plan list
bacmap plan show <plan_id>
bacmap plan confirm <plan_id> --version 1 --hash <first-12-chars>
```

## Documentation

Full bilingual site: <https://indexofire.github.io/bacmap/> (Chinese: `/zh/`).

| Start | Read |
|---|---|
| Install and verify | [Getting started](docs/getting-started/installation.md) |
| Configure endpoints, samples, MCP | [Configuration](docs/getting-started/configuration.md) |
| Agent-driven walkthrough | [Tutorial](docs/getting-started/tutorial.md) |
| CLI / Web / TUI / API | [Interfaces](docs/guide/interfaces.md) |
| Task types and gates | [Tasks & gates](docs/guide/tasks.md) |
| Identity, samples, records | [Data & identity](docs/guide/data.md) |
| Hermes / Pi / DSH + plans | [Agents & plans](docs/guide/agent-plans.md) |
| Results, runs, GOM | [Results & evidence](docs/guide/results.md) |
| 3D visualization | [gvixb](docs/guide/visualization.md) |
| Research Workbench (P1) | [Research Workbench](docs/guide/research-workbench.md) |
| Architecture and DBOS | [Concepts](docs/concepts/index.md) |
| Backup, upgrades, troubleshooting | [Operations](docs/operations/index.md) |
| Exact CLI/MCP/API/config/tools | [Reference](docs/reference/index.md) |

## Development

```bash
pixi install -e dev
pixi run -e dev test        # pytest (current baseline: 3603 passed)
pixi run -e dev lint        # ruff
pixi run -e dev typecheck   # mypy
pixi run -e dev contracts   # import-linter (6 contracts)
pixi run -e dev docs-build  # mkdocs, both languages
```

> Always use `-e dev` for pytest/ruff; the default environment has runtime dependencies only.

Dependency direction and contribution rules: [Development](docs/development/index.md) and
[AGENTS.md](AGENTS.md).

## License

See [LICENSE](LICENSE).
