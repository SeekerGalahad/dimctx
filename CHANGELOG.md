# Changelog

## [0.8.0] — 2026-12-16

完成 Kimball 项目群向 `dimctx` 唯一主干的收口重构（Phase 1–3），升级为**多环境 Overlay + Hybrid OBT / View-Contract + dbt Mesh + 零额外 YAML 漂移 + 多方言 ABC SQL + 双轨盲测门禁**。

### 新增
- **多环境 Overlay 与零依赖 YAML**：
  - `core/yaml_lite.py`：零外部依赖 YAML 安全子集解析器（装有 PyYAML 时自动优先）。
  - `core/adapters/overlay_manifest_adapter.py`：第 4 种官方适配器 `overlay_manifest`，原生消费 MDOP `base_schema_matrix.yaml` + `etl_task_manifest.yaml` 及通用 `.dimctx/overlays.yaml`，彻底消除多基地同名表静默覆盖与旧表劫持视图；自动计算 `overlay_diff`、`contract_binding`（显式豁免 `forward_compat_cols` 如 `gear`），并在剥离 SQL 注释后审计现役 ETL Tier-1 铁律（直写视图、硬编码测试库）与 `FROM/JOIN` 血缘边。
  - MCP 工具 `compare_overlays(table="", envs=None)`。
- **2026 模型分类与 dbt Mesh**：
  - `core/detector.py`：在保持经典 `role`（`fact`/`dimension`）100% 向后兼容前提下，新增 `role_detail`（`obt_wide_table` / `view_contract` / `audit_trace_fact` / `staging` / `runtime_temp` / `fact` / `dimension`），修复追溯/打标事件事实误判，完全基于结构特征识别 OBT 无硬编码表名。
  - `core/adapters/dbt_adapter.py`：提取 `dbt_mesh`（`contract_enforced`、`access`、`group`、`version`、`latest_version`、`deprecation_date`），自动检出 `deprecated_dependency`。
  - `core/config.py`：新增 `modeling_profile`（`hybrid_obt` / `pure_kimball` / `medallion`）、`manifest` 配置与 Tier-1 通用铁律默认级别。
- **零额外 YAML 漂移引擎、多方言 ABC SQL 与统一 CLI**：
  - `core/drift.py` + MCP `check_drift` + CLI `dimctx drift`：三向对拍（清册/契约 × 本地 DDL/ETL AST × 可选线上快照），覆盖 5 类漂移，支持 Markdown / JSON / SARIF 2.1.0 输出与 CI 非零退出码。
  - `core/measure_sql.py` + MCP `generate_abc_profile_sql` + CLI `dimctx measure`：直读 Atlas IR 生成多方言 A/B/C 只读探查 SQL（原生 `doris` / `duckdb` / `snowflake` / `bigquery` / `postgres` / `clickhouse`），100% 经 `sqlglot` 解析自检；C 法采用三级回落公共业务键并自动排除待比对维度列，无公共键优雅跳过。
  - `cli.py`：统一 CLI 入口（无参数或 `serve` 保持 MCP stdio 兼容）。
- **双轨独立盲测与 CI 反过拟合门禁**：
  - `evals/`：`track_a_standard`（dbt Star Schema + Hybrid OBT + dbt Mesh）与 `track_b_mdop`（脱敏四基地 Overlay + Tier-1 铁律）独立计分、禁止合并平均，并接入 `.github/workflows/ci.yml`。

### 测试与验证
- `pytest -q`：**60 passed, 20 skipped**（原 48 条零回归 + 12 组 Phase 1–3 与对抗性审查回归测试）。
- `python -m evals.runner --track all`：Track A 10 表 100% 达标、Track B 7 表 100% 达标（`OVERALL: PASS`）。

## [0.6.0] — 2026-12-16

解除对私有 `00_工程表图谱.json` 的强绑定，引入 **SQLGlot 多方言 AST 解析器 + 多源元数据适配器层（`legacy_json` / `dbt` / `sql_dir`）+ 磁盘指纹缓存**，实现 dbt 与纯 SQL 目录的零配置开箱即用。

