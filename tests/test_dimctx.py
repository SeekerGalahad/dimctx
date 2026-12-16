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

from dimctx.core import complexity, detector, matrix, profiler  # noqa: E402
from dimctx import server, tools  # noqa: E402

# 图谱是可选依赖：CI 没有图谱 → 相关用例跳过；本地设 DIMCTX_TEST_ATLAS 指向图谱即可全跑
ATLAS = (os.environ.get("DIMCTX_TEST_ATLAS")
         or os.path.join(MOD, "..", "..", "docs", "大数据", "数据模型研读", "00_工程表图谱.json"))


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


# ---------- 0.3.0：search_canon 多目录 / frontmatter 去引号 ----------

def test_search_canon_multiple_dirs(tmp_path, monkeypatch):
    a, b, ghost = tmp_path / "a", tmp_path / "b", tmp_path / "ghost"
    a.mkdir()
    b.mkdir()
    (a / "scd.md").write_text(
        "---\ntitle: 'Slowly Changing Dimensions: Type 2'\ndate: '2008-08'\n---\n"
        "Slowly changing dimensions Type 2 uses a validity window and surrogate keys.\n", encoding="utf-8")
    (b / "matrix.md").write_text('---\ntitle: "Bus Matrix"\n---\nBus matrix conformed dimensions.\n',
                                 encoding="utf-8")
    monkeypatch.setenv("DIMCTX_CANON_DIR", os.pathsep.join([str(a), str(b), str(ghost)]))
    tools._INDEX = None
    try:
        assert tools.get_index().N == 2                      # 两个目录各一篇；不存在的目录被忽略
        hit = tools.search_canon("bus matrix conformed", 3)["hits"][0]
        assert hit["title"] == "Bus Matrix"                   # frontmatter 值两侧的引号已去掉
        scd = tools.search_canon("slowly changing type 2", 3)["hits"][0]
        assert scd["title"] == "Slowly Changing Dimensions: Type 2" and scd["date"] == "2008-08"
    finally:
        tools._INDEX = None


# ---------- 0.3.0：握手版本号 + 协议冒烟 ----------

