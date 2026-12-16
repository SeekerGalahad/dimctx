# SPDX-License-Identifier: AGPL-3.0-or-later
"""core.measure_sql——多方言 A/B/C 值域画像 SQL 生成器（Phase 2 / dimctx 0.8.0）。

从已归档的 bus-matrix-workbench/measure_sql.py 收编并完成 4 项工程加固：
  1. 彻底摆脱手工符号 YAML，直接从 Atlas IR 共享维度与物理表列生成；
  2. 修复 C 法硬编码 batch_no 的缺陷：采用三级回落（显式 join_key > 两表公共业务键交集 > 优雅跳过）；
  3. 增强 B 法：覆盖 VARCHAR(N) 宽度利用率、DECIMAL/INT 边界与负值探测、null_ratio / empty_str_ratio；
  4. 经 sqlglot 多方言转译（doris / duckdb / snowflake / bigquery / postgres / clickhouse）并自带解析自检。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import sqlglot

from . import matrix as matrix_mod, sql_parser

SUPPORTED_DIALECTS = ("doris", "duckdb", "snowflake", "bigquery", "postgres", "clickhouse")

_VARCHAR_LEN_RE = re.compile(r"(?:var)?char\s*\(\s*(\d+)\s*\)", re.I)
_NUMERIC_TYPE_RE = re.compile(r"\b(int|bigint|smallint|tinyint|decimal|numeric|float|double|number)\b", re.I)
_STRING_TYPE_RE = re.compile(r"\b(varchar|char|string|text|nvarchar)\b", re.I)
_SURROGATE_OR_TIME_RE = re.compile(
    r"^(?:id|pk|rowid|etl_time|ptime|created_at|updated_at|create_time|update_time|_loaded_at)$|"
    r"_(?:time|at|date|timestamp)$",
    re.I,
)
_PREFERRED_JOIN_KEYS = (
    "batch_no",
    "product_batch_no",
    "order_id",
    "customer_id",
    "work_order_no",
    "work_order_id",
    "cell_barcode",
    "material_code",
    "lot_code",
)


def _norm_target_dialect(dialect: str) -> str:
    d = (dialect or "doris").strip().lower()
    alias = {
        "postgresql": "postgres",
        "pg": "postgres",
        "starrocks": "doris",
        "mysql": "doris",
    }
    d = alias.get(d, d)
    return d if d in SUPPORTED_DIALECTS else "doris"


def _transpile_and_verify(sql: str, target_dialect: str) -> Tuple[str, bool, str]:
    """用 sqlglot 转译至目标方言并执行语法自检。"""
    read_d = "mysql"
    write_d = "mysql" if target_dialect == "doris" else target_dialect
    try:
        out = sqlglot.transpile(sql, read=read_d, write=write_d, pretty=True)[0]
        # 自检：目标方言下可无报错 parse 回 AST
        parsed = sqlglot.parse_one(out, read=write_d)
        return out, (parsed is not None), ""
    except Exception as exc:
        return sql, False, str(exc)


def _pick_common_join_key(
    tbl_a: Dict[str, Any],
    tbl_b: Dict[str, Any],
    explicit_join_key: str = "",
    exclude_cols: Tuple[str, ...] = (),
) -> Tuple[Optional[str], str]:
    """C 法三级回落选择两表公共业务连接键（自动排除待比对维度列本身）。返回 (join_key | None, reason)。"""
    cols_a = {c.lower(): c for c in (tbl_a.get("columns") or {}).keys()}
    cols_b = {c.lower(): c for c in (tbl_b.get("columns") or {}).keys()}
    excl = {c.lower() for c in exclude_cols if c}

    # 1) 用户显式指定
    if explicit_join_key:
        ek = explicit_join_key.strip().lower()
        if ek in cols_a and ek in cols_b:
            return cols_a[ek], "explicit_join_key"
        return None, f"显式指定的 join_key={explicit_join_key} 不在两表公共列中"

    common_low = (set(cols_a.keys()) & set(cols_b.keys())) - excl
    if not common_low:
        return None, "两表除待比对列外无公共业务连接键"

    # 2) 优先匹配两表声明的 keys / grain 公共业务键（剔除代理 id 与纯时间戳）
    keys_a = {str(k).lower() for k in (tbl_a.get("keys") or [])}
    keys_b = {str(k).lower() for k in (tbl_b.get("keys") or [])}
    common_keys = [k for k in sorted(keys_a & keys_b) if k in common_low and not _SURROGATE_OR_TIME_RE.search(k)]

    for pref in _PREFERRED_JOIN_KEYS:
        if pref in common_keys:
            return cols_a[pref], "common_declared_key_preferred"
    if common_keys:
        return cols_a[common_keys[0]], "common_declared_key"

    # 2b) 在所有公共列中按优先业务键词表匹配
    for pref in _PREFERRED_JOIN_KEYS:
        if pref in common_low:
            return cols_a[pref], "common_preferred_business_key"

    # 2c) 匹配 *_id / *_code / *_no 公共业务键
    biz_cands = [
        k for k in sorted(common_low)
        if re.search(r"_(?:id|code|no|key)$", k) and not _SURROGATE_OR_TIME_RE.search(k)
    ]
    if biz_cands:
        return cols_a[biz_cands[0]], "common_business_key_suffix"

    # 3) 优雅跳过
    return None, "两表无公共业务连接键（已剔除代理 id 与纯时间戳列）"


def generate_abc_profile_sql(
    atlas: Optional[Dict[str, Any]],
    *,
    tables: Optional[List[str]] = None,
    dims: Optional[List[str]] = None,
    dialect: str = "doris",
    join_key: str = "",
    sample_limit: int = 100,
) -> Dict[str, Any]:
    """基于 Atlas IR 生成多方言 A/B/C 三法值域画像只读 SQL。"""
    target_d = _norm_target_dialect(dialect)
    if not atlas:
        return {
            "dialect": target_d,
            "sqlglot_verified": True,
            "queries": [],
            "skipped": [],
            "sql": "",
            "note": "图谱未配置（设置 DIMCTX_ATLAS 或 DIMCTX_MANIFEST）",
        }

    all_tables: Dict[str, Dict[str, Any]] = atlas.get("tables") or {}
    rows, dim_cols, grid = matrix_mod.build_grid(atlas)

    tbl_filter = {t.strip() for t in (tables or []) if t and t.strip()}
    dim_filter = {d.strip().lower() for d in (dims or []) if d and d.strip()}

    if tbl_filter:
        rows = [r for r in rows if r in tbl_filter]
        # 允许用户显式传入未在 dt_rows 中的物理表
        for t in sorted(tbl_filter):
            if t in all_tables and t not in rows and not (all_tables[t] or {}).get("is_view"):
                rows.append(t)

    queries: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    all_verified = True

    # ---------- 收集跨表共享维度实现 ----------
    shared_dims: Dict[str, List[Tuple[str, str, str]]] = {}  # dim -> [(table, col, type)]
    for dc in dim_cols:
        if dc == "时间锚":
            continue
        if dim_filter and dc.lower() not in dim_filter:
            continue
        impls: List[Tuple[str, str, str]] = []
        for r in rows:
            cell = (grid.get(r) or {}).get(dc)
            if cell:
                impls.append((r, cell[1], cell[0]))
        if impls:
            shared_dims[dc] = impls

    # ---------- Method A: 跨表值域基数与重合度（共享维度 ≥2 张表） ----------
    for dc, impls in sorted(shared_dims.items()):
        if len(impls) < 2:
            continue
        base_tbl, base_col, _ = impls[0]
        for other_tbl, other_col, _ in impls[1:]:
            raw_sql = (
                f"SELECT '{dc}' AS dim_concept, '{base_tbl}' AS left_table, '{other_tbl}' AS right_table, "
                f"COUNT(DISTINCT a.{base_col}) AS left_distinct, "
                f"COUNT(DISTINCT b.{other_col}) AS matched_distinct, "
                f"COUNT(DISTINCT CASE WHEN b.{other_col} IS NULL THEN a.{base_col} END) AS left_orphan_distinct "
                f"FROM (SELECT DISTINCT {base_col} FROM {base_tbl} WHERE {base_col} IS NOT NULL) a "
                f"LEFT JOIN (SELECT DISTINCT {other_col} FROM {other_tbl} WHERE {other_col} IS NOT NULL) b "
                f"ON CAST(a.{base_col} AS VARCHAR) = CAST(b.{other_col} AS VARCHAR)"
            )
            transpiled, ok, err = _transpile_and_verify(raw_sql, target_d)
            all_verified = all_verified and ok
            queries.append({
                "method": "A_domain_overlap",
                "dim": dc,
                "tables": [base_tbl, other_tbl],
                "columns": [base_col, other_col],
                "sql": transpiled,
                "sqlglot_verified": ok,
                "error": err,
            })

    # ---------- Method B: 类型宽度、数值边界、空值率与空串率 ----------
    seen_b: set = set()
    for dc, impls in sorted(shared_dims.items()):
        for tbl, col, raw_type in impls:
            if (tbl, col) in seen_b:
                continue
            seen_b.add((tbl, col))
            t_str = str(raw_type or "")
            m_vc = _VARCHAR_LEN_RE.search(t_str)
            is_num = bool(_NUMERIC_TYPE_RE.search(t_str))
            is_str = bool(m_vc or _STRING_TYPE_RE.search(t_str))

            selects = [
                f"'{tbl}' AS table_name",
                f"'{col}' AS column_name",
                f"'{t_str}' AS declared_type",
                "COUNT(*) AS total_rows",
                f"COUNT(DISTINCT {col}) AS distinct_cnt",
                f"SUM(CASE WHEN {col} IS NULL THEN 1 ELSE 0 END) * 1.0 / NULLIF(COUNT(*), 0) AS null_ratio",
            ]
            if is_str:
                selects.append(
                    f"SUM(CASE WHEN {col} IS NOT NULL AND TRIM(CAST({col} AS VARCHAR)) = '' THEN 1 ELSE 0 END) * 1.0 "
                    f"/ NULLIF(COUNT(*), 0) AS empty_str_ratio"
                )
                selects.append(f"MAX(LENGTH(CAST({col} AS VARCHAR))) AS max_str_len")
                if m_vc:
                    decl_len = int(m_vc.group(1))
                    if decl_len > 0:
                        selects.append(f"MAX(LENGTH(CAST({col} AS VARCHAR))) * 1.0 / {decl_len} AS width_util_ratio")
            elif is_num:
                selects.append(f"MIN({col}) AS min_val")
                selects.append(f"MAX({col}) AS max_val")
                selects.append(f"SUM(CASE WHEN {col} < 0 THEN 1 ELSE 0 END) AS negative_cnt")

            raw_sql = f"SELECT {', '.join(selects)} FROM {tbl}"
            transpiled, ok, err = _transpile_and_verify(raw_sql, target_d)
            all_verified = all_verified and ok
            queries.append({
                "method": "B_type_and_null_profile",
                "dim": dc,
                "tables": [tbl],
                "columns": [col],
                "sql": transpiled,
                "sqlglot_verified": ok,
                "error": err,
            })

    # ---------- Method C: 跨表内容一致性抽样（三级回落公共业务键，绝不硬编码 batch_no） ----------
    for dc, impls in sorted(shared_dims.items()):
        if len(impls) < 2:
            continue
        pairs: List[Tuple[Tuple[str, str, str], Tuple[str, str, str]]] = []
        if len(impls) <= 6:
            for i in range(len(impls)):
                for j in range(i + 1, len(impls)):
                    pairs.append((impls[i], impls[j]))
        else:
            for other in impls[1:]:
                pairs.append((impls[0], other))
        for (base_tbl, base_col, _), (other_tbl, other_col, _) in pairs:
            jk, reason = _pick_common_join_key(
                all_tables.get(base_tbl) or {},
                all_tables.get(other_tbl) or {},
                explicit_join_key=join_key,
                exclude_cols=(base_col, other_col),
            )
            if not jk:
                skipped.append({
                    "method": "C_content_consistency",
                    "dim": dc,
                    "tables": [base_tbl, other_tbl],
                    "reason": reason,
                })
                continue
            raw_sql = (
                f"SELECT a.{jk} AS join_key, "
                f"CAST(a.{base_col} AS VARCHAR) AS left_val, "
                f"CAST(b.{other_col} AS VARCHAR) AS right_val "
                f"FROM {base_tbl} a "
                f"INNER JOIN {other_tbl} b ON a.{jk} = b.{jk} "
                f"WHERE COALESCE(CAST(a.{base_col} AS VARCHAR), '<NULL>') <> "
                f"COALESCE(CAST(b.{other_col} AS VARCHAR), '<NULL>') "
                f"LIMIT {int(sample_limit)}"
            )
            transpiled, ok, err = _transpile_and_verify(raw_sql, target_d)
            all_verified = all_verified and ok
            queries.append({
                "method": "C_content_consistency",
                "dim": dc,
                "tables": [base_tbl, other_tbl],
                "columns": [base_col, other_col],
                "join_key": jk,
                "join_key_source": reason,
                "sql": transpiled,
                "sqlglot_verified": ok,
                "error": err,
            })

    # 拼装完整可读 SQL 脚本
    blocks: List[str] = [
        f"-- dimctx ABC Value-Domain Profile SQL (dialect={target_d})",
        f"-- queries={len(queries)}, skipped_method_c={len(skipped)}, sqlglot_verified={all_verified}",
        "",
    ]
    for q in queries:
        hdr = f"-- [{q['method']}] dim={q['dim']} tables={','.join(q['tables'])}"
        if q.get("join_key"):
            hdr += f" join_key={q['join_key']} ({q.get('join_key_source', '')})"
        blocks.append(hdr)
        blocks.append(q["sql"].rstrip(";") + ";")
        blocks.append("")
    for sk in skipped:
        blocks.append(
            f"-- [SKIP {sk['method']}] dim={sk['dim']} {' vs '.join(sk['tables'])}: {sk['reason']}"
        )

    return {
        "dialect": target_d,
        "sqlglot_verified": all_verified,
        "query_count": len(queries),
        "skipped_count": len(skipped),
        "queries": queries,
        "skipped": skipped,
        "sql": "\n".join(blocks).strip() + "\n",
        "note": "" if queries else "当前筛选条件下未找到可画像的共享维度列。",
    }
