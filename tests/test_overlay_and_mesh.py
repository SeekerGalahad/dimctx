# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 1 (dimctx 0.7.0) 单测：yaml_lite、OverlayManifestAdapter、2026 角色细分、dbt Mesh 与 compare_overlays。"""

import json
import os
import textwrap

import pytest

from dimctx import tools
from dimctx.core import atlas as atlas_mod, config as config_mod, detector, profiler, yaml_lite
from dimctx.core.adapters.dbt_adapter import DbtAdapter
from dimctx.core.adapters.overlay_manifest_adapter import OverlayManifestAdapter


def test_yaml_lite_parses_nested_flow_and_scalars():
    raw = textwrap.dedent("""\
        # top comment
        version: "1.0"
        enabled: true
        empty_val: null
        count: 42
        bases:
          XM: {name: 厦门基地, active: true}
          CQ: {name: 重庆基地, buckets: 16}
        items:
          - alpha
          - beta # inline comment
          - {k: v, n: 3}
        inline_list: [a, b, "c:d"]
    """)
    doc = yaml_lite.load_yaml_text(raw)
    assert doc["version"] == "1.0"
    assert doc["enabled"] is True
    assert doc["empty_val"] is None
    assert doc["count"] == 42
    assert doc["bases"]["XM"]["name"] == "厦门基地"
    assert doc["bases"]["CQ"]["buckets"] == 16
    assert doc["items"][0] == "alpha"
    assert doc["items"][1] == "beta"
    assert doc["items"][2] == {"k": "v", "n": 3}
    assert doc["inline_list"] == ["a", "b", "c:d"]


def test_detector_2026_taxonomy_and_backward_compat():
    # 1) OBT 宽表在 hybrid_obt 下识别为 obt_wide_table，但 coarse role 仍为 fact
    obt_cols = {
        "order_id": {"type": "bigint"},
        "order_date": {"type": "date"},
        "customer_id": {"type": "bigint"},
        "customer_name": {"type": "varchar(100)"},
        "customer_tier": {"type": "varchar(20)"},
        "product_id": {"type": "bigint"},
        "product_name": {"type": "varchar(100)"},
        "category_code": {"type": "varchar(32)"},
        "warehouse_code": {"type": "varchar(32)"},
        "region_name": {"type": "varchar(64)"},
        "channel_name": {"type": "varchar(64)"},
        "qty": {"type": "int"},
        "amount": {"type": "decimal(18,2)"},
        "discount_amt": {"type": "decimal(18,2)"},
        "shipping_cost": {"type": "decimal(18,2)"},
        "tax_amt": {"type": "decimal(18,2)"},
        "net_revenue": {"type": "decimal(18,2)"},
        "status_flag": {"type": "varchar(16)"},
    }
    p_obt = profiler.profile_table("obt_order_fulfillment_wide", obt_cols)
    r_obt = detector.classify_role(p_obt, layer="DT 结果表", modeling_profile="hybrid_obt")
    assert r_obt["role"] == "fact"
    assert r_obt["role_detail"] == "obt_wide_table"

    # pure_kimball 下不标 obt_wide_table
    r_obt_pk = detector.classify_role(p_obt, layer="DT 结果表", modeling_profile="pure_kimball")
    assert r_obt_pk["role"] == "fact"
    assert r_obt_pk["role_detail"] == "fact"

    # 2) 追溯/打标事件事实表（无数值度量但有批次+时间戳）不再误判为 dimension
    trace_cols = {
        "cell_barcode": {"type": "varchar(64)"},
        "material_batch_no": {"type": "varchar(64)"},
        "lot_code": {"type": "varchar(64)"},
        "supplier_code": {"type": "varchar(32)"},
        "process_code": {"type": "varchar(32)"},
        "create_time": {"type": "datetime"},
        "update_time": {"type": "datetime"},
    }
    p_trace = profiler.profile_table("mdop_dt_material_trace_batch", trace_cols)
    r_trace = detector.classify_role(p_trace, layer="DT 结果表")
    assert r_trace["role"] == "fact"
    assert r_trace["role_detail"] == "audit_trace_fact"

    # 3) Staging 表细分标记 staging
    stg_cols = {"order_id": {"type": "bigint"}, "amount": {"type": "decimal(10,2)"}, "created_at": {"type": "datetime"}}
    p_stg = profiler.profile_table("stg_orders", stg_cols)
    r_stg = detector.classify_role(p_stg, layer="ODS 贴源")
    assert r_stg["role_detail"] == "staging"

    # 4) View 契约标记 view_contract
    r_view = detector.classify_role(p_trace, layer="DT 对外视图层", is_view=True)
    assert r_view["role_detail"] == "view_contract"

    # 5) 临时表标记 runtime_temp
    p_tmp = profiler.profile_table("tmp_calc_work", stg_cols)
    r_tmp = detector.classify_role(p_tmp, layer="临时/中间表")
    assert r_tmp["role_detail"] == "runtime_temp"


