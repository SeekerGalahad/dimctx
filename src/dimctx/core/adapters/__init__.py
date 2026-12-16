# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters——多源元数据适配器层（legacy_json / dbt / sql_dir）。"""

from .base import AtlasAdapter, AtlasMeta, infer_layer, make_empty_atlas
from .dbt_adapter import DbtAdapter
from .legacy_json import LegacyJsonAdapter
from .sql_dir_adapter import SqlDirAdapter

__all__ = [
    "AtlasAdapter",
    "AtlasMeta",
    "DbtAdapter",
    "LegacyJsonAdapter",
    "SqlDirAdapter",
    "infer_layer",
    "make_empty_atlas",
]
