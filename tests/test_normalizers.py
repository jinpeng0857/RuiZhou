"""自动回归测试：双引擎原始 JSON 标准化。
只检查函数输出和边界条件；注释不改变任何断言或测试数据。

原有技术备注（保留供进一步查阅）：
Engine-output normalizers: schema mapping only, no routing, no models.
"""
from __future__ import annotations
import json
import zipfile
from pathlib import Path

import pymupdf
import pytest

from qy_rag.parsing.normalize import (
    ParserError, normalize_mineru, normalize_opendataloader, safe_extract,
)


def _pdf(tmp_path: Path) -> Path:
    """测试辅助函数：为“双引擎原始 JSON 标准化”准备模拟数据或验证条件，不参与生产运行。
    """
    p = tmp_path / '测试手册.pdf'
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), 'Manual test')
        doc.save(p)
    return p


def _odl(*, bad_table: bool = False):
    """测试辅助函数：为“双引擎原始 JSON 标准化”准备模拟数据或验证条件，不参与生产运行。
    """
    table = {'type': 'table', 'id': 4, 'page number': 1, 'number of rows': 2,
             'number of columns': 2, 'rows': [] if bad_table else [
                 {'type': 'table row', 'row number': 1, 'cells': [
                     {'row number': 1, 'column number': 1, 'row span': 1, 'column span': 1,
                      'kids': [{'type': 'paragraph', 'content': 'Field'}]},
                     {'row number': 1, 'column number': 2, 'row span': 1, 'column span': 1,
                      'kids': [{'type': 'paragraph', 'content': 'Value'}]}]}]}
    return {'file name': 'x.pdf', 'number of pages': 1, 'title': 'Manual',
            'kids': [{'type': 'page', 'page number': 1, 'kids': [
                {'type': 'heading', 'id': 1, 'page number': 1, 'heading level': 1, 'content': 'Setup'},
                {'type': 'paragraph', 'id': 2, 'page number': 1, 'content': 'click settings'},
                table]}]}


def _mineru():
    """测试辅助函数：为“双引擎原始 JSON 标准化”准备模拟数据或验证条件，不参与生产运行。
    """
    return {'schema': 'docvortex.middle', 'schema_version': '2.0',
            'pages': [{'page_idx': 0, 'blocks': [
                {'type': 'title', 'index': 0, 'content': [{'type': 'text', 'content': 'Parsed by MinerU'}]},
                {'type': 'table', 'index': 1, 'content': [{'type': 'html', 'content': '<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>'}]}
            ]}]}


def test_opendataloader_cells_and_source(tmp_path):
    """回归测试：检查“OpenDataLoader 单元格 与 来源”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    payload = _odl()
    cell = payload['kids'][0]['kids'][-1]['rows'][0]['cells'][0]
    cell['kids'].extend([
        {'type': 'image', 'id': 10, 'source': 'images/first.png'},
        {'type': 'image', 'id': 11, 'source': 'images/second.png'},
    ])
    result = normalize_opendataloader(payload, pdf, tmp_path / 'data', 'aaa')
    assert result.parser_image_counts == {1: 2}
    assert [(image.source_ref, image.image_path) for image in result.tables[0].cells[0].images] == [
        ('10', 'images/first.png'), ('11', 'images/second.png'),
    ]
    assert result.parser == 'opendataloader'
    assert result.tables[0].cells[0].text == 'Field'
    assert result.layout_blocks[0].kind == 'heading'
    assert result.pages[0].page_image


def test_opendataloader_header_and_footer_semantics_reach_text_blocks(tmp_path):
    payload = _odl()
    payload['kids'][0]['kids'] = [
        {'type': 'header', 'page number': 1, 'kids': [
            {'type': 'container', 'kids': [
                {'type': 'paragraph', 'content': '设备操作手册'}]}]},
        {'type': 'footer', 'page number': 1, 'kids': [
            {'type': 'paragraph', 'content': '内部资料'}]},
    ]

    record = normalize_opendataloader(payload, _pdf(tmp_path), tmp_path / 'data', 'furniture')

    assert [(block.kind, block.label, block.text) for block in record.layout_blocks] == [
        ('page_header', 'page_header', '设备操作手册'),
        ('page_footer', 'page_footer', '内部资料'),
    ]


def test_mineru_middle_json_and_cells(tmp_path):
    """回归测试：检查“MinerU middle json 与 单元格”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    payload = _mineru()
    html = payload['pages'][0]['blocks'][1]['content'][0]
    html['content'] = html['content'].replace(
        '<td>2</td>', '<td>2<img src="images/first.jpg"/><img src="images/second.jpg"/></td>')
    record = normalize_mineru(payload, pdf, tmp_path / 'data', 'bbb')
    assert record.parser_image_counts == {1: 2}
    assert [image.source_ref for image in record.tables[0].cells[-1].images] == [
        'images/first.jpg', 'images/second.jpg',
    ]
    assert record.parser == 'mineru'
    assert len(record.tables[0].cells) == 4
    assert record.tables[0].cells[-1].text == '2'
    assert record.sections[0].title == 'Parsed by MinerU'


