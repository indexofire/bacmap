"""Snakemake database preflight: fail fast, never download (v1.10.38).

The workflow rule passes the already merged config, the effective environment
and the actual samples_file used by this run.  A failed preflight removes any
stale success marker (``.database_preflight.json``) and only writes a clearly
marked diagnostic sidecar so a retry never trusts an old pass.
"""

import contextlib
import json
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any


def _read_samples_file(path: Path) -> dict[str, str]:
    """sample id → declared species (empty mapping when unreadable)."""
    import csv

    if not path.is_file():
        return {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh, delimiter="\t"))
    except (OSError, UnicodeDecodeError):
        return {}
    out: dict[str, str] = {}
    for row in rows:
        sid = str(row.get("sample") or "").strip()
        if sid:
            out[sid] = str(row.get("species") or "").strip()
    return out


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _resolve_refs_dir(home: Path, env: dict[str, str]) -> Path | None:
    raw = str(env.get("BACMAP_REFS_DIR", "") or "").strip()
    if not raw:
        return None
    refs = Path(raw).expanduser()
    if not refs.is_absolute():
        refs = home / refs
    return refs


def _effective_env_and_config(
    home: Path, config: dict[str, Any], env: dict[str, str]
) -> tuple[dict[str, str], dict[str, Any]]:
    """Mirror rule-side environment/path resolution (BACMAP_REFS_DIR etc.)."""
    eff_env = dict(env)
    eff_config = dict(config)
    refs = _resolve_refs_dir(home, eff_env)
    if refs is not None:
        eff_env["BACMAP_REFS_DIR"] = str(refs)
        tools = eff_config.get("tools")
        tools = dict(tools) if isinstance(tools, dict) else {}
        annotation = tools.get("annotation")
        annotation = dict(annotation) if isinstance(annotation, dict) else {}
        bakta = annotation.get("bakta")
        bakta = dict(bakta) if isinstance(bakta, dict) else {}
        eggnog = annotation.get("eggnog")
        eggnog = dict(eggnog) if isinstance(eggnog, dict) else {}
        if not str(eff_env.get("BACMAP_BAKTA_DB", "") or "").strip() and not str(
            bakta.get("db", "") or ""
        ).strip():
            eff_env["BACMAP_BAKTA_DB"] = str(refs / "bakta" / "db-light")
        if not str(eff_env.get("BACMAP_EGGNOG_DATA_DIR", "") or "").strip() and not str(
            eggnog.get("data_dir", "") or ""
        ).strip():
            eff_env["BACMAP_EGGNOG_DATA_DIR"] = str(refs / "eggnog")
        annotation["bakta"] = bakta
        annotation["eggnog"] = eggnog
        tools["annotation"] = annotation
        eff_config["tools"] = tools
    return eff_env, eff_config


def _staged_home(home: Path, samples_file: Path, workdir: Path) -> Path | None:
    """Mirror ``home`` with the actual samples_file at the canonical path.

    ``preflight_resources`` reads ``<home>/workflows/bacmap/config/samples.tsv``;
    when the run uses a custom/run-scoped samples file we stage symlinks to the
    same deployment/config/resources so validation checks that file's samples.
    """
    home_abs = home.resolve()
    samples_abs = samples_file.resolve()
    default_tsv = home_abs / "workflows" / "bacmap" / "config" / "samples.tsv"
    try:
        if default_tsv.is_file() and samples_abs == default_tsv.resolve():
            return None
    except OSError:
        pass
    tmp_root = Path(tempfile.mkdtemp(prefix=".preflight-home-", dir=str(workdir)))
    try:
        for child in home_abs.iterdir():
            if child.name == "workflows":
                continue
            (tmp_root / child.name).symlink_to(child, target_is_directory=child.is_dir())
        real_cfg = home_abs / "workflows" / "bacmap" / "config"
        staged_cfg = tmp_root / "workflows" / "bacmap" / "config"
        staged_cfg.mkdir(parents=True, exist_ok=True)
        if real_cfg.is_dir():
            for entry in real_cfg.iterdir():
                if entry.name == "samples.tsv":
                    continue
                (staged_cfg / entry.name).symlink_to(entry)
        (staged_cfg / "samples.tsv").symlink_to(samples_abs)
    except OSError:
        shutil.rmtree(tmp_root, ignore_errors=True)
        raise
    return tmp_root


