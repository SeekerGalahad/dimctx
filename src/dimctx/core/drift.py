# SPDX-License-Identifier: AGPL-3.0-or-later
"""core.drift——零额外 YAML 三向漂移对拍引擎（Phase 2 / dimctx 0.8.0）。

直接利用团队既有真源做三向对拍（无需维护手工 `.dimctx/declaration.yaml`）：
  - 真源 A（声明/契约侧）：OverlayManifest 清册 / dbt manifest + contracts
  - 真源 B（代码/AST 侧）：本地 DDL AST + 现役 ETL 写目标
  - 真源 C（可选线上快照）：information_schema / SHOW CREATE 离线 JSON 快照

检出 5 类高确定性漂移：
  1. declared_table_missing      声明的表在环境/本地缺失或无有效列定义
  2. undeclared_active_table     现役 ETL 写入了清册未登记的物理表
  3. column_missing_or_extra     跨环境或与线上快照存在列增删（自动豁免 forward_compat_cols 如 gear）
  4. column_type_drift           同列跨环境/跨快照/跨一致性维度类型漂移
  5. key_model_or_bucket_drift   跨环境/跨源键模型冲突或分桶不一致
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from . import matrix as matrix_mod

_LEVEL_RANK = {"none": 0, "info": 1, "warning": 2, "violation": 3}


def _norm_type(t: str) -> str:
    s = re.sub(r"\s+", "", (t or "").strip().lower())
    if not s or s in ("unknown", "?"):
        return ""
    # 归一化常见别名
    s = re.sub(r"^integer$", "int", s)
    s = re.sub(r"^int\(\d+\)$", "int", s)
    s = re.sub(r"^bigint\(\d+\)$", "bigint", s)
    s = re.sub(r"^tinyint\(\d+\)$", "tinyint", s)
    s = re.sub(r"^smallint\(\d+\)$", "smallint", s)
    s = re.sub(r"^string$", "varchar", s)
    return s


def load_online_snapshot(snapshot_path: str) -> Dict[str, Any]:
    """加载可选的线上元数据快照（JSON 格式：{tables: {tbl: {columns: {col: type}, key_model?: str}}}）。"""
    if not snapshot_path or not os.path.exists(snapshot_path):
        return {}
    with open(snapshot_path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "tables" in data and isinstance(data["tables"], dict):
        return data["tables"]
    if isinstance(data, dict):
        return data
    return {}


def check_drift(
    atlas: Optional[Dict[str, Any]],
    *,
    env: str = "ALL",
    online_snapshot: Optional[Dict[str, Any]] = None,
    include_invariants: bool = True,
) -> Dict[str, Any]:
    """执行零额外 YAML 三向漂移检测，返回结构化报告。"""
    if not atlas:
        return {
            "env": env,
            "summary": {"total": 0, "by_kind": {}, "by_level": {}},
            "findings": [],
            "note": "图谱未配置（设置 DIMCTX_ATLAS 或 DIMCTX_MANIFEST）",
        }

    env_norm = (env or "ALL").strip()
    filter_env = "" if env_norm.upper() == "ALL" else env_norm
    tables: Dict[str, Dict[str, Any]] = atlas.get("tables") or {}
    findings: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str, str]] = set()

    def _add(kind: str, level: str, table: str, evidence: str, target_env: str = "") -> None:
        if filter_env and target_env and target_env != filter_env:
            return
        sig = (kind, table, target_env, evidence)
        if sig in seen:
            return
        seen.add(sig)
        findings.append({
            "kind": kind,
            "level": level,
            "table": table,
            "env": target_env or "ALL",
            "evidence": evidence,
        })

    # ---------- 1) declared_table_missing ----------
    meta = atlas.get("_meta") or {}
    for inc_tbl in (meta.get("incomplete_tables") or []):
        _add(
            "declared_table_missing",
            "violation",
            str(inc_tbl),
            f"声明表 {inc_tbl} 在本地缺少可解析 DDL/列定义（incomplete_tables）",
        )

    for tbl_name, entry in sorted(tables.items()):
        if not isinstance(entry, dict) or entry.get("is_view"):
            continue
        overlays: Dict[str, Dict[str, Any]] = entry.get("overlays") or {}
        diff: Dict[str, Any] = entry.get("overlay_diff") or {}
        binding: Dict[str, Any] = entry.get("contract_binding") or {}
        fwd_cols = {c.lower() for c in (binding.get("forward_compat_cols") or diff.get("forward_compat_cols") or [])}

        # 1b) 各环境缺失 DDL
        for m_env in (diff.get("missing_envs") or []):
            _add(
                "declared_table_missing",
                "warning",
                tbl_name,
                f"逻辑表 {tbl_name} 在环境 {m_env} 缺少本地 DDL（status={(overlays.get(m_env) or {}).get('status', 'missing')}）",
                target_env=str(m_env),
            )

        # 3) column_missing_or_extra（跨环境 Overlay 差异；forward_compat_cols 已在 overlay_diff 中豁免）
        for ov_env, cdiff in sorted((diff.get("col_diffs") or {}).items()):
            missing = [c for c in (cdiff.get("missing_vs_canonical") or []) if c.lower() not in fwd_cols]
            extra = [c for c in (cdiff.get("extra_vs_canonical") or []) if c.lower() not in fwd_cols]
            if missing or extra:
                parts = []
                if missing:
                    parts.append(f"缺少列 {missing}")
                if extra:
                    parts.append(f"多出列 {extra}")
                _add(
                    "column_missing_or_extra",
                    "warning",
                    tbl_name,
                    f"环境 {ov_env} 相对基线({diff.get('canonical_env') or 'canonical'}) {', '.join(parts)}",
                    target_env=str(ov_env),
                )

        # 4a) column_type_drift（跨环境同列类型漂移）
        col_types_by_name: Dict[str, Dict[str, str]] = {}
        for ov_env, ov_data in overlays.items():
            ov_cols = ov_data.get("columns") or {}
            if not isinstance(ov_cols, dict):
                continue
            for col_name, cmeta in ov_cols.items():
                if col_name.lower() in fwd_cols:
                    continue
                ctype = _norm_type(cmeta.get("type", "") if isinstance(cmeta, dict) else str(cmeta))
                if ctype:
                    col_types_by_name.setdefault(col_name.lower(), {})[ov_env] = ctype
        for col_low, env_type_map in sorted(col_types_by_name.items()):
            distinct_types = set(env_type_map.values())
            if len(distinct_types) > 1:
                _add(
                    "column_type_drift",
                    "violation",
                    tbl_name,
                    f"列 {col_low} 跨环境类型漂移：{env_type_map}",
                )

        # 5) key_model_or_bucket_drift
        km_conflict = diff.get("key_model_conflict") or {}
        if km_conflict:
            _add(
                "key_model_or_bucket_drift",
                "violation",
                tbl_name,
                f"键模型跨环境/跨源冲突：{km_conflict}",
            )
        buckets_by_env = {
            ov_env: ov_data.get("buckets")
            for ov_env, ov_data in overlays.items()
            if isinstance(ov_data.get("buckets"), int) and ov_data.get("buckets") > 0
        }
        if len(set(buckets_by_env.values())) > 1:
            _add(
                "key_model_or_bucket_drift",
                "warning",
                tbl_name,
                f"跨环境分桶数不一致：{buckets_by_env}",
            )

        # 真源 C：可选线上快照三向对拍
        if online_snapshot and tbl_name in online_snapshot:
            snap = online_snapshot[tbl_name] or {}
            snap_cols_raw = snap.get("columns") or {}
            if isinstance(snap_cols_raw, dict) and snap_cols_raw:
                local_cols = entry.get("columns") or {}
                local_map = {k.lower(): _norm_type(v.get("type", "") if isinstance(v, dict) else str(v)) for k, v in local_cols.items()}
                snap_map = {k.lower(): _norm_type(v.get("type", "") if isinstance(v, dict) else str(v)) for k, v in snap_cols_raw.items()}
                miss_in_local = sorted((set(snap_map) - set(local_map)) - fwd_cols)
                miss_in_online = sorted((set(local_map) - set(snap_map)) - fwd_cols)
                if miss_in_local or miss_in_online:
                    parts = []
                    if miss_in_local:
                        parts.append(f"线上有但本地缺 {miss_in_local}")
                    if miss_in_online:
                        parts.append(f"本地有但线上缺 {miss_in_online}")
                    _add(
                        "column_missing_or_extra",
                        "violation",
                        tbl_name,
                        f"本地 DDL 与线上快照列漂移：{'; '.join(parts)}",
                    )
                for col_low in sorted(set(local_map) & set(snap_map)):
                    if local_map[col_low] and snap_map[col_low] and local_map[col_low] != snap_map[col_low]:
                        _add(
                            "column_type_drift",
                            "violation",
                            tbl_name,
                            f"列 {col_low} 本地类型({local_map[col_low]}) 与线上快照({snap_map[col_low]}) 不一致",
                        )
            snap_km = str(snap.get("key_model") or "").strip().upper()
            local_km = str(entry.get("model") or "").strip().upper()
            if snap_km and local_km and snap_km != local_km:
                _add(
                    "key_model_or_bucket_drift",
                    "violation",
                    tbl_name,
                    f"键模型本地({local_km}) 与线上快照({snap_km}) 不一致",
                )

    # ---------- 2) undeclared_active_table ----------
    for task in (atlas.get("active_etl_tasks") or []):
        if not isinstance(task, dict):
            continue
        t_env = str(task.get("env") or "")
        tgt = str(task.get("target_physical") or "").strip()
        if tgt and tgt not in tables:
            _add(
                "undeclared_active_table",
                "violation",
                tgt,
                f"现役 ETL [{t_env}/{task.get('domain', '')}] 写入未在清册登记的物理表 {tgt}",
                target_env=t_env,
            )

    # ---------- 4b) 一致性维度跨表类型漂移（来自 matrix.overview） ----------
    try:
        ov = matrix_mod.overview(atlas)
        for inc_dim in (ov.get("inconsistent_dims") or []):
            dim_name = inc_dim.get("dim") or ""
            tg = inc_dim.get("type_groups") or {}
            # 归一化后若仍多于 1 种类型则报漂移
            norm_groups: Dict[str, List[str]] = {}
            for raw_t, tbls in tg.items():
                nt = _norm_type(raw_t) or raw_t
                norm_groups.setdefault(nt, []).extend(tbls)
            if len(norm_groups) > 1:
                _add(
                    "column_type_drift",
                    "warning",
                    f"dim:{dim_name}",
                    f"一致性维度 {dim_name} 跨表类型不一致：{norm_groups}",
                )
    except Exception:
        pass

    # ---------- 可选透传 Tier-1 通用铁律违规（提取 [ENV/...] 归属以精确支持 --env 过滤） ----------
    if include_invariants:
        for inv in (atlas.get("invariants") or []):
            rule = str(inv.get("rule") or "")
            # 避免与前面已归类的 overlay/key_model 重复
            if rule in ("overlay_schema_conflict", "cross_env_key_model_conflict"):
                continue
            ev = str(inv.get("evidence") or "")
            m_env = re.match(r"^\[([A-Za-z0-9_-]+)/", ev)
            inv_env = m_env.group(1) if m_env else ""
            _add(
                rule or "invariant_violation",
                str(inv.get("level") or "violation"),
                str(inv.get("table") or ""),
                ev,
                target_env=inv_env,
            )

    # ---------- 真源 C 存在但本地清册未登记的线上表 ----------
    if online_snapshot:
        for snap_tbl in sorted(online_snapshot.keys()):
            if snap_tbl not in tables:
                _add(
                    "undeclared_active_table",
                    "warning",
                    str(snap_tbl),
                    f"线上快照包含本地清册未登记的表 {snap_tbl}",
                )

    by_kind: Dict[str, int] = {}
    by_level: Dict[str, int] = {}
    for f in findings:
        by_kind[f["kind"]] = by_kind.get(f["kind"], 0) + 1
        by_level[f["level"]] = by_level.get(f["level"], 0) + 1

    return {
        "env": env_norm,
        "summary": {
            "total": len(findings),
            "by_kind": by_kind,
            "by_level": by_level,
        },
        "findings": findings,
        "note": "",
    }


def should_fail(report: Dict[str, Any], fail_on: str = "violation") -> bool:
    """根据 CI 门禁阈值判断是否应返回非零退出码。"""
    threshold = _LEVEL_RANK.get((fail_on or "violation").lower(), 3)
    if threshold <= 0:
        return False
    for f in (report.get("findings") or []):
        if _LEVEL_RANK.get(str(f.get("level", "")).lower(), 0) >= threshold:
            return True
    return False


def format_drift_markdown(report: Dict[str, Any]) -> str:
    """将漂移报告渲染为简洁 Markdown（适用于 PR Comment / 终端可读输出）。"""
    s = report.get("summary") or {}
    lines = [
        f"# dimctx Drift Report (env={report.get('env', 'ALL')})",
        "",
        f"- Total findings: **{s.get('total', 0)}**",
        f"- By level: `{json.dumps(s.get('by_level') or {}, ensure_ascii=False)}`",
        f"- By kind: `{json.dumps(s.get('by_kind') or {}, ensure_ascii=False)}`",
        "",
    ]
    findings = report.get("findings") or []
    if not findings:
        lines.append("No drift detected.")
        return "\n".join(lines) + "\n"
    lines.append("| Level | Kind | Env | Table | Evidence |")
    lines.append("| :--- | :--- | :--- | :--- | :--- |")
    for f in findings:
        ev = str(f.get("evidence", "")).replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {f['level']} | `{f['kind']}` | {f['env']} | `{f['table']}` | {ev} |")
    return "\n".join(lines) + "\n"


def format_drift_sarif(report: Dict[str, Any]) -> Dict[str, Any]:
    """将漂移报告渲染为 SARIF 2.1.0 字典（可直接对接 GitHub Code Scanning / CI）。"""
    findings = report.get("findings") or []
    rules_seen: Dict[str, Dict[str, Any]] = {}
    results: List[Dict[str, Any]] = []
    for f in findings:
        rid = str(f.get("kind") or "drift")
        if rid not in rules_seen:
            rules_seen[rid] = {"id": rid, "name": rid, "shortDescription": {"text": rid}}
        sarif_level = "error" if f.get("level") == "violation" else "warning"
        results.append({
            "ruleId": rid,
            "level": sarif_level,
            "message": {"text": f"[{f.get('env', 'ALL')}] {f.get('table', '')}: {f.get('evidence', '')}"},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": str(f.get("table") or "atlas")},
                }
            }],
        })
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "dimctx",
                    "rules": list(rules_seen.values()),
                }
            },
            "results": results,
        }],
    }
