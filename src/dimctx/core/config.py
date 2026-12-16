# SPDX-License-Identifier: AGPL-3.0-or-later
"""config——可配置规则级别与项目级配置（单一真源，mtime 缓存）。

支持从环境变量 DIMCTX_CONFIG 或 <project_dir>/.dimctx/config.yaml 读取：
  dialect: snowflake                  # 可选：doris | mysql | postgres | snowflake | bigquery | duckdb | spark
  source: target/manifest.json        # 可选：覆盖自动发现的元数据入口（JSON / dbt目录 / SQL目录）
  include:
    - models/**/*.sql
  exclude:
    - migrations/**
  layer_mapping:
    "marts/core/*": "DWD 明细"
    "marts/finance/*": "DWS 汇总"
  extra_dim_words:
    - tenant
    - warehouse
  rules:
    naming_misalignment: warning      # violation | warning | info | ignore
    ods_dict_no_partition: info
    non_modeling_zone: ignore
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

VALID_LEVELS = {"violation", "warning", "info", "ignore"}
VALID_PROFILES = {"hybrid_obt", "pure_kimball", "medallion"}

# Tier-1 通用铁律默认 violation；Tier-2 风格约定默认 warning
DEFAULT_RULE_LEVELS: Dict[str, str] = {
    # Tier-1 Universal Invariants
    "etl_writes_view_directly": "violation",
    "test_db_hardcoded": "violation",
    "cross_env_key_model_conflict": "violation",
    "view_contract_break": "violation",
    "conformed_dim_type_conflict": "violation",
    "temp_in_solid": "violation",
    "shadow_in_solid": "violation",
    "dim_fact_role": "violation",
    "ods_no_partition": "violation",
    # Tier-2 Profile / Soft conventions
    "naming_misalignment": "warning",
    "ods_dict_no_partition": "warning",
    "dws_auxiliary": "warning",
    "dws_detail_misaligned": "warning",
    "non_modeling_zone": "warning",
    "overlay_schema_conflict": "warning",
    "deprecated_dependency": "warning",
}

_RULE_CACHE: Optional[Tuple[str, float, Dict[str, str]]] = None
_PROJ_CACHE: Optional[Tuple[str, float, Dict[str, Any]]] = None


def resolve_config_path(atlas_path: Optional[str] = None) -> str:
    env = os.environ.get("DIMCTX_CONFIG", "").strip()
    if env:
        return os.path.abspath(env)
    if atlas_path:
        base = os.path.abspath(atlas_path)
        if os.path.isfile(base):
            base = os.path.dirname(base)
        if os.path.basename(base) == "target":
            base = os.path.dirname(base)
        return os.path.join(base, ".dimctx", "config.yaml")
    return os.path.join(os.getcwd(), ".dimctx", "config.yaml")


def _unquote(s: str) -> str:
    v = s.strip()
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        return v[1:-1]
    return v


def _parse_config_yaml(path: str) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "dialect": "",
        "source": "",
        "modeling_profile": "hybrid_obt",
        "manifest": {},
        "include": [],
        "exclude": [],
        "layer_mapping": {},
        "extra_dim_words": [],
        "rules": dict(DEFAULT_RULE_LEVELS),
    }
    if not path or not os.path.exists(path):
        return cfg

    section = ""
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            # 顶层 key
            if not line[0].isspace():
                m_top = re.match(r"^([A-Za-z_][\w]*):\s*(.*?)\s*(?:#.*)?$", line)
                if not m_top:
                    section = ""
                    continue
                key, val = m_top.group(1), m_top.group(2)
                if val:
                    section = ""
                    if key in ("dialect", "source"):
                        cfg[key] = _unquote(val)
                    elif key == "modeling_profile":
                        pv = _unquote(val).lower()
                        if pv in VALID_PROFILES:
                            cfg["modeling_profile"] = pv
                else:
                    section = key
                continue

            # 子级内容
            if section == "rules":
                m = re.match(r"^\s+([A-Za-z_][\w]*):\s*\"?([A-Za-z_]+)\"?\s*(?:#.*)?$", line)
                if m and m.group(2).lower() in VALID_LEVELS:
                    cfg["rules"][m.group(1)] = m.group(2).lower()
            elif section == "manifest":
                m = re.match(r"^\s+([A-Za-z_][\w]*):\s+(.+?)\s*(?:#.*)?$", line)
                if m:
                    cfg["manifest"][m.group(1)] = _unquote(m.group(2))
            elif section in ("include", "exclude", "extra_dim_words"):
                m = re.match(r"^\s+-\s+(.+?)\s*(?:#.*)?$", line)
                if m:
                    item = _unquote(m.group(1))
                    if item:
                        cfg[section].append(item)
            elif section == "layer_mapping":
                m = re.match(r"^\s+(.+?):\s+(.+?)\s*(?:#.*)?$", line)
                if m:
                    k = _unquote(m.group(1))
                    v = _unquote(m.group(2))
                    if k and v:
                        cfg["layer_mapping"][k] = v
    return cfg


def load_project_config(atlas_path: Optional[str] = None) -> Dict[str, Any]:
    """加载完整项目配置（带 mtime 缓存）。"""
    global _PROJ_CACHE
    path = resolve_config_path(atlas_path)
    mtime = os.path.getmtime(path) if os.path.exists(path) else -1.0
    if _PROJ_CACHE and _PROJ_CACHE[0] == path and _PROJ_CACHE[1] == mtime:
        return _PROJ_CACHE[2]
    cfg = _parse_config_yaml(path)
    _PROJ_CACHE = (path, mtime, cfg)
    return cfg


def load_rule_levels(atlas_path: Optional[str] = None) -> Dict[str, str]:
    """加载规则级别映射（带 mtime 缓存；不存在则返回软约束默认映射）。"""
    global _RULE_CACHE
    path = resolve_config_path(atlas_path)
    mtime = os.path.getmtime(path) if os.path.exists(path) else -1.0
    if _RULE_CACHE and _RULE_CACHE[0] == path and _RULE_CACHE[1] == mtime:
        return _RULE_CACHE[2]
    levels = load_project_config(atlas_path)["rules"]
    _RULE_CACHE = (path, mtime, levels)
    return levels
