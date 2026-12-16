# SPDX-License-Identifier: AGPL-3.0-or-later
"""cli——dimctx 统一命令行入口（兼容无参数直接启动 MCP server，新增 drift / measure 子命令）。

用法：
  dimctx                                    启动 MCP stdio server（向后兼容 uvx dimctx）
  dimctx serve                              显式启动 MCP stdio server
  dimctx drift [--env ALL] [--format markdown|json|sarif] [--fail-on violation|warning|none] [--snapshot FILE]
  dimctx measure [--tables t1,t2] [--dims d1,d2] [--dialect doris] [--join-key col] [--format sql|json]
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from . import server as server_mod, tools
from .core import drift as drift_mod


def _split_csv(val: str) -> Optional[List[str]]:
    if not val:
        return None
    items = [x.strip() for x in val.split(",") if x.strip()]
    return items or None


def run_cli(argv: Optional[List[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list or args_list[0] == "serve":
        return server_mod.main()

    parser = argparse.ArgumentParser(prog="dimctx", description="dimctx: Warehouse Orientation Context Engine & CLI")
    sub = parser.add_subparsers(dest="cmd")

    p_drift = sub.add_parser("drift", help="零额外 YAML 三向漂移对拍（支持 CI 退出码与 SARIF 输出）")
    p_drift.add_argument("--env", default="ALL", help="环境过滤（默认 ALL）")
    p_drift.add_argument("--format", choices=("markdown", "json", "sarif"), default="markdown")
    p_drift.add_argument("--fail-on", choices=("violation", "warning", "none"), default="violation")
    p_drift.add_argument("--snapshot", default="", help="可选线上元数据 JSON 快照路径")

    p_measure = sub.add_parser("measure", help="生成经 sqlglot 校验的多方言 A/B/C 值域画像 SQL")
    p_measure.add_argument("--tables", default="", help="逗号分隔的表名列表")
    p_measure.add_argument("--dims", default="", help="逗号分隔的维度概念列表")
    p_measure.add_argument("--dialect", default="doris", help="目标 SQL 方言（doris/duckdb/snowflake/bigquery/postgres/clickhouse）")
    p_measure.add_argument("--join-key", default="", help="可选 C 法显式连接键")
    p_measure.add_argument("--limit", type=int, default=100, help="C 法抽样行数上限")
    p_measure.add_argument("--format", choices=("sql", "json"), default="sql")

    ns = parser.parse_args(args_list)

    if ns.cmd == "drift":
        report = tools.check_drift(env=ns.env, fail_on=ns.fail_on, snapshot_path=ns.snapshot)
        if ns.format == "json":
            print(json.dumps(report, ensure_ascii=False, indent=2))
        elif ns.format == "sarif":
            print(json.dumps(drift_mod.format_drift_sarif(report), ensure_ascii=False, indent=2))
        else:
            print(drift_mod.format_drift_markdown(report), end="")
        return 1 if report.get("failed") else 0

    if ns.cmd == "measure":
        res = tools.generate_abc_profile_sql(
            tables=_split_csv(ns.tables),
            dims=_split_csv(ns.dims),
            dialect=ns.dialect,
            join_key=ns.join_key,
            sample_limit=ns.limit,
        )
        if ns.format == "json":
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(res.get("sql") or "", end="")
        return 0 if res.get("sqlglot_verified", True) else 1

    parser.print_help()
    return 2


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    sys.exit(main())
