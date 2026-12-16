# SPDX-License-Identifier: AGPL-3.0-or-later
"""tools——五个 MCP tool 的实现（纯逻辑，便于单测；server.py 仅做协议封装）。"""

import os
import re
from typing import Any, Dict, List, Optional

from .core import atlas as atlas_mod, canon as canon_mod, drift as drift_mod, measure_sql as measure_sql_mod
from .core import complexity, config as config_mod, detector, matrix, profiler, sql_parser, zone as zone_mod

_INDEX = None
_REV_CACHE: Dict[str, Any] = {"fp": None, "rev": {}}


def _atlas_path() -> Optional[str]:
    _, anchor = atlas_mod.resolve_adapter()
    return anchor


def _atlas() -> Optional[Dict]:
    """加载并缓存工程表图谱（支持 legacy JSON / dbt manifest+catalog / SQL 目录自动发现）。"""
    atlas, _ = atlas_mod.load_atlas_with_cache()
    if atlas is None:
        return None
    fp = atlas_mod._MEM_CACHE.get("fp")
    if _REV_CACHE.get("fp") != fp:
        _REV_CACHE.update({"fp": fp, "rev": zone_mod.detect_reverse_edges(atlas)})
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

def _extract_table_ddl(ddl: str, table: str = "") -> str:
    """从可能含多条 CREATE TABLE/VIEW 的脚本中精确切出目标表对应的单条语句。"""
    dialect = config_mod.load_project_config(_atlas_path()).get("dialect", "")
    return sql_parser.extract_table_ddl(ddl, table=table, dialect=dialect)


def _parse_ddl(ddl: str) -> Dict[str, Dict]:
    """解析 CREATE TABLE / CREATE VIEW 的列（基于 sqlglot AST，带正则兜底）。"""
    dialect = config_mod.load_project_config(_atlas_path()).get("dialect", "")
    return sql_parser.parse_ddl(ddl, dialect=dialect)


def analyze_table(table: str = "", ddl: str = "") -> Dict:
    """判定角色/粒度/SCD/矩阵格+原典指引。table=图谱表名优先，否则用 ddl 文本。"""
    atlas = _atlas()
    columns: Dict[str, Dict] = {}
    meta: Dict = {}
    entry: Dict[str, Any] = {}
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
                "view_of": view_of,
                "schema_source": entry.get("schema_source") or ""}
    elif ddl:
        stmt = _extract_table_ddl(ddl, table)
        columns = _parse_ddl(stmt)
        meta = _ddl_meta(stmt)
        name = table or "(inline ddl)"
        if re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\b", stmt, re.I):
            meta["is_view"] = True
    if not columns:
        return {"role": "unknown", "role_detail": "unknown", "grain": [], "scd_hint": "",
                "bus_matrix_cell": "", "canon_refs": [], "confidence": 0.0,
                "signals": ["未找到表（既非图谱表也无 DDL）"]}

    proj_cfg = config_mod.load_project_config(_atlas_path())
    modeling_profile = (
        ((atlas or {}).get("_meta") or {}).get("modeling_profile")
        or proj_cfg.get("modeling_profile")
        or "hybrid_obt"
    )
    p = profiler.profile_table(name, columns)
    role = detector.classify_role(
        p,
        layer=meta.get("layer") or "",
        is_view=bool(meta.get("is_view")),
        modeling_profile=modeling_profile,
    )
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
    out: Dict[str, Any] = {
        "role": role["role"],
        "role_detail": role.get("role_detail", role["role"]),
        "modeling_profile": modeling_profile,
        "grain": grain,
        "grain_note": "grain 是由前导键列推断的列级粒度键候选。原典要求粒度以业务术语声明"
                      "（「一行代表…」）——列出键列或维度清单不等于声明了粒度。",
        "scd_hint": scd.get("scd", ""), "scd_why": scd.get("why", ""),
        "bus_matrix_cell": cell,
        "canon_refs": refs, "confidence": round(conf, 2),
    }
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
    if meta.get("schema_source"):
        out["schema_source"] = meta["schema_source"]
    if meta.get("is_view"):
        out["is_view"] = True
        out["view_of"] = meta.get("view_of") or ""
        signals.append(f"ℹ 对外查询视图 → {meta.get('view_of') or '物理基表'}")
    if entry.get("overlay_diff"):
        out["overlay_diff"] = entry["overlay_diff"]
    if entry.get("contract_binding"):
        out["contract_binding"] = entry["contract_binding"]
    if entry.get("dbt_mesh"):
        out["dbt_mesh"] = entry["dbt_mesh"]
    if atlas:
        tbl_invs = [inv for inv in (atlas.get("invariants") or []) if inv.get("table") == name]
        if tbl_invs:
            out["invariants"] = tbl_invs
            for inv in tbl_invs:
                if inv.get("level") == "violation":
                    signals.append(f"⚠ 铁律违规[{inv['rule']}]：{inv['evidence']}")
    for d in zc.get("details") or []:
        if d.get("level") == "violation":
            signals.append(f"⚠ 分区违规：{d['evidence']}")
    out["signals"] = signals
    return out