def test_serverinfo_version_and_tools():
    import asyncio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def run():
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.path.join(MOD, "src")}
        params = StdioServerParameters(command=sys.executable, args=["-m", "dimctx.server"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                info = getattr(init, "server_info", None) or init.serverInfo   # 字段名 snake_case，serverInfo 是序列化别名
                return info, sorted(t.name for t in (await session.list_tools()).tools)

    info, names = asyncio.run(run())
    assert info.name == "dimctx"
    assert info.version == server._version() and info.version, "握手版本号应等于已安装包的元数据版本"
    assert names == ["analyze_table", "bus_matrix", "check_conformed_facts", "check_drift", "compare_overlays",
                     "corpus_status", "declaration_get", "declaration_set", "generate_abc_profile_sql", "list_tables",
                     "measure_sql", "project_summary", "search_canon", "zone_check"]


# ---------- 0.3.0：SCD 按原典三列签名判定 ----------

def _profile(cols):
    typ = lambda c: "datetime" if c.endswith(("_date", "_time", "_at")) else "varchar(64)"  # noqa: E731
    return profiler.profile_table("t", {c: {"type": typ(c), "comment": ""} for c in cols})


def test_detect_scd_type2_canon_signature():
    """原典 Type 2 三列：row effective date / row expiration date / current row indicator。"""
    p = _profile(["customer_id", "customer_name", "segment", "region", "effective_date", "expiration_date", "is_current"])
    r = detector.detect_scd(p, {c: {} for c in p["columns_order"]}, role="dimension")
    assert r["scd"] == "SCD2"
    assert r["columns"] == {"effective": ["effective_date"], "expiration": ["expiration_date"], "current": ["is_current"]}


def test_detect_scd_old_heuristic_retired():
    """旧判据「列名带 _v2/_prev/_old/_history 即 SCD2」是命名习惯，不是原典签名。"""
    p = _profile(["customer_id", "customer_name", "segment", "region", "price_v2", "note_old"])
    assert detector.detect_scd(p, {}, role="dimension")["scd"] != "SCD2"


def test_detect_scd_not_for_fact_tables():
    """累积快照的起止里程碑不是 SCD2——SCD 是维度概念。"""
    r = detector.detect_scd(_profile(["order_no", "amount", "start_time", "end_time"]), {}, role="fact")
    assert r["scd"] == "不适用"


# ---------- 0.3.0：事实表的可更新键模型（类型债检查） ----------

def test_upsert_risk_three_verdicts():
    p = _profile(["batch_no", "qty", "product_date", "start_time", "end_time", "etl_time"])
    assert detector.upsert_risk(p, "UNIQUE", ["batch_no"], "RANGE(product_date)")["verdict"] == "accumulating_snapshot"
    p = _profile(["batch_no", "param_code", "value", "event_time"])
    r = detector.upsert_risk(p, "UNIQUE", ["batch_no", "param_code"], "")
    assert r["verdict"] == "type_debt_risk" and r["business_time_cols"] == ["event_time"]
    p = _profile(["stat_date", "line_code", "qty"])
    assert detector.upsert_risk(p, "PRIMARY", ["stat_date", "line_code"], "RANGE(stat_date)")["verdict"] == "periodic_snapshot"


def test_upsert_risk_scope_and_model():
    p = _profile(["batch_no", "value", "event_time"])
    assert detector.upsert_risk(p, "DUPLICATE", ["batch_no"], "") is None      # 不可更新键模型：不输出
    assert detector.upsert_risk(p, None, [], "") is None                       # 键模型未知：不输出
    assert detector.upsert_risk(p, "UNIQUE", ["batch_no"], "", "ods_param", "ODS 贴源")["verdict"] == "out_of_scope"
    assert detector.upsert_risk(p, "UNIQUE", ["batch_no"], "", "dws_batch_day")["verdict"] == "out_of_scope"


_DDL_TXN = ("CREATE TABLE dt_param (batch_no varchar(64), param_code varchar(32), param_value decimal(24,6), "
            "inspection_time datetime, etl_time datetime) ENGINE=OLAP UNIQUE KEY(batch_no, param_code) "
            "DISTRIBUTED BY HASH(batch_no) BUCKETS 4")


def test_parse_ddl_single_line_keeps_all_columns():
    """判例：按行取列定义时，单行 DDL 只剩第一列（5 列丢 4 列），旧用例因此空过。"""
    assert list(tools._parse_ddl(_DDL_TXN)) == ["batch_no", "param_code", "param_value", "inspection_time", "etl_time"]
    assert tools._ddl_meta(_DDL_TXN) == {"model": "UNIQUE", "keys": ["batch_no", "param_code"], "partition": ""}


def test_analyze_table_ddl_upsert_risk():
    r = tools.analyze_table(ddl=_DDL_TXN)
    assert r["role"] == "fact" and r["upsert_check"]["verdict"] == "type_debt_risk", r
    assert any("类型债风险" in s for s in r["signals"]) and r["scd_hint"] == "不适用"


def test_analyze_table_ddl_duplicate_key_not_flagged():
    r = tools.analyze_table(ddl=_DDL_TXN.replace("UNIQUE KEY", "DUPLICATE KEY"))
    assert r["role"] == "fact" and "upsert_check" not in r


# ---------- 0.3.0：真实图谱对拍（以 11 号人工重判为真值） ----------

@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
@pytest.mark.parametrize("table", ["dt_batch", "mdop_dt_batch", "dt_batch_v2", "dt_batch_time"])
def test_upsert_check_sure_accumulating_snapshots(table):
    """人工重判=确定的累积快照（键外有起止里程碑对）→ 不得误报。"""
    assert tools.analyze_table(table=table)["upsert_check"]["verdict"] == "accumulating_snapshot"


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_upsert_check_flags_type_debt_tables():
    """真实图谱类型债表（排除统一后切为 DUPLICATE 的 mdop_dt_iqc_param/dt_iqc_param）：凡被分类器判为事实表的必须全部命中。"""
    debt = ["dt_param", "dt_param_prod", "mdop_dt_param", "dt_iot_param", "mdop_dt_iot_param", "dt_nc", "mdop_dt_nc",
            "mdop_dt_iqc_param_v2", "mdop_dt_ipqc_param", "mdop_dt_iqc_lot_status_new",
            "mdop_dt_material_trace_batch"]
    flagged, skipped = [], []
    for t in debt:
        r = tools.analyze_table(table=t)
        if r["role"] != "fact":
            skipped.append(t)           # 分类器判成维（C13 已知的列特征歧义）：检查不运行
            continue
        assert r["upsert_check"]["verdict"] == "type_debt_risk", (t, r)
        assert any("类型债风险" in s for s in r["signals"]), t
        flagged.append(t)
    assert len(flagged) >= 10 and len(skipped) <= 1, (flagged, skipped)


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_upsert_check_scope_and_non_updatable():
    assert "upsert_check" not in tools.analyze_table(table="mdop_dt_iqc_param")             # DUPLICATE：不可更新
    assert "upsert_check" not in tools.analyze_table(table="dt_iqc_param")                  # 视图委托 mdop_dt_iqc_param(DUPLICATE)
    assert "upsert_check" not in tools.analyze_table(table="dim_pub_factory_model_wide")    # 维表
    assert tools.analyze_table(table="ods_pe_batch")["upsert_check"]["verdict"] == "out_of_scope"                  # 贴源
    assert tools.analyze_table(table="dws_iot_param_batch_result")["upsert_check"]["verdict"] == "out_of_scope"     # ODS中间聚合


# ---------- 0.3.1 候选：前缀与角色矛盾（D5 接线）/ 粒度输出注记 / 队列口径的一致性事实 ----------

def test_naming_alignment_only_flags_fact_with_dim_prefix():
    assert "dim_" in detector.naming_alignment("dim_pub_batch_time_di", "fact")
    assert detector.naming_alignment("dt_batch", "fact") is None
    assert detector.naming_alignment("customers", "dimension") is None    # 命名约定各异：缺 dim_ 前缀不报噪声


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_analyze_table_flags_fact_living_in_dim_layer():
    """mdop 实例：dim_pub_batch_time_di 每批次一行、带三类时间的最早/最晚与 update_count——是批次时间快照却戴着 dim_ 前缀。"""
    r = tools.analyze_table(table="dim_pub_batch_time_di")
    assert r["role"] == "fact" and "累积快照" in r["naming_misalignment"]
    assert any("dim_" in s for s in r["signals"] if s.startswith("⚠ 前缀")), r["signals"]
    assert "业务术语" in r["grain_note"]
    assert "naming_misalignment" not in tools.analyze_table(table="dt_batch")


def test_conformed_facts_cohort_time_basis():
    """三张事实表都带「完单金额」——本例按提交日/支付日/完单日三种队列口径构造（口径系推断）：
    时间口径不同即不兼容，原典要求 differently named。"""
    rows = [{"name": "完单金额", "table": t, "definition": "sum(paid_amt)", "unit": "CNY",
             "filter": "status=done", "time_basis": tb}
            for t, tb in (("fact_ord_submit_order_di", "提交日"), ("fact_ord_payment_order_di", "支付日"),
                          ("fact_ord_down_order_di", "完单日"))]
    r = tools.check_conformed_facts(rows)
    assert r["incompatible"] == 1 and "differently named" in r["actions"][0]["action"]


# ---------- 0.3.2：列词表次序缺陷（度量后缀 vs 批次子串） ----------

def test_measure_suffix_beats_batch_substring():
    """判例：批次的模式是 `.*batch.*`（子串），度量的模式是词尾后缀。
    批次在前时 `batch_qty`/`batch_count` 被判成批次列，事实表因此少掉度量证据。"""
    assert profiler.classify_column("batch_qty", "decimal(19, 6)") == "measure"
    assert profiler.classify_column("batch_count", "int") == "measure"
    # 不含度量后缀的批次列仍归批次
    assert profiler.classify_column("batch_no", "varchar(64)") == "batch"
    assert profiler.classify_column("batch_log_id", "varchar(128)") == "batch"
    assert profiler.classify_column("inspection_lot_no", "varchar(32)") == "batch"


def test_measure_suffix_still_type_disambiguated():
    """度量排在批次之前，但不能吞掉文本型业务键：varchar 的 *_value 仍降为 code。"""
    assert profiler.classify_column("param_value", "varchar(64)") == "code"
    assert profiler.classify_column("batch_value", "varchar(32)") == "code"    # 命中度量后缀但非数值 → 按既有规则降为编码
    assert profiler.classify_column("batch_value_qty", "decimal(10, 2)") == "measure"


_P_DDL_BATCH_QTY = (
    "CREATE TABLE `mdop`.`dt_x` (\n"
    "  `batch_no` varchar(64) NULL COMMENT \"批次码\",\n"
    "  `process_code` varchar(32) NULL COMMENT \"工序编码\",\n"
    "  `ptime` datetime NULL COMMENT \"分区时间\",\n"
    "  `batch_qty` decimal(19, 6) NULL COMMENT \"批次生产数量\",\n"
    "  `actual_end_time` datetime NULL COMMENT \"结束时间\",\n"
    "  `etl_time` datetime NULL COMMENT \"ETL时间\"\n"
    ") ENGINE = OLAP UNIQUE KEY(`batch_no`, `process_code`, `ptime`)\n"
    "COMMENT 'X表' PARTITION BY RANGE(`ptime`) ()"
)


def test_ddl_batch_qty_counts_as_measure():
    """有 batch_qty 的表不该再被报「无度量列」，置信度也不该塌到 0.12。"""
    r = tools.analyze_table(ddl=_P_DDL_BATCH_QTY)
    assert r["role"] == "fact"
    assert not any(s == "无度量列" or s.startswith("无度量") for s in r["signals"]), r["signals"]
    assert any("度量列1个" in s for s in r["signals"]), r["signals"]
    assert r["confidence"] >= 0.5, r["confidence"]


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_real_atlas_dt_batch_confidence_recovers():
    """mdop 实况：dt_batch 有 batch_qty(decimal(19,6))，修前被报「无度量列」、置信度 0.12。"""
    r = tools.analyze_table(table="dt_batch")
    assert r["role"] == "fact"
    assert not any(s.startswith("无度量") for s in r["signals"]), r["signals"]
    assert r["confidence"] >= 0.6, r["confidence"]
    assert r["upsert_check"]["verdict"] == "accumulating_snapshot"   # 判定不变


# ---------- 0.4.0：项目级聚合 / 清单 / 声明读写 / 语料状态 ----------

@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_list_tables_filters_and_counts():
    r = tools.list_tables(layer="DT 结果", role="fact")
    assert r["counts"]["by_role"]["fact"] > 0
    assert all("DT 结果" in t["layer"] for t in r["tables"])
    assert all(t["role"] == "fact" for t in r["tables"])
    assert any(t["is_view"] and t["view_of"] == "mdop_dt_batch" for t in r["tables"] if t["table"] == "dt_batch")
    assert r["truncated"] is False


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_project_summary_matches_per_table_census():
    """汇总必须与逐表清点严格勾稽（不硬编码随图谱迭代波动的绝对数字）。"""
    import collections
    s = tools.project_summary(scope="modeling")
    layers = ("DT 结果表", "DWD 明细", "DWS 汇总", "DIM 维表")
    census = collections.Counter()
    debt, mis, zone_viols = [], [], []
    for name in tools.list_tables()["tables"]:
        if not any(k in name["layer"] for k in layers):
            continue
        if name.get("is_view"):
            continue
        census[name["role"]] += 1
        if name["verdict"] == "type_debt_risk":
            debt.append(name["table"])
        if name["naming_misalignment"]:
            mis.append(name["table"])
        if name.get("zone_verdict") == "violation":
            zone_viols.append(name["table"])
    assert s["counts"]["by_role"] == dict(census), (s["counts"], dict(census))
    assert s["type_debt"]["count"] == len(debt)
    assert s["naming_misalignment"]["count"] == len(mis)
    assert s["zone_violations"]["count"] == len(zone_viols)
    # 矩阵行数应排除 9 张 dt_* 视图，且不因 stationType1..10 爆炸或把 batch_qty 当维列
    ov = matrix.overview(tools._atlas())
    _, dim_cols, _ = matrix.build_grid(tools._atlas())
    assert s["matrix"] == {"rows": ov["rows"], "cols": ov["cols"], "cells_hit": ov["cells_hit"],
                           "inconsistent_dims": len(ov["inconsistent_dims"])}
    assert "batch_qty" not in dim_cols and not any(c.startswith("stationtype") for c in dim_cols)


def test_project_summary_all_scope_is_larger():
    if not os.path.exists(ATLAS):
        pytest.skip("图谱不存在")
    assert tools.project_summary(scope="all")["counts"]["tables"] > tools.project_summary()["counts"]["tables"]


def test_declaration_roundtrip_and_governance(tmp_path, monkeypatch):
    p = tmp_path / ".dimctx" / "declaration.yaml"
    monkeypatch.setenv("DIMCTX_DECLARATION", str(p))
    assert tools.declaration_get()["exists"] is False
    w = tools.declaration_set(table="dt_nc", process="生产批次出站",
                             grain="一行代表一个批次在一道工序上的一种不良记录", facts="nc_qty")
    assert w["written"] is True and w["gaps"] == []
    # 半填 → 留两条缺口，written=False
    w2 = tools.declaration_set(table="dt_param", process="参数采集")
    assert w2["written"] is False
    assert sorted(g["kind"] for g in w2["gaps"]) == ["facts_undeclared", "grain_undeclared"]
    got = tools.declaration_get()["tables"]
    assert got["dt_nc"]["grain"].startswith("一行代表")
    assert got["dt_param"] == {"process": "参数采集", "grain": "", "facts": ""}
    # 幂等：再写一次同样的内容不产生重复表
    tools.declaration_set(table="dt_nc", process="生产批次出站",
                          grain="一行代表一个批次在一道工序上的一种不良记录", facts="nc_qty")
    assert tools.declaration_get()["tables"]["dt_nc"]["facts"] == "nc_qty"


def test_declaration_grammar_matches_workbench_reader(tmp_path, monkeypatch):
    """跨仓契约：bus-matrix-workbench 的读取器只认「表名 2 空格、字段 4 空格 + 双引号」。"""
    p = tmp_path / "declaration.yaml"
    monkeypatch.setenv("DIMCTX_DECLARATION", str(p))
    tools.declaration_set(table="dt_nc", process="生产批次出站", grain="一行代表 x", facts="nc_qty")
    body = p.read_text(encoding="utf-8")
    assert "\n  dt_nc:\n" in body
    assert '\n    process: "生产批次出站"\n' in body
    assert '\n    grain: "一行代表 x"\n' in body
    assert '\n    facts: "nc_qty"\n' in body
    # 双引号会被工作台的正则截断，必须被替换掉
    tools.declaration_set(table="dt_x", process='有"引号"的过程')
    assert '"引号"' not in p.read_text(encoding="utf-8")


def test_declaration_ignores_foreign_shapes(tmp_path, monkeypatch):
    """别人的声明文件（非本工具形状）不应被误读成半空行。"""
    p = tmp_path / "declaration.yaml"
    p.write_text("tables:\n    dt_nc:\n        process: \"x\"\n", encoding="utf-8")
    monkeypatch.setenv("DIMCTX_DECLARATION", str(p))
    assert tools.declaration_get()["tables"] == {}


def test_corpus_status_without_corpus(monkeypatch):
    monkeypatch.setenv("DIMCTX_CANON_DIR", "")
    monkeypatch.setenv("DIMCTX_ANALYSIS_DIR", "")
    r = tools.corpus_status()
    assert r["index"]["docs"] == 0 and r["sources"] == {}
    assert any("DIMCTX_CANON_DIR" in m for m in r["missing"])


def test_corpus_status_with_tmp_corpus(tmp_path, monkeypatch):
    d = tmp_path / "canon"
    d.mkdir()
    (d / "a.md").write_text("---\ntitle: Foo\n---\nslowly changing dimension\n", encoding="utf-8")
    (d / "b.md").write_text("no frontmatter here\n", encoding="utf-8")
    monkeypatch.setenv("DIMCTX_CANON_DIR", str(d))
    monkeypatch.setenv("DIMCTX_ANALYSIS_DIR", "")
    tools.get_index.__globals__["_INDEX"] = None      # 语料换了，重建索引
    r = tools.corpus_status()
    assert r["index"]["docs"] == 2 and r["sources"] == {"canon": 2}
    assert r["missing"] == []


# ---------- 0.5.0：retest_ct / stationType / VIEW 识别 / zone_check ----------

def test_retest_ct_is_measure_and_station_slot_is_code():
    assert profiler.classify_column("retest_ct", "int") == "measure"
    assert profiler.classify_column("stationType1", "varchar(64)") == "code"
    assert profiler.classify_column("stationType10", "varchar(64)") == "code"


def test_zone_check_inline_ddl_catches_temp_in_solid_and_ods_no_partition():
    ddl_temp = (
        "CREATE TABLE `mdop`.`dt_batch_station_temp_partition` (\n"
        "  `batch_no` varchar(64), `stationType1` varchar(64)\n"
        ") ENGINE=OLAP DUPLICATE KEY(`batch_no`)"
    )
    zc = tools.zone_check(table="dt_batch_station_temp_partition", ddl=ddl_temp)
    assert zc["zone"] == "临时/中间表"

    from dimctx.core import zone as zmod
    z_solid_temp = zmod.zone_check_table("dt_batch_station_temp_partition", layer="DT 结果表（mdop 主数据层）")
    assert z_solid_temp["verdict"] == "violation"
    assert any(d["kind"] == "temp_in_solid" for d in z_solid_temp["details"])

    z_ods = zmod.zone_check_table("ods_pe_batch_events", layer="ODS 贴源", partition="")
    assert z_ods["verdict"] == "violation"
    assert any(d["kind"] == "ods_no_partition" for d in z_ods["details"])

    # mdop_ods.dws_iot_* 归入 ODS 贴源并报跨层命名错位，而非 DWS->DT 逆向流
    z_dws_iot = zmod.zone_check_table("dws_iot_param_batch_result", layer="ODS 贴源", db="mdop_ods")
    assert z_dws_iot["zone"] == "ODS 贴源" and z_dws_iot["tier"] == "命名错位"


@pytest.mark.skipif(not os.path.exists(ATLAS), reason="图谱不存在")
def test_zone_check_real_atlas_eliminates_false_dws_iot_reverse_edge():
    r = tools.zone_check(scope="all")
    assert r["table_count"] >= 400 and r["counts"]["violation"] > 0
    z_iot = tools.zone_check(table="dws_iot_param_batch_result")
    assert z_iot["zone"] == "ODS 贴源"
    assert not any(d["kind"] == "reverse_lineage_edge" and "DT" in d["evidence"] for d in z_iot["details"])
    dt_v = tools.analyze_table(table="dt_batch")
    assert dt_v.get("is_view") is True and dt_v.get("view_of") == "mdop_dt_batch"
    assert dt_v["zone_check"]["zone"] == "DT 对外视图层"


# ---------- 0.5.1：4 处对抗审查修复 + dt_* 物理/视图可选约定 ----------

def test_051_audit_time_excludes_created_updated_time():
    p = profiler.profile_table(
        "dim_iot_param_mapping",
        {
            "id": {"type": "bigint", "comment": ""},
            "param_code": {"type": "varchar(64)", "comment": ""},
            "param_name": {"type": "varchar(64)", "comment": ""},
            "created_time": {"type": "datetime", "comment": ""},
            "updated_time": {"type": "datetime", "comment": ""},
        },
    )
    assert detector.business_time_cols(p) == []
    role = detector.classify_role(p)
    assert role["role"] == "dimension"


def test_051_inline_create_view_parses_columns():
    ddl = (
        "CREATE OR REPLACE VIEW `dt_batch` (`batch_no`, `process_code`, `retest_ct`) AS "
        "SELECT `batch_no`, `process_code`, `retest_ct` FROM `mdop_dt_batch`"
    )
    r = tools.analyze_table(table="dt_batch_inline_test", ddl=ddl)
    assert r["role"] != "unknown"
    assert r["zone_check"]["is_view"] is True


def test_051_declaration_set_preserves_zone_and_extras(tmp_path, monkeypatch):
    decl_file = tmp_path / "declaration.yaml"
    decl_file.write_text(
        'tables:\n'
        '  dt_batch:\n'
        '    process: "投产"\n'
        '    grain: "一行=一批次工序"\n'
        '    facts: "retest_ct"\n'
        '    zone: "DT"\n'
        '    matrix_grid: "✓,✓"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("DIMCTX_DECLARATION", str(decl_file))
    tools.declaration_set(table="dt_batch", facts="retest_ct,batch_qty")
    saved = decl_file.read_text(encoding="utf-8")
    assert 'zone: "DT"' in saved
    assert 'matrix_grid: "✓,✓"' in saved
    got = tools.declaration_get(table="dt_batch")
    assert got["tables"]["dt_batch"].get("zone") == "DT"


def test_051_skip_historical_view_to_result_reverse_edge_and_optional_dt_physical():
    from dimctx.core import zone as zmod

    atlas = {
        "tables": {
            "dt_batch": {"layer": "DT 对外视图层", "db": "mdop", "is_view": True, "view_of": "mdop_dt_batch"},
            "mdop_dt_batch": {"layer": "DT 结果表（mdop 主数据层）", "db": "mdop", "is_view": False},
            "dt_direct_fact": {"layer": "DT 结果表（mdop 主数据层）", "db": "mdop", "is_view": False},
        },
        "lineage": {
            "clean_edges": [
                {"from": "dt_batch", "to": "mdop_dt_batch", "methods": ["sqlglot"]},
            ]
        },
    }
    rev = zmod.detect_reverse_edges(atlas)
    assert "dt_batch" not in rev and "mdop_dt_batch" not in rev
    # 结果表直接用 dt_* 而非 mdop_dt_* + VIEW 同样合规（可选约定，非硬性约束）
    z_direct = zmod.zone_check_table("dt_direct_fact", layer="DT 结果表（mdop 主数据层）", is_view=False)
    assert z_direct["verdict"] == "conform"
    assert "可选" in z_direct["convention_note"]


def test_p0_config_rule_levels_and_bridge_fact_detector(tmp_path, monkeypatch):
    # 1) 多批号血缘/桥接无度量事实表不再误判为 dimension
    p = profiler.profile_table(
        "dt_material_trace_batch",
        {
            "product_batch_no": {"type": "varchar(64)", "comment": ""},
            "material_supplier_batch_no": {"type": "varchar(64)", "comment": ""},
            "material_code": {"type": "varchar(64)", "comment": ""},
            "process_code": {"type": "varchar(32)", "comment": ""},
            "etl_time": {"type": "datetime", "comment": ""},
        },
    )
    role = detector.classify_role(p)
    assert role["role"] == "fact"

    # 2) 可配置规则级别（.dimctx/config.yaml）
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "rules:\n"
        "  ods_no_partition: ignore\n"
        "  naming_misalignment: violation\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DIMCTX_CONFIG", str(cfg))
    from dimctx.core import config as cmod, zone as zmod
    levels = cmod.load_rule_levels()
    z_ods = zmod.zone_check_table("ods_pe_batch_events", layer="ODS 贴源", partition="", rule_levels=levels)
    assert z_ods["verdict"] == "conform"
    z_dws = zmod.zone_check_table("dws_iot_param_batch_result", layer="ODS 贴源", db="mdop_ods", rule_levels=levels)
    assert z_dws["verdict"] == "violation"


def test_052_adversarial_fixes():
    # 1) profiler ct 词边界：product/defect 不再误判 measure
    assert profiler.classify_column("product", "varchar(64)") != "measure"
    assert profiler.classify_column("defect", "") != "measure"
    assert profiler.classify_column("retest_ct", "int") == "measure"

    # 2) 多表 DDL 与前导注释 CREATE VIEW 精确切分
    multi_ddl = (
        "-- header comment\n"
        "CREATE TABLE dim_supplier (supplier_code varchar(32), supplier_name varchar(64));\n"
        "CREATE TABLE dt_new_fact (batch_no varchar(64), retest_ct int, actual_end_time datetime);\n"
        "-- view comment\n"
        "CREATE OR REPLACE VIEW dt_new_view (batch_no, retest_ct) AS SELECT batch_no, retest_ct FROM dt_new_fact;\n"
    )
    rf = tools.analyze_table(table="dt_new_fact", ddl=multi_ddl)
    assert rf["role"] == "fact"
    rv = tools.analyze_table(table="dt_new_view", ddl=multi_ddl)
    assert rv["role"] != "unknown" and rv["zone_check"]["is_view"] is True

    # 3) detector batch_log_id 不触发桥接误判 + detect_scd 认 updated_time
    p_dim = profiler.profile_table(
        "dim_pub_batch_station_di",
        {
            "batch_no": {"type": "varchar(64)", "comment": ""},
            "batch_log_id": {"type": "bigint", "comment": ""},
            "stationType1": {"type": "varchar(64)", "comment": ""},
            "updated_time": {"type": "datetime", "comment": ""},
        },
    )
    assert detector.classify_role(p_dim)["role"] == "dimension"
    p_scd = profiler.profile_table(
        "dim_material",
        {
            "material_code": {"type": "varchar(64)", "comment": ""},
            "material_name": {"type": "varchar(128)", "comment": ""},
            "updated_time": {"type": "datetime", "comment": ""},
        },
    )
    assert detector.detect_scd(p_scd, {"material_code": {}, "material_name": {}, "updated_time": {}}, "dimension")["scd"] == "SCD1"

    # 4) complexity: simple CASE, CTE not subquery, COUNT(*) paren not closing subquery
    from dimctx.core import complexity as cpx
    sql = "WITH base AS (SELECT id FROM t) SELECT CASE status WHEN 1 THEN 'a' END FROM (SELECT COUNT(*) FROM (SELECT id FROM base) x) y"
    st = cpx.analyze_statement(sql)
    assert st["case_when"] == 1
    assert st["subq_depth"] == 2

    # 5) check_conformed_facts None == ""
    cf = tools.check_conformed_facts([
        {"name": "nc_qty", "table": "a", "definition": "sum", "unit": None, "filter": "", "time_basis": "day"},
        {"name": "nc_qty", "table": "b", "definition": "sum", "unit": "", "filter": None, "time_basis": "day"},
    ])
    assert cf["incompatible"] == 0



