# SPDX-License-Identifier: AGPL-3.0-or-later
"""Phase 2 (dimctx 0.8.0) 单测：零额外 YAML 三向漂移引擎、多方言 ABC 值域画像 SQL 与 CLI。"""

import json
import os
import textwrap

import pytest

from dimctx import cli, tools
from dimctx.core import atlas as atlas_mod, drift, measure_sql
from dimctx.core.adapters.overlay_manifest_adapter import OverlayManifestAdapter


def _build_overlay_fixture(tmp_path):
    ddl_dir = tmp_path / "Database" / "DDL"
    sql_dir = tmp_path / "Database" / "SQL"
    ddl_dir.mkdir(parents=True)
    sql_dir.mkdir(parents=True)

    # 表 1：mdop_dt_nc（XM 少 id、且 amount 类型与 CQ 漂移、分桶数 8 vs 16、键模型 UNIQUE vs DUPLICATE）
    (ddl_dir / "xm_nc.sql").write_text(textwrap.dedent("""\
        CREATE TABLE mdop_dt_nc (
            batch_no VARCHAR(64),
            station_code VARCHAR(32),
            amount INT,
            create_time DATETIME
        ) UNIQUE KEY (batch_no)
        DISTRIBUTED BY HASH(batch_no) BUCKETS 8;
    """), encoding="utf-8")

    (ddl_dir / "cq_nc.sql").write_text(textwrap.dedent("""\
        CREATE TABLE mdop_dt_nc (
            id BIGINT,
            batch_no VARCHAR(64),
            station_code VARCHAR(32),
            amount BIGINT,
            gear VARCHAR(16),
            create_time DATETIME
        ) DUPLICATE KEY (id)
        DISTRIBUTED BY HASH(id) BUCKETS 16;
    """), encoding="utf-8")

    # 表 2：mdop_dt_param（共享 station_code + batch_no，用于测试 Method A/B/C）
    (ddl_dir / "xm_param.sql").write_text(textwrap.dedent("""\
        CREATE TABLE mdop_dt_param (
            batch_no VARCHAR(64),
            station_code VARCHAR(64),
            material_code VARCHAR(32),
            val DECIMAL(18, 4),
            create_time DATETIME
        ) UNIQUE KEY (batch_no)
        DISTRIBUTED BY HASH(batch_no) BUCKETS 16;
    """), encoding="utf-8")

    # 表 3：mdop_dt_iqc_param（无 batch_no，仅有 supplier_code + station_code，测试 C 法无公共键优雅跳过）
    (ddl_dir / "xm_iqc.sql").write_text(textwrap.dedent("""\
        CREATE TABLE mdop_dt_iqc_param (
            iqc_id BIGINT,
            station_code VARCHAR(32),
            create_time DATETIME
        ) UNIQUE KEY (iqc_id)
        DISTRIBUTED BY HASH(iqc_id) BUCKETS 8;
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
              XM: {ddl: "Database/DDL/xm_nc.sql", buckets: 8, status: verified_local}
              CQ: {ddl: "Database/DDL/cq_nc.sql", buckets: 16, status: verified_local}
              HZ: {ddl: null, status: missing_ddl}
          mdop_dt_param:
            view: dt_param
            bases:
              XM: {ddl: "Database/DDL/xm_param.sql", buckets: 16, status: verified_local}
          mdop_dt_iqc_param:
            view: dt_iqc_param
            bases:
              XM: {ddl: "Database/DDL/xm_iqc.sql", buckets: 8, status: verified_local}
          mdop_dt_ghost:
            view: dt_ghost
            bases:
              XM: {ddl: null, status: missing_ddl}
    """), encoding="utf-8")

    etl_yaml = sql_dir / "etl_task_manifest.yaml"
    etl_yaml.write_text(textwrap.dedent("""\
        tasks:
          XM:
            shadow_job:
              target_physical: mdop_dt_undeclared_shadow
              engine: doris_sql
              active: ""
    """), encoding="utf-8")

    return matrix_yaml, etl_yaml


