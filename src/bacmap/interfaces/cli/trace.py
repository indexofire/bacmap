"""``bacmap trace``：跨实验室脱敏溯源交换包（模式 A：导出 / 查询 / 临时只读比对）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from bacmap.interfaces.cli.parsers import add_subcommands
from bacmap.interfaces.cli.terminal import safe_print
from bacmap.interfaces.i18n import T
from bacmap.workflow.trace_exchange import (
    compare_trace_bundle,
    export_trace_bundle,
    inspect_exported_bundle,
    list_exported_bundles,
    resolve_exported_bundle,
)


def _parse_tags(items: list[str] | None) -> dict[str, str]:
    tags: dict[str, str] = {}
    for raw in items or []:
        if "=" not in raw:
            raise SystemExit(
                T(
                    f"invalid --tag {raw!r}; expected KEY=VALUE",
                    f"无效的 --tag 参数 {raw!r}，应为 KEY=VALUE 形式",
                )
            )
        key, val = raw.split("=", 1)
        tags[key.strip()] = val.strip()
    return tags


def _resolve_bundle_arg(home: Path, target: str) -> Path:
    cand = Path(target).expanduser()
    if cand.is_file():
        return cand
    return resolve_exported_bundle(home, target)


def run_export(args: argparse.Namespace) -> None:
    tags = _parse_tags(args.tag)
    out_path = Path(args.output).expanduser() if args.output else None
    try:
        res = export_trace_bundle(
            Path(args.home),
            args.sample_id,
            out_path=out_path,
            source_lab=args.lab or "",
            include_cgmlst=not args.no_cgmlst,
            include_skf=not args.no_skf,
            tags=tags,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from exc

    if args.json:
        safe_print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    manifest = res["manifest"]
    cg = manifest["modalities"]["cgmlst"]
    skf = manifest["modalities"]["skf"]
    safe_print(f"bundle_id : {res['bundle_id']}")
    safe_print(f"file      : {res['path']} ({res['size_bytes']} bytes)")
    safe_print(f"sha256    : {res['bundle_sha256']}")
    safe_print(
        f"sample    : {manifest['sample_id']} ({manifest['species_code'] or '-'} / "
        f"{manifest['species_name'] or '-'})"
    )
    safe_print(
        f"cgmlst    : {'yes' if cg['included'] else 'no'}"
        + (f" ({cg['scheme']}, {cg['n_called']}/{cg['n_total']} loci)" if cg["included"] else "")
    )
    safe_print(
        f"skf       : {'yes' if skf['included'] else 'no'}"
        + (f" ({skf['profile_key']}, {skf['size_bytes']} bytes)" if skf["included"] else "")
    )
    if res["dropped_tag_keys"]:
        safe_print(
            T(
                f"dropped non-whitelisted tags: {', '.join(res['dropped_tag_keys'])}",
                f"已按脱敏白名单丢弃标签：{', '.join(res['dropped_tag_keys'])}",
            )
        )


def run_list(args: argparse.Namespace) -> None:
    items = list_exported_bundles(Path(args.home), limit=args.limit)
    if args.json:
        safe_print(json.dumps({"items": items, "total": len(items)}, ensure_ascii=False, indent=2))
        return
    if not items:
        safe_print(
            T(
                "No exported trace bundles found under exports/trace/.",
                "exports/trace/ 目录下暂无已导出的溯源交换包。",
            )
        )
        return
    for row in items:
        cg_tag = (
            f"cgMLST:{row['cgmlst_scheme']}({row['cgmlst_n_called']})"
            if row["has_cgmlst"]
            else "cgMLST:-"
        )
        skf_tag = f"SKF:{row['skf_profile_key']}" if row["has_skf"] else "SKF:-"
        safe_print(
            f"{row['bundle_id']:<22} {row['sample_id']:<18} {row['species_code'] or '-':<6} "
            f"{cg_tag:<28} {skf_tag}"
        )


def run_show(args: argparse.Namespace) -> None:
    from bacmap.core.analysis.trace_bundle import inspect_trace_bundle

    home = Path(args.home)
    cand = Path(args.bundle).expanduser()
    try:
        if cand.is_file():
            info = inspect_trace_bundle(
                cand, include_alleles=args.alleles, max_alleles=args.max_alleles
            )
            info["file_name"] = cand.name
        else:
            info = inspect_exported_bundle(
                home, args.bundle, include_alleles=args.alleles, max_alleles=args.max_alleles
            )
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from exc

    if args.json:
        safe_print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    manifest = info["manifest"]
    safe_print(f"bundle_id : {manifest['bundle_id']}  (verified={info['verified']})")
    safe_print(f"file      : {info['file_name']} ({info['size_bytes']} bytes)")
    safe_print(f"sample    : {manifest['sample_id']}  lab={manifest['source_lab'] or '-'}")
    safe_print(f"species   : {manifest['species_code'] or '-'} / {manifest['species_name'] or '-'}")
    if info["cgmlst"] is not None:
        cg = info["cgmlst"]
        safe_print(
            f"cgmlst    : scheme={cg['scheme']} called={cg['n_called']}/{cg['n_total']} "
            f"sha256={cg['sha256'][:16]}..."
        )
    else:
        safe_print("cgmlst    : not included")
    if info["skf"] is not None:
        skf = info["skf"]
        safe_print(
            f"skf       : profile={skf['profile_key']} k={skf['kmer_size']} "
            f"size={skf['size_bytes']}B sha256={skf['sha256'][:16]}..."
        )
    else:
        safe_print("skf       : not included")


def run_compare(args: argparse.Namespace) -> None:
    home = Path(args.home)
    try:
        bundle_path = _resolve_bundle_arg(home, args.bundle)
        result = compare_trace_bundle(
            home,
            bundle_path,
            max_cgmlst_dist=args.max_cgmlst,
            max_snps=args.max_snps,
            top_n=args.top_n,
            prefilter=args.prefilter,
            prefilter_cgmlst_max=args.prefilter_cgmlst_max,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from exc

    if args.json:
        safe_print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    q = result["query"]
    s = result["summary"]
    pf = s["prefilter"]
    safe_print(
        f"query     : {q['sample_id']} ({q['species_code'] or '-'}, ST={q['mlst_st'] or '-'}, "
        f"lab={q['source_lab'] or '-'}) [ephemeral=True, local_db_modified=False]"
    )
    safe_print(
        f"prefilter : {pf['requested']} -> {pf['applied']} "
        f"({pf['candidates_selected']}/{pf['cohort_total']} SKA2 candidates)"
    )
    safe_print(
        f"compared  : cgmlst={s['cgmlst_compared']} (matches={s['cgmlst_match_count']}), "
        f"snv={s['snv_compared']} (matches={s['snv_match_count']}), "
        f"close={s['close_match_count']}"
    )
    for row in result["combined_matches"]:
        cg_s = "-" if row["cgmlst_distance"] is None else f"{row['cgmlst_distance']} alleles"
        snp_s = "-" if row["snps"] is None else f"{row['snps']} SNPs"
        addr = row["snp_address"] or "-"
        safe_print(
            f"  {row['local_sample_id']:<22} verdict={row['verdict']:<12} "
            f"snv={snp_s:<12} cgmlst={cg_s:<14} addr={addr}"
        )


def add_parser(sub: Any, add_home: Any, add_json: Any) -> None:
    p = sub.add_parser(
        "trace",
        help=T(
            "cross-lab desensitized traceability bundles (cgMLST + SKA2 .skf)",
            "跨实验室脱敏溯源交换包（cgMLST + SKA2 .skf 导出/查询/临时比对）",
        ),
    )
    s = add_subcommands(p, dest="trace_command")

    exp = s.add_parser(
        "export",
        help=T("export a sample's desensitized trace bundle", "导出单株脱敏溯源交换包"),
    )
    exp.add_argument("sample_id")
    exp.add_argument("-o", "--output", default="", help=T("output .zip path", "输出 .zip 路径"))
    exp.add_argument("--lab", default="", help=T("source lab code", "来源实验室代码"))
    exp.add_argument(
        "--no-cgmlst", action="store_true", help=T("exclude cgMLST profile", "不包含 cgMLST 谱")
    )
    exp.add_argument(
        "--no-skf", action="store_true", help=T("exclude SKA2 .skf sketch", "不包含 SKA2 .skf 草图")
    )
    exp.add_argument(
        "--tag",
        action="append",
        default=[],
        help=T(
            "whitelisted D1/D2 tag KEY=VALUE (year/region/source_type/serotype/note)",
            "白名单脱敏标签 KEY=VALUE（year/region/source_type/serotype/note）",
        ),
    )
    add_home(exp)
    add_json(exp)
    exp.set_defaults(func=run_export)

    ls = s.add_parser(
        "list",
        aliases=["ls"],
        help=T("list exported trace bundles", "列出已导出的溯源交换包"),
    )
    ls.add_argument("--limit", type=int, default=100)
    add_home(ls)
    add_json(ls)
    ls.set_defaults(func=run_list)

    show = s.add_parser(
        "show",
        help=T(
            "inspect and verify an exported trace bundle (cgMLST / SKF)",
            "校验并查询溯源交换包详情（cgMLST / SKF 数据）",
        ),
    )
    show.add_argument(
        "bundle",
        help=T("bundle_id, filename, or local path", "bundle_id、文件名或本地路径"),
    )
    show.add_argument(
        "--alleles",
        action="store_true",
        help=T("include cgMLST allele calls", "包含 cgMLST 位点等位基因编号"),
    )
    show.add_argument("--max-alleles", type=int, default=200)
    add_home(show)
    add_json(show)
    show.set_defaults(func=run_show)

    cmp_p = s.add_parser(
        "compare",
        help=T(
            "ephemeral read-only comparison of a trace bundle against this lab's DB",
            "临时只读比对外部溯源包与本实验室菌株库（不写入主库）",
        ),
    )
    cmp_p.add_argument(
        "bundle",
        help=T("local bundle path or exported bundle_id", "本地交换包路径或 bundle_id"),
    )
    cmp_p.add_argument("--max-cgmlst", type=int, default=50)
    cmp_p.add_argument("--max-snps", type=int, default=50)
    cmp_p.add_argument("--top-n", type=int, default=20)
    cmp_p.add_argument(
        "--prefilter",
        choices=("auto", "cgmlst", "st", "none"),
        default="auto",
        help=T(
            "SKA2 candidate prefilter strategy (auto: cgMLST -> MLST ST -> full)",
            "SKA2 候选菌株预筛策略（auto：优先 cgMLST，其次 MLST ST，否则全量）",
        ),
    )
    cmp_p.add_argument(
        "--prefilter-cgmlst-max",
        type=int,
        default=100,
        help=T(
            "max cgMLST allele distance for prefiltering SKA2 candidates",
            "按 cgMLST 预筛 SKA2 候选株的最大位点差阈值（默认 100）",
        ),
    )
    add_home(cmp_p)
    add_json(cmp_p)
    cmp_p.set_defaults(func=run_compare)
