# STATE — dimctx

- 状态：✅ **0.1.0–0.8.0 已就绪**（AGPL-3.0-or-later，0.8.0 本地已验证并打标待推送）；**十四个 MCP 工具 + 统一 CLI（`drift`/`measure`/`serve`）**；mcp 1.x / 2.x 双代兼容；支持 `overlay_manifest` / `dbt` / `sql_dir` / `legacy_json` 四源自动发现；内置双轨盲测 CI 门禁
- 包名：**dimctx**（dimensional modeling context provider）
- 数据边界：语料零分发（`DIMCTX_CANON_DIR` / `DIMCTX_ANALYSIS_DIR` 用户自备，可多目录）、无网络出口、无遥测、不做托管、零额外运行依赖

## 版本

| 版本 | 日期 | 要点 |
|---|---|---|
| 0.1.0 | 2026-11-27 | 四工具（analyze_table / search_canon / bus_matrix / measure_sql）+ 本地 IDE 端到端检验 |
| 0.2.0 | 2026-11-28 | `check_conformed_facts` 一致性事实检查 |
| 0.3.0 | 2026-11-28 | `upsert_check` 类型债检查；SCD 改按原典三列签名；语料多目录；握手版本号；单行 DDL 解析修复 |
| 0.3.1 | 2026-11-29 | `naming_misalignment`（判为事实表却戴 dim_ 前缀）；`grain_note`（grain 是列级候选，原典要求业务术语粒度声明）；一致性事实补队列口径用例 |
| 0.3.2 | 2026-11-29 | 修列词表次序缺陷：度量后缀排在批次子串之前，`batch_qty`/`batch_count` 不再被判成批次列（416 表零角色翻转，`dt_batch` 置信度 0.12→0.70） |
| 0.4.0 | 2026-11-29 | 四个新工具（`project_summary` / `list_tables` / `declaration_get`+`declaration_set` / `corpus_status`），只增不改；声明文件与 bus-matrix-workbench 字节兼容；图谱加 mtime 缓存 |
| 0.5.0 | 2026-12-01 | `core/zone.py` + `zone_check` 第 11 工具；`profiler.py` 补 `_ct`/`stationTypeN`；`matrix.py` 去视图/去度量/折叠工位槽；`analyze_table` 支持 `is_view` 物理委托与 `zone_check` 信号 |
| 0.5.1 | 2026-12-01 | 修复 `zone.py` 过滤历史 `DT 对外视图层→DT 结果表` 切表边、`detector.py` `AUDIT_TIME` 补 `created_time/updated_time`、`tools.py` 支持内联 `CREATE VIEW` 列解析及 `declaration_set` 保留 `zone` 与工作台扩展行；新增 `core/config.py` 可配置规则级别（`.dimctx/config.yaml` / `DIMCTX_CONFIG`）并修复多批号血缘/桥接事实表误判为 `dimension` 的盲区；明确 `dt_*` 视图代理 vs 直用 `dt_*` 结果表属可选约定非硬性约束 |
| 0.5.2 | 2026-12-02 | 对抗审计全量修复：`profiler.py` `ct` 词边界防 `product`/`defect`/`fact`/`select` 误判度量；`detector.py` 排除 `batch_log_id`/`id` 误触发双批次桥接并补 `updated_time` 至 `detect_scd`；`zone.py` `effective_zone` 优先级重排（`is_view`→临时→DIM→ADS）、跳过视图逆边检查、修 `and/or` 优先级；`complexity.py` 括号栈深度与 CTE/简单 `CASE col WHEN`/字符串字面量处理；`tools.py` 多表 `.sql` 按表名精确切片、注释前缀与分号结尾解析、`project_summary` 排除视图物理计数、`check_conformed_facts` `None==""` 一致性比较与 `\r\n` 清理 |
| 0.6.0 | 2026-12-16 | 引入 `sqlglot` 多方言 AST 解析器（`core/sql_parser.py`）与三源适配器层（`legacy_json` / `dbt` / `sql_dir`）+ 磁盘指纹缓存（`.dimctx/cache`）；`.dimctx/config.yaml` 扩展方言/目录/分层映射；总线矩阵泛化支持非 legacy 工程；`project_summary` 与 `corpus_status` 透出 `adapter` 元信息 |
| 0.7.0 | 2026-12-16 | 新增 `OverlayManifestAdapter` + `yaml_lite`（零额外依赖）、`compare_overlays` 第 12 工具、`role_detail`（Hybrid OBT / View-Contract / 追溯事件事实 / Staging / 临时表）与 `dbt_mesh` 元数据提取 + Tier-1 通用铁律 |
| 0.8.0 | 2026-12-16 | 收编零额外 YAML 三向漂移引擎（`core/drift.py` + `check_drift` / `dimctx drift`）与多方言 ABC 值域画像 SQL（`core/measure_sql.py` + `generate_abc_profile_sql` / `dimctx measure`）、统一 CLI 入口（`cli.py`）、双轨盲测框架（`evals/` Track A + Track B）与 CI 反过拟合门禁；对抗性审查 5 项修复全部收口 |

## 判据实绩（先登记后执行）

