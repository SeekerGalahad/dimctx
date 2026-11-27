# SPDX-License-Identifier: AGPL-3.0-or-later
"""server——MCP stdio server（薄协议封装；业务逻辑全在 tools.py/core/）。

启动：uvx dimctx      （或 python -m dimctx.server）
IDE 接入（VS Code / Cursor / Continue）：
  {"command": "uvx", "args": ["dimctx"]}
数据边界（03 号）：纯本地 stdio，无网络出口、无遥测、无云服务、不做托管。
"""

import json
import sys

from . import tools


def _mcp_available() -> bool:
    try:
        import mcp  # noqa: F401
        return True
    except ImportError:
        return False


def _version() -> str:
    """包版本，用于 MCP 握手里的 serverInfo.version。

    取自已安装的包元数据；源码目录直跑而未安装时取不到，返回空串（不影响任何功能）。
    """
    try:
        from importlib.metadata import version
        return version("dimctx")
    except Exception:
        return ""


def _make_server():
    """同时支持 mcp 1.x（FastMCP）与 2.x（MCPServer）。

    判例（2026-11-27 实测）：mcp 2.x 把 FastMCP 改名 MCPServer，且 1.x 的
    `mcp.server.fastmcp` 在 2.x 会**故意抛 ModuleNotFoundError** 并提示迁移——
    故必须按版本探测而不是 try/except ImportError 兜底（后者会被该异常击穿）。
    版本号（2026-11-28 实测 mcp 1.30 / 2.3）：2.x 的 MCPServer 收 version= 参数；
    1.x 的 FastMCP 不收（TypeError），须写在其低层 Server 的 version 属性上。
    """
    major = 1
    try:
        from importlib.metadata import version
        major = int(version("mcp").split(".")[0])
    except Exception:
        try:  # 兜底：直接探测新模块是否存在
            import mcp.server.mcpserver  # noqa: F401
            major = 2
        except Exception:
            major = 1
    ver = _version()
    if major >= 2:
        from mcp.server.mcpserver import MCPServer
        return MCPServer("dimctx", version=ver)
    from mcp.server.fastmcp import FastMCP
    srv = FastMCP("dimctx")
    low = getattr(srv, "_mcp_server", None)
    if ver and low is not None:
        low.version = ver
    return srv


def build_server():
    """构造 MCP server（兼容 1.x/2.x）。"""
    mcp = _make_server()

    @mcp.tool()
    def analyze_table(table: str = "", ddl: str = "") -> str:
        """判定一张表的角色（fact/dimension）、粒度键、SCD 建议与总线矩阵格值。

        Args:
            table: 图谱中的表名（如 dt_batch）。与 ddl 二选一。
            ddl: CREATE TABLE 文本（table 不在图谱时使用）。
        """
        return json.dumps(tools.analyze_table(table=table, ddl=ddl), ensure_ascii=False)

    @mcp.tool()
    def search_canon(query: str = "", limit: int = 5) -> str:
        """检索本地自备的 Kimball 方法论语料（原典 markdown）。

        Args:
            query: 检索词（中英文均可，如 "slowly changing dimension"）。
            limit: 返回条数上限（1-20）。
        """
        return json.dumps(tools.search_canon(query=query, limit=limit), ensure_ascii=False)

    @mcp.tool()
    def bus_matrix(table: str = "", dim: str = "") -> str:
        """查询总线矩阵：单表全部格值 / 单维度实现表 / 全库概览。

        Args:
            table: 表名（返回该表各维度格值）。
            dim: 维度概念名（如 supplier，返回全部实现表+类型一致性）。
        """
        return json.dumps(tools.bus_matrix(table=table, dim=dim), ensure_ascii=False)

    @mcp.tool()
    def check_conformed_facts(facts: list, table: str = "") -> str:
        """一致性事实检查：同名度量在多张事实表出现时，定义/单位/过滤/时间口径必须完全一致；不兼容则按原典须改名。

        Args:
            facts: 各处定义列表，每项 {"name","table","definition","unit","filter","time_basis"}。
            table: 可选，只看该表。
        """
        return json.dumps(tools.check_conformed_facts(facts=facts, table=table), ensure_ascii=False)

    @mcp.tool()
    def measure_sql(sql: str = "") -> str:
        """度量下游取数复杂度（CASE WHEN / JOIN 深度 / 子查询层数 / 聚合套聚合）。

        Args:
            sql: 待检查的 SQL 文本。
        """
        return json.dumps(tools.measure_sql(sql=sql), ensure_ascii=False)

    return mcp


def main() -> int:
    if not _mcp_available():
        print("缺少 mcp 依赖：pip install mcp（或 uvx dimctx 会自动安装）", file=sys.stderr)
        return 2
    build_server().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
