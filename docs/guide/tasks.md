# Tasks and gates

A **task** is the only way bacmap changes state. The task engine executes seven task types, records
every step, applies gates and keeps an immutable evidence trail. Interfaces submit tasks; they never
write stores directly.

## 1. The seven task types

| Type | Purpose | Input shape | Typical end state |
|---|---|---|---|
| `analyze` | run the fixed Snakemake pipeline for datasets | one of `samples`, `fasta_dir`, `fastq_dir` (or Web-upload `sample_sheet_id`) | `succeeded`, or `awaiting_approval` if the analysis-claims gate flags a text |
| `reanalyze` | re-run selected stages on an immutable base run | `samples`, `steps`, optional `base_run_id` | `succeeded` (new run linked after success) |
| `curate` | build a local epidemiological baseline candidate | optional `scope` | `awaiting_approval` (release gate + signature) |
| `mine` | run a user/agent Python script in a network-less sandbox | `objective`, `script`, optional `input_paths` | `awaiting_approval` (mining gate + signature) |
| `write` | gate a draft manuscript/report against the local knowledge base | `objective`, `draft` (`known_citations` deprecated/ignored) | `awaiting_approval` or `failed` on unknown citations |
| `record` | metadata, lab result, knowledge import/approval, wet-lab batch | `kind` + fields | `succeeded` / `failed` |
| `research` | Research Workbench session or external R `advstats` analysis (ADR-23) | `analysis: session|advstats` + typed fields | `succeeded` / `awaiting_approval` / `failed` |

**Closed path**: `analyze` and `curate` run a fixed DAG/algorithm. **Open path**: `mine` and `write`
carry code/text that a person must review; they are only accepted as plans confirmed by a human.

## 2. Task states

```text
pending ──► running ──► succeeded
                │
                ├──► failed
                ├──► cancelled
                └──► awaiting_approval ──► succeeded | failed
```

`pending` exists in the model but submissions normally start as `running`. `awaiting_approval` means
a gate produced `needs approval`; a human must sign or reject the task. The task table in
`tasks.sqlite` is the source of truth; DBOS state is reconciled into it when you query.

```bash
bacmap task list
bacmap task show <task_id> --json
bacmap task cancel <task_id>        # only non-terminal tasks
```

## 3. `analyze`

### Parameters

| Field | Required | Notes |
|---|---|---|
| `samples` | one of three | already registered dataset IDs |
| `fasta_dir` | one of three | absolute directory of `.fna/.fasta/.fa`; registers each genome |
| `fastq_dir` | one of three | absolute directory of paired `*_R1/_R2` (or `*_1/_2`) reads |
| `sample_sheet_id` | Web upload only (one of the input forms) | 32-hex id created by `POST /api/v1/sample-sheet/import`; merges rows from the stored XLSX registration sheet in `_step_register_inputs` before analysis (not accepted by `POST /api/v1/tasks`) |
| `species` | only with a directory | 3-letter code or name; for FASTA it is auto-detected with gside when omitted; for FASTQ it defaults to `UNK` (give a code such as `SEN` to route species-specific typing; `SAL` is the genus fallback) |
| `species_mode` | no | gside species identification mode: `marker` (deployment default), `ani`, `mash`, `sourmash`, `gtdbtk` or `all`; omitted inherits workflow `config.yaml` |
| `species_escalation` | no | escalate an unresolved species call along `marker → ani → mash → sourmash → gtdbtk → all` (bounded by `species_mode_max`); omitted inherits config |
| `species_mode_max` | no | highest mode of the escalation ladder; omitted inherits config (default `all`) |
| `taxonomy_validation` | no | additionally run CheckM2 assembly quality + GTDB-Tk taxonomy validation (`gside validate` in the isolated `taxonomy` environment); omitted inherits config (default off) |
| `resource_profile` | no | `auto` (default), `low`, `balanced` or `max`; the engine caps threads/cores by live CPU load and free RAM |
| `panel_databases` | no | virulence/AMR/plasmid screening databases; omitted = administrator defaults, empty list = disable all generic panels for this run |
| `interpretation_text` | no | internal/engine-level only: optional text checked by the analysis-claims gate; not a CLI/plan field and not generated automatically |

