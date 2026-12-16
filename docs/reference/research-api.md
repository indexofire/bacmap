# Research API (P1)

All routes are under `/api/v1/research` and use the same authentication as the Web console.
Research content is **D2** (single-strain AMR/phenotype) and is only available to profiles that
allow D2.

## Worklist

```http
GET /api/v1/research/worklist
```

Returns `{claims, plans, hotspots, imports, task_approvals, totals}`: proposed/supported
Claims, draft plans, hotspots with unread matches (per user), pending import proposals and
tasks awaiting approval. Requires `research.read`; each section is filtered to items the
principal can act on.

## Capabilities

```http
GET /api/v1/research/capabilities?profile=open-test
```

```json
{
  "profile": "open-test",
  "statuses": ["complete_test", "review_required", "reviewed"],
  "artifacts": ["figure", "report", "manuscript"],
  "description": "P1 Research Workbench: ..."
}
```

## Sessions

```http
GET  /api/v1/research/sessions?limit=50
POST /api/v1/research/sessions
GET  /api/v1/research/sessions/{session_id}
GET  /api/v1/research/sessions/{session_id}/ledger
```

Create body:

```json
{
  "run_id": "9a31c2...",
  "gene": "blaKPC-33",
  "test_name": "meropenem",
  "profile": "open-test"
}
```

Response (abridged):

```json
{
  "session": {
    "session_id": "rs-0123456789ab",
    "run_id": "9a31c2...",
    "gene": "blaKPC-33",
    "test_name": "meropenem",
    "profile": "open-test",
    "status": "complete_test",
    "label": "TEST/UNVERIFIED",
    "data_class": 2
  },
  "stat": {
    "table": {
      "gene_pos_resistant": 6,
      "gene_pos_susceptible": 1,
      "gene_neg_resistant": 2,
      "gene_neg_susceptible": 7
    },
    "odds_ratio": 21.0,
    "ci_low": 1.8,
    "ci_high": 244.0,
    "p_value": 0.04,
    "n": 16,
    "diagnostics": []
  },
  "artifacts": [
    {"kind": "figure", "path": ".../figure.svg", "sha256": "..."},
    {"kind": "report", "path": ".../report.md", "sha256": "..."},
    {"kind": "manuscript", "path": ".../manuscript.md", "sha256": "..."}
  ]
}
```

## Generic association sessions (multi-run / multi-exposure / multi-outcome)

`POST /api/v1/research/sessions` also accepts a generic `spec`:

```json
{
  "analysis_type": "association",
  "cohort_id": "cohort-...",
  "study_id": "study-...",
  "profile": "research",
  "spec": {
    "cohort_id": "cohort-...",
    "exposures": [
      {"kind": "gene", "name": "blaKPC-33"},
      {"kind": "metadata", "name": "sample_source", "value": "clinical"},
      {"kind": "serotype", "name": "serotype", "value": "O3:K6"}
    ],
    "outcomes": [{"test_name": "meropenem"}, {"test_name": "ciprofloxacin"}],
    "multiple_testing": "bh"
  }
}
```

- Data scope: `cohort_id` (recommended; members may span runs) or `run_ids` / `run_id`.
- Exposure kinds: `gene`, `plasmid`, `serotype`, `mlst_st`, `species`, `metadata`.
- Metadata/categorical exposures require `value`; gene/plasmid exposures use presence.
- Outcomes are binary susceptibility test names from `lab_results`.
- `multiple_testing`: `bh` (default) or `none`.

The response adds `result.rows`, one row per exposure × outcome (OR/CI, p, BH q, n);
`stat` remains for legacy single-gene sessions. Generic sessions produce `report.md` and
`manuscript.md`.

## Artifacts

```http
GET /api/v1/research/sessions/{session_id}/figure.svg
GET /api/v1/research/sessions/{session_id}/report.md
GET /api/v1/research/sessions/{session_id}/manuscript.md
```

`figure.svg` is `image/svg+xml`; reports are `text/markdown`. The three artifacts are immutable for a
given session; a new analysis creates a new session.

## Research hotspots and queryers

Reads require `research.read`; hotspot/queryer writes require `research.hotspot_manage`;
scanning and promotion require `research.mine`. In accounts mode these permissions belong
to `researcher` and `admin`; `analyst` can read but cannot create or mine.

