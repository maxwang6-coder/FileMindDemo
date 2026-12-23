import os
import threading
import time
from dataclasses import replace

import pytest

from app import parse, scan
from app.config import Settings, load_settings
from app.db import (database_session, initialize_database, read_database,
                    read_file_records, read_current_chunks, check_existing_database)
from app.freshness import FreshnessCoordinator, clear_index, read_freshness
from app.jobs import ScanManager
from app.schemas import SearchRequest

pytestmark = pytest.mark.usefixtures('parse_temp_dir')


# 使用自写 TXT、独立数据目录及可手动前进的时钟；真实处理仍在唯一 worker 内运行。
@pytest.fixture
def world(tmp_path):
    root = tmp_path / 'documents'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    configuration = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root, AUTO_UPDATE_ENABLED=False)
    initialize_database(configuration)
    scan.scan_root(configuration, 'demo', verify_content=True)
    manager = ScanManager(configuration)
    now = [time.time()]
    manager.freshness = FreshnessCoordinator(manager, clock=lambda: now[0])
    manager._worker.submit(lambda: None).result(timeout=5)
    yield configuration, root, manager, now
    manager.close()


# 所有协调写入经同一个 worker 和 change_lock 执行，测试不会引入第二个扫描线程。
def execute(manager, operation):
    def locked():
        with manager.change_lock:
            return operation()
    return manager._worker.submit(locked).result(timeout=10)


# 读取最新文件任务，用于断言状态、指纹、次数和到期时间。
def file_jobs(configuration):
    with read_database(configuration.DATA_DIR) as db:
        return [dict(row) for row in db.execute("SELECT * FROM jobs WHERE kind='file' ORDER BY rowid")]


# 将虚拟时钟推到下一任务的到期时间，并让生产协调器执行一个 tick。
def advance(manager, now, seconds=2.1):
    now[0] += seconds
    execute(manager, manager.freshness.cycle)


# 证明未变化轻扫不读正文、调用解析或重建索引；ctime-only 也不会触发工作。
def test_unchanged_and_ctime_only_are_metadata_only(world, monkeypatch):
    settings, root, manager, _ = world
    before = read_file_records(settings.DATA_DIR, 'demo')
    original = scan._metadata
    def ctime_only(path, info):
        return replace(original(path, info), ctime_ns=info.st_ctime_ns + 1)
    def unexpected(*args, **kwargs):
        pytest.fail('unchanged light scan attempted content work')
    monkeypatch.setattr(scan, '_metadata', ctime_only)
    monkeypatch.setattr(scan, '_read_sha256', unexpected)
    monkeypatch.setattr(parse, 'parse_file', unexpected)
    monkeypatch.setattr(manager, '_rebuild_search', unexpected)
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert read_file_records(settings.DATA_DIR, 'demo') == before
    assert file_jobs(settings) == []


# 修改后先提交 stale，采样前不读字节；两秒后版本和正文一起更新，旧全文不保留。
def test_changed_file_invalidates_before_sampling_then_switches_version(world):
    settings, root, manager, now = world
    old = read_file_records(settings.DATA_DIR, 'demo')[0]
    (root / 'receipt.txt').write_text('退货期限 14 天', encoding='utf-8')
    execute(manager, lambda: manager.freshness.discover('demo'))
    stale = read_file_records(settings.DATA_DIR, 'demo')[0]
    assert stale['status'] == 'stale' and stale['content_rev'] == old['content_rev']
    assert read_current_chunks(settings, old['id']) == []
    assert file_jobs(settings)[0]['attempts'] == 0
    advance(manager, now, 1)
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['status'] == 'stale'
    advance(manager, now, 1.1)
    new = read_file_records(settings.DATA_DIR, 'demo')[0]
    assert new['status'] == 'ready' and new['content_rev'] == old['content_rev'] + 1
    assert read_current_chunks(settings, old['id'])[0]['text'] == '退货期限 14 天'
    with read_database(settings.DATA_DIR) as db:
        assert db.execute("SELECT count(*) FROM chunks WHERE text LIKE '%30%'").fetchone()[0] == 0
    assert file_jobs(settings)[0]['state'] == 'succeeded'