Exactly one input form is allowed. `samples`, a directory and `sample_sheet_id` are mutually
exclusive; `species` cannot be combined with `samples` or a sample sheet. The Web console's
Tasks page is the way to create the XLSX sheet upload (`GET /api/v1/sample-sheet/template.xlsx`
to download the template, `POST /api/v1/sample-sheet/import` for the filled workbook); see
[Web console](interfaces.md). Uploading does not edit `samples.tsv`: registration happens inside
the task workflow. Species codes follow "genus initial + first two species letters":
genus-level `SAL` (Salmonella) and `SHI` (Shigella); species-level `SEN` (Salmonella enterica),
`SBO` (Salmonella bongori), `SDY`/`SFL`/`SBY`/`SSO` (Shigella dysenteriae/flexneri/boydii/
sonnei; `SBY` resolves the `SBO` collision with S. bongori), plus `ECO`, `VPA`, …. Current
gside `Salmonella_enterica`/`Salmonella_bongori`/`Shigella_flexneri` labels resolve to
`SEN`/`SBO`/`SFL`.

### Species identification and assembly validation {#species-identification-and-assembly-validation}

The `species_identify` rule calls `gside scan --mode ...` through the thin adapter
`workflow/scripts/gside_species.py`. `species_mode` selects one canonical mode:
`marker`, `ani`, `mash`, `sourmash`, `gtdbtk` or `all`; `all` arbitrates across available
methods (including the GTDB-Tk tier). With `species_escalation: true` an unresolved verdict is
retried up the ladder (`marker → ani → mash → sourmash → gtdbtk → all`) up to
`species_mode_max`, recording every attempt in `attempts`; unprovisioned tiers fall through and
all-fail keeps `Unknown` with diagnostics. Modes that involve `gtdbtk`/`all` require the
GTDB→NCBI metadata table at `$BACMAP_HOME/refs/gside/bac120_metadata.tsv.gz` (or
`BACMAP_GTDBTK_NCBI_METADATA`); the workflow passes `--gtdbtk-ncbi-metadata` and fails fast when
it is missing. Reported species follows the NCBI taxon-naming baseline across every gside
layer (marker/ANI/mash are NCBI; sourmash and GTDB-Tk are GTDB→NCBI converted by gside);
the workflow's GTDB-Tk translation supplies the full `ncbi_classification` and
`ncbi_species` fields, with `ncbi_species` preferred by bacmap.

#### gside multi-tier arbitration, database selection, and conflict gates {#gside-multi-tier-arbitration}

bacmap supports two multi-tier patterns when invoking `gside`, both compatible with explicit per-tier database selection (`species_db`):

