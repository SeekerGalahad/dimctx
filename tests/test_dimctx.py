# SPDX-License-Identifier: AGPL-3.0-or-later
"""dimctx 核心与工具单测（判据 J-M2/M3/M4）。

运行：uv run --with pytest --with pydantic python -m pytest tests/ -q
"""

import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
MOD = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(MOD, "src"))

from dimctx.core import complexity, matrix  # noqa: E402
from dimctx import tools  # noqa: E402

ATLAS = os.path.join(MOD, "..", "..", "docs", "大数据", "数据模型研读", "00_工程表图谱.json")


@pytest.fixture(autouse=True)
def _set_env(monkeypatch):
    if os.path.exists(ATLAS):
        monkeypatch.setenv("DIMCTX_ATLAS", ATLAS)
    monkeypatch.delenv("DIMCTX_CANON_DIR", raising=False)


# ---------- J-M4：measure_sql ----------

def test_measure_sql_pass():
    r = tools.measure_sql("select batch_no, param_value from dt_param where ptime > '2026-01-01'")
    assert r["verdict"] == "PASS"
    assert r["join_depth"] == 0 and r["case_when"] == 0


def test_measure_sql_high():
    sql = ("select sum(case when a=1 then x else 0 end) + sum(sum(y)) from t "
           "join u on t.id=u.id join v on u.id=v.id join w on v.id=w.id")
    r = tools.measure_sql(sql)
    assert r["verdict"] == "HIGH", r
    assert r["agg_nest"] >= 1 and r["case_when"] >= 1 and r["join_depth"] >= 3


def test_measure_sql_med():
    sql = "select a from t where x in (select y from u)"
    r = tools.measure_sql(sql)
    assert r["verdict"] == "MED", r


# ---------- J-M2：analyze_table（图谱真值 30 表中抽 6 表） ----------

@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
@pytest.mark.parametrize("table,expect_role", [
    ("dt_batch", "fact"),
    ("dt_param", "fact"),
    ("dt_nc", "fact"),
    ("dim_pub_factory_model_wide", "dimension"),
])
def test_analyze_table_role(table, expect_role):
    r = tools.analyze_table(table=table)
    assert r["role"] == expect_role, (table, r)
    assert r["confidence"] >= 0.0


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_analyze_table_has_grain_and_cell():
    r = tools.analyze_table(table="dt_batch")
    assert r["grain"], "粒度键不应为空"
    assert "维度命中" in r["bus_matrix_cell"]


def test_analyze_table_ddl_mode():
    ddl = ("CREATE TABLE dt_x (batch_no varchar(64), param_code varchar(32), "
           "param_value decimal(24,6), ptime datetime, created_time datetime) "
           "DUPLICATE KEY(batch_no) DISTRIBUTED BY HASH(batch_no) BUCKETS 4")
    r = tools.analyze_table(ddl=ddl)
    assert r["role"] in ("fact", "dimension")
    assert r["grain"], r


def test_analyze_table_unknown():
    r = tools.analyze_table(table="no_such_table_xyz")
    assert r["role"] == "unknown"


# ---------- J-M3：search_canon（语料为空时的降级） ----------

def test_search_canon_without_corpus():
    r = tools.search_canon("slowly changing dimension")
    assert r["hits"] == []
    assert "DIMCTX_CANON_DIR" in r["note"]  # 提示自备语料，不报错


def test_search_canon_with_tmp_corpus(tmp_path, monkeypatch):
    d = tmp_path / "canon"
    d.mkdir()
    (d / "scd.md").write_text(
        "---\ntitle: Slowly Changing Dimensions\nurl: https://example.invalid/scd\ndate: 2008-08\n---\n"
        "Slowly changing dimensions Type 2 uses a validity window and surrogate keys.\n",
        encoding="utf-8")
    monkeypatch.setenv("DIMCTX_CANON_DIR", str(d))
    tools._INDEX = None  # 重置缓存
    r = tools.search_canon("slowly changing dimension type 2", 3)
    assert r["hits"], r
    assert r["hits"][0]["title"] == "Slowly Changing Dimensions"
    assert "Type 2" in r["hits"][0]["snippet"]
    tools._INDEX = None


