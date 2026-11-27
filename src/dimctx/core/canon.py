# SPDX-License-Identifier: AGPL-3.0-or-later
"""canon——原典检索（BM25，零依赖）。

语料边界（03 号决策）：
  - 正文永不随包；用户用环境变量 DIMCTX_CANON_DIR 指向自备 markdown 目录；
  - 索引（标题/URL/日期/导读句）可随包——导读句由**我们自己写**，不用原文摘句。
"""

import math
import os
import re
import unicodedata
from collections import Counter
from typing import Dict, List, Optional

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_'-]+|[\u4e00-\u9fff]{2,}")


def tokenize(text: str) -> List[str]:
    """英文词 + 中文二元组（零依赖中文近似分词）。"""
    out: List[str] = []
    for m in _TOKEN_RE.finditer(unicodedata.normalize("NFKC", text).lower()):
        s = m.group(0)
        if "\u4e00" <= s[0] <= "\u9fff":
            out.extend(s[i:i + 2] for i in range(len(s) - 1))
        else:
            out.append(s)
    return out


class BM25:
    def __init__(self, docs: List[Dict], k1: float = 1.5, b: float = 0.75):
        self.docs = docs
        self.k1, self.b = k1, b
        self.df: Counter = Counter()
        self.tf: List[Counter] = []
        self.lens: List[int] = []
        for d in docs:
            toks = tokenize(d["text"])
            tf = Counter(toks)
            self.tf.append(tf)
            self.lens.append(len(toks))
            for t in tf:
                self.df[t] += 1
        self.N = len(docs)
        self.avgdl = (sum(self.lens) / self.N) if self.N else 0.0

    def search(self, query: str, limit: int = 5) -> List[Dict]:
        q = tokenize(query)
        if not q or not self.N:
            return []
        scored = []
        for i in range(self.N):
            s = 0.0
            dl = self.lens[i] or 1
            for t in q:
                f = self.tf[i].get(t)
                if not f:
                    continue
                idf = math.log(1 + (self.N - self.df[t] + 0.5) / (self.df[t] + 0.5))
                s += idf * (f * (self.k1 + 1)) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            if s > 0:
                scored.append((s, i))
        scored.sort(reverse=True)
        out = []
        for s, i in scored[:limit]:
            d = self.docs[i]
            out.append({"title": d["title"], "url": d.get("url", ""), "date": d.get("date", ""),
                        "source": d.get("source", "canon"), "score": round(s, 3),
                        "snippet": _snippet(d["text"], q)})
        return out


def _snippet(text: str, q: List[str], width: int = 160) -> str:
    """命中窗口片段（本地返回给调用方，不上传——03 号第 2 层边界）。"""
    low = text.lower()
    best, best_pos = 0, 0
    for t in q[:6]:
        pos = low.find(t)
        if pos >= 0:
            score = sum(1 for x in q if x in low[max(0, pos - 80):pos + 80])
            if score > best:
                best, best_pos = score, pos
    start = max(0, best_pos - 40)
    return text[start:start + width].replace("\n", " ").strip()


def split_dirs(spec: Optional[str]) -> List[str]:
    """把环境变量的目录说明拆成目录列表。

    多个目录用 os.pathsep 分隔（macOS/Linux 为 ':'，Windows 为 ';'），顺序即加载顺序；
    空项与不存在的目录静默忽略——语料是可选配置，配错不应让服务起不来。
    """
    return [d for d in (x.strip() for x in (spec or "").split(os.pathsep)) if d and os.path.isdir(d)]


def _unquote(v: str) -> str:
    """frontmatter 值两侧成对的一层引号去掉（title: 'Foo: bar' 是 YAML 的常见写法）。"""
    return v[1:-1].strip() if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"" else v


def load_corpus(canon_dir: str, analysis_dir: Optional[str] = None) -> List[Dict]:
    """从用户自备目录加载 markdown（每个目录只读一层、只认 .md）。

    canon_dir / analysis_dir 均可含多个目录（见 split_dirs）；为空或全不存在 → 返回空（不报错，服务照常）。
    """
    docs: List[Dict] = []
    seen = set()
    for src, spec in (("canon", canon_dir), ("analysis", analysis_dir)):
        for d in split_dirs(spec):
            for fn in sorted(os.listdir(d)):
                if not fn.endswith(".md"):
                    continue
                p = os.path.join(d, fn)
                real = os.path.realpath(p)
                if real in seen:      # 经软链/重复配置到达的同一文件只收一次，免得在 BM25 里加倍
                    continue
                try:
                    text = open(p, encoding="utf-8").read()
                except OSError:
                    continue
                seen.add(real)
                fm = {}
                if text.startswith("---"):
                    parts = text.split("---", 2)
                    if len(parts) >= 3:
                        for line in parts[1].splitlines():
                            if ":" in line:
                                k, v = line.split(":", 1)
                                fm[k.strip()] = _unquote(v.strip())
                        text = parts[2]
                docs.append({"title": fm.get("title", fn[:-3]), "url": fm.get("url", ""),
                             "date": fm.get("date", ""), "source": src, "text": text})
    return docs


def build_index(canon_dir: str, analysis_dir: Optional[str] = None) -> BM25:
    return BM25(load_corpus(canon_dir, analysis_dir))
