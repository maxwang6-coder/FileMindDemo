from contextlib import contextmanager

import pytest

from app import db, platform_ops, scan
from app.config import Settings
from app.schemas import OpenRequest, SearchRequest
from app.search import SearchIndex


pytestmark = pytest.mark.usefixtures('parse_temp_dir')


# 准备两个独立文件及真实正文快照；所有变更只发生在本次测试临时目录。
@pytest.fixture
def library(tmp_path):
    root = tmp_path / 'documents'
    root.mkdir()
    (root / 'notes.txt').write_text('正文证据与检索规则。' * 180, encoding='utf-8')
    (root / 'other.txt').write_text('另一份独立资料', encoding='utf-8')
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root)
    db.initialize_database(settings, root_id='demo')
    scan.scan_root(settings, 'demo', verify_content=True)
    index = SearchIndex(settings)
    index.rebuild('demo')
    records = {row['relpath']: row for row in db.read_file_records(settings.DATA_DIR, 'demo')}
    return settings, root, index, records


# 仅允许复核取得描述符属性；若读取源文件字节，说明搜索/预览越过了本次设计边界。
class AttributesOnlySource:
    # 保存真实文件对象，生命周期仍由外层安全打开上下文管理。
    def __init__(self, stream):
        self.stream = stream

    # fstat 使用真实描述符，测试不伪造文件身份或属性。
    def fileno(self):
        return self.stream.fileno()

    # 禁止把原文读取混入只取属性的复核流程。
    def read(self, *args, **kwargs):
        pytest.fail('Evidence validation read source bytes')


# 记录实际安全打开的源文件，不统计数据库连接或目录描述符。
def observe_sources(monkeypatch):
    opened = []
    original = scan._open_hash_source
    # 复用真实逐层不跟随链接的打开实现，只给返回流加只读属性观察器。
    @contextmanager
    def observed(root, relpath):
        opened.append(relpath)
        with original(root, relpath) as stream:
            yield AttributesOnlySource(stream)
    monkeypatch.setattr(scan, '_open_hash_source', observed)
    return opened


# 在候选块已从 SQLite 取出后制造变化，验证放行前检查而非依靠长时间 sleep。
def change_after_chunk_read(monkeypatch, change):
    original = db.read_database
    fired = False

    # 仅包装正文 SELECT 的 fetchall，其他语句仍使用真实连接与游标。
    class ObservedConnection:
        # 绑定当前只读连接，不跨线程共享连接。
        def __init__(self, connection):
            self.connection = connection

        # 查询结果先完整取出，再执行一次变化，模拟读取与验证之间的时间窗口。
        def execute(self, sql, parameters=()):
            cursor = self.connection.execute(sql, parameters)
            if 'FROM chunks' not in sql:
                return cursor

            # 只在正文查询完成时触发回调；之后的最终校验不会重复触发。
            class ObservedCursor:
                # 保持 fetchall 的数据与原游标完全一致，只在返回前执行故障注入。
                def fetchall(self):
                    nonlocal fired
                    rows = cursor.fetchall()
                    if not fired:
                        fired = True
                        change()
                    return rows
            return ObservedCursor()

    # 保持原只读连接关闭规则，异常也不会遗留连接。
    @contextmanager
    def observed(data_dir):
        with original(data_dir) as connection:
            yield ObservedConnection(connection)
    monkeypatch.setattr(db, 'read_database', observed)


# 验证搜索、预览、A2 读取及仅文件名命中都只打开源文件一次；主动打开保留独立复核。
@pytest.mark.parametrize('mode,expected_opens', [('search', 1), ('preview', 1), ('reader', 1),
                                               ('filename', 1), ('open', 2)])
def test_source_validation_is_concentrated(library, monkeypatch, mode, expected_opens):
    settings, _, index, records = library
    record = records['notes.txt']
    opened = observe_sources(monkeypatch)
    if mode in ('search', 'filename'):
        query = '正文证据' if mode == 'search' else 'notes.txt'
        result = index.search(SearchRequest(root_id='demo', query=query))
        assert len(result['hits']) == 1 and result['hits'][0]['file_id'] == record['id']
    elif mode == 'preview':
        assert platform_ops.preview_file(settings, record['id'])['chunks']
    elif mode == 'reader':
        assert db.read_current_chunks(settings, record['id'])
    else:
        calls = []
        request = OpenRequest(content_rev=record['content_rev'], path_rev=record['path_rev'])
        platform_ops.open_file(settings, record['id'], request, adapter=lambda *args: calls.append(args))
        assert len(calls) == 1
    assert opened == ['notes.txt'] * expected_opens


