# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters.overlay_manifest_adapter——多环境/多基地 Overlay 清册适配器。

支持两类输入形态：
  1. MDOP 原生清册：`base_schema_matrix.yaml`（`bases` + `core_tables` + `auxiliary_objects`）
     + 可选 `etl_task_manifest.yaml`（`tasks` 按基地 × 业务域登记现役 ETL 白名单）
  2. 通用多区域数仓清册：`.dimctx/overlays.yaml`（`environments` + `logical_tables` + `active_pipelines`）

核心保证：
  - 彻底消除同名表跨环境静默覆盖：所有环境变体均保留在 `table["overlays"][env]`，并计算 `overlay_diff`；
  - 严格维护物理表 ↔ 对外视图契约绑定（`contract_binding`），防止历史旧表 DDL 劫持同名视图；
  - 仅扫描现役 ETL 白名单，自动检出 Tier-1 通用数仓铁律违规（直写视图、测试库硬编码、键模型冲突等）；
  - 显式豁免数据侧先行列（`forward_compat_cols`，如 `gear`）。
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .. import sql_parser, yaml_lite
from .base import (
    AtlasMeta,
    ContractBinding,
    OverlayVariant,
    file_stat_sig,
    infer_layer,
    make_empty_atlas,
)

_INSERT_TARGET_RE = re.compile(
    r"\bINSERT\s+(?:INTO|OVERWRITE\s+TABLE|OVERWRITE)\s+(?:TABLE\s+)?(?:`?([A-Za-z_][\w]*)`?\.)?`?([A-Za-z_][\w]*)`?",
    re.I,
)
_FROM_JOIN_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+(?:`?([A-Za-z_][\w]*)`?\.)?`?([A-Za-z_][\w]*)`?",
    re.I,
)
_TEST_DB_RE = re.compile(
    r"\b((?:[A-Za-z_][\w]*_test|testdb|dev_[A-Za-z_][\w]*))\s*\.\s*`?([A-Za-z_][\w]*)`?",
    re.I,
)
_CONFLICT_KEY_MODEL_RE = re.compile(r"\b(UNIQUE|DUPLICATE|AGGREGATE|PRIMARY)\b", re.I)
_SQL_COMMENT_OR_STR_RE = re.compile(
    r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|--[^\n]*|/\*.*?\*/",
    re.S,
)


def _strip_sql_comments(sql: str) -> str:
    """剥离 -- 行注释与 /* ... */ 块注释（保留字符串字面量），防止注释中的历史 SQL 触发误报。"""
    def _repl(m: re.Match) -> str:
        tok = m.group(0)
        if tok.startswith(("--", "/*")):
            return " "
        return tok
    return _SQL_COMMENT_OR_STR_RE.sub(_repl, sql)


