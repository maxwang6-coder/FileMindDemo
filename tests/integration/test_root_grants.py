"""根授权端到端与并发回归，只使用 tmp_path 内自写资料。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app import main, scan
from app.config import Settings, load_settings
from app.db import (database_session, initialize_database, read_database, read_file_records,
                    get_registered_root, StaleReference, check_existing_database)
from app.root_grants import inspect_candidate
from app.schemas import SearchRequest

pytestmark = pytest.mark.usefixtures('parse_temp_dir')


# 注入本机窗口的确定性选择结果，测试中不会弹出真实窗口。
class Picker:
    def __init__(self, path=None):
        self.path = path
        self.calls = 0
        self.closed = False

    def choose(self):
        self.calls += 1
        return self.path

    def close(self):
        self.closed = True


# 空应用库、多根服务模式、关闭生产计时器；采样参数只在本测试中缩短。
@pytest.fixture
def service(tmp_path, monkeypatch):
    settings = Settings(DATA_DIR=tmp_path / 'data', USE_SAVED_ROOTS=True,
                        AUTO_UPDATE_ENABLED=False, STABLE_SAMPLE_SECONDS=0.001)
    initialize_database(settings)
    tokens = []
    monkeypatch.setattr(main, 'print_session_token', lambda token, origin: tokens.append(token))
    picker = Picker()
    app = main.create_app(settings, picker=picker)
    with TestClient(app, base_url=main.ORIGIN) as client:
        yield client, {'Authorization': 'Bearer ' + tokens[0]}, settings, picker, app
    assert picker.closed


# 本机选择 POST 后等待真实交互线程结束，再通过 GET 获取预览；没有额外扫描调用。
def select(service, path, old=None):
    client, headers, _, picker, app = service
    picker.path = path
    app.state.root_selections.last_started = float('-inf')
    response = client.post('/api/root-selections', headers={**headers, 'Idempotency-Key': uuid4().hex},
                           json={'root_id': old['id'], 'expected_rev': old['binding_rev']} if old else {})
    assert response.status_code == 202
    app.state.root_selections.worker.submit(lambda: None).result(timeout=5)
    return client.get('/api/root-selections/' + response.json()['selection_id'], headers=headers).json()


# 提交真实 HTTP 确认，再等待唯一扫描 worker 完成管理操作及其完整核验。
def confirm(service, selection, alias='资料', key=None):
    client, headers, _, _, app = service
    response = client.post('/api/root-confirmations', headers={**headers, 'Idempotency-Key': key or uuid4().hex},
                           json={'selection_id': selection['selection_id'], 'alias': alias})
    assert response.status_code == 202, response.text
    app.state.scan_manager._worker.submit(lambda: None).result(timeout=10)
    result = client.get('/api/root-operations/' + response.json()['operation_id'], headers=headers).json()
    return result


# 添加两个根后都能刷新/搜索，重启仍有效，源文件路径与内容哈希不变。
def test_add_two_roots_search_and_restart_preserves_grants(service, tmp_path):
    client, headers, settings, _, app = service
    roots = [tmp_path / 'one', tmp_path / 'two']
    ids = []
    for index, root in enumerate(roots):
        root.mkdir()
        (root / 'receipt.txt').write_text(f'退货期限 {30 + index} 天', encoding='utf-8')
        before = hashlib.sha256((root / 'receipt.txt').read_bytes()).hexdigest()
        selection = select(service, root)
        with read_database(settings.DATA_DIR) as db:
            assert db.execute('SELECT count(*) FROM roots').fetchone()[0] == index
        operation = confirm(service, selection, alias=f'目录{index}')
        assert operation['state'] == 'succeeded'
        with read_database(settings.DATA_DIR) as db:
            payloads = ' '.join(row[0] for row in db.execute('SELECT payload_json FROM root_operations'))
            assert selection['selection_id'] not in payloads
            assert headers['Authorization'].split()[1] not in payloads
        ids.append(operation['root_id'])
        assert hashlib.sha256((root / 'receipt.txt').read_bytes()).hexdigest() == before
    for root_id in ids:
        response = client.post('/api/search', headers=headers, json={'root_id': root_id, 'query': '退货期限'})
        assert response.status_code == 200 and response.json()['total'] == 1
    from app.jobs import ScanManager
    # 先关闭测试管理器，再以同库模拟重启；没有第二个运行中的写 worker。
    app.state.scan_manager.close()
    restarted = ScanManager(settings)
    try:
        restarted._worker.submit(lambda: None).result(timeout=5)
        for root_id in ids:
            assert restarted.search_index.search(SearchRequest(root_id=root_id, query='退货期限'))['total'] == 1
    finally:
        restarted.close()


# 取消、过期、未知/其他会话选择不能授权；原路径选择预览不读正文。
def test_selection_cancel_expiry_and_untrusted_http_paths(service, tmp_path, monkeypatch):
    client, headers, settings, _, app = service
    assert select(service, None)['state'] == 'cancelled'
    assert client.post('/api/root-selections', headers={'Idempotency-Key': 'x'}, json={}).status_code == 401
    assert client.post('/api/root-selections', headers={**headers, 'Idempotency-Key': 'x', 'Origin': 'https://evil.example'}, json={}).status_code == 403
    assert client.post('/api/root-selections', headers={**headers, 'Idempotency-Key': 'x'}, json={'path': '/etc'}).status_code == 422
    root = tmp_path / 'selected'
    root.mkdir()
    monkeypatch.setattr(scan, '_enumerate_scan_scope', lambda *a: pytest.fail('preview enumerated source'))
    chosen = select(service, root)
    assert chosen['state'] == 'ready'
    app.state.root_selections.clock = lambda: chosen['expires'] + 1
    response = client.post('/api/root-confirmations', headers={**headers, 'Idempotency-Key': 'expired'},
                           json={'selection_id': chosen['selection_id'], 'alias': '资料'})
    assert response.status_code == 409
    assert client.get('/api/root-selections/another-session-id', headers=headers).status_code == 409
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT count(*) FROM roots').fetchone()[0] == 0


# 原路径仍存在时可明确更换位置；保留身份/正文版本、使旧位置版本失效、幂等确认只生效一次。
def test_rebind_preserves_identity_and_rejects_old_preview_and_idempotent_replay(service, tmp_path):
    client, headers, settings, _, _ = service
    root = tmp_path / 'original'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    original_selection = select(service, root)
    root_id = confirm(service, original_selection)['root_id']
    old = read_file_records(settings.DATA_DIR, root_id)[0]
    new = tmp_path / 'relocated'
    new.mkdir()
    (new / 'receipt.txt').write_bytes((root / 'receipt.txt').read_bytes())
    registered = client.get('/api/roots', headers=headers).json()['roots'][0]
    selection = select(service, new, registered)
    assert selection['old_location_exists'] is True
    operation = confirm(service, selection, key='same-confirm')
    assert operation['state'] == 'succeeded'
    again = confirm(service, selection, key='same-confirm')
    assert again['id'] == operation['id']
    current = read_file_records(settings.DATA_DIR, root_id)[0]
    assert current['id'] == old['id'] and current['content_rev'] == old['content_rev']
    assert current['path_rev'] == old['path_rev'] + 1
    assert get_registered_root(settings, root_id) == new
    path = f"/api/files/{old['id']}/preview"
    assert client.get(path, headers=headers, params={'content_rev': old['content_rev'], 'path_rev': old['path_rev'], 'binding_rev': 1}).status_code == 409
    assert client.post(f"/api/files/{old['id']}/open", headers=headers,
                       json={'content_rev': 1, 'path_rev': old['path_rev'], 'binding_rev': 1}).status_code == 409
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT binding_rev FROM roots WHERE id=?', (root_id,)).fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM root_operations WHERE action='rebind'").fetchone()[0] == 1


# 设备异常、目录改名后管理列表不消失；选择确认后保持同一逻辑根，停用不被旧配置复活。
def test_device_change_rename_disable_and_resume_require_confirmation(service, tmp_path):
    client, headers, settings, _, app = service
    root = tmp_path / 'original'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, root))['root_id']
    with app.state.scan_manager.change_lock, database_session(settings.DATA_DIR) as db:
        db.execute('UPDATE roots SET dev=dev+1 WHERE id=?', (root_id,))
        db.execute('UPDATE files SET dev=dev+1 WHERE root_id=?', (root_id,))
    registered = client.get('/api/roots', headers=headers).json()['roots'][0]
    assert registered['availability'] == 'device_changed'
    assert client.post('/api/search', headers=headers, json={'root_id': root_id, 'query': '退货'}).status_code == 403
    assert confirm(service, select(service, root, registered))['state'] == 'succeeded'
    with app.state.scan_manager.change_lock, database_session(settings.DATA_DIR) as db:
        db.execute('UPDATE roots SET ino=ino+1 WHERE id=?', (root_id,))
    registered = client.get('/api/roots', headers=headers).json()['roots'][0]
    assert registered['availability'] == 'identity_changed'
    assert confirm(service, select(service, root, registered))['state'] == 'succeeded'
    renamed = tmp_path / 'renamed'
    root.rename(renamed)  # 测试准备动作，不是产品移动文件。
    registered = client.get('/api/roots', headers=headers).json()['roots'][0]
    assert registered['availability'] == 'not_found'
    assert confirm(service, select(service, renamed, registered))['root_id'] == root_id
    registered = client.get('/api/roots', headers=headers).json()['roots'][0]
    response = client.post(f'/api/roots/{root_id}/actions', headers={**headers, 'Idempotency-Key': 'disable'},
                           json={'action': 'disable', 'expected_rev': registered['binding_rev']})
    assert response.status_code == 202
    app.state.scan_manager._worker.submit(lambda: None).result(timeout=5)
    assert client.get('/api/roots', headers=headers).json()['roots'][0]['availability'] == 'disabled'
    initialize_database(replace(settings, ROOT_PATH=renamed), root_id=root_id)
    assert client.get('/api/roots', headers=headers).json()['roots'][0]['enabled'] == 0
    disabled = client.get('/api/roots', headers=headers).json()['roots'][0]
    assert confirm(service, select(service, renamed, disabled))['state'] == 'succeeded'


# S1 查询在排名处暂停，重绑并核验后再放行，旧查询必须失败而不是返回旧正文或名称卡片。
@pytest.mark.parametrize('query', ['退货期限', 'receipt'])
@pytest.mark.parametrize('action', ['rebind', 'disable'])
def test_old_query_cannot_cross_root_rebind(service, tmp_path, monkeypatch, query, action):
    client, headers, settings, _, app = service
    root = tmp_path / 'before'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, root))['root_id']
    index = app.state.scan_manager.search_index
    entered, release = threading.Event(), threading.Event()
    rank = index._rank
    def paused(*args):
        entered.set()
        assert release.wait(10)
        return rank(*args)
    monkeypatch.setattr(index, '_rank', paused)
    with ThreadPoolExecutor(max_workers=1) as reader:
        future = reader.submit(index.search, SearchRequest(root_id=root_id, query=query))
        assert entered.wait(5)
        try:
            if action == 'rebind':
                new = tmp_path / 'after'
                root.rename(new)
                registered = main.list_roots(settings)[0]
                assert confirm(service, select(service, new, registered))['state'] == 'succeeded'
            else:
                response = client.post(f'/api/roots/{root_id}/actions', headers={**headers, 'Idempotency-Key': 'disable-during-query'},
                                       json={'action': 'disable', 'expected_rev': 1})
                assert response.status_code == 202
                app.state.scan_manager._worker.submit(lambda: None).result(timeout=5)
        finally:
            release.set()
        with pytest.raises(StaleReference if action == 'rebind' else PermissionError):
            future.result(timeout=5)


# 选择后目录身份变更/嵌套/链接/临时目录不能授权；失败回滚保留原绑定和任务/正文。
def test_changed_candidate_and_unsafe_directories_are_rejected(service, tmp_path):
    client, headers, settings, _, _ = service
    root = tmp_path / 'selected'
    root.mkdir()
    selection = select(service, root)
    root.rename(tmp_path / 'moved')
    root.mkdir()
    result = confirm(service, selection)
    assert result['state'] == 'failed' and result['error_code'] == 'selected_directory_changed'
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT count(*) FROM roots').fetchone()[0] == 0
    linked = tmp_path / 'linked'
    linked.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError):
        inspect_candidate(settings, linked)
    with pytest.raises(ValueError):
        inspect_candidate(settings, tmp_path)
    with pytest.raises(ValueError):
        inspect_candidate(settings, settings.DATA_DIR)


# 服务配置允许旧路径不存在而进入恢复；显式 CLI 路径授权仍不扩大到其他登记。
def test_service_config_missing_legacy_path_and_cli_scope(tmp_path):
    missing = tmp_path / 'missing'
    config = tmp_path / 'local.toml'
    config.write_text(f'ROOT_PATH={json.dumps(str(missing))}\nDATA_DIR={json.dumps(str(tmp_path / "data"))}\n')
    settings = load_settings(['--config', str(config)], service=True)
    assert settings.USE_SAVED_ROOTS is True
    with pytest.raises(ValueError):
        load_settings(['--config', str(config)])


# schema 4 升级保留文件与报告，未知设备不自动建立 ino 基线。
def test_v4_migration_keeps_identity_reports_and_unknown_binding(service, tmp_path, strip_root_schema):
    _, _, settings, _, app = service
    root = tmp_path / 'documents'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, root))['root_id']
    before = read_file_records(settings.DATA_DIR, root_id)
    app.state.scan_manager._worker.submit(lambda: None).result(timeout=5)
    with app.state.scan_manager.change_lock, database_session(settings.DATA_DIR) as db:
        reports = [tuple(row) for row in db.execute('SELECT id,result_json FROM jobs')]
        db.execute('UPDATE roots SET dev=dev+1 WHERE id=?', (root_id,))
        strip_root_schema(db)
        db.execute('PRAGMA user_version=4')
    check_existing_database(settings.DATA_DIR)
    assert read_file_records(settings.DATA_DIR, root_id) == before
    with read_database(settings.DATA_DIR) as db:
        assert reports == [tuple(row) for row in db.execute('SELECT id,result_json FROM jobs')]
        assert db.execute('SELECT ino FROM roots').fetchone()[0] is None
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5


# 旧扫描已排队但尚未执行时，先执行的重绑中断它；HTTP 不等待当前 worker 腾空。
def test_queued_old_scan_cannot_refill_rebound_root(service, tmp_path):
    client, headers, settings, _, app = service
    old = tmp_path / 'old'
    old.mkdir()
    (old / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, old))['root_id']
    new = tmp_path / 'new'
    new.mkdir()
    (new / 'receipt.txt').write_text('退货期限 14 天', encoding='utf-8')
    selection = select(service, new, main.list_roots(settings)[0])
    entered, release = threading.Event(), threading.Event()
    def hold_worker():
        entered.set()
        assert release.wait(10)
    manager = app.state.scan_manager
    manager._worker.submit(hold_worker)
    assert entered.wait(5)
    try:
        receipt = client.post('/api/root-confirmations', headers={**headers, 'Idempotency-Key': 'rebind-first'},
                              json={'selection_id': selection['selection_id'], 'alias': '新位置'})
        assert receipt.status_code == 202
        scan_receipt = client.post('/api/scans', headers={**headers, 'Idempotency-Key': 'old-queued'}, json={'root_id': root_id})
        assert scan_receipt.status_code == 202
        assert client.get('/health').status_code == 200
        assert client.post('/api/search', headers=headers, json={'root_id': root_id, 'query': '退货'}).json()['total'] == 1
    finally:
        release.set()
    manager._worker.submit(lambda: None).result(timeout=10)
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT state FROM jobs WHERE id=?', (scan_receipt.json()['job_id'],)).fetchone()[0] == 'interrupted'
        assert '14 天' in db.execute('SELECT text FROM chunks').fetchone()[0]
        assert db.execute('SELECT content_rev FROM files').fetchone()[0] == 2


# 事务中途失败不能半重绑、清掉旧正文或增加版本；持久回执明确失败。
def test_rebind_transaction_failure_rolls_back_source_binding_and_chunks(service, tmp_path):
    _, _, settings, _, app = service
    root = tmp_path / 'before'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    confirm(service, select(service, root))
    before = read_file_records(settings.DATA_DIR, main.list_roots(settings)[0]['id'])
    new = tmp_path / 'after'
    new.mkdir()
    selection = select(service, new, main.list_roots(settings)[0])
    with app.state.scan_manager.change_lock, database_session(settings.DATA_DIR) as db:
        db.execute("CREATE TRIGGER reject_binding BEFORE UPDATE OF path ON roots BEGIN SELECT RAISE(ABORT,'injected'); END")
    result = confirm(service, selection)
    assert result['state'] == 'failed'
    assert main.list_roots(settings)[0]['path'] == str(root)
    assert read_file_records(settings.DATA_DIR, main.list_roots(settings)[0]['id']) == before
    with read_database(settings.DATA_DIR) as db:
        assert '30 天' in db.execute('SELECT text FROM chunks').fetchone()[0]


# 清除索引暂停自动更新且中断旧待办，重复调用旧待办不能回填；原文件字节不变。
def test_clear_preserves_source_and_old_file_task_cannot_refill(service, tmp_path):
    client, headers, settings, _, app = service
    root = tmp_path / 'documents'
    root.mkdir()
    source = root / 'receipt.txt'
    source.write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, root))['root_id']
    source.write_text('退货期限 14 天', encoding='utf-8')
    manager = app.state.scan_manager
    def discover():
        with manager.change_lock:
            manager.freshness.discover(root_id)
    manager._worker.submit(discover).result(timeout=5)
    with read_database(settings.DATA_DIR) as db:
        old_task = dict(db.execute("SELECT * FROM jobs WHERE kind='file' AND state='queued'").fetchone())
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    response = client.post(f'/api/roots/{root_id}/actions', headers={**headers, 'Idempotency-Key': 'clear'},
                           json={'action': 'clear', 'expected_rev': 1})
    assert response.status_code == 202
    manager._worker.submit(lambda: None).result(timeout=5)
    manager._worker.submit(manager.freshness.process, old_task).result(timeout=5)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert main.list_roots(settings)[0]['paused'] is True
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT count(*) FROM chunks').fetchone()[0] == 0
        assert db.execute('SELECT state FROM jobs WHERE id=?', (old_task['id'],)).fetchone()[0] == 'interrupted'


# 正在运行的扫描提交前若授权版本变化，则整批不应用；名称与来源相同也不能绕过。
def test_running_scan_rechecks_binding_before_commit(service, tmp_path, monkeypatch):
    _, _, settings, _, app = service
    root = tmp_path / 'documents'
    root.mkdir()
    source = root / 'receipt.txt'
    source.write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, root))['root_id']
    before = read_file_records(settings.DATA_DIR, root_id)
    source.write_text('退货期限 14 天', encoding='utf-8')
    validate = scan._validate_hash_observations
    def change_binding(*args):
        validate(*args)
        with database_session(settings.DATA_DIR) as db:
            db.execute('UPDATE roots SET binding_rev=binding_rev+1 WHERE id=?', (root_id,))
    monkeypatch.setattr(scan, '_validate_hash_observations', change_binding)
    with pytest.raises(RuntimeError, match='binding changed'):
        with app.state.scan_manager.change_lock:
            scan.scan_root(settings, root_id, verify_content=True, acquire_process_lock=False)
    assert read_file_records(settings.DATA_DIR, root_id) == before


# 选择窗口等待期间 health 和搜索仍响应；关闭唤醒选择线程并回收，不留后台线程。
def test_blocked_picker_does_not_block_http_and_shutdown_reclaims_it(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    class BlockingPicker(Picker):
        def choose(self):
            entered.set()
            assert release.wait(5)
            return None
        def close(self):
            release.set()
            super().close()
    picker = BlockingPicker()
    settings = Settings(DATA_DIR=tmp_path / 'data', USE_SAVED_ROOTS=True, AUTO_UPDATE_ENABLED=False)
    tokens = []
    monkeypatch.setattr(main, 'print_session_token', lambda token, origin: tokens.append(token))
    app = main.create_app(settings, picker=picker)
    with TestClient(app, base_url=main.ORIGIN) as client:
        headers = {'Authorization': 'Bearer ' + tokens[0], 'Idempotency-Key': 'choose'}
        assert client.post('/api/root-selections', headers=headers, json={}).status_code == 202
        assert entered.wait(2)
        assert client.get('/health').status_code == 200
        assert client.post('/api/search', headers=headers, json={'root_id': 'unknown', 'query': '退货'}).status_code == 404
        assert not (settings.DATA_DIR / 'filemind.sqlite3').exists()
    assert picker.closed


# 实际 CLI 参数解析、预览确认、持久幂等与服务锁拒绝，不只直接调用底层授权函数。
def test_local_cli_preview_confirm_and_idempotency(tmp_path, capsys):
    from scripts.roots import main as cli
    root = tmp_path / 'documents'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    config = tmp_path / 'config.toml'
    config.write_text(f'DATA_DIR={json.dumps(str(tmp_path / "data"))}\nSTABLE_SAMPLE_SECONDS=0.001\n')
    base = ['--config', str(config)]
    cli([*base, 'preview', '--path', str(root)])
    proof = json.loads(capsys.readouterr().out)['candidate']
    args = [*base, 'add', '--path', str(root), '--root-id', 'practice', '--alias', '练习',
            '--expect-dev', str(proof['dev']), '--expect-ino', str(proof['ino']), '--confirm', '--idempotency-key', 'cli-add']
    cli(args)
    first = json.loads(capsys.readouterr().out)
    assert first['state'] == 'succeeded'
    cli(args)
    assert json.loads(capsys.readouterr().out)['id'] == first['id']
    from app.process_lock import data_directory_lock
    with data_directory_lock(tmp_path / 'data'), pytest.raises(SystemExit) as error:
        cli([*base, 'list'])
    assert error.value.code == 1


# 选择取消/旧版本确认拒绝，不增加事件；过期、其他会话、路径替换不能借确认绕过。
def test_cancelled_selection_and_stale_binding_cannot_confirm(service, tmp_path):
    client, headers, settings, _, _ = service
    root = tmp_path / 'documents'
    root.mkdir()
    chosen = select(service, root)
    assert client.post('/api/root-selections/' + chosen['selection_id'] + '/cancel',
                       headers={**headers, 'Idempotency-Key': 'cancel'}).status_code == 200
    response = client.post('/api/root-confirmations', headers={**headers, 'Idempotency-Key': 'cancelled-confirm'},
                           json={'selection_id': chosen['selection_id'], 'alias': '不能授权'})
    assert response.status_code == 409
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT count(*) FROM root_operations').fetchone()[0] == 0
    root_id = confirm(service, select(service, root))['root_id']
    old = main.list_roots(settings)[0]
    chosen = select(service, root, old)
    with database_session(settings.DATA_DIR) as db:
        db.execute('UPDATE roots SET binding_rev=binding_rev+1 WHERE id=?', (root_id,))
    result = confirm(service, chosen)
    assert result['state'] == 'failed' and result['error_code'] == 'root_binding_changed'


# 通过权限故障注入模拟一个根不可访问，不 chmod；另一个健康根和管理报告不受影响。
def test_one_unavailable_root_does_not_block_other_root_or_report(service, tmp_path, monkeypatch):
    client, headers, _, _, _ = service
    roots = [tmp_path / 'one', tmp_path / 'two']
    ids = []
    for root in roots:
        root.mkdir()
        (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
        ids.append(confirm(service, select(service, root))['root_id'])
    from app import paths
    original = paths.checked_directory
    def denied(value, **kwargs):
        if Path(value) == roots[0]:
            raise PermissionError('injected')
        return original(value, **kwargs)
    monkeypatch.setattr(paths, 'checked_directory', denied)
    rows = client.get('/api/roots', headers=headers).json()['roots']
    assert next(r for r in rows if r['id'] == ids[0])['availability'] == 'unavailable'
    assert client.get(f'/api/roots/{ids[0]}/report', headers=headers).status_code == 200
    assert client.post('/api/search', headers=headers, json={'root_id': ids[1], 'query': '退货期限'}).json()['total'] == 1


# 遗留管理操作重启标中断，不因保留了已确认候选载荷就自动重放授权。
def test_restart_interrupts_queued_root_operation_without_replay(tmp_path):
    from app.jobs import ScanManager
    from app.root_grants import enqueue_operation, read_operation
    settings = Settings(DATA_DIR=tmp_path / 'data', USE_SAVED_ROOTS=True, AUTO_UPDATE_ENABLED=False)
    initialize_database(settings)
    root = tmp_path / 'documents'
    root.mkdir()
    receipt, _ = enqueue_operation(settings, 'add', {'candidate': inspect_candidate(settings, root), 'alias': '未完成'}, 'queued')
    manager = ScanManager(settings)
    try:
        manager._worker.submit(lambda: None).result(timeout=5)
        assert read_operation(settings, receipt['operation_id'])['state'] == 'interrupted'
        assert main.list_roots(settings) == []
    finally:
        manager.close()


# 重绑会主动完成完整核验，但用户原先的自动更新暂停意愿不被手动核验逻辑覆盖。
def test_rebind_preserves_auto_update_pause_while_verifying(service, tmp_path):
    client, headers, settings, _, app = service
    root = tmp_path / 'documents'
    root.mkdir()
    (root / 'receipt.txt').write_text('退货期限 30 天', encoding='utf-8')
    root_id = confirm(service, select(service, root))['root_id']
    assert client.post(f'/api/roots/{root_id}/actions', headers={**headers, 'Idempotency-Key': 'pause'},
                       json={'action': 'pause', 'expected_rev': 1}).status_code == 202
    app.state.scan_manager._worker.submit(lambda: None).result(timeout=5)
    registered = main.list_roots(settings)[0]
    assert registered['paused'] is True
    result = confirm(service, select(service, root, registered))
    assert result['state'] == 'succeeded'
    assert main.list_roots(settings)[0]['paused'] is True
    assert read_file_records(settings.DATA_DIR, root_id)[0]['status'] == 'ready'
    with read_database(settings.DATA_DIR) as db:
        assert db.execute('SELECT state FROM jobs WHERE id=?', (result['result']['verification_job_id'],)).fetchone()[0] == 'succeeded'


# 两个确认同时排队并使用同一旧版本，只有先执行的一个能成功，后一个不能覆盖新绑定。
def test_two_pending_confirmations_cannot_both_replace_one_binding(service, tmp_path):
    client, headers, settings, _, app = service
    root = tmp_path / 'original'
    root.mkdir()
    root_id = confirm(service, select(service, root))['root_id']
    old = main.list_roots(settings)[0]
    targets = [tmp_path / 'target1', tmp_path / 'target2']
    choices = []
    for target in targets:
        target.mkdir()
        choices.append(select(service, target, old))
    entered, release = threading.Event(), threading.Event()
    def hold():
        entered.set()
        assert release.wait(10)
    manager = app.state.scan_manager
    manager._worker.submit(hold)
    assert entered.wait(5)
    ids = []
    try:
        for index, choice in enumerate(choices):
            result = client.post('/api/root-confirmations', headers={**headers, 'Idempotency-Key': f'competing-{index}'},
                                 json={'selection_id': choice['selection_id'], 'alias': '竞争确认'})
            assert result.status_code == 202
            ids.append(result.json()['operation_id'])
    finally:
        release.set()
    manager._worker.submit(lambda: None).result(timeout=5)
    results = [client.get('/api/root-operations/' + operation_id, headers=headers).json() for operation_id in ids]
    assert [result['state'] for result in results] == ['succeeded', 'failed']
    assert results[1]['error_code'] == 'root_binding_changed'
    assert get_registered_root(settings, root_id) == targets[0]
