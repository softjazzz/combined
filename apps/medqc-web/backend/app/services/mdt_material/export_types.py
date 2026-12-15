"""只含可导出文字及列布局。渲染器不能接触材料原件、账号或取证上下文。"""

from dataclasses import dataclass


class ExportBlocked(Exception):
    """不能安全生成成品，禁止携带原文或底层异常。"""


@dataclass(frozen=True)
class ExportTable:
    caption: str
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    widths: tuple[int, ...]


@dataclass(frozen=True)
class ExportSection:
    heading: str
    paragraphs: tuple[str, ...] = ()
    tables: tuple[ExportTable, ...] = ()


@dataclass(frozen=True)
class ExportView:
    title: str
    scope: str
    declaration: str
    watermark: str
    sections: tuple[ExportSection, ...]