def test_drift_detects_all_five_categories_and_exempts_gear(tmp_path):
    matrix_yaml, etl_yaml = _build_overlay_fixture(tmp_path)
    atlas = OverlayManifestAdapter(str(matrix_yaml), str(etl_yaml), repo_root=str(tmp_path)).load()

    # 线上快照：模拟线上多出一列 extra_online_col，且不含 gear（gear 应被豁免）
    snapshot = {
        "mdop_dt_nc": {
            "columns": {
                "id": "bigint",
                "batch_no": "varchar(64)",
                "station_code": "varchar(32)",
                "amount": "bigint",
                "create_time": "datetime",
                "extra_online_col": "varchar(16)",
            },
            "key_model": "DUPLICATE",
        }
    }
    report = drift.check_drift(atlas, env="ALL", online_snapshot=snapshot)
    kinds = {f["kind"] for f in report["findings"]}

    assert "declared_table_missing" in kinds       # mdop_dt_ghost / HZ 缺 DDL
    assert "undeclared_active_table" in kinds      # mdop_dt_undeclared_shadow
    assert "column_missing_or_extra" in kinds      # XM 缺 id & 线上多 extra_online_col
    assert "column_type_drift" in kinds            # amount INT vs BIGINT
    assert "key_model_or_bucket_drift" in kinds    # UNIQUE vs DUPLICATE + 8 vs 16 buckets

    # gear 不应出现在任何漂移证据中
    assert all("gear" not in f["evidence"] for f in report["findings"])

    assert drift.should_fail(report, fail_on="violation") is True
    assert drift.should_fail(report, fail_on="none") is False

    md = drift.format_drift_markdown(report)
    assert "# dimctx Drift Report" in md
    assert "undeclared_active_table" in md

    sarif = drift.format_drift_sarif(report)
    assert sarif["version"] == "2.1.0"
    assert len(sarif["runs"][0]["results"]) == report["summary"]["total"]


@pytest.mark.parametrize("dialect", ["doris", "duckdb", "snowflake"])
def test_measure_sql_multidialect_and_method_c_graceful_skip(tmp_path, dialect):
    matrix_yaml, etl_yaml = _build_overlay_fixture(tmp_path)
    atlas = OverlayManifestAdapter(str(matrix_yaml), str(etl_yaml), repo_root=str(tmp_path)).load()

    res = measure_sql.generate_abc_profile_sql(
        atlas,
        tables=["mdop_dt_nc", "mdop_dt_param", "mdop_dt_iqc_param"],
        dims=["station"],
        dialect=dialect,
    )
    assert res["dialect"] == dialect
    assert res["sqlglot_verified"] is True
    assert res["query_count"] >= 4

    methods = {q["method"] for q in res["queries"]}
    assert "A_domain_overlap" in methods
    assert "B_type_and_null_profile" in methods
    assert "C_content_consistency" in methods

    # mdop_dt_nc vs mdop_dt_param 有公共键 batch_no → 生成 Method C
    c_queries = [q for q in res["queries"] if q["method"] == "C_content_consistency"]
    assert any(q["join_key"] == "batch_no" for q in c_queries)

    # mdop_dt_iqc_param 无 batch_no → 与其它表无公共业务键，优雅跳过（绝不硬编码 batch_no 报错）
    assert res["skipped_count"] >= 1
    assert any("mdop_dt_iqc_param" in sk["tables"] for sk in res["skipped"])
    assert "[SKIP C_content_consistency]" in res["sql"]

    # B 法包含 null_ratio 与 width_util_ratio
    b_sql = "\n".join(q["sql"] for q in res["queries"] if q["method"] == "B_type_and_null_profile")
    assert "null_ratio" in b_sql.lower()
    assert "width_util_ratio" in b_sql.lower()


def test_cli_drift_and_measure_exit_codes(tmp_path, monkeypatch, capsys):
    matrix_yaml, etl_yaml = _build_overlay_fixture(tmp_path)
    monkeypatch.setenv("DIMCTX_MANIFEST", f"{matrix_yaml}{os.pathsep}{etl_yaml}")
    monkeypatch.delenv("DIMCTX_ATLAS", raising=False)
    atlas_mod._MEM_CACHE.clear()
    tools._REV_CACHE.update({"fp": None, "rev": {}})

    # 1) drift 命中 violation → exit code 1
    rc_fail = cli.run_cli(["drift", "--format", "json", "--fail-on", "violation"])
    assert rc_fail == 1
    out = json.loads(capsys.readouterr().out)
    assert out["failed"] is True
    assert out["summary"]["total"] >= 4

    # 2) drift --fail-on none → exit code 0 + SARIF 输出合法
    rc_ok = cli.run_cli(["drift", "--format", "sarif", "--fail-on", "none"])
    assert rc_ok == 0
    sarif = json.loads(capsys.readouterr().out)
    assert sarif["version"] == "2.1.0"

    # 3) measure CLI 输出合法 SQL 且退出码 0
    rc_m = cli.run_cli(["measure", "--tables", "mdop_dt_nc,mdop_dt_param", "--dims", "station", "--dialect", "duckdb"])
    assert rc_m == 0
    sql_out = capsys.readouterr().out
    assert "dimctx ABC Value-Domain Profile SQL (dialect=duckdb)" in sql_out
    assert "sqlglot_verified=True" in sql_out
