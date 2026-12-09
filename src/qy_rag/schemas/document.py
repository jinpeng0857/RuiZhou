"""Pydantic 数据结构总表。
物理布局（Page/Block/Table/Cell）是解析器原始证据；逻辑布局（LogicalParagraph/LogicalTable）是可追溯的后处理视图。
请优先读这里，弄清字段的含义和引用关系。

原有技术备注（保留供进一步查阅）：
Source-traceable contracts across parsing, chunking, and retrieval.
"""
from typing import Literal
from pydantic import BaseModel, Field


# 物理层：以下记录来自某个解析器已经识别到的页面/文字/单元格。
# 物理层用于溯源；不要为了跨页合并直接覆盖原始文字。
class LayoutBlockRecord(BaseModel):
    """单个物理阅读块：类型、页码、顺序、文本、坐标及所属图表引用。
    
    原有技术备注（保留供进一步查阅）：
    A reading-order layout item with coordinates in top-left PDF points.
    """
    block_id: str
    page_number: int = Field(ge=1)
    reading_order: int = Field(ge=0)  # global document reading order
    page_order: int = Field(ge=0)  # reading order restricted to this page
    kind: str                      # title/heading/paragraph/caption/picture/table/...
    label: str                     # original parser item label
    text: str = ""
    bbox: list[float] | None = None  # [left, top, right, bottom]
    charspan: list[int] | None = None  # original parser text offsets, if present
    source_ref: str | None = None
    section_id: str | None = None
    heading_level: int | None = None
    figure_id: str | None = None
    table_id: str | None = None
    parent_ref: str | None = None
    engine: str | None = None  # which local parser produced this element


class LogicalParagraphRecord(BaseModel):
    """由多个物理文字块拼出的逻辑段落，保留 source_block_ids 以便回溯。
    
    原有技术备注（保留供进一步查阅）：
    A coherent paragraph assembled from ordered parser text regions.
    
        The original LayoutBlockRecord values are never overwritten. A paragraph
        may cite several blocks and may span adjacent PDF pages.
        
    """
    paragraph_id: str
    text: str
    source_block_ids: list[str] = Field(default_factory=list)
    page_numbers: list[int] = Field(default_factory=list)
    section_id: str | None = None
    across_pages: bool = False
    join_reasons: list[str] = Field(default_factory=list)


class ParagraphBoundaryRecord(BaseModel):
    """相邻文本块的边界决定：合并、分开或待人工复核。
    
    原有技术备注（保留供进一步查阅）：
    One explicit decision between adjacent source text fragments.
    """
    previous_block_id: str
    next_block_id: str
    previous_page: int = Field(ge=1)
    next_page: int = Field(ge=1)
    decision: Literal["join", "separate", "review"]
    reason: str
    resolved_by: Literal["rule", "vlm", "manual"] = "rule"
    reviewer_model_id: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1)


class SectionContentRecord(BaseModel):
    """一个标题下完整的章节正文，可以跨越多页。
    
    原有技术备注（保留供进一步查阅）：
    Full content below a heading, even when it crosses many pages.
    """
    section_id: str
    title: str
    page_numbers: list[int] = Field(default_factory=list)
    paragraph_ids: list[str] = Field(default_factory=list)
    block_ids: list[str] = Field(default_factory=list)
    figure_ids: list[str] = Field(default_factory=list)
    table_ids: list[str] = Field(default_factory=list)
    direct_text: str = ""
    full_text: str = ""  # includes descendant subsections


class TextPartRecord(BaseModel):
    """长度受控的检索输入片段，始终保留所依附的段落或章节来源。
    
    原有技术备注（保留供进一步查阅）：
    Token-safe piece; splits never overwrite a logical paragraph or section.
    """
    part_id: str
    owner_type: Literal["paragraph", "section"]
    owner_id: str
    part_index: int = Field(ge=1)
    part_count: int = Field(ge=1)
    text: str
    token_count: int = Field(ge=0)
    page_numbers: list[int] = Field(default_factory=list)
    source_block_ids: list[str] = Field(default_factory=list)


class CellImageRecord(BaseModel):
    """记录解析器图片引用及其在原始页面上的位置。"""

    source_ref: str
    image_path: str = ""
    bbox: list[float] | None = None


class TableCellRecord(BaseModel):
    """物理表格单元格：记录原始文字、行列号、rowspan/colspan、所属页。
    
    原有技术备注（保留供进一步查阅）：
    One physical/logical table cell, NOT a duplicate for each spanned grid slot.
    """
    cell_id: str
    table_id: str
    page_number: int | None = Field(default=None, ge=1)
    row_index: int = Field(ge=0)       # 0-based
    column_index: int = Field(ge=0)    # 0-based
    row_span: int = Field(default=1, ge=1)
    col_span: int = Field(default=1, ge=1)
    text: str = ""  # original cell content (conservatively cleaned)
    normalized_text: str = ""  # soft lines reflowed within THIS cell only
    bbox: list[float] | None = None
    column_header: bool = False
    row_header: bool = False
    row_section: bool = False
    fillable: bool = False
    content_ref: str | None = None
    images: list[CellImageRecord] = Field(default_factory=list)
    cell_image_path: str | None = None  # optional crop for inspection / later image-text association


