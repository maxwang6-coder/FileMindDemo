from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys

from docx import Document
from pypdf import PdfWriter
import pytest

from app.parse import DocxParser, ParseError, ParseLimits, PdfParser, TextParser
from scripts.seed_demo import _write_pdf


# 在全新解释器中验证按格式加载依赖，避免 pytest 已导入的库掩盖多余初始化。
@pytest.mark.parametrize('suffix,expected', [('.txt', []), ('.pdf', ['pypdf']), ('.docx', ['docx', 'lxml'])])
def test_parser_only_loads_dependencies_for_its_format(tmp_path, suffix, expected):
    path = tmp_path / ('sample' + suffix)
    if suffix == '.txt':
        path.write_text('same text', encoding='utf-8')
    elif suffix == '.pdf':
        _write_pdf(path, ['same text'])
    else:
        document = Document()
        document.add_paragraph('same text')
        document.save(path)
    script = '''import json, sys
from pathlib import Path
from app.parse import TextParser, PdfParser, DocxParser
assert not any(name in sys.modules for name in ('docx', 'lxml', 'pypdf'))
source = Path(sys.argv[1])
parser = {'.txt': TextParser, '.pdf': PdfParser, '.docx': DocxParser}[source.suffix]()
blocks = parser.parse(source)
print(json.dumps({'text': blocks[0].text.strip(),
                  'loaded': [name for name in ('docx', 'lxml', 'pypdf') if name in sys.modules]}))
'''
    result = subprocess.run([sys.executable, '-c', script, str(path)],
                            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
                            timeout=15, check=True)
    payload = json.loads(result.stdout)
    assert payload == {'text': 'same text', 'loaded': expected}


# 验证 UTF-8/BOM 解码保留原换行和组合字符，规范化文本单独保存。
@pytest.mark.parametrize('suffix', ['.txt', '.md'])
@pytest.mark.parametrize('bom', [b'', b'\xef\xbb\xbf'])
def test_text_parser_preserves_original_and_normalizes_separately(tmp_path, suffix, bom):
    path = tmp_path / ('notes' + suffix)
    original = 'cafe\u0301\r\n第二行\r第三行\n'
    path.write_bytes(bom + original.encode('utf-8'))
    blocks = TextParser().parse(path)
    assert len(blocks) == 1 and blocks[0].seq == 0
    assert blocks[0].text == original
    assert blocks[0].normalized_text == 'café\n第二行\n第三行\n'
    assert blocks[0].locator == {'kind': 'text', 'start_line': 1}


# 验证未知编码不使用替换字符，空正文也不伪造可检索文本。
@pytest.mark.parametrize('content,code', [(b'\xff\xfea\x00', 'unsupported_encoding'),
                                         (b' \r\n', 'empty_text')])
def test_text_parser_reports_encoding_and_empty_input(tmp_path, content, code):
    path = tmp_path / 'notes.txt'
    path.write_bytes(content)
    with pytest.raises(ParseError) as failure:
        TextParser().parse(path)
    assert failure.value.code == code and failure.value.status == 'unsupported'


# 验证 PDF 使用实际页序，即使中间空白页没有文本也不重新编号。
def test_pdf_locator_uses_physical_page_order(tmp_path):
    path = tmp_path / 'pages.pdf'
    _write_pdf(path, ['First page', '', 'Third page'])
    blocks = PdfParser().parse(path)
    assert [(b.seq, b.locator['page'], b.text.strip()) for b in blocks] == [
        (0, 1, 'First page'), (1, 3, 'Third page')]
    assert all(b.locator['kind'] == 'pdf_page' for b in blocks)


# 分别准备空白、损坏、加密 PDF，验证每种情况有可区别的错误码。
@pytest.mark.parametrize('kind,code,status', [('empty', 'pdf_no_text', 'unsupported'),
                                             ('broken', 'corrupt_pdf', 'failed'),
                                             ('encrypted', 'encrypted_pdf', 'unsupported')])
def test_pdf_failures_are_structured(tmp_path, kind, code, status):
    path = tmp_path / 'source.pdf'
    if kind == 'broken':
        path.write_bytes(b'not a pdf')
    elif kind == 'empty':
        _write_pdf(path, None)
    else:
        writer = PdfWriter()
        writer.add_blank_page(100, 100)
        writer.encrypt('test-only-password')
        with path.open('wb') as output:
            writer.write(output)
    with pytest.raises(ParseError) as failure:
        PdfParser().parse(path)
    assert (failure.value.code, failure.value.status) == (code, status)


