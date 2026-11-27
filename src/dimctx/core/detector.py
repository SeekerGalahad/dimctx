#!/usr/bin/env python3
"""detector——C13 M1/M2：五探测器（D1-D5，盲测纪律：只看列特征，不看 layer/keys）。

D1 事实/维度划分（评分制）  D2 粒度候选键（业务标识启发）
D3 SCD 类型                 D4 总线矩阵一致性
D5 命名对齐
"""
# SPDX-License-Identifier: AGPL-3.0-or-later

import re
from typing import Any, Dict, List, Optional

from . import profiler

AUDIT_TIME = re.compile(r"^(create_time|update_time|etl_time|created_at|updated_at|sync_time)$", re.I)
# origin/source=U06 合并键判例（工厂维度三套表示合并 → origin_system 是合并维度业务键）
GRAIN_HINT = re.compile(r"(material|product|station|process|factory|workshop|line|group|base|supplier|vendor|param|equipment|origin|source)", re.I)


def business_time_cols(p: Dict[str, Any]) -> List[str]:
    """业务时间列（排除审计列）——事实表的强信号（U12 时间片判例）。"""
    return [c for c in p.get("time_cols", []) if not AUDIT_TIME.match(c)]


def classify_role(p: Dict[str, Any]) -> Dict[str, Any]:
    """D1：事实/维度划分（评分制）。返回 {role, fact_score, dim_score, signals}。"""
    signals: List[str] = []
    bt = business_time_cols(p)
    measures = p.get("measure_cols", [])
    batches = p.get("batch_cols", [])

    dim_score = 0.0
    fact_score = 0.0
    if p["desc_ratio"] >= 0.12:
        dim_score += 2.0
        signals.append(f"desc_ratio={p['desc_ratio']}")
    if not measures:
        dim_score += 1.5
        signals.append("无度量列")
    if not bt:
        dim_score += 1.5
        signals.append("无业务时间列")
    if p["n_cols"] <= 25:
        dim_score += 0.5

    if measures:
        fact_score += min(len(measures), 3) * 0.8
        signals.append(f"度量列{len(measures)}个")
    if bt:
        fact_score += 2.0
        signals.append(f"业务时间{bt[:2]}")
    if batches:
        fact_score += 1.5
        signals.append(f"批次列{batches[:2]}")
    if p["numeric_ratio"] >= 0.25:
        fact_score += 0.5
    if p["n_cols"] > 25:
        fact_score += 0.5

    role = "fact" if fact_score > dim_score else "dimension"
    return {"role": role, "fact_score": round(fact_score, 2), "dim_score": round(dim_score, 2),
            "signals": signals}


# D2 前导键列前缀（M1-r7）：业务键列族 *_code/*_no/*_id + time/batch + 枚举 flag(type/role/...)。
# 不读 keys 真值——只用 DDL 列声明序：建模表惯把主键/业务键列排在列定义最前。
_GRAIN_SEM = {"code", "batch", "time", "flag"}
_GRAIN_HINT = re.compile(r"(category|role|type|key|system|side|status|source|file|_no)", re.I)
# 纯物理/审计列：前导段遇到即跳过（create_time 可能是业务事件时间，不在此列）
_NON_GRAIN = re.compile(r"^(id|update_time|updated_time|etl_time|etl_date|sync_time|sync_version)$", re.I)
_GRAIN_CAP = 5


def _leading_grain(p: Dict[str, Any]) -> List[str]:
    """从 DDL 列声明序前导段抽业务键列（复合 UK 的 *_no 序号列族一并捕获）。"""
    order = p.get("columns_order", [])
    if not order:
        return []
    sem: Dict[str, str] = {}
    for bucket, cols in p.get("semantic", {}).items():
        for c in cols:
            sem[c] = bucket
    grain: List[str] = []
    for c in order:
        if _NON_GRAIN.match(c):
            continue
        s = sem.get(c, "other")
        if s in _GRAIN_SEM or (s == "other" and _GRAIN_HINT.search(c)):
            grain.append(c)
        else:
            break
        if len(grain) >= _GRAIN_CAP:
            break
    return grain


