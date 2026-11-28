# SPDX-License-Identifier: AGPL-3.0-or-later
"""tools——五个 MCP tool 的实现（纯逻辑，便于单测；server.py 仅做协议封装）。"""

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
    """DIMCTX_CANON_DIR：一个或多个目录（os.pathsep 分隔），见 canon.split_dirs。"""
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
             "ENABLE", "DYNAMIC", "REPLICATION", "STORAGE", "MEDIUM", "HASH", "RANGE",
             "CONSTRAINT", "FOREIGN", "CHECK", "EXCLUDE", "LIKE"}


def _split_top(body: str) -> List[str]:
    """按不在括号/引号内的逗号切分列定义（decimal(18,6)、COMMENT 'a,b' 不会被切开）。"""
    out, buf, depth, quote = [], [], 0, ""
    for ch in body:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(depth - 1, 0)
            buf.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        out.append("".join(buf))
    return out


def _parse_ddl(ddl: str) -> Dict[str, Dict]:
    """解析 CREATE TABLE 的列：抠出括号体 → 按顶层逗号切分 → 每项认「标识符 + 类型」，约束项跳过。

    判例：初版把 DUPLICATE KEY(...) 里的 batch_no 当列、并把 DISTRIBUTED 当类型，
    导致列集污染 → 画像失真。修法=只取括号体，名字在保留字表里的项不要。
    判例（2026-11-28）：按「行」取列定义时，单行 DDL 整段只有一行，5 列只解析出第一列
    （现有测试的 DDL 正是单行，用例因此空过）；且括号体用贪婪量词会把 KEY 子句吞进来。
    修法=非贪婪取括号体 + 按顶层逗号切分，单行与多行 DDL 同样对待。
    """
    cols = {}
    body = ddl
    m = re.search(r"\bCREATE\s+TABLE[^(]*\((.*?)\)\s*"
                  r"(?:ENGINE|DUPLICATE|UNIQUE|AGGREGATE|PRIMARY\s+KEY|DISTRIBUTED|PROPERTIES|PARTITION\b|COMMENT|CLUSTER|$)",
                  ddl, re.S | re.I)
    if m:
        body = m.group(1)
    for item in _split_top(body):
        mm = re.match(r"^\s*`?([A-Za-z_][\w]*)`?\s+([A-Za-z]+(?:\s+varying)?(?:\s*\([\d,\s]+\))?)", item)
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
    meta: Dict = {}
    name = table

    if atlas and table and table in atlas["tables"]:
        columns = atlas["tables"][table].get("columns") or {}
        meta = {"model": atlas["tables"][table].get("model"),
                "keys": atlas["tables"][table].get("keys"),
                "partition": atlas["tables"][table].get("partition"),
                "layer": atlas["tables"][table].get("layer") or ""}
    elif ddl:
        columns = _parse_ddl(ddl)
        meta = _ddl_meta(ddl)
        name = table or "(inline ddl)"
    if not columns:
        return {"role": "unknown", "grain": [], "scd_hint": "",
                "bus_matrix_cell": "", "canon_refs": [], "confidence": 0.0,
                "signals": ["未找到表（既非图谱表也无 DDL）"]}

    p = profiler.profile_table(name, columns)
    role = detector.classify_role(p)
    grain = detector.guess_grain(p, role["role"])
    scd = detector.detect_scd(p, columns, role["role"])
    upsert = (detector.upsert_risk(p, meta.get("model"), meta.get("keys"), meta.get("partition"),
                                   name, meta.get("layer"))
              if role["role"] == "fact" else None)

    cell = ""
    if atlas and name in (atlas.get("tables") or {}):
        tv = matrix.table_view(atlas, name)
        if tv:
            cell = f"{tv['hits']}/{len(tv['cells'])} 维度命中"

    idx = get_index()
    refs: List[str] = []
    if idx.N:
        if scd.get("scd") == "SCD2":
            q = "slowly changing dimension Type 2 row effective date expiration date"
        elif upsert and upsert["verdict"] == "type_debt_risk":
            q = "accumulating snapshot transaction fact table grain revisited updated"
        else:
            q = f"dimensional modeling grain {role['role']}"
        refs = [h["url"] or h["title"] for h in idx.search(q, 3)]

    conf = min(1.0, abs(role["fact_score"] - role["dim_score"]) / 4.0)
    out = {"role": role["role"], "grain": grain,
           "grain_note": "grain 是由前导键列推断的列级粒度键候选。原典要求粒度以业务术语声明"
                         "（「一行代表…」）——列出键列或维度清单不等于声明了粒度。",
           "scd_hint": scd.get("scd", ""), "scd_why": scd.get("why", ""),
           "bus_matrix_cell": cell,
           "canon_refs": refs, "confidence": round(conf, 2)}
    signals = list(role.get("signals", []))
    mis = detector.naming_alignment(name, role["role"]) if name and not name.startswith("(") else None
    if mis:
        out["naming_misalignment"] = mis
        signals.append("⚠ 前缀与角色矛盾：" + mis)
    if upsert:
        out["upsert_check"] = upsert
        if upsert["verdict"] == "type_debt_risk":
            signals.append(f"⚠ 类型债风险：可更新键模型 {upsert['key_model']}，键外无起止里程碑对")
    out["signals"] = signals
    return out