# 元数据变化但字节相同可恢复现有块，不重解析、不增加正文版本。
def test_same_hash_restores_complete_current_chunks(world, monkeypatch):
    settings, root, manager, now = world
    old = read_file_records(settings.DATA_DIR, 'demo')[0]
    before = read_current_chunks(settings, old['id'])
    info = (root / 'receipt.txt').stat()
    os.utime(root / 'receipt.txt', ns=(info.st_atime_ns, info.st_mtime_ns + 10000000))
    execute(manager, lambda: manager.freshness.discover('demo'))
    def unexpected(*args, **kwargs):
        pytest.fail('same hash unnecessarily reparsed')
    monkeypatch.setattr(parse, 'parse_file', unexpected)
    advance(manager, now)
    row = read_file_records(settings.DATA_DIR, 'demo')[0]
    assert row['status'] == 'ready' and row['content_rev'] == old['content_rev']
    assert read_current_chunks(settings, row['id']) == before


# 轻扫无法识别等长且恢复 mtime 的改写，每日完整校验仍读字节并发现新版本。
def test_full_verification_detects_preserved_metadata(world):
    settings, root, manager, now = world
    path = root / 'receipt.txt'
    info = path.stat()
    path.write_text('退货期限 14 天', encoding='utf-8')
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert file_jobs(settings) == []
    execute(manager, lambda: manager.freshness.discover('demo', full=True))
    advance(manager, now)
    row = read_file_records(settings.DATA_DIR, 'demo')[0]
    assert row['content_rev'] == 2 and read_freshness(settings, 'demo')['last_full']


# 持续变化最多重新采样三轮后结束；普通周期不能重置预算，手动刷新可重开。
def test_unstable_sampling_is_bounded_and_deduplicated(world):
    settings, root, manager, now = world
    path = root / 'receipt.txt'
    path.write_text('first', encoding='utf-8')
    execute(manager, lambda: manager.freshness.discover('demo'))
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert len(file_jobs(settings)) == 1
    for value in ('second', 'third', 'fourth'):
        path.write_text(value, encoding='utf-8')
        advance(manager, now)
    assert file_jobs(settings)[0]['state'] == 'failed'
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['status'] == 'unstable'
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert len(file_jobs(settings)) == 1
    execute(manager, lambda: manager.freshness.discover('demo', manual=True, full=True))
    assert len(file_jobs(settings)) == 2


# 暂时解析超时最多总共三次，退避按 2、4 秒；另一健康文件不等它重试。
def test_retry_budget_and_healthy_file_progress(world, monkeypatch):
    settings, root, manager, now = world
    (root / 'receipt.txt').write_text('changed', encoding='utf-8')
    (root / 'healthy.txt').write_text('健康文件正文', encoding='utf-8')
    original = parse.parse_file
    calls = []
    def timeout_one(configuration, root_id, observation, **kwargs):
        if observation.relpath == 'receipt.txt':
            calls.append(observation.relpath)
            return parse.ParseResult(status='failed', blocks=[], error_code='parse_timeout', exception_type='TimeoutError')
        return original(configuration, root_id, observation, **kwargs)
    monkeypatch.setattr(parse, 'parse_file', timeout_one)
    execute(manager, lambda: manager.freshness.discover('demo'))
    advance(manager, now)
    advance(manager, now, 0)
    rows = {row['relpath']: row for row in read_file_records(settings.DATA_DIR, 'demo')}
    assert rows['healthy.txt']['status'] == 'ready'
    advance(manager, now, 2)
    advance(manager, now, 4)
    failed = [row for row in file_jobs(settings) if row['relpath'] == 'receipt.txt'][0]
    assert failed['attempts'] == 3 and failed['state'] == 'failed' and len(calls) == 3
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert len([row for row in file_jobs(settings) if row['relpath'] == 'receipt.txt']) == 1


# 改名先等待稳定哈希，随后只变路径版本；真正删除才 missing。
def test_rename_and_delete_preserve_identity_rules(world):
    settings, root, manager, now = world
    old = read_file_records(settings.DATA_DIR, 'demo')[0]
    (root / 'receipt.txt').rename(root / 'renamed.txt')
    execute(manager, lambda: manager.freshness.discover('demo'))
    advance(manager, now)
    new = read_file_records(settings.DATA_DIR, 'demo')[0]
    assert (new['id'], new['content_rev'], new['path_rev']) == (old['id'], old['content_rev'], 2)
    assert new['relpath'] == 'renamed.txt' and new['status'] == 'ready'
    (root / 'renamed.txt').unlink()
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['status'] == 'missing'


