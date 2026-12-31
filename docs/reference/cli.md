# CLI reference

The `bacmap` executable has two kinds of top-level entries:

- **`start`** — launches a long-running interface that takes over the terminal or binds a port:
  `bacmap start mcp|web|tui|console`; each interface keeps its own flags;
- **`stop` / `restart`** — lifecycle of the background Web daemon (`bacmap start web -D`);
- **commands** that perform one operation and exit: `overview`, `task`, `plan`, `record`, `run`,
  `gom`, `config`, `imports`, `isolate`, `specimen`, `sample`, `search`, `user`, `personal`,
  `selection`, `research`, `agent`, `stats`, `detect`, `species`, `reference`, `database`,
  `doctor`, `backup`, `restore`, `results`, `events`, `ops`, `completion`,
  `update`.

`--version` prints the program version.

## `bacmap update`

```text
bacmap update [--check] [--list] [--tag TAG] [--repo PATH] [--force]
              [--skip-deps] [--sync-deps] [--no-restart] [--dry-run] [--json] [--home H]
```

Updates follow **release tags only** (`v*`, newest by semantic version) — unpublished commits on
`main` are never installed.

`--check` reports the current tag/commit, the latest release, how far behind it is, whether
dependencies changed, and each database's version plus pending migrations (`--json` for
scripts). `--list` prints the available tags (the current one marked `*`); `--tag vX.Y.Z`
installs a specific release (downgrades allowed with a warning, schema downgrades still
refused). If HEAD already contains commits beyond the latest tag (a development branch) nothing
is switched. A dirty checkout refuses to switch unless `--force` (local changes are
discarded); `pixi install --locked` runs whenever `pixi.toml` / `pixi.lock` / `pyproject.toml`
changed, whenever installed pinned bioinformatics tools (`gmlst`, `gside`, `gspec`, `gseek`,
`gmeta`, `gaxis`) drift from `pixi.toml`, or when `--sync-deps` is passed, syncing `default` and
every other already-installed pixi environment (such as `taxonomy`, `recomb`, `dev`, `web`) with
fallback lookup under `~/.pixi/bin/pixi`; every declared numbered
migration is applied (ADR-13: automatic backup, IMMEDIATE transaction, downgrade refused);
a running web daemon is restarted with the new code unless `--no-restart`. The checkout is
located via `$BACMAP_HOME/install.json` (written by the installer), then the source layout,
then the pixi environment layout; `--repo` overrides.

Running a command group without its sub-command (`bacmap`, `bacmap task`, `bacmap start` …)
behaves like adding `-h` at that level: it prints that level's help and exits `0`, so the next
step is always visible. Genuinely wrong input (an unknown sub-command, a missing required
option) still exits `2` with an argparse error on stderr.

| Common flag | Meaning |
|---|---|
| `--home DIR` | override `BACMAP_HOME` for this command |
| `--json` | print one JSON document (query commands) |
| `--by ACTOR` | audit actor for task/record submissions (default `cli`) |
| `--limit N` | cap list output |
| `--type TYPE` | filter GOM objects (`sample`, `analysis`, `report`, `task`, …) |

## Display language

CLI help and messages follow the display language: the `BACMAP_LANG` environment variable
(`en` | `zh`) takes precedence over `[ui] language` in `config.toml`; the built-in default is
`en`. See [Configuration](configuration.md).

## `bacmap start mcp`

```text
bacmap start mcp [--home H] [--read-only] [--profile {cloud,local-trusted}]
                 [--transport {stdio,http}] [--host H] [--port 8765]
                 [--uds PATH] [--token-env ENV]
```

- stdio is the default; HTTP is Streamable HTTP and requires a bearer token.
- HTTP binds loopback (`127.0.0.1`, `::1`, `localhost`) or a unix socket (`--uds`); any
  non-loopback `--host` is refused at startup (ADR-12).
- `--read-only` removes task/plan write tools.
- `local-trusted` requires `[mcp] allow_local_trusted = true`.

```bash
bacmap start mcp
bacmap start mcp --read-only
bacmap start mcp --profile local-trusted
export BACMAP_MCP_TOKEN="$(openssl rand -hex 24)"
bacmap start mcp --transport http --host 127.0.0.1 --port 8765
bacmap start mcp --transport http --uds /run/bacmap-mcp.sock
```

