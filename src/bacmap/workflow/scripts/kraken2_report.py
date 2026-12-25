#!/usr/bin/env python3
"""Parse kraken2 report + bracken output into a GOM-ready species_identification payload."""

from __future__ import annotations

import argparse
import json
import math
import re as _re
import sys
from pathlib import Path
from typing import Any

_HOST_TAXID = "9606"
_OFF_TARGET_THRESHOLD_PCT = 90.0
_MODERATE_THRESHOLD_PCT = 50.0
_HOST_FLAG_THRESHOLD = 10.0


def parse_kraken2_report(text: str) -> dict[str, float]:
    species_pct: dict[str, float] = {}
    for ln in text.splitlines():
        cols = ln.rstrip().split()
        if len(cols) < 6 or cols[3] != "S":
            continue
        try:
            pct = float(cols[0])
        except ValueError:
            continue
        if not math.isfinite(pct):
            continue
        name = " ".join(cols[5:])
        species_pct[name] = pct
    return species_pct


def _host_pct(text: str) -> float:
    for ln in text.splitlines():
        cols = ln.rstrip().split()
        if len(cols) >= 6 and cols[4] == _HOST_TAXID:
            try:
                pct = float(cols[0])
                return pct if math.isfinite(pct) else 0.0
            except ValueError:
                return 0.0
    return 0.0


def _bracken_rows(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    lines = text.splitlines()
    if not lines:
        return rows
    header = lines[0].split("\t")
    for ln in lines[1:]:
        cols = ln.split("\t")
        if len(cols) == len(header):
            rows.append(dict(zip(header, cols, strict=True)))  # 上面已判长度相等
    return rows


def build_result(report_text: str, bracken_text: str, declared_species: str) -> dict[str, Any]:
    species_pct = parse_kraken2_report(report_text)
    host = _host_pct(report_text)
    bracken = _bracken_rows(bracken_text)

    declared_pct = 0.0
    top: list[dict[str, Any]] = []
    matched_top: list[dict[str, Any]] = []
    for row in bracken:
        name = row.get("name", "")
        try:
            frac = float(row.get("fraction_total_reads", "0")) * 100
        except ValueError:
            frac = 0.0
        if not math.isfinite(frac):
            frac = 0.0
        try:
            raw_reads = float(row.get("new_est_reads", "0") or 0)
            reads = int(raw_reads) if math.isfinite(raw_reads) and raw_reads >= 0 else 0
        except ValueError:
            reads = 0
        entry = {
            "species": name,
            "abundance_pct": round(frac, 2),
            "reads": reads,
        }
        top.append(entry)
        if _matches_declared(name, declared_species):
            declared_pct += frac
            matched_top.append(entry)
    top.sort(key=lambda t: -t["abundance_pct"])
    matched_top.sort(key=lambda t: -t["abundance_pct"])

    best_matched = (
        matched_top[0]["species"]
        if matched_top
        else (top[0]["species"] if top else "Unknown")
    )
    if declared_pct >= _OFF_TARGET_THRESHOLD_PCT:
        species, confidence = best_matched, "high"
    elif declared_pct >= _MODERATE_THRESHOLD_PCT:
        species, confidence = best_matched, "medium"
    else:
        species, confidence = "Off-target", "low"

    flags: list[str] = []
    if declared_pct < _OFF_TARGET_THRESHOLD_PCT:
        flags.append("off_target_species")
    if host >= _HOST_FLAG_THRESHOLD:
        flags.append("high_host_content")

    return {
        "analysis_type": "species_identification",
        "method": "kraken2",
        "database": {"name": "kraken2_custom", "version": "panel-linked"},
        "result": {
            "species": species,
            "confidence": confidence,
            "declared_species": declared_species,
            "declared_abundance_pct": round(declared_pct, 2),
            "top_hits": top[:5],
            "host_reads_removed_pct": host,
            "flags": flags,
        },
    }


def _species_tokens(value: str) -> tuple[str, ...]:
    """Lowercase word tokens; underscores/slashes become separators."""
    return tuple(
        part
        for part in _re.findall(r"[0-9a-z\u4e00-\u9fff]+", value.lower())
        if part
    )


_EXTRA_SPECIES_TOKENS: dict[str, tuple[tuple[str, ...], ...]] = {
    "ECO": (("escherichia", "coli"),),
}


def _declared_candidates(declared: str) -> set[tuple[str, ...]]:
    """All tokenized names for the declared species (label/display/scientific name)."""
    names: set[tuple[str, ...]] = set()
    raw = _species_tokens(declared)
    from bacmap.core.pathogen_registry import load_registry, resolve_species

    code = resolve_species(declared)
    # 仅在未解析到注册物种码或用户输入了完整双名/多词名时保留原文 token，
    # 避免把三字母缩写码（如 SAL/SHI）当成属名前缀去误匹配 Salinibacter/Shinella。
    if raw and (code is None or len(raw) >= 2):
        names.add(raw)
    if code:
        for extra in _EXTRA_SPECIES_TOKENS.get(code, ()):
            names.add(extra)
        spec = load_registry().pathogens.get(code)
        if spec is not None:
            for value in (spec.display_name, *spec.gside_labels):
                tokens = _species_tokens(value)
                if tokens:
                    names.add(tokens)
    return names


def _tokens_match_prefix(shorter: tuple[str, ...], longer: tuple[str, ...]) -> bool:
    if not shorter or len(shorter) > len(longer):
        return False
    for index, (left, right) in enumerate(
        zip(shorter, longer, strict=False)
    ):
        if index == 0:
            if left == right:
                continue
            # gside 标签对二名法允许单字母属名缩写（如 V_parahaemolyticus ↔ Vibrio parahaemolyticus），
            # 但禁止普通前缀匹配把 SAL 误配到 Salinibacter。
            if (
                len(shorter) >= 2
                and (len(left) == 1 or len(right) == 1)
                and (left.startswith(right) or right.startswith(left))
            ):
                continue
            return False
        elif left != right:
            return False
    return True


def _matches_declared(name: str, declared: str) -> bool:
    target_tokens = _species_tokens(name)
    if not target_tokens:
        return False
    return any(
        _tokens_match_prefix(candidate, target_tokens)
        or _tokens_match_prefix(target_tokens, candidate)
        for candidate in _declared_candidates(declared)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--bracken", required=True, type=Path)
    parser.add_argument("--declared-species", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    payload = build_result(args.report.read_text(), args.bracken.read_text(), args.declared_species)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