# 查询先取得 S1 并停在打分阶段，后台置 stale 后才放行，旧片段不能返回。
def test_old_query_cannot_return_invalidated_body(world, monkeypatch):
    settings, root, manager, _ = world
    entered, release = threading.Event(), threading.Event()
    original = manager.search_index._rank
    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    monkeypatch.setattr(manager.search_index, '_rank', blocked)
    result = []
    thread = threading.Thread(target=lambda: result.append(manager.search_index.search(
        SearchRequest(root_id='demo', query='30'))))
    thread.start()
    try:
        assert entered.wait(2)
        (root / 'receipt.txt').write_text('退货期限 14 天', encoding='utf-8')
        execute(manager, lambda: manager.freshness.discover('demo'))
    finally:
        release.set()
        thread.join(5)
    assert result[0]['hits'] == []
    named = manager.search_index.search(SearchRequest(root_id='demo', query='receipt.txt'))
    assert named['hits'][0]['chunks'] == []


# 清除只删派生数据、保留身份并暂停；重启不会回放旧任务，手动可恢复。
def test_clear_pauses_without_touching_sources_and_restart_interrupts(world):
    settings, root, manager, now = world
    content = (root / 'receipt.txt').read_bytes()
    old_id = read_file_records(settings.DATA_DIR, 'demo')[0]['id']
    execute(manager, lambda: manager.freshness.discover('demo', full=True))
    execute(manager, lambda: clear_index(settings, 'demo'))
    advance(manager, now, 31)
    assert read_freshness(settings, 'demo')['paused']
    assert read_current_chunks(settings, old_id) == []
    assert (root / 'receipt.txt').read_bytes() == content
    assert all(row['state'] == 'interrupted' for row in file_jobs(settings))
    execute(manager, lambda: manager.freshness.discover('demo', manual=True, full=True))
    advance(manager, now)
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['id'] == old_id
    assert read_current_chunks(settings, old_id)


# 配置只接受有限正数，布尔值不能冒充秒数；生产默认值保持手册要求。
@pytest.mark.parametrize('assignment', ['LIGHT_SCAN_SECONDS=0', 'FULL_VERIFY_SECONDS=-1',
                                     'STABLE_SAMPLE_SECONDS=true', 'AUTO_UPDATE_ENABLED=1'])
def test_invalid_schedule_configuration(tmp_path, assignment):
    path = tmp_path / 'config.toml'
    path.write_text(assignment, encoding='utf-8')
    with pytest.raises(ValueError):
        load_settings(['--config', str(path)])
    defaults = Settings()
    assert (defaults.LIGHT_SCAN_SECONDS, defaults.FULL_VERIFY_SECONDS, defaults.STABLE_SAMPLE_SECONDS) == (30, 86400, 2)


# 从真实 schema 3 升到 4，保留原内容和历史任务；重复核验不改变结果。
def test_v3_migration_preserves_current_evidence(world, strip_root_schema):
    settings, _, _, _ = world
    before = read_file_records(settings.DATA_DIR, 'demo')
    with database_session(settings.DATA_DIR) as db:
        strip_root_schema(db)
        db.execute('DROP INDEX active_file_job')
        for column in ('relpath', 'payload_json', 'due_at'):
            db.execute(f'ALTER TABLE jobs DROP COLUMN {column}')
        db.execute('DROP TABLE freshness')
        db.execute('PRAGMA user_version=3')
    check_existing_database(settings.DATA_DIR)
    check_existing_database(settings.DATA_DIR)
    assert read_file_records(settings.DATA_DIR, 'demo') == before
    assert read_current_chunks(settings, before[0]['id'])


