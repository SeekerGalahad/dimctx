# SPDX-License-Identifier: AGPL-3.0-or-later
"""sql_parser——基于 sqlglot 的统一 SQL AST 解析核（多方言 DDL / VIEW / CTAS / 血缘）。

设计原则：
1. 优先用 sqlglot 解析 AST（支持 30+ 方言）；遇到冷门方言扩展语法时保留轻量正则回退，绝不静默丢表。
2. 完整兼容 Doris 特有语法（UNIQUE/DUPLICATE/AGGREGATE KEY、ENGINE=OLAP、PARTITION BY RANGE）。
3. 支持 Schema-aware 拓扑推导：调用方可维护全局 MappingSchema，边解析边 add_table，自动展开 SELECT *。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.lineage import lineage as sg_lineage
from sqlglot.optimizer.qualify import qualify
from sqlglot.schema import MappingSchema

# 防止 sqlglot 在解析 Doris/SHOW/EXPLAIN 等方言扩展语句时向 MCP stderr 刷屏
logging.getLogger("sqlglot").setLevel(logging.ERROR)

# 常见方言别名归一化到 sqlglot 识别名
_DIALECT_ALIASES = {
    "starrocks": "doris",
    "postgresql": "postgres",
    "pg": "postgres",
    "sparksql": "spark",
    "spark_sql": "spark",
    "hive": "hive",
    "trino": "trino",
    "presto": "presto",
    "mssql": "tsql",
    "sqlserver": "tsql",
    "clickhouse": "clickhouse",
    "duckdb": "duckdb",
    "snowflake": "snowflake",
    "bigquery": "bigquery",
    "redshift": "redshift",
    "mysql": "mysql",
    "doris": "doris",
    "sqlite": "sqlite",
    "oracle": "oracle",
}

_FALLBACK_DIALECTS = ("doris", "mysql", "postgres", "snowflake", "bigquery", "duckdb", "")

_DDL_SKIP = {
    "CREATE", "TABLE", "PRIMARY", "KEY", "UNIQUE", "INDEX", "DUPLICATE",
    "AGGREGATE", "DISTRIBUTED", "PROPERTIES", "PARTITION", "BUCKETS",
    "ENGINE", "COMMENT", "DEFAULT", "NULL", "NOT", "ASYNC", "WRITE",
    "ENABLE", "DYNAMIC", "REPLICATION", "STORAGE", "MEDIUM", "HASH", "RANGE",
    "CONSTRAINT", "FOREIGN", "CHECK", "EXCLUDE", "LIKE",
}

_DDL_MODEL_RE = re.compile(r"\b(UNIQUE|DUPLICATE|AGGREGATE)\s+KEY\s*\(([^)]*)\)", re.I)
_DDL_PK_RE = re.compile(r"\bPRIMARY\s+KEY\s*\(([^)]*)\)", re.I)
_DDL_PARTITION_RE = re.compile(r"\bPARTITION\s+BY\s+(\w+)\s*\(\s*`?([\w,\s`\"]+?)`?\s*\)", re.I)


def normalize_dialect(dialect: str = "") -> str:
    d = (dialect or "").strip().lower()
    return _DIALECT_ALIASES.get(d, d)


def normalize_table_name(name: str, dialect: str = "") -> Tuple[str, str]:
    """将可能带引号/库前缀的表名归一化为 (db, table_name)。

    Snowflake 未加引号标识符默认转大写，但为跨方言与 declaration.yaml 对齐，
    默认统一返回去掉引号后的短表名（保留原始大小写或按需小写化）。
    """
    raw = (name or "").strip()
    if not raw:
        return "", ""
    parts = [p.strip().strip('`"\'[]') for p in raw.split(".") if p.strip()]
    if not parts:
        return "", ""
    tbl = parts[-1]
    db = parts[-2] if len(parts) >= 2 else ""
    d = normalize_dialect(dialect)
    if d in ("snowflake", "oracle") and not ('"' in raw):
        tbl = tbl.lower()
        db = db.lower()
    return db, tbl


def strip_leading_comments(sql: str) -> str:
    s = (sql or "").lstrip()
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


def _preprocess_doris_ddl(sql: str) -> str:
    """清理极少数 sqlglot 尚未覆盖的 Doris/MySQL DDL 子句（保留语义，仅辅助解析）。"""
    return sql


def parse_statements(sql: str, dialect: str = "") -> List[exp.Expression]:
    """容错解析多条 SQL 语句。优先使用指定方言，失败时按常见方言回退。"""
    text = (sql or "").strip()
    if not text:
        return []
    d = normalize_dialect(dialect)
    candidates = [d] + [fb for fb in _FALLBACK_DIALECTS if fb != d]
    for cand in candidates:
        try:
            parsed = sqlglot.parse(text, read=cand or None)
            stmts = [s for s in parsed if s is not None]
            if stmts:
                return stmts
        except ParseError:
            continue
        except Exception:
            continue
    return []


def extract_table_ddl(ddl: str, table: str = "", dialect: str = "") -> str:
    """从可能含多条 CREATE TABLE/VIEW 的脚本中精确切出目标表对应的单条语句。"""
    cleaned = strip_leading_comments(ddl)
    if not table:
        return cleaned
    target_l = table.strip().strip('`"').lower()

    # 优先走正则切分保留原始文本（对 Doris 扩展子句如 UNIQUE KEY / PROPERTIES 最保真）
    stmt_re = re.compile(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+|EXTERNAL\s+)?(?:VIEW|TABLE)\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?(?:[`\"\w]+\s*\.\s*)*[`\"]?([A-Za-z_][\w]*)[`\"]?",
        re.I,
    )
    matches = list(stmt_re.finditer(cleaned))
    if len(matches) > 1:
        for idx, m in enumerate(matches):
            if m.group(1).lower() == target_l:
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
                return cleaned[m.start():end].strip()

    # 兜底用 AST 匹配（处理带复杂注释或换行修饰符的语句）
    stmts = parse_statements(cleaned, dialect=dialect)
    if len(stmts) > 1:
        for st in stmts:
            if isinstance(st, exp.Create):
                this_tbl = st.this.this if isinstance(st.this, exp.Schema) else st.this
                if isinstance(this_tbl, exp.Table) and this_tbl.name.lower() == target_l:
                    return st.sql(dialect=normalize_dialect(dialect) or None)
    return cleaned


def _split_top(body: str) -> List[str]:
    """按不在括号/引号内的逗号切分列定义（回退解析器用）。"""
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


def _extract_comment_from_coldef(col_def: exp.ColumnDef) -> str:
    for constraint in col_def.args.get("constraints") or []:
        kind = constraint.args.get("kind")
        if isinstance(kind, exp.CommentColumnConstraint):
            val = kind.this
            if val is not None:
                return val.name if hasattr(val, "name") else str(val).strip("'\"")
    return ""


def _extract_table_comment(create_expr: exp.Create) -> str:
    props = create_expr.args.get("properties")
    if not props:
        return ""
    for prop in props.expressions:
        if isinstance(prop, exp.SchemaCommentProperty):
            val = prop.this
            return val.name if hasattr(val, "name") else str(val).strip("'\"")
    return ""


def _extract_ddl_meta_regex(ddl: str) -> Dict[str, Any]:
    """从 DDL 原文提取 Doris 键模型/键列/分区（与历史口径 100% 一致）。"""
    m = _DDL_MODEL_RE.search(ddl)
    if m:
        model, keys = m.group(1).upper(), m.group(2)
    else:
        pk = _DDL_PK_RE.search(ddl)
        if not (pk and re.search(r"ENGINE\s*=\s*OLAP", ddl, re.I)):
            # 普通数仓若只有 PARTITION BY，也记录分区
            part = _DDL_PARTITION_RE.search(ddl)
            if part:
                return {"model": "", "keys": [], "partition": f"{part.group(1).upper()}({part.group(2).strip()})"}
            return {}
        model, keys = "PRIMARY", pk.group(1)
    part = _DDL_PARTITION_RE.search(ddl)
    return {
        "model": model,
        "keys": [k.strip().strip('`"') for k in keys.split(",") if k.strip()],
        "partition": f"({part.group(2).strip()})" if part else "",
    }


def _extract_ast_keys(create_expr: exp.Create, ddl_text: str) -> Tuple[str, List[str]]:
    """结合正则（Doris 特有）与 AST 提取键模型与主键列。"""
    reg = _extract_ddl_meta_regex(ddl_text)
    if reg.get("keys"):
        return reg.get("model", ""), reg["keys"]
    keys: List[str] = []
    schema = create_expr.this
    if isinstance(schema, exp.Schema):
        for item in schema.expressions:
            if isinstance(item, exp.PrimaryKey):
                for col in item.expressions:
                    cname = col.name if hasattr(col, "name") else str(col).strip('`"')
                    if cname:
                        keys.append(cname)
            elif isinstance(item, exp.ColumnDef):
                for c in item.args.get("constraints") or []:
                    if isinstance(c.args.get("kind"), exp.PrimaryKeyColumnConstraint):
                        keys.append(item.name)
    return reg.get("model", ""), keys


def _extract_select_columns(
    select_expr: exp.Expression,
    mapping_schema: Optional[MappingSchema] = None,
    dialect: str = "",
) -> Tuple[Dict[str, Dict[str, str]], List[str]]:
    """从 SELECT / UNION 查询提取输出列清单与上游依赖表。

    若提供 mapping_schema，优先尝试 sqlglot qualify 展开 SELECT * 并继承上游列类型。
    """
    deps = extract_table_deps(select_expr)
    cols: Dict[str, Dict[str, str]] = {}
    target_expr = select_expr

    if mapping_schema is not None and not mapping_schema.empty:
        try:
            qualified = qualify(
                select_expr.copy(),
                schema=mapping_schema,
                dialect=normalize_dialect(dialect) or None,
                validate_qualify_columns=False,
                isolate_tables=False,
            )
            target_expr = qualified
        except Exception:
            target_expr = select_expr

    # 取最外层 SELECT（若是 UNION，取左侧分支的投影列）
    root_sel = target_expr
    while isinstance(root_sel, exp.Union):
        root_sel = root_sel.this
    if isinstance(root_sel, exp.Subquery):
        root_sel = root_sel.this

    if isinstance(root_sel, exp.Select):
        for proj in root_sel.expressions:
            if isinstance(proj, exp.Star):
                # 无 schema 或 qualify 未展开时，尝试从单上游表直取列
                if mapping_schema is not None and len(deps) == 1:
                    col_names = mapping_schema.column_names(deps[0])
                    for cn in col_names:
                        if cn and cn != "*":
                            ctype = str(mapping_schema.get_column_type(deps[0], cn) or "unknown")
                            cols[cn] = {"type": ctype, "comment": ""}
                continue
            alias = proj.alias_or_name
            if not alias or alias == "*":
                continue
            inferred_type = "unknown"
            # 1) 显式 CAST(... AS TYPE)
            inner = proj.this if isinstance(proj, exp.Alias) else proj
            if isinstance(inner, exp.Cast) and inner.to is not None:
                inferred_type = inner.to.sql(dialect=normalize_dialect(dialect) or None)
            elif isinstance(inner, exp.Column) and mapping_schema is not None:
                # 2) 从 MappingSchema 查上游列类型
                tbl_ref = inner.table or (deps[0] if len(deps) == 1 else "")
                if tbl_ref:
                    try:
                        ct = mapping_schema.get_column_type(tbl_ref, inner.name)
                        if ct and str(ct).upper() != "UNKNOWN":
                            inferred_type = str(ct)
                    except Exception:
                        pass
            cols[alias] = {"type": inferred_type, "comment": ""}

    return cols, deps


def extract_table_deps(expr: exp.Expression) -> List[str]:
    """提取 SQL 表达式引用的所有真实上游表（排除 CTE 别名）。"""
    ctes = {cte.alias_or_name.lower() for cte in expr.find_all(exp.CTE) if cte.alias_or_name}
    deps: List[str] = []
    seen = set()
    for tbl in expr.find_all(exp.Table):
        name = tbl.name
        if not name or name.lower() in ctes:
            continue
        key = name.lower()
        if key not in seen:
            seen.add(key)
            deps.append(name)
    return deps


def _parse_ddl_regex_fallback(ddl: str) -> Dict[str, Dict[str, str]]:
    """当 sqlglot 无法解析极特殊方言 DDL 时的保底正则解析器。"""
    ddl_clean = strip_leading_comments(ddl)
    if re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\b", ddl_clean, re.I):
        cols: Dict[str, Dict[str, str]] = {}
        hdr = re.match(
            r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?VIEW\s+(?:[`\"\w]+\.)?[`\"]?([A-Za-z_][\w]*)[`\"]?\s*\((.*?)\)\s+AS\b",
            ddl_clean,
            re.S | re.I,
        )
        if hdr:
            for item in _split_top(hdr.group(2)):
                cname = item.strip().strip('`"').split()[0] if item.strip() else ""
                if cname and cname.upper() not in _DDL_SKIP:
                    cols[cname] = {"type": "unknown", "comment": ""}
            if cols:
                return cols
        sel = re.search(r"\bAS\s+SELECT\s+(.*?)\bFROM\b", ddl_clean, re.S | re.I)
        if sel:
            for expr in _split_top(sel.group(1)):
                e = expr.strip()
                if not e or e == "*" or e.endswith(".*"):
                    continue
                as_m = re.search(r"\bAS\s+[`\"]?([A-Za-z_][\w]*)[`\"]?\s*$", e, re.I)
                cname = as_m.group(1) if as_m else re.split(r"\s+", e)[-1].strip('`"').split(".")[-1]
                if re.match(r"^[A-Za-z_][\w]*$", cname) and cname.upper() not in _DDL_SKIP:
                    cols[cname] = {"type": "unknown", "comment": ""}
        return cols

    cols = {}
    body = ddl_clean
    hdr_m = re.search(
        r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+|EXTERNAL\s+)?TABLE\b",
        ddl_clean,
        re.I,
    )
    if hdr_m:
        start_paren = ddl_clean.find("(", hdr_m.end())
        if start_paren != -1:
            depth, quote, end_paren = 0, "", -1
            for idx in range(start_paren, len(ddl_clean)):
                ch = ddl_clean[idx]
                if quote:
                    if ch == quote:
                        quote = ""
                elif ch in "'\"":
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        end_paren = idx
                        break
            if end_paren != -1:
                body = ddl_clean[start_paren + 1:end_paren]
    for item in _split_top(body):
        mm = re.match(r"^\s*`?([A-Za-z_][\w]*)`?\s+([A-Za-z]+(?:\s+varying)?(?:\s*\([\d,\s]+\))?)", item)
        if not mm:
            continue
        name, typ = mm.group(1), mm.group(2)
        if name.upper() in _DDL_SKIP or name.upper().startswith(("PRIMARY", "UNIQUE", "INDEX", "KEY")):
            continue
        cols[name] = {"type": typ, "comment": ""}
    return cols


def parse_create_statement(
    stmt: exp.Create,
    raw_sql: str = "",
    mapping_schema: Optional[MappingSchema] = None,
    dialect: str = "",
) -> Optional[Dict[str, Any]]:
    """将单条 sqlglot Create AST 转为标准表条目（兼容 Atlas IR）。"""
    kind = (stmt.args.get("kind") or "").upper()
    if kind not in ("TABLE", "VIEW", "TEMPORARY TABLE", "MATERIALIZED VIEW", "EXTERNAL TABLE"):
        return None

    is_view = "VIEW" in kind
    schema_node = stmt.this
    tbl_node = schema_node.this if isinstance(schema_node, exp.Schema) else schema_node
    if not isinstance(tbl_node, exp.Table):
        return None

    db = tbl_node.db or ""
    name = tbl_node.name
    if not name:
        return None
    d = normalize_dialect(dialect)
    if d in ("snowflake", "oracle") and not getattr(tbl_node.this, "quoted", False):
        name = name.lower()
        db = db.lower()

    columns: Dict[str, Dict[str, str]] = {}
    deps: List[str] = []
    view_of = ""
    schema_source = "ddl_ast"

    # 1) 显式列清单（CREATE TABLE (...) 或 CREATE VIEW v(a, b) AS ...）
    if isinstance(schema_node, exp.Schema):
        for col_expr in schema_node.expressions:
            if isinstance(col_expr, exp.ColumnDef):
                cname = col_expr.name
                ctype = col_expr.kind.sql(dialect=d or None) if col_expr.kind else "unknown"
                if cname and cname.upper() not in _DDL_SKIP:
                    columns[cname] = {
                        "type": ctype,
                        "comment": _extract_comment_from_coldef(col_expr),
                    }
            elif is_view and isinstance(col_expr, (exp.Identifier, exp.Column)):
                cname = col_expr.name
                if cname:
                    columns[cname] = {"type": "unknown", "comment": ""}

    # 2) VIEW 或 CTAS（CREATE TABLE ... AS SELECT ...）
    query_expr = stmt.expression
    if query_expr is not None:
        sel_cols, deps = _extract_select_columns(query_expr, mapping_schema=mapping_schema, dialect=dialect)
        if not columns and sel_cols:
            columns = sel_cols
            schema_source = "inferred"
        elif columns and sel_cols:
            # 视图显式列清单但缺类型时，按位置补齐类型
            sel_types = [v.get("type", "unknown") for v in sel_cols.values()]
            for idx, cname in enumerate(columns):
                if columns[cname]["type"] == "unknown" and idx < len(sel_types):
                    columns[cname]["type"] = sel_types[idx]
        if is_view and len(deps) == 1:
            view_of = deps[0]

    ddl_text = raw_sql or stmt.sql(dialect=d or None)
    model, keys = _extract_ast_keys(stmt, ddl_text)
    reg_meta = _extract_ddl_meta_regex(ddl_text)
    partition = reg_meta.get("partition", "")

    return {
        "name": name,
        "db": db,
        "object_type": "VIEW" if is_view else "TABLE",
        "is_view": is_view,
        "view_of": view_of,
        "model": "VIEW" if is_view else model,
        "keys": keys,
        "partition": partition,
        "comment": _extract_table_comment(stmt),
        "columns": columns,
        "deps": deps,
        "schema_source": schema_source,
    }


def parse_create_fallback(raw_sql: str, dialect: str = "") -> Optional[Dict[str, Any]]:
    """当 sqlglot 将带方言扩展的 CREATE TABLE/VIEW 降级为 Command 或解析失败时的保底提取器。"""
    cleaned = strip_leading_comments(raw_sql)
    m = re.match(
        r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+|EXTERNAL\s+|MATERIALIZED\s+)?(VIEW|TABLE)\s+"
        r"(?:IF\s+NOT\s+EXISTS\s+)?((?:[`\"\w]+\s*\.\s*)*[`\"]?[A-Za-z_][\w]*[`\"]?)",
        cleaned,
        re.I,
    )
    if not m:
        return None
    is_view = m.group(1).upper() == "VIEW"
    db, name = normalize_table_name(m.group(2), dialect=dialect)
    if not name:
        return None
    cols = _parse_ddl_regex_fallback(cleaned)
    reg_meta = _extract_ddl_meta_regex(cleaned)
    deps: List[str] = []
    view_of = ""
    if is_view:
        for dm in re.finditer(r"\b(?:FROM|JOIN)\s+((?:[`\"\w]+\.)*[`\"]?[A-Za-z_][\w]*[`\"]?)", cleaned, re.I):
            _, dep_name = normalize_table_name(dm.group(1), dialect=dialect)
            if dep_name and dep_name.lower() != name.lower() and dep_name not in deps:
                deps.append(dep_name)
        if len(deps) == 1:
            view_of = deps[0]
    return {
        "name": name,
        "db": db,
        "object_type": "VIEW" if is_view else "TABLE",
        "is_view": is_view,
        "view_of": view_of,
        "model": "VIEW" if is_view else reg_meta.get("model", ""),
        "keys": reg_meta.get("keys", []),
        "partition": reg_meta.get("partition", ""),
        "comment": "",
        "columns": cols,
        "deps": deps,
        "schema_source": "ddl_fallback",
    }


def split_create_statements_regex(sql_text: str) -> List[str]:
    """当整文件无法由 sqlglot 切分时，按 CREATE TABLE/VIEW 起始位置切分保底语句。"""
    stmt_re = re.compile(
        r"(?:^|\n)\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+|TEMP\s+|EXTERNAL\s+|MATERIALIZED\s+)?(?:VIEW|TABLE)\b",
        re.I,
    )
    matches = list(stmt_re.finditer(sql_text))
    if not matches:
        return []
    out: List[str] = []
    for idx, m in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(sql_text)
        seg = sql_text[m.start():end].strip()
        if seg:
            out.append(seg)
    return out


def parse_ddl(ddl: str, dialect: str = "", mapping_schema: Optional[MappingSchema] = None) -> Dict[str, Dict[str, str]]:
    """解析单条 CREATE TABLE / CREATE VIEW 的列定义（优先 AST，失败回退正则）。"""
    cleaned = strip_leading_comments(ddl)
    if not cleaned:
        return {}
    stmts = parse_statements(cleaned, dialect=dialect)
    for st in stmts:
        if isinstance(st, exp.Create):
            parsed = parse_create_statement(st, raw_sql=cleaned, mapping_schema=mapping_schema, dialect=dialect)
            if parsed and parsed.get("columns"):
                return parsed["columns"]
    return _parse_ddl_regex_fallback(cleaned)


def parse_ddl_meta(ddl: str, dialect: str = "") -> Dict[str, Any]:
    """从 CREATE TABLE/VIEW 文本提取键模型、主键列、分区、是否视图等元数据。"""
    cleaned = strip_leading_comments(ddl)
    if not cleaned:
        return {}
    reg = _extract_ddl_meta_regex(cleaned)
    is_view = bool(re.match(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\b", cleaned, re.I))
    meta: Dict[str, Any] = dict(reg)
    if is_view:
        meta["is_view"] = True
        stmts = parse_statements(cleaned, dialect=dialect)
        for st in stmts:
            if isinstance(st, exp.Create):
                parsed = parse_create_statement(st, raw_sql=cleaned, dialect=dialect)
                if parsed and parsed.get("view_of"):
                    meta["view_of"] = parsed["view_of"]
                break
    return meta


def build_mapping_schema(tables: Dict[str, Dict[str, Any]], dialect: str = "") -> MappingSchema:
    """将 Atlas IR 的 tables 字典转为 sqlglot MappingSchema。"""
    d = normalize_dialect(dialect) or None
    ms = MappingSchema(dialect=d)
    for name, info in tables.items():
        cols = (info or {}).get("columns") or {}
        if not cols:
            continue
        col_map = {c: (m.get("type") or "VARCHAR") for c, m in cols.items()}
        try:
            ms.add_table(name, col_map, dialect=d)
            db = (info or {}).get("db") or ""
            if db:
                ms.add_table(f"{db}.{name}", col_map, dialect=d)
        except Exception:
            continue
    return ms


def extract_column_lineage(
    sql: str,
    mapping_schema: MappingSchema,
    dialect: str = "",
) -> List[Dict[str, str]]:
    """按需计算单条查询的列级血缘边 [{source_table, source_column, target_column}]。"""
    d = normalize_dialect(dialect) or None
    try:
        nodes = sg_lineage(None, sql, schema=mapping_schema, dialect=d)
    except Exception:
        return []
    edges: List[Dict[str, str]] = []
    if not isinstance(nodes, dict):
        return edges
    for out_col, root in nodes.items():
        stack = [root]
        visited = set()
        while stack:
            cur = stack.pop()
            if id(cur) in visited:
                continue
            visited.add(id(cur))
            if not cur.downstream and isinstance(cur.source, exp.Table):
                src_tbl = cur.source.name
                src_col = cur.name.split(".")[-1]
                if src_tbl and src_col:
                    edges.append({
                        "source_table": src_tbl,
                        "source_column": src_col,
                        "target_column": out_col,
                    })
            else:
                stack.extend(cur.downstream)
    return edges