def test_invalid_mineru_contract(tmp_path):
    """回归测试：检查“无效 MinerU contract”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    with pytest.raises(ParserError, match='MiddleJson'):
        normalize_mineru({'pages': []}, _pdf(tmp_path), tmp_path / 'data', 'bad')


def test_invalid_parser_page_number_raises_parser_error(tmp_path):
    payload = _mineru()
    payload['pages'][0]['page_idx'] = 'page-one'

    with pytest.raises(ParserError, match='page_idx'):
        normalize_mineru(payload, _pdf(tmp_path), tmp_path / 'data', 'bad-page')


def test_invalid_odl_heading_level_raises_parser_error(tmp_path):
    payload = _odl()
    payload['kids'][0]['kids'][0]['heading level'] = 'top'

    with pytest.raises(ParserError, match='heading level'):
        normalize_opendataloader(payload, _pdf(tmp_path), tmp_path / 'data', 'bad-heading')


def test_zip_path_traversal(tmp_path):
    """回归测试：检查“zip path traversal”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    p = tmp_path / 'bad.zip'
    with zipfile.ZipFile(p, 'w') as z:
        z.writestr('../evil.txt', 'bad')
    with pytest.raises(ParserError, match='Unsafe'):
        safe_extract(p, tmp_path / 'unpack')


def test_zip_expansion_limit_is_checked_before_extracting(tmp_path, monkeypatch):
    import qy_rag.parsing.normalize as normalize

    p = tmp_path / 'oversized.zip'
    with zipfile.ZipFile(p, 'w') as archive:
        archive.writestr('payload.txt', '12345')
    monkeypatch.setattr(normalize, 'MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES', 4, raising=False)

    with pytest.raises(ParserError, match='limit'):
        safe_extract(p, tmp_path / 'unpack')


def test_zip_member_count_and_single_file_limits(tmp_path):
    p = tmp_path / 'bounded.zip'
    with zipfile.ZipFile(p, 'w') as archive:
        archive.writestr('first.txt', '12345')
        archive.writestr('second.txt', 'x')

    with pytest.raises(ParserError, match='member-count limit'):
        safe_extract(p, tmp_path / 'count-limited', max_members=1)
    with pytest.raises(ParserError, match='member uncompressed-size limit'):
        safe_extract(p, tmp_path / 'file-limited', max_member_uncompressed_bytes=4)


def test_mineru_rejects_excessive_html_table_spans(tmp_path, monkeypatch):
    import qy_rag.parsing.normalize as normalize

    monkeypatch.setattr(normalize, 'MAX_TABLE_SPAN', 4, raising=False)
    payload = _mineru()
    payload['pages'][0]['blocks'][1]['content'][0]['content'] = (
        '<table><tr><td rowspan="5">Group</td><td>A</td></tr></table>')

    with pytest.raises(ParserError, match='span'):
        normalize_mineru(payload, _pdf(tmp_path), tmp_path / 'data', 'large-span')


def test_mineru_rejects_excessive_expanded_table_grid(tmp_path, monkeypatch):
    import qy_rag.parsing.normalize as normalize

    monkeypatch.setattr(normalize, 'MAX_TABLE_GRID_SLOTS', 1, raising=False)
    payload = _mineru()
    payload['pages'][0]['blocks'][1]['content'][0]['content'] = (
        '<table><tr><td>A</td><td>B</td></tr></table>')

    with pytest.raises(ParserError, match='grid exceeds limit'):
        normalize_mineru(payload, _pdf(tmp_path), tmp_path / 'data', 'large-grid')