1. **Concurrent multi-tier arbitration (`+` combinations or `all`)**: beyond single tiers (`marker`/`ani`/`mash`/`sourmash`/`gtdbtk`), `species_mode` accepts any `+`-joined combination of single tiers (e.g. `marker+ani`, `marker+ani+sourmash`; `all` cannot be combined with `+`). `gside` selects a single winner using **layer-first, confidence-second** arbitration (not majority vote):
   - **Layer rank**: `gtdbtk (3)` (phylogenetic) > `ani / mash / sourmash (2)` (whole-genome ANI /
     k-mer) > `marker (1)` (targeted marker rules);
   - **Within-layer tie-break**: `high (2) > medium (1) > low (0)`, keeping the earlier tier in
     order (`ani → mash → sourmash`) on an exact tie;
   - **Error / `Unknown` skipping**: tiers returning `error` or `Unknown` are ignored;
   - **Evidence & provenance surfacing**: `basis`, `supporting`, `agreement` (e.g. `"2/3"`),
     `scope`, `species_dbs`, and per-tier `tier_results` are lifted to top-level `species_id.json` /
     `summary.json` and rendered as a comparison table and escalation trail in both the Web sample
     detail page and offline full HTML reports (`#species-evidence`); the raw `gside` payload is
     preserved in `gside_raw`;
   - **Three-level conflict policy (`conflict_level`)**:
     - **`none` (unanimous or genus-to-species refinement)**: single tier or compatible tiers (e.g.
       `marker` = genus `Salmonella`, `ani` = `Salmonella_enterica`) pass cleanly;
     - **`complex` (close-relative complex ambiguity)**: when all disagreeing labels belong to one
       of `gside`'s 9 built-in taxonomic complexes (*E. coli* / *Shigella*, *Bacillus cereus* group,
       *C. botulinum* complex, *E. faecium*/*E. lactis*, *B. pseudomallei*/*B. mallei*,
       *V. cholerae*/*V. paracholerae*, *A. hydrophila*/*A. oralensis*, *L. pneumophila* group,
       *H. influenzae* group), `scope` becomes `"complex"`; **downstream typing is allowed** (so
       `gspec` `ipaH`/`eco_dec`/`shi_sero` can resolve the isolate), while Web and HTML reports
       show an amber badge/callout plus `alternatives` and `ambiguity_reason`;
     - **`hard_conflict` (cross-species / cross-genus disagreement)**: when valid tiers identify
       incompatible species outside any built-in complex (strongly indicating contamination, mixed
       culture, or poor assembly), bacmap emits a `species.conflict` (D2) LIVE WIRE alert, shows a
       red conflict banner in Web and HTML reports, fails `DeterministicVerifier`'s `species` check
       (`needs_human_review=true`), and **blocks the isolate from SKA2 SNV surveillance and baseline
       curation (`curate`)**;
   - **NCBI translation precedence**: whenever a run involves `gtdbtk`/`all` with
     `--gtdbtk-ncbi-metadata`, `gside_species.py` prefers `methods.gtdbtk.result.ncbi_species`
     over `verdict.species`.
2. **Automatic escalation (`species_escalation: true`)**: starts at `species_mode` (single tier or
   `+` combination) and walks `marker → ani → mash → sourmash → gtdbtk → all` up to
   `species_mode_max`, **stopping on the first tier that returns an identified species (first-hit
   stop)**. Subsequent heavier tiers run only when the previous tier returns `Unknown`, a
   placeholder, or an error, with every step logged in `attempts` and displayed in Web and HTML
   reports.
3. **Explicit gside database selection (`species_db`)**: choose `[LAYER:]NAME_OR_PATH` selectors
   (e.g. `marker:cpin`, `ani:default`, `sourmash:/data/gtdb-k31.rocksdb`) via the pipeline `species`
   node, Web task drawer, CLI (`--species-db`, repeatable or comma-separated), or `config.yaml`
   (string or YAML list). Each selector is forwarded as `-d` only to its matching active layer;
   omitting `species_db` uses each tier's default database.

`taxonomy_validation: true` adds the `taxonomy_validate` rule, which runs `gside validate`
(CheckM2 completeness/contamination followed by GTDB-Tk classification) in the isolated
`taxonomy` environment and writes `{sample}/taxonomy/validation.json`. The report summary embeds
the validation object at `steps.taxonomy_validation` (final summary only; the prelim summary does
not wait for it); a non-zero gside exit (missing database/tool or a failed tool) fails the rule
and removes partial output. Prepare that environment with `pixi install -e taxonomy` and point
`CHECKM2_DB`/`CHECKM2DB` and `GTDBTK_DATA_PATH`/`GTDBDB` at the databases (the workflow helper
syncs each alias pair for gside). Do not merge `checkm2`/`gtdbtk` into the default environment:
CheckM2's TensorFlow stack conflicts with SPAdes/setuptools.

Per-task examples (Web drawer **鉴定与验证**, CLI/API/plan, or direct `run_analysis.py`):

```bash
bacmap task submit --type analyze --samples SAM-TYP-001 --species-mode ani
bacmap task submit --type analyze --samples SAM-TYP-001 --species-mode marker+ani --species-db marker:cpin --species-db ani:default
bacmap task submit --type analyze --samples SAM-TYP-001 --species-mode all
bacmap task submit --type analyze --samples SAM-TYP-001 --species-escalation --species-mode-max gtdbtk
bacmap task submit --type analyze --samples SAM-TYP-001 --taxonomy-validation
```

