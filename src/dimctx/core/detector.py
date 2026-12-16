#!/usr/bin/env python3
"""detector——C13 M1/M2：五探测器（D1-D5，盲测纪律：只看列特征，不看 layer/keys）。

D1 事实/维度划分（评分制）  D2 粒度候选键（业务标识启发）
D3 SCD 类型                 D4 总线矩阵一致性
D5 命名对齐
"""
# SPDX-License-Identifier: AGPL-3.0-or-later

import re
from typing import Any, Dict, List, Optional

from . import profiler

AUDIT_TIME = re.compile(
    r"^(create_time|update_time|created_time|updated_time|etl_time|created_at|updated_at|sync_time)$",
    re.I,
)
# origin/source=U06 合并键判例（工厂维度三套表示合并 → origin_system 是合并维度业务键）
GRAIN_HINT = re.compile(r"(material|product|station|process|factory|workshop|line|group|base|supplier|vendor|param|equipment|origin|source)", re.I)


def business_time_cols(p: Dict[str, Any]) -> List[str]:
    """业务时间列（排除审计列）——事实表的强信号（U12 时间片判例）。"""
    return [c for c in p.get("time_cols", []) if not AUDIT_TIME.match(c)]


_TRACE_EVENT_TABLE_RE = re.compile(r"(?:trace|marking|consum|lineage|audit_log|event_log)", re.I)
_OBT_NAME_RE = re.compile(r"^(?:obt_|mart_.*_wide|mdop_dt_(?:batch|param|iot_param|ipqc_param|iqc_param|nc)$)", re.I)
_STAGING_NAME_RE = re.compile(r"^(?:stg_|ods_|src_|raw_)", re.I)
_TEMP_NAME_RE = re.compile(r"(?:^tmp_|^dt_temp_|_temp\b|_temp_)", re.I)


def classify_role(
    p: Dict[str, Any],
    *,
    layer: str = "",
    is_view: bool = False,
    modeling_profile: str = "hybrid_obt",
) -> Dict[str, Any]:
    """D1：事实/维度划分（评分制）+ 2026 细粒度角色（role_detail）。

    向后兼容保证：`role` 保持经典二元口径（fact / dimension），同时输出 `role_detail`
    区分 obt_wide_table / view_contract / audit_trace_fact / staging / runtime_temp。
    """
    signals: List[str] = []
    bt = business_time_cols(p)
    measures = p.get("measure_cols", [])
    batches = p.get("batch_cols", [])
    tname = (p.get("table") or "").lower()

    dim_score = 0.0
    fact_score = 0.0
    if p["desc_ratio"] >= 0.12:
        dim_score += 2.0
        signals.append(f"desc_ratio={p['desc_ratio']}")
    if not measures:
        dim_score += 1.5
        signals.append("无度量列")
    if not bt:
        dim_score += 1.5
        signals.append("无业务时间列")
    if p["n_cols"] <= 25:
        dim_score += 0.5

    if measures:
        fact_score += min(len(measures), 3) * 0.8
        signals.append(f"度量列{len(measures)}个")
    if bt:
        fact_score += 2.0
        signals.append(f"业务时间{bt[:2]}")
    if batches:
        fact_score += 1.5
        signals.append(f"批次列{batches[:2]}")
        biz_batches = [c for c in batches if c.lower() not in {"batch_log_id", "id"}]
        if len(biz_batches) >= 2 and p["desc_ratio"] < 0.12:
            fact_score += 2.5
            signals.append("多批号血缘/桥接事实")

    # 制造追溯/打标事件事实补偿（Phase 0 判例：mdop_dt_material_trace_batch 与 mdop_dt_marking
    # 含批次事件与追溯/打标标识但无传统数值度量，避免被纯星型启发式误判为 dimension）
    is_trace_event = False
    if batches and _TRACE_EVENT_TABLE_RE.search(tname):
        is_trace_event = True
        fact_score += 2.5
        signals.append("批次追溯/打标事件事实")

    if p["numeric_ratio"] >= 0.25:
        fact_score += 0.5
    if p["n_cols"] > 25:
        fact_score += 0.5

    role = "fact" if fact_score > dim_score else "dimension"

    # 细粒度角色 role_detail（面向 2026 Hybrid OBT / View-Contract / Staging 场景）
    if _TEMP_NAME_RE.search(tname) or "临时" in (layer or ""):
        role_detail = "runtime_temp"
    elif is_view and ("视图" in (layer or "") or tname.startswith("dt_")):
        role_detail = "view_contract"
    elif _STAGING_NAME_RE.match(tname) or (layer or "") == "ODS 贴源":
        role_detail = "staging"
    elif is_trace_event:
        role_detail = "audit_trace_fact"
    elif (
        role == "fact"
        and modeling_profile != "pure_kimball"
        and (
            _OBT_NAME_RE.match(tname)
            or (p["n_cols"] >= 20 and p["desc_ratio"] >= 0.08 and any(k in (layer or "") for k in ("DT", "DWS", "汇总", "serving")))
        )
    ):
        role_detail = "obt_wide_table"
    else:
        role_detail = role

    return {
        "role": role,
        "role_detail": role_detail,
        "fact_score": round(fact_score, 2),
        "dim_score": round(dim_score, 2),
        "signals": signals,
    }