| 判据 | 阈值 | 实测 | 状态 |
|---|---|---|---|
| J-M1 MCP 连接+工具枚举 | tools 可见 | 5 tools：analyze_table / search_canon / bus_matrix / measure_sql / check_conformed_facts | ✅ |
| J-M2 analyze_table | J1/J2 ≥80%（C13 真值集） | 单测 4 表 role 全对；粒度非空 | ✅（抽验级） |
| J-M3 search_canon | 命中含关键词；空语料降级不崩 | 空语料返回提示；临时语料中英文均命中；**真实语料 195 篇索引 0.08s** | ✅ |
| J-M4 measure_sql | PASS/MED/HIGH 三态正确 | 三态全过 | ✅ |
| J-M5 真实 IDE 端到端 | 客户端经 MCP 调用成功 | Claude CLI `✔ Connected` + 三次真实调用全成功 | ✅ |
| J-M6 冷启动 | 首启 <3s | 0.34s / 0.26s | ✅ |
| J-M7 uvx 一键 | `uvx dimctx` 可跑 | 0.1.0 发布后实测通过 | ✅ |
| J-M8 0.3.0 双代兼容 | mcp 1.x 与 2.x 全绿 | **mcp 2.3.0：无图谱 24 passed / 带图谱 38 passed；mcp 1.30.0：带图谱 38 passed**；握手版本号两代均回填 | ✅ |
| J-M10 0.3.1 前缀检查 | 判为事实表却戴 dim_ 前缀的表被报出；普通事实表与无 dim_ 前缀的维表零误报 | 真实图谱 `dim_pub_batch_time_di` 命中；`dt_batch` 不报 | ✅ |
| J-M11 0.3.2 词表次序修复 | 度量后缀优先于批次子串；真实图谱零角色翻转 | 416 张表实测：只改 4 列分类（`batch_qty`×3、`batch_count`×1），**事实/维度判定零翻转**；`dt_batch` 置信度 0.12→0.70、「无度量列」消失；累积快照判定不变 | ✅ |
| J-M12 0.4.0 聚合面 | 汇总与逐表清点一致；声明跨仓可读 | 真实图谱：建模层 73 表（事实 47/维度 26）、类型债 18、命名矛盾 3、矩阵 21×13 命中 162，与逐表清点**完全一致**；声明文件被工作台读取器原样读出，治理断言一致；`project_summary` 0.72s | ✅ |
| J-M9 类型债检查对拍 | 以人工逐表重判为真值 | 4 张确定累积快照**零误报**；12 张类型债 **11 命中**（1 张因角色分类器判成维未运行） | ✅ |
| J-M13 0.6.0 多源适配器与零回归 | 真实图谱零回归 + dbt/SQL 单测全绿 | 无图谱 **48 passed, 20 skipped**；真实 422 表图谱 **68 passed (0 失败)** | ✅ |
| J-M14 0.6.0 SQL 目录实测 | 真实 `Database/` 覆盖率 ≥95% | **52/53（98.1%）**，唯一未完整表为跨 `.md` 基表视图并诚实标 `incomplete` | ✅ |
| J-M15 0.6.0 磁盘指纹缓存 | 冷重载 <500ms | `.dimctx/cache` 冷重载实测 **3ms（0.003s）** | ✅ |

## 判例（实测）

1. **mcp 2.x 破坏性改名**：FastMCP→MCPServer，且 1.x 路径在 2.x **故意抛 ModuleNotFoundError 并附迁移提示**——try/except ImportError 兜底会被击穿，必须按 `importlib.metadata.version("mcp")` 判主版本。
2. **版本号的传法两代不同**：2.x 的 `MCPServer` 收 `version=`；1.x 的 `FastMCP` 不收（TypeError），须写在其低层 `Server.version` 属性上。
3. **DDL 解析两处坑**：① 把 `DUPLICATE KEY(...)` 里的列名当列、`DISTRIBUTED` 当类型 → 先抠括号体 + 保留字表；② **按「行」取列定义时单行 DDL 只剩第一列**（5 列丢 4 列，旧测试用例正是单行因此空过）→ 非贪婪取括号体 + 按顶层逗号切分。
4. **SCD 只对维度表判**：累积快照的起止里程碑长得很像 Type 2 的生效/失效列，不按角色拦住就会误判。
5. **类型规则只约束原子事实表**：不收窄范围时，真实图谱 39 张告警里只有 16 张是结果层事实表，其余是贴源/汇总/系统表——按 layer 关键字或表名前缀归入 `out_of_scope` 后降到 18 张（16 DT + 2 DWD）。
6. **`requires-python>=3.9` 与 mcp>=3.10 冲突**：改 `>=3.10`。
7. **角色分类器的已知误差**：`dt_material_trace_batch` 无度量无业务时间 → 判 dimension，但图层真值是 fact（C13 J2 已知）；类型债检查因此对它不运行。

## 待办

- VS Code / Cursor 侧手动配一次 MCP（Claude CLI 已验，其余客户端未验）
- 类型债检查目前只认 Doris 的键模型语义；其他引擎（Snowflake MERGE、BigQuery 等）没有「键模型」可读，不输出 `upsert_check`