def _remap_report(report: Any, staged_home: Path, home: Path) -> Any:
    prefix = str(staged_home)
    real = str(home)

    def remap_path(path: str) -> str:
        if path == prefix:
            return real
        if path.startswith(prefix + os.sep):
            return real + path[len(prefix):]
        return path

    def fix(item: Any) -> Any:
        path = str(getattr(item, "path", ""))
        new_path = remap_path(path)
        if new_path == path:
            return item
        try:
            return replace(item, path=new_path)
        except TypeError:
            with contextlib.suppress(AttributeError, TypeError):
                item.path = new_path
            return item

    changes: dict[str, tuple[Any, ...]] = {}
    for attr in ("checked", "skipped", "decisions"):
        items = getattr(report, attr, None)
        if items is None:
            continue
        changes[attr] = tuple(fix(item) for item in items)
    if not changes:
        return report
    try:
        return replace(report, **changes)
    except TypeError:
        for attr, value in changes.items():
            with contextlib.suppress(AttributeError, TypeError):
                setattr(report, attr, value)
        return report


def main() -> None:
    home = Path(snakemake.params.home)
    workdir = Path(snakemake.params.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    request_path = workdir / ".bacmap_request.json"
    samples: list[str] = []
    annotation = True
    taxonomy_validation: bool | None = None
    species_mode = ""
    species_escalation: bool | None = None
    species_mode_max = ""
    enabled_modules: list[str] | None = None
    manifest_panels: list[str] | None = None
    if request_path.is_file():
        try:
            loaded_req = json.loads(request_path.read_text(encoding="utf-8"))
            request = loaded_req if isinstance(loaded_req, dict) else {}
        except (OSError, ValueError):
            request = {}
        samples = [str(item) for item in request.get("samples") or []]
        annotation = bool(request.get("annotation", True))
        if isinstance(request.get("taxonomy_validation"), bool):
            taxonomy_validation = bool(request["taxonomy_validation"])
        species_mode = str(request.get("species_mode") or "")
        if isinstance(request.get("species_escalation"), bool):
            species_escalation = bool(request["species_escalation"])
        species_mode_max = str(request.get("species_mode_max") or "")
        raw_mods = request.get("enabled_modules")
        if isinstance(raw_mods, list):
            enabled_modules = [str(m) for m in raw_mods]
    manifest_env = str(os.environ.get("BACMAP_PIPELINE_MANIFEST") or "").strip()
    if manifest_env:
        m_path = Path(manifest_env)
        if m_path.is_file():
            try:
                loaded_manifest = json.loads(m_path.read_text(encoding="utf-8"))
                m_data = loaded_manifest if isinstance(loaded_manifest, dict) else {}
            except (OSError, ValueError):
                m_data = {}
            if enabled_modules is None and isinstance(m_data.get("enabled_modules"), list):
                enabled_modules = [str(m) for m in m_data["enabled_modules"]]
            cc = m_data.get("compiled_config")
            if isinstance(cc, dict):
                if isinstance(cc.get("panel_databases"), list) and cc["panel_databases"]:
                    manifest_panels = [str(d).strip() for d in cc["panel_databases"] if str(d).strip()]
                if not request_path.is_file():
                    if "annotation" in cc:
                        annotation = bool(cc["annotation"])
                    if "taxonomy_validation" in cc and taxonomy_validation is None:
                        taxonomy_validation = bool(cc["taxonomy_validation"])
                    if cc.get("species_mode") and not species_mode:
                        species_mode = str(cc["species_mode"])
                    if "species_escalation" in cc and species_escalation is None:
                        species_escalation = bool(cc["species_escalation"])
                    if cc.get("species_mode_max") and not species_mode_max:
                        species_mode_max = str(cc["species_mode_max"])
    if enabled_modules is not None and "annotation" not in enabled_modules:
        annotation = False
    if not samples:
        samples = [item for item in str(snakemake.params.samples).split() if item]
    if os.environ.get("BACMAP_ANNOTATION_ENABLED", "1").strip().lower() in {
        "0", "false", "no", "off",
    }:
        annotation = False

    from bacmap.core.analysis.database_panels import groups_from_databases
    from bacmap.core.pathogen_registry import resolve_species
    from bacmap.core.pipeline.definitions import pipeline_preflight_stages
    from bacmap.core.pipeline.resources import preflight_resources
    from bacmap.core.tool_selection import PanelSelection, load_selection
    from bacmap.workflow.selection_path import resolve_tool_selection_path

    config_raw = getattr(snakemake, "config", {})
    config = dict(config_raw) if isinstance(config_raw, dict) else {}
    samples_file_raw = str(getattr(snakemake.params, "samples_file", "") or "").strip()
    if not samples_file_raw:
        samples_file_raw = str(config.get("samples_file", "") or "").strip()
    samples_file: Path | None = None
    if samples_file_raw:
        candidate = Path(samples_file_raw).expanduser()
        if not candidate.is_absolute():
            candidate = home / "workflows" / "bacmap" / candidate
        samples_file = candidate

    target = Path(snakemake.output[0])
    target.parent.mkdir(parents=True, exist_ok=True)
    failed_sidecar = target.parent / ".database_preflight.failed.json"

    # Fail fast on UNK/unresolved declared species: workflow species routing is
    # declaration-driven and must not silently emit NO_SCHEME stubs.
    if samples_file is not None:
        declared = _read_samples_file(samples_file)
        unknown = [
            sid for sid in samples
            if sid in declared and resolve_species(declared[sid]) is None
        ]
        if unknown:
            err_msg = (
                "数据库预检失败：samples.tsv 物种未识别/UNK，请在登记时提供明确的 "
                "species（--species）后再分析: " + ", ".join(unknown)
            )
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
            _atomic_write_json(
                failed_sidecar,
                {
                    "ok": False,
                    "error": err_msg,
                    "unknown_samples": unknown,
                },
            )
            print(err_msg, file=sys.stderr)
            raise SystemExit(1)

    env_eff, config_eff = _effective_env_and_config(home, config, dict(os.environ))
    selection_path = resolve_tool_selection_path(config_eff, home)
    selection = load_selection(selection_path, home=home)
    if (
        manifest_panels
        and not str(config_eff.get("tool_selection") or config_eff.get("db_selection") or "").strip()
    ):
        selection = selection.model_copy(
            update={"panels": PanelSelection(**groups_from_databases(manifest_panels))}
        )

    staged = None
    preflight_home = home
    if samples_file is not None and samples_file.is_file():
        staged = _staged_home(home, samples_file, workdir)
        if staged is not None:
            preflight_home = staged
    try:
        stages = (
            pipeline_preflight_stages(enabled_modules)
            if enabled_modules is not None
            else None
        )
        kwargs: dict[str, Any] = {
            "annotation": annotation,
            "config": config_eff,
            "env": env_eff,
            "selection": selection,
            "stages": stages,
            "taxonomy_validation": taxonomy_validation,
            "species_mode": species_mode,
            "species_escalation": species_escalation,
            "species_mode_max": species_mode_max,
        }
        optional_keys = (
            "stages",
            "taxonomy_validation",
            "species_mode",
            "species_escalation",
            "species_mode_max",
            "config",
            "env",
        )
        while True:
            try:
                report = preflight_resources(
                    preflight_home, samples, **kwargs
                )
                break
            except TypeError as exc:
                message = str(exc)
                if "unexpected keyword" not in message:
                    raise
                removed = False
                for key in optional_keys:
                    if key in kwargs and f"'{key}'" in message:
                        kwargs.pop(key)
                        removed = True
                        break
                if not removed:
                    raise
    finally:
        if staged is not None:
            shutil.rmtree(staged, ignore_errors=True)
    if staged is not None:
        report = _remap_report(report, staged, home)

    if not report.ok:
        # Never leave a stale success marker behind after a failed check.
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        _atomic_write_json(failed_sidecar, report.as_dict())
        print("数据库预检失败：\n" + report.failure_message(), file=sys.stderr)
        raise SystemExit(1)

    _atomic_write_json(target, report.as_dict())
    with contextlib.suppress(OSError):
        failed_sidecar.unlink(missing_ok=True)


main()
