# SPDX-License-Identifier: AGPL-3.0-or-later
"""evals.runner——双轨独立盲测运行器与反过拟合 CI 门禁。

用法：
  python -m evals.runner --track all
  python -m evals.runner --track standard --json
  python -m evals.runner --track mdop

反过拟合铁律：
  Track A（标准数仓轨）与 Track B（MDOP 非标工业轨）各自独立计分、独立过门禁，
  严禁合并平均；任一轨道未达标均返回非零退出码（exit code 1）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from dimctx.core import detector, drift, profiler, yaml_lite, zone as zone_mod
from dimctx.core.adapters.dbt_adapter import DbtAdapter
from dimctx.core.adapters.overlay_manifest_adapter import OverlayManifestAdapter

from . import metrics

EVALS_ROOT = os.path.dirname(os.path.abspath(__file__))


def _load_fixture_atlas(track_dir: str, fixture_spec: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(fixture_spec.get("adapter") or "dbt")
    if kind == "dbt":
        m_path = os.path.join(track_dir, str(fixture_spec["path"]))
        return DbtAdapter(m_path).load()
    if kind == "overlay_manifest":
        m_path = os.path.join(track_dir, str(fixture_spec["schema_matrix"]))
        e_path = os.path.join(track_dir, str(fixture_spec.get("etl_manifest") or ""))
        repo_root = os.path.join(track_dir, str(fixture_spec.get("repo_root") or "fixtures"))
        return OverlayManifestAdapter(
            m_path,
            etl_manifest_path=e_path,
            repo_root=repo_root,
            modeling_profile=str(fixture_spec.get("modeling_profile") or "hybrid_obt"),
        ).load()
    raise ValueError(f"不支持的评测适配器类型: {kind}")


def evaluate_track(track_name: str) -> Dict[str, Any]:
    """执行单个独立轨道的盲测并返回完整打分与门禁判定。"""
    dir_map = {
        "standard": "track_a_standard",
        "mdop": "track_b_mdop",
    }
    if track_name not in dir_map:
        raise ValueError(f"未知轨道: {track_name}")
    track_dir = os.path.join(EVALS_ROOT, dir_map[track_name])
    gt_path = os.path.join(track_dir, "ground_truth.yaml")
    gt = yaml_lite.load_yaml_file(gt_path) or {}

    predictions: List[Dict[str, Any]] = []
    all_detected_invs: List[Dict[str, Any]] = []
    all_expected_invs: List[Dict[str, Any]] = []
    forbidden_subs: List[str] = [str(x) for x in (gt.get("forbidden_fp_substrings") or [])]

    for fx in (gt.get("fixtures") or []):
        fx_name = str(fx.get("name") or "")
        profile = str(fx.get("modeling_profile") or "hybrid_obt")
        atlas = _load_fixture_atlas(track_dir, fx)

        # 收集所有不变量与漂移项（便于验证 gear 等免告警项 0 误报）
        invs = list(atlas.get("invariants") or [])
        drift_rep = drift.check_drift(atlas, env="ALL", include_invariants=False)
        for df in (drift_rep.get("findings") or []):
            invs.append({
                "rule": df["kind"],
                "level": df["level"],
                "table": df["table"],
                "evidence": df["evidence"],
            })
        all_detected_invs.extend(invs)
        all_expected_invs.extend(fx.get("expected_invariants") or [])

        tables = atlas.get("tables") or {}
        for exp in (fx.get("tables") or []):
            tname = str(exp["table"])
            entry = tables.get(tname) or {}
            cols = entry.get("columns") or {}
            is_view = bool(entry.get("is_view"))
            layer = str(entry.get("layer") or "")
            p = profiler.profile_table(tname, cols)
            role = detector.classify_role(
                p,
                layer=layer,
                is_view=is_view,
                modeling_profile=profile,
            )
            grain = detector.guess_grain(p, role["role"])
            zc = zone_mod.zone_check_table(
                tname,
                layer=layer,
                db=str(entry.get("db") or ""),
                model=str(entry.get("model") or ""),
                partition=str(entry.get("partition") or ""),
                columns=cols,
                is_view=is_view,
                view_of=str(entry.get("view_of") or ""),
                role=role["role"],
            )
            obt_penalized = any(
                d.get("rule") == "dim_fact_role" and d.get("level") == "violation"
                for d in (zc.get("details") or [])
            )
            predictions.append({
                "fixture": fx_name,
                "table": tname,
                "expected_role": exp.get("expected_role", ""),
                "predicted_role": role["role"],
                "expected_role_detail": exp.get("expected_role_detail", ""),
                "predicted_role_detail": role.get("role_detail", role["role"]),
                "expected_grain": exp.get("expected_grain") or [],
                "predicted_grain": grain,
                "obt_penalized": obt_penalized,
            })

    tbl_score = metrics.score_table_predictions(predictions)
    inv_score = metrics.score_invariants(
        all_detected_invs,
        all_expected_invs,
        forbidden_substrings=forbidden_subs,
    )

    gates_cfg = gt.get("gates") or {}
    checks: Dict[str, bool] = {
        "role_detail_accuracy": tbl_score["role_detail_accuracy"] >= float(gates_cfg.get("min_role_detail_accuracy", 0.85)),
        "grain_iou_pass_rate": tbl_score["grain_iou_pass_rate"] >= float(gates_cfg.get("min_grain_iou_pass_rate", 0.80)),
        "obt_false_positive_rate": tbl_score["obt_false_positive_rate"] <= float(gates_cfg.get("max_obt_false_positive_rate", 0.0)),
        "invariant_recall": inv_score["invariant_recall"] >= float(gates_cfg.get("min_invariant_recall", 1.0)),
        "forbidden_fp_rate": inv_score["forbidden_fp_rate"] <= float(gates_cfg.get("max_forbidden_fp_rate", 0.0)),
    }
    passed = all(checks.values())

    return {
        "track": track_name,
        "description": str(gt.get("description") or ""),
        "passed": passed,
        "gates": checks,
        "table_metrics": tbl_score,
        "invariant_metrics": inv_score,
    }


def run_evals(track: str = "all") -> Dict[str, Any]:
    tracks_to_run = ["standard", "mdop"] if track == "all" else [track]
    results = {t: evaluate_track(t) for t in tracks_to_run}
    overall_passed = all(r["passed"] for r in results.values())
    return {
        "overall_passed": overall_passed,
        "tracks": results,
        "note": "双轨独立计分、禁止合并平均；任一轨道未达门禁即整体失败。",
    }


def _format_text(summary: Dict[str, Any]) -> str:
    lines = ["=== dimctx Dual-Track Blind Eval Report ==="]
    for tname, r in summary["tracks"].items():
        tm = r["table_metrics"]
        im = r["invariant_metrics"]
        status = "PASS" if r["passed"] else "FAIL"
        lines.append(
            f"[{status}] Track={tname} | tables={tm['tables_evaluated']} "
            f"role_detail_acc={tm['role_detail_accuracy']:.2%} "
            f"grain_iou_pass={tm['grain_iou_pass_rate']:.2%} "
            f"obt_fp={tm['obt_false_positive_rate']:.2%} "
            f"inv_recall={im['invariant_recall']:.2%} "
            f"forbidden_fp={im['forbidden_fp_count']}"
        )
        if tm["mismatches"]:
            lines.append(f"  mismatches: {tm['mismatches']}")
        if im["missed"]:
            lines.append(f"  missed_invariants: {im['missed']}")
        if im["forbidden_fp_hits"]:
            lines.append(f"  forbidden_fp_hits: {im['forbidden_fp_hits']}")
    lines.append(f"OVERALL: {'PASS' if summary['overall_passed'] else 'FAIL'}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.runner", description="dimctx dual-track blind eval runner")
    parser.add_argument("--track", choices=("standard", "mdop", "all"), default="all")
    parser.add_argument("--json", action="store_true", dest="as_json")
    ns = parser.parse_args(argv)

    summary = run_evals(track=ns.track)
    if ns.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(_format_text(summary), end="")
    return 0 if summary["overall_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