_DDL_MODEL = re.compile(r"\b(UNIQUE|DUPLICATE|AGGREGATE)\s+KEY\s*\(([^)]*)\)", re.I)
_DDL_PK = re.compile(r"\bPRIMARY\s+KEY\s*\(([^)]*)\)", re.I)
_DDL_PARTITION = re.compile(r"\bPARTITION\s+BY\s+\w+\s*\(\s*`?(\w+)`?\s*\)", re.I)


def _ddl_meta(ddl: str) -> Dict:
    """从 CREATE TABLE 取键模型 / 键列 / 分区列（Doris 口径）。

    Doris 的 KEY(..) 紧跟括号、中间没有索引名；PRIMARY KEY 只在 ENGINE=OLAP 时才算 Doris 主键模型
    （普通 MySQL 的 PRIMARY KEY 约束不是这里说的「同键重写」语义）。取不到 → {}（检查不输出）。
    """
    m = _DDL_MODEL.search(ddl)
    if m:
        model, keys = m.group(1).upper(), m.group(2)
    else:
        pk = _DDL_PK.search(ddl)
        if not (pk and re.search(r"ENGINE\s*=\s*OLAP", ddl, re.I)):
            return {}
        model, keys = "PRIMARY", pk.group(1)
    part = _DDL_PARTITION.search(ddl)
    return {"model": model,
            "keys": [k.strip().strip("`") for k in keys.split(",") if k.strip()],
            "partition": f"({part.group(1)})" if part else ""}


# ---------- Tool 2：search_canon ----------

def search_canon(query: str, limit: int = 5) -> Dict:
    idx = get_index()
    if not idx.N:
        return {"hits": [], "note": "语料未配置：设置 DIMCTX_CANON_DIR 指向自备 markdown 目录"
                                     "（多个目录用 os.pathsep 分隔；本项目不分发原典内容）"}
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


# ---------- Tool 5：check_conformed_facts（2026-11-28 原典校准新增） ----------

def check_conformed_facts(facts: List[Dict], table: str = "") -> Dict:
    """一致性事实检查（Conformed Facts）——维度一致性之外的第二条轴。

    原典（Kimball Dimensional Modeling Techniques, Conformed Facts）：
    "If the same measurement appears in separate fact tables, care must be taken
    to make sure the technical definitions of the facts are identical… If… consistent,
    the conformed facts should be identically named; but if they are incompatible,
    they should be differently named."

    Args:
        facts: 同名度量的各处定义列表，每项 {"name","table","definition","unit","filter","time_basis"}。
               definition=计算口径文字描述；filter=过滤条件；time_basis=时间口径。
        table: 可选，只看该表。
    Returns:
        grouped: 按度量名分组；对每组判定 identical / incompatible（定义/单位/过滤/时间口径任一不同即不兼容）。
        actions: 不兼容组的处置建议（原典：differently named）。
    """
    grouped: Dict[str, List[Dict]] = {}
    for f in facts:
        if table and f.get("table") != table:
            continue
        grouped.setdefault(f.get("name", "?"), []).append(f)
    out_groups, actions = [], []
    for name, defs in sorted(grouped.items()):
        keys = ("definition", "unit", "filter", "time_basis")
        sigs = {tuple((str(d.get(k, "")).strip().lower() for k in keys)) for d in defs}
        identical = len(sigs) <= 1
        out_groups.append({"fact": name, "occurrences": len(defs),
                           "tables": sorted({d.get("table", "") for d in defs}),
                           "identical": identical,
                           "definitions": [{k: d.get(k, "") for k in keys} for d in defs]})
        if not identical:
            actions.append({
                "fact": name,
                "issue": "同名度量在多表定义不一致",
                "action": "按原典应 differently named（改名以警示 BI 与业务用户），"
                          "或统一 technical definition 使其 identical",
                "suggestion": f"{name}_by_" + "_".join(sorted({d.get('table', '') for d in defs}))[:40],
            })
    return {"groups": out_groups, "incompatible": sum(1 for g in out_groups if not g["identical"]),
            "actions": actions,
            "note": ("一致性维度（conformed dimensions）之外的第二条轴："
                     "同一度量在多张事实表出现时，技术定义必须完全一致；不兼容则必须改名。")}
