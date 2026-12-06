#!/usr/bin/env python3
"""Install bacmap's external analysis databases.

A single entry point for the installer and for later top-ups:

    pixi run python scripts/setup_databases.py --profile core
    pixi run python scripts/setup_databases.py --profile standard --species SAL,ECO
    pixi run python scripts/setup_databases.py --profile full

Profiles:
- ``skip``     nothing;
- ``core``     gspec core screens (CARD/VFDB/PlasmidFinder) + AMRFinderPlus;
- ``standard`` core + MLST/cgMLST schemes for the selected species + Bakta light;
- ``full``     standard + eggNOG-mapper.

The script is deliberately explicit: it prints every command and never guesses
a species.  ``--dry-run`` is safe and ``--json`` returns the plan without
running anything.  Downloads remain opt-in; a failed download is reported with
the exact command to retry and does not delete existing databases.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SPECIES = ("SAL", "ECO", "VPA", "LMO", "CJE", "KPN", "ABA", "CDP")
PROFILES = ("skip", "core", "standard", "full")
DEFAULT_BACMAP_HOME = Path(os.environ.get("BACMAP_HOME", "~/.local/share/bacmap")).expanduser()


@dataclass(frozen=True)
class Step:
    label: str
    argv: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"label": self.label, "command": self.argv}


def _home() -> Path:
    return Path(os.environ.get("BACMAP_HOME", str(DEFAULT_BACMAP_HOME))).expanduser()


def _species_codes(raw: str) -> list[str]:
    from bacmap.core.pathogen_registry import load_registry, resolve_species

    registry = load_registry()
    text = (raw or "default").strip().lower()
    if text in ("none", "-", ""):
        return []
    if text == "all":
        return sorted(registry.pathogens)
    names = DEFAULT_SPECIES if text == "default" else tuple(
        item.strip() for item in raw.split(",") if item.strip()
    )
    out: list[str] = []
    for name in names:
        code = resolve_species(name)
        if code is None:
            raise SystemExit(f"unknown species: {name!r} (use a code like SAL or 'all')")
        if code not in out:
            out.append(code)
    return out


def _schemes_for(codes: list[str], typing_mode: str = "both") -> list[str]:
    from bacmap.core.pathogen_registry import load_registry

    if typing_mode == "none":
        return []
    registry = load_registry()
    schemes: list[str] = []
    for code in codes:
        spec = registry.pathogens.get(code)
        if spec is None:
            continue
        candidates = []
        if typing_mode in ("both", "mlst"):
            candidates.append(spec.mlst_scheme)
        if typing_mode in ("both", "cgmlst"):
            candidates.append(spec.cgmlst_scheme)
        for scheme in candidates:
            if scheme and scheme not in schemes:
                schemes.append(scheme)
    return schemes


def _gspec_dir() -> Path:
    raw = os.environ.get("GSPEC_DATADIR", "")
    return Path(raw).expanduser() if raw else Path.home() / ".local" / "share" / "gspec" / "db"


def build_plan(
    profile: str,
    *,
    species: str = "default",
    annotation: str = "",
    typing_mode: str = "both",
    home: Path | None = None,
) -> tuple[list[Step], dict[str, Any]]:
    """Return (steps, summary) for a profile; no network or disk writes."""
    home = home or _home()
    if profile not in PROFILES:
        raise SystemExit(f"unknown profile: {profile!r} (choose {', '.join(PROFILES)})")
    if profile == "skip":
        return [], {"profile": profile, "species": [], "schemes": [], "steps": []}

    if typing_mode not in {"none", "mlst", "cgmlst", "both"}:
        raise SystemExit(f"unknown typing mode: {typing_mode!r}")
    codes = _species_codes(species) if profile in ("standard", "full") else []
    schemes = _schemes_for(codes, typing_mode)
    if annotation == "":
        annotation = "bakta" if profile == "standard" else ("both" if profile == "full" else "none")
    if annotation not in {"none", "bakta", "eggnog", "both"}:
        raise SystemExit(f"unknown annotation profile: {annotation!r}")

    gspec = _gspec_dir()
    core_dbs = [db for db in ("card", "vfdb", "plasmidfinder") if not (gspec / db).is_dir()]
    steps: list[Step] = []
    if core_dbs:
        steps.append(
            Step(
                "gspec core screens (CARD/VFDB/PlasmidFinder)",
                ["gspec", "db", "fetch", "-d", *core_dbs],
            )
        )
    amr = home / "data" / "db" / "amrfinderplus"
    amr_present = (amr / "AMR_CDS.fa").is_file() or (
        amr.is_dir()
        and any((child / "AMR_CDS.fa").is_file() for child in amr.iterdir() if child.is_dir())
    )
    if not amr_present:
        steps.append(Step("AMRFinderPlus database", ["amrfinder_update", "--database", str(amr)]))
    if profile in ("standard", "full"):
        for scheme in schemes:
            steps.append(Step(f"gmlst scheme {scheme}", ["gmlst", "scheme", "download", scheme]))
    if annotation in ("bakta", "both"):
        steps.append(
            Step(
                "Bakta light database",
                [
                    sys.executable,
                    str(Path(__file__).with_name("setup_annotation_dbs.py")),
                    "--bakta-only",
                    "--bakta-type",
                    "light",
                ],
            )
        )
    if annotation in ("eggnog", "both"):
        steps.append(
            Step(
                "eggNOG-mapper database",
                [
                    sys.executable,
                    str(Path(__file__).with_name("setup_annotation_dbs.py")),
                    "--eggnog-only",
                    "-y",
                ],
            )
        )
    summary = {
        "profile": profile,
        "species": codes,
        "schemes": schemes,
        "typing_mode": typing_mode,
        "annotation": annotation,
        "steps": [step.as_dict() for step in steps],
        "note": "annotation databases are large; run without --yes to inspect first",
    }
    return steps, summary


def _run_steps(steps: list[Step], *, dry_run: bool) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for step in steps:
        print(f"\n▸ {step.label}", flush=True)
        print("  $ " + " ".join(step.argv), flush=True)
        if dry_run:
            results.append({"label": step.label, "status": "dry-run"})
            continue
        try:
            proc = subprocess.run(step.argv, check=False)
        except OSError as exc:
            results.append({"label": step.label, "status": "missing", "error": str(exc)})
            print(f"  ! cannot run: {exc}", file=sys.stderr)
            continue
        status = "ok" if proc.returncode == 0 else f"failed (exit {proc.returncode})"
        results.append({"label": step.label, "status": status})
        if proc.returncode != 0:
            print(f"  ! {status}; retry with: {' '.join(step.argv)}", file=sys.stderr)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, default="standard")
    parser.add_argument(
        "--species",
        default="default",
        help="comma-separated codes/names, 'default', 'all' or 'none'",
    )
    parser.add_argument(
        "--typing-mode",
        choices=["none", "mlst", "cgmlst", "both"],
        default="both",
        help="pre-download MLST only, cgMLST only, both, or none",
    )
    parser.add_argument(
        "--annotation",
        choices=["none", "bakta", "eggnog", "both"],
        default="",
        help="override the profile's annotation choice",
    )
    parser.add_argument("--dry-run", action="store_true", help="print commands only")
    parser.add_argument("--json", action="store_true", help="print the plan as JSON and exit")
    parser.add_argument("--yes", action="store_true", help="run without an extra confirmation")
    args = parser.parse_args()

    steps, summary = build_plan(
        args.profile,
        species=args.species,
        annotation=args.annotation,
        typing_mode=args.typing_mode,
        home=_home(),
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print(f"bacmap database profile: {args.profile}")
    print(f"species: {', '.join(summary['species']) or 'none'}")
    print(f"typing: {summary['typing_mode']}")
    print(f"schemes: {', '.join(summary['schemes']) or 'none'}")
    print(f"annotation: {summary['annotation']}")
    if not steps:
        print("nothing to do")
        return 0
    if not args.dry_run and not args.yes:
        if not sys.stdin.isatty():
            print("non-interactive: pass --yes to run the downloads", file=sys.stderr)
            return 2
        answer = input("Run these downloads now? [y/N] ").strip().lower()
        if answer not in ("y", "yes", "是"):
            print("cancelled")
            return 0
    results = _run_steps(steps, dry_run=args.dry_run)
    failed = [item for item in results if item["status"].startswith("failed")]
    print("\nsummary:")
    for item in results:
        print(f"- {item['label']}: {item['status']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
