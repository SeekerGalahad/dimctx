# SPDX-License-Identifier: AGPL-3.0-or-later
"""atlas——统一图谱加载入口：自动发现适配器 + 内存/磁盘指纹缓存。

自动发现优先级：
  1. 环境变量 DIMCTX_ATLAS（支持 JSON 文件、dbt target/工程目录、或 .sql 目录）
  2. 环境变量 DIMCTX_DBT_TARGET（dbt manifest.json 或工程/target 目录）
  3. 环境变量 DIMCTX_SQL_DIR（.sql 目录）
  4. 项目配置文件 .dimctx/config.yaml 中的 source 字段
  5. 当前工作目录自动探测：target/manifest.json → 含 .sql 文件的目录
  6. 包内置兜底路径 data/atlas.json（兼容旧行为）
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, Optional, Tuple

from . import config as config_mod
from .adapters.base import AtlasAdapter
from .adapters.dbt_adapter import DbtAdapter, resolve_dbt_paths
from .adapters.legacy_json import LegacyJsonAdapter
from .adapters.overlay_manifest_adapter import OverlayManifestAdapter
from .adapters.sql_dir_adapter import SqlDirAdapter, iter_sql_files

try:
    import orjson as _orjson
except ImportError:
    _orjson = None

_MEM_CACHE: Dict[str, Any] = {"fp": None, "atlas": None, "source": None}


def _cache_file_path(base_dir: str, fp: str) -> str:
    h = hashlib.sha256(fp.encode("utf-8")).hexdigest()[:16]
    return os.path.join(base_dir, ".dimctx", "cache", f"atlas.{h}.json")


def _try_read_disk_cache(cache_path: str) -> Optional[Dict[str, Any]]:
    if not os.path.exists(cache_path):
        return None
    try:
        if _orjson is not None:
            with open(cache_path, "rb") as f:
                return _orjson.loads(f.read())
        with open(cache_path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _try_write_disk_cache(cache_path: str, atlas: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = cache_path + ".tmp"
        if _orjson is not None:
            with open(tmp, "wb") as f:
                f.write(_orjson.dumps(atlas))
        else:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(atlas, f, ensure_ascii=False)
        os.replace(tmp, cache_path)
    except Exception:
        pass


def resolve_adapter(cwd: Optional[str] = None) -> Tuple[Optional[AtlasAdapter], Optional[str]]:
    """按优先级解析当前生效的元数据适配器与锚点路径。"""
    work_dir = os.path.abspath(cwd or os.getcwd())
    proj_cfg = config_mod.load_project_config(work_dir)
    dialect = proj_cfg.get("dialect", "")
    modeling_profile = proj_cfg.get("modeling_profile", "hybrid_obt")
    layer_mapping = proj_cfg.get("layer_mapping") or {}
    include_globs = proj_cfg.get("include") or []
    exclude_globs = proj_cfg.get("exclude") or []

    # 0) DIMCTX_MANIFEST（显式 Overlay 清册，支持 `schema_matrix.yaml` 或 `schema_matrix.yaml:etl_manifest.yaml`）
    env_manifest = os.environ.get("DIMCTX_MANIFEST", "").strip()
    if env_manifest:
        parts = [p.strip() for p in env_manifest.split(os.pathsep) if p.strip()]
        sm_path = os.path.abspath(parts[0])
        em_path = os.path.abspath(parts[1]) if len(parts) > 1 else ""
        if os.path.exists(sm_path):
            return OverlayManifestAdapter(
                sm_path, etl_manifest_path=em_path, dialect=dialect or "doris",
                modeling_profile=modeling_profile, layer_mapping=layer_mapping,
            ), sm_path
        return None, None

    # 1) DIMCTX_ATLAS（兼容 JSON 文件、Overlay YAML、dbt 目录或 SQL 目录）
    env_atlas = os.environ.get("DIMCTX_ATLAS", "").strip()
    if env_atlas:
        if not os.path.exists(env_atlas):
            return None, None
        ap = os.path.abspath(env_atlas)
        if os.path.isfile(ap):
            if os.path.basename(ap) == "manifest.json":
                return DbtAdapter(ap, dialect=dialect, layer_mapping=layer_mapping), ap
            if ap.lower().endswith((".yaml", ".yml")):
                return OverlayManifestAdapter(
                    ap, dialect=dialect or "doris", modeling_profile=modeling_profile,
                    layer_mapping=layer_mapping,
                ), ap
            return LegacyJsonAdapter(ap, dialect=dialect or "doris"), ap
        if os.path.isdir(ap):
            mp, _ = resolve_dbt_paths(ap)
            if mp:
                return DbtAdapter(mp, dialect=dialect, layer_mapping=layer_mapping), mp
            return SqlDirAdapter(
                ap, dialect=dialect, include_globs=include_globs,
                exclude_globs=exclude_globs, layer_mapping=layer_mapping,
            ), ap

    # 2) DIMCTX_DBT_TARGET
    env_dbt = os.environ.get("DIMCTX_DBT_TARGET", "").strip()
    if env_dbt:
        mp, _ = resolve_dbt_paths(env_dbt)
        if mp:
            return DbtAdapter(mp, dialect=dialect, layer_mapping=layer_mapping), mp
        return None, None

    # 3) DIMCTX_SQL_DIR
    env_sql = os.environ.get("DIMCTX_SQL_DIR", "").strip()
    if env_sql and os.path.exists(env_sql):
        sp = os.path.abspath(env_sql)
        return SqlDirAdapter(
            sp, dialect=dialect, include_globs=include_globs,
            exclude_globs=exclude_globs, layer_mapping=layer_mapping,
        ), sp

    # 4) .dimctx/config.yaml 中的 manifest 或 source 字段
    manifest_cfg = proj_cfg.get("manifest") or {}
    sm_cfg = (manifest_cfg.get("schema_matrix") or "").strip() if isinstance(manifest_cfg, dict) else ""
    if sm_cfg:
        sm_cand = sm_cfg if os.path.isabs(sm_cfg) else os.path.join(work_dir, sm_cfg)
        em_cfg = (manifest_cfg.get("etl_manifest") or "").strip()
        em_cand = (em_cfg if os.path.isabs(em_cfg) else os.path.join(work_dir, em_cfg)) if em_cfg else ""
        if os.path.exists(sm_cand):
            return OverlayManifestAdapter(
                sm_cand, etl_manifest_path=em_cand, repo_root=work_dir,
                dialect=dialect or "doris", modeling_profile=modeling_profile,
                layer_mapping=layer_mapping,
            ), sm_cand

    cfg_src = (proj_cfg.get("source") or "").strip()
    if cfg_src:
        cand = cfg_src if os.path.isabs(cfg_src) else os.path.join(work_dir, cfg_src)
        if os.path.exists(cand):
            if os.path.isfile(cand):
                if os.path.basename(cand) == "manifest.json":
                    return DbtAdapter(cand, dialect=dialect, layer_mapping=layer_mapping), cand
                if cand.lower().endswith((".yaml", ".yml")):
                    return OverlayManifestAdapter(
                        cand, repo_root=work_dir, dialect=dialect or "doris",
                        modeling_profile=modeling_profile, layer_mapping=layer_mapping,
                    ), cand
                return LegacyJsonAdapter(cand, dialect=dialect or "doris"), cand
            mp, _ = resolve_dbt_paths(cand)
            if mp:
                return DbtAdapter(mp, dialect=dialect, layer_mapping=layer_mapping), mp
            return SqlDirAdapter(
                cand, dialect=dialect, include_globs=include_globs,
                exclude_globs=exclude_globs, layer_mapping=layer_mapping,
            ), cand

    # 5) 当前工作目录自动探测（仅当环境变量未显式关闭 auto-discover）
    if os.environ.get("DIMCTX_NO_AUTODISCOVER", "").strip().lower() not in ("1", "true", "yes"):
        mp, _ = resolve_dbt_paths(work_dir)
        if mp:
            return DbtAdapter(mp, dialect=dialect, layer_mapping=layer_mapping), mp
        # 仅在工作目录内确实存在 .sql 文件时激活 SqlDirAdapter（避免在空目录误触发）
        if iter_sql_files(work_dir, include_globs=include_globs, exclude_globs=exclude_globs):
            return SqlDirAdapter(
                work_dir, dialect=dialect, include_globs=include_globs,
                exclude_globs=exclude_globs, layer_mapping=layer_mapping,
            ), work_dir

    # 6) 包内兜底路径（兼容旧测试行为）
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for cand in (
        os.path.join(here, "data", "atlas.json"),
        os.path.join(os.path.dirname(here), "data", "atlas.json"),
    ):
        if os.path.exists(cand):
            return LegacyJsonAdapter(cand, dialect=dialect or "doris"), cand

    return None, None


def load_atlas_with_cache(cwd: Optional[str] = None, use_disk_cache: bool = True) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """加载图谱并按指纹缓存（内存优先 + 非 legacy 适配器支持磁盘缓存）。"""
    adapter, anchor = resolve_adapter(cwd=cwd)
    if adapter is None:
        return None, None
    fp = adapter.fingerprint()
    if _MEM_CACHE.get("fp") == fp and _MEM_CACHE.get("atlas") is not None:
        return _MEM_CACHE["atlas"], _MEM_CACHE["source"]

    cache_path = None
    if use_disk_cache and adapter.adapter_type != "legacy_json" and anchor:
        base_dir = anchor if os.path.isdir(anchor) else os.path.dirname(anchor)
        # dbt manifest 在 target/ 下时把缓存放项目根 .dimctx/cache
        if os.path.basename(base_dir) == "target":
            base_dir = os.path.dirname(base_dir)
        cache_path = _cache_file_path(base_dir, fp)
        cached = _try_read_disk_cache(cache_path)
        if cached is not None:
            _MEM_CACHE.update({"fp": fp, "atlas": cached, "source": anchor})
            return cached, anchor

    atlas = adapter.load()
    if cache_path is not None:
        _try_write_disk_cache(cache_path, atlas)
    _MEM_CACHE.update({"fp": fp, "atlas": atlas, "source": anchor})
    return atlas, anchor


def clear_cache() -> None:
    _MEM_CACHE.update({"fp": None, "atlas": None, "source": None})