# 验证候选块由 SQL 一次筛选归属、内容版本、解析规则及存在性，而不输出其他文件或失效块。
def test_candidate_chunks_are_validated_in_one_query(library):
    settings, _, _, records = library
    record = records['notes.txt']
    with db.read_database(settings.DATA_DIR) as connection:
        own = connection.execute('SELECT id FROM chunks WHERE file_id=? ORDER BY seq', (record['id'],)).fetchall()
        other = connection.execute('SELECT id FROM chunks WHERE file_id=?', (records['other.txt']['id'],)).fetchone()[0]
    with db.database_session(settings.DATA_DIR) as connection:
        connection.execute('UPDATE chunks SET content_rev=99 WHERE id=?', (own[1][0],))
        connection.execute("UPDATE chunks SET parser_version='obsolete' WHERE id=?", (own[2][0],))
    ids = [row[0] for row in own] + [other, 'unknown-chunk']
    returned, chunks = db.read_file_evidence(settings, record['id'], expected=record, chunk_ids=ids)
    assert returned == record
    assert [chunk['id'] for chunk in chunks] == [own[0][0]]
    assert chunks[0]['file_id'] == record['id'] and chunks[0]['content_rev'] == record['content_rev']


# 验证整份来源在读取数据库正文后变化、删除或变为根外链接时，任何旧块都不能返回。
@pytest.mark.parametrize('change_kind', ['modify', 'delete', 'symlink'])
def test_source_changed_after_chunk_read_rejects_evidence(library, monkeypatch, change_kind):
    settings, root, _, records = library
    record = records['notes.txt']
    # 模拟数据库读完后的外部文件操作；仅操作临时文件，不使用 chmod。
    def change():
        source = root / 'notes.txt'
        if change_kind == 'modify':
            source.write_text('已经改写的新正文', encoding='utf-8')
        else:
            source.unlink()
            if change_kind == 'symlink':
                outside = root.parent / 'outside.txt'
                outside.write_text('根外秘密', encoding='utf-8')
                source.symlink_to(outside)
    change_after_chunk_read(monkeypatch, change)
    with pytest.raises(db.StaleReference):
        db.read_file_evidence(settings, record['id'], expected=record)


# 验证数据库和磁盘都已成为新版时，旧块不能因“最新数据库与最新磁盘一致”而被放行。
def test_scan_after_chunk_read_keeps_original_version_binding(library, monkeypatch):
    settings, root, index, records = library
    record = records['notes.txt']
    # 通过正式扫描生成真实版本2，不手工拼出一套看似匹配的新指纹。
    def change():
        (root / 'notes.txt').write_text('新版正文证据已更新', encoding='utf-8')
        scan.scan_root(settings, 'demo', verify_content=True)
    change_after_chunk_read(monkeypatch, change)
    result = index.search(SearchRequest(root_id='demo', query='正文证据'))
    assert result['hits'] == [] and result['skipped_stale'] == 1
    latest = next(row for row in db.read_file_records(settings.DATA_DIR, 'demo') if row['id'] == record['id'])
    assert latest['content_rev'] == record['content_rev'] + 1


# 验证源文件属性检查期间文件记录或根授权变化，统一复核仍会重新查询数据库拒绝放行。
@pytest.mark.parametrize('target', ['file', 'root'])
def test_record_changed_during_final_source_check_is_rejected(library, monkeypatch, target):
    settings, _, _, records = library
    record = records['notes.txt']
    original = scan._open_hash_source
    # 文件描述符已检查后再改数据库，确保保留统一复核内部的数据库稳定性检查。
    @contextmanager
    def changed(root, relpath):
        with original(root, relpath) as stream:
            yield stream
        with db.database_session(settings.DATA_DIR) as connection:
            if target == 'file':
                connection.execute("UPDATE files SET status='unavailable' WHERE id=?", (record['id'],))
            else:
                connection.execute('UPDATE roots SET enabled=0')
    monkeypatch.setattr(scan, '_open_hash_source', changed)
    with pytest.raises(db.StaleReference if target == 'file' else PermissionError):
        db.read_file_evidence(settings, record['id'], expected=record)


# 验证读到正文后撤销根授权，整个读取失败而不是返回已经取出的原文。
def test_grant_revoked_after_chunk_read_is_rejected(library, monkeypatch):
    settings, _, _, records = library
    # 只改临时根登记，模拟授权失效，不改变本机真实配置。
    def revoke():
        with db.database_session(settings.DATA_DIR) as connection:
            connection.execute('UPDATE roots SET enabled=0')
    change_after_chunk_read(monkeypatch, revoke)
    with pytest.raises(PermissionError):
        db.read_file_evidence(settings, records['notes.txt']['id'])