# D2 前导键列前缀（M1-r7）：业务键列族 *_code/*_no/*_id + time/batch + 枚举 flag(type/role/...)。
# 不读 keys 真值——只用 DDL 列声明序：建模表惯把主键/业务键列排在列定义最前。
_GRAIN_SEM = {"code", "batch", "time", "flag"}
_GRAIN_HINT = re.compile(r"(category|role|type|key|system|side|status|source|file|_no)", re.I)
# 纯物理/审计列：前导段遇到即跳过（create_time 可能是业务事件时间，不在此列）
_NON_GRAIN = re.compile(r"^(id|update_time|updated_time|etl_time|etl_date|sync_time|sync_version)$", re.I)
_GRAIN_CAP = 5


def _leading_grain(p: Dict[str, Any]) -> List[str]:
    """从 DDL 列声明序前导段抽业务键列（复合 UK 的 *_no 序号列族一并捕获）。"""
    order = p.get("columns_order", [])
    if not order:
        return []
    sem: Dict[str, str] = {}
    for bucket, cols in p.get("semantic", {}).items():
        for c in cols:
            sem[c] = bucket
    grain: List[str] = []
    for c in order:
        if _NON_GRAIN.match(c):
            continue
        s = sem.get(c, "other")
        if s in _GRAIN_SEM or (s == "other" and _GRAIN_HINT.search(c)):
            grain.append(c)
        else:
            break
        if len(grain) >= _GRAIN_CAP:
            break
    return grain


def guess_grain(p: Dict[str, Any], role: Optional[str] = None) -> List[str]:
    """D2：粒度候选键（前导键列前缀优先，按角色分化兜底；不看 keys 真值）。

    前导段存在键列时即以其为粒度——图谱建模表惯把主键列置于列定义最前，
    覆盖复合 UK（dt_iqc_incoming 5 列 *_no 序号族）。无前导键列时才回落角色规则。
    """
    lead = _leading_grain(p)
    if lead:
        return lead
    if role is None:
        role = classify_role(p)["role"]
    if role == "dimension":
        # 维度粒度=业务键（与真值清洗口径对称：代理键 id 非粒度声明）——
        # mapping 类取 code 对（source/output_param_code 族），枚举类取 code/type/role 列
        cand = [c for c in p.get("code_cols", []) if not AUDIT_TIME.match(c)]
        # hint 命中优先 + 收窄到 ≤3（M1-r3 判例：多猜列拉低 IoU——维度业务键取最小组合倾向）
        hinted = [c for c in cand if GRAIN_HINT.search(c)]
        plain = [c for c in cand if not GRAIN_HINT.search(c)]
        flagged = [c for c in p.get("flag_cols", [])
                   if re.search(r"(type|role|category|key|system|side)", c, re.I)]
        guess = (hinted + plain + flagged)[:4]
        if guess:
            return sorted(set(guess))
        return ["id"] if "id" in {c.lower() for c in _all_cols(p)} else []
    grain: List[str] = []
    bt = business_time_cols(p)
    if bt:
        grain.append(bt[0])  # 业务时间窗通常是粒度一部分（U12 时间片）
    grain.extend(p.get("batch_cols", [])[:2])
    for c in p.get("code_cols", []):
        if GRAIN_HINT.search(c) and c not in grain and len(grain) < 5:
            grain.append(c)
    return grain


def _all_cols(p: Dict[str, Any]) -> List[str]:
    """画像内全部列名（semantic 各桶并集）。"""
    out: List[str] = []
    for cols in p.get("semantic", {}).values():
        out.extend(cols)
    return out


