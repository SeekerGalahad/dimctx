# Changelog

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
