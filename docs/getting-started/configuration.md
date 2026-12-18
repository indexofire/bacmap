# Configuration

bacmap is configured by **environment variables** plus one optional TOML file (not YAML).
No data path is derived from the source-tree location (ADR-03). This page covers the settings most
installations need; the complete key-by-key reference is
[Configuration reference](../reference/configuration.md).

Create a configuration from the template:

```bash
bacmap config init           # $BACMAP_HOME/config.toml (default)
bacmap config init --user    # ~/.config/bacmap/config.toml (pip/conda installations)
bacmap config init --project # ./config.toml (gitignored in source checkouts)
```

Resolution order: `BACMAP_CONFIG` > `$BACMAP_HOME/config.toml` >
`~/.config/bacmap/config.toml`. A project-local file must be explicit:

```bash
export BACMAP_CONFIG="$PWD/config.toml"
```

## 1. Where things live

```bash
export BACMAP_HOME="$HOME/.local/share/bacmap"
mkdir -p "$BACMAP_HOME"
```

```text
$BACMAP_HOME/
├── config.toml
├── data/                 # metadata.sqlite, lab results, knowledge.sqlite
├── results/              # run-scoped results + latest-run symlinks
├── workflows/bacmap/     # deployed Snakemake workflow; samples.tsv lives here
├── workflow_state/       # .snakemake logs/state
├── gs/                   # conventional raw-data layout
├── workspaces/           # mine task workspaces
├── runs/                 # run_manifest.json per run
├── tasks.sqlite          # tasks, plans, events
├── dbos.sqlite           # DBOS workflow checkpoints
├── runs.sqlite           # run records
├── gom.sqlite            # GOM objects, datasets, strain index
├── baseline.sqlite       # baseline candidates/releases
├── themes/               # installed third-party console themes (global)
└── refs/                 # external databases + manifest.json
```

Most commands accept `--home DIR`; the environment variable is the default.

## 2. Sample registration (samples.tsv)

The standard `analyze` task requires sample IDs to be registered in
`$BACMAP_HOME/workflows/bacmap/config/samples.tsv` (the shipped template contains only the
header; no sample rows are pre-registered):

```tsv
sample	species	R1	R2	longread	assembly	isolate	platform	checksum
SAM-TYP-001	SEN	gs/SAM-TYP-001/SAM-TYP-001_R1.fastq.gz	gs/SAM-TYP-001/SAM-TYP-001_R2.fastq.gz			SAM-TYP-001	ilm	<sha256>
ASM-STD-001	SEN				gs/ASM-STD-001/ASM-STD-001.fasta	ASM-STD-001	ont	<sha256>
HZCPE-01__ilm__20261012	VPA	gs/HZCPE-01__ilm__20261012/HZCPE-01__ilm__20261012_R1.fastq.gz	gs/HZCPE-01__ilm__20261012/HZCPE-01__ilm__20261012_R2.fastq.gz			HZCPE-01	ilm	<sha256>
ONT-ONLY-001	VPA			gs/ONT-ONLY-001/ONT-ONLY-001.fastq.gz		ONT-ONLY-001	ont	<sha256>
HYBRID-001	VPA	gs/HYBRID-001/HYBRID-001_R1.fastq.gz	gs/HYBRID-001/HYBRID-001_R2.fastq.gz	gs/HYBRID-001/HYBRID-001.fastq.gz		HYBRID-001	ont	<sha256>
```

Rules:

- `sample` is the **dataset ID**; allowed characters are `A-Z a-z 0-9 . _ -` and it may not be
  `.` or `..`.
- `R1`/`R2`, `longread` and `assembly` are relative to **`BACMAP_HOME`** (absolute paths also work).
- A dataset is **either** paired reads (`R1`/`R2`), **or** long reads (`longread`), **or** a
  pre-assembled FASTA (`assembly`). With both paired reads and `longread`, bacmap runs hybrid
  assembly (unicycler). If reads and `assembly` are both present, reads win.
- `species` accepts a 3-letter code or a gside label/name (`Salmonella`, `Salmonella_enterica`,
  `V_parahaemolyticus`, `E. coli`, …). Codes: genus `SAL` (Salmonella), `SHI` (Shigella);
  species `SEN` (S. enterica), `SBO` (S. bongori), `SDY`/`SFL`/`SBY`/`SSO` (Shigella
  dysenteriae/flexneri/boydii/sonnei; `SBY` resolves the `SBO` collision with S. bongori),
  plus `ECO`, `VPA`, …. Current gside `Salmonella_enterica`/`Salmonella_bongori` labels
  resolve to `SEN`/`SBO`.
- `isolate` is the biological strain; several datasets may point to one isolate. `platform`
  records the sequencing platform.
- Registration through the CLI computes `checksum` and detects content collisions; leave it empty
  only when adding rows by hand.

Register a directory instead of editing the table:

```bash
# Assembled FASTA: ids are derived from file names; species auto-detected with gside
bacmap task submit --type analyze --fasta-dir /data/genomes

# Reads: paired *_R1/_R2 (or *_1/_2) files, plus unpaired long reads (median >=1 kb);
# species defaults to UNK until the pipeline identifies it
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN
```

