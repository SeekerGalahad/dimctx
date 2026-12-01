# SPDX-License-Identifier: AGPL-3.0-or-later
"""config——可配置规则级别（单一真源，mtime 缓存）。

从环境变量 DIMCTX_CONFIG 或 <atlas_dir>/.dimctx/config.yaml 读取规则级别配置：
  rules:
    naming_misalignment: warning   # violation | warning | info | ignore
    ods_dict_no_partition: info
    non_modeling_zone: ignore
"""

import os
import re
from typing import Dict, Optional, Tuple

VALID_LEVELS = {"violation", "warning", "info", "ignore"}

# 软约束默认级别：命名/风格/未分层等工程约定默认 warning，结构性问题默认 violation
DEFAULT_RULE_LEVELS: Dict[str, str] = {
    "temp_in_solid": "violation",
    "shadow_in_solid": "violation",
    "dim_fact_role": "violation",
    "naming_misalignment": "warning",
    "ods_no_partition": "violation",
    "ods_dict_no_partition": "warning",
    "dws_auxiliary": "warning",
    "dws_detail_misaligned": "warning",
    "non_modeling_zone": "warning",
}

_CACHE: Optional[Tuple[str, float, Dict[str, str]]] = None


def resolve_config_path(atlas_path: Optional[str] = None) -> str:
    env = os.environ.get("DIMCTX_CONFIG", "").strip()
    if env:
        return os.path.abspath(env)
    if atlas_path:
        return os.path.join(os.path.dirname(os.path.abspath(atlas_path)), ".dimctx", "config.yaml")
    return os.path.join(os.getcwd(), ".dimctx", "config.yaml")


def _parse_rules_yaml(path: str) -> Dict[str, str]:
    out = dict(DEFAULT_RULE_LEVELS)
    if not path or not os.path.exists(path):
        return out
    in_rules = False
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if re.match(r"^rules:\s*$", line):
                in_rules = True
                continue
            if re.match(r"^[A-Za-z_][\w]*:", line):
                in_rules = False
                continue
            if in_rules:
                m = re.match(r"^\s+([A-Za-z_][\w]*):\s*\"?([A-Za-z_]+)\"?\s*(?:#.*)?$", line)
                if m:
                    rule, lvl = m.group(1), m.group(2).lower()
                    if lvl in VALID_LEVELS:
                        out[rule] = lvl
    return out


def load_rule_levels(atlas_path: Optional[str] = None) -> Dict[str, str]:
    """加载规则级别映射（带 mtime 缓存；不存在则返回软约束默认映射）。"""
    global _CACHE
    path = resolve_config_path(atlas_path)
    mtime = os.path.getmtime(path) if os.path.exists(path) else -1.0
    if _CACHE and _CACHE[0] == path and _CACHE[1] == mtime:
        return _CACHE[2]
    levels = _parse_rules_yaml(path)
    _CACHE = (path, mtime, levels)
    return levels