### 新增
- `core/sql_parser.py`：基于 `sqlglot>=25.0.0` 的多方言 DDL / VIEW / CTAS 解析器，支持 `MappingSchema` 展开 `SELECT *` 与列级血缘提取（`extract_column_lineage`），并内置平衡括号扫描器与 Doris `exp.Command` 兜底；同时静默 `sqlglot` logger 防止污染 MCP stdio 通道。
- `core/adapters/` 多源适配器层：
  - `base.py`：统一 `AtlasAdapter` 协议、`AtlasMeta`、`infer_layer`（兼容中文 `DT/DWD/DWS/DIM/ODS` 与英文 `fct_/dim_/stg_/marts/`）与标准 Atlas IR。
  - `legacy_json.py`：既有 `00_工程表图谱.json` 零回归适配器（可选 `orjson` 加速）。
  - `dbt_adapter.py`：原生支持 `target/manifest.json` + 可选 `target/catalog.json` 三级 Schema 补齐（`catalog.json` → `manifest.json` → `sqlglot` 拓扑推导 `compiled_code`），自动提取 `unique` / `unique_combination_of_columns` 测试键，未编译 Jinja 诚实标记 `needs_compile`，并生成兼容 `zone.detect_reverse_edges` 的血缘边。
  - `sql_dir_adapter.py`：两阶段纯 SQL 目录扫描（Pass 1 物理表 DDL + 多文件变体记录；Pass 2 拓扑顺序 `CREATE VIEW` / CTAS 及基表列继承）。
- `core/atlas.py`：统一自动发现（`DIMCTX_ATLAS` → `DIMCTX_DBT_TARGET` → `DIMCTX_SQL_DIR` → `.dimctx/config.yaml:source` → 当前工作目录自动探测 `target/manifest.json` / `.sql`）+ 内存与 `.dimctx/cache/atlas.<hash>.json` 磁盘指纹缓存。
- `core/config.py`：新增 `load_project_config()`，支持 `.dimctx/config.yaml` 配置 `dialect`、`source`、`include`、`exclude`、`layer_mapping`、`extra_dim_words`（完全向后兼容 `rules` 配置）。

### 变更
- `core/matrix.py`：`legacy_json` 维持原有 `DT 结果` 口径 100% 不变；非 legacy 适配器（`dbt` / `sql_dir`）泛化总线矩阵行（`DT/DWD/DWS/MART` 建模层事实表）与维度词表（通用维度词 + 图谱 `dim_*` 表名提取）。
- `tools.py`：`analyze_table` 透出 `schema_source`；`project_summary` 与 `corpus_status` 透出 `adapter` 元信息（`adapter_type`、`dialect`、`catalog_loaded`、`incomplete_tables_count`）。

### 测试与验证
- 新增 `tests/test_adapters.py` 6 项适配器与多方言单测；修复 `tests/test_dimctx.py` 既有视图计数断言。
- 无图谱 48 passed / 20 skipped；真实 422 表图谱 68 passed（0 回归）。
- 真实 `Database/` 目录实测覆盖率 52/53（98.1%），磁盘缓存冷重载 3ms。

## [0.5.0] — 2026-12-01

按 25 号全量分区重判 + 26 号 mdop 认知校准新增分区合规维度、视图/物理表解耦与字段识别修复：

### 新增
- `core/zone.py` + 第 11 个 MCP 工具 `zone_check(table="", ddl="", scope="all")` — 检查实线区临时/影子表（含 `_temp_partition`）、DIM 层事实、ODS 无分区、ODS 域内 `dws_iot_*` 跨层命名错位与血缘白名单 `ALLOWED_FLOWS` 逆向边。
- `analyze_table` 同步输出 `zone_check` 结构化字段与 `⚠ 分区违规：` / `ℹ 对外查询视图 →` 信号；当查询对象为 `is_view=true` 视图时自动携带 `is_view`/`view_of`，并将 `upsert_check` 与 `bus_matrix` 单表视图委托至 `view_of` 物理基表，避免误判或漏检。
- `list_tables` 增补 `is_view`/`view_of`/`zone_verdict`/`zone_tier`；`project_summary` 新增 `zone_violations` 汇总与 `views` 计数（`type_debt` 排除视图避免物理表与视图双计数）。

### 修复
- `core/profiler.py`：`measure` 正则补入 `ct` 后缀（`retest_ct` 正确识别为度量）；`code` 正则纳入 `stationType\d+` 十槽工位编码。
- `core/matrix.py`：`dt_rows` 排除 `is_view` 视图与 `_partition$` 临时分区表，`build_grid` 过滤 `_qty`/`_ct` 等度量列并折叠 `stationType1..10` 为单一逻辑维度 `station`。