def test_overlay_manifest_adapter_and_tools_end_to_end(tmp_path, monkeypatch):
    ddl_dir = tmp_path / "Database" / "DDL"
    sql_dir = tmp_path / "Database" / "SQL"
    ddl_dir.mkdir(parents=True)
    sql_dir.mkdir(parents=True)

    # XM 物理表（无 gear，UNIQUE KEY）
    (ddl_dir / "xm_nc.sql").write_text(textwrap.dedent("""\
        CREATE TABLE mdop_dt_nc (
            id BIGINT,
            nc_code VARCHAR(64),
            qty INT,
            create_time DATETIME
        ) UNIQUE KEY (id)
        DISTRIBUTED BY HASH(id) BUCKETS 16;
    """), encoding="utf-8")

    # CQ 物理表（多 gear 数据侧先行列 + extra_cq_col 真实差异列，DUPLICATE KEY 冲突）
    (ddl_dir / "cq_nc.sql").write_text(textwrap.dedent("""\
        CREATE TABLE mdop_dt_nc (
            id BIGINT,
            nc_code VARCHAR(64),
            qty INT,
            create_time DATETIME,
            gear VARCHAR(32),
            extra_cq_col VARCHAR(32)
        ) DUPLICATE KEY (id)
        DISTRIBUTED BY HASH(id) BUCKETS 16;
    """), encoding="utf-8")

    # 现役 ETL：同时触犯直写视图 + 硬编码测试库
    (sql_dir / "xm_nc_etl.sql").write_text(textwrap.dedent("""\
        INSERT INTO dt_nc
        SELECT id, nc_code, qty, create_time
        FROM mdop_ods_test.raw_nc;
    """), encoding="utf-8")

    matrix_yaml = ddl_dir / "base_schema_matrix.yaml"
    matrix_yaml.write_text(textwrap.dedent("""\
        version: "2026-12-16"
        bases:
          XM: {name: 厦门}
          CQ: {name: 重庆}
          HZ: {name: 湖州}
        core_tables:
          mdop_dt_nc:
            view: dt_nc
            notes: "gear 字段为数据侧先行新增，消费方尚未上线"
            bases:
              XM: {ddl: "Database/DDL/xm_nc.sql", status: verified_local}
              CQ: {ddl: "Database/DDL/cq_nc.sql", status: verified_local}
              HZ: {ddl: null, status: missing_ddl}
    """), encoding="utf-8")

    etl_yaml = sql_dir / "etl_task_manifest.yaml"
    etl_yaml.write_text(textwrap.dedent("""\
        tasks:
          XM:
            nc:
              target_physical: mdop_dt_nc
              engine: doris_sql
              active: "Database/SQL/xm_nc_etl.sql"
    """), encoding="utf-8")

    adapter = OverlayManifestAdapter(str(matrix_yaml), str(etl_yaml), repo_root=str(tmp_path))
    atlas = adapter.load()

    assert set(atlas["environments"].keys()) == {"XM", "CQ", "HZ"}
    assert "mdop_dt_nc" in atlas["tables"]
    assert "dt_nc" in atlas["tables"]
    assert atlas["tables"]["dt_nc"]["is_view"] is True
    assert atlas["tables"]["dt_nc"]["view_of"] == "mdop_dt_nc"

    # gear 被豁免，但 extra_cq_col 仍被检出为 XM 缺失列
    diff = atlas["tables"]["mdop_dt_nc"]["overlay_diff"]
    assert "gear" in diff["forward_compat_cols"]
    assert "extra_cq_col" in diff["col_diffs"]["XM"]["missing_vs_canonical"]
    assert "gear" not in diff["col_diffs"]["XM"]["missing_vs_canonical"]
    assert diff["key_model_conflict"] == {"XM": "UNIQUE", "CQ": "DUPLICATE"}
    assert diff["missing_envs"] == ["HZ"]

    inv_rules = {i["rule"] for i in atlas["invariants"]}
    assert "cross_env_key_model_conflict" in inv_rules
    assert "overlay_schema_conflict" in inv_rules
    assert "etl_writes_view_directly" in inv_rules
    assert "test_db_hardcoded" in inv_rules

    # 通过 DIMCTX_MANIFEST 走 tools 层端到端验证
    monkeypatch.setenv("DIMCTX_MANIFEST", f"{matrix_yaml}{os.pathsep}{etl_yaml}")
    monkeypatch.delenv("DIMCTX_ATLAS", raising=False)
    atlas_mod._MEM_CACHE.clear()
    tools._REV_CACHE.update({"fp": None, "rev": {}})

    cmp_res = tools.compare_overlays(table="mdop_dt_nc")
    assert cmp_res["table_count"] == 1
    assert set(cmp_res["environments"]) == {"XM", "CQ", "HZ"}
    assert len(cmp_res["invariants"]) >= 3

    at_res = tools.analyze_table(table="mdop_dt_nc")
    assert at_res["overlay_diff"]["missing_envs"] == ["HZ"]
    assert at_res["contract_binding"]["contract_view"] == "dt_nc"
    assert len(at_res.get("invariants") or []) >= 3

    ps_res = tools.project_summary(scope="all")
    assert set(ps_res["environments"]) == {"XM", "CQ", "HZ"}
    assert ps_res["invariants"]["count"] >= 4
    assert "by_role_detail" in ps_res["counts"]


