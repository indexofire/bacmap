# Getting started

This page takes you from a bare Linux workstation to a verified bacmap installation and a first
analysis. It also explains the minimum configuration needed before real samples can be processed.

## 1. Requirements

### Hardware tiers (PLAN #10)

| Tier | CPU | RAM | Disk | Use case |
|---|---|---|---|---|
| Minimum | 8 cores | 16 GB | 100 GB | Basic analysis, no GTDB-Tk, no local LLM |
| Workstation | 16 cores | 64 GB | 300 GB | Full pipeline + local LLM (quantised) |
| Server | 64 cores | 256 GB | 1 TB | GTDB-Tk full-tree, heavy batch processing |

### Local LLM (optional)

| Setup | GPU | RAM | Notes |
|---|---|---|---|
| Entry | RTX 5060 Ti 16 GB | 64 GB | Quantised DeepSeek/Qwen models via Strata |
| Dual | 2× DGX Spark | — | DeepSeek mini + separate x86_64 bioinformatics server |

> **Note**: Bioinformatics tools may have ARM build issues — use x86_64 for the bacmap
> server. GPU servers can run LLM inference separately (`[llm.endpoints]` with
> `location = "lan"` in config.toml). When LLM and pipeline share one machine, set
> `[llm.resources] co_located = true` and bacmap will automatically reserve cores for
> LLM inference during heavy pipeline steps.

### Software

| Item | Recommended | Why |
|---|---|---|
| OS | Linux x86_64 | The bioinformatics toolchain is Linux-native |
| Memory | 64 GB | A local LLM (~45 GB) plus the pipeline can share one machine; 16 GB works for deterministic-only use |
| Disk | 50 GB+ | CARD/VFDB/MLST schemes and cgMLST schemes are large |
| Network | Installation only | Runtime analysis must not need outbound connections (ADR-16) |
| Sandbox | Apptainer or Podman | Required for `mine` tasks and external-data access |

If you do not run a local LLM, every deterministic function still works. Only the optional
in-task interpretation/gateway paths degrade (C3).

## 2. Install

### One-line install (Linux/macOS)

```bash
curl -fsSL https://bacmap.dev/install.sh | bash
```

The installer is interactive (English / 中文) and asks for the install mode:

| Mode | What you get |
|---|---|
| **Workstation** | one operator; a personal access key (`bacmap personal init`), web console bound to loopback |
| **Lab** | multiple users with roles; creates an admin account (`BACMAP_WEB_AUTH=accounts`) |
| **Headless** | MCP server only — no web console, no login |

It then installs pixi if needed, fetches the **latest release tag** (a tagged
`git clone` when `git` is available, otherwise the tagged source archive; `main` is
only a fallback), runs `pixi install` with live progress, writes
`~/.config/bacmap/config.toml`, adds `bacmap` / `bacmap-web` shims to `~/.local/bin`,
optionally installs a systemd user unit, starts the console and runs `bacmap doctor`.
Everything stays under `$HOME` (no root); re-running upgrades the checkout to the
latest tag in place. The default console bind is loopback; a non-loopback bind
requires **lab mode (accounts)** and should sit behind a TLS reverse proxy/firewall.

The only hard prerequisite is `curl` (plus `tar` when `git` is absent). `git` is
recommended: `bacmap update` upgrades by release tag and therefore needs a git
checkout; archive installs upgrade by re-running this installer. The default
install directory is `~/.bacmap`.

Useful flags (all optional):