# 验证 DOCX 段落与表格按正文出现顺序返回，空段落计入位置但不生成正文块。
def test_docx_preserves_paragraph_and_table_order_without_fake_pages(tmp_path):
    path = tmp_path / 'manual.docx'
    document = Document()
    document.add_paragraph('第一段')
    document.add_paragraph('')
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = '表格左格'
    table.cell(0, 1).text = '表格右格'
    document.add_paragraph('第三段')
    document.save(path)
    blocks = DocxParser().parse(path)
    assert [b.text for b in blocks] == ['第一段', '表格左格', '表格右格', '第三段']
    assert [b.seq for b in blocks] == [0, 1, 2, 3]
    assert blocks[0].locator == {'kind': 'docx_paragraph', 'paragraph': 1}
    assert blocks[1].locator == {'kind': 'docx_table_cell', 'table': 1, 'row': 1, 'column': 1}
    assert blocks[3].locator == {'kind': 'docx_paragraph', 'paragraph': 3}
    assert all('page' not in b.locator for b in blocks)


# 验证合并单元格不重复提取，嵌套表格的文本和父单元格位置不丢失。
def test_docx_merged_and_nested_cells_have_unambiguous_locations(tmp_path):
    path = tmp_path / 'tables.docx'
    document = Document()
    table = document.add_table(rows=1, cols=2)
    cell = table.cell(0, 0).merge(table.cell(0, 1))
    cell.text = '合并单元格'
    nested = cell.add_table(rows=1, cols=1)
    nested.cell(0, 0).text = '内层正文'
    document.save(path)
    blocks = DocxParser().parse(path)
    assert [b.text for b in blocks] == ['合并单元格', '内层正文']
    assert blocks[1].locator['parents'] == [{'table': 1, 'row': 1, 'column': 1}]


# 验证文本字符、PDF 页数、源字节和 DOCX 解压规模均有明确上限，不返回截断成功。
@pytest.mark.parametrize('kind,code', [('text', 'text_too_large'), ('pdf', 'pdf_too_many_pages'),
                                     ('bytes', 'file_too_large'), ('docx', 'docx_expanded_too_large')])
def test_parser_limits_reject_whole_document(tmp_path, kind, code):
    limits = ParseLimits()
    if kind in ('text', 'bytes'):
        path = tmp_path / 'notes.txt'
        path.write_text('abcdef', encoding='utf-8')
        parser = TextParser(replace(limits, max_text_chars=3) if kind == 'text'
                            else replace(limits, max_file_bytes=3))
    elif kind == 'pdf':
        path = tmp_path / 'pages.pdf'
        _write_pdf(path, ['one', 'two'])
        parser = PdfParser(replace(limits, max_pdf_pages=1))
    else:
        path = tmp_path / 'large.docx'
        document = Document()
        document.add_paragraph('text')
        document.save(path)
        parser = DocxParser(replace(limits, max_docx_uncompressed_bytes=1))
    with pytest.raises(ParseError) as failure:
        parser.parse(path)
    assert failure.value.code == code and failure.value.status == 'unsupported'


# 验证损坏 DOCX 不被当成空正文或静默成功。
def test_corrupt_docx_has_explicit_failure(tmp_path):
    path = tmp_path / 'bad.docx'
    path.write_bytes(b'not an office archive')
    with pytest.raises(ParseError) as failure:
        DocxParser().parse(path)
    assert failure.value.code == 'corrupt_docx' and failure.value.status == 'failed'


# 模拟 Office 加密包的容器头与流标记，验证加密 DOCX 与普通损坏 DOCX 分开报告。
def test_office_encrypted_docx_container_is_not_reported_as_plain_corruption(tmp_path):
    path = tmp_path / 'encrypted.docx'
    path.write_bytes(bytes.fromhex('d0cf11e0a1b11ae1')
                     + 'EncryptionInfo\x00EncryptedPackage'.encode('utf-16-le'))
    with pytest.raises(ParseError) as failure:
        DocxParser().parse(path)
    assert failure.value.code == 'encrypted_docx' and failure.value.status == 'unsupported'