class TableRecord(BaseModel):
    """单张物理表格，来自某一个解析器的原始识别结果。
    """
    table_id: str
    page_numbers: list[int] = Field(default_factory=list)
    num_rows: int = Field(ge=0)
    num_cols: int = Field(ge=0)
    bbox: list[float] | None = None
    caption: str | None = None
    raw_html: str | None = None
    caption_refs: list[str] = Field(default_factory=list)
    source_ref: str | None = None
    reading_order: int | None = None
    engine: str | None = None
    continues_previous: bool = False  # explicit native-parser table continuation evidence
    cells: list[TableCellRecord] = Field(default_factory=list)


class TableBoundaryRecord(BaseModel):
    """两个物理表格间的关系，分别记录是否同表和是否同逻辑行的决定。
    
    原有技术备注（保留供进一步查阅）：
    Independent judgments for table continuity and split-row continuity.
    """
    previous_table_id: str
    next_table_id: str
    previous_page: int = Field(ge=1)
    next_page: int = Field(ge=1)
    decision: Literal["join", "separate", "review"]
    reason: str
    resolved_by: Literal["rule", "vlm", "manual"] = "rule"
    confidence: float | None = Field(default=None, ge=0, le=1)
    reviewer_model_id: str | None = None
    row_decision: Literal["join", "separate", "review"] = "review"
    row_reason: str = ""
    row_resolved_by: Literal["rule", "vlm", "manual"] = "rule"
    row_confidence: float | None = Field(default=None, ge=0, le=1)
    row_reviewer_model_id: str | None = None


# 逻辑层：把分裂的物理内容视作一个整体，但必须携带原始 source_cell_ids。
# 可以理解为“同一句话的检索视图”，而不是重新识别 PDF。
class LogicalTableCellRecord(BaseModel):
    """可跨物理行／跨页的逻辑单元格，保留全部 source_cell_ids。
    
    原有技术备注（保留供进一步查阅）：
    Virtual cell assembled from one or more *unaltered* physical cells.
    """
    logical_cell_id: str
    row_index: int = Field(ge=0)
    column_index: int = Field(ge=0)
    row_span: int = Field(default=1, ge=1)
    col_span: int = Field(default=1, ge=1)
    text: str = ""
    source_cell_ids: list[str] = Field(default_factory=list)
    page_numbers: list[int] = Field(default_factory=list)
    across_pages: bool = False


class LogicalTableRecord(BaseModel):
    """由多个物理表格组成的逻辑表格；不覆盖原始表格记录。
    """
    logical_table_id: str
    source_table_ids: list[str] = Field(default_factory=list)
    page_numbers: list[int] = Field(default_factory=list)
    num_cols: int = Field(ge=0)
    cells: list[LogicalTableCellRecord] = Field(default_factory=list)
    ignored_repeated_header_cell_ids: list[str] = Field(default_factory=list)


class SectionRecord(BaseModel):
    """文档标题层级的一个章节入口，指向标题所在源块。
    """
    section_id: str
    title: str
    level: int = Field(ge=0)
    page_number: int = Field(ge=1)
    heading_block_id: str
    parent_section_id: str | None = None


class PageRecord(BaseModel):
    """一页 PDF 的尺寸、图片路径、块 ID 和基础抽取信息。
    """
    page_number: int = Field(ge=1)
    raw_text: str = ""
    clean_text: str = ""
    page_image: str
    width: float | None = None  # page width in PDF points
    height: float | None = None
    block_ids: list[str] = Field(default_factory=list)
    paragraph_ids: list[str] = Field(default_factory=list)


class FigureRecord(BaseModel):
    """图片对象：原始页码、位置、裁剪图和解析器来源。
    """
    figure_id: str
    page_number: int = Field(ge=1)
    image_path: str
    caption: str | None = None
    bbox: list[float] | None = None
    needs_review: bool = False
    source_ref: str | None = None
    caption_refs: list[str] = Field(default_factory=list)
    reading_order: int | None = None
    bbox_origin: str = "top_left"
    engine: str | None = None


# 统一根对象：路由、解析、逻辑拼接与检索层通过它交换数据。
class DocumentRecord(BaseModel):
    """统一文档根对象：汇总解析结果、逻辑视图和来源信息。
    """
    doc_id: str
    source_path: str
    title: str | None = None
    parser: str = "pymupdf"
    warnings: list[str] = Field(default_factory=list)
    layout_blocks: list[LayoutBlockRecord] = Field(default_factory=list)
    paragraphs: list[LogicalParagraphRecord] = Field(default_factory=list)
    paragraph_boundaries: list[ParagraphBoundaryRecord] = Field(default_factory=list)
    section_contents: list[SectionContentRecord] = Field(default_factory=list)
    text_parts: list[TextPartRecord] = Field(default_factory=list)
    reading_text: str = ""  # reconstructed in document reading order (cross-page joins)
    tables: list[TableRecord] = Field(default_factory=list)
    table_boundaries: list[TableBoundaryRecord] = Field(default_factory=list)
    logical_tables: list[LogicalTableRecord] = Field(default_factory=list)
    sections: list[SectionRecord] = Field(default_factory=list)
    pages: list[PageRecord] = Field(default_factory=list)
    parser_image_counts: dict[int, int] = Field(default_factory=dict)
    figures: list[FigureRecord] = Field(default_factory=list)
    applicable_models: list[str] = Field(default_factory=list)