# 每日成功时间和尝试时间持久保留；新协调器不把每日期限重新计时，长空档只协调一次。
def test_daily_deadline_survives_recreation_and_long_gap(world, monkeypatch):
    settings, _, manager, now = world
    state = read_freshness(settings, 'demo')
    before = state['last_full_attempt']
    manager.freshness = FreshnessCoordinator(manager, clock=lambda: now[0])
    calls = []
    original = manager.freshness.discover
    def tracked(root_id, **kwargs):
        calls.append(kwargs.get('full', False))
        return original(root_id, **kwargs)
    monkeypatch.setattr(manager.freshness, 'discover', tracked)
    advance(manager, now, 31)
    assert calls == [False]
    advance(manager, now, 86400)
    assert calls == [False, True]
    assert read_freshness(settings, 'demo')['last_full_attempt'] > before
    advance(manager, now, 0)
    assert calls == [False, True]


# 部分范围失败只能记 unavailable，且不能把每日校验报告成整根成功。
def test_partial_scope_never_becomes_mass_missing_or_full_success(world, monkeypatch):
    settings, _, manager, now = world
    original = scan._enumerate_scan_scope
    def inaccessible(*args):
        return [], {}, {'unavailable_directory': 1}, [{'relpath': '', 'error_code': 'directory_unavailable'}]
    monkeypatch.setattr(scan, '_enumerate_scan_scope', inaccessible)
    old_full = read_freshness(settings, 'demo')['last_full']
    execute(manager, lambda: manager.freshness.discover('demo', full=True))
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['status'] == 'unavailable'
    state = read_freshness(settings, 'demo')
    assert state['last_full'] == old_full and state['error_code'] == 'partial_verification'
    monkeypatch.setattr(scan, '_enumerate_scan_scope', original)
    execute(manager, lambda: manager.freshness.discover('demo'))
    advance(manager, now)
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['status'] == 'ready'


# 真实计时线程提交到唯一 worker，缩短测试间隔不影响生产默认；关闭后线程已回收。
def test_real_scheduler_runs_and_stops(tmp_path, monkeypatch, parse_temp_dir):
    root = tmp_path / 'documents'
    root.mkdir()
    (root / 'new.txt').write_text('真实调度链', encoding='utf-8')
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root,
                        LIGHT_SCAN_SECONDS=0.05, STABLE_SAMPLE_SECONDS=0.01)
    initialize_database(settings)
    threads = []
    original = parse.parse_file
    def tracked(*args, **kwargs):
        threads.append(threading.current_thread().name)
        return original(*args, **kwargs)
    monkeypatch.setattr(parse, 'parse_file', tracked)
    manager = ScanManager(settings)
    try:
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            rows = read_file_records(settings.DATA_DIR, 'demo')
            if rows and rows[0]['status'] == 'ready' and read_freshness(settings, 'demo')['last_full']:
                break
            time.sleep(0.01)
        assert rows[0]['status'] == 'ready'
        assert threads and all(name.startswith('filemind-scan') for name in threads)
        assert read_freshness(settings, 'demo')['last_full']
    finally:
        manager.close()
    assert not manager._timer.is_alive()


# 读取前已无法访问的文件也消耗有限失败预算，不能在 attempts=0 无限重试。
def test_pre_hash_failures_also_exhaust_budget(world, monkeypatch):
    settings, root, manager, now = world
    (root / 'receipt.txt').write_text('changed', encoding='utf-8')
    execute(manager, lambda: manager.freshness.discover('demo'))
    def inaccessible(*args):
        raise FileNotFoundError('test source unavailable')
    monkeypatch.setattr(scan, '_open_hash_source', inaccessible)
    for delay in (2.1, 2, 4):
        advance(manager, now, delay)
    task = file_jobs(settings)[0]
    assert task['attempts'] == 3 and task['state'] == 'failed'


# 相同字节副本仍有独立 UUID，且缺块时即使哈希相同也必须重新解析。
def test_copies_and_damaged_blocks(world, monkeypatch):
    settings, root, manager, now = world
    original = read_file_records(settings.DATA_DIR, 'demo')[0]
    (root / 'copy.txt').write_bytes((root / 'receipt.txt').read_bytes())
    with database_session(settings.DATA_DIR) as db:
        db.execute('DELETE FROM chunks WHERE file_id=?', (original['id'],))
    calls = []
    parser = parse.parse_file
    def tracked(configuration, root_id, observation, **kwargs):
        calls.append(observation.relpath)
        return parser(configuration, root_id, observation, **kwargs)
    monkeypatch.setattr(parse, 'parse_file', tracked)
    execute(manager, lambda: manager.freshness.discover('demo', full=True))
    advance(manager, now)
    advance(manager, now, 0)
    rows = read_file_records(settings.DATA_DIR, 'demo')
    assert len({row['id'] for row in rows}) == 2
    assert len({row['sha256'] for row in rows}) == 1
    assert set(calls) == {'receipt.txt', 'copy.txt'}