## [0.4.0] — 2026-11-29

四个新工具，全部只增不改（既有五个工具的输入与返回结构一字未动）——供 IDE 插件免于「逐表调用 416 次」的聚合面。

### 新增
- `project_summary(scope="modeling"|"all")` — 项目级汇总：各层角色分布、类型债清单、命名矛盾清单、声明缺口、矩阵规模。
  `modeling`（默认）只算 DT/DWD/DWS/DIM 四层；类型债只统计被判为事实表且键模型可更新的表。
- `list_tables(layer="", role="")` — 逐表摘要清单（角色/置信度/行更新判定/命名矛盾/是否已声明），支持按层与角色收窄，超过 500 张时截断并说明。
- `declaration_get(table="")` / `declaration_set(table, process, grain, facts)` — 读写信封式声明文件（业务过程/粒度/指标）+ 三条治理断言。
  **格式与 `bus-matrix-workbench` 的读取器字节兼容**（表名 2 空格、字段 4 空格、值双引号），同一个文件两个工具都能读；路径由 `DIMCTX_DECLARATION` 指定，默认落在图谱同级的 `.dimctx/declaration.yaml`。
- `corpus_status()` — 语料现状：索引篇数、原典/分析来源分布、各目录 md 数、未配置项与不存在的目录。

### 变更
- 工程表图谱加进程内缓存（键＝路径 + mtime）：此前每次 `analyze_table` 都重读数 MB JSON，聚合工具会退化到分钟级。改图谱文件仍会自动重载。

### 测试
- 新增 9 条：清单筛选与计数 / 汇总与逐表清点对拍（建模层 73 表＝事实 47+维度 26、类型债 18、命名矛盾 3、矩阵 21×13 命中 162）/ 声明写读闭环与半填缺口 / **跨仓语法契约**（断言写出的字节形状与工作台读取器一致，且值里的双引号被替换）/ 异形声明文件不误读 / 语料状态空配置与临时语料。
- 无图谱 34 passed + 19 skipped；带图谱 53 passed（mcp 2.3 与 1.30 双代均绿）。

## [0.3.2] — 2026-11-29

### 修复
- **列词表次序导致度量被吞**：批次的模式是 `.*batch.*`（子串匹配），度量的模式是词尾后缀（`qty/value/amount/count…`）。词表里批次在前且首个命中即返回，于是 `batch_qty`、`batch_count` 被判成批次列——事实表因此少掉一条度量证据，`analyze_table` 报「无度量列」，角色置信度塌到 0.12。
  度量改排到批次之前：两者同时命中时，词尾度量后缀是更强的语义。度量仍保留类型消歧（`varchar` 的 `*_value` 降为 `code`），不吞文本型业务键。

### 影响面（真实工程图谱 416 张表实测）
- 只改 4 个列的分类：`batch_qty`×3、`batch_count`×1。
- **角色零翻转**：416 张表的事实/维度判定一张未变；`dt_batch` 的累积快照判定与其余全部输出不变。
- `dt_batch` 置信度 0.12 → 0.70，「无度量列」信号消失。

### 测试
- 新增 4 条：度量后缀优先于批次子串 / 度量仍按类型消歧 / 带 `batch_qty` 的 DDL 不再报「无度量列」/ 真实图谱 `dt_batch` 置信度恢复且判定不变。
- 无图谱 29 passed + 16 skipped；带图谱 45 passed（mcp 2.3 与 1.30 双代均绿）。

## [0.3.1] — 2026-11-29

### 新增
- `analyze_table` 接线 D5「前缀与角色矛盾」：判为事实表却戴着 `dim_` 前缀时输出 `naming_misalignment` 并写入 `signals`
  （维度层里混入了事实——治理场景「事实表被设计成了维表」）。只报这一种；「维表没有 dim_ 前缀」不报（命名约定各异）。
- `analyze_table` 输出新增 `grain_note`：说明 `grain` 是列级粒度键候选，原典要求粒度以业务术语声明，键列清单不能代替。

### 测试
- 一致性事实用例：三张事实表同名度量、不同队列时间口径（提交日/支付日/完单日）→ 不兼容，须 differently named。

