import json
import sys

# cgMLST per-sample typing (EnteroBase schemes via gmlst)
# Mirrors typing_mlst in typing_amr.smk but uses cgMLST schemes:
#   Salmonella          -> senterica_2          (3002 loci)
#   E.coli / Shigella   -> ecoli_2              (2513 loci)
#   V.parahaemolyticus  -> vparahaemolyticus_3  (2254 loci)
# cgMLST schemes come from TOOL_SELECTION.effective_gmlst (registry default
# plus the user's tool_selection.yaml overlay).  Classical-MLST schemes in
# typing_amr.smk are a different mode (mlst vs cgmlst/wgmlst).
# cgMLST cohort rules are always defined; config.cgmlst.run_cgmlst_cohort gates
# whether the default `rule all` includes cohort summaries (explicit
# `run_analysis.py --cgmlst-cohort` targets still work with default config).

from bacmap.core.pathogen_registry import get_workflow_tables, resolve_species  # noqa: E402

_TABLES = get_workflow_tables()

_CGMLST_TYPING_SCRIPT = str(
    PROJECT_ROOT / "workflows/bacmap/scripts/run_gmlst_typing.py"
)


def _cgmlst_scheme(sample):
    """用户覆盖后的 cgMLST/wgMLST 方案；未选 → 空串（写 N/A，不猜方案）。"""
    code = resolve_species(SAMPLES_DF.loc[sample, "species"])
    plan = TOOL_SELECTION.effective_gmlst(code, sample=sample)
    if "cgmlst" in plan.modes:
        return plan.schemes.get("cgmlst", "")
    if "wgmlst" in plan.modes:
        return plan.schemes.get("wgmlst", "")
    return ""

# ─────────────────────────────────────────────────────────────────
# Batched invocation (2026-11 benchmark, senterica_2 / 3002 loci):
# every `gmlst typing cgmlst` command pays a fixed setup cost
# (~3.5-4 min: parsing the merged allele DB + loading the exact-hash
# cache) before any alignment, while the per-sample alignment itself is
# ~20-30 s and barely thread-sensitive (4m12s @ 1 thread vs 3m48s @ 16).
# Per-sample candidate temp copies reach ~14 GB uncapped, so parallel
# samples must not host them in a small tmpfs (/tmp) and typically need
# GMLST_CGMLST_CANDIDATE_MAX_ALLELES to stay inside btrfs qgroup quotas.
# Therefore: one batched gmlst invocation per scheme (setup amortized,
# samples parallelized via --max-workers with 1 alignment thread each),
# then a cheap split rule restores the per-sample cgmlst.tsv interface.
# ─────────────────────────────────────────────────────────────────
_CGMLST_SAMPLE_SCHEME: dict[str, str] = {
    _sample: _cgmlst_scheme(_sample) for _sample in SAMPLES
}
_CGMLST_SCHEME_SAMPLES: dict[str, list[str]] = {}
for _sample, _scheme in _CGMLST_SAMPLE_SCHEME.items():
    if _scheme:
        _CGMLST_SCHEME_SAMPLES.setdefault(_scheme, []).append(_sample)

_CGMLST_CFG = config.get("cgmlst", {})
_CGMLST_MAX_WORKERS = int(_CGMLST_CFG.get("batch_max_workers", 8))
# 0 = uncapped (max sensitivity, ~14 GB temp per sample for senterica_2);
# e.g. 100 shrinks the per-sample temp to ~0.2 GB at minimal sensitivity
# cost (candidates are ranked by the representative prefilter).
_CGMLST_CANDIDATE_CAP = int(_CGMLST_CFG.get("candidate_max_alleles", 100))


rule typing_cgmlst_batch:
    """Run gmlst once for every sample sharing a cgMLST/wgMLST scheme."""
    input:
        contigs=lambda wc: [
            str(WORKDIR) + f"/{_s}/assembly/{_s}.fasta"
            for _s in _CGMLST_SCHEME_SAMPLES.get(wc.scheme, [])
        ],
        species=lambda wc: [
            str(WORKDIR) + f"/{_s}/species/species_id.json"
            for _s in _CGMLST_SCHEME_SAMPLES.get(wc.scheme, [])
        ],
    output:
        combined=str(WORKDIR) + "/cgmlst/.batch/{scheme}/cgmlst_combined.json",
    params:
        py_script=_CGMLST_TYPING_SCRIPT,
        python=sys.executable,
        sample_list=lambda wc: " ".join(
            _CGMLST_SCHEME_SAMPLES.get(wc.scheme, [])
        ),
        candidate_cap=_CGMLST_CANDIDATE_CAP,
    threads: _thread_cap(_CGMLST_MAX_WORKERS)
    resources: mem_mb=_mem_mb("cgmlst_mb")
    wildcard_constraints:
        scheme="[^/]+"
    shell:
        "{params.python:q} {params.py_script:q} --mode cgmlst_batch "
        "--output {output.combined:q} --scheme {wildcards.scheme:q} "
        "--samples {params.sample_list:q} --max-workers {threads} "
        "--candidate-cap {params.candidate_cap:q} --contigs {input.contigs:q}"


