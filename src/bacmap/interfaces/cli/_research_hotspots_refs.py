"""Reference library, hotspot, queryer, and match CLI command handlers."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli._research_common import (
    _emit,
    _hotspot_error,
    _hotspot_service,
    _load_json_arg,
    _reference_service,
)
from bacmap.interfaces.cli.terminal import safe_print
from bacmap.research.hotspot_mining import summarize_hotspot
from bacmap.research.hotspot_report import (
    generate_hotspot_report,
    list_hotspot_reports,
)
from bacmap.research.hotspots import QueryValidationError


def run_reference_add(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    try:
        payload = reference_service_fn(args).add_reference(
            title=args.title,
            doi=args.doi,
            pmid=args.pmid,
            authors=args.authors,
            journal=args.journal,
            year=args.year,
            abstract=args.abstract,
            url=args.url,
            source=args.source,
            actor=args.by,
        )
    except (ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(payload, True)
    else:
        safe_print(f"{payload['reference_id']}  {payload['title']}")


def run_reference_ls(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    items = reference_service_fn(args).list_references(args.q, args.limit)
    if args.json:
        _emit([item.model_dump(mode="json") for item in items], True)
        return
    for item in items:
        safe_print(
            f"{item.reference_id}  {item.year or ''}  {item.journal}  {item.title}"
        )


def run_reference_show(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    try:
        item = reference_service_fn(args).get_reference(args.reference_id)
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(item.model_dump(mode="json"), True)
        return
    safe_print(f"{item.reference_id}  {item.title}")
    safe_print(f"  {item.authors} · {item.journal} {item.year or ''}")
    safe_print(f"  DOI {item.doi or '—'}  PMID {item.pmid or '—'}")


def run_reference_link(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    try:
        link = reference_service_fn(args).link_to_claim(
            args.claim_id, args.reference_id, role=args.role, actor=args.by
        )
    except (KeyError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(link.model_dump(mode="json"), True)
    else:
        safe_print(f"{link.claim_id} -> {link.reference_id}  {link.role}")


def run_reference_unlink(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    try:
        removed = reference_service_fn(args).unlink_from_claim(
            args.claim_id, args.reference_id, actor=args.by
        )
    except (KeyError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit({"ok": removed}, True)
    else:
        safe_print(f"removed={removed}")


def run_reference_for_claim(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    try:
        items = reference_service_fn(args).claim_references(args.claim_id)
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(items, True)
        return
    for item in items:
        safe_print(f"{item['reference_id']}  {item.get('role')}  {item.get('title')}")


def run_reference_lookup(args: argparse.Namespace) -> None:
    from bacmap.research.reference_lookup import (
        LiteratureDisabledError,
        LiteratureLookupError,
        import_reference_lookup,
    )

    try:
        payload = import_reference_lookup(
            Path(args.home),
            doi=args.doi,
            pmid=args.pmid,
            actor=args.by,
        )
    except (LiteratureDisabledError, LiteratureLookupError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(payload, True)
    else:
        safe_print(f"{payload['reference_id']}  {payload['title']}")
        safe_print(
            f"  {payload.get('authors', '')} · {payload.get('journal', '')} "
            f"{payload.get('year') or ''}"
        )


def run_reference_import(args: argparse.Namespace) -> None:
    from bacmap.research.reference_import import import_references

    try:
        if args.text:
            text = args.text
        elif args.file:
            path = Path(args.file).expanduser()
            text = path.read_text(encoding="utf-8")
        else:
            raise ValueError("reference import needs a file or --text")
        result = import_references(
            Path(args.home), text, fmt=args.format, actor=args.by
        )
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(
            f"parsed={result['parsed']} imported={result['imported']} "
            f"deduplicated={result['deduplicated']} errors={len(result['errors'])}"
        )
        for error in result["errors"]:
            safe_print(f"  {error}")


def run_reference_export(
    args: argparse.Namespace,
    *,
    reference_service_fn: Callable[[argparse.Namespace], Any] = _reference_service,
) -> None:
    from bacmap.research.reference_format import render_bibliography

    try:
        service = reference_service_fn(args)
        if args.claim_id:
            refs = service.claim_references(args.claim_id)
        else:
            refs = [
                item.model_dump(mode="json")
                for item in service.list_references(args.q, 500)
            ]
        text = render_bibliography(refs, args.format)
        if args.out:
            target = Path(args.out).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(
            {
                "format": args.format,
                "count": len(refs),
                "out": str(target) if args.out else "",
                "text": "" if args.out else text,
            },
            True,
        )
    elif args.out:
        safe_print(str(target))
    else:
        safe_print(text, end="")


def run_hotspot_ls(args: argparse.Namespace) -> None:
    items = _hotspot_service(args).list_hotspots(
        args.limit, include_archived=args.include_archived, user_id=args.by
    )
    if args.json:
        _emit([item.model_dump(mode="json") for item in items], True)
        return
    for item in items:
        safe_print(
            f"{item.hotspot_id}  {item.status.value:<8} "
            f"q={item.queryer_count:<2} matches={item.match_count:<4} "
            f"unread={item.unread_count:<3} {item.title}"
        )


def run_hotspot_create(args: argparse.Namespace) -> None:
    tags = [tag.strip() for tag in args.tags.split(",") if tag.strip()]
    try:
        hotspot = _hotspot_service(args).create_hotspot(
            args.title, args.question, tags, actor=args.by
        )
    except (QueryValidationError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(hotspot.model_dump(mode="json"), True)
    else:
        safe_print(f"{hotspot.hotspot_id}  {hotspot.status.value}  {hotspot.title}")


def run_hotspot_show(args: argparse.Namespace) -> None:
    try:
        detail = _hotspot_service(args).get_hotspot(
            args.hotspot_id, match_limit=args.match_limit, user_id=args.by
        )
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(detail, True)
        return
    hotspot = detail["hotspot"]
    safe_print(f"{hotspot['hotspot_id']}  {hotspot['status']}  {hotspot['title']}")
    safe_print(f"  question: {hotspot['question']}")
    safe_print(
        f"  queryers: {len(detail['queryers'])}  matches: {detail['match_total']}"
    )
    for queryer in detail["queryers"]:
        safe_print(
            f"    {queryer['queryer_id']}  v{queryer['dsl_version']}  "
            f"active={queryer['active']}  matches={queryer['match_count']}  "
            f"{queryer['name']}"
        )
    for match in detail["matches"][:10]:
        summary = (match.get("evidence") or {}).get("summary") or {}
        safe_print(
            f"    {match['subject_id']}  {summary.get('species', '')}  "
            f"{summary.get('mlst_st', '')}  {match['matched_at']}"
        )


def run_hotspot_scan(args: argparse.Namespace) -> None:
    try:
        result = _hotspot_service(args).scan_hotspot(args.hotspot_id, actor=args.by)
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(f"new matches: {result['new_matches']}")
        for item in result["queryers"]:
            safe_print(
                f"  {item.get('queryer_id')}: +{item.get('new_matches', 0)}"
                f"  {item.get('error', '')}"
            )


def run_hotspot_promote(args: argparse.Namespace) -> None:
    try:
        result = _hotspot_service(args).promote(
            args.hotspot_id,
            question=args.question,
            create_plan=args.create_plan,
            actor=args.by,
        )
    except (KeyError, QueryValidationError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(f"study:  {result['study']['study_id']}")
        safe_print(
            f"cohort: {result['cohort']['cohort_id']}  members={result['members']}"
        )
        if result.get("plan"):
            safe_print(f"plan:   {result['plan']['plan_id']}  (draft)")
        for warning in result.get("plan_warnings") or []:
            safe_print(f"  warning: {warning}")


def run_hotspot_mining(args: argparse.Namespace) -> None:
    try:
        result = summarize_hotspot(
            Path(args.home),
            args.hotspot_id,
            queryer_id=args.queryer_id,
            background=args.background,
            min_matches=args.min_matches,
        )
    except (KeyError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
        return
    safe_print(
        f"matches={result['n_matches']}  strains={result['n_unique_strains']}  "
        f"background={result['n_background']}"
    )
    for item in result["genes"]["enrichment"][:10]:
        safe_print(
            f"  {item['gene']:<18} match={item['match_pct']:>5}%  "
            f"bg={item['background_pct']:>5}%  OR={item['odds_ratio']}  "
            f"q={item['q_value']}"
        )
    for warning in result["warnings"]:
        safe_print(f"  warning: {warning}")


def run_queryer_add(args: argparse.Namespace) -> None:
    try:
        dsl = _load_json_arg(args.dsl, "dsl")
        queryer = _hotspot_service(args).create_queryer(
            args.hotspot_id,
            args.name,
            dsl,
            actor=args.by,
            backfill=not args.no_backfill,
        )
    except (KeyError, QueryValidationError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(queryer.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{queryer.queryer_id}  v{queryer.dsl_version}  matches={queryer.match_count}"
        )


def run_queryer_ls(args: argparse.Namespace) -> None:
    try:
        detail = _hotspot_service(args).get_hotspot(
            args.hotspot_id, match_limit=1, user_id=args.by
        )
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(detail["queryers"], True)
        return
    for queryer in detail["queryers"]:
        safe_print(
            f"{queryer['queryer_id']}  v{queryer['dsl_version']}  "
            f"active={queryer['active']}  matches={queryer['match_count']}  "
            f"{queryer['name']}"
        )


def run_queryer_update(args: argparse.Namespace) -> None:
    dsl = _load_json_arg(args.dsl, "dsl") if args.dsl else None
    active = True if args.active else False if args.inactive else None
    try:
        queryer = _hotspot_service(args).update_queryer(
            args.queryer_id,
            name=args.name,
            dsl=dsl,
            active=active,
            actor=args.by,
        )
    except (KeyError, QueryValidationError, ValueError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(queryer.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{queryer.queryer_id}  v{queryer.dsl_version}  "
            f"active={queryer.active}  matches={queryer.match_count}"
        )


def run_queryer_scan(args: argparse.Namespace) -> None:
    try:
        result = _hotspot_service(args).scan_queryer(args.queryer_id, actor=args.by)
    except (KeyError, QueryValidationError) as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(result, True)
    else:
        safe_print(
            f"{result['queryer_id']}  scanned={result['scanned']}  "
            f"matched={result['matched']}  new={result['new_matches']}"
        )


def run_queryer_delete(args: argparse.Namespace) -> None:
    try:
        _hotspot_service(args).delete_queryer(args.queryer_id, actor=args.by)
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit({"ok": True, "queryer_id": args.queryer_id}, True)
    else:
        safe_print(f"deleted {args.queryer_id}")


def run_hotspot_report(args: argparse.Namespace) -> None:
    try:
        report = generate_hotspot_report(
            Path(args.home),
            args.hotspot_id,
            queryer_id=args.queryer_id,
            background=args.background,
            min_matches=args.min_matches,
            actor=args.by,
        )
        text = Path(report["path"]).read_text(encoding="utf-8")
        if args.out:
            out = Path(args.out).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            report["out"] = str(out)
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        _emit(report, True)
    else:
        safe_print(f"{report['report_id']}  {report['sha256']}")
        safe_print(report.get("out") or report["path"])


def run_hotspot_reports(args: argparse.Namespace) -> None:
    try:
        items = list_hotspot_reports(
            Path(args.home), args.hotspot_id, limit=args.limit
        )
    except KeyError as exc:
        raise SystemExit(str(exc.args[0]) if exc.args else str(exc)) from exc
    if args.json:
        _emit(items, True)
        return
    for item in items:
        safe_print(
            f"{item['report_id']}  {item['created_at']}  "
            f"bg={item['background']}  {item['sha256'][:12]}"
        )


def run_hotspot_seen(args: argparse.Namespace) -> None:
    try:
        updated = _hotspot_service(args).mark_seen(
            args.hotspot_id,
            args.match_id or None,
            user_id=args.by,
        )
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit({"updated": updated, "user_id": args.by}, True)
    else:
        safe_print(f"marked {updated} match(es) as seen for {args.by}")


def run_hotspot_claim(args: argparse.Namespace) -> None:
    try:
        claim = _hotspot_service(args).create_claim_draft(
            args.hotspot_id,
            study_id=args.study_id,
            claim_type=args.claim_type,
            wording=args.wording,
            evidence_level=args.evidence_level,
            report_id=args.report_id,
            actor=args.by,
        )
    except Exception as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit(claim.model_dump(mode="json"), True)
    else:
        safe_print(
            f"{claim.claim_id}  {claim.status.value}  {claim.evidence_level.value}"
        )


def run_match_dismiss(args: argparse.Namespace) -> None:
    try:
        ok = _hotspot_service(args).dismiss_match(args.match_id, user_id=args.by)
    except KeyError as exc:
        raise _hotspot_error(exc) from exc
    if args.json:
        _emit({"ok": ok, "match_id": args.match_id, "user_id": args.by}, True)
    else:
        safe_print(f"dismissed {args.match_id}")
