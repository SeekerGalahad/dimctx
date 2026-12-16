# SPDX-License-Identifier: AGPL-3.0-or-later
"""evals.metrics——双轨独立评测指标计算器（严禁两轨合并平均）。

指标定义：
  - J1 grain_iou_pass_rate : 粒度键集合 IoU >= 0.6 的达标率（仅对标注了 expected_grain 的表计分）
  - J2 role_detail_accuracy: 2026 细粒度角色（obt_wide_table / view_contract / audit_trace_fact / staging / runtime_temp / fact / dimension）一致率
  - J2_coarse role_accuracy: 粗粒度向后兼容角色（fact / dimension）一致率
  - J3 invariant_recall    : 必检 Tier-1 铁律 / dbt Mesh 告警召回率（要求 100%）
  - fp_rate                : 指定免告警项（如合法 OBT 宽表、gear 数据侧先行列）的误报率（要求 0%）
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Set, Tuple


def compute_iou(predicted: Iterable[str], expected: Iterable[str]) -> float:
    p: Set[str] = {str(x).strip().lower() for x in predicted if str(x).strip()}
    e: Set[str] = {str(x).strip().lower() for x in expected if str(x).strip()}
    if not p and not e:
        return 1.0
    union = p | e
    return len(p & e) / len(union) if union else 0.0


def score_table_predictions(
    predictions: List[Dict[str, Any]],
    *,
    grain_iou_threshold: float = 0.6,
) -> Dict[str, Any]:
    """计算单轨表级指标（role_accuracy / role_detail_accuracy / grain_iou_pass_rate / obt_fp_rate）。"""
    total = len(predictions)
    role_hits = 0
    detail_hits = 0
    grain_total = 0
    grain_hits = 0
    obt_total = 0
    obt_fp = 0
    mismatches: List[Dict[str, Any]] = []

    for row in predictions:
        exp_role = str(row.get("expected_role") or "")
        pred_role = str(row.get("predicted_role") or "")
        exp_detail = str(row.get("expected_role_detail") or "")
        pred_detail = str(row.get("predicted_role_detail") or "")

        if not exp_role or pred_role == exp_role:
            role_hits += 1
        if pred_detail == exp_detail:
            detail_hits += 1
        else:
            mismatches.append({
                "fixture": row.get("fixture", ""),
                "table": row.get("table", ""),
                "expected_role_detail": exp_detail,
                "predicted_role_detail": pred_detail,
            })

        exp_grain = row.get("expected_grain")
        if isinstance(exp_grain, list) and exp_grain:
            grain_total += 1
            iou = compute_iou(row.get("predicted_grain") or [], exp_grain)
            row["grain_iou"] = round(iou, 3)
            if iou >= grain_iou_threshold:
                grain_hits += 1

        if exp_detail == "obt_wide_table":
            obt_total += 1
            if pred_detail != "obt_wide_table" or row.get("obt_penalized"):
                obt_fp += 1

    return {
        "tables_evaluated": total,
        "role_accuracy": round(role_hits / total, 4) if total else 1.0,
        "role_detail_accuracy": round(detail_hits / total, 4) if total else 1.0,
        "grain_evaluated": grain_total,
        "grain_iou_pass_rate": round(grain_hits / grain_total, 4) if grain_total else 1.0,
        "obt_evaluated": obt_total,
        "obt_false_positive_rate": round(obt_fp / obt_total, 4) if obt_total else 0.0,
        "mismatches": mismatches,
    }


def score_invariants(
    detected_invariants: List[Dict[str, Any]],
    expected_invariants: List[Dict[str, Any]],
    *,
    forbidden_substrings: List[str] | None = None,
) -> Dict[str, Any]:
    """计算必检铁律召回率与免告警项误报率。"""
    detected_pairs: Set[Tuple[str, str]] = {
        (str(i.get("rule") or ""), str(i.get("table") or ""))
        for i in detected_invariants
    }
    expected_total = len(expected_invariants)
    recalled = 0
    missed: List[Dict[str, Any]] = []
    for exp in expected_invariants:
        pair = (str(exp.get("rule") or ""), str(exp.get("table") or ""))
        if pair in detected_pairs:
            recalled += 1
        else:
            missed.append({"rule": pair[0], "table": pair[1]})

    fp_hits: List[Dict[str, Any]] = []
    for sub in (forbidden_substrings or []):
        low_sub = sub.lower()
        for inv in detected_invariants:
            ev = str(inv.get("evidence") or "").lower()
            if low_sub in ev:
                fp_hits.append({"forbidden": sub, "invariant": inv})

    return {
        "expected_invariants": expected_total,
        "recalled_invariants": recalled,
        "invariant_recall": round(recalled / expected_total, 4) if expected_total else 1.0,
        "missed": missed,
        "forbidden_fp_count": len(fp_hits),
        "forbidden_fp_rate": round(len(fp_hits) / max(1, len(forbidden_substrings or [])), 4) if forbidden_substrings else 0.0,
        "forbidden_fp_hits": fp_hits,
    }