```http
GET /api/v1/research/hotspots?limit=100&include_archived=false
POST /api/v1/research/hotspots
```

```json
{"title": "Carbapenem resistance", "question": "New NDM/KPC combinations?", "tags": ["AMR"]}
```

```http
GET /api/v1/research/hotspots/fields
```

Returns the controlled field registry (`key`, `label`, `kind`, `ops`, `source`). Clients
must not invent fields; the server rejects unknown fields/operators with `400`.

```http
POST /api/v1/research/hotspots/preview
```

```json
{"dsl": {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]}}
```

Returns `{count, scanned, fields, items, warnings}` without writing anything.

```http
POST /api/v1/research/hotspots/translate
```

```json
{"question": "Find K. pneumoniae from Guangdong with NDM or KPC and meropenem resistance"}
```

The LLM only produces the DSL; the response is `{dsl, explanation, warnings}` and the DSL
still passes server-side validation. If no LLM endpoint is available the route returns
`503` and the client should fall back to the structured editor.

```http
GET    /api/v1/research/hotspots/{hotspot_id}
PATCH  /api/v1/research/hotspots/{hotspot_id}
POST   /api/v1/research/hotspots/{hotspot_id}/queryers
PATCH  /api/v1/research/queryers/{queryer_id}
DELETE /api/v1/research/queryers/{queryer_id}
POST   /api/v1/research/queryers/{queryer_id}/scan
POST   /api/v1/research/hotspots/{hotspot_id}/scan
GET    /api/v1/research/hotspots/{hotspot_id}/matches?unseen_only=true
POST   /api/v1/research/hotspots/{hotspot_id}/seen
POST   /api/v1/research/matches/{match_id}/dismiss
POST   /api/v1/research/hotspots/{hotspot_id}/promote
GET    /api/v1/research/hotspots/unread
```

Unread/seen state is per user: `seen_at` in match responses is the requesting user's read
time, `unseen_only=true` filters by that user, and legacy global `seen_at` values count as
read. `POST /seen` marks the requesting user's matches; it does not affect other users.

Promotion (`POST /research/hotspots/{id}/promote`) accepts
`{match_ids?, question?, create_plan: true}`. It creates a Study + Cohort and, when
`create_plan` is true and at least one AMR gene is available, freezes the cohort and creates
a draft AnalysisPlan whose exposures are the top enriched genes and whose outcomes are lab
tests with both R and S in the match set. The response includes `plan` and `plan_warnings`;
the plan is not frozen and must be reviewed before running. `PATCH /research/plans/{id}`
updates a draft plan spec (recomputes `plan_hash`); frozen plans return `409`.

Creating a queryer performs a historical backfill. The Web daemon then re-evaluates only
the strains affected by each successful `analyze`/`reanalyze`/`record` task; matches are
deduplicated by `(queryer_id, queryer_version, subject_id, run_id)`. Promotion creates a
Study + Cohort from the current match set.

```http
GET /api/v1/research/hotspots/{hotspot_id}/mining?background=all|same_species&min_matches=2
```

Returns a descriptive mining summary for the current match set:

```json
{
  "n_matches": 12,
  "n_unique_strains": 12,
  "n_background": 480,
  "genes": {
    "distribution": [{"name": "blaNDM-5", "count": 9, "pct": 75.0}],
    "enrichment": [{
      "gene": "blaNDM-5", "in_matches": 9, "match_pct": 75.0,
      "in_background": 4, "background_pct": 0.8,
      "odds_ratio": 361.0, "ci_low": 42.0, "ci_high": 3100.0,
      "p_value": 1e-9, "q_value": 2e-8, "lift": 93.75
    }]
  },
  "gene_pairs": [{"genes": ["blaKPC-2", "blaNDM-5"], "count": 4, "pct": 33.3}],
  "species": [], "mlst_st": [], "province": [], "sample_source": [], "temporal": [],
  "warnings": [],
  "guard": "Descriptive screening only..."
}
```

`background=all` compares against all indexed strains not in the match set;
`background=same_species` keeps only the species present in the match set. q-values are
Benjamini–Hochberg across tested genes and are for ranking only; the endpoint never writes
Claims or changes evidence levels.

```http
POST /api/v1/research/hotspots/{hotspot_id}/report
```

