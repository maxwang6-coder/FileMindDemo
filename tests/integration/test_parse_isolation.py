import json
import multiprocessing
import os
from pathlib import Path
import time

import pytest

from app import parse, scan
from app.config import Settings
from app.db import initialize_database
from app.parse import ParseLimits, parse_file, parse_snapshot


pytestmark = pytest.mark.usefixtures('parse_temp_dir')


# 模拟真正卡住的解析子进程；记录已启动证据后保持运行，等待父进程终止。
def stalled_worker(source, result_path, limits):
    (source.parent / 'worker-started').write_text(str(os.getpid()))
    time.sleep(60)


# 模拟子进程在来得及保存结果之前异常退出，检验服务能识别崩溃。
def crashed_worker(source, result_path, limits):
    os._exit(7)


# 模拟子进程产生不完整 JSON，不能把它当成成功正文。
def malformed_worker(source, result_path, limits):
    result_path.write_text('{incomplete')


# 模拟声称成功却没有正文的结果；不允许把它写成 ready。
def empty_success_worker(source, result_path, limits):
    result_path.write_text(json.dumps({'status': 'ready', 'blocks': []}))


# 创建测试授权根和一次稳定哈希观察，不碰项目自用数据库或真实资料。
@pytest.fixture
def source(tmp_path):
    root = tmp_path / 'documents'
    root.mkdir()
    path = root / 'notes.txt'
    path.write_bytes(b'snapshot text')
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root)
    initialize_database(settings, root_id='demo')
    observation = scan.collect_file_hashes(settings, 'demo').files[0]
    return settings, path, observation


# 验证使用真实 spawn 解析，子进程被回收且应用快照清理，源文件保持原字节。
def test_real_spawn_parses_snapshot_and_cleans_up(source, parse_temp_dir):
    settings, path, observation = source
    before = path.stat()
    result = parse_file(settings, 'demo', observation, limits=ParseLimits())
    assert result.status == 'ready' and result.blocks[0].text == 'snapshot text'
    assert result.worker_pid != os.getpid()
    assert result.worker_pid not in [p.pid for p in multiprocessing.active_children()]
    assert list(settings.DATA_DIR.glob('parse-*')) == []
    assert list(parse_temp_dir.iterdir()) == []
    after = path.stat()
    assert path.read_bytes() == b'snapshot text'
    assert (after.st_mtime_ns, after.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)


# 验证真正卡住的进程超过期限后被终止、join 回收，下一次真实解析仍可成功。
def test_timeout_terminates_and_reaps_process_then_allows_retry(tmp_path, monkeypatch):
    path = tmp_path / 'source.txt'
    path.write_bytes(b'healthy retry')
    original = parse._parse_worker
    monkeypatch.setattr(parse, '_parse_worker', stalled_worker)
    started = time.monotonic()
    result = parse_snapshot(path, ParseLimits(), timeout=1.5)
    assert (tmp_path / 'worker-started').is_file()
    assert result.error_code == 'parse_timeout' and result.blocks == []
    assert time.monotonic() - started < 5
    assert result.worker_pid not in [p.pid for p in multiprocessing.active_children()]
    monkeypatch.setattr(parse, '_parse_worker', original)
    retry = parse_snapshot(path, ParseLimits())
    assert retry.status == 'ready' and retry.blocks[0].text == 'healthy retry'
    assert list(tmp_path.glob('parse-result-*')) == []


# 验证进程崩溃与协议损坏有不同错误，不混入任何可用文本。
@pytest.mark.parametrize('worker,code', [(crashed_worker, 'parse_worker_crashed'),
                                       (malformed_worker, 'parse_worker_invalid_result'),
                                       (empty_success_worker, 'parse_worker_invalid_result')])
def test_worker_crash_or_invalid_output_is_explicit(tmp_path, monkeypatch, worker, code):
    path = tmp_path / 'source.txt'
    path.write_bytes(b'text')
    monkeypatch.setattr(parse, '_parse_worker', worker)
    result = parse_snapshot(path, ParseLimits())
    assert result.status == 'failed' and result.error_code == code and result.blocks == []
    assert result.worker_pid not in [p.pid for p in multiprocessing.active_children()]


# 验证非预期异常保留类名用于诊断，但不把可能含私人内容的异常消息写入结果。
def test_unexpected_parser_exception_is_recorded_without_private_message(tmp_path, monkeypatch):
    path = tmp_path / 'source.txt'
    path.write_bytes(b'text')
    # 模拟库内部错误，其消息含不应进入诊断报告的私人内容。
    def broken_parser(self, source_path):
        raise RuntimeError('PRIVATE_DOCUMENT_CONTENT')
    monkeypatch.setattr(parse.TextParser, 'parse', broken_parser)
    result_path = tmp_path / 'output.json'
    parse._parse_worker(path, result_path, ParseLimits())
    result = json.loads(result_path.read_text())
    assert result['error_code'] == 'parse_failed' and result['exception_type'] == 'RuntimeError'
    assert 'PRIVATE_DOCUMENT_CONTENT' not in result_path.read_text()


# 验证观察后替换为根外链接时不启动解析器，也不读取根外目标。
def test_snapshot_rejects_symlink_replacement_without_parsing(source, tmp_path, monkeypatch, parse_temp_dir):
    settings, path, observation = source
    outside = tmp_path / 'sentinel.txt'
    outside.write_bytes(b'outside secret')
    path.unlink()
    path.symlink_to(outside)
    # 任何进入解析器的调用都说明安全快照边界失效。
    def must_not_parse(*args, **kwargs):
        pytest.fail('Unsafe source reached parser')
    monkeypatch.setattr(parse, 'parse_snapshot', must_not_parse)
    result = parse_file(settings, 'demo', observation, limits=ParseLimits())
    assert result.status == 'failed' and result.error_code == 'unsafe_or_unreadable_source'
    assert list(settings.DATA_DIR.glob('parse-*')) == []
    assert list(parse_temp_dir.iterdir()) == []


# 验证内容变化仍被拒绝；即使等长改写并恢复 mtime，也由副本哈希核对发现。
@pytest.mark.parametrize('preserve_mtime', [False, True])
def test_snapshot_detects_content_change_and_rejects_old_hash(source, monkeypatch, parse_temp_dir,
                                                           preserve_mtime):
    settings, path, observation = source
    before = path.stat()
    path.write_bytes(b'x' * before.st_size if preserve_mtime else b'changed after hashing')
    if preserve_mtime:
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    result = parse_file(settings, 'demo', observation, limits=ParseLimits())
    assert result.status == 'unstable' and result.error_code == 'source_changed'
    assert result.blocks == [] and list(settings.DATA_DIR.glob('parse-*')) == []
    assert list(parse_temp_dir.iterdir()) == []


# 验证操作系统无法启动子进程时有结构化单文件错误，临时结果文件仍清理。
def test_process_start_failure_has_structured_error(tmp_path, monkeypatch):
    from multiprocessing.context import SpawnProcess
    path = tmp_path / 'source.txt'
    path.write_bytes(b'text')
    # 模拟进程启动阶段的操作系统资源错误，不实际创建子进程。
    def cannot_start(self):
        raise OSError('simulated process resource exhaustion')
    monkeypatch.setattr(SpawnProcess, 'start', cannot_start)
    result = parse_snapshot(path, ParseLimits())
    assert result.status == 'failed' and result.error_code == 'parse_worker_start_failed'
    assert result.exception_type == 'OSError'
    assert list(tmp_path.glob('parse-result-*')) == []
