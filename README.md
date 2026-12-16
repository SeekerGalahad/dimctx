# dimctx

> **dimctx = dimensional modeling context provider**
> 一个本地 MCP server，让你的 AI 编码助手在写数仓代码时拥有维度建模的判断力。

[![License: AGPL-3.0-or-later](https://img.shields.io/badge/License-AGPL--3.0--or--later-blue.svg)](LICENSE)

## 它解决什么

AI 写 SQL/DDL 时会瞎编建模决策：分不清事实和维度、猜不准粒度、不知道哪些维度该跨表一致。
`dimctx` 把这些判断交给确定性引擎 + 你自己的方法论语料。

十一个工具：

| 工具 | 作用 |
|---|---|
| `analyze_table` | 判定表角色（fact/dimension）、粒度键、SCD 建议（按原典 Type 2 三列签名）、总线矩阵格值；支持内联 `CREATE VIEW` 与物理委托；事实表用了可更新键模型时附类型债检查；判为事实表却戴 `dim_` 前缀时给出 `naming_misalignment` |
| `search_canon` | 检索**你自备**的建模语料（本地 markdown，可配多个目录） |
| `bus_matrix` | 总线矩阵查询（单表格值 / 单维度实现 / 全库概览） |
| `measure_sql` | 度量下游取数复杂度（CASE WHEN / JOIN 深度 / 子查询 / 聚合嵌套） |
| `check_conformed_facts` | **一致性事实检查**：同名度量在多张事实表出现时，定义/单位/过滤/时间口径必须完全一致；不兼容则按原典须改名 |
| `project_summary` | 项目级汇总：各层角色分布、类型债清单、命名矛盾、声明缺口、矩阵规模（IDE 概览磁贴用，一次调用拿到全部） |
| `list_tables` | 逐表摘要清单（角色/置信度/行更新判定/命名矛盾/是否已声明），可按层与角色收窄 |
| `declaration_get` / `declaration_set` | 读写粒度/业务过程/指标/可选分区声明（保留 `zone` 与工作台扩展格列），并给出三条治理缺口；**格式与 bus-matrix-workbench 字节兼容** |
| `corpus_status` | 语料现状：索引篇数、原典/分析来源分布、各目录条目数、未配置项 |
| `zone_check` | 架构分区合规 + 逆向血缘边检查（区分历史切表边与运行期逆流；`dt_*` 视图代理 vs 直用 `dt_*` 结果表视为可选工程约定而非硬性约束） |

`analyze_table` 遇到「事实表 + 可更新键模型（Doris `UNIQUE` / `PRIMARY KEY`）」时多给一项 `upsert_check`。
原典：三型事实表里只有累积快照的行应被更新，判据是每个关键里程碑有一个日期外键——所以只看**键外的业务时间列**：

| verdict | 含义 |
|---|---|
| `accumulating_snapshot` | 有起止里程碑对 → 行随流程改写属合法更新 |
| `periodic_snapshot` | 业务时间列全在键内 → 按键重写通常只是幂等重算 |
| `type_debt_risk` | 其余 → 若行是事务粒度事件，同键重写会无声明地抹掉历史（同时写入 `signals`） |
| `out_of_scope` | 贴源 / 汇总 / 维度 / 系统表（按图谱 `layer` 关键字或表名前缀）→ 不作类型判定 |

## 三步接入（0.6.0 支持零配置自动建图）

```bash
# 1) 元数据来源（三选一，也可全部不配让 dimctx 自动探测当前工作目录）
export DIMCTX_DBT_TARGET=/path/to/dbt_project     # dbt 项目目录或 target/manifest.json（自动顺带读 catalog.json）
export DIMCTX_SQL_DIR=/path/to/sql_dir            # 任意 .sql 目录（两阶段 AST 扫描 + .dimctx/cache 指纹缓存）
export DIMCTX_ATLAS=/path/to/atlas.json           # 工程表图谱 JSON（或目录）

#    可选语料（缺省也能跑：只是语料检索为空）
export DIMCTX_CANON_DIR=/path/to/markdown         # 你自备的建模语料（多目录用 os.pathsep 分隔）
export DIMCTX_ANALYSIS_DIR=/path/to/notes         # 你自己的分析笔记

# 2) 在 IDE 的 MCP 配置里加一条
#    VS Code (mcp.json) / Cursor (.cursor/mcp.json) / Continue (config.yaml)
{"command": "uvx", "args": ["dimctx"]}

# 3) 让 AI 用它
#    「用 dimctx 看看 orders 是什么表、粒度是什么，再导出总线矩阵概览」
```

### 可选项目配置（`.dimctx/config.yaml`）

```yaml
dialect: postgres          # doris | mysql | postgres | snowflake | bigquery | duckdb | spark
source: target/manifest.json
exclude:
  - "migrations/**"
layer_mapping:
  "models/marts/*": "DWD 明细"
rules:
  naming_misalignment: warning
```

## 数据边界（重要）

- **纯本地 stdio**：无网络出口、无遥测、无云服务、不做托管；
- **不打包任何第三方内容**：语料由你自备（详见 [`docs/DATA-POLICY.md`](docs/DATA-POLICY.md) 与 [`NOTICE`](NOTICE)）；
- 未配置语料时 `search_canon` 返回空并提示配置，**不会报错、不会联网索取**。

## 开发

```bash
uv run --with pytest --with pydantic python -m pytest tests/ -q       # 26 passed, 15 skipped（图谱相关用例跳过）
# 有工程表图谱时可全跑：
DIMCTX_TEST_ATLAS=/path/to/atlas.json uv run --with pytest --with pydantic python -m pytest tests/ -q   # 41 passed
```

## 许可

代码 AGPL-3.0-or-later（见 [LICENSE](LICENSE)）。本项目与 Kimball Group 无关联、未获其背书；
文档中提及 Kimball 方法论属指名性合理使用（nominative fair use）。