# 验证名称和正文同时命中时，内容变化只清除旧片段；删除、改名或链接替换仍剔除文件。
@pytest.mark.parametrize('change_kind', ['modify', 'replace', 'scan', 'delete', 'rename', 'rename_scan', 'symlink'])
def test_filename_match_validates_location_independently_of_content(library, monkeypatch, change_kind):
    settings, root, index, _ = library
    (root / 'notes.txt').rename(root / '正文证据.txt')
    scan.scan_root(settings, 'demo', verify_content=True)
    index.rebuild('demo')
    baseline = index.search(SearchRequest(root_id='demo', query='正文证据'))['hits'][0]
    assert baseline['match_kind'] == 'filename_contains' and baseline['chunks']
    before = db.read_file_records(settings.DATA_DIR, 'demo')
    # 在数据库正文已读出后操作临时文件，覆盖内容变化与文件位置失效两类情况。
    def change():
        source = root / '正文证据.txt'
        if change_kind in ('modify', 'replace', 'scan'):
            if change_kind == 'replace':
                source.unlink()
            source.write_text('已经更新', encoding='utf-8')
            if change_kind == 'scan':
                scan.scan_root(settings, 'demo', verify_content=True)
        elif change_kind in ('rename', 'rename_scan'):
            source.rename(root / '更名.txt')
            if change_kind == 'rename_scan':
                scan.scan_root(settings, 'demo', verify_content=True)
        else:
            source.unlink()
            if change_kind == 'symlink':
                outside = root.parent / 'outside.txt'
                outside.write_text('根外正文', encoding='utf-8')
                source.symlink_to(outside)
    change_after_chunk_read(monkeypatch, change)
    result = index.search(SearchRequest(root_id='demo', query='正文证据'))
    if change_kind in ('modify', 'replace', 'scan'):
        assert len(result['hits']) == 1 and result['skipped_stale'] == 0
        hit = result['hits'][0]
        assert hit['display_name'] == '正文证据.txt' and hit['match_kind'] == 'filename_contains'
        assert hit['chunks'] == [] and hit['score'] == 0
        assert hit['content_rev'] == (2 if change_kind == 'scan' else 1)
    else:
        assert result['hits'] == [] and result['skipped_stale'] == 1
    if change_kind not in ('scan', 'rename_scan'):
        assert db.read_file_records(settings.DATA_DIR, 'demo') == before


# 验证名称结果以最终实际位置为准，数据库旧正文或可用性状态不阻断安全存在的同名文件。
@pytest.mark.parametrize('status', ['ready', 'stale', 'failed', 'missing', 'unavailable'])
def test_filename_only_match_allows_content_change(library, monkeypatch, status):
    settings, root, index, _ = library
    with db.database_session(settings.DATA_DIR) as connection:
        connection.execute('UPDATE files SET status=? WHERE relpath=?', (status, 'notes.txt'))
    original = index._rank
    # 排名完成后改正文，不产生名称查询的正文命中，确保走专用文件名检查入口。
    def changed(*args):
        ranked = original(*args)
        (root / 'notes.txt').write_text('内容已变化且未扫描', encoding='utf-8')
        return ranked
    monkeypatch.setattr(index, '_rank', changed)
    result = index.search(SearchRequest(root_id='demo', query='notes.txt'))
    assert result['total'] == 1 and result['hits'][0]['match_kind'] == 'filename_exact'
    assert result['hits'][0]['chunks'] == []


# 验证文件名核验期间路径登记或根授权变化，不能凭先前安全打开的描述符继续返回。
@pytest.mark.parametrize('target', ['path', 'root'])
def test_filename_validation_rechecks_path_and_grant(library, monkeypatch, target):
    settings, _, _, records = library
    record = records['notes.txt']
    original = scan._open_hash_source
    # 属性取得后改变登记，只在该测试临时数据库制造并发更新。
    @contextmanager
    def changed(root, relpath):
        with original(root, relpath) as source:
            yield source
        with db.database_session(settings.DATA_DIR) as connection:
            if target == 'path':
                connection.execute('UPDATE files SET path_rev=path_rev+1 WHERE id=?', (record['id'],))
            else:
                connection.execute('UPDATE roots SET enabled=0')
    monkeypatch.setattr(scan, '_open_hash_source', changed)
    with pytest.raises(db.StaleReference if target == 'path' else PermissionError):
        db.current_named_file(settings, record['id'], expected=record)