def _cgmlst_combined_input(wc):
    _scheme = _CGMLST_SAMPLE_SCHEME.get(wc.sample, "")
    if not _scheme:
        return []
    return [str(WORKDIR) + f"/cgmlst/.batch/{_scheme}/cgmlst_combined.json"]


rule typing_cgmlst:
    """Slice the batched cgMLST JSON back into per-sample files.

    Keeps the per-sample interface (WORKDIR/<sample>/typing/cgmlst.json,
    gmlst-typing-v1) so downstream rules are unchanged. Samples without a
    scheme get a NO_SCHEME stub with no allele calls.
    """
    input:
        _cgmlst_combined_input
    output:
        str(WORKDIR) + "/{sample}/typing/cgmlst.json"
    wildcard_constraints:
        sample="[^/]+"
    resources: mem_mb=_mem_mb("default_mb")
    run:
        import json as _json
        import os as _os
        from pathlib import Path

        _scheme = _CGMLST_SAMPLE_SCHEME.get(str(wildcards.sample), "")
        _os.makedirs(_os.path.dirname(str(output)), exist_ok=True)
        _out_path = Path(str(output))
        if _out_path.exists():
            _out_path.unlink()

        def _stub(status: str, scheme: str, stage: str = "", error: str = "") -> dict:
            row = {
                "sample_id": str(wildcards.sample),
                "scheme": scheme,
                "st": None,
                "status": status,
            }
            if stage:
                row["stage"] = stage
            if error:
                row["error"] = error
            return {"schema_version": "gmlst-typing-v1", "data": [row]}

        if not _scheme:
            payload = _stub("NO_SCHEME", "-")
        else:
            try:
                combined = _json.loads(Path(str(input[0])).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError(
                    f"typing_cgmlst: cannot read combined cgMLST JSON "
                    f"{input[0]} for sample {wildcards.sample}: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
            if not isinstance(combined, dict):
                raise RuntimeError(
                    f"typing_cgmlst: combined cgMLST JSON for {wildcards.sample} "
                    "is not an object"
                )
            if combined.get("schema_version") != "gmlst-typing-v1":
                raise RuntimeError(
                    "typing_cgmlst: unexpected cgMLST schema_version "
                    f"{combined.get('schema_version')!r} in {input[0]}"
                )
            _data = combined.get("data")
            if not isinstance(_data, list):
                raise RuntimeError(
                    f"typing_cgmlst: combined cgMLST JSON has no data list: {input[0]}"
                )
            _rows = [
                _row
                for _row in _data
                if isinstance(_row, dict)
                and str(_row.get("sample_id")) == str(wildcards.sample)
            ]
            if len(_rows) != 1:
                raise RuntimeError(
                    f"typing_cgmlst: expected exactly one result row for sample "
                    f"{wildcards.sample} in {input[0]}, got {len(_rows)}"
                )
            _row = _rows[0]
            _status = str(_row.get("status") or "").upper()
            if _status in {"FAILED", "ERROR"} or str(_row.get("error") or "").strip():
                raise RuntimeError(
                    f"typing_cgmlst: sample {wildcards.sample} failed "
                    f"(stage={_row.get('stage', 'typing')}, "
                    f"returncode={_row.get('returncode')}, "
                    f"error={_row.get('error') or _status})"
                )
            payload = {
                "schema_version": combined["schema_version"],
                "data": [_row],
            }
        _tmp_out = _out_path.with_name(_out_path.name + ".tmp")
        _tmp_out.write_text(
            _json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        _os.replace(_tmp_out, str(_out_path))


# ─────────────────────────────────────────────────────────────────
# Cohort rules (todo 11) — default `rule all` stays opt-in via
# config.cgmlst.run_cgmlst_cohort.  Rules are defined unconditionally so
# explicit cohort targets (e.g. run_analysis.py --cgmlst-cohort) work even
# with the shipped default config.
# Mirrors the snp.smk cohort structure (per-species-group profiles -> matrix
# -> tree -> summary) but for cgMLST allele distances. Outputs land under
# results/cgmlst/{group}/. The SNP cohort (snp.smk) is untouched; groups
# derive from pathogens.yaml (same source as snp.smk, no cross-import).
# ─────────────────────────────────────────────────────────────────

# Species grouping keyed on the cgMLST scheme rather than a reference
# genome; scheme from the registry's cgmlst_species_groups().
_CGMLST_SPECIES_GROUPS = _TABLES.cgmlst_species_groups


# Derive per-group sample lists. A group needs >=2 samples to justify joint
# analysis — mirrors the snp.smk:32-39 _GROUP_SAMPLES guard (single-sample
# groups are silently skipped).
def _group_effective_scheme(samples: list[str]) -> str:
    """All effective cgMLST/wgMLST samples in a cohort share one scheme.

    Samples whose effective ``plan.modes`` do not include cgmlst/wgmlst are
    excluded first (per-sample ``_cgmlst_scheme`` is the single source of
    truth); no-mode/no-scheme samples must not activate a mixed cohort or be
    injected into profiles as NO_SCHEME stubs.
    """
    schemes: set[str] = set()
    for _sample in samples:
        _scheme = _CGMLST_SAMPLE_SCHEME.get(_sample) or _cgmlst_scheme(_sample)
        if _scheme:
            schemes.add(_scheme)
    return schemes.pop() if len(schemes) == 1 else ""


_RUN_CGMLST_COHORT = bool(
    config.get("cgmlst", {}).get("run_cgmlst_cohort", False)
)
_CGMLST_GROUP_SAMPLES: dict[str, list[str]] = {}
_CGMLST_GROUP_SCHEMES: dict[str, str] = {}
for _grp, _info in _CGMLST_SPECIES_GROUPS.items():
    _members = [
        s
        for s in SAMPLES
        if resolve_species(SAMPLES_DF.loc[s, "species"]) in _info["species"]
    ]
    _samps: list[str] = []
    _excluded: list[str] = []
    for _sample in _members:
        if _CGMLST_SAMPLE_SCHEME.get(_sample, ""):
            _samps.append(_sample)
        else:
            _excluded.append(_sample)
    if _excluded:
        print(
            "WARNING: cgMLST cohort group "
            f"{_grp!r} excluding sample(s) without an enabled cgMLST/wgMLST "
            "mode/scheme: " + ", ".join(_excluded),
            file=sys.stderr,
        )
    if len(_samps) < 2:
        continue
    _schemes = {
        _CGMLST_SAMPLE_SCHEME.get(_sample, "") for _sample in _samps
    }
    if len(_schemes) != 1:
        detail = ", ".join(
            f"{s}={_CGMLST_SAMPLE_SCHEME.get(s, '')}" for s in _samps
        )
        if _RUN_CGMLST_COHORT:
            raise ValueError(
                f"cgMLST cohort group {_grp!r} mixes schemes across samples: "
                + detail
                + "; select one cgMLST/wgMLST scheme per group or split samples"
            )
        print(
            f"WARNING: cgMLST cohort group {_grp!r} mixes schemes "
            f"({detail}); cohort skipped",
            file=sys.stderr,
        )
        continue
    _scheme = next(iter(_schemes))
    _CGMLST_GROUP_SAMPLES[_grp] = _samps
    _CGMLST_GROUP_SCHEMES[_grp] = _scheme

# Cohort activation for `rule all` is opt-in. With the flag off (default)
# _CGMLST_ACTIVE_GROUPS is empty, so cohort targets are absent from rule all;
# the rules below remain defined for explicit target requests. When the flag
# is on, active groups feed rule all (see Snakefile).
_CGMLST_ACTIVE_GROUPS = (
    list(_CGMLST_GROUP_SAMPLES.keys()) if _RUN_CGMLST_COHORT else []
)


# ───────────────────────────────────────────────────────────
# Per-group merged allele profiles (derived intermediate).
# Authoritative per-sample results are JSON (typing/cgmlst.json);
# `gmlst visual matrix/mst` still take a profile TSV, so this rule
# derives a merged TSV for the external visualizer. Failed/NO_SCHEME
# stubs are excluded and recorded in the sidecar meta JSON; non-exact
# calls are written as "-" (missing) — they carry no distance information.
# ───────────────────────────────────────────────────────────
rule cgmlst_cohort_profiles:
    input:
        lambda wc: expand(
            str(WORKDIR) + "/{sample}/typing/cgmlst.json",
            sample=_CGMLST_GROUP_SAMPLES.get(wc.group, []),
        )
    output:
        profiles=str(WORKDIR) + "/cgmlst/{group}/cgmlst_profiles.tsv",
        meta=str(WORKDIR) + "/cgmlst/{group}/cgmlst_profiles.meta.json",
    params:
        samples=lambda wc: _CGMLST_GROUP_SAMPLES.get(wc.group, []),
        scheme=lambda wc: _CGMLST_GROUP_SCHEMES[wc.group],
        group="{group}",
        allow_degraded=bool(_CGMLST_CFG.get("allow_degraded_cohort", False)),
    resources: mem_mb=_mem_mb("default_mb")
    run:
        import json as _json
        import sys as _sys
        from pathlib import Path as _Path
        from bacmap.workflow.cgmlst_profiles import build_cgmlst_profiles

        _samples = list(params.samples)
        _entries = [
            (str(_sample), _Path(str(_path)))
            for _sample, _path in zip(_samples, input, strict=True)
        ]
        _tsv, _meta = build_cgmlst_profiles(
            _entries, allow_degraded=bool(params.allow_degraded)
        )
        _out_profiles = _Path(str(output.profiles))
        _out_profiles.parent.mkdir(parents=True, exist_ok=True)
        _out_profiles.write_text(_tsv, encoding="utf-8")
        _Path(str(output.meta)).write_text(
            _json.dumps(_meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if _meta["n_failed_samples"]:
            _failed_ids = ", ".join(
                f"{item['sample_id']}({item['status']})"
                for item in _meta["failed_samples"]
            )
            print(
                f"WARNING: cgMLST cohort group {params.group} excluded "
                f"{_meta['n_failed_samples']} failed sample(s): {_failed_ids}",
                file=_sys.stderr,
            )


# ───────────────────────────────────────────────────────────
# Per-group Hamming distance matrix (JSON)
# ───────────────────────────────────────────────────────────
rule cgmlst_distance_matrix:
    input:
        profiles=str(WORKDIR) + "/cgmlst/{group}/cgmlst_profiles.tsv"
    output:
        matrix=str(WORKDIR) + "/cgmlst/{group}/distance_matrix.json"
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.matrix:q})" && '
        "gmlst visual matrix --input {input.profiles:q} "
        "--output {output.matrix:q} --format json"


# ───────────────────────────────────────────────────────────
# Per-group tree (Newick) from the distance matrix. Default method is
# "mst" (GrapeTree-style minimum spanning tree via scipy); "nj" available
# via the --method param if a neighbour-joining layout is preferred.
# ───────────────────────────────────────────────────────────
rule cgmlst_mst:
    input:
        profiles=str(WORKDIR) + "/cgmlst/{group}/cgmlst_profiles.tsv"
    output:
        tree=str(WORKDIR) + "/cgmlst/{group}/core.treefile",
        payload=str(WORKDIR) + "/cgmlst/{group}/mst_payload.json"
    params:
        newick_script=str(
            PROJECT_ROOT
            / "workflows/bacmap/scripts/mst_to_newick.py"
        ),
        python=sys.executable
    resources: mem_mb=_mem_mb("default_mb")
    shell:
        'mkdir -p "$(dirname {output.tree:q})" && '
        "gmlst visual mst --input {input.profiles:q} "
        "--aggregate-profiles "
        "--output {output.payload:q} --format json && "
        "{params.python:q} {params.newick_script:q} "
        "{output.payload:q} {output.tree:q}"


# ───────────────────────────────────────────────────────────
# Per-group cgMLST summary JSON (mirrors snp.smk snp_summary rule).
# Bundles tree + allele distances + scheme/loci stats + the group's
# configured thresholds into the single artifact consumed by the cohort
# ingest (todo 13) and the cohort report (todo 14).
# ───────────────────────────────────────────────────────────
rule cgmlst_summary:
    input:
        tree=str(WORKDIR) + "/cgmlst/{group}/core.treefile",
        matrix=str(WORKDIR) + "/cgmlst/{group}/distance_matrix.json",
        profiles=str(WORKDIR) + "/cgmlst/{group}/cgmlst_profiles.tsv",
        meta=str(WORKDIR) + "/cgmlst/{group}/cgmlst_profiles.meta.json",
    output:
        summary=str(WORKDIR) + "/cgmlst/{group}/cgmlst_summary.json"
    resources: mem_mb=_mem_mb("default_mb")
    params:
        script=str(
            PROJECT_ROOT
            / "workflows/bacmap/scripts/generate_cgmlst_summary.py"
        ),
        python=sys.executable,
        group="{group}",
        organism=lambda wc: _CGMLST_SPECIES_GROUPS[wc.group]["organism"],
        scheme=lambda wc: _CGMLST_GROUP_SCHEMES[wc.group],
        thresholds_json=json.dumps(
            _CGMLST_CFG.get("thresholds", {}) or {},
            ensure_ascii=False,
            sort_keys=True,
        ),
    shell:
        "{params.python:q} {params.script:q} "
        "{input.tree:q} {input.matrix:q} {input.profiles:q} "
        "{output.summary:q} --group {params.group:q} "
        "--organism {params.organism:q} --scheme {params.scheme:q} "
        "--thresholds-json {params.thresholds_json:q} "
        "--profiles-meta {input.meta:q}"