Omitted options inherit the deployed workflow config (`config.yaml`, overridable in
`config.local.yaml` or via `run_analysis.py`): `species_mode` (`marker`), `species_escalation`
(`false`), `species_mode_max` (`all`), `species_db` (optional gside `LAYER:NAME` selector),
`species_ncbi_metadata`, `species_threads` (4), `taxonomy_validation` (`false`), `taxonomy_threads`
(4), and memory estimates `resources.checkm2_mb` (8192) / `resources.gtdbtk_mb` (65536).
Preflight fails fast before Snakemake when a requested validation or gtdbtk-capable mode lacks its
database, metadata file or tools, naming each missing resource.

Threads and memory: `species_identify` uses `species_threads` capped by the deployment
`threads` budget, and `taxonomy_validate` uses `taxonomy_threads` capped the same way; both pass
`--threads` to gside. CheckM2 and GTDB-Tk run sequentially, so `taxonomy_validate` declares the
larger of the two memory estimates (`max(checkm2_mb, gtdbtk_mb)` after host-budget clipping).
`gside_species.py` allows 3600 s per gside scan tier; the validation wrapper allows 7200 s for the
outer rule (gside 0.2.7 itself uses 600 s for CheckM2 and 3600 s for GTDB-Tk). The task engine
recomputes the host-aware resource plan at task start from live CPU load and free RAM
(`resource_profile`); changing threads/memory while a Snakemake job is already running is not
supported (Snakemake resource declarations are scheduling estimates rather than cgroup limits, and
`gside validate` exposes no runtime tuning channel) — resubmit the task or adjust the deployment
config before starting it.

### CheckM2 genome QC gate (green / yellow / red) {#checkm2-genome-qc-gate}

Whenever FASTA assemblies are submitted directly (`--fasta-dir` or registered assemblies) or reads
are assembled into `{sample}/assembly/{sample}.fasta`, **if `checkm2` and `CHECKM2DB` (or
`CHECKM2_DB`) are installed on this host**, the `analyze` engine automatically runs CheckM2
completeness and contamination screening as a Stage 0 pre-gate before downstream typing. When
`checkm2` is not installed, samples degrade gracefully to `unchecked` without blocking the run.

Thresholds live under `genome_qc` in `workflows/bacmap/config/config.yaml` (overridable in
`config.local.yaml`) and default to bacterial MIMAG standards:

| Tier | Status | Default thresholds | Behaviour and downstream eligibility |
|---|---|---|---|
| Green (passed) | `green` | completeness ≥ 95.0% and contamination ≤ 10.0% | Proceeds through all downstream analyses and surveillance |
| Yellow (at risk) | `yellow` | completeness 90.0–95.0% or contamination 10.0–20.0% | Emits a `genome_qc.alert` warning event and yellow warning banners/badges; proceeds with downstream analyses (SKA2 incremental SNV surveillance still enforces stricter contamination ≤ 10.0%) |
| Red (failed) | `red` | completeness < 90.0% or contamination > 20.0% | Emits a red alert and **hard-blocks all downstream analyses**: the current run records lightweight assembly metrics and a QC-blocked report only (no species ID, MLST, AMR/VF/plasmid, cgMLST, SNP, recombination, annotation, or SKA2); `reanalyze`, `curate` baselines, SNV surveillance, cross-lab `trace export`, Research cohorts/generic sessions, and hotspots all reject or exclude red genomes |
| Unchecked | `unchecked` | `checkm2` / `CHECKM2DB` not installed | Graceful fallback; existing workflow runs unchanged |

The Web console Samples list supports filtering and sorting by `qc_status`
(`GET /api/v1/samples?qc_status=red|yellow|green|unchecked&sort=qc_status`), Sample Detail and
offline HTML reports render traffic-light badges, completeness/contamination metrics, and
warning/blocking banners, and LIVE WIRE surfaces `genome_qc.alert` notifications.

### Screening databases

Generic panels (available for every species) have three groups; administrators set defaults
under **System → Database management** in the console. A single run can override them:

| Group | Selectable databases |
|---|---|
| Virulence | `vfdb`, `victors` |
| AMR | `card`, `argannot`, `bacmet2`, `ncbi`, `megares`, `resfinder` |
| Plasmid | `plasmidfinder` |

The Web `提交任务` drawer lists only panel databases installed on this machine; uninstalled
libraries stay hidden until installed from **Database management**. CLI/API callers still
validate requested panels in preflight.

```bash
# Run only VFDB + Victors + ResFinder for this task
bacmap task submit --type analyze --samples SAM-TYP-001 \
  --panel-databases vfdb,victors,resfinder
```

Species-specific molecular serotyping, toxin and typing databases are routed from the
registry (for example Salmonella / S. bongori `sen_sero`, DEC `eco_dec/ecoh`, Shigella `shi_sero`,
V. parahaemolyticus `vpa_ok/vpa_vf/vpa_pai`, V. cholerae `vch_oagc/vch_vf`,
C. jejuni `cje_penner/cam_vf`, C. coli `cam_vf`, A. baumannii `aba_ok`, K. pneumoniae
`kpn_ok`, K. oxytoca `kox_ok`, L. monocytogenes `lmo_sero`, S. pneumoniae `spn_sero`,
N. meningitidis `nme_sero`, P. aeruginosa `pau_sero`, S. agalactiae `sag_sero`,
L. pneumophila `lpn_sero/lpn_vf`, S. pyogenes `spy_emm`, S. aureus
`sau_ent/sau_spa`, C. difficile `cdi_vf`). Bundled databases can be initialized offline in
one command with `gspec db setup --all`; missing external databases fail preflight with
`gspec db fetch -d <db>` commands and nothing is downloaded implicitly.

> Administrators can install missing databases directly from **System → Database
> management** in the console (a background `gspec db fetch`) and update an installed
> database in place (background fetch/refetch; gmlst schemes use `gmlst scheme update`);
> non-Web deployments can still follow the preflight command.
>
> Note: the Campylobacter virulence panel is named `cam_vf` in the gspec catalog
> (the `cje_vf` panel in the requirement); upstream has no `cje_vf` database with that name.
>
> Note: `spy_emm` is the emm typing database for S. pyogenes (group A, SPY); S. agalactiae
> (group B, SAG) uses capsular serotyping `sag_sero`. A group-B emm assay would need a
> dedicated upstream database; bacmap does not repurpose the SPY database for SAG.

### Per-run step omission and tool parameter overrides {#flexible-step-omission-and-tool-params}