```bash
# fully non-interactive, e.g. for automation
curl -fsSL https://bacmap.dev/install.sh | bash -s -- --yes --mode lab --lang zh

--lang en|zh          interface language
--mode workstation|lab|mcp
--dir PATH            install directory (default ~/.bacmap)
--port N / --bind ADDR
--skip-deps           do not run `pixi install` (fast smoke install)
--db-profile P        skip | core | standard | full (interactive default: ask)
--typing-species L    comma codes/names for MLST/cgMLST (default: common pathogens)
--typing-mode M       mlst | cgmlst | both | none (default: both)
--with-db             legacy alias for --db-profile full
--skip-db             alias for --db-profile skip
--with-taxonomy | --no-taxonomy  install/skip CheckM2 + GTDB-Tk (taxonomy env; --yes default: skip)
--with-systemd | --no-systemd | --no-start
--dry-run             print the plan and change nothing
--uninstall           stop the console and remove shims/unit (data is kept)
```

Environment overrides: `BACMAP_INSTALL_DIR`, `BACMAP_PORT`, `BACMAP_REPO_URL`,
`BACMAP_TARBALL_URL`, `BACMAP_INSTALL_LANG`, `BACMAP_INSTALL_MODE`, `BACMAP_TYPING_SPECIES`, `BACMAP_TYPING_MODE`, `BACMAP_SKIP_DOCTOR`.

Non-interactive secrets: `BACMAP_ADMIN_PASSWORD` (lab mode) supplies the admin password;
`BACMAP_SKIP_DOCTOR=1` skips the final health check.

Database downloads are opt-in. The interactive installer shows a profile menu
instead of one yes/no question:

| Profile | Contents | Approx. disk |
|---|---|---|
| `skip` | no downloads; start immediately | 0 |
| `core` | GSpec CARD/VFDB/PlasmidFinder + AMRFinderPlus | 2–5 GB |
| `standard` | core + MLST/cgMLST for selected species + Bakta light | 15–30 GB |
| `full` | standard + eggNOG-mapper | 40 GB+ |

For `standard`/`full` it asks which species to pre-download (for example
`SEN,ECO,VPA`; `all`/`none` accepted) and whether to fetch MLST only (small,
gives ST types), cgMLST only (cluster/MST), both, or neither. Typical species
codes are listed in the prompt. All downloads are resumable and can be added later:

```bash
pixi run python scripts/setup_databases.py --profile core
pixi run python scripts/setup_databases.py --profile standard --species SEN,ECO
pixi run python scripts/setup_databases.py --profile full --species all
```

The same script is used by the installer, prints every command, and keeps
existing databases on failure. `--dry-run` shows the plan without downloading.
To expose the console on a
server, use `--mode lab --bind 0.0.0.0`; accounts are required for external users,
and the installer warns that HTTP alone is not encrypted. `BACMAP_WEB_ALLOWED_HOSTS`
is set to `*` for a non-loopback bind because authentication is enabled; tighten it
to your domain/IP when known.

<details>
<summary>Non-interactive script for CI (no TUI, no web console)</summary>

```bash
curl -fsSL https://raw.githubusercontent.com/indexofire/bacmap/main/scripts/setup.sh | bash
```

`scripts/setup.sh` is the previous minimal installer: prerequisites + clone + `pixi install`
+ `bacmap doctor`, no questions asked.
</details>

<details>
<summary>Manual install (step by step)</summary>

```bash
git clone https://github.com/indexofire/bacmap && cd bacmap
pixi install --all    # all environments: Python 3.12 + Snakemake 9 + tools
pixi shell            # activate it
bacmap --version      # 0.1.13
pixi run python scripts/setup_databases.py --profile standard --species SEN,ECO
```

What `pixi install` provides:

- **Snakemake and the toolchain**: fastp, shovill, flye, unicycler, bwa, minimap2, samtools,
  bcftools, blast, bedtools, iqtree, **ska2** (incremental SNV surveillance & Mode A
  traceability), **bakta**, **eggnog-mapper**, **QUAST**, and more (see `pixi.toml`).
- **Common analysis tools** (ADR-20): `gside` (species identification), `gspec` (gene
  screening/typing), `gmlst` (MLST/cgMLST/MST).
- **Optional mNGS**: `gmeta` 0.1.2 (metagenomic profiling and surveillance reports) is installed
  as a dependency but not wired into the default bacterial isolate pipeline.