def guess_grain(p: Dict[str, Any], role: Optional[str] = None) -> List[str]:
    """D2：粒度候选键（前导键列前缀优先，按角色分化兜底；不看 keys 真值）。

    前导段存在键列时即以其为粒度——图谱建模表惯把主键列置于列定义最前，
    覆盖复合 UK（dt_iqc_incoming 5 列 *_no 序号族）。无前导键列时才回落角色规则。
    """
    lead = _leading_grain(p)
    if lead:
        return lead
    if role is None:
        role = classify_role(p)["role"]
    if role == "dimension":
        # 维度粒度=业务键（与真值清洗口径对称：代理键 id 非粒度声明）——
        # mapping 类取 code 对（source/output_param_code 族），枚举类取 code/type/role 列
        cand = [c for c in p.get("code_cols", []) if not AUDIT_TIME.match(c)]
        # hint 命中优先 + 收窄到 ≤3（M1-r3 判例：多猜列拉低 IoU——维度业务键取最小组合倾向）
        hinted = [c for c in cand if GRAIN_HINT.search(c)]
        plain = [c for c in cand if not GRAIN_HINT.search(c)]
        flagged = [c for c in p.get("flag_cols", [])
                   if re.search(r"(type|role|category|key|system|side)", c, re.I)]
        guess = (hinted + plain + flagged)[:4]
        if guess:
            return sorted(set(guess))
        return ["id"] if "id" in {c.lower() for c in _all_cols(p)} else []
    grain: List[str] = []
    bt = business_time_cols(p)
    if bt:
        grain.append(bt[0])  # 业务时间窗通常是粒度一部分（U12 时间片）
    grain.extend(p.get("batch_cols", [])[:2])
    for c in p.get("code_cols", []):
        if GRAIN_HINT.search(c) and c not in grain and len(grain) < 5:
            grain.append(c)
    return grain


def _all_cols(p: Dict[str, Any]) -> List[str]:
    """画像内全部列名（semantic 各桶并集）。"""
    out: List[str] = []
    for cols in p.get("semantic", {}).values():
        out.extend(cols)
    return out


def detect_scd(p: Dict[str, Any], columns: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """D3：SCD 类型建议（变更列探测）。"""
    cols = {c.lower() for c in columns}
    has_update = bool({"update_time", "updated_at"} & cols)
    has_history = any(re.search(r"(_v\d+|_prev|_old|_history)", c, re.I) for c in columns)
    if has_history:
        scd, why = "SCD2", "存在历史版本列（_v2/_prev/_history 族）"
    elif has_update and p["desc_ratio"] >= 0.08:
        scd, why = "SCD1", "有 update 时间且描述列丰富（属性就地覆盖形态）"
    else:
        scd, why = "未判定", "变更列特征不足，人工定"
    return {"scd": scd, "why": why}


def check_bus_matrix(entries: List[Dict[str, Any]], table_edges: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """D4：总线矩阵一致性——维度被多事实复用检查（需血缘边，供 reviewer 阶段）。"""
    edge_pairs = {(e.get("from"), e.get("to")) for e in table_edges}
    findings = []
    dims = [e["table"] for e in entries if e.get("role") == "dimension"]
    for d in dims:
        linked = {t for (f, t) in edge_pairs if f == d}
        if len(linked) >= 2:
            findings.append({"dim": d, "shared_by": sorted(linked)[:5],
                             "note": "跨事实复用维度（总线矩阵合格位）"})
    return findings


def naming_alignment(table: str, role: str) -> Optional[str]:
    """D5：命名对齐建议（U06 三套表示教训规则化）。"""
    prefix = table.split("_")[0]
    if role == "dimension" and prefix not in ("dim", "dwd"):
        return f"维度表前缀 {prefix}_ ≠ dim_（U06 教训：统一前缀防三套表示）"
    if role == "fact" and prefix in ("dim",):
        return f"事实表前缀 dim_ 与角色矛盾"
    return None
