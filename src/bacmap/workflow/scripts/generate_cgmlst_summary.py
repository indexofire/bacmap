#!/usr/bin/env python3
"""Generate cohort-level cgMLST summary JSON from tree + matrix artifacts.

Reads:
    - core.treefile     (Newick, 由 gmlst visual mst + mst_to_newick.py 生成)
    - distance_matrix.json (from gmlst visual matrix)
    - cgmlst_profiles.tsv (merged per-sample profiles, from cgmlst_cohort_profiles)

Writes:
    - cgmlst_summary.json with the fields required by todo 11:
        samples, n_samples, scheme, n_loci, allele_distances, tree_newick,
        missing_rate, thresholds_applied (group's configured thresholds for
        reproducibility), plus group/organism labels when supplied.

Mirrors ``workflows/bacmap/scripts/generate_snp_summary.py`` (format-agnostic
Newick + matrix -> JSON), reusing the cgMLST parser for missing-rate
computation so marker handling (``-`` / ``~N`` / ``N,M`` / ``NN?``) stays
consistent with the rest of the pipeline.

Usage:
    python generate_cgmlst_summary.py <treefile> <matrix.json> <profiles.tsv> \\
        <output.json> [--group salmonella] [--organism "..."] [--scheme senterica_2] \\
        [--config-file workflows/bacmap/config/config.yaml]
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

# Ensure the bacmap package is importable under the pixi env.
from bacmap.core.utils import parse_cgmlst_profiles


def _is_exact_allele_cell(value: str) -> bool:
    """True iff a TSV allele cell is an exact integer call (``23`` or ``23*``)."""
    v = value.strip()
    if not v or v == "-" or v.startswith("~") or "," in v or v.endswith("?"):
        return False
    if v.endswith("*"):
        v = v[:-1]
    return bool(v) and v.isascii() and v.isdigit()


def _profile_stats_from_tsv_lines(lines: Iterable[str]) -> tuple[float, int]:
    """Stream TSV lines to compute ``(missing_rate, n_loci)`` in O(1) memory."""
    header: list[str] | None = None
    locus_indices: list[int] = []
    n_loci = 0
    total = 0
    called = 0
    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if header is None:
            if not line.strip():
                continue
            header = line.split("\t")
            file_idx, scheme_idx, st_idx = 0, 1, 2
            for idx, col in enumerate(header):
                col_lower = col.lower()
                if col_lower == "file":
                    file_idx = idx
                elif col_lower == "scheme":
                    scheme_idx = idx
                elif col_lower == "st":
                    st_idx = idx
            reserved = {file_idx, scheme_idx, st_idx}
            locus_indices = [idx for idx in range(len(header)) if idx not in reserved]
            n_loci = len(locus_indices)
            continue
        if not line.strip():
            continue
        parts = line.split("\t")
        n_parts = len(parts)
        total += n_loci
        for idx in locus_indices:
            if idx < n_parts and _is_exact_allele_cell(parts[idx]):
                called += 1
    if total <= 0:
        return 0.0, n_loci
    return round((total - called) / total, 4), n_loci


def _profile_stats_from_file(path: Path) -> tuple[float, int]:
    """Compute ``(missing_rate, n_loci)`` from a profiles TSV or JSON file."""
    with path.open("r", encoding="utf-8") as fh:
        first_chunk = ""
        for raw_line in fh:
            if raw_line.strip():
                first_chunk = raw_line
                break
        if not first_chunk:
            return 0.0, 0
        if first_chunk.lstrip().startswith("{"):
            text = first_chunk + fh.read()
            profiles = parse_cgmlst_profiles(text)
            if not profiles:
                return 0.0, 0
            total = sum(p.n_total for p in profiles)
            missing = sum(
                len(p.missing_loci) + len(p.novel_loci) + len(p.ambiguous_loci)
                for p in profiles
            )
            return (round(missing / total, 4) if total > 0 else 0.0), profiles[0].n_total

        def _iter_all() -> Iterable[str]:
            yield first_chunk
            yield from fh

        return _profile_stats_from_tsv_lines(_iter_all())


def _missing_rate(profiles_tsv: str) -> float:
    """Fraction of non-called loci across all cohort profiles.

    A locus counts as missing for a sample if its call was ``-`` / ``NN?``
    (missing_loci), ``~N`` (novel_loci), or ``N,M`` (ambiguous_loci) — every
    non-exact marker class. Loci with a clean integer call are excluded from
    the numerator. Mirrors the EnteroBase "missing" reporting convention.
    """
    stripped = profiles_tsv.lstrip()
    if not stripped or stripped == "N/A":
        return 0.0
    if stripped.startswith("{"):
        profiles = parse_cgmlst_profiles(profiles_tsv)
        if not profiles:
            return 0.0
        total = sum(p.n_total for p in profiles)
        missing = sum(
            len(p.missing_loci) + len(p.novel_loci) + len(p.ambiguous_loci)
            for p in profiles
        )
        return round(missing / total, 4) if total > 0 else 0.0
    return _profile_stats_from_tsv_lines(profiles_tsv.splitlines())[0]


def _finite_distance(val: Any) -> int | float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        return val if math.isfinite(val) and val >= 0.0 else None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return int(parsed) if parsed.is_integer() else parsed


def _threshold_key(group: str) -> str:
    """Resolve a cohort group name (or code) to the registry's 3-letter code."""
    from bacmap.core.pathogen_registry import get_workflow_tables, resolve_species

    tables = get_workflow_tables()
    for groups in (tables.snp_groups, tables.cgmlst_species_groups):
        info = groups.get(group)
        if info:
            code = resolve_species(str(info.get("organism") or ""))
            if code:
                return code
            members = info.get("species") or []
            if len(members) == 1:
                return str(members[0])
    code = resolve_species(group)
    if code:
        return code
    return group


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _threshold_candidates(group: str) -> list[str]:
    """Group → threshold-key candidates, trying the resolved organism code first,
    then the group's registry member codes (e.g. salmonella → SEN then SAL/SEN,
    so a config keyed by either species or genus code still resolves)."""
    keys = [_threshold_key(group)]
    from bacmap.core.pathogen_registry import get_workflow_tables

    tables = get_workflow_tables()
    for groups in (tables.snp_groups, tables.cgmlst_species_groups):
        info = groups.get(group)
        if not info:
            continue
        for member in info.get("species") or []:
            code = str(member)
            if code not in keys:
                keys.append(code)
    return keys