def _ddl_meta(ddl: str) -> Dict:
    """从 CREATE TABLE/VIEW 提取键模型 / 键列 / 分区列（委托给 sql_parser）。"""
    dialect = config_mod.load_project_config(_atlas_path()).get("dialect", "")
    return sql_parser.parse_ddl_meta(ddl, dialect=dialect)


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
            "role_detail": r.get("role_detail", r.get("role", "unknown")),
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
    by_role_detail: Dict[str, int] = {}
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
        rd = r.get("role_detail") or r["role"]
        by_role_detail[rd] = by_role_detail.get(rd, 0) + 1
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
    invs = list(atlas.get("invariants") or [])
    envs = list((atlas.get("environments") or {}).keys())
    return {
        "scope": scope,
        "adapter": atlas.get("_meta") or {"adapter_type": "legacy_json"},
        "environments": envs,
        "counts": {"tables": phys_count, "views": view_count, "by_role": by_role, "by_role_detail": by_role_detail},
        "by_layer": by_layer,
        "type_debt": {"count": len(debt), "tables": debt},
        "naming_misalignment": {"count": len(mis), "tables": mis},
        "zone_violations": {"count": len(zone_viols), "by_tier": zone_tiers, "tables": zone_viols},
        "invariants": {
            "count": len(invs),
            "by_rule": _count_by(invs, "rule"),
            "by_level": _count_by(invs, "level"),
            "items": invs[:50],
        },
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
    atlas_obj = _atlas()
    atlas_p = _atlas_path()
    adapter_meta = (atlas_obj or {}).get("_meta") or {
        "adapter_type": "none", "source_path": "", "dialect": "",
        "catalog_loaded": False, "incomplete_tables_count": 0,
    }
    return {"index": {"docs": getattr(idx, "N", 0)}, "sources": sources, "dirs": dirs,
            "atlas": {"path": atlas_p or "", "configured": bool(atlas_p), **adapter_meta},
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


# ---------- Tool 12：compare_overlays（0.7.0；跨环境/跨基地结构差异与契约对比） ----------

def compare_overlays(table: str = "", envs: Optional[List[str]] = None) -> Dict:
    """对比多环境/多基地 Overlay 变体：列差异、键模型冲突、缺失基地、forward_compat 豁免与视图契约。"""
    atlas = _atlas()
    if not atlas:
        return {"environments": [], "tables": [], "invariants": [], "note": "图谱未配置（设置 DIMCTX_ATLAS 或 DIMCTX_MANIFEST）"}

    all_envs = list((atlas.get("environments") or {}).keys())
    env_filter = [e for e in (envs or []) if e]
    tables_map = atlas.get("tables") or {}

    results: List[Dict[str, Any]] = []
    for name in sorted(tables_map.keys()):
        if table and name != table:
            continue
        entry = tables_map[name] or {}
        overlays = entry.get("overlays")
        if not overlays:
            continue
        if env_filter:
            filtered_ov = {k: v for k, v in overlays.items() if k in env_filter}
        else:
            filtered_ov = dict(overlays)
        summary_envs = {
            k: {
                "col_count": v.get("col_count"),
                "key_model": v.get("key_model"),
                "status": v.get("status"),
                "ddl_path": v.get("ddl_path"),
            }
            for k, v in filtered_ov.items()
        }
        results.append({
            "table": name,
            "contract_binding": entry.get("contract_binding") or {},
            "overlay_diff": entry.get("overlay_diff") or {},
            "overlays": summary_envs,
        })

    invs = list(atlas.get("invariants") or [])
    if table:
        invs = [i for i in invs if i.get("table") == table]

    return {
        "environments": env_filter or all_envs,
        "table_count": len(results),
        "tables": results,
        "invariants": invs,
        "note": "" if results else "当前图谱不含多环境 Overlay 元数据（需通过 DIMCTX_MANIFEST 或 overlays.yaml 加载）。",
    }


# ---------- Tool 13：check_drift（0.8.0；零额外 YAML 三向漂移对拍） ----------

def check_drift(env: str = "ALL", fail_on: str = "violation", snapshot_path: str = "") -> Dict:
    """零额外 YAML 三向漂移对拍（清册/契约 vs 本地 DDL/ETL AST vs 可选线上快照）。"""
    atlas = _atlas()
    snap = drift_mod.load_online_snapshot(snapshot_path) if snapshot_path else None
    report = drift_mod.check_drift(atlas, env=env, online_snapshot=snap)
    report["fail_on"] = fail_on
    report["failed"] = drift_mod.should_fail(report, fail_on=fail_on)
    return report


# ---------- Tool 14：generate_abc_profile_sql（0.8.0；多方言 A/B/C 值域画像 SQL） ----------

def generate_abc_profile_sql(
    tables: Optional[List[str]] = None,
    dims: Optional[List[str]] = None,
    dialect: str = "doris",
    join_key: str = "",
    sample_limit: int = 100,
) -> Dict:
    """基于 Atlas IR 生成经 sqlglot 校验的多方言 A/B/C 值域画像只读 SQL。"""
    atlas = _atlas()
    return measure_sql_mod.generate_abc_profile_sql(
        atlas,
        tables=tables,
        dims=dims,
        dialect=dialect,
        join_key=join_key,
        sample_limit=sample_limit,
    )