def test_dbt_adapter_extracts_dbt_mesh_and_deprecated_dep(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    manifest = {
        "metadata": {"adapter_type": "snowflake", "generated_at": "2026-12-16T00:00:00Z"},
        "nodes": {
            "model.proj.dim_customer": {
                "resource_type": "model",
                "name": "dim_customer",
                "schema": "mart",
                "database": "analytics",
                "access": "public",
                "group": "core_analytics",
                "version": 1,
                "latest_version": 2,
                "deprecation_date": "2026-06-01",
                "config": {"materialized": "table", "contract": {"enforced": True}},
                "columns": {
                    "customer_id": {"name": "customer_id", "data_type": "bigint"},
                    "customer_name": {"name": "customer_name", "data_type": "varchar"},
                },
                "depends_on": {"nodes": []},
            },
            "model.proj.fct_orders": {
                "resource_type": "model",
                "name": "fct_orders",
                "schema": "mart",
                "database": "analytics",
                "access": "public",
                "group": "finance",
                "config": {"materialized": "table", "contract": {"enforced": True}},
                "columns": {
                    "order_id": {"name": "order_id", "data_type": "bigint"},
                    "customer_id": {"name": "customer_id", "data_type": "bigint"},
                    "amount": {"name": "amount", "data_type": "decimal(18,2)"},
                },
                "depends_on": {"nodes": ["model.proj.dim_customer"]},
            },
        },
        "sources": {},
    }
    manifest_path = target / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    atlas = DbtAdapter(str(manifest_path)).load()
    dim_mesh = atlas["tables"]["dim_customer"]["dbt_mesh"]
    assert dim_mesh["contract_enforced"] is True
    assert dim_mesh["access"] == "public"
    assert dim_mesh["group"] == "core_analytics"
    assert dim_mesh["version"] == 1
    assert dim_mesh["latest_version"] == 2
    assert dim_mesh["is_deprecated"] is True

    invs = atlas.get("invariants") or []
    assert any(i["rule"] == "deprecated_dependency" and i["table"] == "fct_orders" for i in invs)


def test_config_modeling_profile_and_tier1_defaults(tmp_path):
    cfg_dir = tmp_path / ".dimctx"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text(textwrap.dedent("""\
        dialect: doris
        modeling_profile: pure_kimball
        manifest:
          schema_matrix: Database/DDL/base_schema_matrix.yaml
          etl_manifest: Database/SQL/etl_task_manifest.yaml
    """), encoding="utf-8")
    cfg = config_mod.load_project_config(str(tmp_path))
    assert cfg["modeling_profile"] == "pure_kimball"
    assert cfg["manifest"]["schema_matrix"] == "Database/DDL/base_schema_matrix.yaml"
    assert cfg["manifest"]["etl_manifest"] == "Database/SQL/etl_task_manifest.yaml"
    levels = config_mod.load_rule_levels(str(tmp_path))
    assert levels["etl_writes_view_directly"] == "violation"
    assert levels["test_db_hardcoded"] == "violation"
    assert levels["cross_env_key_model_conflict"] == "violation"


def test_overlay_audit_ignores_sql_comments_and_catches_missing_ddl_file(tmp_path):
    ddl_dir = tmp_path / "ddl"
    sql_dir = tmp_path / "sql"
    ddl_dir.mkdir()
    sql_dir.mkdir()
    (ddl_dir / "t.sql").write_text("CREATE TABLE mdop_dt_x (id BIGINT) UNIQUE KEY (id);", encoding="utf-8")
    (sql_dir / "etl.sql").write_text(textwrap.dedent("""\
        -- 历史注释：不要 INSERT INTO dt_x，也不要查 mdop_ods_test.raw_x
        /* INSERT INTO dt_x SELECT * FROM mdop_ods_test.foo; */
        INSERT INTO mdop_dt_x SELECT id FROM mdop_ods.raw_x;
    """), encoding="utf-8")
    m_yaml = tmp_path / "matrix.yaml"
    m_yaml.write_text(textwrap.dedent("""\
        bases:
          XM: {name: XM}
        core_tables:
          mdop_dt_x:
            view: dt_x
            bases:
              XM: {ddl: "ddl/t.sql", status: verified_local}
          mdop_dt_broken:
            view: dt_broken
            bases:
              XM: {ddl: "ddl/does_not_exist.sql", status: verified_local}
    """), encoding="utf-8")
    e_yaml = tmp_path / "etl.yaml"
    e_yaml.write_text(textwrap.dedent("""\
        tasks:
          XM:
            x:
              target_physical: mdop_dt_x
              active: "sql/etl.sql"
    """), encoding="utf-8")

    atlas = OverlayManifestAdapter(str(m_yaml), str(e_yaml), repo_root=str(tmp_path)).load()
    # 注释中的 INSERT INTO dt_x / mdop_ods_test 不应误报
    assert atlas["invariants"] == []
    # 现役 ETL FROM/JOIN 血缘边应被正确提取
    assert any(e["from"] == "raw_x" and e["to"] == "mdop_dt_x" for e in atlas["lineage"]["table_edges"])
    # 清册指向不存在的本地 DDL 文件时，应强制标记 missing_ddl_file 并进入 missing_envs
    assert atlas["tables"]["mdop_dt_broken"]["overlays"]["XM"]["status"] == "missing_ddl_file"
    assert "XM" in atlas["tables"]["mdop_dt_broken"]["overlay_diff"]["missing_envs"]