To register new sequencing data from the Web console, download the XLSX template and upload it
from the Tasks page (`GET /api/v1/sample-sheet/template.xlsx` /
`POST /api/v1/sample-sheet/import`). The upload creates an `analyze` task and registration still
runs in the task's first workflow step; see [Web console](../guide/interfaces.md).

Dataset names should follow `<isolate>__<platform>[__<date>]` when one strain is sequenced more
than once:

```text
HZCPE-01__ilm__20261012
HZCPE-01__ont__20261020
```

Registering the same dataset ID with different content is a hard error; bacmap will never silently
analyse an older file. See [Data & identity](../guide/data.md) for the full model.

## 3. LLM endpoints (optional)

bacmap's deterministic pipeline does not need an LLM. If you use the in-task interpretation/gateway
or a cloud MCP client, configure OpenAI-compatible endpoints:

```toml
# $BACMAP_HOME/config.toml
[llm.endpoints.strata]
location = "local"                      # local | lan | cloud
base_url = "http://127.0.0.1:8080/v1"
model = "qwen3.8-flash-next-iq3_xxs"

[llm.endpoints.deepseek]
location = "cloud"
base_url = "https://api.deepseek.com/v1"
model = "deepseek-chat"
api_key_env = "DEEPSEEK_API_KEY"        # only the variable NAME is stored

[llm.routing]
interpretation = "deepseek"             # purpose → endpoint

[llm.data_policy]
cloud_max_data_class = "D1"             # D1 or D2 only; D3/D4 can never be raised
```

Inject the key in the same shell/systemd unit that starts bacmap:

```bash
export DEEPSEEK_API_KEY="sk-..."
bacmap overview
```

Data-class rules are enforced in code before a request is sent:

| Class | Examples | Cloud endpoint |
|---|---|---|
| D0–D1 | public data, de-identified summaries | allowed by default |
| D2 | single-strain typing detail | blocked unless the admin raises the ceiling to D2 |
| D3–D4 | sequences, personal/epidemiological identifiers | never sent to a cloud endpoint |

### Web identity and AI data ceiling

A personal workstation uses an access key (no username/password):

```bash
bacmap personal init                    # prints bk_… once
export BACMAP_WEB_AUTH=personal
bacmap start web
```

A shared workstation uses local accounts (see [Accounts & roles](../concepts/accounts.md)):

```bash
bacmap user create admin --role admin
export BACMAP_WEB_AUTH=accounts
```

Every AI call can also carry an endpoint-independent cap:

```toml
[llm.data_policy]
cloud_max_data_class = "D1"   # cloud endpoint cap
ai_max_data_class = "D2"      # AI-wide cap (default D4)
```

The effective class is the strictest of the AI-wide cap, the endpoint location and the role
ceiling. The import page's **AI mapping advice** is advisory only: a cloud endpoint sees column
names and aggregates; only a local/LAN endpoint with a D4-capable ceiling receives up to three
truncated sample values.

## 4. MCP side (agents)

A **cloud** MCP instance is the default and exposes only tools whose output is within
`cloud_max_data_class`. A **local-trusted** instance can expose up to D4 and must be enabled
explicitly:

```toml
[mcp]
allow_local_trusted = true       # must be the boolean true
```

```bash
bacmap start mcp --profile local-trusted
```

Use `local-trusted` only when the harness talks to a local/LAN model. See
[Agents & plans](../guide/agent-plans.md) for client configurations.

## 5. Plan confirmation (optional pre-authorisation)

By default a person confirms plans in bacmap's trusted surfaces. For low-risk repeated analysis an
administrator can pre-authorise them:

```toml
[plans.auto_confirm]
enabled = true
task_types = ["analyze"]   # default: analyze only
max_samples = 20           # registered-sample limit
max_tasks = 10
```

By default only `analyze` plans over registered samples, without directory ingestion or scripts,
are auto-confirmed.

Administrators may explicitly broaden it for automated iteration:

```toml
[plans.auto_confirm]
enabled = true
task_types = ["analyze", "mine"]
allow_directory_ingestion = true
allow_scripts = true
```

- `mine` scripts still run offline in a sandbox and pass the mining gate;
- `write` additionally needs `allow_drafts = true`; the citation gate remains;
- task-level `awaiting_approval` states are not removed;
- the audit actor is `policy:auto-confirm`.

See the [configuration reference](../reference/configuration.md) for the full policy.

## 6. First analysis

```bash
# Register one sample manually, then submit
bacmap task submit --type analyze --samples SAM-TYP-001
bacmap task list
bacmap task show <task_id>

# Results are run-scoped; the flat path is a link to the latest run
ls "$BACMAP_HOME/results/SAM-TYP-001/report/"
ls "$BACMAP_HOME/results/runs/"
```

If the task ends in `awaiting_approval`, open the Web task page or use:

```bash
bacmap task approve <task_id> --approver "Your Name" --decision approve --signature "your-signature"
```

For a guided first session, continue with the [Tutorial](tutorial.md).
