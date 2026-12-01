# SPDX-License-Identifier: AGPL-3.0-or-later
"""matrix——总线矩阵查询核（从 scripts/gen_bus_matrix.py 迁移并纯函数化）。

四档符号（12 号正典）：✓ 列直接存在 / ○ 仅代理列或异值域 / ⊕ 设计有落地未建列 / 空 无。
三档择优（2026-11-26 修 bug 判例）：精确 base > 后缀匹配 > 最短子串。
"""

import json
import os
import re
from typing import Dict, List, Optional, Tuple

DIM_WORDS = ("station", "factory", "base", "process", "material", "supplier",
             "equipment", "line", "workshop", "customer", "product", "batch",
             "work_order")
TIME_ANCHOR_RE = re.compile(r"^ptime$|_(date|time)$", re.I)
ENG_COLS = {"created_by", "updated_by", "created_time", "updated_time", "etl_time",
            "ptime", "batch_log_id", "id"}
MEASURE_COL_RE = re.compile(r"_(qty|quantity|ct|count|cnt|amount|value|num)$", re.I)


def norm_dim_base(col: str) -> str:
    """归一化维度列基名；stationType1..10 十槽折叠为单一逻辑工位维 station。"""
    base = re.sub(r"_?(id|code|name|key)$", "", col.lower())
    if re.match(r"^stationtype\d+$", base):
        return "station"
    return base


def load_atlas(path: str) -> Optional[Dict]:
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def pick_column(bases: Dict[str, Tuple[str, str]], dc: str) -> Optional[Tuple[str, str]]:
    """三档择优：精确 > 后缀 > 最短子串。返回 (type, column)。"""
    if dc in bases:
        return bases[dc]
    suff = [(b, v) for b, v in bases.items() if b.endswith(dc)]
    if suff:
        return min(suff, key=lambda kv: len(kv[0]))[1]
    subs = [(b, v) for b, v in bases.items() if dc in b]
    if subs:
        return min(subs, key=lambda kv: len(kv[0]))[1]
    return None


def dt_rows(atlas: Dict) -> List[str]:
    """DT 结果层物理表（排除 VIEW 别名与 shadow/bak/temp/partition 变体）。"""
    return sorted(n for n, i in atlas["tables"].items()
                  if not (i or {}).get("is_view")
                  and re.match(r"^(mdop_)?dt_", n) and "DT 结果" in ((i or {}).get("layer") or "")
                  and not re.search(r"shadow|_bak$|_temp$|_new$|_v2$|_xm4$|_uk$|_dup$|_partition$", n))


def build_grid(atlas: Dict) -> Tuple[List[str], List[str], Dict[str, Dict]]:
    """返回 (行表, 列概念, grid[表][概念] = (type, column) | None)。"""
    tables = atlas["tables"]
    rows = dt_rows(atlas)
    dim_cols, has_time = [], {}
    for n in rows:
        cols = tables[n].get("columns") or {}
        has_time[n] = any(TIME_ANCHOR_RE.search(c) for c in cols)
        for c in cols:
            if c.lower() in ENG_COLS or MEASURE_COL_RE.search(c):
                continue
            base = norm_dim_base(c)
            if base in ENG_COLS:
                continue
            for w in DIM_WORDS:
                if w in base and len(base) <= 24:
                    dim_cols.append(w)
                    break
    dim_cols = sorted(set(dim_cols))
    dim_cols.insert(0, "时间锚")
    grid = {}
    for n in rows:
        cols = tables[n].get("columns") or {}
        bases = {}
        for c, meta in cols.items():
            if c.lower() in ENG_COLS or MEASURE_COL_RE.search(c):
                continue
            base = norm_dim_base(c)
            bases.setdefault(base, (meta.get("type", "?"), c))
        grid[n] = {}
        for dc in dim_cols:
            if dc == "时间锚":
                grid[n][dc] = ("(存在性)", "时间列") if has_time.get(n) else None
            else:
                grid[n][dc] = pick_column(bases, dc)
    return rows, dim_cols, grid


def table_view(atlas: Dict, table: str) -> Optional[Dict]:
    """单表矩阵视图：全部格值 + evidence 列名/类型（若 table 为 VIEW，委托其 view_of 物理基表）。"""
    rows, dim_cols, grid = build_grid(atlas)
    info = (atlas.get("tables") or {}).get(table) or {}
    lookup = (info.get("view_of") or table) if info.get("is_view") else table
    if lookup not in grid:
        return None
    cells = []
    for dc in dim_cols:
        v = grid[lookup][dc]
        cells.append({"dim": dc, "cell": "✓" if v else "空",
                      "column": v[1] if v else "", "type": v[0] if v else ""})
    return {"table": table, "view_of": lookup if lookup != table else "",
            "cells": cells, "hits": sum(1 for c in cells if c["cell"] == "✓")}


def dimension_view(atlas: Dict, dim: str) -> Dict:
    """单维度概念视图：全部实现表 + 类型一致性。"""
    rows, dim_cols, grid = build_grid(atlas)
    impls, type_map = [], {}
    for r in rows:
        v = grid[r].get(dim)
        if v:
            impls.append({"table": r, "column": v[1], "type": v[0]})
            type_map.setdefault(v[0], []).append(r)
    consistent = len(type_map) <= 1
    return {"dim": dim, "implementations": impls,
            "type_groups": {t: ts for t, ts in type_map.items()},
            "consistent": consistent}


def overview(atlas: Dict) -> Dict:
    rows, dim_cols, grid = build_grid(atlas)
    hits = sum(1 for r in rows for dc in dim_cols if grid[r][dc])
    inconsistent = []
    for dc in dim_cols:
        if dc == "时间锚":
            continue
        v = dimension_view(atlas, dc)
        if not v["consistent"]:
            inconsistent.append({"dim": dc, "type_groups": v["type_groups"]})
    return {"rows": len(rows), "cols": len(dim_cols), "cells_hit": hits,
            "inconsistent_dims": inconsistent}
