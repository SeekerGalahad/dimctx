# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters——多源元数据适配器层（legacy_json / dbt / sql_dir / overlay_manifest）。"""

from .base import AtlasAdapter, AtlasMeta, ContractBinding, OverlayVariant, infer_layer, make_empty_atlas
from .dbt_adapter import DbtAdapter
from .legacy_json import LegacyJsonAdapter
from .overlay_manifest_adapter import OverlayManifestAdapter
from .sql_dir_adapter import SqlDirAdapter

__all__ = [
    "AtlasAdapter",
    "AtlasMeta",
    "ContractBinding",
    "DbtAdapter",
    "LegacyJsonAdapter",
    "OverlayManifestAdapter",
    "OverlayVariant",
    "SqlDirAdapter",
    "infer_layer",
    "make_empty_atlas",
]