# D3：SCD 类型——按原典 Type 2 三列签名判定（2026-11-28 改；旧判据「列名含 _v2/_prev/_old/_history」
# 是命名习惯而非原典签名，已废弃）。原典（Kimball Dimensional Modeling Techniques, Type 2: Add New Row）：
#   1) row effective date   2) row expiration date   3) current row indicator
_SCD2_EFFECTIVE = re.compile(r"effective|valid_from|validity_start|valid_start|(^|_)(start|begin)(_|$)", re.I)
_SCD2_EXPIRE = re.compile(r"expir|valid_to|valid_until|validity_end|valid_end|(^|_)(end|until|thru)(_|$)", re.I)
_SCD2_CURRENT = re.compile(
    r"^(is_)?current(_(row|flag|ind|indicator|record|version|yn))?(_flag|_ind|_indicator)?$"
    r"|^current_yn$|^row_current(_flag|_ind)?$"
    r"|^(is_)?(latest|active)(_row)?(_flag|_ind|_indicator)?$", re.I)
_TEMPORAL_TYPE = re.compile(r"^(date|datetime|timestamp|time)", re.I)


def _is_temporal(name: str, meta: Dict[str, Any], time_cols: set) -> bool:
    """列名像时间（画像词表）或类型是日期时间——生效/失效列只在这里面找，免得 start_station 之类混入。"""
    return name in time_cols or bool(_TEMPORAL_TYPE.match((meta or {}).get("type", "") or ""))


def detect_scd(p: Dict[str, Any], columns: Dict[str, Dict[str, Any]],
               role: Optional[str] = None) -> Dict[str, Any]:
    """D3：SCD 类型判定（只对维度表；按原典 Type 2 三列签名）。

    role="fact" 时判「不适用」——SCD 是维度概念；事实表的行改写属累积快照（合法）或类型债
    （见 upsert_risk），拿生效/失效列去套会把累积快照的里程碑误判成 SCD2。
    """
    if role == "fact":
        return {"scd": "不适用", "why": "SCD 是维度概念；事实表的行改写请看 upsert_check（累积快照/周期快照/类型债）"}
    time_cols = set(p.get("time_cols", []))
    cols = list(columns)
    temporal = [c for c in cols if _is_temporal(c, columns.get(c) or {}, time_cols)]
    eff = [c for c in temporal if _SCD2_EFFECTIVE.search(c)]
    exp = [c for c in temporal if _SCD2_EXPIRE.search(c)]
    cur = [c for c in cols if _SCD2_CURRENT.match(c)]
    if eff and exp:
        got = f"生效 {eff[0]}、失效 {exp[0]}"
        got += f"、当前行标志 {cur[0]}" if cur else "（无当前行标志列，当前行可由失效日期推断）"
        return {"scd": "SCD2", "why": f"命中原典 Type 2 签名：{got}",
                "columns": {"effective": eff, "expiration": exp, "current": cur}}
    if cur:
        return {"scd": "未判定", "why": f"只有当前行标志列 {cur[0]}，缺生效/失效日期——Type 2 须三列齐备"}
    lower = {c.lower() for c in cols}
    if {"update_time", "updated_time", "updated_at"} & lower and p["desc_ratio"] >= 0.08:
        return {"scd": "SCD1", "why": "有 update 时间且描述列丰富（属性就地覆盖形态）"}
    return {"scd": "未判定", "why": "变更列特征不足，人工定"}


# 事实表的可更新键模型检查（2026-11-28）。原典（Kimball Dimensional Modeling Techniques）：
#   "the accumulating fact table row is revisited and updated. This consistent updating… is unique among
#    the three types of fact tables"；累积快照的判据是 "a date foreign key for each critical milestone"。
_UPDATABLE_MODELS = {"UNIQUE", "PRIMARY"}   # Doris UNIQUE / PRIMARY KEY：同键重写
_AUDITISH = re.compile(r"^(create|created|update|updated|modify|modified|insert|load|etl|sync|write)"
                       r"_(time|date|at|ts)$|^ptime$", re.I)
_MILE_START = re.compile(r"(^|_)(start|begin)(_|$)", re.I)
_MILE_END = re.compile(r"(^|_)(end|finish|close|closed|complete|completion)(_|$)", re.I)
# 类型规则只约束「原子业务事实表」：贴源（ODS）/ 汇总（DWS·ADS）/ 维度 / 系统与元数据表按键重写是常态。
# 先看图谱 layer 关键字，再看表名前缀（DDL 模式没有 layer）。
_OUT_OF_SCOPE_LAYER = re.compile(
    r"ods|贴源|stg|staging|raw|flink|sink|cdc|元数据|metadata|dws|汇总|聚合|agg|ads|dim|维表|未分层|unlayered", re.I)
