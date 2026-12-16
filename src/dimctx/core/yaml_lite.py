# SPDX-License-Identifier: AGPL-3.0-or-later
"""yaml_lite——零外部依赖的 YAML 子集安全解析器（若环境装有 PyYAML 则自动走 yaml.safe_load）。

支持：
  - 嵌套映射（block mapping）与块列表（block sequence，含 `- key: val` 对象列表）
  - 行内流式字典 `{k: v, k2: [a, b]}` 与行内流式列表 `[a, b, c]`
  - 双引号/单引号字符串、布尔值（true/false）、整数/浮点、null/~、行尾 # 注释（尊重引号）
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

try:  # pragma: no cover - 取决于环境
    import yaml as _pyyaml
except ImportError:
    _pyyaml = None


def _strip_comment(line: str) -> str:
    in_sq = False
    in_dq = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and in_dq and i + 1 < len(line):
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "#" and not in_sq and not in_dq:
            if i == 0 or line[i - 1].isspace():
                return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _split_flow(text: str, sep: str = ",") -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    in_sq = False
    in_dq = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and in_dq and i + 1 < len(text):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == sep and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _split_kv(text: str) -> Tuple[str, str]:
    """切分 `key: value`（忽略引号内和嵌套括号内的冒号）。"""
    depth = 0
    in_sq = False
    in_dq = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and in_dq and i + 1 < len(text):
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0:
                if i + 1 == len(text) or text[i + 1].isspace():
                    return text[:i].strip(), text[i + 1 :].strip()
        i += 1
    return "", ""


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        inner = s[1:-1]
        if s.startswith('"'):
            inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        return inner
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_flow(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: Dict[str, Any] = {}
        for item in _split_flow(inner, ","):
            k, v = _split_kv(item)
            if k:
                out[str(_parse_scalar(k))] = _parse_scalar(v)
        return out
    low = s.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.match(r"^-?\d+$", s):
        try:
            return int(s)
        except ValueError:
            pass
    if re.match(r"^-?\d+\.\d+$", s):
        try:
            return float(s)
        except ValueError:
            pass
    return s


def _preprocess(text: str) -> List[Tuple[int, str]]:
    lines: List[Tuple[int, str]] = []
    for raw in text.splitlines():
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.lstrip(" ")))
    return lines


def _parse_block(lines: List[Tuple[int, str]], idx: int, base_indent: int) -> Tuple[Any, int]:
    if idx >= len(lines):
        return {}, idx
    _, first_content = lines[idx]
    if first_content.startswith("- ") or first_content == "-":
        return _parse_seq(lines, idx, base_indent)
    return _parse_map(lines, idx, base_indent)


def _parse_seq(lines: List[Tuple[int, str]], idx: int, base_indent: int) -> Tuple[List[Any], int]:
    out: List[Any] = []
    n = len(lines)
    while idx < n:
        indent, content = lines[idx]
        if indent < base_indent:
            break
        if indent > base_indent or not (content.startswith("- ") or content == "-"):
            break
        rest = content[2:].strip() if content.startswith("- ") else ""
        idx += 1
        if not rest:
            if idx < n and lines[idx][0] > indent:
                val, idx = _parse_block(lines, idx, lines[idx][0])
                out.append(val)
            else:
                out.append(None)
            continue
        # 检查是否是 `- key: val` 形式的对象列表项
        k, v = _split_kv(rest)
        if k and not (rest.startswith('"') or rest.startswith("'") or rest.startswith("{") or rest.startswith("[")):
            item: Dict[str, Any] = {}
            if v:
                item[str(_parse_scalar(k))] = _parse_scalar(v)
            elif idx < n and lines[idx][0] > indent + 2:
                sub, idx = _parse_block(lines, idx, lines[idx][0])
                item[str(_parse_scalar(k))] = sub
            else:
                item[str(_parse_scalar(k))] = None
            # 继续读取同一对象下缩进大于 indent 的剩余字段
            if idx < n and lines[idx][0] > indent:
                extra, idx = _parse_map(lines, idx, lines[idx][0])
                if isinstance(extra, dict):
                    item.update(extra)
            out.append(item)
        else:
            out.append(_parse_scalar(rest))
    return out, idx


def _parse_map(lines: List[Tuple[int, str]], idx: int, base_indent: int) -> Tuple[Dict[str, Any], int]:
    out: Dict[str, Any] = {}
    n = len(lines)
    while idx < n:
        indent, content = lines[idx]
        if indent < base_indent:
            break
        if indent > base_indent:
            break
        if content.startswith("- ") or content == "-":
            break
        k, v = _split_kv(content)
        if not k:
            idx += 1
            continue
        key = str(_parse_scalar(k))
        idx += 1
        if v:
            out[key] = _parse_scalar(v)
        elif idx < n and lines[idx][0] > indent:
            val, idx = _parse_block(lines, idx, lines[idx][0])
            out[key] = val
        else:
            out[key] = None
    return out, idx


def load_yaml_text(text: str) -> Any:
    """解析 YAML 文本；若装有 PyYAML 优先使用 yaml.safe_load，否则走内置安全子集解析器。"""
    if _pyyaml is not None:  # pragma: no cover
        return _pyyaml.safe_load(text) or {}
    lines = _preprocess(text)
    if not lines:
        return {}
    val, _ = _parse_block(lines, 0, lines[0][0])
    return val


def load_yaml_file(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return load_yaml_text(f.read())
