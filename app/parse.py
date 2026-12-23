"""A2 三类正文解析器、受限子进程与稳定源快照；不调用模型、不修改资料。"""

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
import math
import multiprocessing
import os
from pathlib import Path
import stat
import tempfile
import time
from app.chunks import normalize_text
from app.paths import prepare_parse_temp_directory


PARSER_VERSION = 'a2-v1'


@dataclass(frozen=True, slots=True)
class ParseLimits:
    max_file_bytes: int = 20 * 1024 * 1024
    max_pdf_pages: int = 200
    max_text_chars: int = 200_000
    max_docx_uncompressed_bytes: int = 64 * 1024 * 1024

    # 校验本机资源限制，禁止负数、布尔值或无限制值绕过边界。
    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in asdict(self).values()):
            raise ValueError('Parse limits must be positive integers')


@dataclass(frozen=True, slots=True)
class Block:
    seq: int
    text: str
    locator: dict

    # 原文不变，规范化副本仅用于检索；NFC 可能改变字符数量。
    @property
    def normalized_text(self) -> str:
        return normalize_text(self.text)


class ParseError(Exception):
    # 用稳定错误码、文件状态和异常链描述失败，不把私人正文或磁盘路径放入报告。
    def __init__(self, code: str, status: str = 'failed'):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class ParseResult:
    status: str
    blocks: list[Block] = field(default_factory=list)
    error_code: str | None = None
    exception_type: str | None = None
    worker_pid: int | None = None