_OUT_OF_SCOPE_NAME = re.compile(
    r"^(ods|stg|staging|raw|dws|ads|agg|dm|dim|etl|meta|tmp|temp|lineage|alert|ingestion|worker|sys|system)_", re.I)


def upsert_risk(p: Dict[str, Any], model: Optional[str], keys: Optional[List[str]],
                partition: Optional[str], name: str = "", layer: str = "") -> Optional[Dict[str, Any]]:
    """事实表用了可更新键模型（Doris UNIQUE / PRIMARY KEY）时，判断行改写站不站得住。

    唯一依据是「键外的业务时间列」（排除审计列 / 分区列 / 键列），返回四态之一：
      accumulating_snapshot  有起止里程碑对 → 行随流程改写属原典允许的更新
      periodic_snapshot      业务时间列全在键内 → 按键重写通常只是幂等重算
      type_debt_risk         其余 → 若行是事务粒度事件，同键重写会无声明地抹掉历史
      out_of_scope           贴源 / 汇总 / 维度 / 系统表（按 layer 或命名）→ 不作类型判定
    键模型未知或不可更新（DUPLICATE / AGGREGATE）→ None，调用方不输出该项。
    """
    if (model or "").upper() not in _UPDATABLE_MODELS:
        return None
    hit = _OUT_OF_SCOPE_LAYER.search(layer or "") or _OUT_OF_SCOPE_NAME.match(name or "")
    if hit:
        return {"verdict": "out_of_scope", "key_model": model, "matched": hit.group(0),
                "note": f"三型规则只约束原子业务事实表；按分层/命名（{hit.group(0)}）该表属贴源、汇总、维度或系统表，"
                        "按键重写是常态，不作类型债判定。"}
    keyset = {k.lower() for k in (keys or [])}
    m = re.search(r"\(\s*`?(\w+)`?\s*\)", partition or "")
    pcol = m.group(1).lower() if m else ""
    bt = [c for c in business_time_cols(p)
          if c.lower() not in keyset and c.lower() != pcol and not _AUDITISH.match(c)]
    starts = [c for c in bt if _MILE_START.search(c)]
    ends = [c for c in bt if _MILE_END.search(c)]
    base = {"key_model": model, "business_time_cols": bt, "milestones": {"start": starts, "end": ends}}
    if starts and ends:
        return {**base, "verdict": "accumulating_snapshot",
                "note": f"有起止里程碑对（{starts[0]} / {ends[0]}）：疑似累积快照，行随流程改写属原典允许的更新。"}
    if not bt and any(profiler.classify_column(k) == "time" for k in keyset):
        return {**base, "verdict": "periodic_snapshot",
                "note": "业务时间列全在键内：形态是周期快照，按键重写通常只是幂等重算（周期闭合后不应再改写）。"}
    return {**base, "verdict": "type_debt_risk",
            "note": "可更新键模型，但键外没有起止里程碑对：若这些行是事务粒度事件，同键重写会无声明地抹掉历史"
                    "（原典：三型事实表里只有累积快照的行应被更新）；若是流程在途的快照，应补齐里程碑日期外键。"}


def check_bus_matrix(entries: List[Dict[str, Any]], table_edges: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """D4：总线矩阵一致性——维度被多事实复用检查（需血缘边，供 reviewer 阶段）。"""
    edge_pairs = {(e.get("from"), e.get("to")) for e in table_edges}
    findings = []
    dims = [e["table"] for e in entries if e.get("role") == "dimension"]
    for d in dims:
        linked = {t for (f, t) in edge_pairs if f == d}
        if len(linked) >= 2:
            findings.append({"dim": d, "shared_by": sorted(linked)[:5],
                             "note": "跨事实复用维度（总线矩阵合格位）"})
    return findings


def naming_alignment(table: str, role: str) -> Optional[str]:
    """D5：前缀与角色矛盾——只报证据最强的一种：判为事实表却戴着 dim_ 前缀。

    「维度表却没有 dim_ 前缀」不报：命名约定各异（customers、date_dim 都合法），报了全是噪声。
    命中时的含义：维度层里混进了一张事实（治理场景「事实表被设计成了维表」）——
    实例：一张每批次一行、带三类时间各自最早/最晚共六个时间列与 update_count 的表，其实是批次时间快照。
    """
    if role == "fact" and table.split("_")[0] == "dim":
        return (f"角色判为事实表，但表名前缀是 dim_——维度层里混入了事实；"
                "核对其粒度：若一行对应一个流程实例并带里程碑时间，它是累积快照，应移出维度层")
    return None
