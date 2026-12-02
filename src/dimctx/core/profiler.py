#!/usr/bin/env python3
"""profiler——C13 M0：表画像（列名语义分类）。

为 D1-D5 探测器提供统一的列语义视图。刻意**不读** layer/keys 字段——
那是 evalset 真值源，探测器只能看列名/类型/DDL 特征（盲测纪律，01 文档 §三）。
"""
# SPDX-License-Identifier: AGPL-3.0-or-later

import json
import os
import re
from typing import Any, Dict, List, Optional

# 列语义词表（94 契约扫描+U06 三套表示判例的经验词表，可随研读线增补）
#
# 次序即优先级，首个命中即返回。度量排在批次之前是有意的（0.3.2 修）：
# 批次的模式是 `.*batch.*`（含子串），度量的模式是词尾后缀（qty/value/count…）。
# 若批次在前，`batch_qty`、`batch_count` 会被判成批次列，事实表就会少掉度量证据，
# 进而被报「无度量列」、角色置信度塌到 0.12。两者同时命中时，词尾度量后缀是更强的语义。
# 度量仍保留类型消歧（varchar 的 *_value 多为编码，降为 code），所以这里不会误吞业务键。
_PATTERNS = [
    ("time", re.compile(r"^(ptime|.*_time|.*_at|.*date|.*_dt)$", re.I)),
    ("measure", re.compile(r"^(?:.*_(?:qty|quantity|value|amount|count|cnt|ct|num)|qty|quantity|value|amount|count|cnt|ct|num|.*(?:数量|金额|值))$", re.I)),
    ("batch", re.compile(r"^(.*batch.*|.*lot_no|.*批.*|inspection_lot_no)$", re.I)),
    ("desc", re.compile(r"^.*(name|desc|remark|comment|说明|名称|备注)$", re.I)),
    ("flag", re.compile(r"^(is_.+|has_.+|.*_flag|.*status|.*_type|.*result)$", re.I)),
    # system/stationTypeN 入 code（M1-r5 判例：origin_system=来源系统标识；stationType1..10=十槽工位编码）
    ("code", re.compile(r"^(?:.*(?:code|_id|_no|key|编码|编号|system)|stationtype\d+)$", re.I)),
]

NUMERIC_TYPES = ("int", "decimal", "double", "float", "bigint", "tinyint", "smallint", "largeint")


def classify_column(name: str, col_type: str = "") -> str:
    """列名→语义类别；无匹配返回 'other'。type 用于消歧（如 *_value 若为 varchar 多为文本）。"""
    n = (name or "").strip()
    for sem, pat in _PATTERNS:
        if pat.match(n):
            # 消歧：measure 语义但类型非数值 → 降为 code（如 param_value 若是 varchar 存编码）
            if sem == "measure" and col_type and not col_type.lower().startswith(NUMERIC_TYPES):
                return "code"
            return sem
    return "other"


def profile_table(name: str, columns: Dict[str, Dict[str, Any]],
                  partition: Optional[str] = None) -> Dict[str, Any]:
    """单表画像。columns={列名: {type, comment}}（图谱 tables[].columns 形态）。"""
    sem_counts: Dict[str, List[str]] = {}
    numeric_cols: List[str] = []
    for col, meta in columns.items():
        sem = classify_column(col, (meta or {}).get("type", ""))
        sem_counts.setdefault(sem, []).append(col)
        if ((meta or {}).get("type", "") or "").lower().startswith(NUMERIC_TYPES):
            numeric_cols.append(col)
    n = max(len(columns), 1)
    return {
        "table": name,
        "n_cols": len(columns),
        "semantic": {k: v for k, v in sem_counts.items()},
        "measure_cols": sem_counts.get("measure", []),
        "time_cols": sem_counts.get("time", []),
        "batch_cols": sem_counts.get("batch", []),
        "code_cols": sem_counts.get("code", []),
        "desc_cols": sem_counts.get("desc", []),
        "flag_cols": sem_counts.get("flag", []),
        "numeric_ratio": round(len(numeric_cols) / n, 3),
        "desc_ratio": round(len(sem_counts.get("desc", [])) / n, 3),
        "measure_ratio": round(len(sem_counts.get("measure", [])) / n, 3),
        # 列声明序（DDL 特征，非 keys 真值）——D2 前导键列前缀识别用（M1-r7）
        "columns_order": list(columns.keys()),
        "partition": partition or "",
    }


def load_atlas(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def profile_atlas(atlas_path: str) -> List[Dict[str, Any]]:
    """全图谱画像（不含未注册表）。"""
    doc = load_atlas(atlas_path)
    out = []
    for name, t in doc.get("tables", {}).items():
        out.append(profile_table(name, t.get("columns", {}), t.get("partition", "")))
    return out