## `bacmap start web`

```text
bacmap start web [--home H] [--host 127.0.0.1] [--port 8800] [--token-env BACMAP_WEB_TOKEN]
```

Binds loopback by default. A non-loopback host without a token refuses to start.
The `Host` header must be a loopback name, the bind address (the machine's hostname for
`0.0.0.0`/`::`) or listed in `BACMAP_WEB_ALLOWED_HOSTS`; other hosts (e.g. a LAN IP after
`--host 0.0.0.0`) get `400` (DNS-rebinding protection).

```bash
bacmap start web
BACMAP_WEB_TOKEN=secret bacmap start web --host 0.0.0.0 --port 8800
BACMAP_WEB_ALLOWED_HOSTS=192.168.1.20,bacmap.lab.example BACMAP_WEB_TOKEN=secret \
  bacmap start web --host 0.0.0.0
BACMAP_WEB_AUTH=cookie BACMAP_WEB_TOKEN=secret bacmap start web
```

`-D/--daemon` runs it in the background (PID `$BACMAP_HOME/web.pid`, log
`$BACMAP_HOME/web.log`); manage it with `bacmap stop` / `bacmap restart`.

## `bacmap stop` / `bacmap restart`

```text
bacmap stop    [web] [--home H] [--timeout 10]
bacmap restart [web] [--home H] [--timeout 10] [--host H] [--port P] [--token-env ENV]
```

Stop/restart the background Web daemon. `stop` is idempotent: it removes stale PID files and
returns 0 when nothing is running; SIGTERM first, SIGKILL after `--timeout` seconds. `restart`
stops the daemon (if running) and starts it again with the options recorded at the last daemon
start (`$BACMAP_HOME/web.daemon.json`), so the port and token env survive without retyping;
`--host/--port/--token-env` override the recorded values.

```bash
bacmap start web -D --port 8899
bacmap restart            # same port 8899
bacmap stop
```

## `bacmap start tui` / `bacmap start console`

```bash
bacmap start tui
bacmap start console
```

TUI keys and slash commands are documented in [Interfaces](../guide/interfaces.md). `console` is a
numbered menu.

## `bacmap overview`

```bash
bacmap overview
bacmap overview --json
```

Read-only summary: versions, paths, data policy, endpoints, sandbox, task counts.

## `bacmap task`

```text
bacmap task list|ls [--limit N] [--home H] [--json]
bacmap task show <task_id> [--json]
bacmap task submit --type {analyze,reanalyze,curate}
                    (--samples IDS | --fasta-dir DIR | --fastq-dir DIR)
                    [--species CODE] [--scope JSON] [--annotation|--no-annotation]
                    [--species-mode MODE]
                    [--species-escalation|--no-species-escalation]
                    [--species-mode-max {marker,ani,mash,sourmash,gtdbtk,all}]
                    [--species-db [LAYER:]NAME_OR_PATH ...]
                    [--taxonomy-validation|--no-taxonomy-validation]
                    [--panel-databases DB1,DB2,...]
                    [--resource-profile auto|low|balanced|max] [--by ACTOR] [--json]
bacmap task approve <task_id> --approver NAME --decision {approve,reject}
                    --signature SIG [--comment TEXT]
bacmap task cancel <task_id>
```

Examples:

```bash
bacmap task list
bacmap task show 3f9c2a1b
bacmap task submit --type analyze --samples SAM-001,SAM-002
bacmap task submit --type analyze --fasta-dir /data/genomes --species VPA
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN
bacmap task submit --type analyze --samples SAM-001 --no-annotation
bacmap task submit --type analyze --samples SAM-001 --resource-profile low
bacmap task submit --type analyze --samples SAM-001 --panel-databases vfdb,victors,resfinder
bacmap task submit --type analyze --samples SAM-001 --species-mode ani
bacmap task submit --type analyze --samples SAM-001 --species-mode marker+ani --species-db marker:cpin --species-db ani:default
bacmap task submit --type analyze --samples SAM-001 --species-mode all
bacmap task submit --type analyze --samples SAM-001 --species-escalation --species-mode-max gtdbtk
bacmap task submit --type analyze --samples SAM-001 --taxonomy-validation
# Re-run only MLST on an existing run; a new immutable run is produced
bacmap task submit --type reanalyze --samples SAM-001 --steps mlst
bacmap task submit --type reanalyze --samples SAM-001 --steps mlst --base-run <run_id>
bacmap task submit --type curate --scope '{"pathogen":"Salmonella"}'
bacmap task approve 3f9c2a1b --approver "Jane" --decision approve --signature "jd-2026-10-30"
bacmap task cancel 3f9c2a1b
```

