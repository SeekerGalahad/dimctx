# SPDX-License-Identifier: AGPL-3.0-or-later
"""zone——架构分区合规检查核（纯函数，无外部/IDE 依赖）。

依据 Kimball 架构图分区准入准则 + 视图/物理分层边界：
  1. 实线对外区（DT/DWD/DWS/DIM/ODS）不得混入临时表/影子表（_temp 不锚尾以拦截 _temp_partition、shadow）；
  2. DIM 维表不得是事实角色（排除定长槽位扩展维度等纯维表）；
  3. ODS 贴源层缺失分区键提示不可重放/重跑风险（区分静态字典配置镜像）；
  4. ODS 中间聚合表（db=mdop_ods 或 dws_iot_*）归 ODS 贴源，不误判为展现层 DWS 逆流；
  5. 视图（is_view=true）归对外视图层，与底层物理表不重复计为物理建模对象或逆向边；
  6. clean_edges zone→zone 方向须符合上游→下游白名单（ALLOWED_FLOWS）。
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

EXPECTED_FORMS = {
    "ODS 贴源": "实线框·对外不可见；承接源数据与持久存储，应具备分区策略。",
    "DWD 明细": "实线框·对外可见；原子业务事实表（最细粒度）。",
    "DWS 汇总": "实线框·对外可见；一致性上卷聚合数据集，不应是加工辅助日志。",
    "DT 结果表（mdop 主数据层）": "实线框·对外可见；物理结果表写入端。",
    "DT 对外视图层": "实线框·对外查询视图契约（VIEW → 物理结果表），非独立物理表。",
    "DIM 维表": "实线框·对外可见；维度表与字典码表，不应是度量聚合事实。",
    "ETL 框架元数据": "对内（框架内部）·调度/账本表，不在对外业务区。",
    "Flink 接入/Sink": "对内（接入层）·ODS 前置或流式汇表。",
    "MES 源表": "对内（源系统）·不在数仓建模区。",
    "源系统侧": "对内（源系统）·不在数仓建模区。",
    "临时/中间表": "虚线框·对内·单任务私有·不可复用。",
    "未分层": "未归层·需明确架构区归属。",
}

ALLOWED_FLOWS = {
    ("MES 源表", "ODS 贴源"),
    ("MES 源表", "Flink 接入/Sink"),
    ("源系统侧", "ODS 贴源"),
    ("源系统侧", "Flink 接入/Sink"),
    ("Flink 接入/Sink", "ODS 贴源"),
    ("ODS 贴源", "DIM 维表"),
    ("ODS 贴源", "DWD 明细"),
    ("ODS 贴源", "DWS 汇总"),
    ("ODS 贴源", "DT 结果表（mdop 主数据层）"),
    ("ODS 贴源", "DT 对外视图层"),
    ("DIM 维表", "DWD 明细"),
    ("DIM 维表", "DWS 汇总"),
    ("DIM 维表", "DT 结果表（mdop 主数据层）"),
    ("DIM 维表", "DT 对外视图层"),
    ("DWD 明细", "DWS 汇总"),
    ("DWD 明细", "DT 结果表（mdop 主数据层）"),
    ("DWD 明细", "DT 对外视图层"),
    ("DT 结果表（mdop 主数据层）", "DWS 汇总"),
    ("DT 结果表（mdop 主数据层）", "DT 对外视图层"),
    ("DT 对外视图层", "DT 对外视图层"),
    ("临时/中间表", "ODS 贴源"),
    ("临时/中间表", "DIM 维表"),
    ("临时/中间表", "DWD 明细"),
    ("临时/中间表", "DWS 汇总"),
    ("临时/中间表", "DT 结果表（mdop 主数据层）"),
}

_TEMP_OR_BAK_RE = re.compile(r"(?:_temp\b|_temp_|_bak\b|_bak_|^tmp_|^etl_tmp_|_test\b)", re.I)
_DICT_ODS_RE = re.compile(
    r"(?:_conf_|conf_|dict|manual|catalog|mapping|reason|type$|rule|config|"
    r"line_base|station_map|material$|process$|equipment$|factory|workshop|supplier|customer)",
    re.I,
)
_AUX_DWS_RE = re.compile(r"(?:trigger_detail|trigger_log|file_collect_stats|processed_id|dedup|exception)", re.I)


def effective_zone(name: str, layer: str = "", db: str = "", is_view: bool = False) -> str:
    """结合库名/视图标记/命名特征确定有效架构区（02b 分区）。"""
    lay = layer or "未分层"
    db_l = (db or "").lower()
    if is_view and ("DT" in lay or name.startswith("dt_") or name.startswith("v_batch")):
        return "DT 对外视图层"
    if _TEMP_OR_BAK_RE.search(name):
        return "临时/中间表"
    if "DIM" in lay:
        return "DIM 维表"
    if "ADS" in lay or name.lower().startswith("ads_"):
        return "ADS 应用层"
    if db_l == "mdop_ods" or name.startswith("dws_iot_"):
        return "ODS 贴源"
    return lay


def _infer_layer_for_ddl(name: str, explicit_layer: str = "") -> str:
    if explicit_layer:
        return explicit_layer
    n = name.lower()
    if re.match(r"^(?:pre_)?dt_.*(?:_tmp$|_temp$|_temp_partition$)|^dt_temp_|^(?:etl_)?tmp_|_tmp$", n):
        return "临时/中间表"
    if re.match(r"^(?:mdop_)?ods_|^dws_iot_", n):
        return "ODS 贴源"
    if re.match(r"^(?:mdop_)?dim_", n):
        return "DIM 维表"
    if re.match(r"^(?:mdop_)?dwd_", n):
        return "DWD 明细"
    if re.match(r"^(?:mdop_)?dws_", n):
        return "DWS 汇总"
    if re.match(r"^(?:mdop_)?dt_", n):
        return "DT 结果表（mdop 主数据层）"
    return "未分层"


def zone_check_table(
    name: str,
    layer: str = "",
    db: str = "",
    model: str = "",
    partition: str = "",
    columns: Optional[Dict[str, Any]] = None,
    is_view: bool = False,
    view_of: str = "",
    role: str = "",
    reverse_edges: Optional[List[Dict[str, Any]]] = None,
    rule_levels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """检查单表的架构分区合规性，返回结构化判定（conform / warning / violation）。"""
    eff_layer = _infer_layer_for_ddl(name, layer)
    zone = effective_zone(name, eff_layer, db=db, is_view=is_view)
    expected = EXPECTED_FORMS.get(zone, EXPECTED_FORMS.get(eff_layer, ""))
    details: List[Dict[str, str]] = []
    verdict = "conform"
    tier = ""
    levels = rule_levels or {}

    def flag(kind: str, evidence: str, level: str = "violation", t_label: str = "真违规") -> None:
        nonlocal verdict, tier
        eff_level = levels.get(kind, level)
        if eff_level == "ignore":
            return
        details.append({"kind": kind, "evidence": evidence, "level": eff_level})
        if eff_level == "violation":
            verdict = "violation"
            if not tier or t_label == "真违规":
                tier = t_label
        elif eff_level == "warning" and verdict == "conform":
            verdict = "warning"
            if not tier:
                tier = t_label

    if is_view:
        details.append({
            "kind": "view_alias",
            "evidence": f"视图 {name} → 物理表 {view_of or '?'}（对外查询契约层）",
            "level": "info",
        })
    else:
        solid_modeling = any(k in eff_layer for k in ("DT", "DIM", "DWD", "DWS", "ODS"))
        # 1. 临时/影子表驻留实线区（_temp 不锚尾以拦截 _temp_partition）
        if solid_modeling and _TEMP_OR_BAK_RE.search(name):
            flag("temp_in_solid", f"表名 {name} 含临时/备份标记但 layer={eff_layer}", "violation", "真违规")
        elif solid_modeling and "shadow" in name.lower():
            flag("shadow_in_solid", f"影子表 {name} 驻留实线区（{eff_layer}）", "violation", "真违规")

        # 2. DIM 层事实角色（排除槽位工位维）
        if "DIM" in eff_layer and role == "fact" and "station" not in name.lower():
            flag("dim_fact_role", f"表 {name} 角色判为 fact（或 AGGREGATE 模型）但位于 DIM 维表层",
                 "violation", "命名错位")

        # 3. ODS 域内 dws_iot_* 命名错位（非展现层 DWS 倒灌）
        if name.lower().startswith("dws_iot_") and ((db or "").lower() == "mdop_ods" or "ODS" in zone):
            flag("naming_misalignment", f"{name} 驻留 mdop_ods 实为 ODS 中间聚合，却使用 dws_ 前缀",
                 "violation", "命名错位")

        # 4. ODS 缺失分区键
        if eff_layer == "ODS 贴源" and not partition and not name.lower().startswith("dws_iot_"):
            if _DICT_ODS_RE.search(name):
                flag("ods_dict_no_partition", f"ODS 静态字典/配置镜像 {name} 无分区（历史遗留可豁免）",
                     "warning", "历史遗留可解释")
            else:
                flag("ods_no_partition", f"ODS 运营事件/台账表 {name} 缺失分区键，不可重放/重跑",
                     "violation", "真违规")

        # 5. DWS 加工辅助（非 mdop_ods.dws_iot_* 的残留）
        if "DWS" in eff_layer and not name.lower().startswith("dws_iot_"):
            if _AUX_DWS_RE.search(name):
                flag("dws_auxiliary", f"表 {name} 处于 DWS 汇总层但语义属采集/触发日志", "violation", "命名错位")
            elif columns and ("detail" in name.lower() or "incoming_inspection_result" in name.lower()):
                flag("dws_detail_misaligned", f"表 {name} 名为 DWS 汇总但粒度偏向来料明细", "violation", "命名错位")

        # 6. 临时/未分层缺区警告
        if eff_layer in ("临时/中间表", "未分层") and verdict == "conform":
            flag("non_modeling_zone", f"表 {name} 位于 {eff_layer}（对内/待明确分区归属）", "warning", "历史遗留可解释")

        for e in reverse_edges or []:
            flag("reverse_lineage_edge",
                 f"血缘流向超出白名单：{e['from']}({e['from_zone']}) → {e['to']}({e['to_zone']})",
                 "violation" if e.get("has_sql") else "warning",
                 "真违规" if e.get("has_sql") else "命名错位")

    return {
        "table": name,
        "layer": eff_layer,
        "zone": zone,
        "expected_form": expected,
        "verdict": verdict,
        "tier": tier,
        "is_view": bool(is_view),
        "view_of": view_of or "",
        "convention_note": "dt_* 视图代理 vs 直用 dt_* 物理结果表属可选工程约定，非硬性约束。",
        "details": details,
    }


def detect_reverse_edges(atlas: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """从图谱 lineage.clean_edges 提取超出 ALLOWED_FLOWS 的逆向边候选，按涉事表索引。"""
    tables = atlas.get("tables") or {}
    clean_edges = (atlas.get("lineage") or {}).get("clean_edges") or []
    zone_map = {
        n: effective_zone(n, (i or {}).get("layer", ""), db=(i or {}).get("db", ""), is_view=bool((i or {}).get("is_view")))
        for n, i in tables.items()
    }
    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for edge in clean_edges:
        s, t = edge.get("from", ""), edge.get("to", "")
        if s not in zone_map or t not in zone_map:
            continue
        sz, tz = zone_map[s], zone_map[t]
        if sz == tz or "未分层" in (sz, tz) or "ETL 框架" in (sz, tz):
            continue
        if sz == "DT 对外视图层" and tz == "DT 结果表（mdop 主数据层）":
            continue  # 迁移脚本历史切表边（CREATE VIEW dt_* → mdop_dt_*），非运行期逆流
        if (sz, tz) not in ALLOWED_FLOWS:
            methods = edge.get("methods") or []
            item = {
                "from": s, "to": t, "from_zone": sz, "to_zone": tz,
                "methods": methods,
                "has_sql": any(m in ("regex", "sqlglot", "view") for m in methods),
            }
            by_table.setdefault(s, []).append(item)
            if t != s:
                by_table.setdefault(t, []).append(item)
    return by_table
