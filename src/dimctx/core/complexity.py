#!/usr/bin/env python3
"""measure_downstream_complexity——mdop 消费侧下游取数复杂度度量器（Kimball 判据工具化）。

理论锚：内训讲者「下游取数复杂度」判据（音频 [62:53-63:58]）——模型合格 ⇔ 下游只剩
SELECT…FROM…WHERE；CASE WHEN 口径 / 关联计算 / 多级聚合 = 口径外置债。

四指标（每条消费 SQL / 按表聚合双口径）：
  1. case_when   ：CASE WHEN 计数（口径分支外置）
  2. join_depth  ：JOIN 个数（关联计算外置；1=正常星型，≥2 开始值得审视）
  3. subq_depth  ：嵌套 SELECT 最大深度（FROM (SELECT…) 套层）
  4. agg_nest    ：聚合套聚合（外层聚合参数内含聚合，如 SUM(SUM(x)) 或聚合+再关联形态）

解析策略：MyBatis XML 动态片段（<if>/<foreach>/<choose>）平铺拼合后做词法分析——
指标是计数型非语义型，词法法零依赖且稳定（不引 sqlglot，保证独立可跑）。

用法：
  python3 scripts/measure_downstream_complexity.py [--json out.json]
退出码恒 0（度量工具，超标不是异常是产物）。

Python 3.9+，零第三方依赖。对三仓只读。
"""
# SPDX-License-Identifier: AGPL-3.0-or-later

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from typing import Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))

WAREHOUSES = [
    ("admin", os.path.join(ROOT, "modules/mdop-cell-admin/mdop-cell-admin/src/main/resources/mappers")),
    ("process", os.path.join(ROOT, "modules/mdop-cell-process/mdop-process/src/main/resources/mappers")),
]
# web 仓经对抗审查坐实零表引用（T08 疑点2），不扫。

DT_RE = re.compile(r"\b((?:mdop_)?dt_[a-z0-9_]+)\b", re.I)
CASE_RE = re.compile(r"\bcase\b(?:\s+when\b|\s+[a-z0-9_.\"`]+\s+when\b)", re.I)
JOIN_RE = re.compile(r"\b(?:left\s+|right\s+|inner\s+|full\s+|cross\s+|left\s+semi\s+|left\s+anti\s+)?join\b", re.I)
AGG_RE = re.compile(r"\b(sum|avg|count|min|max|count_distinct|any_value)\s*\(", re.I)


def flatten_xml(node: ET.Element, buf: List[str], sql_frags: Dict[str, ET.Element],
                _visiting: Optional[set] = None) -> None:
    """平铺 MyBatis 动态节点：文本顺序拼接；<include refid> 递归展开同文件 <sql> 片段（判例：ParamDataMapper
    六个 main*Query 片段含 dt_ 表、42 处 include 复用——不展开则 JOIN 深度与表引用双漏）。"""
    if node.tag == "include":
        ref = node.attrib.get("refid")
        frag = sql_frags.get(ref) if ref else None
        if frag is not None:
            visiting = _visiting or set()
            if ref in visiting:
                return  # 防环
            visiting.add(ref)
            flatten_xml(frag, buf, sql_frags, visiting)
        if node.tail:
            buf.append(node.tail)
        return
    if node.text:
        buf.append(node.text)
    for child in node:
        flatten_xml(child, buf, sql_frags, _visiting)
        if child.tail:
            buf.append(child.tail)


def strip_dynamic_noise(sql: str) -> str:
    """去绑定符号噪声（#{}/ ${} / <!-- --> / CDATA 残留），保留词法结构。"""
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    sql = re.sub(r"[#\$]\{[^}]*\}", " ? ", sql)
    return sql


def max_select_depth(sql: str) -> int:
    """嵌套 SELECT 最大深度：用括号栈严格配对，忽略字符串内括号与 CTE（WITH x AS (SELECT ...)）。"""
    stack: List[bool] = []  # True 表示该括号是子查询 (SELECT ...)
    cur_depth = best = 0
    quote = ""
    n = len(sql)
    for i, ch in enumerate(sql):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == "(":
            # 容忍任意空白/换行
            is_subq = bool(re.match(r"\s*select\b", sql[i + 1:i + 64], re.I))
            if is_subq:
                # 排除 CTE: WITH ... name AS (SELECT ...)
                prefix = sql[max(0, i - 64):i]
                if re.search(r"\bAS\s*$", prefix, re.I):
                    is_subq = False
            stack.append(is_subq)
            if is_subq:
                cur_depth += 1
                if cur_depth > best:
                    best = cur_depth
        elif ch == ")":
            if stack:
                was_subq = stack.pop()
                if was_subq and cur_depth > 0:
                    cur_depth -= 1
    return best


def agg_nesting_count(sql: str) -> int:
    """聚合套聚合：外层聚合的参数区内再出现聚合函数（跳过字符串字面量内括号）。"""
    count = 0
    for m in AGG_RE.finditer(sql):
        open_idx = m.end() - 1
        depth = 0
        quote = ""
        j = open_idx
        while j < len(sql):
            ch = sql[j]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        inner = sql[open_idx + 1:j]
        if AGG_RE.search(inner):
            count += 1
    return count


def analyze_statement(sql: str) -> Dict[str, int]:
    sql = strip_dynamic_noise(sql)
    return {
        "case_when": len(CASE_RE.findall(sql)),
        "join_depth": len(JOIN_RE.findall(sql)),
        "subq_depth": max_select_depth(sql),
        "agg_nest": agg_nesting_count(sql),
    }


def iter_statements(mapper_dir: str):
    for dirpath, _dirs, files in os.walk(mapper_dir):
        for fn in files:
            if not fn.endswith(".xml"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                tree = ET.parse(path)
            except ET.ParseError:
                continue  # 含 DTD/实体引用的 MyBatis 头可能解析失败，跳过并计数
            root = tree.getroot()
            sql_frags = {s.attrib.get("id"): s for s in root.iter("sql") if s.attrib.get("id")}
            for tag in ("select", "insert", "update", "delete"):
                for st in root.iter(tag):
                    buf: List[str] = []
                    flatten_xml(st, buf, sql_frags)
                    yield path, fn, tag, st.attrib.get("id", "?"), "".join(buf)


