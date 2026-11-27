# 数据政策（DATA-POLICY）

dimctx 是**纯本地** MCP server。本政策说明它接触什么数据、不接触什么。

## 1. 我们不打包任何第三方内容

- 不打包 kimballgroup.com 或任何出版物正文；
- 不打包针对任何单一站点的定向爬虫；
- 包内仅含：自有代码、自有文档、**事实性元数据索引**（标题 / URL / 日期 / 我们自写的导读句 ≤80 字）。

## 2. 语料由用户自备

```bash
export DIMCTX_CANON_DIR=/path/to/your/markdown    # 你的语料目录（frontmatter: title/url/date；多个目录用 os.pathsep 分隔）
export DIMCTX_ANALYSIS_DIR=/path/to/your/notes    # 可选：你自己的分析笔记（同样可多目录）
export DIMCTX_ATLAS=/path/to/atlas.json           # 可选：工程表图谱
```

未配置时 `search_canon` 返回空结果并提示配置方法，**不会报错、不会联网索取**。

## 3. 数据不出本机

- 传输：stdio（父进程 ↔ 本进程），无 socket、无 HTTP 客户端；
- 无遥测、无崩溃上报、无版本检查；
- 检索结果只在本地进程内返回给你的 AI 客户端。

## 4. 不做托管

本项目不提供 SaaS/托管形态。若有人将其包装为网络服务，那是**第三方行为**，且受 AGPL-3.0 网络条款约束（须开源全部修改）。