def _resolve_repo_root(manifest_path: str, explicit_root: str = "") -> str:
    if explicit_root:
        return os.path.abspath(explicit_root)
    cur = os.path.dirname(os.path.abspath(manifest_path))
    for _ in range(5):
        if os.path.isdir(os.path.join(cur, "Database")) or os.path.isdir(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.dirname(os.path.abspath(manifest_path))


def _resolve_path(repo_root: str, rel_or_abs: Optional[str]) -> Optional[str]:
    if not rel_or_abs or not isinstance(rel_or_abs, str):
        return None
    if os.path.isabs(rel_or_abs):
        return rel_or_abs if os.path.exists(rel_or_abs) else None
    cand = os.path.join(repo_root, rel_or_abs)
    return cand if os.path.exists(cand) else None


def _extract_forward_compat_cols(notes: str, explicit_cols: Optional[List[str]] = None) -> List[str]:
    out = [str(c) for c in (explicit_cols or []) if c]
    if notes and "gear" in notes.lower() and "先行" in notes and "gear" not in out:
        out.append("gear")
    return out


class OverlayManifestAdapter:
    adapter_type = "overlay_manifest"

    def __init__(
        self,
        schema_matrix_path: str,
        etl_manifest_path: str = "",
        repo_root: str = "",
        dialect: str = "doris",
        modeling_profile: str = "hybrid_obt",
        layer_mapping: Optional[Dict[str, str]] = None,
    ):
        self.schema_matrix_path = os.path.abspath(schema_matrix_path)
        self.etl_manifest_path = os.path.abspath(etl_manifest_path) if etl_manifest_path else ""
        self.repo_root = _resolve_repo_root(self.schema_matrix_path, repo_root)
        self.dialect = sql_parser.normalize_dialect(dialect or "doris")
        self.modeling_profile = modeling_profile or "hybrid_obt"
        self.layer_mapping = layer_mapping or {}

    def fingerprint(self) -> str:
        parts = [
            f"overlay_manifest|{file_stat_sig(self.schema_matrix_path)}",
            f"d={self.dialect}",
            f"p={self.modeling_profile}",
        ]
        if self.etl_manifest_path:
            parts.append(file_stat_sig(self.etl_manifest_path))
        return "|".join(parts)

    def load(self) -> Dict[str, Any]:
        if not os.path.exists(self.schema_matrix_path):
            meta = AtlasMeta(
                adapter_type=self.adapter_type,
                source_path=self.schema_matrix_path,
                dialect=self.dialect,
                modeling_profile=self.modeling_profile,
                warnings=[f"未找到 Overlay 清册文件: {self.schema_matrix_path}"],
            )
            return make_empty_atlas(meta)

        matrix_doc = yaml_lite.load_yaml_file(self.schema_matrix_path) or {}
        etl_doc = (
            yaml_lite.load_yaml_file(self.etl_manifest_path) or {}
            if (self.etl_manifest_path and os.path.exists(self.etl_manifest_path))
            else {}
        )

        # 兼容 MDOP (bases / core_tables) 与通用格式 (environments / logical_tables)
        raw_envs = matrix_doc.get("bases") or matrix_doc.get("environments") or {}
        env_names = list(raw_envs.keys()) if isinstance(raw_envs, dict) else []

        meta = AtlasMeta(
            adapter_type=self.adapter_type,
            source_path=self.schema_matrix_path,
            dialect=self.dialect,
            modeling_profile=self.modeling_profile,
            environments=env_names,
        )
        atlas = make_empty_atlas(meta)
        atlas["generated_at"] = str(matrix_doc.get("version") or "")
        atlas["environments"] = raw_envs if isinstance(raw_envs, dict) else {}

        core_tables = matrix_doc.get("core_tables") or matrix_doc.get("logical_tables") or {}
        aux_objects = matrix_doc.get("auxiliary_objects") or {}

        contract_views: Dict[str, str] = {}  # view_name -> physical_table
        invariants: List[Dict[str, Any]] = []

        # ---------- Stage 1 & 2: 解析物理表、跨环境 Overlay 变体与视图契约 ----------
        for tbl_name, spec in (core_tables.items() if isinstance(core_tables, dict) else []):
            if not isinstance(spec, dict):
                continue
            view_name = str(spec.get("view") or spec.get("contract_view") or "").strip()
            notes = str(spec.get("notes") or "")
            conflict_note = str(spec.get("conflict_note") or "")
            consumer_exc = spec.get("consumer_exception")
            consumer_exceptions = (
                [str(consumer_exc)] if isinstance(consumer_exc, str) and consumer_exc
                else ([str(x) for x in consumer_exc] if isinstance(consumer_exc, list) else [])
            )
            fwd_cols = _extract_forward_compat_cols(notes, spec.get("forward_compat_cols"))
            binding = ContractBinding(
                contract_view=view_name,
                physical_table=tbl_name,
                forward_compat_cols=fwd_cols,
                consumer_exceptions=consumer_exceptions,
            )

            raw_overlays = spec.get("bases") or spec.get("overlays") or {}
            overlays: Dict[str, OverlayVariant] = {}
            parsed_cols_by_env: Dict[str, Dict[str, Dict[str, Any]]] = {}
            parsed_meta_by_env: Dict[str, Dict[str, Any]] = {}

            for env_id, ov_spec in (raw_overlays.items() if isinstance(raw_overlays, dict) else []):
                if not isinstance(ov_spec, dict):
                    continue
                ddl_rel = ov_spec.get("ddl")
                ddl_abs = _resolve_path(self.repo_root, ddl_rel)
                cols: Dict[str, Dict[str, Any]] = {}
                ddl_meta: Dict[str, Any] = {}
                if ddl_abs:
                    with open(ddl_abs, encoding="utf-8", errors="ignore") as f:
                        ddl_text = f.read()
                    stmt = sql_parser.extract_table_ddl(ddl_text, table=tbl_name, dialect=self.dialect)
                    cols = sql_parser.parse_ddl(stmt, dialect=self.dialect)
                    ddl_meta = sql_parser.parse_ddl_meta(stmt, dialect=self.dialect)
                    if cols:
                        parsed_cols_by_env[env_id] = cols
                        parsed_meta_by_env[env_id] = ddl_meta

                decl_cols = ov_spec.get("cols")
                if ddl_rel and not ddl_abs:
                    ov_status = "missing_ddl_file"
                    meta.warnings.append(f"{tbl_name}[{env_id}]: 清册指向的 DDL 文件不存在: {ddl_rel}")
                else:
                    ov_status = str(ov_spec.get("status") or ("verified_local" if cols else "missing"))
                ov = OverlayVariant(
                    env=env_id,
                    ddl_path=ddl_rel,
                    columns=cols,
                    col_count=len(cols) if cols else (int(decl_cols) if isinstance(decl_cols, int) else None),
                    key_model=str(ov_spec.get("key_model") or ddl_meta.get("model") or ""),
                    key_cols=[str(k) for k in (ov_spec.get("key_cols") or ddl_meta.get("keys") or [])],
                    buckets=ov_spec.get("buckets") if isinstance(ov_spec.get("buckets"), int) else None,
                    status=ov_status,
                    notes=str(ov_spec.get("notes") or ""),
                )
                overlays[env_id] = ov

                # 清册声明列数与实际 DDL 解析列数不一致时告警
                if cols and isinstance(decl_cols, int) and len(cols) != decl_cols:
                    meta.warnings.append(
                        f"{tbl_name}[{env_id}]: 清册声明 {decl_cols} 列，DDL 实测 {len(cols)} 列"
                    )

            # 若各基地均无本地 DDL，尝试 canonical_fallback_ddl（如 mdop_dt_missing_ddl.sql）
            canonical_cols: Dict[str, Dict[str, Any]] = {}
            canonical_meta: Dict[str, Any] = {}
            canonical_env = ""
            if parsed_cols_by_env:
                # 选列数最完整且状态为 verified 的基地作 canonical 基线
                canonical_env = max(
                    parsed_cols_by_env.keys(),
                    key=lambda e: (1 if "verified" in overlays[e].status else 0, len(parsed_cols_by_env[e])),
                )
                canonical_cols = parsed_cols_by_env[canonical_env]
                canonical_meta = parsed_meta_by_env.get(canonical_env) or {}
            else:
                fb_abs = _resolve_path(self.repo_root, spec.get("canonical_fallback_ddl"))
                if fb_abs:
                    with open(fb_abs, encoding="utf-8", errors="ignore") as f:
                        fb_text = f.read()
                    stmt = sql_parser.extract_table_ddl(fb_text, table=tbl_name, dialect=self.dialect)
                    canonical_cols = sql_parser.parse_ddl(stmt, dialect=self.dialect)
                    canonical_meta = sql_parser.parse_ddl_meta(stmt, dialect=self.dialect)
                    canonical_env = "canonical_fallback"

            if not canonical_cols:
                meta.incomplete_tables.append(tbl_name)

            # 计算跨环境差异 overlay_diff
            overlay_diff = self._compute_overlay_diff(
                tbl_name, overlays, parsed_cols_by_env, canonical_env, canonical_cols, conflict_note, fwd_cols
            )
            if overlay_diff.get("key_model_conflict"):
                invariants.append({
                    "rule": "cross_env_key_model_conflict",
                    "level": "violation",
                    "table": tbl_name,
                    "evidence": f"{tbl_name} 存在跨环境/跨源键模型冲突：{overlay_diff['key_model_conflict']}",
                })
            if overlay_diff.get("col_diffs"):
                invariants.append({
                    "rule": "overlay_schema_conflict",
                    "level": "warning",
                    "table": tbl_name,
                    "evidence": f"{tbl_name} 存在跨基地列结构差异：{overlay_diff['col_diffs']}",
                })

            layer = infer_layer(tbl_name, layer_mapping=self.layer_mapping)
            key_model = canonical_meta.get("model") or next(
                (ov.key_model for ov in overlays.values() if ov.key_model), ""
            )
            keys = canonical_meta.get("keys") or next(
                (ov.key_cols for ov in overlays.values() if ov.key_cols), []
            )
            partition = canonical_meta.get("partition") or ""

            atlas["tables"][tbl_name] = {
                "name": tbl_name,
                "db": "mdop",
                "site": canonical_env or "overlay_manifest",
                "file": overlays[canonical_env].ddl_path if canonical_env in overlays else (spec.get("canonical_fallback_ddl") or ""),
                "layer": layer,
                "domain": "",
                "object_type": "TABLE",
                "is_view": False,
                "view_of": "",
                "model": key_model,
                "keys": keys,
                "partition": partition,
                "buckets": [],
                "comment": notes,
                "columns": canonical_cols,
                "schema_source": "overlay_manifest",
                "overlays": {e: ov.to_dict() for e, ov in overlays.items()},
                "overlay_diff": overlay_diff,
                "contract_binding": binding.to_dict(),
            }

            # 注册对外契约视图（严禁被旧表 DDL 劫持）
            if view_name:
                contract_views[view_name.lower()] = tbl_name
                atlas["tables"][view_name] = {
                    "name": view_name,
                    "db": "mdop",
                    "site": "contract_view",
                    "file": self.schema_matrix_path,
                    "layer": "DT 对外视图层",
                    "domain": "",
                    "object_type": "VIEW",
                    "is_view": True,
                    "view_of": tbl_name,
                    "model": "VIEW",
                    "keys": keys,
                    "partition": partition,
                    "buckets": [],
                    "comment": f"对外查询视图契约 → 物理表 {tbl_name}",
                    "columns": dict(canonical_cols),
                    "schema_source": "overlay_manifest_view",
                    "contract_binding": binding.to_dict(),
                }

        # 辅助表 / 运行时临时表登记
        for aux_name, aux_spec in (aux_objects.items() if isinstance(aux_objects, dict) else []):
            if not isinstance(aux_spec, dict) or aux_name in atlas["tables"]:
                continue
            aux_layer_raw = str(aux_spec.get("layer") or "")
            is_temp = aux_layer_raw == "runtime_temp_table"
            ddl_abs = _resolve_path(self.repo_root, aux_spec.get("xm_ddl") or aux_spec.get("cq_ddl") or aux_spec.get("ddl"))
            cols: Dict[str, Dict[str, Any]] = {}
            ddl_meta: Dict[str, Any] = {}
            if ddl_abs:
                with open(ddl_abs, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
                stmt = sql_parser.extract_table_ddl(text, table=aux_name, dialect=self.dialect)
                cols = sql_parser.parse_ddl(stmt, dialect=self.dialect)
                ddl_meta = sql_parser.parse_ddl_meta(stmt, dialect=self.dialect)
            atlas["tables"][aux_name] = {
                "name": aux_name,
                "db": "mdop",
                "site": "auxiliary",
                "file": aux_spec.get("xm_ddl") or aux_spec.get("cq_ddl") or "",
                "layer": "临时/中间表" if is_temp else infer_layer(aux_name, layer_mapping=self.layer_mapping),
                "domain": "",
                "object_type": "TEMP_TABLE" if is_temp else "TABLE",
                "is_view": False,
                "view_of": "",
                "model": ddl_meta.get("model") or "",
                "keys": ddl_meta.get("keys") or [],
                "partition": ddl_meta.get("partition") or "",
                "buckets": [],
                "comment": str(aux_spec.get("notes") or ""),
                "columns": cols,
                "schema_source": "overlay_manifest_aux",
                "runtime_temp": is_temp,
            }

        # ---------- Stage 3: 现役 ETL 白名单静态审计（抓 Tier-1 通用铁律） ----------
        active_tasks, etl_invariants, edges = self._audit_active_etls(etl_doc, contract_views)
        invariants.extend(etl_invariants)

        # 视图契约边：物理表 → 对外视图
        for vname, ptbl in contract_views.items():
            edges.append({"from": ptbl, "to": vname, "methods": ["overlay_contract"]})

        atlas["active_etl_tasks"] = active_tasks
        atlas["invariants"] = invariants
        atlas["lineage"]["table_edges"] = edges
        atlas["lineage"]["clean_edges"] = edges
        atlas["stats"] = {
            "tables": len(atlas["tables"]),
            "environments": len(env_names),
            "active_etl_tasks": len(active_tasks),
            "invariants": len(invariants),
            "edges": len(edges),
            "incomplete": len(meta.incomplete_tables),
        }
        atlas["_meta"] = meta.to_dict()
        return atlas

    def _compute_overlay_diff(
        self,
        tbl_name: str,
        overlays: Dict[str, OverlayVariant],
        parsed_cols_by_env: Dict[str, Dict[str, Dict[str, Any]]],
        canonical_env: str,
        canonical_cols: Dict[str, Dict[str, Any]],
        conflict_note: str,
        fwd_cols: List[str],
    ) -> Dict[str, Any]:
        fwd_set = {c.lower() for c in fwd_cols}
        canon_col_set = {c.lower() for c in canonical_cols.keys()}
        col_diffs: Dict[str, Dict[str, Any]] = {}
        missing_envs: List[str] = []
        conflict_envs: List[str] = []
        key_models: Dict[str, str] = {}

        for env_id, ov in overlays.items():
            if "missing" in ov.status:
                missing_envs.append(env_id)
            if "conflict" in ov.status:
                conflict_envs.append(env_id)
            if ov.key_model:
                key_models[env_id] = ov.key_model.upper()
            if env_id in parsed_cols_by_env and canonical_cols:
                env_cols = {c.lower() for c in parsed_cols_by_env[env_id].keys()}
                missing = sorted((canon_col_set - env_cols) - fwd_set)
                extra = sorted((env_cols - canon_col_set) - fwd_set)
                if missing or extra:
                    col_diffs[env_id] = {"missing_vs_canonical": missing, "extra_vs_canonical": extra}

        km_conflict: Dict[str, str] = {}
        if len(set(key_models.values())) > 1:
            km_conflict = dict(key_models)
        elif conflict_note and len(set(m.upper() for m in _CONFLICT_KEY_MODEL_RE.findall(conflict_note))) > 1:
            found = sorted(set(m.upper() for m in _CONFLICT_KEY_MODEL_RE.findall(conflict_note)))
            km_conflict = {"conflict_note_models": " vs ".join(found)}

        return {
            "canonical_env": canonical_env,
            "col_diffs": col_diffs,
            "key_model_conflict": km_conflict,
            "missing_envs": missing_envs,
            "conflict_envs": conflict_envs,
            "forward_compat_cols": list(fwd_cols),
        }

    def _audit_active_etls(
        self,
        etl_doc: Dict[str, Any],
        contract_views: Dict[str, str],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        tasks_map = etl_doc.get("tasks") or etl_doc.get("active_pipelines") or {}
        active_tasks: List[Dict[str, Any]] = []
        invariants: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []
        seen_inv: Set[Tuple[str, str]] = set()

        def _add_inv(rule: str, table: str, evidence: str, level: str = "violation") -> None:
            key = (rule, evidence)
            if key not in seen_inv:
                seen_inv.add(key)
                invariants.append({"rule": rule, "level": level, "table": table, "evidence": evidence})

        if not isinstance(tasks_map, dict):
            return active_tasks, invariants, edges

        for env_id, domain_map in tasks_map.items():
            if not isinstance(domain_map, dict):
                continue
            for domain, spec in domain_map.items():
                if not isinstance(spec, dict):
                    continue
                raw_active = spec.get("active")
                target_phys = str(spec.get("target_physical") or "").split(".")[-1].strip()
                paths: List[str] = []
                if isinstance(raw_active, str) and raw_active:
                    paths = [raw_active]
                elif isinstance(raw_active, list):
                    paths = [str(p) for p in raw_active if p]

                active_tasks.append({
                    "env": env_id,
                    "domain": domain,
                    "target_physical": target_phys,
                    "engine": str(spec.get("engine") or ""),
                    "active_paths": paths,
                    "migration_status": str(spec.get("migration_status") or ""),
                })

                # 1) 检查清册已登记的已知 P0 gaps（离线也立即可见）
                for g in (spec.get("gaps") or []):
                    gs = str(g)
                    if "直写视图" in gs:
                        _add_inv("etl_writes_view_directly", target_phys, f"[{env_id}/{domain}] {gs}")
                    if "_test" in gs.lower() or "测试库" in gs:
                        _add_inv("test_db_hardcoded", target_phys, f"[{env_id}/{domain}] {gs}")

                # 2) 对本地存在的现役 SQL 文件做实际静态扫描（先剥离注释，防止注释误报）
                seen_edges: Set[Tuple[str, str]] = set()
                for rel_p in paths:
                    abs_p = _resolve_path(self.repo_root, rel_p)
                    if not abs_p or not abs_p.endswith(".sql"):
                        continue
                    with open(abs_p, encoding="utf-8", errors="ignore") as f:
                        sql_text = _strip_sql_comments(f.read())

                    for m in _INSERT_TARGET_RE.finditer(sql_text):
                        dst = (m.group(2) or "").lower()
                        if dst in contract_views:
                            _add_inv(
                                "etl_writes_view_directly",
                                contract_views[dst],
                                f"[{env_id}/{domain}] {rel_p} 直接 INSERT 写入对外视图 {dst}（应写入物理表 {contract_views[dst]}）",
                            )
                    for m in _TEST_DB_RE.finditer(sql_text):
                        _add_inv(
                            "test_db_hardcoded",
                            target_phys,
                            f"[{env_id}/{domain}] {rel_p} 硬编码测试库引用 {m.group(1)}.{m.group(2)}",
                        )
                    if target_phys:
                        for m in _FROM_JOIN_RE.finditer(sql_text):
                            src_tbl = (m.group(2) or "").strip()
                            if not src_tbl or src_tbl.lower() in {"select", "dual", "lateral"} or src_tbl.lower() == target_phys.lower():
                                continue
                            ekey = (src_tbl, target_phys)
                            if ekey not in seen_edges:
                                seen_edges.add(ekey)
                                edges.append({"from": src_tbl, "to": target_phys, "methods": ["active_etl_sql"]})

        return active_tasks, invariants, edges
