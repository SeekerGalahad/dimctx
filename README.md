# dimctx

> **dimctx = dimensional modeling context provider**
> 面向 AI Coding Agent（MCP）与数据工程师（CLI/CI）的轻量数仓定位上下文引擎与零手工税治理工具。

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/License-AGPL--3.0--or--later-blue.svg)](LICENSE)

## 它解决什么

AI 写 SQL/DDL 时常缺两类确定性上下文：**定位（Orientation）**（这张表是物理宽表 OBT、对外视图契约还是追溯事件事实？跨基地/多环境有哪些列差异？哪些脚本现役？）与**铁律守卫（Universal Invariants）**（是否直写了视图、硬编码了测试库、存在跨环境键模型冲突或依赖了废弃 dbt 模型？）。
`dimctx` 把这些判断交给确定性 AST/Overlay 引擎 + 你自己的方法论语料，**不造重型语义层、不收额外手工 YAML 维护税**。

### 十四个 MCP 工具

| 工具 | 作用 |
|---|---|
| `analyze_table` | 判定表粗/细角色（`role` + 2026 `role_detail`：`obt_wide_table` / `view_contract` / `audit_trace_fact` / `staging` / `runtime_temp`）、粒度键、SCD 建议、总线矩阵格值、跨环境 `overlay_diff`、`contract_binding`、`dbt_mesh` 元数据、类型债与 Tier-1 铁律告警 |
| `compare_overlays` | 跨环境/跨基地 Overlay 变体对比矩阵（列增删、键模型冲突、缺失环境、`forward_compat_cols` 如 `gear` 数据侧先行列豁免与视图契约） |
| `check_drift` | **零额外 YAML 三向漂移对拍**（清册/契约 × 本地 DDL/ETL AST × 可选线上 JSON 快照），覆盖 5 类漂移并输出 CI 门禁判定 |
| `generate_abc_profile_sql` | **多方言 A/B/C 值域画像 SQL 生成器**（支持 `doris` / `duckdb` / `snowflake` / `bigquery` / `postgres` / `clickhouse`），自动 `sqlglot` 解析自检；C 法三级回落公共业务连接键（无公共键优雅跳过） |
| `search_canon` | 检索**你自备**的建模语料（本地 markdown，可配多个目录） |
| `bus_matrix` | 总线矩阵查询（单表格值 / 单维度实现 / 全库概览） |
| `measure_sql` | 度量下游取数复杂度（CASE WHEN / JOIN 深度 / 子查询 / 聚合嵌套） |
| `check_conformed_facts` | 一致性事实检查：同名度量在多张事实表出现时，定义/单位/过滤/时间口径必须完全一致；不兼容则须改名 |
| `project_summary` | 项目级汇总：多环境列表、各层角色与 `role_detail` 分布、类型债、命名矛盾、分区违规、Tier-1 铁律汇总与矩阵规模 |
| `list_tables` | 逐表摘要清单（`role` / `role_detail` / 置信度 / 行更新判定 / 分区合规 / 声明状态），可按层与角色收窄 |
| `declaration_get` / `declaration_set` | 兼容读写粒度/业务过程/指标/可选分区声明 |
| `corpus_status` | 语料现状与当前生效适配器元信息 |
| `zone_check` | 架构分区合规 + 逆向血缘边检查 |

## 三步接入（0.8.0 支持四源自动发现 + CLI）

```bash
# 1) 元数据来源（四选一，也可直接放在项目根目录 .dimctx/config.yaml）
export DIMCTX_MANIFEST=/path/to/base_schema_matrix.yaml:/path/to/etl_task_manifest.yaml  # 多基地/多环境 Overlay 清册
export DIMCTX_DBT_TARGET=/path/to/dbt_project     # dbt 项目目录或 target/manifest.json（自动读 catalog.json 与 dbt Mesh）
export DIMCTX_SQL_DIR=/path/to/sql_dir            # 任意 .sql 目录（两阶段 AST 扫描 + .dimctx/cache 指纹缓存）
export DIMCTX_ATLAS=/path/to/atlas.json           # 工程表图谱 JSON / Overlay YAML / 目录

#    可选语料（缺省也能跑：只是语料检索为空）
export DIMCTX_CANON_DIR=/path/to/markdown         # 你自备的建模语料（多目录用 os.pathsep 分隔）
export DIMCTX_ANALYSIS_DIR=/path/to/notes         # 你自己的分析笔记

# 2) 在 IDE / Agent 的 MCP 配置里加一条
#    VS Code (mcp.json) / Cursor (.cursor/mcp.json) / Claude Code
{"command": "uvx", "args": ["dimctx"]}

# 3) CLI / CI 门禁用法
dimctx drift --env ALL --format markdown --fail-on violation   # 支持 markdown | json | sarif，命中阈值返回 exit code 1
dimctx measure --dims station,material --dialect doris         # 输出经 sqlglot 校验的多方言 ABC 只读探查 SQL
```

### 可选项目配置（`.dimctx/config.yaml`）

```yaml
dialect: doris                 # doris | duckdb | snowflake | bigquery | postgres | clickhouse | spark
modeling_profile: hybrid_obt   # hybrid_obt（默认） | pure_kimball | medallion
manifest:
  schema_matrix: Database/DDL/base_schema_matrix.yaml
  etl_manifest: Database/SQL/etl_task_manifest.yaml
exclude:
  - "**/scheduled_etl/**"
rules:
  etl_writes_view_directly: violation
  test_db_hardcoded: violation
  cross_env_key_model_conflict: violation
```

## 数据边界（重要）

- **纯本地 stdio / CLI**：无网络出口、无遥测、无云服务、不做托管，绝不直连生产库执行重查询；
- **零新增运行依赖**：除 `mcp` 与 `sqlglot` 外零第三方依赖（内置 `yaml_lite` 安全子集解析器，环境装有 PyYAML 时自动优先）；
- **不打包任何第三方内容**：语料由你自备（详见 [`docs/DATA-POLICY.md`](docs/DATA-POLICY.md) 与 [`NOTICE`](NOTICE)）。

## 开发与双轨盲测门禁

```bash
python -m pytest tests/ -q               # 60 passed, 20 skipped（带私有图谱可全跑）
python -m evals.runner --track all       # Track A（标准 dbt/OBT/Mesh）与 Track B（MDOP 非标）独立计分门禁
```

## 许可

代码 AGPL-3.0-or-later（见 [LICENSE](LICENSE)）。本项目与 Kimball Group 无关联、未获其背书；
文档中提及 Kimball 方法论属指名性合理使用（nominative fair use）。