- **AMR screening** uses gspec's `card`/`vfdb`/`plasmidfinder` plus NCBI
  **AMRFinderPlus** (genes + point mutations). AMRFinderPlus 4.2.7+ is also Bakta's
  internal AMR expert-system dependency; gspec's `ncbi` database provides presence-only
  screening of the same Reference Gene Catalog. `abricate` is no longer required.
- **Analysis databases** are downloads, not part of `pixi install`: GSpec core screens,
  AMRFinderPlus, selected MLST/cgMLST schemes, Bakta (light ≈4 GB) and eggNOG-mapper
  (tens of GB). Use `pixi run python scripts/setup_databases.py --profile core` (or
  `standard`/`full`); override annotation paths with `BACMAP_BAKTA_DB` / `BACMAP_EGGNOG_DATA_DIR`. If you do not need annotation, set
  `BACMAP_ANNOTATION_ENABLED=0` (the pipeline writes a `disabled` placeholder, never fake
  annotations).
- **eggNOG speed tuning** (batch runs): the default is `fast` without iterative
  search. Measured on the same 4.5k-protein input with 12 threads: `fast` 99 s vs
  `mid-sensitive` 3,151 s (~32x), with 4,290 vs 4,342 annotated queries (-1.2%) and
  100% COG-category agreement on the shared hits. For higher sensitivity set
  `tools.annotation.eggnog.sensmode: "mid-sensitive"` or `"sensitive"` (the latter
  with `iterate: true` is slowest; use only on demand) in the workflow `config.yaml`.
  `usemem: true` keeps the diamond DB in RAM for consecutive samples (~10 GB free
  memory required).