Only `analyze`/`curate` can be submitted from the CLI. `mine`/`write` are plan-only; `record` has
`--no-annotation` skips Bakta/eggNOG for this task; the report records the annotation step as disabled.
The species/validation flags (`--species-mode` accepting single tiers or `+` combinations, `--species-escalation`, `--species-mode-max`,
`--species-db`, `--taxonomy-validation`) apply only to `analyze`; omitted values inherit the deployed workflow config.
See [Species identification and assembly validation](../guide/tasks.md#species-identification-and-assembly-validation).
its own command.

## `bacmap baseline`

```text
bacmap baseline list|ls [--home H] [--json]
bacmap baseline show <version> [--home H] [--json]
```

Read-only views of the local epidemiological feature library (ADR-19 `baseline_releases`): `list`
prints every released version (newest first: version, published at, created by, included/excluded
counts, scope); `show` prints one version's included strains and the aggregated snapshot
(pathogen × year × region × source). Neither output contains the approval `signature`. The Web
console's **特征库** page (`/console/baselines`) shows the same data plus the pending curate
candidates and a "build new version" entry.

```bash
bacmap baseline list
bacmap baseline show 2 --json
```

## `bacmap plan`

```text
bacmap plan list|ls [--limit N]
bacmap plan show <plan_id> [--version N]
bacmap plan confirm <plan_id> [--version N] [--hash PREFIX]
bacmap plan reject <plan_id> --version N --reason TEXT
```

`--hash` accepts a unique prefix of at least 12 hex characters. Without it, `confirm` prints the plan
and asks interactively. `reject` only works on an unconfirmed plan.

```bash
bacmap plan show 9a3f2c1b7d4e4f60
bacmap plan confirm 9a3f2c1b7d4e4f60 --version 1 --hash c1d2e3f4a5b6
bacmap plan reject 9a3f2c1b7d4e4f60 --version 1 --reason "wrong sample"
```

## `bacmap record`

```text
bacmap record metadata --strain-id ID [--sample-id ID] [--field k=v ...] [--by ACTOR]
bacmap record lab --strain-id ID --category CAT --test-name NAME --result VALUE
                  [--unit U] [--method M] [--interpretation I] [--standard S]
                  [--tested-date D] [--tested-by WHO] [--lab LAB] [--notes TEXT]
bacmap record knowledge-import --title TITLE [--authors A] [--year Y] [--source S]
                               [--identifier ID] [--content TEXT]
                               [--entry-kind {literature,method,report}]
bacmap record knowledge-approve <entry_id>
bacmap record import <file.xlsx|file.csv|file.tsv>
                    [--specimen-sheet NAME] [--isolate-sheet NAME]
                    [--library-sheet NAME] [--lab-sheet NAME]
                    [--lab-subject {auto,isolate,specimen}]
                    [--dry-run] [--by ACTOR] [--json]
```

`record import` submits all metadata/lab rows from one workbook as a single `record`
task (`kind=batch`). The whole file is validated first; a missing strain/required column
rejects it. See [Data & identity](../guide/data.md#5-records-metadata-lab-results-and-knowledge)
for columns and examples.


## `bacmap user`

```text
bacmap user list|ls [--home H] [--json]
bacmap user create <username> --role {admin,researcher,analyst,user} [--password P] [--display-name N]
bacmap user set-role <username> {admin,analyst,user}
bacmap user disable <username> [--enable]
bacmap user passwd <username> [--password P]
bacmap user token create <username> [--name N] [--expires-days D] [--json]
bacmap user token list <username> [--json]
bacmap user token revoke <username> <token-id>
```

Local accounts live in `$BACMAP_HOME/data/bacmap.sqlite`. Create the first administrator
from a local shell (there is no anonymous Web registration); omitted passwords are prompted.
Enable account mode with:

```bash
bacmap user create admin --role admin
export BACMAP_WEB_AUTH=accounts
bacmap start web
```

API tokens start with `bm_...`, are shown once, and inherit the account role; use them for
scripts/API clients (the local CLI needs no token). See [Multi-user accounts](../concepts/accounts.md) for data visibility.

## `bacmap imports`

```text
bacmap imports list|ls [--status STATUS] [--kind import|edit] [--limit N] [--json]
bacmap imports prune [--days 30] [--dry-run] [--json]
```

`list` shows file imports and user edit proposals; `prune` marks overdue
`pending_review` rows as `expired` and deletes older terminal proposals plus their local
upload directories (`--dry-run` reports only). Review still happens in the Web console
(`/console/imports`) or via the API.

## `bacmap personal`

```text
bacmap personal init [--rotate] [--json]
bacmap personal status [--json]
bacmap personal rotate [--json]
```

Access-key management for personal mode (single user, full features). `init` generates
`bk_...` and the built-in `owner` (admin); the key is shown once and `personal.json`
stores only its scrypt hash (0600). Rotation invalidates the old key immediately. Enable:

```bash
bacmap personal init
export BACMAP_WEB_AUTH=personal
bacmap start web
```

## `bacmap specimen`

```text
bacmap specimen list|ls [--limit N] [--home H] [--json]
bacmap specimen show <specimen_id> [--home H] [--json]
bacmap specimen import <map.tsv> [--by {dataset,isolate}] [--dry-run]
bacmap specimen assign --specimen ID [--dataset D ...] [--isolate I ...]
bacmap specimen backfill [--dry-run]
bacmap specimen delete <specimen_id> [--force]
bacmap specimen assign-owner <specimen_id> <username>
bacmap specimen assign-owner <specimen_id> --clear
```

A specimen is the unique submission ID; it owns 0..N isolates, and each isolate may have several
libraries. The ID may be empty (lab has not supplied it yet) and backfilled with `import`/`assign`.

`backfill` links every isolate without a specimen to a **same-name** specimen (created on demand,
`origin=backfill`) and mirrors the ID into the `samples.tsv` `specimen` column. It is idempotent and
only fills empty links; use `--dry-run` to preview the candidate count.

```bash
bacmap specimen assign --specimen A03-SN-001 --dataset 26SAL0501 --dataset 26SAL0501__ont
bacmap specimen delete A03-SN-001            # empty specimens only; fails when isolates are linked
bacmap specimen delete A03-SN-001 --force    # unlink isolates first (isolates/data are kept), then delete
```

`delete` removes the specimen row (ID/origin/note) and clears the `specimen` cells in
`samples.tsv`; isolates, sequencing data and analysis results are always kept.

## `bacmap research`

```text
bacmap research list|ls [--limit N] [--json]
bacmap research show <session_id> [--json]
bacmap research create --run-id ID --gene NAME --test-name NAME
                       [--profile open-test|research|publication]
                       [--study ID] [--cohort ID] [--plan ID]
                       [--by ACTOR] [--json]
bacmap research artifact <session_id> {figure|report|manuscript|figure_spec|figure_custom|figure_manifest}
bacmap research figure recipes [--executable-only] [--json]
bacmap research figure runtimes [--json]
bacmap research figure spec <session_id> [--json]
bacmap research figure render <session_id> [--recipe ID] [--by ACTOR] [--json]
bacmap research figure template [--output FILE] [--json]
bacmap research figure draft <session_id> --path FILE [--note TEXT]
bacmap research figure drafts <session_id>
bacmap research figure feedback <draft_id> --text TEXT
bacmap research figure finalize <draft_id> [--recipe ID] [--code FILE]
bacmap research figure reject <draft_id> [--note TEXT]
bacmap research figure attach <session_id> --path FILE [--code FILE] [--spec FILE]
                              [--renderer agent-script|bacmap-deterministic] [--recipe ID]

bacmap research phylo profile --alignment FILE [--dates FILE] [--partitions A,B]
bacmap research phylo plan --profile FILE [--goal ml|bayesian]
bacmap research phylo validate --profile FILE --plan FILE
bacmap research phylo xml --profile FILE --plan FILE --alignment FILE -o XML [--validate]
bacmap research phylo iqtree --plan FILE --alignment FILE [--prefix P]

bacmap research stats logistic --data FILE --outcome COL --predictors A,B
bacmap research stats power --p1 P --p2 P [--alpha A] [--power P] [--ratio R]
                             [--baseline P --odds OR] [--n1 N --n2 N]
                             [--session ID] [--home DIR] [--json]
bacmap research stats validate --derivation ID --validation ID [--alpha A] [--json]
bacmap research advstats render --method M --data FILE [--outcome C] [--treatment C]
                                [--predictors A,B] [--confounders A,B] [--group C]
                                [--time C] [--event C] [--output FILE]
bacmap research package <study_id> --out DIR

bacmap research ask "QUESTION" [--max-class 2] [--no-checkpoints] [--out FILE]
bacmap research dag catalog [--json]
bacmap research dag validate FILE [--json]
bacmap research dag submit FILE [--rationale TEXT] [--home DIR] [--json]
bacmap research dag nodes <task_id> [--home DIR] [--json]
bacmap research dag artifacts <task_id> [--home DIR] [--json]
bacmap research dag report <task_id> [--home DIR]
bacmap research dag export <task_id> --out DIR [--home DIR] [--json]
bacmap research dag replay <task_id> --node ID [--home DIR] [--json]
bacmap research dag gc [--keep-days N] [--apply] [--home DIR] [--json]
bacmap research dag resume <task_id> [--home DIR]

bacmap research request create --question TEXT [--run-id ID]... [--gene NAME]
                              [--test-name NAME] [--analysis association|logistic|phylo|figure]
bacmap research request list [--status proposed|approved|rejected]
bacmap research request show <request_id>
bacmap research request approve <request_id> [--members JSON] [--spec JSON]
bacmap research request reject <request_id> [--note TEXT]

bacmap research evidence <identifier>

bacmap research analysis list --study ID [--type TYPE]
bacmap research analysis show <analysis_id>
bacmap research analysis save --study ID --type TYPE --result FILE [--params FILE]
                                 [--input PATH]... [--title TEXT] [--note TEXT]

bacmap research reference add --title TEXT [--doi D] [--pmid P] [--authors A]
                               [--journal J] [--year Y] [--abstract TEXT] [--url U]
bacmap research reference ls|list [--q TEXT] [--limit N]
bacmap research reference show <reference_id>
bacmap research reference link <claim_id> <reference_id> [--role supporting|...]
bacmap research reference unlink <claim_id> <reference_id>
bacmap research reference for-claim <claim_id>
bacmap research reference lookup [--doi DOI] [--pmid PMID]

bacmap research reference import <file> [--format auto|bibtex|ris]
bacmap research reference lookup [--doi DOI] [--pmid PMID]

bacmap research reference import --text TEXT [--format auto|bibtex|ris]

bacmap research reference export [--claim ID] [--q TEXT]
                                 [--format bibtex|ris|markdown|vancouver|apa]
                                 [--out FILE]

bacmap research study create --question TEXT [--pathogen SCOPE] [--data-class 0-4]
bacmap research study ls|list [--limit N]
bacmap research study show <study_id>

bacmap research hotspot ls|list [--limit N] [--include-archived]
bacmap research hotspot create --title TEXT [--question TEXT] [--tags A,B]
bacmap research hotspot show <hotspot_id> [--match-limit N]
bacmap research hotspot scan <hotspot_id>
bacmap research hotspot mining <hotspot_id> [--background all|same_species]
                                 [--queryer ID] [--min-matches N]
bacmap research hotspot promote <hotspot_id> [--question TEXT] [--no-plan]

bacmap research hotspot report <hotspot_id> [--background all|same_species]
                                 [--queryer ID] [--min-matches N] [--out FILE]
bacmap research hotspot reports <hotspot_id> [--limit N]

bacmap research hotspot seen <hotspot_id> [--match-id ID ...] [--by USER]
bacmap research match dismiss <match_id> [--by USER]

bacmap research hotspot claim <hotspot_id> --study ID --wording TEXT
                               [--type observation|association|...] [--level E0-E4]
                               [--report REPORT_ID]

bacmap research queryer add <hotspot_id> --name NAME --dsl JSON|FILE [--no-backfill]
bacmap research queryer ls|list <hotspot_id>
bacmap research queryer update <queryer_id> [--name NAME] [--dsl JSON|FILE]
                                 [--active|--inactive]
bacmap research queryer scan <queryer_id>
bacmap research queryer delete <queryer_id>

bacmap research cohort create --study ID --members FILE [--name NAME] [--rules JSON]
bacmap research cohort preview --study ID --members FILE
bacmap research cohort freeze <cohort_id>
bacmap research cohort ls|list [--study ID]

bacmap research plan create --study ID --cohort ID --spec JSON|FILE
bacmap research plan update <plan_id> --spec JSON|FILE
bacmap research plan freeze <plan_id>
bacmap research plan run <plan_id>

bacmap research claim export <claim_id> [--out FILE]
bacmap research claim exports <claim_id> [--limit N]

bacmap research claim show <claim_id>

bacmap research claim from-session <session_id> --wording TEXT [--level E2]

bacmap research claim create --study ID --type association --wording TEXT --level E2
bacmap research claim review <claim_id> --decision support|challenge|reject|approve
bacmap research claim ls|list [--study ID]

bacmap research experiment record --plan ID --status success|failed|negative|deviated
                                   [--run-id ID ...] [--outcome JSON] [--deviation TEXT]
bacmap research experiment ls|list [--study ID] [--plan ID]
bacmap research publication <study_id> [--json]

bacmap research benchmark {amr|bvbrc|osf|verify-bvbrc|verify-osf} [--data DIR]

bacmap research outbreak --events FILE [--min-count N]
bacmap research sensitivity --table a,b,c,d [--strata JSON|FILE]
bacmap research explore --study ID --cases FILE
                        [--max-tests N] [--max-candidates N] [--min-n N] [--max-q Q]
```

P1 creates a deterministic AMR association draft from an existing run. `open-test` output is
`TEST/UNVERIFIED`; `research`/`publication` output is `REVIEW REQUIRED`.

P2 adds the full object lifecycle: Study → frozen Cohort → frozen AnalysisPlan → Experiment
ledger → Claim review → publication-readiness (G0–G3). `--members`, `--spec`, `--rules`,
`--evidence` and `--outcome` accept inline JSON or a JSON file. `cohort create` also accepts a
whole `cohort_members.json` object (the `members` array is used).

## `bacmap selection`

```text
bacmap selection path [--selection PATH] [--home H] [--json]
bacmap selection options [--tool gspec|gmlst|all] [--species CODE] [--datadir DIR]
                         [--selection PATH] [--downloaded-only] [--home H] [--json]
bacmap selection show [--species CODE] [--selection PATH] [--diff] [--home H] [--json]
bacmap selection validate [PATH] [--datadir DIR] [--downloaded-only] [--home H] [--json]
bacmap selection select [--tool gspec|gmlst|all] [--species CODE] [--databases A,B]
                        [--modes mlst,cgmlst] [--schemes mlst=NAME,cgmlst=NAME]
                        [--from-json FILE] [--from-yaml FILE] [--selection PATH]
                        [--mode extend|replace] [--yes] [--dry-run] [--home H] [--json]
```

Inspect and edit the `tool_selection.yaml` overlay (see
[Configuration §13](configuration.md#13-tool-reference-selection-tool_selectionyaml)):

- `path` prints the overlay path actually resolved (explicit → env → home; nothing is created);
- `options` merges the live catalogs (gspec `db list --json`, gmlst `scheme list -f json`) with
  the current selection and emits one JSON document — the same document the read-only MCP tool
  `bio_tool_selection_options` returns;
- `show` prints the effective species mapping; `--diff` compares it with the registry defaults;
- `validate` rejects unknown databases/schemes, mode/scheme mismatches, undownloaded schemes,
  cgmlst/wgmlst conflicts, cluster databases on read input and license violations; a bad
  selection exits `1`;
- `select` builds the selection interactively, from flags, or from `--from-json`/`--from-yaml`,
  validates it, then writes atomically (`.bak` keeps the previous document); `--dry-run` prints
  only.

`bacmap db ...` is the same parser with `--tool gspec` fixed, kept as the gspec-only alias:
`bacmap db path|options|show|validate|select`.

```bash
bacmap selection options --tool all --json | jq '.species[0]'
bacmap selection show --diff
bacmap selection select --tool gspec --species VPA --databases vpa_ok,vpa_pai
```

## `bacmap agent`

```text
bacmap agent list [--json]
bacmap agent export --harness NAME [--format instructions|mcp-config|skill] [--role ROLE] [--json]
bacmap agent install --harness NAME [--scope project|user] [--target DIR]
                      [--with-skills] [--inline-skills] [--inline-role ROLE]
                      [--force] [--json]
bacmap agent doctor [--target DIR] [--json]
```

Generates the thin adapter files for a user-selected agent harness. The source of truth stays
in bacmap (MCP instructions, role prompts and `skill://` resources); installed files are
guidance, not permissions.

- `list` prints the supported harnesses and their config format;
- `export` prints instructions, an MCP configuration snippet or one role's `SKILL.md`;
- `install` writes the harness instructions and `.bacmap-agent.json`; it is idempotent and
  refuses to overwrite a user file without `--force`; `--with-skills` also writes
  `.bacmap/skills/<role>/SKILL.md`;
- `doctor` verifies file hashes and warns when the installed content or bacmap version differs.

## `bacmap config`

```text
bacmap config init [--user|--project] [--force]
bacmap config path [--json]
```

- default writes `$BACMAP_HOME/config.toml`;
- `--user` writes `$XDG_CONFIG_HOME/bacmap/config.toml` (default `~/.config/bacmap/config.toml`);
- `--project` writes `./config.toml`; in source checkouts this file is gitignored and requires
  `BACMAP_CONFIG="$PWD/config.toml"`;
- the template is `config.example.toml` at the repository root;
- `path` prints the file bacmap currently reads.

## `bacmap run`

```text
bacmap run list|ls [--limit N] [--json]
bacmap run show <run_id> [--json]
bacmap run compare <run_a> <run_b> [--json]
bacmap run purge <run_id> [--dry-run] [--json]
```

`purge` deletes only the run's physical artifacts (`results/runs/<task_id>/`) and keeps the
immutable run record, `run_manifest.json` hash and GOM objects. It refuses while the task is
active and when the run is still the latest result for any sample; `--dry-run` reports files/bytes.


```bash
bacmap run compare 4f2c... 9a31...
```

## `bacmap gom`

```text
bacmap gom list|ls [--type TYPE] [--limit N] [--json]
bacmap gom show <object_id> [--version N] [--json]
```

Object types: `sample`, `analysis`, `report`, `workflow`, `plugin`, `knowledge`, `task`.

## `bacmap isolate`

```text
bacmap isolate list|ls [--json]
bacmap isolate show <isolate_id> [--json]
bacmap isolate delete <isolate_id> [--home H] [--json]
```

`delete` only accepts an **empty isolate** (no libraries, metadata, lab results, GOM objects or
run records); otherwise it refuses and reports the linked counts. It never cascades.

## `bacmap sample`

```text
bacmap sample ls [--json]
bacmap sample show <sample_id> [--json]
```

`sample` IDs are dataset IDs; output is derived from the latest summary.

## `bacmap search`

```text
bacmap search [--query TEXT] [--serotype TEXT] [--st ST] [--gene GENE]
              [--home H] [--json]
```

```bash
bacmap search --query Salmonella
bacmap search --serotype Typhimurium --st 19 --gene blaCTX-M-15
```

## `bacmap database`

```text
bacmap database status [--samples IDS] [--annotation|--no-annotation] [--home H] [--json]
```

Read-only preflight for an analyze run: Bakta/eggNOG (unless disabled), AMRFinderPlus,
gmlst schemes, gspec databases and SNP reference genomes. It never downloads; missing
resources are printed with the exact install command and the exit code is `1`.

Besides `missing`, the output carries `decisions` (v1.10.46): typing schemes the catalog
has for these species but that were never declared in the registry or `tool_selection.yaml`.
Such a gap does **not** fail the task (skipping MLST may be deliberate), but it must be
visible — otherwise the step is written as `NO_SCHEME` and becomes indistinguishable from
"this species has no MLST". Each item carries its `gmlst scheme download` command, and a
`bacmap selection select` hint when the scheme is cached but still undeclared.

## `bacmap doctor`

```text
bacmap doctor [--json]
```

Checks home, database, sandbox, LLM, disk and tools. Exit code `1` only for `fail`.

## `bacmap backup` / `bacmap restore`

```text
bacmap backup --out FILE [--with-results]
bacmap restore --from FILE [--home DIR] [--force]
```

See [Operations](../operations/index.md).

## `bacmap results`

```text
bacmap results migrate [--dry-run]
bacmap results reindex [--dry-run] [--force] [--backfill-metadata] [--json]
```

`migrate` moves legacy flat result directories into `runs/legacy-<name>/` and replaces them
with links. `reindex` backfills `strain_genotype_index` from existing final summaries (for results
created outside the current analyze task/ingest path); existing strains are skipped unless
`--force`. It does not create GOM objects or change results.

## `bacmap pipeline`

```text
bacmap pipeline list|ls [--json]
bacmap pipeline modules [--json]
bacmap pipeline show <name_or_yaml> [--yaml] [--json]
bacmap pipeline validate <name_or_yaml> [--json]
bacmap pipeline apply <file.yaml> [--name NAME] [--set-default] [--json]
bacmap pipeline set-default <name> [--json]
bacmap pipeline export <name> [-o FILE]
bacmap pipeline delete <name> [--json]
```

Define, validate, and manage declarative Snakemake `analyze` pipeline templates
(`bacmap.pipeline/1`, stored in `$BACMAP_HOME/config/pipelines/`):

- Built-in presets (`full`, `fast-surveillance`, `qc-assembly-only`) are read-only; admins may save
  custom YAML templates and set any valid template as the default `analyze` pipeline.
- Local admin-placed custom `.smk` modules under `$BACMAP_HOME/workflows/custom_rules/`
  (`<name>.smk` + `<name>.module.yaml`) are automatically discovered and validated for port
  compatibility and path confinement.
- Per-task override: `bacmap task submit --type analyze --pipeline <name_or_yaml> ...`.

## `bacmap trace`

```text
bacmap trace export <sample_id> [-o PATH] [--lab CODE] [--no-cgmlst] [--no-skf] [--tag K=V ...] [--json]
bacmap trace list|ls [--limit N] [--json]
bacmap trace show <bundle_id_or_path> [--alleles] [--max-alleles N] [--json]
bacmap trace compare <bundle_path_or_id> [--max-cgmlst N] [--max-snps N] [--top-n N] [--prefilter auto|cgmlst|st|none] [--prefilter-cgmlst-max N] [--json]
```

Cross-lab desensitized traceability bundles (Mode A, `.bacmap-trace.zip`):

- `export` packages a sample's cgMLST allele profile (`cgmlst_profile.json`) and/or CheckM2+gside
  gate-passed SKA2 `.skf` sketch (`sketch.skf`) with SHA256 hashes and D1/D2 whitelisted tags
  (`year`/`region`/`source_type`/`serotype`/`note`; D3/D4 PII keys are stripped) into
  `$BACMAP_HOME/exports/trace/` (or `-o PATH`).
- `list` / `show` query and SHA256-verify exported bundle files (including cgMLST scheme/loci,
  optional `--alleles`, and SKF profile key/size).
- `compare` runs an **ephemeral read-only** dual-modality comparison (`cgMLST` same-scheme +
  `SKA2` same-species/same-`profile_key`) against this lab's local database without writing to
  `gom.sqlite` or `snv.sqlite`. Under default `--prefilter auto`, SKA2 candidates are first
  narrowed by cgMLST distance (`<= --prefilter-cgmlst-max`, default `100`, falling back to
  matching `mlst_st` when cgMLST is absent, while preserving untyped local isolates to avoid false
  negatives).

## `bacmap events`

```text
bacmap events prune --days N [--json]
```

`--days 0` deletes all events. Gate approvals and run records are unaffected.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success |
| 1 | operation failed or `doctor` found a `fail` |
| 2 | argument parsing error |
