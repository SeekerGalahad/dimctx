# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters.dbt_adapter——dbt manifest.json + 可选 catalog.json 零数据库建图适配器。

合并优先级：
  L1 catalog.json（物理列序与精确数据类型）
  L2 manifest.json（schema.yml 声明列、data_type、description、unique 测试主键、parent_map 血缘）
  L3 sqlglot 拓扑序推导（对 compiled_code 做 Schema-aware 解析并逐层回填 MappingSchema）

若节点既无 catalog 也无 compiled_code（例如仅执行了 dbt parse 而未 compile），绝不硬塞未渲染 Jinja
给 sqlglot，而是显式标记 schema_source="needs_compile" 并记入 incomplete_tables。
"""

from __future__ import annotations

import json
import os
import re
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlglot import exp
from sqlglot.schema import MappingSchema

from .. import sql_parser
from .base import AtlasMeta, file_stat_sig, infer_layer, make_empty_atlas

try:
    import orjson as _orjson
except ImportError:
    _orjson = None

_JINJA_RE = re.compile(r"\{\{|\{%")


def _load_json(path: str) -> Dict[str, Any]:
    if _orjson is not None:
        with open(path, "rb") as f:
            return _orjson.loads(f.read())
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def resolve_dbt_paths(target: str) -> Tuple[Optional[str], Optional[str]]:
    """从工程目录 / target 目录 / manifest.json 路径解析 (manifest_path, catalog_path)。"""
    p = os.path.abspath(target)
    if os.path.isfile(p) and os.path.basename(p) == "manifest.json":
        manifest_path = p
        cat = os.path.join(os.path.dirname(p), "catalog.json")
        return manifest_path, (cat if os.path.isfile(cat) else None)
    if os.path.isdir(p):
        for cand in (os.path.join(p, "manifest.json"), os.path.join(p, "target", "manifest.json")):
            if os.path.isfile(cand):
                cat = os.path.join(os.path.dirname(cand), "catalog.json")
                return cand, (cat if os.path.isfile(cat) else None)
    return None, None


def _topo_sort_uids(uids: Set[str], parent_map: Dict[str, List[str]]) -> List[str]:
    """按上游优先的拓扑序排列模型 uid；有环时保底附加剩余节点。"""
    indeg: Dict[str, int] = {u: 0 for u in uids}
    children: Dict[str, List[str]] = {u: [] for u in uids}
    for u in uids:
        for p in parent_map.get(u) or []:
            if p in uids and p != u:
                indeg[u] += 1
                children[p].append(u)
    q = deque(sorted(u for u, d in indeg.items() if d == 0))
    order: List[str] = []
    while q:
        cur = q.popleft()
        order.append(cur)
        for ch in sorted(children.get(cur) or []):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(order) < len(uids):
        seen = set(order)
        order.extend(sorted(u for u in uids if u not in seen))
    return order


def _extract_unique_keys(manifest: Dict[str, Any]) -> Dict[str, List[str]]:
    """从 manifest.nodes 的 test 节点提取 unique / unique_combination_of_columns 主键先验。"""
    keys_by_uid: Dict[str, List[str]] = {}
    for node in (manifest.get("nodes") or {}).values():
        if not isinstance(node, dict) or node.get("resource_type") != "test":
            continue
        tmeta = node.get("test_metadata") or {}
        tname = (tmeta.get("name") or "").lower()
        deps = (node.get("depends_on") or {}).get("nodes") or []
        if not deps:
            continue
        target_uid = deps[0]
        if tname == "unique":
            col = node.get("column_name") or (tmeta.get("kwargs") or {}).get("column_name") or ""
            col = str(col).strip().strip('`"')
            if col:
                lst = keys_by_uid.setdefault(target_uid, [])
                if col not in lst:
                    lst.append(col)
        elif tname in ("unique_combination_of_columns", "dbt_utils.unique_combination_of_columns"):
            cols = (tmeta.get("kwargs") or {}).get("combination_of_columns") or []
            if isinstance(cols, list):
                lst = keys_by_uid.setdefault(target_uid, [])
                for c in cols:
                    cs = str(c).strip().strip('`"')
                    if cs and cs not in lst:
                        lst.append(cs)
    return keys_by_uid


def _catalog_columns(cat_entry: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """从 catalog.json 条目按物理 index 顺序提取列定义。"""
    if not isinstance(cat_entry, dict):
        return {}
    raw_cols = cat_entry.get("columns") or {}
    if not isinstance(raw_cols, dict):
        return {}
    ordered = sorted(
        raw_cols.items(),
        key=lambda kv: (kv[1].get("index", 999999) if isinstance(kv[1], dict) else 999999, kv[0]),
    )
    out: Dict[str, Dict[str, str]] = {}
    for cname, cinfo in ordered:
        if not isinstance(cinfo, dict):
            continue
        col_name = cinfo.get("name") or cname
        out[col_name] = {
            "type": str(cinfo.get("type") or "unknown"),
            "comment": str(cinfo.get("comment") or ""),
        }
    return out


class DbtAdapter:
    adapter_type = "dbt"

    def __init__(
        self,
        target: str,
        dialect: str = "",
        layer_mapping: Optional[Dict[str, str]] = None,
    ):
        self.target = os.path.abspath(target)
        self.manifest_path, self.catalog_path = resolve_dbt_paths(self.target)
        self.dialect = dialect
        self.layer_mapping = layer_mapping or {}

    def fingerprint(self) -> str:
        parts = [f"dbt|{file_stat_sig(self.manifest_path or self.target)}"]
        if self.catalog_path:
            parts.append(file_stat_sig(self.catalog_path))
        if self.dialect:
            parts.append(f"d={self.dialect}")
        return "|".join(parts)

    def load(self) -> Dict[str, Any]:
        if not self.manifest_path or not os.path.exists(self.manifest_path):
            meta = AtlasMeta(
                adapter_type=self.adapter_type,
                source_path=self.target,
                dialect=self.dialect,
                warnings=[f"未找到 dbt manifest.json: {self.target}"],
            )
            return make_empty_atlas(meta)

        manifest = _load_json(self.manifest_path)
        catalog = _load_json(self.catalog_path) if (self.catalog_path and os.path.exists(self.catalog_path)) else None

        detected_dialect = self.dialect or (manifest.get("metadata") or {}).get("adapter_type") or ""
        norm_dialect = sql_parser.normalize_dialect(detected_dialect)

        meta = AtlasMeta(
            adapter_type=self.adapter_type,
            source_path=self.manifest_path,
            dialect=norm_dialect,
            catalog_loaded=bool(catalog),
        )
        atlas = make_empty_atlas(meta)
        atlas["generated_at"] = str((manifest.get("metadata") or {}).get("generated_at") or "")

        cat_nodes = (catalog or {}).get("nodes") or {}
        cat_sources = (catalog or {}).get("sources") or {}
        parent_map: Dict[str, List[str]] = manifest.get("parent_map") or {}
        if not parent_map:
            parent_map = {
                uid: list(((node.get("depends_on") or {}).get("nodes") or []))
                for uid, node in (manifest.get("nodes") or {}).items()
                if isinstance(node, dict)
            }
        keys_by_uid = _extract_unique_keys(manifest)

        # 收集所有纳入图谱的 uid（model / seed / snapshot / source；排除 ephemeral）
        entries: Dict[str, Dict[str, Any]] = {}
        ephemeral_uids: Set[str] = set()
        for uid, node in (manifest.get("nodes") or {}).items():
            if not isinstance(node, dict):
                continue
            rtype = node.get("resource_type")
            if rtype not in ("model", "seed", "snapshot"):
                continue
            mat = ((node.get("config") or {}).get("materialized") or "").lower()
            if rtype == "model" and mat == "ephemeral":
                ephemeral_uids.add(uid)
                continue
            entries[uid] = node

        for uid, src in (manifest.get("sources") or {}).items():
            if isinstance(src, dict):
                entries[uid] = src

        # 拓扑序遍历，边解析边更新 MappingSchema
        mapping_schema = MappingSchema(dialect=norm_dialect or None)
        uid_to_table_name: Dict[str, str] = {}
        ordered_uids = _topo_sort_uids(set(entries.keys()), parent_map)

        for uid in ordered_uids:
            node = entries[uid]
            rtype = node.get("resource_type") or "model"
            raw_name = node.get("alias") or node.get("identifier") or node.get("name") or ""
            if not raw_name:
                continue
            schema_name = node.get("schema") or ""
            db_name = node.get("database") or schema_name
            _, tbl_name = sql_parser.normalize_table_name(raw_name, dialect=norm_dialect)
            if not tbl_name:
                continue
            uid_to_table_name[uid] = tbl_name

            # L1: catalog.json
            cat_entry = cat_sources.get(uid) if rtype == "source" else cat_nodes.get(uid)
            cols = _catalog_columns(cat_entry)
            schema_source = "catalog" if cols else ""

            # L2: manifest.json schema.yml columns 补充（或作为主来源）
            m_cols = node.get("columns") or {}
            if isinstance(m_cols, dict) and m_cols:
                if not cols:
                    schema_source = "manifest"
                for cname, cinfo in m_cols.items():
                    if not isinstance(cinfo, dict):
                        continue
                    if cname not in cols:
                        cols[cname] = {
                            "type": str(cinfo.get("data_type") or "unknown"),
                            "comment": str(cinfo.get("description") or ""),
                        }
                    else:
                        if not cols[cname].get("comment") and cinfo.get("description"):
                            cols[cname]["comment"] = str(cinfo["description"])
                        if cols[cname].get("type") in ("", "unknown") and cinfo.get("data_type"):
                            cols[cname]["type"] = str(cinfo["data_type"])

            # L3: compiled_code SQLGlot 拓扑推导
            compiled = (node.get("compiled_code") or node.get("compiled_sql") or "").strip()
            raw_code = (node.get("raw_code") or node.get("raw_sql") or "").strip()
            lang = (node.get("language") or "sql").lower()
            if not cols and rtype == "model":
                if lang == "python":
                    schema_source = "incomplete"
                    meta.incomplete_tables.append(tbl_name)
                    meta.warnings.append(f"{tbl_name}: Python 模型不支持静态列推导")
                elif compiled and not _JINJA_RE.search(compiled):
                    stmts = sql_parser.parse_statements(compiled, dialect=norm_dialect)
                    for st in stmts:
                        sel_cols, _ = sql_parser._extract_select_columns(
                            st, mapping_schema=mapping_schema, dialect=norm_dialect
                        )
                        if sel_cols:
                            cols = sel_cols
                            schema_source = "inferred"
                            break
                    if not cols:
                        schema_source = "incomplete"
                        meta.incomplete_tables.append(tbl_name)
                elif raw_code and _JINJA_RE.search(raw_code):
                    schema_source = "needs_compile"
                    meta.incomplete_tables.append(tbl_name)
                else:
                    schema_source = "incomplete"
                    meta.incomplete_tables.append(tbl_name)

            # 将已解析列注册回 MappingSchema 供下游模型展开 SELECT *
            if cols:
                col_map = {c: (m.get("type") or "VARCHAR") for c, m in cols.items()}
                try:
                    mapping_schema.add_table(tbl_name, col_map, dialect=norm_dialect or None)
                    if schema_name:
                        mapping_schema.add_table(f"{schema_name}.{tbl_name}", col_map, dialect=norm_dialect or None)
                except Exception:
                    pass

            mat = ((node.get("config") or {}).get("materialized") or "").lower()
            is_view = (rtype == "model" and mat == "view")
            rel_path = node.get("original_file_path") or node.get("path") or ""
            layer = infer_layer(
                tbl_name,
                rel_path=rel_path,
                schema=schema_name,
                resource_type=rtype,
                layer_mapping=self.layer_mapping,
            )

            # 提取 dbt Mesh 元数据（Model Contracts / Versions / Access / Group / Deprecation）
            node_cfg = node.get("config") or {}
            contract_cfg = node_cfg.get("contract") or {}
            dbt_mesh = {
                "contract_enforced": bool(contract_cfg.get("enforced")) if isinstance(contract_cfg, dict) else False,
                "access": str(node.get("access") or node_cfg.get("access") or ""),
                "group": str(node.get("group") or node_cfg.get("group") or ""),
                "version": node.get("version"),
                "latest_version": node.get("latest_version"),
                "deprecation_date": str(node.get("deprecation_date") or ""),
                "is_deprecated": bool(node.get("deprecation_date")),
            }

            # 计算上游非 ephemeral 依赖，用于视图 view_of 推导
            real_parents = [
                uid_to_table_name[p]
                for p in (parent_map.get(uid) or [])
                if p in uid_to_table_name
            ]
            view_of = real_parents[0] if (is_view and len(real_parents) == 1) else ""

            atlas["tables"][tbl_name] = {
                "name": tbl_name,
                "db": schema_name or db_name,
                "site": "dbt",
                "file": rel_path,
                "layer": layer,
                "domain": dbt_mesh["group"],
                "object_type": "VIEW" if is_view else "TABLE",
                "is_view": is_view,
                "view_of": view_of,
                "model": "VIEW" if is_view else (mat.upper() if mat else rtype.upper()),
                "keys": keys_by_uid.get(uid, []),
                "partition": "",
                "buckets": [],
                "comment": str(node.get("description") or ""),
                "columns": cols,
                "schema_source": schema_source or "manifest",
                "dbt_unique_id": uid,
                "dbt_mesh": dbt_mesh,
            }

        # 构建表级血缘边（同时透传 ephemeral 节点的上下游）
        def _resolve_parents(uid: str, seen: Optional[Set[str]] = None) -> List[str]:
            seen = seen or set()
            out: List[str] = []
            for p in parent_map.get(uid) or []:
                if p in seen:
                    continue
                seen.add(p)
                if p in uid_to_table_name:
                    out.append(uid_to_table_name[p])
                elif p in ephemeral_uids:
                    out.extend(_resolve_parents(p, seen))
            return out

        edges: List[Dict[str, Any]] = []
        seen_edges: Set[Tuple[str, str]] = set()
        invariants: List[Dict[str, Any]] = []
        for uid, dst in uid_to_table_name.items():
            for src in _resolve_parents(uid):
                if src == dst or (src, dst) in seen_edges:
                    continue
                seen_edges.add((src, dst))
                edges.append({"from": src, "to": dst, "methods": ["sqlglot", "dbt_ref"]})
                src_mesh = (atlas["tables"].get(src) or {}).get("dbt_mesh") or {}
                dst_mesh = (atlas["tables"].get(dst) or {}).get("dbt_mesh") or {}
                if src_mesh.get("is_deprecated") and not dst_mesh.get("is_deprecated"):
                    invariants.append({
                        "rule": "deprecated_dependency",
                        "level": "warning",
                        "table": dst,
                        "evidence": f"活跃模型 {dst} 依赖已标记废弃的上游模型 {src}（deprecation_date={src_mesh.get('deprecation_date')}）",
                    })

        atlas["invariants"] = invariants
        atlas["lineage"]["table_edges"] = edges
        atlas["lineage"]["clean_edges"] = edges
        atlas["stats"] = {
            "tables": len(atlas["tables"]),
            "edges": len(edges),
            "incomplete": len(meta.incomplete_tables),
            "invariants": len(invariants),
        }
        atlas["_meta"] = meta.to_dict()
        return atlas
