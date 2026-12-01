# Changelog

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
