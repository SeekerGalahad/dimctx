# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters.base——统一图谱内部表示（Atlas IR）协议与归一化工具。"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol


@dataclass
class OverlayVariant:
    """单个基地/环境下的物理表变体。"""
    env: str
    ddl_path: Optional[str] = None
    columns: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    col_count: Optional[int] = None
    key_model: str = ""
    key_cols: List[str] = field(default_factory=list)
    buckets: Optional[int] = None
    status: str = "verified"
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "env": self.env,
            "ddl_path": self.ddl_path,
            "col_count": self.col_count if self.col_count is not None else len(self.columns),
            "key_model": self.key_model,
            "key_cols": list(self.key_cols),
            "buckets": self.buckets,
            "status": self.status,
            "notes": self.notes,
        }


@dataclass
class ContractBinding:
    """物理表（写侧）与对外视图/契约（读侧）的显式绑定。"""
    contract_view: str = ""
    physical_table: str = ""
    forward_compat_cols: List[str] = field(default_factory=list)
    consumer_exceptions: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract_view": self.contract_view,
            "physical_table": self.physical_table,
            "forward_compat_cols": list(self.forward_compat_cols),
            "consumer_exceptions": list(self.consumer_exceptions),
        }


@dataclass
class AtlasMeta:
    """图谱来源与健康度元信息（透出给 project_summary 与 corpus_status）。"""
    adapter_type: str = "none"       # legacy_json | dbt | sql_dir | overlay_manifest | none
    source_path: str = ""
    dialect: str = ""
    modeling_profile: str = "hybrid_obt"
    environments: List[str] = field(default_factory=list)
    catalog_loaded: bool = False
    incomplete_tables: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "adapter_type": self.adapter_type,
            "source_path": self.source_path,
            "dialect": self.dialect,
            "modeling_profile": self.modeling_profile,
            "environments": list(self.environments),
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
        "environments": {},
        "tables": {},
        "families": {},
        "active_etl_tasks": [],
        "invariants": [],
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
