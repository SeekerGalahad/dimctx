# SPDX-License-Identifier: AGPL-3.0-or-later
"""tools——五个 MCP tool 的实现（纯逻辑，便于单测；server.py 仅做协议封装）。"""

import os
import re
from typing import Any, Dict, List, Optional

from .core import canon as canon_mod
from .core import complexity, config as config_mod, detector, matrix, profiler, zone as zone_mod

_INDEX = None
_REV_CACHE: Dict[str, Any] = {"path": None, "mtime": None, "rev": {}}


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


_ATLAS_CACHE: Dict[str, Any] = {"path": None, "mtime": None, "atlas": None}


def _atlas() -> Optional[Dict]:
    """加载并缓存工程表图谱；文件 mtime 变了才重读。

    图谱是几 MB 的 JSON，416 张表的聚合（project_summary / list_tables）若每张表都重读，
    单次调用就是秒级到分钟级。缓存键取 (路径, mtime)，用户改了图谱文件仍会重新加载。
    """
    p = _atlas_path()
    if not p:
        return None
    try:
        mtime = os.path.getmtime(p)
    except OSError:
        return None
    if _ATLAS_CACHE.get("path") == p and _ATLAS_CACHE.get("mtime") == mtime:
        return _ATLAS_CACHE.get("atlas")
    atlas = matrix.load_atlas(p)
    _ATLAS_CACHE.update({"path": p, "mtime": mtime, "atlas": atlas})
    _REV_CACHE.update({"path": p, "mtime": mtime, "rev": zone_mod.detect_reverse_edges(atlas)})
    return atlas


def _reverse_edges() -> Dict[str, List[Dict]]:
    _atlas()
    return _REV_CACHE.get("rev") or {}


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


def _strip_leading_comments(sql: str) -> str:
    s = sql.lstrip()
    while True:
        if s.startswith("--"):
            nl = s.find("\n")
            s = s[nl + 1:].lstrip() if nl != -1 else ""
        elif s.startswith("/*"):
            end = s.find("*/")
            s = s[end + 2:].lstrip() if end != -1 else ""
        else:
            break
    return s


def _extract_table_ddl(ddl: str, table: str = "") -> str:
    """从可能含多条 CREATE TABLE/VIEW 的脚本中精确切出目标表对应的单条语句。"""
    cleaned = _strip_leading_comments(ddl)
    if not table:
        return cleaned
    stmt_re = re.compile(
        r"CREATE\s+(?:(?:OR\s+REPLACE\s+)?VIEW|TABLE)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[`\"\w]+\s*\.\s*)?[`\"]?([A-Za-z_][\w]*)[`\"]?",
        re.I,
    )
    matches = list(stmt_re.finditer(cleaned))
    if len(matches) <= 1:
        return cleaned
    target_l = table.lower()
    for idx, m in enumerate(matches):
        if m.group(1).lower() == target_l:
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
            return cleaned[m.start():end].strip()
    return cleaned