def test_search_canon_chinese_tokens(tmp_path, monkeypatch):
    d = tmp_path / "canon2"
    d.mkdir()
    (d / "matrix.md").write_text("---\ntitle: 总线矩阵\n---\n一致性维度要求同名同定义同值域。\n",
                                 encoding="utf-8")
    monkeypatch.setenv("DIMCTX_CANON_DIR", str(d))
    tools._INDEX = None
    r = tools.search_canon("一致性维度", 3)
    assert r["hits"], r
    tools._INDEX = None


# ---------- bus_matrix ----------

@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_bus_matrix_table():
    r = tools.bus_matrix(table="dt_batch")
    assert r["hits"] > 0
    assert all(c["cell"] == "✓" for c in r["cells"])


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_bus_matrix_dim():
    r = tools.bus_matrix(dim="supplier")
    assert r["hits"] >= 1
    assert "实现" in r["note"]


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_bus_matrix_overview():
    r = tools.bus_matrix()
    assert r["hits"] > 0
    assert "行" in r["note"] and "列" in r["note"]


# ---------- 边界：无图谱/无语料不崩 ----------

def test_no_atlas_degrades(monkeypatch):
    monkeypatch.setenv("DIMCTX_ATLAS", "/nonexistent/atlas.json")
    r = tools.bus_matrix(table="dt_batch")
    assert r["note"], "缺图谱时应给出提示而非异常"


# ---------- core 纯函数 ----------

def test_matrix_pick_column_priority():
    bases = {"batch": ("varchar(32)", "batch_code"),
             "batch_no_type": ("varchar(8)", "batch_no_type_code"),
             "batch_no": ("varchar(64)", "batch_no")}
    assert matrix.pick_column(bases, "batch_no") == ("varchar(64)", "batch_no")  # 精确优先


def test_complexity_nested_select():
    r = complexity.analyze_statement("select * from (select * from (select 1) a) b")
    assert r["subq_depth"] == 2


# ---------- Tool 5：check_conformed_facts（2026-11-28 原典校准新增） ----------

def test_conformed_facts_identical():
    r = tools.check_conformed_facts([
        {"name": "nc_qty", "table": "dt_nc", "definition": "sum(nc_qty)", "unit": "pcs", "filter": "nc_status=confirm", "time_basis": "ptime"},
        {"name": "nc_qty", "table": "dt_batch", "definition": "sum(nc_qty)", "unit": "pcs", "filter": "nc_status=confirm", "time_basis": "ptime"},
    ])
    assert r["incompatible"] == 0
    assert r["groups"][0]["identical"] is True
    assert r["actions"] == []


def test_conformed_facts_incompatible_renamed():
    """mdop 活例：NC 不良率三处同构实现——若过滤条件不同，原典要求 differently named。"""
    r = tools.check_conformed_facts([
        {"name": "nc_rate", "table": "dt_batch", "definition": "sum(nc_qty)/batch_qty", "unit": "ratio", "filter": "all", "time_basis": "ptime"},
        {"name": "nc_rate", "table": "dt_station", "definition": "sum(nc_qty)/batch_qty", "unit": "ratio", "filter": "station_type=10", "time_basis": "ptime"},
    ])
    assert r["incompatible"] == 1
    assert len(r["actions"]) == 1
    assert "differently named" in r["actions"][0]["action"]


def test_conformed_facts_table_filter():
    r = tools.check_conformed_facts([
        {"name": "x", "table": "a", "definition": "1"},
        {"name": "x", "table": "b", "definition": "2"},
    ], table="a")
    assert r["groups"][0]["occurrences"] == 1
    assert r["incompatible"] == 0
