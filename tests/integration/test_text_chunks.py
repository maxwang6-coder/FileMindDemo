from app.chunks import chunk_blocks, normalize_text
from app.parse import Block, ParseError
import pytest


# 验证块以 800 字符切分、重叠 120，偏移严格指向原文，短尾块仍保留。
def test_chunks_preserve_original_offsets_overlap_and_tail():
    original = ''.join(chr(0x4e00 + i) for i in range(1500))
    blocks = [Block(0, original, {'kind': 'pdf_page', 'page': 1})]
    chunks = chunk_blocks('file-1', 2, blocks)
    assert [(c.start_char, c.end_char) for c in chunks] == [(0, 800), (680, 1480), (1360, 1500)]
    assert chunks[0].text[-120:] == chunks[1].text[:120]
    assert all(c.text == original[c.start_char:c.end_char] for c in chunks)
    assert all(c.normalized_text == normalize_text(c.text) for c in chunks)


# 验证不同页或段落的短块不被拼接，顺序和引用位置保持独立。
def test_chunks_do_not_join_pages_and_ids_bind_file_version_sequence():
    blocks = [Block(0, '短页一', {'kind': 'pdf_page', 'page': 1}),
              Block(1, '短页二', {'kind': 'pdf_page', 'page': 2})]
    chunks = chunk_blocks('file-1', 1, blocks)
    assert [c.text for c in chunks] == ['短页一', '短页二']
    assert [c.locator['page'] for c in chunks] == [1, 2]
    assert [c.block_seq for c in chunks] == [0, 1]
    assert chunks == chunk_blocks('file-1', 1, blocks)
    assert set(c.id for c in chunks).isdisjoint(c.id for c in chunk_blocks('file-1', 2, blocks))
    assert set(c.id for c in chunks).isdisjoint(c.id for c in chunk_blocks('copy', 1, blocks))


# 验证 NFC 与换行规范化不改变原文偏移，TXT 引用显示实际行号。
def test_normalization_and_line_numbers_use_original_text():
    original = 'cafe\u0301\r\n第二行\r第三行\n'
    chunks = chunk_blocks('file', 1, [Block(0, original, {'kind': 'text', 'start_line': 1})],
                          target=8, overlap=2)
    assert chunks[0].text == original[:8]
    assert chunks[0].normalized_text == normalize_text(original[:8])
    assert chunks[1].locator['start_line'] == 2
    assert all(c.text == original[c.start_char:c.end_char] for c in chunks)


# 验证总块数超限明确报错，不返回一份貌似完整的截断列表。
def test_chunk_limit_fails_without_partial_result():
    with pytest.raises(ParseError) as failure:
        chunk_blocks('file', 1, [Block(0, 'x' * 1600, {'kind': 'text', 'start_line': 1})], max_chunks=1)
    assert failure.value.code == 'max_chunks_exceeded'


# 验证不合法切块参数被拒绝，避免零步长死循环。
@pytest.mark.parametrize('target,overlap', [(0, 0), (3, 3), (3, -1)])
def test_invalid_chunk_configuration_is_rejected(target, overlap):
    with pytest.raises(ValueError):
        chunk_blocks('file', 1, [], target=target, overlap=overlap)
