# SPDX-License-Identifier: AGPL-3.0-or-later
"""adapters.legacy_json——兼容现有 00_工程表图谱.json 的零回归适配器。"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

from .base import AtlasMeta, file_stat_sig

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


class LegacyJsonAdapter:
    adapter_type = "legacy_json"

    def __init__(self, path: str, dialect: str = "doris"):
        self.path = os.path.abspath(path)
        self.dialect = dialect

    def fingerprint(self) -> str:
        return f"legacy_json|{file_stat_sig(self.path)}"

    def load(self) -> Dict[str, Any]:
        if _orjson is not None:
            with open(self.path, "rb") as f:
                data = _orjson.loads(f.read())
        else:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)

        meta = AtlasMeta(
            adapter_type=self.adapter_type,
            source_path=self.path,
            dialect=self.dialect,
            catalog_loaded=True,
        )
        data["_meta"] = meta.to_dict()
        return data