# 手动首轮的永久解析错误直接终止；周期处理不能偷偷多解析一次。
def test_manual_permanent_failure_is_not_automatically_repeated(world):
    settings, root, manager, now = world
    manager.freshness.steady_clock = time.monotonic
    (root / 'bad.txt').write_bytes(b'\xff')
    response = manager.submit('demo', True, 'manual-permanent-failure')
    manager._worker.submit(lambda: None).result(timeout=10)
    tasks = [row for row in file_jobs(settings) if row['relpath'] == 'bad.txt']
    assert tasks[0]['state'] == 'failed' and tasks[0]['attempts'] == 1
    assert tasks[0]['error_code'] == 'unsupported_encoding'
    advance(manager, now, 31)
    assert [row for row in file_jobs(settings) if row['relpath'] == 'bad.txt'] == tasks
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT state FROM jobs WHERE id=?', (response['job_id'],)).fetchone()[0] == 'succeeded'


# 相同正文的重复完整校验不发布新数值快照；路径在查询时从数据库读取。
def test_unchanged_full_verification_preserves_snapshot(world):
    _, _, manager, now = world
    snapshot = manager.search_index._snapshot
    execute(manager, lambda: manager.freshness.discover('demo', full=True))
    advance(manager, now)
    assert manager.search_index._snapshot is snapshot


# 前一个候选已取到原文，处理后续候选时它才变 stale，最终批量复核仍必须剔除。
def test_earlier_candidate_invalidated_while_later_candidate_is_read(world, monkeypatch):
    from app import search as search_module
    settings, root, manager, _ = world
    (root / 'second.txt').write_text('退货期限其他资料', encoding='utf-8')
    execute(manager, lambda: scan.scan_root(settings, 'demo', verify_content=True, acquire_process_lock=False))
    execute(manager, manager._rebuild_search)
    original = search_module.read_file_evidence
    first = []
    def interleaved(*args, **kwargs):
        if first:
            (root / first[0]['relpath']).write_text('已经修改的新正文', encoding='utf-8')
            execute(manager, lambda: manager.freshness.discover('demo'))
        result = original(*args, **kwargs)
        if not first:
            first.append(result[0])
        return result
    monkeypatch.setattr(search_module, 'read_file_evidence', interleaved)
    result = manager.search_index.search(SearchRequest(root_id='demo', query='退货期限'))
    assert len(result['hits']) == 1
    assert result['hits'][0]['file_id'] != first[0]['id']


# 墙上时钟前跳不能绕过两秒稳定间隔；物理间隔由独立单调时钟守住。
def test_wall_clock_jump_does_not_bypass_stable_interval(world):
    settings, root, manager, now = world
    tick = [100.0]
    manager.freshness.steady_clock = lambda: tick[0]
    (root / 'receipt.txt').write_text('new body', encoding='utf-8')
    execute(manager, lambda: manager.freshness.discover('demo'))
    advance(manager, now, 10)
    assert file_jobs(settings)[0]['attempts'] == 0
    tick[0] += 2
    advance(manager, now)
    assert file_jobs(settings)[0]['state'] == 'succeeded'


