# SPDX-License-Identifier: AGPL-3.0-or-later
"""0.6.0 统一 SQLGlot 解析核 + 多源适配器（dbt / sql_dir / legacy_json）+ 指纹缓存单测。"""

import json
import os
import sys
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
MOD = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(MOD, "src"))

from dimctx import tools  # noqa: E402
from dimctx.core import atlas as atlas_mod, config as config_mod, sql_parser  # noqa: E402
from dimctx.core.adapters.dbt_adapter import DbtAdapter  # noqa: E402
from dimctx.core.adapters.sql_dir_adapter import SqlDirAdapter  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("DIMCTX_ATLAS", "DIMCTX_DBT_TARGET", "DIMCTX_SQL_DIR", "DIMCTX_CONFIG", "DIMCTX_NO_AUTODISCOVER"):
        monkeypatch.delenv(k, raising=False)
    atlas_mod.clear_cache()
    yield
    atlas_mod.clear_cache()


# ---------- M1：多方言 SQLGlot 解析核 ----------

def test_sql_parser_multidialect_ddl():
    # 1) Doris
    doris_ddl = """
    CREATE TABLE mdop.dt_order_fact (
        order_id VARCHAR(64) NOT NULL COMMENT '订单ID',
        customer_id VARCHAR(64) COMMENT '客户ID',
        order_date DATE COMMENT '下单日期',
        order_amount DECIMAL(18, 2) COMMENT '金额'
    )
    ENGINE=OLAP
    UNIQUE KEY(order_id, order_date)
    PARTITION BY RANGE(order_date) ()
    DISTRIBUTED BY HASH(order_id) BUCKETS 16;
    """
    cols = sql_parser.parse_ddl(doris_ddl, dialect="doris")
    assert list(cols.keys()) == ["order_id", "customer_id", "order_date", "order_amount"]
    meta = sql_parser.parse_ddl_meta(doris_ddl, dialect="doris")
    assert meta["model"] == "UNIQUE"
    assert meta["keys"] == ["order_id", "order_date"]
    assert "order_date" in meta["partition"]

    # 2) PostgreSQL
    pg_ddl = """
    CREATE TABLE analytics.dim_customer (
        customer_id BIGINT PRIMARY KEY,
        customer_name CHARACTER VARYING(128),
        region_code TEXT,
        updated_at TIMESTAMPTZ
    );
    """
    pg_cols = sql_parser.parse_ddl(pg_ddl, dialect="postgres")
    assert list(pg_cols.keys()) == ["customer_id", "customer_name", "region_code", "updated_at"]

    # 3) Snowflake（未加引号标识符归一化为小写）
    sf_ddl = """
    CREATE OR REPLACE TABLE PROD.MARTS.FCT_ORDERS (
        ORDER_ID NUMBER(38,0),
        CUSTOMER_ID NUMBER(38,0),
        ORDER_DATE DATE,
        TOTAL_AMOUNT NUMBER(18,2)
    );
    """
    stmts = sql_parser.parse_statements(sf_ddl, dialect="snowflake")
    parsed = sql_parser.parse_create_statement(stmts[0], raw_sql=sf_ddl, dialect="snowflake")
    assert parsed is not None
    assert parsed["name"] == "fct_orders"
    assert parsed["db"] == "marts"
    assert len(parsed["columns"]) == 4


def test_sql_parser_view_star_expansion_and_column_lineage():
    base_tables = {
        "fct_orders": {
            "db": "marts",
            "columns": {
                "order_id": {"type": "BIGINT", "comment": ""},
                "customer_id": {"type": "BIGINT", "comment": ""},
                "amount": {"type": "DECIMAL(18,2)", "comment": ""},
            },
        }
    }
    ms = sql_parser.build_mapping_schema(base_tables, dialect="postgres")
    view_sql = "CREATE VIEW v_orders AS SELECT * FROM fct_orders"
    stmts = sql_parser.parse_statements(view_sql, dialect="postgres")
    parsed = sql_parser.parse_create_statement(stmts[0], raw_sql=view_sql, mapping_schema=ms, dialect="postgres")
    assert parsed is not None
    assert parsed["is_view"] is True
    assert parsed["view_of"] == "fct_orders"
    assert list(parsed["columns"].keys()) == ["order_id", "customer_id", "amount"]

    # 列级血缘按需计算
    q = "SELECT o.customer_id AS cust_id, SUM(o.amount) AS total_amt FROM fct_orders o GROUP BY o.customer_id"
    edges = sql_parser.extract_column_lineage(q, ms, dialect="postgres")
    pairs = {(e["source_table"], e["source_column"], e["target_column"]) for e in edges}
    assert ("fct_orders", "customer_id", "cust_id") in pairs
    assert ("fct_orders", "amount", "total_amt") in pairs


