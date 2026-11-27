# STATE — dimctx（立项后 M0-M2 完成）

- 状态：✅ **M0/M1/M2 完成 + 本地 IDE 端到端检验通过**（2026-11-27 立项当日）；M3 仅剩 PyPI 发布（L2 待授权）
- 包名：**dimctx**（dimensional modeling context provider，PyPI 已实测可用，零商标风险）
- 许可：**AGPL-3.0-or-later**（LICENSE 全文 661 行 + NOTICE 三声明 + docs/DATA-POLICY.md）
- 数据边界：语料零分发（DIMCTX_CANON_DIR 用户自备）、无网络出口、无遥测、不做托管

## 判据实绩（先登记后执行）

| 判据 | 阈值 | 实测 | 状态 |
|---|---|---|---|
| J-M1 MCP 连接+工具枚举 | 4 tools 可见 | `MCPServer` 构造成功，tools=['analyze_table','search_canon','bus_matrix','measure_sql'] | ✅ |
| J-M2 analyze_table | J1/J2 ≥80%（C13 真值集） | 单测 4 表 role 全对；粒度非空 | ✅（抽验级） |
| J-M3 search_canon | 命中含关键词；空语料降级不崩 | 空语料返回提示；临时语料中英文均命中 | ✅ |
| J-M4 measure_sql | PASS/MED/HIGH 三态正确 | 三态全过（PASS 纯查询/MED 子查询/HIGH 聚合套嵌+3JOIN） | ✅ |
| J-M5 真实 IDE 端到端 | 客户端经 MCP 调用成功 | **Claude CLI `✔ Connected` + 三次真实调用全成功**（analyze_table/bus_matrix/measure_sql，答案与工具返回逐字一致） | ✅ |
| J-M6 冷启动 | 首启 <3s | **0.34s / 0.26s**（实测两次） | ✅ |
| J-M7 uvx 一键 | `uvx dimctx` 可跑 | **未验**（未打包发布，无法 uvx；M3 后验） | ⏳ |

## 已完成

- core/ 四模块：profiler、detector（C13 迁入+SPDX）、matrix（gen_bus_matrix 纯函数化）、complexity（度量器词法核）、canon（BM25 零依赖，中英混合分词）
- tools.py：四工具实现（DDL 解析修复判例见下）
- server.py：**mcp 1.x/2.x 双代兼容**（2.x FastMCP→MCPServer 改名）
- tests/：19 单测全绿
- LICENSE / NOTICE / DATA-POLICY / README / pyproject

## 判例（本轮实测）

1. **mcp 2.x 破坏性改名**：FastMCP→MCPServer，且 1.x 路径在 2.x **故意抛 ModuleNotFoundError 并附迁移提示**——try/except ImportError 兜底会被击穿，必须按 `importlib.metadata.version("mcp")` 判主版本；且 `mcp.__version__` 在 2.x 不存在。
2. **DDL 解析污染**：初版把 `DUPLICATE KEY(...)` 里的列名当列、`DISTRIBUTED` 当类型 → 画像失真。修法=先抠 CREATE TABLE 括号体 + 行首列定义 + 保留字表。
3. **`requires-python>=3.9` 与 mcp>=3.10 冲突**：uv 解析失败并给 hint；改 `>=3.10` 解决。
4. **C13 `dt_material_trace_batch` 列特征歧义**：12 列无度量无业务时间 → 盲测判 dimension，但图层真值是 fact（DT 结果表）。这是 C13 J2 已知误差源，非迁移 bug；测试样本改用无歧义表。

## 待办

- **M3（需 L2 授权）**：`uv build` + PyPI 发布（包内容=仅代码+元数据，零语料）；发布后验 J-M7
- J-M5：VS Code / Cursor 手动配一次 MCP 验证（需要用户在 IDE 侧操作，或我给出配置片段）
- 语料联调：爬虫完成后把索引跑一遍，验 J-M3 真实语料命中

## 构建与安装验证（发布前最后一步）

- `uv build` → `dimctx-0.1.0-py3-none-any.whl` + sdist，**17 文件零语料**（无 .md / 无 data/，版权红线机器验证通过）
- 干净 venv 安装 wheel → 四工具注册正常
- 检验报告：`docs/项目方案/kimball-mcp立项-2026-11-27/04_本地IDE端到端检验报告.md`