def test_odl_pdf_bottom_left_bbox_converted(tmp_path):
    """回归测试：检查“OpenDataLoader PDF bottom left 坐标框 converted”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    payload = _odl()
    payload['kids'][0]['kids'][0]['bounding box'] = {'left': 10, 'bottom': 50, 'right': 100, 'top': 70}
    record = normalize_opendataloader(payload, pdf, tmp_path / 'data', 'xyz')
    assert record.layout_blocks[0].bbox == [10.0, record.pages[0].height - 70.0,
                                            100.0, record.pages[0].height - 50.0]


def test_odl_out_of_page_bbox_is_cleared_and_reported(tmp_path):
    pdf = _pdf(tmp_path)
    payload = _odl()
    payload['kids'][0]['kids'][0]['bounding box'] = {
        'left': -1, 'bottom': 10, 'right': 100, 'top': 30,
    }

    record = normalize_opendataloader(payload, pdf, tmp_path / 'data', 'bad-bbox')

    assert record.layout_blocks[0].bbox is None
    assert any('invalid bbox' in warning for warning in record.warnings)


def test_mineru_out_of_page_bbox_is_cleared_and_reported(tmp_path):
    pdf = _pdf(tmp_path)
    payload = _mineru()
    with pymupdf.open(pdf) as document:
        page_width = document[0].rect.width
    payload['pages'][0]['blocks'][0]['bbox'] = [10, 10, page_width + 10, 20]

    record = normalize_mineru(payload, pdf, tmp_path / 'data', 'bad-bbox')

    assert record.layout_blocks[0].bbox is None
    assert any('invalid bbox' in warning for warning in record.warnings)


def test_mineru_html_rowspan_positions(tmp_path):
    """回归测试：检查“MinerU html rowspan positions”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    payload = _mineru()
    payload['pages'][0]['blocks'][1]['content'][0]['content'] = ('<table>'
        '<tr><td rowspan="2">Group</td><td>A</td></tr>'
        '<tr><td>B</td></tr></table>')
    record = normalize_mineru(payload, pdf, tmp_path / 'data', 'xyz')
    cells = record.tables[0].cells
    assert [(c.row_index, c.column_index) for c in cells] == [(0, 0), (0, 1), (1, 1)]


def test_cli_known_complex_from_config(tmp_path, monkeypatch):
    """回归测试：检查“cli known complex from config”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    import scripts.parse_pdfs as cli
    sources = tmp_path / 'source_documents'
    sources.mkdir()
    pdf = _pdf(sources)
    config = tmp_path / 'pipeline.yaml'
    config.write_text('pdf:\n  routing:\n    known_complex_filenames:\n      - "测试手册.pdf"\n  mineru:\n    tier: basic\n', encoding='utf-8')
    seen = []

    class FakeRouter:
        """测试辅助对象／方法：服务于“双引擎原始 JSON 标准化”场景，仅用于自动回归验证。
        """
        def __init__(self, *args, **kwargs):
            """测试辅助函数：为“双引擎原始 JSON 标准化”准备模拟数据或验证条件，不参与生产运行。
            """
            pass

        def parse(self, p, **kwargs):
            """测试辅助对象／方法：服务于“双引擎原始 JSON 标准化”场景，仅用于自动回归验证。
            """
            seen.append(kwargs)
            return type('Result', (), {'parser': 'opendataloader+mineru', 'escalated_pages': [1],
                                       'doc_id': 'test-document',
                                       'mineru_error': None, 'layout_path': tmp_path / 'out.json',
                                       'manifest_path': tmp_path / 'manifest.json'})()

    monkeypatch.setattr(cli, 'PageRouter', FakeRouter)
    assert cli.main(['--data-dir', str(tmp_path), '--config', str(config)]) == 0
    assert seen[0]['known_complex'] is True


def test_figure_region_crop_from_local_pdf(tmp_path):
    """回归测试：检查“figure region crop from local PDF”这一情形，确保双引擎原始 JSON 标准化的处理结果符合断言。
    """
    pdf = _pdf(tmp_path)
    payload = _odl()
    payload['kids'][0]['kids'].append({'type': 'image', 'id': 99, 'page number': 1,
                                       'bounding box': {'left': 10, 'bottom': 20, 'right': 100, 'top': 120}})
    record = normalize_opendataloader(payload, pdf, tmp_path / 'data', 'xyz')
    from qy_rag.parsing.normalize import _materialize_figure_crops
    _materialize_figure_crops(record, pdf, tmp_path / 'data')
    assert Path(record.figures[0].image_path).is_file()