class Parser(ABC):
    # 准备解析限制；生产入口只传入安全读取并核对后的应用临时快照。
    def __init__(self, limits: ParseLimits | None = None):
        self.limits = limits or ParseLimits()

    # 统一解析契约：返回带原文、位置和顺序的来源块；具体格式由子类实现。
    @abstractmethod
    def parse(self, path: Path) -> list[Block]:
        raise NotImplementedError

    # 在第三方解析库读取前拒绝链接、非普通文件和已知过大的快照。
    def _check_source(self, path: Path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ParseError('unsafe_source_path')
        if info.st_size > self.limits.max_file_bytes:
            raise ParseError('file_too_large', 'unsupported')

    # 添加非空来源块并累计整份文档的原文字符数；不默默截断全文。
    def _append(self, blocks: list[Block], text: str, locator: dict, total: int) -> int:
        total += len(text)
        if total > self.limits.max_text_chars:
            raise ParseError('text_too_large', 'unsupported')
        if text.strip():
            blocks.append(Block(len(blocks), text, locator))
        return total


class TextParser(Parser):
    # 严格支持 UTF-8/UTF-8 BOM；保留换行原貌，不用替换字符掩盖编码错误。
    def parse(self, path: Path) -> list[Block]:
        self._check_source(path)
        raw = path.read_bytes()
        if len(raw) > self.limits.max_file_bytes:
            raise ParseError('file_too_large', 'unsupported')
        try:
            text = raw.decode('utf-8-sig', errors='strict')
        except UnicodeDecodeError as error:
            raise ParseError('unsupported_encoding', 'unsupported') from error
        blocks = []
        self._append(blocks, text, {'kind': 'text', 'start_line': 1}, 0)
        if not blocks:
            raise ParseError('empty_text', 'unsupported')
        return blocks


class PdfParser(Parser):
    # 逐页读取 PDF 文本层，记录真实页序；拒绝加密、空文本和超限，不做 OCR。
    def parse(self, path: Path) -> list[Block]:
        # 子进程只加载当前格式需要的库，TXT/MD 不承担 PDF 或 Office 库的启动成本。
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        self._check_source(path)
        try:
            with path.open('rb') as source:
                reader = PdfReader(source)
                if reader.is_encrypted:
                    raise ParseError('encrypted_pdf', 'unsupported')
                if len(reader.pages) > self.limits.max_pdf_pages:
                    raise ParseError('pdf_too_many_pages', 'unsupported')
                blocks, total = [], 0
                for page_number, page in enumerate(reader.pages, start=1):
                    total = self._append(blocks, page.extract_text() or '',
                                         {'kind': 'pdf_page', 'page': page_number}, total)
                if not blocks:
                    raise ParseError('pdf_no_text', 'unsupported')
                return blocks
        except (PdfReadError, ValueError, KeyError, TypeError, IndexError) as error:
            raise ParseError('corrupt_pdf') from error


class DocxParser(Parser):
    # 按正文顺序提取段落和单元格；位置为段落号或表格行列，绝不伪造 DOCX 页码。
    def parse(self, path: Path) -> list[Block]:
        # Office 及 ZIP 依赖仅在实际处理 DOCX 时加载，PDF 子进程无需加载这些库。
        from zipfile import BadZipFile, ZipFile
        from docx import Document
        from docx.oxml.exceptions import InvalidXmlError
        from docx.opc.exceptions import PackageNotFoundError
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        from lxml.etree import XMLSyntaxError

        self._check_source(path)
        try:
            # Office 加密 DOCX 通常是 OLE 容器而非普通 ZIP；只识别加密包标记并拒绝解密。
            with path.open('rb') as source:
                if source.read(8) == bytes.fromhex('d0cf11e0a1b11ae1'):
                    container = source.read(self.limits.max_file_bytes + 1)
                    if len(container) + 8 > self.limits.max_file_bytes:
                        raise ParseError('file_too_large', 'unsupported')
                    if all(name.encode('utf-16-le') in container for name in ('EncryptedPackage', 'EncryptionInfo')):
                        raise ParseError('encrypted_docx', 'unsupported')
            # 1. DOCX 是 ZIP 容器，先核对声明的解压总量，再交给 Office XML 解析器。
            with ZipFile(path) as archive:
                entries = archive.infolist()
                if any(entry.flag_bits & 1 for entry in entries):
                    raise ParseError('encrypted_docx', 'unsupported')
                if sum(entry.file_size for entry in entries) > self.limits.max_docx_uncompressed_bytes:
                    raise ParseError('docx_expanded_too_large', 'unsupported')
            document = Document(str(path))
            blocks, total = [], 0

            # 2. 递归访问表格；合并单元格只访问一次，嵌套表格记录父单元格坐标。
            def walk_table(table, table_number, parents):
                nonlocal total
                seen = set()
                for row_number, row in enumerate(table.rows, start=1):
                    for column_number, cell in enumerate(row.cells, start=1):
                        if cell._tc in seen:
                            continue
                        seen.add(cell._tc)
                        position = {'table': table_number, 'row': row_number, 'column': column_number}
                        locator = {'kind': 'docx_table_cell', **position}
                        if parents:
                            locator['parents'] = parents
                        paragraphs, nested_number, segment = [], 0, 0
                        for item in cell.iter_inner_content():
                            if isinstance(item, Paragraph):
                                paragraphs.append(item.text)
                            elif isinstance(item, Table):
                                # 单元格中表格前后的段落分别定位，保持它们与内表的出现顺序。
                                text = '\n'.join(paragraphs)
                                if text.strip():
                                    total = self._append(blocks, text, {**locator, 'segment': segment}, total)
                                    segment += 1
                                paragraphs = []
                                nested_number += 1
                                walk_table(item, nested_number, [*parents, position])
                        text = '\n'.join(paragraphs)
                        final_locator = {**locator, 'segment': segment} if nested_number else locator
                        total = self._append(blocks, text, final_locator, total)

            # 3. 正文空段落保留其编号，但不制造空白块；表格不占正文段落编号。
            paragraph_number = table_number = 0
            for item in document.iter_inner_content():
                if isinstance(item, Paragraph):
                    paragraph_number += 1
                    total = self._append(blocks, item.text,
                                         {'kind': 'docx_paragraph', 'paragraph': paragraph_number}, total)
                elif isinstance(item, Table):
                    table_number += 1
                    walk_table(item, table_number, [])
            if not blocks:
                raise ParseError('empty_text', 'unsupported')
            return blocks
        except (BadZipFile, PackageNotFoundError, InvalidXmlError, XMLSyntaxError,
                KeyError, ValueError) as error:
            raise ParseError('corrupt_docx') from error


# 在独立进程内选择解析器并保存结构化结果；异常类型可诊断，异常原文不写日志。
def _parse_worker(source: Path, result_path: Path, limits: ParseLimits):
    logging.disable(logging.CRITICAL)
    try:
        parser_types: dict[str, type[Parser]] = {
            '.txt': TextParser, '.md': TextParser, '.pdf': PdfParser, '.docx': DocxParser}
        parser_class = parser_types.get(source.suffix.lower())
        if parser_class is None:
            raise ParseError('unsupported_extension', 'unsupported')
        # 把“解析器类”与“解析器实例”分开，便于沿 parse 契约追踪各格式实现。
        parser = parser_class(limits)
        blocks = parser.parse(source)
        payload = {'status': 'ready', 'blocks': [asdict(block) for block in blocks]}
    except ParseError as error:
        cause = error.__cause__ or error
        payload = {'status': error.status, 'error_code': error.code,
                   'exception_type': type(cause).__name__}
    except Exception as error:
        payload = {'status': 'failed', 'error_code': 'parse_failed',
                   'exception_type': type(error).__name__}
    result_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


# 使用 spawn 启动一个解析进程；超过整项期限后终止、必要时强杀，并 join 回收。
# 结果写入当前临时目录，避免大正文塞满进程管道导致父子互相等待。
def parse_snapshot(source: Path, limits: ParseLimits, *, timeout: float = 30) -> ParseResult:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('Parse timeout must be a finite positive number')
    descriptor, result_name = tempfile.mkstemp(prefix='parse-result-', suffix='.json', dir=source.parent)
    os.close(descriptor)
    result_path = Path(result_name)
    process = multiprocessing.get_context('spawn').Process(
        target=_parse_worker, args=(source, result_path, limits), daemon=True)
    deadline = time.monotonic() + timeout
    # 1. 每次仅启动并等待一个子进程，生产调用者在单工作线程内串行执行。
    try:
        process.start()
        process.join(max(0, deadline - time.monotonic()))
        pid = process.pid
        if process.is_alive():
            return ParseResult('failed', error_code='parse_timeout', worker_pid=pid)
        if process.exitcode != 0 or not result_path.is_file():
            return ParseResult('failed', error_code='parse_worker_crashed', worker_pid=pid)
        # 2. 子进程退出后才读完整结果，不接收半份正文；只构造本项目定义的数据结构。
        try:
            payload = json.loads(result_path.read_text(encoding='utf-8'))
            blocks = [Block(**item) for item in payload.get('blocks', [])]
            if payload['status'] not in ('ready', 'failed', 'unsupported'):
                raise ValueError('Invalid parser status')
            if payload['status'] == 'ready':
                if (not blocks or any(type(block.seq) is not int or block.seq != index
                                      or not isinstance(block.text, str) or not block.text.strip()
                                      or not isinstance(block.locator, dict)
                                      for index, block in enumerate(blocks))
                        or sum(len(block.text) for block in blocks) > limits.max_text_chars):
                    raise ValueError('Invalid parser blocks')
            elif blocks or not isinstance(payload.get('error_code'), str):
                raise ValueError('Invalid parser failure')
            return ParseResult(payload['status'], blocks, payload.get('error_code'),
                               payload.get('exception_type'), pid)
        except (OSError, ValueError, KeyError, TypeError):
            return ParseResult('failed', error_code='parse_worker_invalid_result', worker_pid=pid)
    except OSError as error:
        return ParseResult('failed', error_code='parse_worker_start_failed', exception_type=type(error).__name__)
    finally:
        # 3. 无论正常返回、异常还是超时，都在临时目录被删除前确保子进程已退出。
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
                process.join(1)
                if process.is_alive():
                    process.kill()
                    process.join()
            else:
                process.join()
        process.close()
        result_path.unlink(missing_ok=True)


# 从当前授权根安全读取稳定文件，制作有界快照并核对哈希，再交给解析子进程。
# 根授权、逐层不跟随链接、设备号和内容版本均须与本次扫描一致；快照仅在项目根 temp 暂存。
def parse_file(configuration, root_id: str, observation, *, limits: ParseLimits,
               timeout: float = 30) -> ParseResult:
    from app.db import get_registered_root
    from app.scan import HASH_CHUNK_BYTES, _metadata, _open_hash_source, _signature
    root = get_registered_root(configuration, root_id)
    temporary = prepare_parse_temp_directory(root)
    # 1. 隔离临时文件生命周期；解析结束或失败后清理应用副本，绝不删除源资料。
    with tempfile.TemporaryDirectory(prefix='parse-', dir=temporary) as directory:
        snapshot = Path(directory) / ('source' + Path(observation.relpath).suffix.lower())
        try:
            with _open_hash_source(root, observation.relpath) as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or _signature(_metadata(observation.relpath, info)) != _signature(observation):
                    raise ParseError('source_changed', 'unstable')
                digest, total = hashlib.sha256(), 0
                # 2. 逐块复制同时重算摘要；源内容变化或增长超限时不解析半份快照。
                with snapshot.open('xb') as output:
                    while piece := source.read(HASH_CHUNK_BYTES):
                        total += len(piece)
                        if total > limits.max_file_bytes:
                            raise ParseError('file_too_large', 'unsupported')
                        digest.update(piece)
                        output.write(piece)
                if (_signature(_metadata(observation.relpath, os.fstat(source.fileno()))) != _signature(observation)
                        or total != observation.size or digest.hexdigest() != observation.sha256):
                    raise ParseError('source_changed', 'unstable')
            # 3. 复核原路径没有被换名或替换，再启动只读取应用快照的解析器。
            with _open_hash_source(root, observation.relpath) as current:
                if _signature(_metadata(observation.relpath, os.fstat(current.fileno()))) != _signature(observation):
                    raise ParseError('source_changed', 'unstable')
        except ParseError as error:
            return ParseResult(error.status, error_code=error.code, exception_type=type(error).__name__)
        except (OSError, ValueError) as error:
            return ParseResult('failed', error_code='unsafe_or_unreadable_source', exception_type=type(error).__name__)
        return parse_snapshot(snapshot, limits, timeout=timeout)
