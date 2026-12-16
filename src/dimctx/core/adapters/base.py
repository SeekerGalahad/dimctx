# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters.base——统一图谱内部表示（Atlas IR）协议与归一化工具。"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol


@dataclass
class AtlasMeta:
    """图谱来源与健康度元信息（透出给 project_summary 与 corpus_status）。"""
    adapter_type: str = "none"       # legacy_json | dbt | sql_dir | none
    source_path: str = ""
    dialect: str = ""
    catalog_loaded: bool = False
    incomplete_tables: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "adapter_type": self.adapter_type,
            "source_path": self.source_path,
            "dialect": self.dialect,
            "catalog_loaded": self.catalog_loaded,
            "incomplete_tables_count": len(self.incomplete_tables),
            "incomplete_tables": self.incomplete_tables[:20],
            "warnings": self.warnings[:20],
        }


class AtlasAdapter(Protocol):
    """所有元数据适配器的统一协议。"""

    adapter_type: str

    def fingerprint(self) -> str:
        """返回用于内存/磁盘缓存校验的稳定指纹。"""
        ...

    def load(self) -> Dict[str, Any]:
        """构建并返回标准 Atlas IR 字典。"""
        ...


def make_empty_atlas(meta: AtlasMeta) -> Dict[str, Any]:
    return {
        "generated_at": "",
        "root": meta.source_path,
        "stats": {},
        "tables": {},
        "families": {},
        "lineage": {
            "edge_stats": {},
            "table_edges": [],
            "clean_edges": [],
            "column_edges": [],
        },
        "_meta": meta.to_dict(),
    }


def infer_layer(
    name: str,
    rel_path: str = "",
    schema: str = "",
    resource_type: str = "",
    layer_mapping: Optional[Dict[str, str]] = None,
) -> str:
    """根据表名、相对路径、schema 与自定义映射推断标准分层标签。

    与 dimctx 既有建模层口径（DT 结果表 / DWD 明细 / DWS 汇总 / DIM 维表 / ODS 贴源）保持对齐，
    同时兼容英文 dbt / Kimball 习惯（staging / intermediate / marts / fct_ / dim_）。
    """
    low_name = (name or "").lower()
    norm_path = (rel_path or "").replace("\\", "/").lower()
    low_schema = (schema or "").lower()

    # 1) 用户自定义目录/模式映射优先（来自 .dimctx/config.yaml）
    if layer_mapping:
        for pattern, target_layer in layer_mapping.items():
            pat = pattern.lower()
            if fnmatch.fnmatch(norm_path, pat) or fnmatch.fnmatch(low_name, pat):
                return target_layer

    if resource_type == "source":
        return "ODS 贴源"
    if resource_type == "seed":
        return "DIM 维表"

    # 2) 表名前缀优先
    if re.match(r"^(mdop_)?dt_", low_name):
        return "DT 结果表（主数据层）"
    if re.match(r"^(dim_|d_)", low_name):
        return "DIM 维表"
    if re.match(r"^(dws_|agg_|rpt_|mart_)", low_name):
        return "DWS 汇总"
    if re.match(r"^(dwd_|fct_|fact_|int_)", low_name):
        return "DWD 明细"
    if re.match(r"^(ods_|stg_|src_|raw_)", low_name):
        return "ODS 贴源"
    if re.match(r"^(tmp_|temp_|bak_)", low_name):
        return "临时/中间表"

    # 3) 路径或 schema 关键词
    combined = f"{norm_path} {low_schema}"
    if any(k in combined for k in ("/marts/", "/mart/", "/dw/", "/dws/", "/ads/")):
        return "DWS 汇总"
    if any(k in combined for k in ("/dim/", "/dimensions/")):
        return "DIM 维表"
    if any(k in combined for k in ("/dwd/", "/intermediate/", "/core/", "/facts/")):
        return "DWD 明细"
    if any(k in combined for k in ("/ods/", "/staging/", "/raw/", "/sources/")):
        return "ODS 贴源"
    if resource_type == "model":
        # dbt 默认顶层模型（如 jaffle_shop 的 orders / customers）归入建模层
        return "DWD 明细"
    return "未分层"


def file_stat_sig(path: str) -> str:
    try:
        st = os.stat(path)
        return f"{os.path.abspath(path)}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return f"{path}:missing"
