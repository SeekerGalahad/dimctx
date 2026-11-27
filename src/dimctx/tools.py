# SPDX-License-Identifier: AGPL-3.0-or-later
"""tools——四个 MCP tool 的实现（纯逻辑，便于单测；server.py 仅做协议封装）。"""

import os
import re
from typing import Dict, List, Optional

from .core import canon as canon_mod
from .core import complexity, detector, matrix, profiler

_INDEX = None


def _atlas_path() -> Optional[str]:
    p = os.environ.get("DIMCTX_ATLAS", "")
    if p and os.path.exists(p):
        return p
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for cand in (os.path.join(here, "data", "atlas.json"),
                 os.path.join(os.path.dirname(here), "data", "atlas.json")):
        if os.path.exists(cand):
            return cand
    return None


def _canon_dir() -> str:
    return os.environ.get("DIMCTX_CANON_DIR", "")


def _analysis_dir() -> Optional[str]:
    p = os.environ.get("DIMCTX_ANALYSIS_DIR", "")
    return p if p else None


def get_index():
    global _INDEX
    if _INDEX is None:
        _INDEX = canon_mod.build_index(_canon_dir(), _analysis_dir())
    return _INDEX


# ---------- Tool 1：analyze_table ----------

_DDL_COL = re.compile(r"^\s*`?([A-Za-z_][\w]*)`?\s+([A-Za-z]+(?:\([\d,\s]+\))?)", re.M)


_DDL_SKIP = {"CREATE", "TABLE", "PRIMARY", "KEY", "UNIQUE", "INDEX", "DUPLICATE",
             "AGGREGATE", "DISTRIBUTED", "PROPERTIES", "PARTITION", "BUCKETS",
             "ENGINE", "COMMENT", "DEFAULT", "NULL", "NOT", "ASYNC", "WRITE",
             "ENABLE", "DYNAMIC", "REPLICATION", "STORAGE", "MEDIUM", "HASH", "RANGE"}


def _parse_ddl(ddl: str) -> Dict[str, Dict]:
    """解析 CREATE TABLE：优先「行首反引号/标识符 + 类型」，跳过键/属性行。

    判例：初版把 DUPLICATE KEY(...) 里的 batch_no 当列、并把 DISTRIBUTED 当类型，
    导致列集污染 → 画像失真。修法=只认括号内「行首」列定义且名字不在保留字表。
    """
    cols = {}
    body = ddl
    m = re.search(r"\bCREATE\s+TABLE[^(]*\((.*)\)\s*(?:ENGINE|DUPLICATE|UNIQUE|AGGREGATE|DISTRIBUTED|PROPERTIES|$)",
                  ddl, re.S | re.I)
    if m:
        body = m.group(1)
    for line in body.splitlines():
        s = line.strip().rstrip(",")
        mm = re.match(r"^`?([A-Za-z_][\w]*)`?\s+([A-Za-z]+(?:\s*varying)?(?:\s*\([\d,\s]+\))?)", s)
        if not mm:
            continue
        name, typ = mm.group(1), mm.group(2)
        if name.upper() in _DDL_SKIP or name.upper().startswith(("PRIMARY", "UNIQUE", "INDEX", "KEY")):
            continue
        cols[name] = {"type": typ, "comment": ""}
    return cols


