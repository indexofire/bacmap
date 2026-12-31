"""gmlst MST JSON → Newick（报告渲染用，纯格式转换）。

输入：`gmlst visual mst --format json` 的 node/edge 载荷
（MST 边集无环，可确定性转为有根 Newick：根取 nodes[0]，枝长 = edge weight）。
输出：单行 Newick（含末尾分号），供 phylotree.js 渲染。

用法: mst_to_newick.py <mst_payload.json> [out.treefile]（缺省写 stdout）
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path


def _sanitize(label: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.\-]", "_", label)
    return s or "node"


def _unwrap(payload: dict) -> dict:
    """解封装 `gmlst visual * --format json` 的 {schema_version, data} 外壳。

    gmlst 0.5.5 把真正的 node/edge 载荷放在顶层 ``data`` 键下；直接读顶层
    ``nodes`` 会 KeyError，导致 cgMLST cohort 建树整条规则失败。
    """
    if not isinstance(payload, dict):
        return payload
    if "nodes" not in payload and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload


def _is_valid_node_id(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def to_newick(payload: dict) -> str:
    payload = _unwrap(payload)
    raw_nodes = payload.get("nodes") if isinstance(payload, dict) else None
    nodes = (
        [
            n
            for n in raw_nodes
            if isinstance(n, dict) and "id" in n and _is_valid_node_id(n["id"])
        ]
        if isinstance(raw_nodes, list)
        else []
    )
    if not nodes:
        return ";"
    raw_edges = payload.get("edges") if isinstance(payload, dict) else None
    edges = [e for e in raw_edges if isinstance(e, dict)] if isinstance(raw_edges, list) else []

    node_ids: list[object] = []
    node_id_set: set[object] = set()
    members_by_id: dict[object, list[str]] = {}
    for n in nodes:
        nid = n["id"]
        raw_members = n.get("members")
        if isinstance(raw_members, list) and raw_members:
            members = [
                _sanitize(str(m))
                for m in raw_members
                if m is not None and str(m).strip()
            ]
        else:
            members = []
        if not members:
            raw_label = n.get("label")
            fallback_label = (
                raw_label
                if raw_label is not None and str(raw_label).strip()
                else nid
            )
            members = [_sanitize(str(fallback_label))]
        if nid not in node_id_set:
            node_id_set.add(nid)
            node_ids.append(nid)
            members_by_id[nid] = members
        else:
            existing = members_by_id[nid]
            for m in members:
                if m not in existing:
                    existing.append(m)

    # Deduplicate undirected edges (keeping smallest weight) and drop invalid endpoints.
    edge_weights: dict[tuple[object, object], float] = {}
    for e in edges:
        src, dst = e.get("source"), e.get("target")
        if (
            not _is_valid_node_id(src)
            or not _is_valid_node_id(dst)
            or src not in node_id_set
            or dst not in node_id_set
            or src == dst
        ):
            continue
        raw_w = e.get("weight", 0)
        if isinstance(raw_w, bool):
            continue
        try:
            w = float(0 if raw_w is None or raw_w == "" else raw_w)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(w) or w < 0:
            continue
        if w == 0.0:
            w = 0.0
        key = (
            (src, dst)
            if (str(src), type(src).__name__) <= (str(dst), type(dst).__name__)
            else (dst, src)
        )
        if key not in edge_weights or w < edge_weights[key]:
            edge_weights[key] = w

    adj: dict[object, list[tuple[object, float]]] = {nid: [] for nid in node_ids}
    for (src, dst), w in edge_weights.items():
        adj[src].append((dst, w))
        adj[dst].append((src, w))

    visited: set[object] = set()

    def build(root: object) -> str:
        visited.add(root)
        results: dict[object, str] = {}
        stack: list[tuple[object, list[tuple[object, float]] | None]] = [(root, None)]
        while stack:
            node, children = stack.pop()
            if children is None:
                discovered: list[tuple[object, float]] = []
                for nb, w in sorted(adj[node], key=lambda item: (str(item[0]), item[1])):
                    if nb not in visited:
                        visited.add(nb)
                        discovered.append((nb, w))
                stack.append((node, discovered))
                for nb, _w in reversed(discovered):
                    stack.append((nb, None))
            else:
                members = members_by_id[node]
                parts = [f"{results[nb]}:{w:g}" for nb, w in children]
                if len(members) > 1:
                    parts.extend(f"{m}:0" for m in members[1:])
                primary = members[0]
                results[node] = primary if not parts else f"({','.join(parts)}){primary}"
        return results[root]

    trees: list[str] = []
    for nid in node_ids:
        if nid not in visited:
            trees.append(build(nid))
    if len(trees) == 1:
        return trees[0] + ";"
    return "(" + ",".join(f"{t}:0" for t in trees) + ");"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("payload", help="gmlst visual mst --format json 输出文件")
    ap.add_argument("out", nargs="?", help="输出 treefile（缺省 stdout）")
    args = ap.parse_args()

    with open(args.payload, encoding="utf-8") as fh:
        payload = json.loads(fh.read())
    newick = to_newick(payload)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{out_path.name}.", dir=str(out_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(newick + "\n")
            os.replace(tmp_name, out_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
    else:
        print(newick)
    return 0


if __name__ == "__main__":
    sys.exit(main())