def _parse_view_cols(ddl: str) -> Dict[str, Dict]:
    """解析 CREATE [OR REPLACE] VIEW 的显式列清单或 SELECT 投影列，避免内联视图返回 unknown。"""
    ddl = _strip_leading_comments(ddl)
    cols: Dict[str, Dict] = {}
    hdr = re.match(
        r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+(?:[`\"\w]+\.)?[`\"]?([A-Za-z_][\w]*)[`\"]?\s*\((.*?)\)\s+AS\b",
        ddl,
        re.S | re.I,
    )
    if hdr:
        for item in _split_top(hdr.group(2)):
            cname = item.strip().strip("`\"").split()[0] if item.strip() else ""
            if cname and cname.upper() not in _DDL_SKIP:
                cols[cname] = {"type": "unknown", "comment": ""}
        if cols:
            return cols

    sel = re.search(r"\bAS\s+SELECT\s+(.*?)\bFROM\b", ddl, re.S | re.I)
    if sel:
        for expr in _split_top(sel.group(1)):
            e = expr.strip()
            if not e or e == "*" or e.endswith(".*"):
                continue
            as_m = re.search(r"\bAS\s+[`\"]?([A-Za-z_][\w]*)[`\"]?\s*$", e, re.I)
            if as_m:
                cname = as_m.group(1)
            else:
                tail = re.split(r"\s+", e)[-1].strip("`\"")
                cname = tail.split(".")[-1]
            if re.match(r"^[A-Za-z_][\w]*$", cname) and cname.upper() not in _DDL_SKIP:
                cols[cname] = {"type": "unknown", "comment": ""}
    return cols


def _parse_ddl(ddl: str) -> Dict[str, Dict]:
    """解析 CREATE TABLE / CREATE VIEW 的列：抠出括号体 → 按顶层逗号切分 → 每项认「标识符 + 类型」，约束项跳过。

    判例：初版把 DUPLICATE KEY(...) 里的 batch_no 当列、并把 DISTRIBUTED 当类型，
    导致列集污染 → 画像失真。修法=只取括号体，名字在保留字表里的项不要。
    判例（2026-11-28）：按「行」取列定义时，单行 DDL 整段只有一行，5 列只解析出第一列
    （现有测试的 DDL 正是单行，用例因此空过）；且括号体用贪婪量词会把 KEY 子句吞进来。
    修法=非贪婪取括号体 + 按顶层逗号切分，单行与多行 DDL 同样对待。
    判例（2026-12-01）：CREATE VIEW 不含 CREATE TABLE 括号体，补走 _parse_view_cols。
    """
    ddl_clean = _strip_leading_comments(ddl)
    if re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\b", ddl_clean, re.I):
        return _parse_view_cols(ddl_clean)
    cols = {}
    body = ddl_clean
    m = re.search(r"\bCREATE\s+TABLE[^(]*\((.*?)\)\s*"
                  r"(?:ENGINE|DUPLICATE|UNIQUE|AGGREGATE|PRIMARY\s+KEY|DISTRIBUTED|PROPERTIES|PARTITION\b|COMMENT|CLUSTER|;|$)",
                  ddl_clean, re.S | re.I)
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
    atlas = _atlas()
    columns: Dict[str, Dict] = {}
    meta: Dict = {}
    name = table

    if atlas and table and table in atlas["tables"]:
        entry = atlas["tables"][table]
        columns = entry.get("columns") or {}
        is_view = bool(entry.get("is_view"))
        view_of = entry.get("view_of") or ""
        phys = atlas["tables"].get(view_of) if (is_view and view_of) else None
        src_meta = phys if phys else entry
        meta = {"model": src_meta.get("model"),
                "keys": src_meta.get("keys"),
                "partition": src_meta.get("partition"),
                "layer": entry.get("layer") or "",
                "db": entry.get("db") or "",
                "is_view": is_view,
                "view_of": view_of}
    elif ddl:
        stmt = _extract_table_ddl(ddl, table)
        columns = _parse_ddl(stmt)
        meta = _ddl_meta(stmt)
        name = table or "(inline ddl)"
        if re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\b", stmt, re.I):
            meta["is_view"] = True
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
    rev_map = _reverse_edges() if (atlas and name in (atlas.get("tables") or {})) else {}
    rule_levels = config_mod.load_rule_levels(_atlas_path())
    zc = zone_mod.zone_check_table(
        name,
        layer=meta.get("layer") or "",
        db=meta.get("db") or "",
        model=meta.get("model") or "",
        partition=meta.get("partition") or "",
        columns=columns,
        is_view=bool(meta.get("is_view")),
        view_of=meta.get("view_of") or "",
        role=role["role"],
        reverse_edges=rev_map.get(name, []),
        rule_levels=rule_levels,
    )
    out["zone_check"] = zc
    if meta.get("is_view"):
        out["is_view"] = True
        out["view_of"] = meta.get("view_of") or ""
        signals.append(f"ℹ 对外查询视图 → {meta.get('view_of') or '物理基表'}")
    for d in zc.get("details") or []:
        if d.get("level") == "violation":
            signals.append(f"⚠ 分区违规：{d['evidence']}")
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
    atlas = _atlas()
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
        sigs = {tuple((str(d.get(k) or "").strip().lower() for k in keys)) for d in defs}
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


# ---------- Tool 6：list_tables（0.4.0；IDE 概览/矩阵行/向导用） ----------

_LAYER_ORDER = ("ODS 贴源", "DWD 明细", "DWS 汇总", "DT 结果表", "DIM 维表", "ETL 框架元数据",
                "Flink 接入/Sink", "临时/中间表", "MES 源表", "未分层")


def list_tables(layer: str = "", role: str = "") -> Dict:
    """逐表摘要（轻量）：角色、置信度、行更新判定、命名矛盾与声明缺口。

    Args:
        layer: 只取该层（子串匹配，如 "DT 结果"）。空=全部。
        role: 只取该角色（fact / dimension）。空=全部。
    Returns:
        tables: 每表 {table, layer, role, confidence, verdict, signals_count, naming_misalignment, declared}
        counts: 按角色与按层计数；truncated 标记结果是否被截断。
    """
    atlas = _atlas()
    if not atlas:
        return {"tables": [], "counts": {}, "note": "图谱未配置（设置 DIMCTX_ATLAS）", "truncated": False}
    decl = _declaration_meta()
    out: List[Dict] = []
    for name in sorted(atlas["tables"].keys()):
        meta = atlas["tables"][name] or {}
        lay = meta.get("layer") or "未分层"
        if layer and layer not in lay:
            continue
        if not (meta.get("columns") or {}):
            continue
        r = analyze_table(table=name)
        if role and r.get("role") != role:
            continue
        zc = r.get("zone_check") or {}
        out.append({
            "table": name,
            "layer": lay,
            "role": r.get("role", "unknown"),
            "confidence": r.get("confidence", 0.0),
            "verdict": (r.get("upsert_check") or {}).get("verdict", ""),
            "zone_verdict": zc.get("verdict", ""),
            "zone_tier": zc.get("tier", ""),
            "is_view": bool(meta.get("is_view")),
            "view_of": meta.get("view_of") or "",
            "signals_count": len(r.get("signals") or []),
            "naming_misalignment": bool(r.get("naming_misalignment")),
            "declared": _is_declared(decl.get(name)),
        })
    by_role: Dict[str, int] = {}
    by_layer: Dict[str, int] = {}
    for t in out:
        by_role[t["role"]] = by_role.get(t["role"], 0) + 1
        by_layer[t["layer"]] = by_layer.get(t["layer"], 0) + 1
    truncated = len(out) > 500
    return {"tables": out[:500], "counts": {"by_role": by_role, "by_layer": by_layer, "total": len(out)},
            "note": "" if not truncated else f"共 {len(out)} 张，仅返回前 500（用 layer/role 收窄）",
            "truncated": truncated}


# ---------- Tool 7：project_summary（0.4.0；IDE 概览磁贴用） ----------

def project_summary(scope: str = "modeling") -> Dict:
    """项目级汇总：各层角色分布、类型债、命名矛盾、声明缺口、矩阵规模。

    Args:
        scope: "modeling"（默认，只算 DT/DWD/DWS/DIM 四层）或 "all"（全图谱）。
    Returns:
        counts / by_layer / type_debt / naming_misalignment / declarations / matrix
    """
    atlas = _atlas()
    if not atlas:
        return {"counts": {}, "note": "图谱未配置（设置 DIMCTX_ATLAS）"}
    modeling_layers = ("DT 结果表", "DWD 明细", "DWS 汇总", "DIM 维表")
    decl = _declaration_meta()
    rows = list_tables()["tables"]
    if scope != "all":
        rows = [r for r in rows if any(k in r["layer"] for k in modeling_layers)]
    by_role: Dict[str, int] = {}
    by_layer: Dict[str, Dict[str, int]] = {}
    debt, mis, declared_tables, zone_viols = [], [], [], []
    zone_tiers: Dict[str, int] = {}
    view_count = 0
    phys_count = 0
    for r in rows:
        if r.get("is_view"):
            view_count += 1
            continue
        phys_count += 1
        by_role[r["role"]] = by_role.get(r["role"], 0) + 1
        by_layer.setdefault(r["layer"], {}).setdefault(r["role"], 0)
        by_layer[r["layer"]][r["role"]] += 1
        if r["verdict"] == "type_debt_risk":
            debt.append(r["table"])
        if r["naming_misalignment"]:
            mis.append(r["table"])
        if r["declared"]:
            declared_tables.append(r["table"])
        if r.get("zone_verdict") == "violation":
            zone_viols.append(r["table"])
            t_lbl = r.get("zone_tier") or "真违规"
            zone_tiers[t_lbl] = zone_tiers.get(t_lbl, 0) + 1
    gov = check_governance(decl) if decl else []
    ov = matrix.overview(atlas)
    return {
        "scope": scope,
        "counts": {"tables": phys_count, "views": view_count, "by_role": by_role},
        "by_layer": by_layer,
        "type_debt": {"count": len(debt), "tables": debt},
        "naming_misalignment": {"count": len(mis), "tables": mis},
        "zone_violations": {"count": len(zone_viols), "by_tier": zone_tiers, "tables": zone_viols},
        "declarations": {
            "declared": len(declared_tables),
            "tables": declared_tables,
            "gaps": {"count": len(gov), "by_kind": _count_by(gov, "kind")},
        },
        "matrix": {"rows": ov["rows"], "cols": ov["cols"], "cells_hit": ov["cells_hit"],
                   "inconsistent_dims": len(ov["inconsistent_dims"])},
        "note": "type_debt 只统计角色被判为事实表且键模型可更新的物理表（VIEW 委托基表不重复计）；out_of_scope 不计。",
    }


# ---------- Tool 8/9：声明文件（0.4.0；与 bus-matrix-workbench 同格式） ----------

_DECL_ENV = "DIMCTX_DECLARATION"
_DECL_NAME_INDENT = "  "          # 表名缩进 2 空格
_DECL_FIELD_INDENT = "    "       # 字段缩进 4 空格 + 双引号（工作台 read_declaration_meta 只认这个形状）
_DECL_FIELDS = ("process", "grain", "facts")
_DECL_EXTRAS = "_extras"          # 保留 zone 与工作台矩阵格等扩展行，防止 declaration_set 写回时丢失


def _declaration_path() -> str:
    p = os.environ.get(_DECL_ENV, "")
    if p:
        return os.path.abspath(p)
    atlas = _atlas_path()
    base = os.path.dirname(atlas) if atlas else os.getcwd()
    return os.path.join(base, ".dimctx", "declaration.yaml")


def _decl_value(v: str) -> str:
    """写进 YAML 的值：转义双引号并压平换行，防破坏行级正则读取器。"""
    return re.sub(r"[\r\n]+", " ", (v or "")).replace('"', "'").strip()


def _read_declaration(path: str) -> Dict[str, Dict[str, Any]]:
    """读声明文件 → {table: {process, grain, facts, _extras?}}；保留 zone 与工作台扩展字段。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not os.path.exists(path):
        return out
    cur = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            raw = line.rstrip("\r\n")
            if raw.startswith("#") or not raw.strip() or raw.strip() == "tables:":
                continue
            m = re.match(r"^" + _DECL_NAME_INDENT + r"(\S+):\s*$", raw)
            if m:
                cur = m.group(1)
                out[cur] = {k: "" for k in _DECL_FIELDS}
                out[cur][_DECL_EXTRAS] = []
                continue
            e = re.match(r"^" + _DECL_FIELD_INDENT + r"(process|grain|facts):\s*\"([^\"]*)\"\s*(?:#.*)?$", raw)
            if e and cur:
                out[cur][e.group(1)] = e.group(2).strip()
                continue
            z = re.match(r"^" + _DECL_FIELD_INDENT + r"zone:\s*\"?([^\"]*?)\"?\s*(?:#.*)?$", raw)
            if z and cur:
                out[cur]["zone"] = z.group(1).strip()
                continue
            if cur and raw.startswith(_DECL_FIELD_INDENT):
                out[cur][_DECL_EXTRAS].append(raw)
    return out


def _is_declared(row: Optional[Dict[str, Any]]) -> bool:
    return bool(row and row.get("process") and row.get("grain") and row.get("facts"))


def _declaration_meta() -> Dict[str, Dict[str, Any]]:
    return _read_declaration(_declaration_path())


def _count_by(items: List[Dict], key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for it in items:
        k = str(it.get(key, ""))
        out[k] = out.get(k, 0) + 1
    return out


def check_governance(meta: Dict[str, Dict[str, Any]]) -> List[Dict]:
    """三条治理断言：业务过程未绑定 / 粒度未声明 / 指标未声明（与工作台同名同义）。"""
    kinds = {"process": "process_unbound", "grain": "grain_undeclared", "facts": "facts_undeclared"}
    out: List[Dict] = []
    for table, m in sorted(meta.items()):
        for key, kind in kinds.items():
            if not (m.get(key) or "").strip():
                out.append({"kind": kind, "table": table, "evidence": f"{table}:{key}:未声明"})
    return out


def declaration_get(table: str = "") -> Dict:
    """读回声明文件（粒度/业务过程/指标/可选分区）。

    Args:
        table: 只取该表。空=全部。
    Returns:
        path / tables / gaps（三条治理缺口的逐条清单）
    """
    path = _declaration_path()
    raw_decl = _read_declaration(path)
    decl: Dict[str, Dict[str, str]] = {}
    for k, v in raw_decl.items():
        if table and k != table:
            continue
        item = {f: str(v.get(f, "")) for f in _DECL_FIELDS}
        if v.get("zone"):
            item["zone"] = str(v["zone"])
        decl[k] = item
    return {"path": path, "exists": os.path.exists(path), "tables": decl,
            "gaps": check_governance(decl), "note": ""}


def declaration_set(table: str, process: str = "", grain: str = "", facts: str = "", zone: str = "") -> Dict:
    """写入/更新一张事实表的声明（业务过程、粒度、指标、可选分区），格式与 bus-matrix-workbench 兼容。

    Args:
        table: 事实表名。
        process: 所属业务过程（规划矩阵的行；原典：矩阵行=业务过程，事实表是其展开）。
        grain: 粒度声明，用业务术语写「一行代表…」（原典：键列清单不能代替粒度声明）。
        facts: 指标清单，逗号分隔（比率类只登记可加分量）。
        zone: 可选架构分区声明（留空则保留原文件中的 zone 字段，不覆盖）。
    Returns:
        written（三项是否都非空）/ path / table / gaps（该表仍缺的项）/ grammar
    """
    path = _declaration_path()
    decl = _read_declaration(path)
    row = decl.setdefault(table, {**{k: "" for k in _DECL_FIELDS}, _DECL_EXTRAS: []})
    for key, val in (("process", process), ("grain", grain), ("facts", facts)):
        if val:
            row[key] = _decl_value(val)
    if zone:
        row["zone"] = _decl_value(zone)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = ["# 总线矩阵声明（dimctx 写入；格式与 bus-matrix-workbench 兼容）",
             "# 粒度用业务术语写「一行代表…」；比率类只登记可加分量", "", "tables:"]
    for name in sorted(decl):
        lines.append(f"{_DECL_NAME_INDENT}{name}:")
        for key in _DECL_FIELDS:
            lines.append(f'{_DECL_FIELD_INDENT}{key}: "{decl[name].get(key, "")}"')
        if decl[name].get("zone"):
            lines.append(f'{_DECL_FIELD_INDENT}zone: "{decl[name]["zone"]}"')
        for extra in decl[name].get(_DECL_EXTRAS) or []:
            lines.append(extra)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)
    gaps = [g for g in check_governance({table: decl[table]})]
    return {"path": path, "table": table, "written": _is_declared(decl[table]),
            "gaps": gaps,
            "grammar": "表名缩进 2 空格、字段缩进 4 空格且值用双引号——bus-matrix-workbench 的读取器只认这个形状"}


# ---------- Tool 10：corpus_status（0.4.0；IDE 原典页脚/空态用） ----------

def corpus_status() -> Dict:
    """语料现状：索引篇数、来源分布、各目录条目数、缺失配置。

    Returns:
        index / sources / dirs / missing / note
    """
    canon_spec = _canon_dir()
    analysis_spec = _analysis_dir() or ""
    idx = get_index()
    sources: Dict[str, int] = {}
    for d in getattr(idx, "docs", []):
        s = d.get("source", "canon")
        sources[s] = sources.get(s, 0) + 1
    dirs = []
    for label, spec in (("canon", canon_spec), ("analysis", analysis_spec)):
        for d in canon_mod.split_dirs(spec):
            n = sum(1 for fn in os.listdir(d) if fn.endswith(".md"))
            dirs.append({"kind": label, "dir": d, "md_files": n})
    missing = []
    if not canon_spec:
        missing.append("DIMCTX_CANON_DIR 未配置：原典检索为空")
    elif not canon_mod.split_dirs(canon_spec):
        missing.append("DIMCTX_CANON_DIR 指向的目录都不存在")
    if analysis_spec and not canon_mod.split_dirs(analysis_spec):
        missing.append("DIMCTX_ANALYSIS_DIR 指向的目录不存在")
    atlas = _atlas_path()
    return {"index": {"docs": getattr(idx, "N", 0)}, "sources": sources, "dirs": dirs,
            "atlas": {"path": atlas or "", "configured": bool(atlas)},
            "missing": missing,
            "note": "原典与分析文档的区分来自加载来源；索引在首次检索时构建，同一进程内复用。"}


# ---------- Tool 11：zone_check（0.5.0；架构分区合规 + 逆向边检查） ----------

def zone_check(table: str = "", ddl: str = "", scope: str = "all") -> Dict:
    """架构分区合规检查：单表模式（传 table/ddl）或全图谱模式（两者均为空）。"""
    if table or ddl:
        r = analyze_table(table=table, ddl=ddl)
        zc = r.get("zone_check")
        if zc:
            return zc
        # DDL 无列或未知表时做轻量名级判定
        return zone_mod.zone_check_table(table or "(inline ddl)", rule_levels=config_mod.load_rule_levels(_atlas_path()))
    atlas = _atlas()
    if not atlas:
        return {"table_count": 0, "counts": {}, "violations": [], "note": "图谱未配置（设置 DIMCTX_ATLAS）"}
    modeling_layers = ("DT 结果表", "DWD 明细", "DWS 汇总", "DIM 维表")
    rev_map = _reverse_edges()
    rule_levels = config_mod.load_rule_levels(_atlas_path())
    counts: Dict[str, int] = {"conform": 0, "warning": 0, "violation": 0}
    tiers: Dict[str, int] = {}
    violations: List[Dict] = []
    tables = atlas.get("tables") or {}
    scanned = 0
    for name in sorted(tables):
        meta = tables[name] or {}
        lay = meta.get("layer") or "未分层"
        if scope == "modeling" and not any(k in lay for k in modeling_layers):
            continue
        scanned += 1
        role = ""
        if "DIM" in lay and (meta.get("columns") or {}):
            p = profiler.profile_table(name, meta.get("columns") or {})
            role = detector.classify_role(p).get("role", "")
        zc = zone_mod.zone_check_table(
            name,
            layer=lay,
            db=meta.get("db") or "",
            model=meta.get("model") or "",
            partition=meta.get("partition") or "",
            columns=meta.get("columns") or {},
            is_view=bool(meta.get("is_view")),
            view_of=meta.get("view_of") or "",
            role=role,
            reverse_edges=rev_map.get(name, []),
            rule_levels=rule_levels,
        )
        v = zc["verdict"]
        counts[v] = counts.get(v, 0) + 1
        if zc.get("tier"):
            tiers[zc["tier"]] = tiers.get(zc["tier"], 0) + 1
        if v == "violation":
            violations.append(zc)
    return {
        "scope": scope,
        "table_count": scanned,
        "counts": counts,
        "tier_counts": tiers,
        "violations": violations[:200],
        "truncated": len(violations) > 200,
        "convention_note": "dt_* 视图代理 vs 直用 dt_* 物理结果表属可选工程约定，非硬性建模约束。",
    }