def analyze_table(table: str = "", ddl: str = "") -> Dict:
    """判定角色/粒度/SCD/矩阵格+原典指引。table=图谱表名优先，否则用 ddl 文本。"""
    atlas_p = _atlas_path()
    atlas = matrix.load_atlas(atlas_p) if atlas_p else None
    columns: Dict[str, Dict] = {}
    name = table

    if atlas and table and table in atlas["tables"]:
        columns = atlas["tables"][table].get("columns") or {}
    elif ddl:
        columns = _parse_ddl(ddl)
        name = table or "(inline ddl)"
    if not columns:
        return {"role": "unknown", "grain": [], "scd_hint": "", "bus_matrix_cell": "",
                "canon_refs": [], "confidence": 0.0,
                "signals": ["未找到表（既非图谱表也无 DDL）"]}

    p = profiler.profile_table(name, columns)
    role = detector.classify_role(p)
    grain = detector.guess_grain(p, role["role"])
    scd = detector.detect_scd(p, columns)

    cell = ""
    if atlas and name in (atlas.get("tables") or {}):
        tv = matrix.table_view(atlas, name)
        if tv:
            cell = f"{tv['hits']}/{len(tv['cells'])} 维度命中"

    idx = get_index()
    refs: List[str] = []
    if idx.N:
        q = f"{'SCD slowly changing dimension' if scd.get('scd') == 'type2' else 'dimensional modeling grain'} {role['role']}"
        refs = [h["url"] or h["title"] for h in idx.search(q, 3)]

    conf = min(1.0, abs(role["fact_score"] - role["dim_score"]) / 4.0)
    return {"role": role["role"], "grain": grain,
            "scd_hint": scd.get("scd", ""), "bus_matrix_cell": cell,
            "canon_refs": refs, "confidence": round(conf, 2),
            "signals": role.get("signals", [])}


# ---------- Tool 2：search_canon ----------

def search_canon(query: str, limit: int = 5) -> Dict:
    idx = get_index()
    if not idx.N:
        return {"hits": [], "note": "语料未配置：设置 DIMCTX_CANON_DIR 指向自备 markdown 目录（本项目不分发原典内容）"}
    return {"hits": idx.search(query, max(1, min(limit, 20))), "note": ""}


# ---------- Tool 3：bus_matrix ----------

def bus_matrix(table: str = "", dim: str = "") -> Dict:
    atlas_p = _atlas_path()
    atlas = matrix.load_atlas(atlas_p) if atlas_p else None
    if not atlas:
        return {"table": table, "cells": [], "hits": 0, "note": "图谱未配置（设置 DIMCTX_ATLAS）"}
    if dim:
        v = matrix.dimension_view(atlas, dim)
        return {"table": "", "cells": [], "hits": len(v["implementations"]),
                "note": f"维度 {dim}：{len(v['implementations'])} 个实现，"
                        f"{'类型一致' if v['consistent'] else '类型不一致 ' + str(v['type_groups'])}"}
    if table:
        tv = matrix.table_view(atlas, table)
        if not tv:
            return {"table": table, "cells": [], "hits": 0, "note": f"{table} 不在 DT 结果层"}
        return {"table": table, "cells": [c for c in tv["cells"] if c["cell"] == "✓"],
                "hits": tv["hits"], "note": ""}
    ov = matrix.overview(atlas)
    return {"table": "", "cells": [], "hits": ov["cells_hit"],
            "note": f"{ov['rows']} 行 × {ov['cols']} 列，{ov['cells_hit']} 格命中；"
                    f"类型不一致维度 {len(ov['inconsistent_dims'])} 个"}


# ---------- Tool 4：measure_sql ----------

def measure_sql(sql: str) -> Dict:
    m = complexity.analyze_statement(sql)
    high = m["agg_nest"] > 0 or m["subq_depth"] >= 2 or m["case_when"] >= 3
    med = m["case_when"] >= 1 or m["subq_depth"] >= 1 or m["join_depth"] >= 3
    verdict = "HIGH" if high else ("MED" if med else "PASS")
    guidance = {
        "PASS": "下游仅 SELECT/WHERE，符合 Kimball「口径内置」判据。",
        "MED": "存在轻度口径外置（CASE WHEN/子查询/JOIN≥3）——建议把口径收进模型层。",
        "HIGH": "口径严重外置（聚合套聚合/多层子查询/CASE WHEN≥3）——底层模型不合格，应先修模型。",
    }[verdict]
    return {**m, "verdict": verdict, "guidance": guidance}