# 文件已提交 ready 但快照未发布时不能宣告稳定；只返回版本摘要，不把正文放入轮询。
def test_freshness_waits_for_published_index_and_reports_file_versions(world, monkeypatch):
    settings, root, manager, now = world
    def status():
        return read_freshness(settings, 'demo', search_index=manager.search_index)
    assert status()['settled'] is True
    old = status()['files'][0]
    (root / 'receipt.txt').write_text('退货期限 14 天', encoding='utf-8')
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert status()['files'][0]['status'] == 'stale'
    assert status()['settled'] is False
    rebuild = manager._rebuild_search
    monkeypatch.setattr(manager, '_rebuild_search', lambda: None)
    advance(manager, now)
    committed = status()
    assert committed['files'][0]['status'] == 'ready'
    assert committed['files'][0]['content_rev'] == old['content_rev'] + 1
    assert committed['index_ready'] is False and committed['settled'] is False
    execute(manager, rebuild)
    assert status()['index_ready'] is True and status()['settled'] is True
    assert '14 天' not in str(status()) and str(root) not in str(status())
    with database_session(settings.DATA_DIR) as db:
        db.execute("UPDATE files SET status='failed' WHERE id=?", (old['file_id'],))
    assert status()['settled'] is False


# 无任务时，损坏/不支持文件不应被当成持续变化；健康正文快照仍可就绪。
def test_terminal_failures_do_not_keep_directory_updating(world):
    settings, _, manager, _ = world
    with database_session(settings.DATA_DIR) as db:
        db.execute("UPDATE files SET status='failed'")
    execute(manager, manager._rebuild_search)
    result = read_freshness(settings, 'demo', search_index=manager.search_index)
    assert result['updating'] is False
    assert result['has_issues'] is True
    assert result['index_ready'] is True
    assert result['settled'] is False


# 真实管理器启动时先轻扫后建索引；关闭自动更新/暂停根仍不扫描，不提前哈希解析。
@pytest.mark.parametrize('automatic,paused', [(True, False), (False, False), (True, True)])
def test_startup_light_scan_precedes_index_build(tmp_path, monkeypatch, automatic, paused):
    root = tmp_path / 'documents'
    root.mkdir()
    source = root / 'receipt.txt'
    source.write_text('退货期限 30 天', encoding='utf-8')
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root, AUTO_UPDATE_ENABLED=automatic)
    initialize_database(settings)
    scan.scan_root(settings, 'demo', verify_content=True)
    if paused:
        with database_session(settings.DATA_DIR) as db:
            db.execute('INSERT INTO freshness(root_id,paused) VALUES(?,1) ON CONFLICT(root_id) DO UPDATE SET paused=1', ('demo',))
    source.write_text('退货期限 14 天', encoding='utf-8')
    seen = []
    original = ScanManager._rebuild_search
    def build(manager):
        seen.append((read_file_records(settings.DATA_DIR, 'demo')[0]['status'], threading.current_thread().name))
        original(manager)
    def unexpected(*args, **kwargs):
        pytest.fail('startup light scan must not hash or parse source bytes')
    monkeypatch.setattr(ScanManager, '_rebuild_search', build)
    # 本例只验证启动任务顺序；另有真实生产计时线程的集成用例。
    monkeypatch.setattr(ScanManager, '_schedule', lambda manager: None)
    monkeypatch.setattr(scan, '_read_sha256', unexpected)
    monkeypatch.setattr(parse, 'parse_file', unexpected)
    manager = ScanManager(settings)
    try:
        manager._worker.submit(lambda: None).result(timeout=5)
        expected = 'stale' if automatic and not paused else 'ready'
        assert seen == [(expected, 'filemind-scan_0')]
        assert manager.search_index.state == 'ready'
        tasks = file_jobs(settings)
        assert len(tasks) == (1 if expected == 'stale' else 0)
        if tasks:
            assert tasks[0]['state'] == 'queued' and tasks[0]['attempts'] == 0
            assert manager.search_index._snapshot.blocks == ()
            assert read_freshness(settings, 'demo')['last_light'] is not None
            assert manager.freshness.next_light > manager.freshness.clock()
    finally:
        manager.close()


# 启动轻扫不把未变化的失败/不支持文件重新置 stale 或重置有限处理预算。
@pytest.mark.parametrize('status', ['failed', 'unsupported', 'unstable'])
def test_light_scan_preserves_unchanged_terminal_status(world, status):
    settings, _, manager, _ = world
    with database_session(settings.DATA_DIR) as db:
        db.execute('UPDATE files SET status=?', (status,))
    execute(manager, lambda: manager.freshness.discover('demo'))
    assert read_file_records(settings.DATA_DIR, 'demo')[0]['status'] == status
    assert file_jobs(settings) == []