# ---------- M2：dbt 适配器（jaffle_shop 真实模型结构） ----------

def _write_jaffle_dbt_target(tmp_path, include_catalog: bool = True, include_compiled: bool = True):
    target = tmp_path / "target"
    target.mkdir(parents=True, exist_ok=True)
    manifest = {
        "metadata": {"adapter_type": "duckdb", "generated_at": "2026-12-16T00:00:00Z"},
        "sources": {
            "source.jaffle_shop.raw.raw_orders": {
                "resource_type": "source",
                "name": "raw_orders",
                "identifier": "raw_orders",
                "schema": "raw",
                "columns": {
                    "id": {"data_type": "integer", "description": "Order ID"},
                    "user_id": {"data_type": "integer", "description": "Customer ID"},
                    "order_date": {"data_type": "date", "description": "Order date"},
                    "status": {"data_type": "varchar", "description": "Status"},
                },
            }
        },
        "nodes": {
            "seed.jaffle_shop.raw_customers": {
                "resource_type": "seed",
                "name": "raw_customers",
                "schema": "main",
                "original_file_path": "seeds/raw_customers.csv",
                "columns": {
                    "id": {"data_type": "integer"},
                    "first_name": {"data_type": "varchar"},
                    "last_name": {"data_type": "varchar"},
                },
            },
            "model.jaffle_shop.stg_orders": {
                "resource_type": "model",
                "name": "stg_orders",
                "schema": "staging",
                "original_file_path": "models/staging/stg_orders.sql",
                "config": {"materialized": "view"},
                "columns": {},
                "raw_code": "select id as order_id, user_id as customer_id, order_date, status from {{ source('raw', 'raw_orders') }}",
                "compiled_code": (
                    "select id as order_id, user_id as customer_id, order_date, status from raw_orders"
                    if include_compiled else ""
                ),
            },
            "model.jaffle_shop.orders": {
                "resource_type": "model",
                "name": "orders",
                "schema": "marts",
                "original_file_path": "models/marts/orders.sql",
                "config": {"materialized": "table"},
                "columns": {},
                "raw_code": "select order_id, customer_id, order_date, status, cast(100 as decimal(18,2)) as amount from {{ ref('stg_orders') }}",
                "compiled_code": (
                    "select order_id, customer_id, order_date, status, cast(100 as decimal(18,2)) as amount from stg_orders"
                    if include_compiled else ""
                ),
            },
            "model.jaffle_shop.dim_customers": {
                "resource_type": "model",
                "name": "dim_customers",
                "schema": "marts",
                "original_file_path": "models/marts/dim_customers.sql",
                "config": {"materialized": "table"},
                "columns": {
                    "customer_id": {"data_type": "integer", "description": "Customer PK"},
                    "first_name": {"data_type": "varchar", "description": "First name"},
                    "last_name": {"data_type": "varchar", "description": "Last name"},
                },
            },
            "test.jaffle_shop.unique_orders_order_id": {
                "resource_type": "test",
                "column_name": "order_id",
                "test_metadata": {"name": "unique", "kwargs": {"column_name": "order_id"}},
                "depends_on": {"nodes": ["model.jaffle_shop.orders"]},
            },
        },
        "parent_map": {
            "model.jaffle_shop.stg_orders": ["source.jaffle_shop.raw.raw_orders"],
            "model.jaffle_shop.orders": ["model.jaffle_shop.stg_orders"],
            "model.jaffle_shop.dim_customers": ["seed.jaffle_shop.raw_customers"],
        },
    }
    (target / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    if include_catalog:
        catalog = {
            "nodes": {
                "model.jaffle_shop.orders": {
                    "columns": {
                        "order_id": {"index": 1, "name": "order_id", "type": "INTEGER"},
                        "customer_id": {"index": 2, "name": "customer_id", "type": "INTEGER"},
                        "order_date": {"index": 3, "name": "order_date", "type": "DATE"},
                        "status": {"index": 4, "name": "status", "type": "VARCHAR"},
                        "amount": {"index": 5, "name": "amount", "type": "DECIMAL(18,2)"},
                    }
                }
            },
            "sources": {},
        }
        (target / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    return target


def test_dbt_adapter_with_catalog_and_tools_e2e(tmp_path, monkeypatch):
    _write_jaffle_dbt_target(tmp_path, include_catalog=True, include_compiled=True)
    monkeypatch.setenv("DIMCTX_DBT_TARGET", str(tmp_path))

    summary = tools.project_summary(scope="modeling")
    assert summary["adapter"]["adapter_type"] == "dbt"
    assert summary["adapter"]["dialect"] == "duckdb"
    assert summary["adapter"]["catalog_loaded"] is True
    assert summary["counts"]["tables"] >= 2

    # orders 从 unique test 拿到主键先验，且来自 catalog
    r_orders = tools.analyze_table(table="orders")
    assert r_orders["role"] == "fact"
    assert r_orders["schema_source"] == "catalog"
    assert "order_id" in r_orders["grain"]

    # dim_customers 判为维度
    r_cust = tools.analyze_table(table="dim_customers")
    assert r_cust["role"] == "dimension"

    # 总线矩阵能自动识别 orders 行并命中 customer + 时间锚
    bm = tools.bus_matrix()
    assert bm["hits"] >= 2
    tv = tools.bus_matrix(table="orders")
    dims_hit = {c["dim"] for c in tv["cells"]}
    assert "customer" in dims_hit and "时间锚" in dims_hit


def test_dbt_adapter_topological_inference_without_catalog(tmp_path):
    _write_jaffle_dbt_target(tmp_path, include_catalog=False, include_compiled=True)
    atlas = DbtAdapter(str(tmp_path)).load()
    assert atlas["_meta"]["catalog_loaded"] is False
    # stg_orders 与 orders 在无 catalog 且无 schema.yml 列声明时，通过 sqlglot 拓扑推导得出列与类型
    assert atlas["tables"]["stg_orders"]["schema_source"] == "inferred"
    assert "order_id" in atlas["tables"]["stg_orders"]["columns"]
    assert atlas["tables"]["orders"]["schema_source"] == "inferred"
    assert set(atlas["tables"]["orders"]["columns"].keys()) >= {"order_id", "customer_id", "order_date", "amount"}
    assert atlas["tables"]["orders"]["keys"] == ["order_id"]


def test_dbt_adapter_marks_uncompiled_jinja_as_needs_compile(tmp_path):
    _write_jaffle_dbt_target(tmp_path, include_catalog=False, include_compiled=False)
    atlas = DbtAdapter(str(tmp_path)).load()
    assert atlas["tables"]["orders"]["schema_source"] == "needs_compile"
    assert "orders" in atlas["_meta"]["incomplete_tables"]


# ---------- M3：SQL 目录两阶段扫描 + 自动发现 + 指纹缓存 + 配置 ----------

def test_sql_dir_adapter_two_pass_out_of_order_and_cache(tmp_path, monkeypatch):
    # 故意让视图文件名排在物理表之前，验证两阶段扫描不受字典序影响
    (tmp_path / "a_view.sql").write_text(
        "CREATE VIEW v_sales AS SELECT * FROM fct_sales;",
        encoding="utf-8",
    )
    (tmp_path / "z_base.sql").write_text(
        """
        CREATE TABLE fct_sales (
            sale_id BIGINT PRIMARY KEY,
            customer_id BIGINT,
            product_id BIGINT,
            sale_date DATE,
            sale_amount DECIMAL(18,2)
        );
        CREATE TABLE dim_product (
            product_id BIGINT PRIMARY KEY,
            product_name VARCHAR(128),
            category_name VARCHAR(64)
        );
        """,
        encoding="utf-8",
    )
    cfg_dir = tmp_path / ".dimctx"
    cfg_dir.mkdir()
    (cfg_dir / "config.yaml").write_text(
        'dialect: postgres\nexclude:\n  - "ignored_*.sql"\n',
        encoding="utf-8",
    )
    (tmp_path / "ignored_tmp.sql").write_text("CREATE TABLE tmp_skip (id INT);", encoding="utf-8")

    # 切到项目目录测试零环境变量自动发现
    monkeypatch.chdir(tmp_path)
    atlas_mod.clear_cache()

    atlas1, anchor = atlas_mod.load_atlas_with_cache(use_disk_cache=True)
    assert atlas1 is not None
    assert atlas1["_meta"]["adapter_type"] == "sql_dir"
    assert "tmp_skip" not in atlas1["tables"]
    assert "v_sales" in atlas1["tables"]
    assert atlas1["tables"]["v_sales"]["is_view"] is True
    assert atlas1["tables"]["v_sales"]["view_of"] == "fct_sales"
    assert list(atlas1["tables"]["v_sales"]["columns"].keys()) == [
        "sale_id", "customer_id", "product_id", "sale_date", "sale_amount"
    ]

    # 磁盘缓存已生成，清空内存后再次加载命中磁盘缓存
    cache_files = list((cfg_dir / "cache").glob("atlas.*.json"))
    assert len(cache_files) == 1
    atlas_mod.clear_cache()
    t0 = time.perf_counter()
    atlas2, _ = atlas_mod.load_atlas_with_cache(use_disk_cache=True)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5
    assert atlas2["tables"]["fct_sales"]["name"] == "fct_sales"

    # corpus_status 透出 adapter 类型
    cs = tools.corpus_status()
    assert cs["atlas"]["adapter_type"] == "sql_dir"
    assert cs["atlas"]["dialect"] == "postgres"
