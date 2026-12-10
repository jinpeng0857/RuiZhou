"""云端 OpenAI 兼容 VLM 视觉提取模块：用于解析矢量 CAD 爆炸图中的 BOM 明细表与图面标注。"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError
import pymupdf

from qy_rag.schemas.document import (
    DocumentRecord,
    LayoutBlockRecord,
    TableCellRecord,
    TableRecord,
)


VLM_CAD_SYSTEM_PROMPT = """你是工业设备 CAD 爆炸图、装配图与电路图解析专家。
请仔细阅读提供的图纸（包含整图与可能的局部放大图），严格提取所有可见文字信息，禁止编造图中不存在的零件号或文字。
若是电路图或接线原理图：
- 仅逐字抄录图中明确成行的图例说明（如线号、线色与信号对应表）或表格文字。
- 严禁将接口符号（如 P1、P2、SZD、U? 等）旁的引脚序号或邻近网络标号自行拼凑成“P1: +24V, 2, 1”形式的端子定义；无法确认归属的零散丝印不要写入 callouts。

请只返回一个合法的 JSON 对象，结构如下：
{
  "title": "图纸名称或图框标题（若无则为空字符串）",
  "drawing_number": "图号或物料总编码（若无则为空字符串）",
  "bom_rows": [
    {
      "item_no": "序号（如 1、2）",
      "part_number": "代号/图号/物料编码",
      "name": "零件名称",
      "quantity": "数量",
      "spec": "规格/型号/材料（若无则为空字符串）",
      "remark": "备注（若无则为空字符串）"
    }
  ],
  "notes": ["技术要求、装配说明、注意事项等整句文字"],
  "callouts": ["图面中未在明细表出现的其他标注、尺寸、接口或零件说明"]
}"""


@dataclass(frozen=True)
class VlmConfig:
    """云端 VLM 接口配置。"""

    api_url: str
    api_key: str
    model_id: str
    timeout_seconds: float = 120.0


class CadBomRow(BaseModel):
    """CAD 爆炸图 BOM 明细表行。"""

    item_no: str = ""
    part_number: str = ""
    name: str = ""
    quantity: str = ""
    spec: str = ""
    remark: str = ""


class CadPageExtraction(BaseModel):
    """单页 CAD 爆炸图的结构化视觉提取结果。"""

    title: str = ""
    drawing_number: str = ""
    bom_rows: list[CadBomRow] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    callouts: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class VlmExtractionResult:
    """包含结构化结果与调用元数据的返回值。"""

    extraction: CadPageExtraction
    model_id: str
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


def load_vlm_config(env: dict[str, str] | None = None) -> VlmConfig:
    """从环境变量读取并校验 VLM 配置（缺失或非法时直接抛出 ValueError）。"""
    source = os.environ if env is None else env
    api_url = source.get("VLM_API_URL", "").strip()
    api_key = source.get("VLM_API_KEY", "").strip()
    model_id = source.get("VLM_MODEL_ID", "").strip()
    raw_timeout = source.get("VLM_TIMEOUT_SECONDS", "120").strip() or "120"

    if not api_url:
        raise ValueError("Missing required environment variable: VLM_API_URL")
    if not api_key:
        raise ValueError("Missing required environment variable: VLM_API_KEY")
    if not model_id:
        raise ValueError("Missing required environment variable: VLM_MODEL_ID")

    parsed = urlsplit(api_url)
    host = (parsed.hostname or "").lower()
    is_local = host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme not in {"http", "https"} or (parsed.scheme == "http" and not is_local):
        raise ValueError("VLM_API_URL must use HTTPS for remote endpoints")

    try:
        timeout = float(raw_timeout)
    except ValueError as exc:
        raise ValueError("VLM_TIMEOUT_SECONDS must be a positive number") from exc
    if timeout <= 0:
        raise ValueError("VLM_TIMEOUT_SECONDS must be greater than 0")

    return VlmConfig(
        api_url=api_url,
        api_key=api_key,
        model_id=model_id,
        timeout_seconds=timeout,
    )


def try_load_vlm_config(env: dict[str, str] | None = None) -> VlmConfig | None:
    """若未配置 VLM_API_URL 则返回 None；已配置时严格校验并返回 VlmConfig。"""
    source = os.environ if env is None else env
    if not source.get("VLM_API_URL", "").strip():
        return None
    return load_vlm_config(source)


def render_cad_page_images(
    pdf_path: str | Path,
    page_no: int = 1,
    *,
    max_side_px: int = 2400,
    include_bom_crops: bool = True,
) -> list[tuple[str, bytes]]:
    """将 CAD PDF 指定页渲染为高分辨率整图，并可选裁剪右侧/右下角 BOM 区域。"""
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF file not found: {path}")
    if page_no < 1:
        raise ValueError("page_no must be >= 1")

    with pymupdf.open(path) as doc:
        if page_no > len(doc):
            raise ValueError(f"page_no {page_no} exceeds page count {len(doc)}")
        page = doc[page_no - 1]
        rect = page.rect
        longest = max(rect.width, rect.height)
        scale = min(3.0, max_side_px / longest) if longest > 0 else 2.0
        full_pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        images: list[tuple[str, bytes]] = [("full_page", full_pix.tobytes("png"))]

        if include_bom_crops and longest > 0:
            # CAD 明细表通常位于右侧或右下角，放大裁剪可显著提升小字与零件号识别率。
            bom_clip = pymupdf.Rect(rect.width * 0.45, rect.height * 0.45, rect.width, rect.height)
            crop_longest = max(bom_clip.width, bom_clip.height)
            crop_scale = min(4.0, max_side_px / crop_longest) if crop_longest > 0 else 2.5
            crop_pix = page.get_pixmap(
                matrix=pymupdf.Matrix(crop_scale, crop_scale),
                clip=bom_clip,
                alpha=False,
            )
            images.append(("bottom_right_bom_crop", crop_pix.tobytes("png")))
    return images


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def extract_cad_page_with_vlm(
    pdf_path: str | Path,
    page_no: int = 1,
    *,
    config: VlmConfig | None = None,
    client: Any = None,
    max_side_px: int = 2400,
    include_bom_crops: bool = True,
) -> VlmExtractionResult:
    """调用云端 OpenAI 兼容 VLM 提取单页 CAD 爆炸图结构化信息。"""
    resolved_config = config or load_vlm_config()
    rendered = render_cad_page_images(
        pdf_path,
        page_no=page_no,
        max_side_px=max_side_px,
        include_bom_crops=include_bom_crops,
    )

    user_content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                f"请提取这份 CAD 图纸（文件：{Path(pdf_path).name}，第 {page_no} 页）的"
                "标题、完整 BOM 零件明细表、技术要求和图面标注。"
                "如同时提供了右下角局部放大图，请以局部放大图核对细小零件号与文字。"
            ),
        }
    ]
    for _label, png_bytes in rendered:
        b64 = base64.b64encode(png_bytes).decode("ascii")
        user_content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64}"},
        })

    api_client = client or OpenAI(
        base_url=resolved_config.api_url,
        api_key=resolved_config.api_key,
        timeout=resolved_config.timeout_seconds,
    )
    response = api_client.chat.completions.create(
        model=resolved_config.model_id,
        messages=[
            {"role": "system", "content": VLM_CAD_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        temperature=0.0,
        response_format={"type": "json_object"},
    )
    raw_content = response.choices[0].message.content if response.choices else None
    if not raw_content or not isinstance(raw_content, str):
        raise ValueError("VLM returned empty response content")

    try:
        payload = json.loads(_strip_json_fences(raw_content))
        extraction = CadPageExtraction.model_validate(payload)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ValueError(f"VLM response failed schema validation: {type(exc).__name__}") from exc

    usage = getattr(response, "usage", None)
    return VlmExtractionResult(
        extraction=extraction,
        model_id=resolved_config.model_id,
        prompt_tokens=getattr(usage, "prompt_tokens", None),
        completion_tokens=getattr(usage, "completion_tokens", None),
        total_tokens=getattr(usage, "total_tokens", None),
    )


def format_extraction_markdown(extraction: CadPageExtraction) -> str:
    """将提取结果格式化为便于人工核对的 Markdown 文本。"""
    lines: list[str] = []
    if extraction.title:
        lines.append(f"# {extraction.title}")
    if extraction.drawing_number:
        lines.append(f"- 图号：{extraction.drawing_number}")
    if extraction.bom_rows:
        lines.append("\n## 零件明细表 (BOM)")
        lines.append("| 序号 | 代号/零件号 | 名称 | 数量 | 规格 | 备注 |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for row in extraction.bom_rows:
            lines.append(
                f"| {row.item_no} | {row.part_number} | {row.name} | "
                f"{row.quantity} | {row.spec} | {row.remark} |"
            )
    if extraction.notes:
        lines.append("\n## 技术要求与说明")
        lines.extend(f"- {note}" for note in extraction.notes)
    if extraction.callouts:
        lines.append("\n## 图面标注")
        lines.extend(f"- {callout}" for callout in extraction.callouts)
    return "\n".join(lines).strip()


def apply_vlm_cad_extraction_to_record(
    record: DocumentRecord,
    page_no: int,
    extraction: CadPageExtraction,
) -> bool:
    """将 VLM 提取的 CAD 标题、BOM 表与说明注入 DocumentRecord，保留原页图块。"""
    added = False
    next_reading = max((b.reading_order for b in record.layout_blocks), default=0) + 1
    next_page_order = max(
        (b.page_order for b in record.layout_blocks if b.page_number == page_no),
        default=0,
    ) + 1
    prefix = f"{record.doc_id}_p{page_no}_vlm"

    def _append_block(kind: str, label: str, text: str, table_id: str | None = None) -> None:
        nonlocal next_reading, next_page_order, added
        cleaned = text.strip()
        if not cleaned and table_id is None:
            return
        record.layout_blocks.append(
            LayoutBlockRecord(
                block_id=f"{prefix}_block_{next_reading:05d}",
                page_number=page_no,
                reading_order=next_reading,
                page_order=next_page_order,
                kind=kind,
                label=label,
                text=cleaned,
                source_ref=f"vlm://page/{page_no}/block/{next_reading}",
                table_id=table_id,
                engine="vlm",
            )
        )
        next_reading += 1
        next_page_order += 1
        added = True

    if extraction.title:
        title_text = (
            f"{extraction.title}（图号：{extraction.drawing_number}）"
            if extraction.drawing_number
            else extraction.title
        )
        _append_block("title", "title", title_text)
    elif extraction.drawing_number:
        _append_block("paragraph", "text", f"图号：{extraction.drawing_number}")

    if extraction.bom_rows:
        table_id = f"{prefix}_bom_table"
        headers = ["序号", "代号/零件号", "名称", "数量", "规格", "备注"]
        cells: list[TableCellRecord] = []
        for col_idx, header in enumerate(headers):
            cells.append(
                TableCellRecord(
                    cell_id=f"{table_id}_r0_c{col_idx}",
                    table_id=table_id,
                    page_number=page_no,
                    row_index=0,
                    column_index=col_idx,
                    text=header,
                    normalized_text=header,
                    column_header=True,
                )
            )
        for row_idx, row in enumerate(extraction.bom_rows, start=1):
            values = [
                row.item_no.strip(),
                row.part_number.strip(),
                row.name.strip(),
                row.quantity.strip(),
                row.spec.strip(),
                row.remark.strip(),
            ]
            for col_idx, val in enumerate(values):
                cells.append(
                    TableCellRecord(
                        cell_id=f"{table_id}_r{row_idx}_c{col_idx}",
                        table_id=table_id,
                        page_number=page_no,
                        row_index=row_idx,
                        column_index=col_idx,
                        text=val,
                        normalized_text=val,
                    )
                )
        record.tables.append(
            TableRecord(
                table_id=table_id,
                page_numbers=[page_no],
                num_rows=len(extraction.bom_rows) + 1,
                num_cols=len(headers),
                caption=f"{extraction.title} 零件明细表".strip(),
                source_ref=f"vlm://page/{page_no}/table/bom",
                reading_order=next_reading,
                engine="vlm",
                cells=cells,
            )
        )
        _append_block("table", "table", "", table_id=table_id)

    for note in extraction.notes:
        _append_block("paragraph", "text", note)
    for callout in extraction.callouts:
        _append_block("paragraph", "text", callout)

    if added:
        text_chunks = [b.text.strip() for b in record.layout_blocks if b.text and b.text.strip()]
        record.reading_text = "\n\n".join(text_chunks)
    return added
