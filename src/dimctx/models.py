# SPDX-License-Identifier: AGPL-3.0-or-later
"""models——MCP tool 返回类型（Pydantic v2；无 pydantic 时降级为 dataclass 便于单测）。"""

from typing import Dict, List, Optional

try:  # pragma: no cover - 取决于环境
    from pydantic import BaseModel
    _HAS_PYDANTIC = True
except ImportError:  # pragma: no cover
    from dataclasses import dataclass

    def BaseModel(**kw):  # type: ignore
        raise RuntimeError("pydantic 不可用")

    _HAS_PYDANTIC = False


class TableAnalysis(BaseModel):  # type: ignore
    role: str
    grain: List[str] = []
    scd_hint: str = ""
    bus_matrix_cell: str = ""
    canon_refs: List[str] = []
    confidence: float = 0.0
    signals: List[str] = []


class CanonHit(BaseModel):  # type: ignore
    title: str
    url: str = ""
    date: str = ""
    source: str = "canon"
    score: float = 0.0
    snippet: str = ""


class MatrixCell(BaseModel):  # type: ignore
    dim: str
    cell: str
    column: str = ""
    type: str = ""


class MatrixView(BaseModel):  # type: ignore
    table: str = ""
    cells: List[MatrixCell] = []
    hits: int = 0
    note: str = ""


class ComplexityReport(BaseModel):  # type: ignore
    case_when: int = 0
    join_depth: int = 0
    subq_depth: int = 0
    agg_nest: int = 0
    verdict: str = "PASS"
    guidance: str = ""