def _thresholds_from_mapping(
    cfg: dict[str, Any], group: str | None
) -> dict[str, object]:
    cgmlst_cfg = cfg.get("cgmlst", {})
    if not isinstance(cgmlst_cfg, dict):
        print("WARNING: cgmlst config section is not a mapping", file=sys.stderr)
        return {}
    thresholds = cgmlst_cfg.get("thresholds", {})
    if not isinstance(thresholds, dict):
        print("WARNING: cgmlst.thresholds is not a mapping", file=sys.stderr)
        return {}
    if not group:
        return {}
    applied: object = {}
    for key in _threshold_candidates(group):
        if key in thresholds:
            applied = thresholds.get(key) or {}
            break
    if not isinstance(applied, dict):
        print(
            f"WARNING: cgmlst.thresholds for group {group!r} is not a mapping",
            file=sys.stderr,
        )
        return {}
    return applied


def _thresholds_sha256(thresholds: dict[str, Any]) -> str:
    blob = json.dumps(thresholds, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _load_thresholds_with_meta(
    config_file: str | None,
    group: str | None,
    thresholds_json: str | None = None,
) -> tuple[dict[str, object], str, str]:
    """Return ``(applied_thresholds, source_kind, source_sha256)``.

    The Snakemake rule passes the already merged ``cgmlst.thresholds`` mapping
    via ``--thresholds-json`` (config.yaml + config.local.yaml + --config
    overrides) so the recorded audit trail matches what actually ran.  The
    legacy ``--config-file`` path remains for standalone/CLI use and warns on
    missing or malformed input instead of silently returning ``{}``.
    """
    if thresholds_json is not None:
        try:
            raw = json.loads(thresholds_json)
        except ValueError as exc:
            raise ValueError(f"invalid --thresholds-json: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError("--thresholds-json must decode to a mapping")
        applied = _thresholds_from_mapping({"cgmlst": {"thresholds": raw}}, group)
        return applied, "merged_config", _thresholds_sha256(raw)
    if not config_file:
        return {}, "none", _thresholds_sha256({})
    cfg_path = Path(config_file)
    if not cfg_path.exists():
        print(
            f"WARNING: cgMLST thresholds config not found: {cfg_path}",
            file=sys.stderr,
        )
        return {}, "missing_config", _thresholds_sha256({})
    try:
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(
            f"WARNING: cannot read cgMLST thresholds config {cfg_path}: {exc}",
            file=sys.stderr,
        )
        return {}, "invalid_config", _thresholds_sha256({})
    if not isinstance(cfg, dict):
        print(
            f"WARNING: cgMLST thresholds config {cfg_path} is not a mapping",
            file=sys.stderr,
        )
        return {}, "invalid_config", _thresholds_sha256({})
    # Legacy CLI callers pointing at the template config should see the same
    # sibling config.local.yaml override the Snakefile merges.
    local_path = cfg_path.parent / "config.local.yaml"
    if cfg_path.name == "config.yaml" and local_path.is_file():
        try:
            local = yaml.safe_load(local_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            print(
                f"WARNING: cannot read cgMLST local config {local_path}: {exc}",
                file=sys.stderr,
            )
        else:
            if isinstance(local, dict):
                cfg = _deep_merge(cfg, local)
    thresholds = cfg.get("cgmlst", {}) if isinstance(cfg.get("cgmlst", {}), dict) else {}
    thresholds = thresholds.get("thresholds", {}) if isinstance(thresholds, dict) else {}
    applied = _thresholds_from_mapping(cfg, group)
    if not isinstance(thresholds, dict):
        thresholds = {}
    return applied, "config_file", _thresholds_sha256(thresholds)


def _load_thresholds(
    config_file: str | None,
    group: str | None,
    thresholds_json: str | None = None,
) -> dict[str, object]:
    """Backward-compatible helper returning only the applied thresholds."""
    return _load_thresholds_with_meta(config_file, group, thresholds_json)[0]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate a cohort-level cgMLST summary JSON.",
    )
    parser.add_argument("treefile", help="Newick treefile path.")
    parser.add_argument("matrix", help="distance_matrix.json path.")
    parser.add_argument("profiles", help="Merged cgmlst_profiles.tsv path.")
    parser.add_argument("output", help="Output JSON path.")
    parser.add_argument("--group", default=None, help="Cohort group name.")
    parser.add_argument("--organism", default=None, help="Organism label.")
    parser.add_argument("--scheme", default=None, help="cgMLST scheme name override.")
    parser.add_argument(
        "--config-file",
        default=None,
        help="config.yaml path (legacy threshold-source fallback).",
    )
    parser.add_argument(
        "--thresholds-json",
        default=None,
        help="Merged cgmlst.thresholds JSON snapshot (workflow rule path).",
    )
    parser.add_argument(
        "--profiles-meta",
        default=None,
        help="Sidecar meta JSON from cgmlst_cohort_profiles (failed sample list).",
    )
    args = parser.parse_args()

    tree_path = Path(args.treefile)
    matrix_path = Path(args.matrix)
    profiles_path = Path(args.profiles)

    for path in (tree_path, matrix_path, profiles_path):
        if not path.exists():
            print(f"ERROR: input not found: {path}", file=sys.stderr)
            return 1

    try:
        newick = tree_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        print(f"ERROR: cannot read treefile {tree_path}: {exc}", file=sys.stderr)
        return 1
    try:
        matrix_payload = json.loads(matrix_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"ERROR: invalid matrix JSON {matrix_path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(matrix_payload, dict):
        print(
            f"ERROR: matrix JSON must be an object, got {type(matrix_payload).__name__}",
            file=sys.stderr,
        )
        return 1
    # gmlst 0.5.5 `visual matrix --format json` 把 labels/matrix 放在顶层 data 键下；
    # 顶层缺关键字段时解封装，否则 samples/n_loci/allele_distances 全空。
    if not any(
        k in matrix_payload
        for k in ("labels", "matrix", "samples", "distances", "allele_distances")
    ):
        inner = matrix_payload.get("data")
        if isinstance(inner, dict):
            matrix_payload = inner
    try:
        missing_rate, profiles_n_loci = _profile_stats_from_file(profiles_path)
    except (OSError, UnicodeDecodeError) as exc:
        print(f"ERROR: cannot read profiles {profiles_path}: {exc}", file=sys.stderr)
        return 1
    failed_samples: list[object] = []
    if args.profiles_meta:
        try:
            meta_payload = json.loads(Path(args.profiles_meta).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(
                f"WARNING: cannot read cgMLST profiles meta {args.profiles_meta}: {exc}",
                file=sys.stderr,
            )
        else:
            if isinstance(meta_payload, dict) and isinstance(
                meta_payload.get("failed_samples"), list
            ):
                failed_samples = list(meta_payload["failed_samples"])

    nodes = matrix_payload.get("nodes")
    flat = matrix_payload.get("matrix")
    expanded_members: list[tuple[str, int]] = []
    if (
        isinstance(nodes, list)
        and nodes
        and all(isinstance(n, dict) for n in nodes)
        and any(isinstance(n.get("members"), list) and n.get("members") for n in nodes)
    ):
        for idx, node in enumerate(nodes):
            raw_members = node.get("members")
            if isinstance(raw_members, list) and raw_members:
                members = [
                    str(m) for m in raw_members if m is not None and str(m).strip()
                ]
            else:
                raw_label = node.get("label")
                raw_id = node.get("id")
                if raw_label not in (None, ""):
                    fallback = str(raw_label).strip()
                elif raw_id is not None:
                    fallback = str(raw_id).strip()
                else:
                    fallback = ""
                members = [fallback] if fallback else []
            for member in members:
                expanded_members.append((member, idx))

    if expanded_members:
        samples: list[str] = [name for name, _ in expanded_members]
    else:
        raw_samples = matrix_payload.get("samples")
        if raw_samples is None:
            raw_samples = matrix_payload.get("labels")
        if raw_samples is None:
            samples = []
        elif isinstance(raw_samples, list):
            samples = [str(s) for s in raw_samples if s is not None]
        else:
            print(
                f"ERROR: matrix samples/labels must be a list, got {type(raw_samples).__name__}",
                file=sys.stderr,
            )
            return 1
    scheme = args.scheme or matrix_payload.get("scheme", "")
    raw_n_loci = matrix_payload.get("n_loci", 0)
    n_loci = (
        raw_n_loci
        if isinstance(raw_n_loci, int) and not isinstance(raw_n_loci, bool) and raw_n_loci > 0
        else 0
    )
    if not n_loci:
        # gmlst visual matrix 的 JSON 不带 n_loci；从 profiles 表头回算
        # （列 = File/Scheme/ST + 各位点），v1.10.28。
        n_loci = profiles_n_loci
    # Prefer the flat allele_distances ("A|B" -> int); fall back to rebuilding
    # from the nested distances dict so the summary is populated regardless of
    # which matrix-generator version produced the JSON.
    raw_allele_distances = matrix_payload.get("allele_distances")
    allele_distances: dict[str, int | float] = {}
    if isinstance(raw_allele_distances, dict) and raw_allele_distances:
        for pair_key, raw_val in raw_allele_distances.items():
            clean_val = _finite_distance(raw_val)
            if clean_val is not None:
                allele_distances[str(pair_key)] = clean_val
    if not allele_distances:
        distances = matrix_payload.get("distances", {})
        if expanded_members and isinstance(flat, list):
            for i in range(len(expanded_members)):
                a, idx_a = expanded_members[i]
                row_a_flat = flat[idx_a] if idx_a < len(flat) else None
                for j in range(i + 1, len(expanded_members)):
                    b, idx_b = expanded_members[j]
                    if idx_a == idx_b:
                        allele_distances[f"{a}|{b}"] = 0
                    elif isinstance(row_a_flat, list) and idx_b < len(row_a_flat):
                        clean_val = _finite_distance(row_a_flat[idx_b])
                        if clean_val is not None:
                            allele_distances[f"{a}|{b}"] = clean_val
        else:
            for i in range(len(samples)):
                row_i_flat = flat[i] if isinstance(flat, list) and i < len(flat) else None
                for j in range(i + 1, len(samples)):
                    a, b = samples[i], samples[j]
                    if isinstance(distances, dict) and distances:
                        dist_val = None
                        row_a = distances.get(a)
                        if isinstance(row_a, dict) and b in row_a:
                            dist_val = row_a[b]
                        else:
                            row_b = distances.get(b)
                            if isinstance(row_b, dict) and a in row_b:
                                dist_val = row_b[a]
                        clean_val = _finite_distance(dist_val)
                        if clean_val is not None:
                            allele_distances[f"{a}|{b}"] = clean_val
                    elif isinstance(row_i_flat, list) and j < len(row_i_flat):
                        clean_val = _finite_distance(row_i_flat[j])
                        if clean_val is not None:
                            allele_distances[f"{a}|{b}"] = clean_val

    try:
        thresholds_applied, thresholds_source, thresholds_sha256 = (
            _load_thresholds_with_meta(
                args.config_file, args.group, args.thresholds_json
            )
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    summary: dict[str, object] = {
        "samples": samples,
        "n_samples": len(samples),
        "scheme": scheme,
        "n_loci": n_loci,
        "allele_distances": allele_distances,
        "tree_newick": newick,
        "missing_rate": missing_rate,
        "thresholds_applied": thresholds_applied,
        "thresholds_source": thresholds_source,
        "thresholds_sha256": thresholds_sha256,
        "failed_samples": failed_samples,
        "n_failed_samples": len(failed_samples),
    }
    if args.group:
        summary["group"] = args.group
    if args.organism:
        summary["organism"] = args.organism

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, indent=2, allow_nan=False))
        os.replace(tmp_name, out_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise

    print(
        f"cgMLST summary: {len(samples)} samples, {n_loci} loci, "
        f"missing_rate={missing_rate}",
        file=sys.stderr,
    )
    print(f"Written: {args.output}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
