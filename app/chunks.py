"""A2 原文切块与检索文本规范化；偏移始终使用原文的 Python 字符下标。"""

from dataclasses import dataclass
import re
import unicodedata
from uuid import NAMESPACE_URL, uuid5
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.parse import Block


@dataclass(frozen=True, slots=True)
class Chunk:
    id: str
    file_id: str
    content_rev: int
    seq: int
    block_seq: int
    text: str
    normalized_text: str
    locator: dict
    start_char: int
    end_char: int


# 为检索统一换行和 Unicode NFC；不去空格、不改写原文，也不提供原文偏移。
def normalize_text(text: str) -> str:
    return unicodedata.normalize('NFC', text.replace('\r\n', '\n').replace('\r', '\n'))


# 把每个来源块独立切成可引用的窗口；位置为原文左闭右开区间，绝不跨页或跨块拼接。
# 块编号绑定文件身份、内容版本和全文件块序号；超限抛错，不返回截断结果。
def chunk_blocks(file_id: str, content_rev: int, blocks: list['Block'], *,
                 target: int = 800, overlap: int = 120, max_chunks: int = 20_000) -> list[Chunk]:
    from app.parse import ParseError
    # 1. 先检查步长，防止重叠覆盖整个窗口而无法向前推进。
    if (type(target) is not int or type(overlap) is not int or not 0 <= overlap < target
            or type(max_chunks) is not int or max_chunks <= 0
            or type(content_rev) is not int or content_rev <= 0 or not file_id):
        raise ValueError('Invalid chunk configuration or file version')
    chunks = []
    # 2. 对每个原文块重新从零开始，不把不同页、段落或单元格拼成一段。
    for block in blocks:
        if not block.text.strip():
            continue
        start = 0
        while start < len(block.text):
            if len(chunks) >= max_chunks:
                raise ParseError('max_chunks_exceeded', 'unsupported')
            end = min(start + target, len(block.text))
            # 避免把 CRLF 的两半拆开，否则规范化后会凭空多出一个换行。
            if end < len(block.text) and block.text[end - 1:end + 1] == '\r\n':
                end += 1
            raw = block.text[start:end]
            locator = dict(block.locator)
            if locator['kind'] == 'text':
                locator['start_line'] = 1 + len(re.findall(r'\r\n|\r|\n', block.text[:start]))
                locator['end_line'] = locator['start_line'] + len(re.findall(r'\r\n|\r|\n', raw.rstrip('\r\n')))
            # 3. 使用原文切片作展示证据，另存规范化副本；两个坐标系不能混用。
            seq = len(chunks)
            chunk_id = str(uuid5(NAMESPACE_URL, f'filemind:{file_id}:{content_rev}:{seq}'))
            chunks.append(Chunk(chunk_id, file_id, content_rev, seq, block.seq, raw,
                                normalize_text(raw), locator, start, end))
            if end == len(block.text):
                break
            start = end - overlap
            if start > 0 and block.text[start - 1:start + 1] == '\r\n':
                start += 1
    # 4. 所有块成功后一次返回，调用者才能把整份结果提交数据库。
    return chunks
