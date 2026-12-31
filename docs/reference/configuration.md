# Configuration reference

Configuration is **environment variables + one TOML file** (not YAML), plus an optional YAML
overlay for per-tool reference selection (§13). Data paths are never derived from the source tree
(ADR-03). Missing configuration means built-in defaults.

Template: [`config.example.toml`](https://github.com/indexofire/bacmap/blob/main/config.example.toml)
in the repository root, or run:

```bash
bacmap config init           # write $BACMAP_HOME/config.toml
bacmap config init --user    # write ~/.config/bacmap/config.toml
bacmap config init --project # write ./config.toml (gitignored in source checkouts)
bacmap config path           # show the file actually used
```

Resolution order:

1. a file explicitly named by `BACMAP_CONFIG`;
2. `$BACMAP_HOME/config.toml` (the existing single-machine form remains compatible);
3. `$XDG_CONFIG_HOME/bacmap/config.toml`, defaulting to `~/.config/bacmap/config.toml`;
4. built-in defaults when none exists.

A project-local `config.toml` is **not** discovered automatically; this is intentional (ADR-03).
After copying the template into a source checkout, export:

```bash
export BACMAP_CONFIG="$PWD/config.toml"
```

## 1. Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `BACMAP_HOME` | `~/.local/share/bacmap` | data root |
| `BACMAP_CONFIG` | see resolution order | explicit config-file path; useful for project-local overrides |
| `BACMAP_DATA_DIR` | `$BACMAP_HOME/data` | metadata/reference databases |
| `BACMAP_DB_PATH` | `$DATA_DIR/bacmap.sqlite` | strain metadata + lab results |
| `BACMAP_GOM_DB` | `$BACMAP_HOME/gom.sqlite` | GOM, datasets, strain index |
| `BACMAP_RUNS_DB` | `$BACMAP_HOME/runs.sqlite` | run records |
| `BACMAP_RESULTS_DIR` | `$BACMAP_HOME/results` | results |
| `BACMAP_WORKFLOWS_DIR` | `$BACMAP_HOME/workflows` | deployed workflows |
| `BACMAP_WORKFLOW_STATE_DIR` | `$BACMAP_HOME/workflow_state` | Snakemake state/logs |
| `BACMAP_REFS_DIR` | `$BACMAP_HOME/refs` | external DBs + manifest |
| `BACMAP_ENV_LOCK` | `$BACMAP_HOME/pixi.lock` | env lock hashed into run records |
| `BACMAP_WEB_URL` | `http://127.0.0.1:8800` | base for plan `confirm_url` |
| `BACMAP_TASK_NOTIFIER` | `1` | `0` disables periodic task notifications |
| `BACMAP_TASK_PROGRESS_INTERVAL_S` | `600` | periodic progress interval |
| `BACMAP_NOTIFY_ALLOWED_HOSTS` | — | extra callback hosts (loopback always allowed) |
| `BACMAP_MCP_TOKEN` | — | bearer token for MCP HTTP |
| `BACMAP_WEB_TOKEN` | — | bearer token for Web/API |
| `BACMAP_WEB_AUTH` | `bearer` | `bearer`, `cookie`, `personal` (access key), or `accounts` (local accounts with admin/researcher/analyst/user roles) |
| `BACMAP_WEB_SECRET` | derived from token | HMAC key for legacy cookie mode (accounts mode uses server-side random sessions) |
| `BACMAP_WEB_COOKIE_SECURE` | off | `1` adds `Secure` to cookies |
| `BACMAP_WEB_ALLOWED_HOSTS` | — | extra comma-separated `Host` names the Web console accepts (reverse proxy / LAN DNS name); loopback names and the bind address are always allowed; `*` disables the check only when Web auth is enabled |
| `BACMAP_LANG` | — | CLI display language override (`en`/`zh`); takes precedence over `[ui].language` |
| `BACMAP_TOOL_SELECTION` | — | explicit `tool_selection.yaml` overlay path (§13) |
| `BACMAP_DB_SELECTION` | — | legacy gspec-only overlay path (translated to `tool_selection.yaml`) |
| `BACMAP_LITERATURE_ONLINE` | off | opt-in DOI/PMID metadata lookup (Crossref/PubMed/Europe PMC); only the identifier leaves the host (D0/D1); default off |
| `BACMAP_RESEARCH_PROFILE` | `research` | default governance profile for Research Workbench (`open-test`/`research`/`publication`) |
| `BACMAP_DEBUG` | off | **development only**: explicit override of `[debug].enabled`; `1` enables, `0` disables. Disables Web auth/CSRF, plan confirmation, task approvals, gates, MCP Profile limits, Research claim/publication gates and sandbox fallback. D3/D4→cloud remains blocked by default; only with `BACMAP_DEBUG_ALLOW_CLOUD_D4=1` may cloud be configured up to D4. |
| `BACMAP_DEBUG_ALLOW_CLOUD_D4` | off | **dangerous debug switch**: effective only when `BACMAP_DEBUG` is on; allows `agent.llm` and MCP `cloud` Profiles to receive D3/D4; `local-trusted` is unaffected. Off by default, environment-only (never config.toml). Egress cannot be recalled. |
| `BACMAP_BENCHMARK_DATA` | — | local public-data snapshot for research benchmarks; may be a dataset dir or a parent containing `bvbrc_kpn_meropenem`/`osf_n78q3` |
| `BACMAP_ALLOW_UNSANDBOXED` | off | `1` allows direct execution (dev only) |
| `CHECKM2_DB` / `CHECKM2DB` | — | CheckM2 database directory; both names are accepted by preflight/validation and synced as aliases (gside validate reads `CHECKM2DB`; preflight prefers `CHECKM2DB` when both are set) |
| `GTDBTK_DATA_PATH` / `GTDBDB` | — | GTDB-Tk reference data directory; either alias is accepted and synced (gside reads `GTDBTK_DATA_PATH`, then `GTDBDB`) |
| `BACMAP_TAXONOMY_BIN` | — | explicit `bin` directory of the isolated `taxonomy` environment; otherwise a sibling `.pixi/envs/taxonomy/bin` or `~/.pixi`/`~/.bacmap` fallback is detected |
| `BACMAP_GTDBTK_NCBI_METADATA` | — | GTDB `bac120_metadata.tsv.gz` path for gtdbtk/all NCBI translation (default `$BACMAP_HOME/refs/gside/bac120_metadata.tsv.gz`); required when the species mode/escalation can invoke `gtdbtk`/`all`; supplies full NCBI lineage and `ncbi_species` (preferred by bacmap; gside also converts GTDB species to NCBI by default) |
| `BACMAP_SPECIES_ESCALATION` / `BACMAP_TAXONOMY_VALIDATION` | — | runtime `1`/`0` boolean overrides injected by the task engine per analyze task; normally set via task options or workflow config |

`--home` overrides `BACMAP_HOME` per command. `--token-env` changes the env var name for the Web/MCP
token.

## 2. `config.toml` overview

```toml
[llm.data_policy]
cloud_max_data_class = "D1"
ai_max_data_class = "D4"

[llm.endpoints.strata]
location = "local"
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3.8-flash-next-iq3_xxs"

[llm.routing]
interpretation = "strata"

[llm.resources]
co_located = true
min_free_ram_gb_for_heavy_steps = 24.0

[ui]
language = "en"

[mcp]
allow_local_trusted = false

[debug]
enabled = false

[plans.auto_confirm]
enabled = false
task_types = ["analyze"]
max_samples = 20
max_tasks = 10
allow_directory_ingestion = false
allow_scripts = false
allow_drafts = false
```

## 3. LLM endpoints

Endpoints are OpenAI-compatible. Multiple endpoints may coexist; `[llm.routing]` maps a purpose to an
endpoint by name.

### 3.1 Endpoint keys

| Key | Default | Notes |
|---|---|---|
| `location` | `local` | `local` / `lan` / `cloud`; cloud is data-class constrained |
| `base_url` | required | OpenAI-compatible base URL |
| `model` | required | model name |
| `kind` | `openai_compatible` | reserved |
| `tier` | `T2` | capability tier; roles declare a minimum |
| `max_concurrency` | `1` | per-endpoint semaphore (local models often need 1) |
| `api_key_env` | — | **name** of the env var holding the key |
| `api_key_file` | — | path to a `0600` one-line key file; takes precedence over `api_key_env` and keeps daemons (no shell env) working |
| `enabled` | `true` | disable without deleting |
| `supports_tools_with_schema` | `false` | endpoint capability metadata |
| `constrained_decoding` | `false` | capability metadata |
| `request_timeout_s` | `300` | per-request timeout |
| `admin_url` | — | Strata `/load` `/unload` management endpoint |
| `extra_headers` | `{}` | extra HTTP headers (sub-table) for proxy endpoints; e.g. opencode-go requires `x-opencode-session` and returns `400` without it |

### 3.2 Routing

```toml
[llm.routing]
interpretation = "deepseek"          # used by agent/interpret.py
```

If a purpose has no route, the first enabled endpoint is used and a warning is logged. Pin routes
explicitly to avoid accidental cloud egress.

### 3.3 Data policy

```toml
[llm.data_policy]
cloud_max_data_class = "D1"   # D1 or D2; D3/D4 rejected at parse time
```

The gateway compares the payload class before sending to a `cloud` endpoint and raises
`DataClassViolationError` above the ceiling. This cannot be raised above D2 by configuration.

### 3.4 Resources (ADR-17)

```toml
[llm.resources]
co_located = true
min_free_ram_gb_for_heavy_steps = 24.0
```

When the model and pipeline share a host, heavy steps can request the model be unloaded. Set
`co_located = false` when the model runs elsewhere.

## 4. MCP

```toml
[mcp]
allow_local_trusted = false   # must be the boolean true to start --profile local-trusted
```

MCP servers default to the `cloud` profile. The profile ceiling is the same
`cloud_max_data_class`. See [MCP reference](mcp.md).

## 4.1 Development debug mode

Debug mode can also be persisted in the configuration file instead of exported per command:

```toml
# $BACMAP_HOME/config.toml
[debug]
enabled = true
```

Precedence: an explicit `BACMAP_DEBUG` overrides `[debug].enabled`. After enabling it in the
file, `BACMAP_DEBUG=0` temporarily disables it:

```bash
BACMAP_DEBUG=0 bacmap doctor
```

A configuration-file setting is persistent; `bacmap doctor` reports `debug=warn`. Never enable
it in production. It does not relax the ADR-16 data boundary: D3/D4 still cannot be sent to a
cloud LLM endpoint.

## 5. Plans

Auto-confirmation is off by default and remains fail-closed.

```toml
[plans.auto_confirm]
enabled = false
task_types = ["analyze"]       # choices: analyze / curate / mine / write
max_samples = 20               # analyze over an explicit samples list
max_tasks = 10                 # tasks per plan (hard maximum is also 10)
allow_directory_ingestion = false
allow_scripts = false
allow_drafts = false
```

The default is compatible with v1.9: only an `analyze` plan is auto-confirmed when it:

- uses a non-empty list of registered `samples`;
- does not use `fasta_dir`/`fastq_dir`;
- has at most `max_samples` samples.

Administrators may explicitly broaden it for automated iteration:

| Key | Broadens | Boundaries that remain |
|---|---|---|
| `task_types` | task types eligible for auto-confirm | unlisted types still need a human |
| `allow_directory_ingestion` | analyze over directory inputs | input fingerprints are still rechecked |
| `allow_scripts` | `mine` plans | scripts still run offline in a sandbox and pass the mining gate |
| `allow_drafts` | `write` plans | citation gate remains; export still needs a human signature |
| `max_tasks` | multi-task plans | over the limit means fail-closed |

`mine` requires both `task_types` containing `mine` and `allow_scripts = true`;
`write` requires both `write` and `allow_drafts = true`. Invalid policy values fall back to
human confirmation. The audit actor is `policy:auto-confirm`.

Example: fully automated analyze + mine iteration (explicit administrator choice):

```toml
[plans.auto_confirm]
enabled = true
task_types = ["analyze", "mine"]
max_samples = 100
allow_directory_ingestion = true
allow_scripts = true
```

Task-level approval gates are not removed. `curate` release, `mine` artefact sign-off, `write`
export and analysis-claim review can still enter `awaiting_approval` and require a human in
bacmap's trusted surfaces.

## 6. Sample registration

`samples.tsv` is a data file, not `config.toml`:

```tsv
sample	species	R1	R2	longread	assembly	isolate	platform	checksum
SAM-001	SEN	gs/SAM-001/SAM-001_R1.fastq.gz	gs/SAM-001/SAM-001_R2.fastq.gz			SAM-001	ilm	<sha256>
ONT-ONLY-001	VPA			gs/ONT-ONLY-001/ONT-ONLY-001.fastq.gz		ONT-ONLY-001	ont	<sha256>
```

See [Data & identity](../guide/data.md) for column semantics, naming, collisions and registration.
`longread` holds ONT/PacBio FASTQ: alone it selects flye, together with `R1`/`R2` it selects
unicycler hybrid assembly. During `--fastq-dir` registration, long-read files sharing a base ID
with paired short reads (such as `S1.fastq.gz`, `S1_ont.fastq.gz`, `S1_nanopore.fastq.gz`,
`S1_lr.fastq.gz`) merge automatically into the hybrid sample row, and platform probing checks
ONT/PacBio FASTQ header markers before length heuristics so `<1 kb`-filtered Nanopore reads are
not misclassified as PacBio HiFi. Flye omits `--min-overlap` by default (`[auto]`), overridable
via `tools.flye.min_overlap` in `config.local.yaml` or per-task `tool_params.flye`.

## 7. Directory and database layout

```text
$BACMAP_HOME/
├── config/               # config.toml, optional tool_selection.yaml
├── data/                 # bacmap.sqlite, knowledge.sqlite
├── results/runs/<task_id>/...
├── workflows/bacmap/     # deployed DAG + samples.tsv
├── workflow_state/       # logs/state
├── gs/                   # raw inputs (convention)
├── workspaces/<task_id>/ # mine workspaces
├── runs/<run_id>/run_manifest.json
├── refs/manifest.json
├── tasks.sqlite
├── dbos.sqlite
├── runs.sqlite
├── gom.sqlite
└── baseline.sqlite
```

## 8. External databases

`refs/manifest.json` is read into every run record:

```json
{"databases": [
  {"name": "gspec:card", "version": "3.2.6", "checksum": "sha256:..."},
  {"name": "gmlst:senterica_2", "version": "2026-09", "checksum": "sha256:..."}
]}
```

Missing or malformed files yield an empty list; bacmap does not guess versions.

Workflow-level defaults live in the deployed `workflows/bacmap/config/config.yaml`
(overridable by `config.local.yaml`): `species_mode` (single tier or `+` combination such as `marker+ani`), `species_escalation`,
`species_mode_max`, `species_db` (string or YAML list of `[LAYER:]NAME_OR_PATH` selectors such as `["marker:cpin", "ani:default"]`), `species_ncbi_metadata`, `species_threads`,
`taxonomy_validation`, `taxonomy_threads`, `resources.checkm2_mb` and `resources.gtdbtk_mb`.
Per-task analyze options (CLI/API/plan/Web drawer/pipeline `species` node) override them; see
[Species identification and assembly validation](../guide/tasks.md#species-identification-and-assembly-validation).

The same `config.yaml` also defines the `genome_qc` and `snv` blocks:

#### `genome_qc` (CheckM2 green / yellow / red genome QC gate)

| Key | Default | Notes |
|---|---|---|
| `genome_qc.enabled` | `null` | `null` follows `snv.enabled` (enabled by default); set `true`/`false` explicitly to toggle independently |
| `genome_qc.block_red_downstream` | `true` | Hard-block red genomes from downstream workflow rules and from `reanalyze`, `curate`, SNV, trace export, Research, and hotspots |
| `genome_qc.green_min_completeness` | `95.0` | Minimum completeness (%) for green (passed) |
| `genome_qc.green_max_contamination` | `10.0` | Maximum contamination (%) for green (passed) |
| `genome_qc.yellow_min_completeness` | `90.0` | Lower completeness (%) bound for yellow (at risk); below this is red (failed) |
| `genome_qc.yellow_max_contamination` | `20.0` | Upper contamination (%) bound for yellow (at risk); above this is red (failed) |

#### `snv` (CheckM2 + gside dual-gated SKA2 incremental SNV surveillance)

| Key | Default | Notes |
|---|---|---|
| `snv.enabled` | `true` | Enable `checkm2_qc` and `snv_ska_build` rules (excluded from prelim reports) |
| `snv.kmer_size` | `31` | Odd split k-mer size in `[15, 63]` for `ska build` |
| `snv.threads` | `4` | Threads passed to `ska build` |
| `snv.checkm2_min_completeness` | `90.0` | Minimum CheckM2 completeness (%) required to run SKA2 |
| `snv.checkm2_max_contamination` | `10.0` | Maximum CheckM2 contamination (%) allowed to run SKA2 |
| `snv.min_shared_fraction` | `0.8` | Minimum shared split-kmer fraction required before emitting close-SNV alerts |
| `snv.alert_snp_threshold` | `10` | Default close-SNV alert threshold (SNPs) |
| `snv.alert_thresholds` | `{SAL: 5, SEN: 5, ECO: 10, KPN: 15, VPA: 15, LMO: 7}` | Per-species SNP alert overrides |

Only `contigs.fasta` assemblies that pass both CheckM2 QC and gside species identification
(known species, non-`UNK`) run `ska build`; assemblies that fail either gate record
`status="skipped_gate"` without generating `.skf` sketches. When `taxonomy_validation=true`,
`checkm2_qc` reuses CheckM2 metrics from `{sample}/taxonomy/validation.json` automatically; `ska2`
(`ska`) is bundled in the default `pixi` runtime environment, and if `checkm2`/`CHECKM2DB` or
`ska` is absent in custom setups, the stage degrades gracefully to `status="skipped_tool"` without
failing the pipeline.

## 9. Web and API auth

```bash
export BACMAP_WEB_TOKEN="$(openssl rand -hex 24)"
export BACMAP_WEB_AUTH=cookie          # optional browser login
export BACMAP_WEB_SECRET="..."         # optional explicit HMAC key
export BACMAP_WEB_COOKIE_SECURE=1      # behind TLS
bacmap start web --host 127.0.0.1 --port 8800
```

- A non-loopback host without a token refuses to start.
- Bearer mode is for API clients; browsers cannot set the header.
- Cookie mode adds the console login page `/console/login` (Vue), signed `HttpOnly` sessions and
  CSRF on POST; after login the top bar shows the operator fingerprint and a logout button. The
  legacy `/login` page remains as a fallback/explanation page.
- `BACMAP_WEB_URL` controls the plan `confirm_url` (default loopback).
- `$BACMAP_HOME/web.env` (0600) can persist `BACMAP_WEB_TOKEN` and
  `BACMAP_WEB_AUTH=cookie` across `bacmap restart`; existing environment variables win.

Task notifications: the Web/MCP process runs a notifier that delivers `callback_url` POSTs and writes periodic progress every `BACMAP_TASK_PROGRESS_INTERVAL_S`. Callbacks are loopback-only unless `BACMAP_NOTIFY_ALLOWED_HOSTS` lists the agent host; disable the background notifier with `BACMAP_TASK_NOTIFIER=0`.

## 10. Sandbox

| Setting | Default | Notes |
|---|---|---|
| backend | Apptainer → Podman | auto-detected at runtime |
| image | `mine.sandbox_image`, default `docker://python:3.12-slim` | per-plan field; no environment variable |
| `BACMAP_ALLOW_UNSANDBOXED` | off | direct host execution; dev only |
| network | none | enforced by the container backend |
| mounts | results/GOM/datasets read-only | declared input paths only |

Docker is not supported. Without a backend, `mine` fails with `sandbox_unavailable`.
Rootless Podman without a working systemd session is retried once with
`--cgroup-manager=cgroupfs`; the sandbox also aligns `USER`/`LOGNAME` with the real account
so subuid/subgid ranges resolve. The image must be present locally (pull it before a run).

### 10.1 `[research]`: research orchestration (P4)

```toml
[research.env]
allow_network = false          # true enables package pulls / image builds
mirrors = []                   # mirror allowlist used by builds
proxy = ""                     # optional HTTP(S) proxy

[research.approval]
code_review = "always"         # always | plan | off
```

| Setting | Default | Notes |
|---|---|---|
| `env.allow_network` | `false` | when off, `env.build` refuses; analysis nodes always run `--network none` |
| `env.mirrors` | `[]` | must be non-empty for network builds; drives PIP/apt sources |
| `env.proxy` | `""` | HTTP(S) proxy for the build container |
| `approval.code_review` | `always` | `always` = separate signature per plan; `plan` = plan confirmation authorizes code; `off` = no extra review (debug/at your own risk) |

Only the local user can change these values; MCP and external harnesses have no write path.
Existing gates (`open-test`/`research`/`publication`) are unaffected.

## 11. Validation and failure behaviour

- Unknown TOML keys in typed sections are rejected (pydantic `extra="forbid"`).
- `cloud_max_data_class` above D2 is a parse error (except the debug double switch).
- `ai_max_data_class` must be D0–D4; AI payloads above the current ceiling are refused
  before sending.
- Invalid `plans.auto_confirm` policy (`max_samples`/`max_tasks`/`task_types`/flags) disables auto-confirm (fail-safe).
- A database newer than the code is refused; restore a matching backup instead of downgrading.
- `config.toml` may contain only the name of a secret env var, never the key itself.

## 12. Display language

| Setting | Default | Notes |
|---|---|---|
| `[ui].language` | `en` | CLI help and message language; `en` or `zh` (case-insensitive) |
| `BACMAP_LANG` | — | environment override; takes precedence over the config file |

Invalid or missing values fall back to `en` deterministically (same tolerance as `[debug]`).
The setting affects CLI help, prompts and messages only — data, reports and JSON output are
unaffected.

## 13. Tool reference selection (`tool_selection.yaml`)

`core/pathogens.yaml` is the packaged species→reference mapping and is **never edited by users**;
local choices go into a YAML overlay so they survive upgrades:

| Layer | Location |
|---|---|
| packaged defaults | `core/pathogens.yaml` (gspec databases, gmlst schemes) |
| user/project overlay | `$BACMAP_HOME/config/tool_selection.yaml`, `BACMAP_TOOL_SELECTION`, the workflow `tool_selection` key, or `bacmap selection --selection PATH` |
| runtime species verdict | `species/species_id.json` (gside; workflow only) |

Overlay resolution: explicit path → `BACMAP_TOOL_SELECTION` → legacy `BACMAP_DB_SELECTION` →
`$BACMAP_HOME/config/tool_selection.yaml` → `$BACMAP_HOME/config/db_selection.yaml`. The legacy
file (`bacmap.db_selection/1`) is accepted as a gspec-only alias and flagged at load time.

Schema `bacmap.tool_selection/1`:

```yaml
schema: bacmap.tool_selection/1
defaults:                        # optional merge mode when an entry omits `mode`
  gspec: {mode: extend}          # extend (default) | replace
  gmlst: {mode: extend}
species:
  VPA:
    gspec:
      mode: extend               # registry defaults + listed databases
      databases: [vpa_ok, vpa_pai]
    gmlst:
      mode: replace
      modes: [mlst]              # mlst | cgmlst | wgmlst | tgmlst
      schemes: {mlst: vparahaemolyticus_1}
samples:
  S42:
    gspec: {databases: [vpa_ok]} # sample entry replaces the species list
meta:                            # optional provenance written by `selection select`
  generated_by: cli
  generated_at: "2026-11-07T00:00:00+00:00"
  approved_by: operator
```

Precedence is **sample > species > registry**. `gspec.databases` extends the registry list unless
`mode: replace`; `gmlst.modes` and `gmlst.schemes` merge unless `mode: replace`. Unknown species
codes, database names or scheme names are validation errors — nothing is guessed. A scheme is
only accepted when the gmlst catalog knows it (and, with `--downloaded-only`, when it is cached).

Inspect and write the overlay with the deterministic CLI; the pipeline never calls an LLM:

```bash
bacmap selection options --tool all --json   # catalog rows + current selection
bacmap selection show --diff                 # effective mapping vs registry
bacmap selection validate                    # unknown / undownloaded / mismatched entries
bacmap selection select --tool gmlst --species VPA --modes mlst --schemes mlst=vparahaemolyticus_1
bacmap db ...                                # gspec-only alias (--tool gspec)
```

`bacmap selection options --json` and the read-only MCP tool `bio_tool_selection_options` return
the same option document, so an agent can propose a selection and a human approves it. Run records
store `tool_selection_effective` and `tool_selection_sha256` (the legacy `db_selection_*` names
remain readable).