A single `analyze` run can omit optional modules and override allowlisted external-tool parameters
without modifying global pipeline templates or `config.yaml`. In Web Chat or MCP, the AI assistant
translates natural-language statements (such as *"reads are already clean data"* or *"Nanopore
reads are pre-filtered >1 kb; use Flye default min-overlap"*) into typed `AnalyzeParams` inside
`bacmap_create_plan` so the human reviewer sees every omission, override, and assumption before
confirming; CLI and Web API callers can pass the same fields directly:

- **`skip_steps`**: optional modules to omit from the active pipeline template:
  - `["qc"]`: bypasses `fastp` (and Kraken2 prefilter) and routes raw `R1`/`R2` directly into
    `shovill`, `unicycler`, and `snp_calling`;
  - `["annotation"]`, `["snp"]` (cascades to `recombination`), `["checkm2_qc"]` (cascades to
    `snv_ska`), `["cgmlst"]`, etc.
  - Core required modules (`input_samples`, `assembly`, `species`, `report`) cannot be skipped.
- **`tool_params`**: strictly allowlisted typed overrides (never raw shell strings):
  - `fastp`: `qualified_quality_phred`, `length_required`, `detect_adapter_for_pe`, `kraken2_prefilter`;
  - `shovill`: `minlen`, `depth`, `ram`;
  - `flye`: `ont_mode` (`hq` / `corr` / `raw`), `min_overlap` (defaults to Flye `[auto]` when omitted;
    pass `0` to force auto over a fixed local setting, or an integer in `1000–10000`), `genome_size`
    (e.g. `"5m"`, empty/omitted for auto), `iterations` (0–10), `meta`;
  - `unicycler`: `mode` (`normal` / `bold` / `conservative`).
- **`input_assumptions`**: human-readable provenance notes recorded on the plan confirmation card,
  plan detail page, and run runtime manifests (`.bacmap_pipeline.json` / `.bacmap_request.json`).

```bash
bacmap task submit --type analyze --fastq-dir /data/hybrid_clean --species ECO \
  --skip-steps qc,annotation \
  --tool-params '{"flye":{"ont_mode":"hq","min_overlap":0},"unicycler":{"mode":"normal"}}' \
  --assumption "Short reads are already clean data; skip fastp" \
  --assumption "Nanopore reads pre-filtered >1kb; use Flye auto min-overlap"
```

### Examples

```bash
# Registered datasets
bacmap task submit --type analyze --samples SAM-TYP-001,SAM-TYP-002

# Assembled genomes: scan, register and analyse; species detected per genome
bacmap task submit --type analyze --fasta-dir /data/genomes

# Reads: paired files, known species
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN

# Shared/busy workstation: force a conservative plan
bacmap task submit --type analyze --samples SAM-TYP-001 --resource-profile low
```

The task engine recomputes a resource plan at start (`bacmap doctor --json` exposes the
same probe): configured `threads`/`cores` are maxima, not promises. The plan subtracts
the machine's current load and free RAM, caps per-rule threads, and passes a `mem_mb`
budget to Snakemake. A 30 GB machine therefore does not start 12 heavy jobs just because
it has 12 CPUs. Plans can set `resource_profile`; MCP/CLI users can inspect the
recommendation before running.

Before the pipeline starts, bacmap runs a read-only database preflight
(`bacmap database status`) and fails fast with install commands when a required
Bakta/eggNOG, gmlst scheme, gspec database or SNP reference is missing. Nothing is
downloaded implicitly.

The preflight also reports a gap that is not a "missing" resource (v1.10.46): the
catalog has MLST/cgMLST schemes for a species, but neither the registry nor
`tool_selection.yaml` declares them. That does not fail, yet the step is silently
written as `NO_SCHEME`, so it is surfaced separately as `decisions` — act on it by
downloading and declaring a scheme, or by explicitly accepting no typing result. For a faster run without annotation:

```bash
bacmap task submit --type analyze --samples SAM-TYP-001 --no-annotation
```

Existing runs can be extended without rerunning the whole pipeline. This creates a new
immutable run and hardlinks unchanged artifacts:

```bash
bacmap task submit --type reanalyze --samples SAM-TYP-001 --steps mlst
```

Allowed stages are `mlst`, `amr` and `annotation`; the base run defaults to the newest run
shared by all requested samples. `--base-run <run_id>` pins it.

As an MCP plan:

```json
{
  "tasks": [
    {"task_type": "analyze", "fasta_dir": "/data/genomes", "species": "VPA"}
  ],
  "rationale": "batch 42, assembled genomes"
}
```

The pipeline writes into `results/runs/<task_id>/<sample>/`. After success, flat paths such as
`results/<sample>` are repointed to that run. Ingestion, gates and report generation read the run
directory, never the mutable flat alias (v1.9.3).

At the end, bacmap creates:

- an immutable `analysis_runs` row + `runs/<run_id>/run_manifest.json`;
- GOM `ANALYSIS` objects (`analysis:<sample>:<run_id>`, per-sample cgMLST profiles, cohort summaries);
- a strain-index row for fast searches;
- a templated HTML report per sample.

## 4. `curate`

`curate` selects one representative run per **isolate**, checks inclusion criteria, removes D4 fields
by construction, and stores a candidate. Publishing requires the release gate and a human signature.

```bash
bacmap task submit --type curate --scope '{"pathogen":"Salmonella"}'
bacmap task show <task_id>          # awaiting_approval when the gate passes
bacmap task approve <task_id> --approver "Jane" --decision approve --signature "jd-2026-10-30"
```

Scope fields:

| Field | Meaning |
|---|---|
| `pathogen` | species filter (substring; case and underscore/space insensitive, v1.10.101 — `Vibrio parahaemolyticus` matches a `Vibrio_parahaemolyticus` verdict, and a legacy genus-only `Salmonella` verdict is matched by `Salmonella enterica`) |
| `strains` | explicit dataset or isolate IDs |
| `representative_dataset` | `{"<isolate>": "<dataset>"}` to override the default newest run |

Selection details:

- Grouping key is `isolate` from samples.tsv (falling back to the dataset ID);
- Default representative is the latest summary mtime with a stable tie-break;
- The candidate records `representative_runs` and `superseded`; excluded isolates carry a reason;
- Inclusion requires a supported species, QC data, isolation date, region and source;
- A typo in `representative_dataset` is reported as `representative_dataset_missing` /
  `representative_isolate_missing`, not silently ignored.

All three scope fields are part of the typed `CurateScope` model (v1.10.101 — `representative_dataset`
was implemented by `build_candidate` but missing from the model, so CLI and plan submissions used to
reject it with `extra_forbidden`).

Plan example:

```json
{"tasks": [{"task_type": "curate", "scope": {"pathogen": "Vibrio parahaemolyticus"}}]}
```

### Previewing before submission (Web, v1.10.101)

A `curate` candidate is a pure read over `results/` + metadata, so the Web console previews it before any
task exists: `POST /api/v1/curate/preview` runs `build_candidate` + the release gate and returns the same
view the approval page later shows (`GET /api/v1/tasks/{id}/baseline-candidate`). In the submission
drawer this is the **scope → preview → submit** flow: pick a pathogen from the combobox, preview the
funnel (scanned / included / excluded / superseded), fix missing metadata inline for `metadata_ok`
rows (a `record` task via the existing wetlab endpoint, merged), switch representative runs inline,
and submit only when at least one strain can be included (`empty_candidate` is blocked). See
[Interfaces → Submitting a task](interfaces.md#submitting-a-task). `bacmap task show <task_id>`
now carries the release-gate JSON in the task message for an awaiting-approval `curate` task.

## 5. `mine`

`mine` lets an agent analyse **already-produced** data with custom Python. The script runs inside a
container with no network; host input paths are registered zero-copy and mounted read-only.

Parameters (those available in a plan):

| Field | Required | Notes |
|---|---|---|
| `objective` | yes | 1–500 characters; what the script should produce |
| `script` | yes | full Python source, ≤20,000 characters; enters the plan hash |
| `input_paths` | no | absolute files/directories to register and mount read-only |
| `sandbox_image` | no | default `docker://python:3.12-slim` |
| `input_data_class` | no | `D2`, `D3` (default) or `D4` |
| `max_repairs` | no | 0–5 (default 0): bounded LLM repair-and-rerun attempts after a failed script |

The script reads `context.json` from its workspace:

```json
{
  "backend": "apptainer",
  "results_dir": "/data/results",
  "gom_db": "/data/gom.sqlite",
  "datasets": {
    "ds-0123456789abcdef": "/input/ds-0123456789abcdef"
  }
}
```

`datasets` is an **object** mapping dataset ID to path. A minimal script:

```python
import json, pathlib, statistics

ctx = json.loads(pathlib.Path("context.json").read_text())
rows = []
for ds_id, root in ctx["datasets"].items():
    for path in pathlib.Path(root).rglob("*.tsv"):
        rows.append({"dataset": ds_id, "file": path.name, "bytes": path.stat().st_size})

out = {"n_files": len(rows), "median_bytes": statistics.median(r["bytes"] for r in rows) if rows else 0}
pathlib.Path("summary.json").write_text(json.dumps(out, indent=2))
```

Files created in the workspace (except `analysis.py` and `context.json`) become artefacts. They pass
the mining gate only after a human signs; unsigned artefacts never enter a report.

`context.json` also carries a read-only `schema` snapshot of `gom.sqlite` (tables and columns) so a
script inspects the structure before writing SQL instead of hard-coding ids or column guesses.

With `max_repairs` > 0, a failed sandbox script is handed back to the configured LLM for a bounded
repair loop: the model returns a full corrected script, the engine re-runs it, and each attempt's
script, diagnosis and stderr are written to the workspace `repairs/attempt-N.*`. Repair content is
checked against `[llm.data_policy]` using the task's `input_data_class` as the ceiling, so a cloud
endpoint at D1 refuses D2+ repair content. Repairs never bypass the mining gate: final artefacts
still need a human signature, and the task record keeps every attempt (failed tasks are evidence,
not garbage).

## 6. `write`

`write` applies the **citation gate** to a complete draft. A citation is accepted only if it matches
an approved local knowledge entry (PMID or DOI).

| Field | Required | Notes |
|---|---|---|
| `objective` | yes | 1–500 characters |
| `draft` | yes | full text, ≤40,000 characters; enters the plan hash |
| `known_citations` | no | **deprecated and ignored**: the citation whitelist is always loaded server-side from approved local-knowledge-base entries, so callers cannot self-fill identifiers to bypass the citation gate |

```json
{
  "tasks": [{
    "task_type": "write",
    "objective": "weekly V. parahaemolyticus brief",
    "draft": "In week 43 ... (PMID:12345678)",
    "known_citations": []
  }]
}
```

Unknown citations cause the task to fail before approval. If an entry is staged but not approved,
approve it first:

```bash
bacmap record knowledge-approve 12
```

## 7. `record`

Record tasks are the only path for metadata, lab results and knowledge. They are auditable and never
modify stores directly. `bacmap_record_data` exposes them over MCP **only** on the `local-trusted`
profile.

| Kind | Required | Optional |
|---|---|---|
| `metadata` | `strain_id`, `fields` | `sample_id` |
| `lab_result` | `strain_id`, `category`, `test_name`, `result` | unit, method, interpretation, standard, tested_date, tested_by, lab, notes |
| `knowledge_import` | `title` | authors, year, source, identifier, content, entry_kind (`literature`/`method`/`report`) |
| `knowledge_approve` | `entry_id` | — |

```bash
bacmap record metadata --strain-id HZCPE-01 \
  --field isolation_date=2026-10-12 --field province=Guangdong --field sample_source=food
bacmap record lab --strain-id HZCPE-01 --category mic \
  --test-name meropenem --result 0.25 --unit mg/L --interpretation S
bacmap record knowledge-import --title "Outbreak paper" --identifier PMID:12345678
bacmap record knowledge-approve 7
```

Metadata fields are whitelisted; unknown keys are rejected. Knowledge approval is **single-shot**:
a later reviewer cannot overwrite the original approver.

## 8. Gates at a glance

| Gate | Trigger | Passes when | Failure mode |
|---|---|---|---|
| `analysis_claims` | analyze end / `bio_verify_result` | species is supported and the optional interpretation text does not contradict pipeline facts | `reject` or `needs_human_review` |
| `baseline_release` | curate end | non-empty, no duplicates, species/date/region/source complete, no D4 leak | `reject`; no release |
| `mining` | mine end + approval | non-empty artefacts, each reproducible, signed by a human | `reject`; task fails |
| `citation` | write end | every PMID/DOI appears in approved knowledge | `reject`; task fails |

Plan confirmation and task approval are **not gates** in this table: they are human actions on a
trusted surface. See [Task engine & gates](../concepts/task-engine.md) for implementation details.

## 9. Reproducibility

Every `analyze` run records resolved config, hashes, tool versions, reference database versions,
seeds, workflow commit and input hashes. Compare two runs:

```bash
bacmap run list
bacmap run show <run_id>
bacmap run compare <run_a> <run_b>
```

`NOT_REPRODUCIBLE` means provenance matched but results differed; `DIFF_ATTRIBUTED` means the
difference is explained by parameters/databases/tools/inputs/workflow.

## 10. Cancellation and recovery

```bash
bacmap task cancel <task_id>
```

Only non-terminal tasks can be cancelled. The engine is built on DBOS: if the process dies, a
restart resumes the workflow from the last completed step; Snakemake resumes from `.snakemake`.
Plan confirmation uses deterministic task IDs, so re-confirming after a crash does not create a
second task.