```json
{"queryer_id": null, "background": "same_species", "min_matches": 2}
```

Renders a Markdown report, writes it under
`$BACMAP_HOME/research/hotspots/<hotspot_id>/reports/<report_id>.md` (0600), records the
SHA256 and returns `{report_id, sha256, path, summary, download_url, ...}`. Requires
`research.mine` (researcher/admin) and CSRF.

```http
GET /api/v1/research/hotspots/{hotspot_id}/reports?limit=20
GET /api/v1/research/hotspots/{hotspot_id}/report.md[?report_id=...]
```

Lists report history or returns the latest/specific Markdown (attachment). Reads require
`research.read`. Reports exclude patient identity fields and are descriptive screening
artifacts, not Claims.

```http
POST /api/v1/research/hotspots/{hotspot_id}/claim
```

```json
{"study_id": "study-...", "claim_type": "observation",
 "wording": "NDM enrichment observed", "evidence_level": "E1",
 "report_id": "hreport-..."}
```

Creates a **proposed** Claim in the Study, with the report id + SHA256 in `evidence` and
`SUPPORTED_BY`/`DERIVED_FROM` edges. Requires `research.mine` (researcher/admin) + CSRF.
If `report_id` is omitted the latest report is used; no report → `404`. The claim still
goes through the normal human review gate and is never auto-approved.




## Errors

```json
{"code": "not_found", "error": "no such run: ..."}
{"code": "validation_error", "error": "run_id, gene and test_name are required"}
```

| Code | HTTP |
|---|---|
| `validation_error` | 400 |
| `not_found` | 404 |
| `conflict` | 409 |

## CSRF

In cookie mode, `POST /research/sessions` needs `X-CSRF-Token` equal to the `bacmap_csrf` cookie.
The Web form includes the token automatically.

## P2 research objects

```http
GET  /api/v1/research/studies
POST /api/v1/research/studies
GET  /api/v1/research/studies/{study_id}

POST /api/v1/research/cohorts/preview
POST /api/v1/research/cohorts
POST /api/v1/research/cohorts/{cohort_id}/freeze

POST /api/v1/research/plans
POST /api/v1/research/plans/{plan_id}/freeze
POST /api/v1/research/plans/{plan_id}/run
POST /api/v1/research/experiments
GET  /api/v1/research/experiments?study_id=&plan_id=
GET  /api/v1/research/studies/{study_id}/publication-readiness

POST /api/v1/research/claims
POST /api/v1/research/claims/from-session
POST /api/v1/research/claims/{claim_id}/review

GET  /api/v1/research/cohorts?study_id=
GET  /api/v1/research/cohorts/{cohort_id}
GET  /api/v1/research/plans?study_id=
GET  /api/v1/research/plans/{plan_id}
GET  /api/v1/research/claims?study_id=
GET  /api/v1/research/claims/{claim_id}
GET  /api/v1/research/ledger?object_type=&object_id=
GET  /api/v1/research/benchmarks/amr
GET  /api/v1/research/benchmarks/bvbrc-amr
GET  /api/v1/research/benchmarks/osf-cohort
GET  /api/v1/research/benchmarks/verify?dataset=bvbrc_kpn_meropenem|osf_n78q3

POST /api/v1/research/outbreak/analyze
POST /api/v1/research/explore
```

Create a study:

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"question":"Is blaKPC-33 associated with resistance?","pathogen_scope":"KPN","data_class":2}' \
  http://127.0.0.1:8800/api/v1/research/studies
```

Create and freeze a cohort:

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"study_id":"study-...","name":"discovery","rules":{"qc":true},
       "members":[{"isolate_id":"I1","dataset_id":"D1","run_id":"R1"}]}' \
  http://127.0.0.1:8800/api/v1/research/cohorts

curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/research/cohorts/<cohort_id>/freeze
```

Create and freeze a plan:

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"study_id":"study-...","cohort_id":"cohort-...","spec":{"endpoint":"mic"}}' \
  http://127.0.0.1:8800/api/v1/research/plans

curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8800/api/v1/research/plans/<plan_id>/freeze
```

Create and review a claim:

```bash
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"study_id":"study-...","claim_type":"association",
       "wording":"blaKPC-33 is associated with resistance","evidence_level":"E2",
       "evidence":{"stat":"s1"}}' \
  http://127.0.0.1:8800/api/v1/research/claims

curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"decision":"support","message":"reviewed"}' \
  http://127.0.0.1:8800/api/v1/research/claims/<claim_id>/review
```

Cohort freezing computes a canonical snapshot hash; a plan requires a frozen cohort and carries a
deterministic hash; `POST /research/plans/{id}/run` executes the P1 AMR recipe when the plan spec
contains `run_id`, `gene`, `test_name`, linking the session to the study/cohort/plan.

Claim review supports `support`, `challenge`, `reject`, `approve`. Before support/approve, a
minimum gate checks:

- association → E2+;
- transmission → E3+ plus temporal/epidemiological evidence;
- causal → E3+ plus experimental/interventional design;
- mechanism → E4 plus functional evidence;
- association/observation wording must not use causal/mechanism/transmission language.

`POST /research/cohorts/preview` reports duplicate isolates/datasets and missing runs without
writing. `POST /research/claims/from-session` turns a study-linked P1 session into an association
claim draft, carrying the stat table/run into its evidence.

## Experiments and publication gates

Record every execution against a frozen plan (append-only; deviations require a note):

```http
POST /api/v1/research/experiments
GET  /api/v1/research/experiments?study_id=&plan_id=
```

```json
{
  "plan_id": "plan-...",
  "status": "success",
  "run_ids": ["run-..."],
  "outcome": {"n": 965},
  "deviation": ""
}
```

`status` is `success`, `failed`, `negative` or `deviated`. The record stores the plan's hash, so a
later plan revision cannot be confused with the executed version.

```http
GET /api/v1/research/studies/{study_id}/publication-readiness
```

Returns `ready` plus four gates:

- **G0** frozen cohort and frozen plan with a valid hash;
- **G1** supported/approved claim passing level/wording, with no open challenged claim;
- **G2** study and linked sessions within D0–D2;
- **G3** success/negative experiment matching the plan hash and carrying run IDs.

`ready=true` is necessary but not sufficient; a human publication review is still required.

`GET /research/benchmarks/amr` runs the L0 AMR 2×2 benchmark suite (positive/null/negative).

## Scientific benchmarks (real data)

Real-data snapshots are never committed. Point `BACMAP_BENCHMARK_DATA` at a dataset directory
(or a parent containing `bvbrc_kpn_meropenem`/`osf_n78q3`), or place them under
`$BACMAP_HOME/benchmarks/`.

```http
GET /api/v1/research/benchmarks/bvbrc-amr
GET /api/v1/research/benchmarks/osf-cohort
GET /api/v1/research/benchmarks/verify?dataset=bvbrc_kpn_meropenem
```

- `bvbrc-amr` returns per-target 2×2, OR, 95% CI, Fisher p, BH q, direction and a
  `passed` flag against the pre-registered direction (carbapenemases positive; CTX-M
  expected non-positive as a confounding example).
- `osf-cohort` returns phenotype coverage, study composition, breakpoint counts and
  explicit limitations; it does not recompute variants or lineages.
- `verify` checks every file's SHA-256 and minimum row count from the dataset
  `manifest.json`, so a silently replaced snapshot is reported as `ok=false`.

Both return `available=false` when the data directory is absent; this is not an error.

## Outbreak mining and candidate exploration

```http
POST /api/v1/research/outbreak/analyze
```

```json
{
  "events": [
    {"case_id": "A", "event_date": "2020-01-02", "location": "Ward1",
     "source": "outbreak-A", "phenotype": "Resistant", "lineage": "L1"}
  ],
  "min_count": 5
}
```

Returns location+period clusters, sporadic/clustered counts, and BH-adjusted categorical
associations. It does **not** infer transmission; that requires external typing and
temporal/epidemiological evidence.

```http
POST /api/v1/research/explore
```

```json
{
  "study_id": "study-...",
  "role": "screening",
  "cases": [{"exposure": "KPC", "outcome": "meropenem", "table": [20, 2, 2, 20]}],
  "budget": {"max_tests": 200, "max_candidates": 20, "min_n": 20, "max_q": 0.05}
}
```

Ranks screening candidates only. `role` other than `screening` is rejected; candidates are
proposals and never create Claims or change evidence levels.

## References and Claim citations

```http
GET    /api/v1/research/references?q=NDM&limit=100
POST   /api/v1/research/references
POST   /api/v1/research/references/lookup
POST   /api/v1/research/references/import
GET    /api/v1/research/references/export?format=bibtex|ris|markdown|vancouver|apa&claim_id=...
GET    /api/v1/research/references/{reference_id}
GET    /api/v1/research/claims/{claim_id}/references
POST   /api/v1/research/claims/{claim_id}/references
DELETE /api/v1/research/claims/{claim_id}/references/{reference_id}
```

Reference metadata: `title` (required), `doi`, `pmid`, `authors`, `journal`, `year`,
`abstract`, `url`, `source`. DOI/PMID are deduplicated; `POST` returns
`{reference_id, ..., deduplicated}`. Claim links accept
`{"reference_id": "...", "role": "supporting|contrasting|method|background"}`. Writes need
`research.write` + CSRF; reads need `research.read`. Once the Claim is
`approved_for_export`, link/unlink returns `409` (citation lock).

`GET /research/references/export` returns an attachment in `bibtex`, `ris`, `markdown`,
`vancouver` or `apa` format; pass `claim_id` to export only that Claim's linked references,
or `q` to export search results. Invalid formats return `400`.

`POST /research/references/import` accepts `{"text": "...", "format": "auto|bibtex|ris"}`
(2 MB / 1000 entries max) and returns `{parsed, imported, deduplicated, errors, references}`.
Parsing is local; DOI/PMID dedup reuses existing records. Requires `research.write` + CSRF.

`POST /research/references/lookup` accepts `{"doi": "..."} or {"pmid": "..."}` and imports
metadata from Crossref / NCBI E-utilities / Europe PMC. It is disabled by default; set
`BACMAP_LITERATURE_ONLINE=1` to enable; `GET /api/v1/capabilities` reports the flag as
`literature_online` (and lists `literature.online` in `features`) so the console can keep the
lookup form disabled. Only the identifier leaves the host (D0/D1); disabled
→ `403`, invalid identifier → `400`, upstream failure → `502`, duplicate → `deduplicated: true`.

## Claim from session

```http
GET  /api/v1/research/claims/{claim_id}/context
POST /api/v1/research/claims/from-session
```

```json
{"session_id": "rs-...", "wording": "NDM associated with meropenem", "evidence_level": "E2"}
```

Creates a `proposed` association Claim for a session linked to a Study. Both the P1
single-gene path (`stat`) and generic multi-exposure sessions (`result.rows`) are supported;
the evidence records `session_id`, run ids, analysis type and the result payload. Requires
`research.write` + CSRF; the normal human review gate still applies.

```http
POST /api/v1/research/claims/{claim_id}/export
GET  /api/v1/research/claims/{claim_id}/exports
GET  /api/v1/research/claims/{claim_id}/evidence.md[?export_id=...]
```

`POST` writes a Markdown evidence snapshot under
`$BACMAP_HOME/research/claims/<claim_id>/exports/<export_id>.md` (0600), records SHA256 and
returns `{export_id, sha256, path, download_url}`. It requires `data.export` + CSRF. The
`GET` routes list history or return the latest/specific Markdown (attachment) with
`research.read`.

`GET /research/claims/{id}/context` (requires `research.read`) returns the claim plus its
evidence edges, ledger, linked hotspot report (id/SHA256/summary/download URL) and/or session
(with `result.rows`) for the review page.

## Research DAG (P6)

```http
GET /api/v1/research/dag/{task_id}
```

Returns a read-only view of a research DAG task:

```json
{
  "run": {"task_id": "...", "dag_hash": "...", "state": "succeeded", ...},
  "nodes": [{"node_id": "assoc", "op": "stats.assoc@1.0", "state": "succeeded", "cache_hit": 0}],
  "artifacts": [{"artifact_id": "sha256:...", "type": "Table", "size_bytes": 471, ...}]
}
```

- Unknown task (and no node records) → `404`;
- Read-only, never triggers execution; same auth as the other `/api/v1` routes;
- Used by the Web timeline and external integrations.

```http
GET /api/v1/research/dag/{task_id}/artifacts/{artifact_id}
```

Returns one artifact as `{artifact_id, type, value}`. Only artifacts **visible to that task**
(produced by it, or referenced/reused via cache) can be read; otherwise `404`.

