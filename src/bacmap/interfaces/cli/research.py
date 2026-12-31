"""CLI commands for Research Workbench (``bacmap research ...``).

Thin facade coordinating six cohesive sibling modules:

* ``_research_common``: shared service factories, JSON/member loaders, and
  error-formatting helpers.
* ``_research_sessions_figures``: session listing/creation/artifacts and
  figure runtime/recipe/draft/render commands.
* ``_research_phylo_stats``: phylogenetic, analysis/statistics, advstats,
  package, request, and evidence commands.
* ``_research_objects``: Study/Cohort/Plan/Claim/Experiment/Publication/
  Outbreak/Sensitivity/Explore/Benchmark commands.
* ``_research_hotspots_refs``: literature reference and research hotspot /
  queryer commands.
* ``_research_parsers``: full argparse subcommand registration tree.

Monkeypatch seams (``phylo``, ``_load_profile``, ``_load_plan``, and
``_reference_service``) are preserved on this facade so existing CLI tests and
callers can patch ``bacmap.interfaces.cli.research.<name>`` transparently.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from bacmap.interfaces.cli import (
    _research_hotspots_refs,
    _research_phylo_stats,
)
from bacmap.interfaces.cli._research_common import (
    _emit,
    _hotspot_error,
    _hotspot_service,
    _load_json_arg,
    _load_members,
    _object_error,
    _object_service,
    _reference_service,
    _request_service,
    _service,
    _strict_nonneg_int,
)
from bacmap.interfaces.cli._research_hotspots_refs import (
    run_hotspot_claim,
    run_hotspot_create,
    run_hotspot_ls,
    run_hotspot_mining,
    run_hotspot_promote,
    run_hotspot_report,
    run_hotspot_reports,
    run_hotspot_scan,
    run_hotspot_seen,
    run_hotspot_show,
    run_match_dismiss,
    run_queryer_add,
    run_queryer_delete,
    run_queryer_ls,
    run_queryer_scan,
    run_queryer_update,
    run_reference_import,
    run_reference_lookup,
)
from bacmap.interfaces.cli._research_objects import (
    run_benchmark,
    run_claim_create,
    run_claim_export,
    run_claim_exports,
    run_claim_from_session,
    run_claim_ls,
    run_claim_review,
    run_claim_show,
    run_cohort_create,
    run_cohort_freeze,
    run_cohort_ls,
    run_cohort_preview,
    run_experiment_ls,
    run_experiment_record,
    run_explore,
    run_outbreak,
    run_plan_create,
    run_plan_freeze,
    run_plan_run,
    run_plan_update,
    run_publication,
    run_sensitivity,
    run_study_create,
    run_study_ls,
    run_study_show,
)
from bacmap.interfaces.cli._research_parsers import _register_research_parser
from bacmap.interfaces.cli._research_phylo_stats import (
    _load_plan,
    _load_profile,
    _maybe_save_analysis,
    run_advstats_render,
    run_analysis_list,
    run_analysis_save,
    run_analysis_show,
    run_evidence,
    run_package,
    run_request_approve,
    run_request_create,
    run_request_list,
    run_request_reject,
    run_request_show,
    run_stats_logistic,
    run_stats_power,
    run_stats_validate,
)
from bacmap.interfaces.cli._research_sessions_figures import (
    _runtime_status,
    run_artifact,
    run_create,
    run_figure_attach,
    run_figure_draft,
    run_figure_drafts,
    run_figure_feedback,
    run_figure_finalize,
    run_figure_recipes,
    run_figure_reject,
    run_figure_render,
    run_figure_runtimes,
    run_figure_spec,
    run_figure_template,
    run_ls,
    run_show,
)
from bacmap.research import phylo


def run_phylo_profile(args: argparse.Namespace) -> None:
    _research_phylo_stats.run_phylo_profile(args, phylo_mod=phylo)


def run_phylo_plan(args: argparse.Namespace) -> None:
    _research_phylo_stats.run_phylo_plan(
        args, load_profile_fn=_load_profile, phylo_mod=phylo
    )


def run_phylo_validate(args: argparse.Namespace) -> None:
    _research_phylo_stats.run_phylo_validate(
        args,
        load_profile_fn=_load_profile,
        load_plan_fn=_load_plan,
        phylo_mod=phylo,
    )


def run_phylo_xml(args: argparse.Namespace) -> None:
    _research_phylo_stats.run_phylo_xml(
        args,
        load_profile_fn=_load_profile,
        load_plan_fn=_load_plan,
        phylo_mod=phylo,
    )


def run_phylo_iqtree(args: argparse.Namespace) -> None:
    _research_phylo_stats.run_phylo_iqtree(
        args, load_plan_fn=_load_plan, phylo_mod=phylo
    )


def run_reference_add(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_add(
        args, reference_service_fn=_reference_service
    )


def run_reference_ls(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_ls(
        args, reference_service_fn=_reference_service
    )


def run_reference_show(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_show(
        args, reference_service_fn=_reference_service
    )


def run_reference_link(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_link(
        args, reference_service_fn=_reference_service
    )


def run_reference_unlink(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_unlink(
        args, reference_service_fn=_reference_service
    )


def run_reference_for_claim(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_for_claim(
        args, reference_service_fn=_reference_service
    )


def run_reference_export(args: argparse.Namespace) -> None:
    _research_hotspots_refs.run_reference_export(
        args, reference_service_fn=_reference_service
    )


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    _register_research_parser(sub, add_home, add_json, sys.modules[__name__])


__all__ = [
    "_emit",
    "_hotspot_error",
    "_hotspot_service",
    "_load_json_arg",
    "_load_members",
    "_load_plan",
    "_load_profile",
    "_maybe_save_analysis",
    "_object_error",
    "_object_service",
    "_reference_service",
    "_request_service",
    "_runtime_status",
    "_service",
    "_strict_nonneg_int",
    "add_parser",
    "phylo",
    "run_advstats_render",
    "run_analysis_list",
    "run_analysis_save",
    "run_analysis_show",
    "run_artifact",
    "run_benchmark",
    "run_claim_create",
    "run_claim_export",
    "run_claim_exports",
    "run_claim_from_session",
    "run_claim_ls",
    "run_claim_review",
    "run_claim_show",
    "run_cohort_create",
    "run_cohort_freeze",
    "run_cohort_ls",
    "run_cohort_preview",
    "run_create",
    "run_evidence",
    "run_experiment_ls",
    "run_experiment_record",
    "run_explore",
    "run_figure_attach",
    "run_figure_draft",
    "run_figure_drafts",
    "run_figure_feedback",
    "run_figure_finalize",
    "run_figure_recipes",
    "run_figure_reject",
    "run_figure_render",
    "run_figure_runtimes",
    "run_figure_spec",
    "run_figure_template",
    "run_hotspot_claim",
    "run_hotspot_create",
    "run_hotspot_ls",
    "run_hotspot_mining",
    "run_hotspot_promote",
    "run_hotspot_report",
    "run_hotspot_reports",
    "run_hotspot_scan",
    "run_hotspot_seen",
    "run_hotspot_show",
    "run_ls",
    "run_match_dismiss",
    "run_outbreak",
    "run_package",
    "run_phylo_iqtree",
    "run_phylo_plan",
    "run_phylo_profile",
    "run_phylo_validate",
    "run_phylo_xml",
    "run_plan_create",
    "run_plan_freeze",
    "run_plan_run",
    "run_plan_update",
    "run_publication",
    "run_queryer_add",
    "run_queryer_delete",
    "run_queryer_ls",
    "run_queryer_scan",
    "run_queryer_update",
    "run_reference_add",
    "run_reference_export",
    "run_reference_for_claim",
    "run_reference_import",
    "run_reference_link",
    "run_reference_lookup",
    "run_reference_ls",
    "run_reference_show",
    "run_reference_unlink",
    "run_request_approve",
    "run_request_create",
    "run_request_list",
    "run_request_reject",
    "run_request_show",
    "run_sensitivity",
    "run_show",
    "run_stats_logistic",
    "run_stats_power",
    "run_stats_validate",
    "run_study_create",
    "run_study_ls",
    "run_study_show",
]
