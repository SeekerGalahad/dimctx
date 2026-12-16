# SPDX-License-Identifier: AGPL-3.0-or-later
"""matrix——总线矩阵查询核（从 scripts/gen_bus_matrix.py 迁移并纯函数化）。

四档符号（12 号正典）：✓ 列直接存在 / ○ 仅代理列或异值域 / ⊕ 设计有落地未建列 / 空 无。
三档择优（2026-11-26 修 bug 判例）：精确 base > 后缀匹配 > 最短子串。

0.6.0 泛化：
- legacy_json（或含 DT 结果层的图谱）严格保持原有行与词表口径（零回归）；
- dbt / sql_dir 等通用项目无 DT 结果层时，自动识别事实表行并结合 dim_* 表名扩展共享维度词。
"""

import json
import os
import re
from typing import Dict, List, Optional, Tuple

DIM_WORDS = ("station", "factory", "base", "process", "material", "supplier",
             "equipment", "line", "workshop", "customer", "product", "batch",
             "work_order")
GENERIC_DIM_WORDS = (
    "customer", "product", "order", "user", "account", "store", "region",
    "channel", "payment", "campaign", "item", "category", "supplier",
    "warehouse", "employee", "org", "tenant", "currency", "date",
)
TIME_ANCHOR_RE = re.compile(r"^ptime$|_(date|time|at)$", re.I)
ENG_COLS = {"created_by", "updated_by", "created_time", "updated_time", "etl_time",
            "ptime", "batch_log_id", "id", "created_at", "updated_at", "_loaded_at"}
MEASURE_COL_RE = re.compile(r"_(qty|quantity|ct|count|cnt|amount|value|num|price|cost|total|revenue)$", re.I)
_VARIANT_EXCLUDE_RE = re.compile(r"shadow|_bak$|_temp$|_new$|_v2$|_xm4$|_uk$|_dup$|_partition$", re.I)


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


def _is_legacy_dt_mode(atlas: Dict) -> bool:
    tables = atlas.get("tables") or {}
    return any(
        not (i or {}).get("is_view")
        and re.match(r"^(mdop_)?dt_", n)
        and "DT 结果" in ((i or {}).get("layer") or "")
        for n, i in tables.items()
    )


def dt_rows(atlas: Dict) -> List[str]:
    """矩阵行表：legacy 图谱取 DT 结果层物理表；通用 dbt/SQL 项目取建模层非维度物理表。"""
    tables = atlas.get("tables") or {}
    if _is_legacy_dt_mode(atlas):
        return sorted(
            n for n, i in tables.items()
            if not (i or {}).get("is_view")
            and re.match(r"^(mdop_)?dt_", n)
            and "DT 结果" in ((i or {}).get("layer") or "")
            and not _VARIANT_EXCLUDE_RE.search(n)
        )

    # 通用模式（dbt / sql_dir）：取非视图、有列定义、且属于事实/汇总/建模层的表
    rows: List[str] = []
    for n, i in tables.items():
        info = i or {}
        if info.get("is_view") or not (info.get("columns") or {}):
            continue
        if _VARIANT_EXCLUDE_RE.search(n):
            continue
        lay = info.get("layer") or ""
        low = n.lower()
        if "ODS" in lay or "DIM" in lay or "临时" in lay or "ETL" in lay:
            continue
        if re.match(r"^(dim_|d_|stg_|ods_|src_|raw_|tmp_|temp_)", low):
            continue
        rows.append(n)
    return sorted(rows)


def _active_dim_words(atlas: Dict) -> Tuple[str, ...]:
    """legacy 模式严守 DIM_WORDS；通用模式合并通用维度词 + 图谱 dim_* 实体名。"""
    if _is_legacy_dt_mode(atlas):
        return DIM_WORDS
    words = set(DIM_WORDS) | set(GENERIC_DIM_WORDS)
    for n, i in (atlas.get("tables") or {}).items():
        low = n.lower()
        lay = (i or {}).get("layer") or ""
        if re.match(r"^(dim_|d_)", low):
            stem = re.sub(r"^(dim_|d_)", "", low)
            if 2 <= len(stem) <= 20:
                words.add(stem)
                if stem.endswith("s") and len(stem) > 3:
                    words.add(stem[:-1])
        elif "DIM" in lay and 2 <= len(low) <= 20:
            words.add(low)
    return tuple(sorted(words))


def build_grid(atlas: Dict) -> Tuple[List[str], List[str], Dict[str, Dict]]:
    """返回 (行表, 列概念, grid[表][概念] = (type, column) | None)。"""
    tables = atlas["tables"]
    rows = dt_rows(atlas)
    words = _active_dim_words(atlas)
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
            for w in words:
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