## [0.3.0] — 2026-11-28

### 新增
- `analyze_table` 新增 `upsert_check`：**事实表用了可更新键模型（Doris `UNIQUE` / `PRIMARY KEY`）时的类型债检查**。只看键外的业务时间列（排除审计列/分区列/键列），四态：`accumulating_snapshot`（有起止里程碑对，更新合法）/ `periodic_snapshot`（业务时间列全在键内，按键重写通常是幂等重算）/ `type_debt_risk`（其余——若行是事务粒度事件，同键重写会无声明地抹掉历史；同时写入 `signals`）/ `out_of_scope`（贴源/汇总/维度/系统表，不作判定）。图谱表与 CREATE TABLE 文本两种输入都支持。
- `DIMCTX_CANON_DIR` / `DIMCTX_ANALYSIS_DIR` 支持**多个目录**（`os.pathsep` 分隔），`md/` 与派生目录不必再分两次配置；经软链重复到达的同一文件只收一次。
- `analyze_table` 输出新增 `scd_why`（判定依据与命中的列）。

### 变更
- **SCD 判定改按原典 Type 2 三列签名**：row effective date / row expiration date / current row indicator。旧判据「列名带 `_v2/_prev/_old/_history` 即 SCD2」是命名习惯而非原典签名，已废弃。
- SCD 只对**维度表**判定；事实表返回「不适用」——否则累积快照的起止里程碑会被误判成 SCD2。

### 修复
- MCP 握手的 `serverInfo.version` 此前为空，现回填包版本（mcp 2.x 的 `MCPServer` 收 `version=`；1.x 的 `FastMCP` 不收，写在其低层 `Server` 上——1.30 / 2.3 双代实测）。
- **单行 DDL 只解析出第一列**：解析器按「行」取列定义，整段写成一行时 5 列丢 4 列（旧测试用例正是单行，因此空过）。改为非贪婪取括号体 + 按顶层逗号切分，单行与多行 DDL 同样对待。
- `canon_refs` 的 SCD 查询分支此前比较的是 `'type2'`（判定函数从不返回该值），一直是死代码。
- frontmatter 值两侧成对的引号会被原样带进标题/日期，现已去掉。

### 依据
- Kimball Dimensional Modeling Techniques："the accumulating fact table row is revisited and updated. This consistent updating… is **unique among the three types** of fact tables"；累积快照判据 "a date foreign key for each critical milestone"；Type 2 需 "1) row effective date… 2) row expiration date… 3) current row indicator"。
- 真实工程图谱对拍（以人工逐表重判为真值）：4 张确定的累积快照零误报；12 张「upsert 但无里程碑」类型债中 11 张命中，另 1 张因角色分类器判成维而未运行检查（已知的列特征歧义）。

## [0.2.0] — 2026-11-28

### 新增
- `check_conformed_facts` — **一致性事实（Conformed Facts）检查**。原典依据（Kimball Dimensional Modeling Techniques）：同一度量出现在多张事实表时，技术定义必须 identical；一致则同名，**不兼容则必须 differently named**。此前整条线只覆盖了一致性维度（conformed dimensions），本工具补上第二条一致性轴。

### 依据
- 本仓原典校准扫描发现的概念遗漏（2026-11-28）：一致性维度 ≠ 一致性事实，两者共同构成总线架构的双一致性。

## [0.1.0] — 2026-11-27

首个版本。

### 工具
- `analyze_table` — 判定表角色（fact/dimension）、粒度键、SCD 建议、总线矩阵格值；支持图谱表名或 CREATE TABLE 文本两种输入。
- `search_canon` — 本地自备方法论语料的 BM25 检索（中英混合分词，零依赖）。
- `bus_matrix` — 总线矩阵查询：单表全部格值 / 单维度全部实现+类型一致性 / 全库概览。
- `measure_sql` — 下游取数复杂度度量（CASE WHEN / JOIN 深度 / 子查询层数 / 聚合嵌套）三态裁决。

### 兼容性
- 同时支持 mcp 1.x（`FastMCP`）与 2.x（`MCPServer`）。
- Python >= 3.10。

### 边界
- 纯本地 stdio 进程：无网络出口、无遥测、无托管服务。
- 不打包任何第三方版权内容；语料由用户通过 `DIMCTX_CANON_DIR` 自备。
