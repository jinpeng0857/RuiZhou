"""通过 PyMuPDF 读取 PDF 页面的客观特征。
文字层长度、表格线几何信息、图片覆盖率等用于路由风险判断，不代替解析器正文。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import unicodedata
from typing import Any

_WHITESPACE = re.compile(r"\s+")
MIN_TEXT_LAYER_CHARS = 40


def normalized_char_count(text: str) -> int:
    """统计规范化后可见字符数，为页面文字覆盖率判断提供分母。    """
    return len(_WHITESPACE.sub("", unicodedata.normalize("NFKC", text or "")))


@dataclass
class TableGeometry:
    """从原始 PDF 线条推断的表格几何候选；不是解析后的表格正文。
    """
    page_number: int
    rows: int
    cols: int
    bbox: list[float] | None = None

    def as_dict(self) -> dict[str, Any]:
        """将数据模型转换为便于写日志与 JSON 的字典。
        """
        return {"page_number": self.page_number, "rows": self.rows,
                "cols": self.cols, "bbox": self.bbox}


@dataclass
class PageProfile:
    """单页的原始 PDF 信号：文本长度、图片面积、路径数量、表格几何等。
    """
    page_number: int
    width: float = 0.0
    height: float = 0.0
    text_chars: int = 0
    image_count: int | None = 0
    image_area_ratio: float | None = 0.0
    vector_paths: int | None = 0
    tables: list[TableGeometry] = field(default_factory=list)
    landscape: bool = False
    detection_errors: dict[str, str] = field(default_factory=dict)

    @property
    def has_text_layer(self) -> bool:
        """判断此页是否有可提取文本层。
        """
        return self.text_chars >= MIN_TEXT_LAYER_CHARS

    @property
    def looks_scanned(self) -> bool:
        """结合文本层和图片覆盖率判断页面是否更像扫描件。
        """
        return (self.text_chars < MIN_TEXT_LAYER_CHARS
                and self.image_area_ratio is not None and self.image_area_ratio >= 0.45)

    @property
    def tables_detected(self) -> int | None:
        """判断原始 PDF 几何检测是否发现疑似表格。
        """
        return None if "tables" in self.detection_errors else len(self.tables)

    @property
    def table_rows(self) -> int | None:
        """返回页面几何候选表格的行数信息。
        """
        return None if "tables" in self.detection_errors else max((table.rows for table in self.tables), default=0)

    @property
    def table_cols(self) -> int | None:
        """返回页面几何候选表格的列数信息。
        """
        return None if "tables" in self.detection_errors else max((table.cols for table in self.tables), default=0)

    def as_dict(self) -> dict[str, Any]:
        """将数据模型转换为便于写日志与 JSON 的字典。
        """
        return {
            "page_number": self.page_number, "width": self.width,
            "height": self.height, "text_chars": self.text_chars,
            "image_count": self.image_count,
            "image_area_ratio": self.image_area_ratio,
            "vector_paths": self.vector_paths,
            "tables_detected": self.tables_detected,
            "table_rows": self.table_rows, "table_cols": self.table_cols,
            "tables": [table.as_dict() for table in self.tables],
            "landscape": self.landscape,
            "detection_errors": dict(self.detection_errors),
        }


def profile_pdf(pdf_path: str | Path, *, detect_tables: bool = True,
                page_numbers: set[int] | None = None) -> dict[int, PageProfile]:
    """遍历 PDF 各页提取客观特征；detect_tables 可关闭较贵的几何表格检测。    """
    import pymupdf

    profiles: dict[int, PageProfile] = {}
    with pymupdf.open(Path(pdf_path)) as pdf:
        for index, page in enumerate(pdf, 1):
            if page_numbers and index not in page_numbers:
                continue
            width = float(page.rect.width)
            height = float(page.rect.height)
            profile = PageProfile(page_number=index, width=width, height=height,
                                  text_chars=normalized_char_count(page.get_text("text")),
                                  landscape=width > height)
            try:
                info = list(page.get_image_info())
                area = 0.0
                for item in info:
                    bbox = item.get("bbox")
                    if bbox:
                        area += max(0.0, float(bbox[2]) - float(bbox[0])) * \
                                max(0.0, float(bbox[3]) - float(bbox[1]))
                profile.image_count = len(info)
                if width * height:
                    profile.image_area_ratio = round(min(1.0, area / (width * height)), 4)
            except (RuntimeError, ValueError, AttributeError, TypeError, IndexError) as exc:
                profile.detection_errors["images"] = type(exc).__name__
                profile.image_count = None
                profile.image_area_ratio = None
            try:
                profile.vector_paths = len(page.get_drawings())
            except (RuntimeError, ValueError, AttributeError, TypeError) as exc:
                profile.detection_errors["vectors"] = type(exc).__name__
                profile.vector_paths = None
            if detect_tables:
                try:
                    tables = []
                    for table in page.find_tables().tables:
                        rows, cols = table.row_count, table.col_count
                        if rows < 2 or cols < 2:
                            continue
                        bbox = [float(value) for value in table.bbox] if table.bbox else None
                        tables.append(TableGeometry(index, rows, cols, bbox))
                    profile.tables = tables
                except (RuntimeError, ValueError, AttributeError, TypeError) as exc:
                    profile.detection_errors["tables"] = type(exc).__name__
            profiles[index] = profile
    return profiles
