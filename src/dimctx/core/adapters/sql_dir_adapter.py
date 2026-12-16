# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters.sql_dir_adapter——通用 .sql 目录两阶段自动建图适配器。

两阶段扫描策略（避免受文件字典序影响）：
  Pass 1：递归扫描 *.sql，解析全部物理 CREATE TABLE 语句，建立全局 MappingSchema（同名多文件记录 variants）。
  Pass 2：对 CREATE VIEW 与 CTAS（CREATE TABLE ... AS SELECT）做拓扑排序，依次解析并回填 MappingSchema，
          自动展开 SELECT *、识别 view_of 物理委托，并构建表级血缘边。
"""

from __future__ import annotations

import fnmatch
import os
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlglot import exp

from .. import sql_parser
from .base import AtlasMeta, infer_layer, make_empty_atlas

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".dimctx", "target", "build", "dist", ".idea", ".gradle",
}


def _should_exclude(rel_path: str, exclude_globs: List[str]) -> bool:
    norm = rel_path.replace("\\", "/")
    for pat in exclude_globs:
        if fnmatch.fnmatch(norm, pat) or fnmatch.fnmatch(os.path.basename(norm), pat):
            return True
    return False


def iter_sql_files(
    root_dir: str,
    include_globs: Optional[List[str]] = None,
    exclude_globs: Optional[List[str]] = None,
) -> List[str]:
    """收集目录下所有待扫描的 .sql 文件（有序返回）。"""
    root = os.path.abspath(root_dir)
    if os.path.isfile(root) and root.lower().endswith(".sql"):
        return [root]
    if not os.path.isdir(root):
        return []
    inc = include_globs or []
    exc = exclude_globs or []
    files: List[str] = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in sorted(dns) if d not in DEFAULT_EXCLUDE_DIRS and not d.startswith(".")]
        for fn in sorted(fns):
            if not fn.lower().endswith(".sql"):
                continue
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            if exc and _should_exclude(rel, exc):
                continue
            if inc and not any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(fn, p) for p in inc):
                continue
            files.append(full)
    return files


def _topo_order_deferred(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """对延迟解析的 VIEW / CTAS 按上游依赖做拓扑排序。"""
    by_name: Dict[str, List[int]] = {}
    for idx, it in enumerate(items):
        by_name.setdefault(it["name"].lower(), []).append(idx)

    indeg = [0] * len(items)
    children: Dict[int, List[int]] = {i: [] for i in range(len(items))}
    for idx, it in enumerate(items):
        for dep in it.get("deps") or []:
            for pidx in by_name.get(dep.lower()) or []:
                if pidx != idx:
                    indeg[idx] += 1
                    children[pidx].append(idx)

    q = deque(i for i, d in enumerate(indeg) if d == 0)
    order: List[int] = []
    while q:
        cur = q.popleft()
        order.append(cur)
        for ch in children[cur]:
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)
    if len(order) < len(items):
        seen = set(order)
        order.extend(i for i in range(len(items)) if i not in seen)
    return [items[i] for i in order]


class SqlDirAdapter:
    adapter_type = "sql_dir"

    def __init__(
        self,
        root_dir: str,
        dialect: str = "",
        include_globs: Optional[List[str]] = None,
        exclude_globs: Optional[List[str]] = None,
        layer_mapping: Optional[Dict[str, str]] = None,
    ):
        self.root_dir = os.path.abspath(root_dir)
        self.dialect = sql_parser.normalize_dialect(dialect)
        self.include_globs = include_globs or []
        self.exclude_globs = exclude_globs or []
        self.layer_mapping = layer_mapping or {}

    def fingerprint(self) -> str:
        files = iter_sql_files(self.root_dir, self.include_globs, self.exclude_globs)
        sig_parts = [f"sql_dir|{self.root_dir}|d={self.dialect}|n={len(files)}"]
        for fp in files:
            try:
                st = os.stat(fp)
                rel = os.path.relpath(fp, self.root_dir)
                sig_parts.append(f"{rel}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                continue
        return "|".join(sig_parts)

    def _register_physical_table(self, atlas: Dict[str, Any], parsed: Dict[str, Any], rel: str) -> None:
        tname = parsed["name"]
        layer = infer_layer(tname, rel_path=rel, schema=parsed.get("db", ""), layer_mapping=self.layer_mapping)
        entry = {
            "name": tname,
            "db": parsed.get("db", ""),
            "site": "sql_dir",
            "file": rel,
            "layer": layer,
            "domain": "",
            "object_type": "TABLE",
            "is_view": False,
            "view_of": "",
            "model": parsed.get("model", ""),
            "keys": parsed.get("keys", []),
            "partition": parsed.get("partition", ""),
            "buckets": [],
            "comment": parsed.get("comment", ""),
            "columns": parsed.get("columns", {}),
            "schema_source": parsed.get("schema_source", "ddl_ast"),
            "variants": [],
        }
        if tname in atlas["tables"]:
            existing = atlas["tables"][tname]
            existing.setdefault("variants", []).append({
                "file": rel,
                "ncols": len(entry["columns"]),
                "is_view": False,
            })
            if len(entry["columns"]) > len(existing.get("columns") or {}):
                entry["variants"] = existing["variants"]
                atlas["tables"][tname] = entry
        else:
            entry["variants"].append({"file": rel, "ncols": len(entry["columns"]), "is_view": False})
            atlas["tables"][tname] = entry

    def load(self) -> Dict[str, Any]:
        meta = AtlasMeta(
            adapter_type=self.adapter_type,
            source_path=self.root_dir,
            dialect=self.dialect,
            catalog_loaded=False,
        )
        atlas = make_empty_atlas(meta)
        files = iter_sql_files(self.root_dir, self.include_globs, self.exclude_globs)
        if not files:
            meta.warnings.append(f"目录下未发现 .sql 文件: {self.root_dir}")
            atlas["_meta"] = meta.to_dict()
            return atlas

        deferred_views_or_ctas: List[Dict[str, Any]] = []
        raw_edges: List[Tuple[str, str, str]] = []  # (src, dst, method)

        # Pass 1：物理 CREATE TABLE（有显式列定义的优先落地）
        for fp in files:
            rel = os.path.relpath(fp, self.root_dir).replace("\\", "/") if os.path.isdir(self.root_dir) else os.path.basename(fp)
            try:
                with open(fp, encoding="utf-8", errors="ignore") as f:
                    sql_text = f.read()
            except OSError:
                continue
            stmts = sql_parser.parse_statements(sql_text, dialect=self.dialect)
            if not stmts:
                for seg in sql_parser.split_create_statements_regex(sql_text):
                    fb = sql_parser.parse_create_fallback(seg, dialect=self.dialect)
                    if not fb or not fb.get("name"):
                        continue
                    if fb.get("is_view"):
                        deferred_views_or_ctas.append({
                            "name": fb["name"],
                            "stmt": None,
                            "fallback": fb,
                            "rel": rel,
                            "raw_sql": seg,
                            "deps": fb.get("deps") or [],
                        })
                    else:
                        self._register_physical_table(atlas, fb, rel)
                continue

            for st in stmts:
                if isinstance(st, exp.Command):
                    cmd_sql = st.sql(dialect=self.dialect or None)
                    fb = sql_parser.parse_create_fallback(cmd_sql, dialect=self.dialect)
                    if fb and fb.get("name"):
                        if fb.get("is_view"):
                            deferred_views_or_ctas.append({
                                "name": fb["name"],
                                "stmt": None,
                                "fallback": fb,
                                "rel": rel,
                                "raw_sql": cmd_sql,
                                "deps": fb.get("deps") or [],
                            })
                        else:
                            self._register_physical_table(atlas, fb, rel)
                    continue

                if isinstance(st, exp.Create):
                    kind = (st.args.get("kind") or "").upper()
                    is_view = "VIEW" in kind
                    has_query = st.expression is not None
                    if is_view or has_query:
                        schema_node = st.this
                        tbl_node = schema_node.this if isinstance(schema_node, exp.Schema) else schema_node
                        if isinstance(tbl_node, exp.Table) and tbl_node.name:
                            _, tname = sql_parser.normalize_table_name(tbl_node.name, dialect=self.dialect)
                            deps = sql_parser.extract_table_deps(st.expression) if st.expression is not None else []
                            deferred_views_or_ctas.append({
                                "name": tname,
                                "stmt": st,
                                "fallback": None,
                                "rel": rel,
                                "raw_sql": st.sql(dialect=self.dialect or None),
                                "deps": deps,
                            })
                        continue

                    parsed = sql_parser.parse_create_statement(st, raw_sql=sql_text, dialect=self.dialect)
                    if not parsed or not parsed.get("name"):
                        continue
                    self._register_physical_table(atlas, parsed, rel)

                elif isinstance(st, exp.Insert):
                    target = st.this.this if isinstance(st.this, exp.Schema) else st.this
                    if isinstance(target, exp.Table) and target.name and st.expression is not None:
                        _, dst = sql_parser.normalize_table_name(target.name, dialect=self.dialect)
                        for src in sql_parser.extract_table_deps(st.expression):
                            _, src_n = sql_parser.normalize_table_name(src, dialect=self.dialect)
                            if src_n and dst and src_n != dst:
                                raw_edges.append((src_n, dst, "sqlglot"))

        # Pass 2：按拓扑序解析 VIEW 与 CTAS，动态扩充 MappingSchema
        mapping_schema = sql_parser.build_mapping_schema(atlas["tables"], dialect=self.dialect)
        for item in _topo_order_deferred(deferred_views_or_ctas):
            if item.get("stmt") is not None:
                parsed = sql_parser.parse_create_statement(
                    item["stmt"],
                    raw_sql=item["raw_sql"],
                    mapping_schema=mapping_schema,
                    dialect=self.dialect,
                )
            else:
                parsed = item.get("fallback")
            if not parsed or not parsed.get("name"):
                continue
            tname = parsed["name"]
            rel = item["rel"]
            cols = parsed.get("columns") or {}
            if not cols and parsed.get("is_view") and parsed.get("view_of"):
                base_entry = atlas["tables"].get(parsed["view_of"])
                if base_entry and base_entry.get("columns"):
                    cols = dict(base_entry["columns"])
            if not cols:
                meta.incomplete_tables.append(tname)
            layer = infer_layer(tname, rel_path=rel, schema=parsed.get("db", ""), layer_mapping=self.layer_mapping)
            entry = {
                "name": tname,
                "db": parsed.get("db", ""),
                "site": "sql_dir",
                "file": rel,
                "layer": layer,
                "domain": "",
                "object_type": parsed.get("object_type", "VIEW"),
                "is_view": bool(parsed.get("is_view")),
                "view_of": parsed.get("view_of", ""),
                "model": parsed.get("model", "VIEW" if parsed.get("is_view") else ""),
                "keys": parsed.get("keys", []),
                "partition": parsed.get("partition", ""),
                "buckets": [],
                "comment": parsed.get("comment", ""),
                "columns": cols,
                "schema_source": parsed.get("schema_source", "inferred"),
                "variants": [{"file": rel, "ncols": len(cols), "is_view": bool(parsed.get("is_view"))}],
            }
            if tname not in atlas["tables"] or not (atlas["tables"][tname].get("columns")):
                atlas["tables"][tname] = entry
            if cols:
                col_map = {c: (m.get("type") or "VARCHAR") for c, m in cols.items()}
                try:
                    mapping_schema.add_table(tname, col_map, dialect=self.dialect or None)
                except Exception:
                    pass
            method = "view" if entry["is_view"] else "sqlglot"
            for dep in parsed.get("deps") or []:
                _, dep_n = sql_parser.normalize_table_name(dep, dialect=self.dialect)
                if dep_n and dep_n != tname:
                    raw_edges.append((dep_n, tname, method))

        # 汇总去重表级边
        edge_map: Dict[Tuple[str, str], Set[str]] = {}
        for s, t, m in raw_edges:
            edge_map.setdefault((s, t), set()).add(m)
        edges = [
            {"from": s, "to": t, "methods": sorted(ms)}
            for (s, t), ms in sorted(edge_map.items())
        ]
        atlas["lineage"]["table_edges"] = edges
        atlas["lineage"]["clean_edges"] = edges
        atlas["stats"] = {
            "files": len(files),
            "tables": len(atlas["tables"]),
            "edges": len(edges),
            "incomplete": len(meta.incomplete_tables),
        }
        atlas["_meta"] = meta.to_dict()
        return atlas