- **Publication-grade figure skill (optional)**: `pixi run python
  scripts/install_figure_skill.py` installs the
  [figures4papers](https://github.com/ChenLiu-1996/figures4papers)
  scientific-figure-making skill to `$BACMAP_HOME/skills/figure-maker/`. Once
  installed, MCP publishes it as `skill://bacmap/figure-maker/**` resources
  (SKILL.md plus palette/patterns/tutorials references) and the writer/miner
  manuals direct models to follow its conventions for publication figures.
  **License note**: upstream is CC BY-NC 4.0, incompatible with bacmap's MIT —
  the repo ships no upstream content (deploy-time download only); non-commercial
  use (public-health surveillance, academic research).
- **A separate `recomb` environment** with Gubbins for optional recombination detection, because
  its IQ-TREE pin conflicts with the main pipeline; run it with `pixi run -e recomb …`.
- **A separate `taxonomy` environment** with **CheckM2** and **GTDB-Tk** for optional
  assembly-quality/taxonomy validation (`gside validate`). It does not inherit `default`, so
  CheckM2's TensorFlow stack never joins the main environment's SPAdes/setuptools solve. Install it
  with `pixi install -e taxonomy` (or `pixi install --all`), then run
  `pixi run -e taxonomy gside validate <contigs.fasta> -o <out_dir> --threads N`. The interactive
  installer asks whether to install it (default: no); choosing yes installs the `taxonomy`
  environment and prints database download guidance. Non-interactive runs skip it unless
  `--with-taxonomy` (or `--all-envs`) is passed. To run validation from the default environment's
  `gside`, set `GSIDE_PIXI_BIN=$PWD/.pixi/envs/taxonomy/bin`.
- **Trycycler is not installed by default**: its conda package requires Python <3.11 while bacmap
  runs on 3.12; provide a `trycycler` executable separately for the advanced `platform=trycycler` path.

The development environment is separate:

```bash
pixi install -e dev
pixi run -e dev test        # pytest (current baseline: 3603 passed)
pixi run -e dev lint        # ruff
pixi run -e dev typecheck   # mypy
pixi run -e dev contracts   # import-linter dependency contracts
pixi run -e dev docs-build  # mkdocs (both languages)
```

> Always use `-e dev` for pytest/ruff. Without it, pixi resolves the system Python and collection
> fails with `No module named 'dbos'` — an environment mistake, not a code failure.

### 2.1 Configuration template and locations

The repository root provides `config.example.toml` (TOML, not YAML). The simplest initialization is:

```bash
bacmap config init           # write $BACMAP_HOME/config.toml
bacmap config init --user    # write ~/.config/bacmap/config.toml
bacmap config init --project # write ./config.toml (gitignored in source checkouts)
```

In a pixi/source checkout, a project-local file is not discovered automatically; point to it:

```bash
cp config.example.toml config.toml
export BACMAP_CONFIG="$PWD/config.toml"
```

For a pip/conda installation, prefer:

```bash
bacmap config init --user
# ~/.config/bacmap/config.toml
```

See [Configuration](configuration.md) for the full resolution order.

### 2.1 Standalone conda and the agent environment

A pixi environment is effectively a project-local conda environment (`.pixi/envs/default`). The
currently supported and tested installation is pixi. Once bacmap ships a conda package, the intended
form will be:

```bash
conda create -n bacmap -c conda-forge -c bioconda bacmap
conda activate bacmap
bacmap doctor
```

Until then, avoid hand-assembling a conda environment: `pixi.toml` locks the bioinformatics tools,
PyPI packages and native dependencies, and a manual reconstruction is easy to get wrong.

Whether bacmap uses pixi or conda, **Hermes / Pi / DSH do not need to share its environment**:

```text
Hermes / Pi / DSH (their own installation)
        │ MCP stdio or HTTP
        ▼
bacmap (pixi/conda environment with Snakemake and bioinformatics tools)
        ▼
gside / gspec / gmlst / samtools / blast / ...
```

For stdio access to a standalone conda environment, prefer:

```yaml
command: conda
args: ["run", "--no-capture-output", "-n", "bacmap", "bacmap", "start", "mcp"]
```

`--no-capture-output` keeps MCP stdio unbuffered. Full client configuration is in
[Agents and plans](../guide/agent-plans.md).

</details>

### Upgrade

```bash
bacmap update --list      # available release tags
bacmap update --check     # read-only: current tag, tool drift, deps + migrations
bacmap update             # switch to latest tag + sync pixi envs (gmlst/gside/gspec) + migrations + restart
bacmap update --sync-deps # force re-syncing all installed pixi environments from pixi.toml/pixi.lock
```

## 3. Data root and first health check

bacmap stores everything under `BACMAP_HOME` (default `~/.local/share/bacmap`):

```text
$BACMAP_HOME/
├── config.toml              # optional; defaults apply when absent
├── data/                    # metadata, lab results, knowledge, reference data
├── results/
│   └── runs/<task_id>/<sample>/...   # physical output of each execution
├── workflows/bacmap/        # deployed Snakemake workflow + config/samples.tsv
├── workflow_state/          # .snakemake logs/state
├── gs/<sample>/             # conventional raw-data layout
├── workspaces/<task_id>/    # mine task workspaces
├── runs/                    # run manifests (evidence chain)
├── tasks.sqlite             # task/plan/event tables
├── dbos.sqlite              # DBOS workflow checkpoints
├── runs.sqlite              # immutable analysis run records
├── gom.sqlite               # GOM objects, datasets, strain index
├── baseline.sqlite          # baseline candidates/releases
└── refs/                    # external databases + manifest.json
```

```bash
export BACMAP_HOME="$HOME/.local/share/bacmap"   # optional override
bacmap doctor                                    # human-readable
bacmap doctor --json                             # machine-readable
```

`doctor` checks writability, task-database schema version, sandbox backend, LLM endpoint, free
disk and external tools. It exits `1` only for `fail` items; warnings do not fail the command.

## 4. Sandbox backend

`mine` tasks execute Python in a network-less container:

```bash
sudo apt-get install podman        # recommended on a single workstation
# or: sudo apt-get install apptainer
which apptainer podman             # either one suffices
```

Fallback order is Apptainer → Podman. With neither installed, `mine` fails with a clear
`sandbox unavailable` message. Direct host execution is refused unless
`BACMAP_ALLOW_UNSANDBOXED=1` is explicitly set for controlled development. Docker is deliberately
not supported.

## 5. Reference databases

cgMLST schemes are downloaded once and cached in the pixi environment:

```bash
gmlst scheme download senterica_2
gmlst scheme list                       # ✓ = cached
gmlst scheme download ecoli_2
```

The cache is lost when the pixi environment is rebuilt; rerun the download after rebuilding.
EnteroBase rate-limits anonymous downloads, so retry patiently.

SNP/phylogeny reference genomes (NCBI) are fetched once into
`$BACMAP_HOME/data/reference/genomes/` and registered in `refs/manifest.json`:

```bash
pixi run python scripts/fetch_reference_genomes.py            # all SNP groups
pixi run python scripts/fetch_reference_genomes.py --verify   # check accessions first
pixi run python scripts/fetch_reference_genomes.py --only salmonella,vpara
```

The accession table is `src/bacmap/workflow/config/reference_accessions.yaml`; existing files are
skipped unless `--force` is given, and failures are non-fatal unless `--strict`.

Large optional databases (CheckM2, GTDB-Tk) are located through environment variables. The tools
themselves live in the isolated `taxonomy` environment (`pixi install -e taxonomy`):

```bash
export CHECKM2_DB=/srv/db/checkm2   # bacmap convention
export CHECKM2DB=/srv/db/checkm2    # gside validate reads this variable name
export GTDBTK_DATA_PATH=/srv/db/gtdbtk

pixi run -e taxonomy gside validate contigs.fasta -o validation --threads 8
# writes validation/validation.json (CheckM2 completeness/contamination + GTDB-Tk classification)
```

GTDB-Tk species calls use GTDB nomenclature; gside converts species results to
the NCBI taxon-naming baseline by default. Place the GTDB metadata table at
`$BACMAP_HOME/refs/gside/bac120_metadata.tsv.gz` (or override
`BACMAP_GTDBTK_NCBI_METADATA`); whenever `species_mode` or its escalation
ladder invokes `gtdbtk`/`all`, the workflow requires this file and passes
`--gtdbtk-ncbi-metadata` automatically. This supplies the full NCBI lineage and
`ncbi_species`, which bacmap prefers as the species call. Without the file
those modes fail fast.

Register external tool databases in `$BACMAP_HOME/refs/manifest.json` so every run record can name
the exact versions used:

```json
{"databases": [
  {"name": "gspec:card", "version": "3.2.6", "checksum": "sha256:..."},
  {"name": "gmlst:senterica_2", "version": "2026-09", "checksum": "sha256:..."}
]}
```

## 6. First verification

```bash
bacmap --version
bacmap doctor
bacmap start web &                        # http://127.0.0.1:8800
bacmap start mcp --read-only < /dev/null  # stdio smoke test; should exit cleanly
```

If these pass, continue with [Configuration](configuration.md) and the
[Tutorial](tutorial.md). For an external agent, follow [Agents & plans](../guide/agent-plans.md).

## 7. Common installation problems

| Symptom | Fix |
|---|---|
| `No module named 'dbos'` from pytest | Use `pixi run -e dev …`, not the system Python |
| `bacmap: command not found` | Run `pixi shell` or use `.pixi/envs/default/bin/bacmap` |
| `snakemake: command not found` | The workflow must run inside the pixi environment; activate it or run via `bacmap` |
| `sandbox unavailable` | Install Apptainer or Podman; `mine` cannot run without one |
| cgMLST scheme missing after rebuild | Re-run `gmlst scheme download <scheme>` |
| `database schema version N is newer` | You downgraded bacmap; restore the matching backup instead of opening it with older code |
