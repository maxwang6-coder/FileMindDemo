from dataclasses import replace
import json
from pathlib import Path
import subprocess
import time

from fastapi.testclient import TestClient
from pypdf import PdfWriter
import pytest

from app import main, platform_ops
from app.config import Settings
from app.db import database_session, initialize_database, read_file_records
from app.jobs import ScanManager
from app.scan import scan_root


pytestmark = pytest.mark.usefixtures('parse_temp_dir')


# 通过实际扫描 API 使用服务持有的锁和唯一 worker，等到完整的新快照发布。
def scan_and_wait(client, headers, app, key):
    manager: ScanManager = app.state.scan_manager
    index = manager.search_index
    generation = index._snapshot.generation
    submitted = client.post('/api/scans', headers={**headers, 'Idempotency-Key': key},
                            json={'root_id': 'demo', 'verify_content': True})
    assert submitted.status_code == 202
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = client.get('/api/jobs/' + submitted.json()['job_id'], headers=headers).json()
        if index.state == 'ready' and job['state'] == 'succeeded' and not manager._pending:
            break
        assert client.get('/health').status_code == 200
        time.sleep(0.01)
    assert job['state'] == 'succeeded' and job['result']['applied']
    assert index._snapshot.generation >= generation


# 使用临时资料与数据库启动服务；等待的只是后台索引，不打开任何真实文档。
@pytest.fixture
def session(tmp_path, monkeypatch):
    root = tmp_path / 'documents'
    root.mkdir()
    (root / '中文 空格(测试).txt').write_text('特征值\n<script>alert("x")</script>', encoding='utf-8')
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(root / 'empty.pdf')
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root)
    initialize_database(settings, root_id='demo')
    scan_root(settings, 'demo', verify_content=True)
    tokens = []
    calls = []
    monkeypatch.setattr(main, 'print_session_token', lambda token, origin: tokens.append(token))
    monkeypatch.setattr(platform_ops, 'mac_open', lambda path, action: calls.append((path, action)))
    app = main.create_app(settings)
    with TestClient(app, base_url=main.ORIGIN) as client:
        headers = {'Authorization': 'Bearer ' + tokens[0]}
        manager: ScanManager = app.state.scan_manager
        index = manager.search_index
        deadline = time.monotonic() + 5
        while index.state == 'building' and time.monotonic() < deadline:
            time.sleep(0.01)
        assert index.state == 'ready'
        yield client, headers, settings, calls, app


# 验证搜索、原文预览与主动打开闭环，GET 不打开程序，也不泄露绝对路径和凭证。
def test_search_preview_and_fake_open(session):
    client, headers, settings, calls, _ = session
    response = client.post('/api/search', headers=headers, json={'root_id': 'demo', 'query': '特征值'})
    assert response.status_code == 200
    hit = response.json()['hits'][0]
    assert hit['chunks'][0]['text'] == '特征值\n<script>alert("x")</script>'
    path = '/api/files/' + hit['file_id']
    versions = {'content_rev': hit['content_rev'], 'path_rev': hit['path_rev']}
    preview = client.get(path + '/preview', headers=headers, params=versions)
    assert preview.status_code == 200 and preview.json()['chunks'] == hit['chunks']
    assert calls == []
    assert client.get(path + '/open', headers=headers).status_code == 405
    for action in ('open', 'reveal'):
        opened = client.post(path + '/open', headers=headers, json={**versions, 'action': action})
        assert opened.status_code == 200 and opened.json()['opened']
        assert calls[-1] == (settings.ROOT_PATH / '中文 空格(测试).txt', action)
    for data in (response.json(), preview.json(), opened.json()):
        serialized = json.dumps(data)
        assert str(settings.ROOT_PATH) not in serialized
        assert headers['Authorization'] not in serialized


# 验证鉴权、Host/Origin、额外参数及未来阶段字段均被拒绝；数量无固定上限。
def test_auth_and_strict_request_validation(session):
    client, headers, _, calls, _ = session
    body = {'root_id': 'demo', 'query': '特征值'}
    assert client.post('/api/search', json=body).status_code == 401
    assert client.post('/api/search', headers={**headers, 'Origin': 'https://evil.example'}, json=body).status_code == 403
    assert client.post('/api/search', headers={**headers, 'Host': 'evil.example'}, json=body).status_code == 400
    for extra in ({'path': '/etc/passwd'}, {'mode': 'hybrid'}, {'top_k': 0}, {'top_k': True},
                  {'top_k': '20'}, {'top_k': -1}, {'query': ''}, {'query': '   '}, {'query': '字' * 1001},
                  {'filters': {'category_id': 'course'}}, {'filters': {'extensions': ['.exe']}},
                  {'filters': {'modified_after': '2026-01-01'}}, {'filters': {'unknown': True}}):
        response = client.post('/api/search', headers=headers, json={**body, **extra})
        assert response.status_code == 422, (extra, response.text)
    for limit in (None, 1000000):
        assert client.post('/api/search', headers=headers, json={**body, 'top_k': limit}).status_code == 200
    assert client.post('/api/search', headers=headers, json={**body, 'root_id': 'unknown'}).status_code == 404
    assert client.get('/api/files/unknown/preview', headers=headers).status_code == 404
    assert client.post('/api/files/unknown/open', headers=headers,
                       json={'content_rev': 1, 'path_rev': 1}).status_code == 404
    assert calls == []


# 验证 unsupported 空 PDF 只能通过文件名找到，正文预览明确无内容。
def test_unsupported_filename_and_empty_preview(session):
    client, headers, _, _, _ = session
    response = client.post('/api/search', headers=headers, json={'root_id': 'demo', 'query': 'empty.pdf'})
    hit = response.json()['hits'][0]
    assert hit['status'] == 'unsupported' and hit['chunks'] == []
    assert hit['match_kind'] == 'filename_exact'
    preview = client.get('/api/files/' + hit['file_id'] + '/preview', headers=headers)
    assert preview.json()['reason'] == 'body_not_available' and preview.json()['chunks'] == []


# 验证源变化或旧版本请求拒绝预览/打开，不触发自动扫描、写库或假适配器。
def test_stale_preview_and_open_do_not_write_or_launch(session):
    client, headers, settings, calls, _ = session
    row = next(r for r in read_file_records(settings.DATA_DIR, 'demo') if r['status'] == 'ready')
    path = '/api/files/' + row['id']
    assert client.get(path + '/preview', headers=headers, params={'content_rev': 99}).status_code == 409
    assert client.post(path + '/open', headers=headers,
                       json={'content_rev': 99, 'path_rev': 1}).status_code == 409
    before = read_file_records(settings.DATA_DIR, 'demo')
    (settings.ROOT_PATH / row['relpath']).write_text('文件已经改写', encoding='utf-8')
    assert client.get(path + '/preview', headers=headers).status_code == 409
    assert client.post(path + '/open', headers=headers,
                       json={'content_rev': 1, 'path_rev': 1}).status_code == 409
    assert read_file_records(settings.DATA_DIR, 'demo') == before and calls == []


# 验证伪造路径、动作或版本被拒绝，根外链接绝不传给本机打开程序。
def test_open_rejects_paths_actions_symlinks_and_revoked_root(session):
    client, headers, settings, calls, _ = session
    row = next(r for r in read_file_records(settings.DATA_DIR, 'demo') if r['status'] == 'ready')
    path = '/api/files/' + row['id']
    valid = {'content_rev': row['content_rev'], 'path_rev': row['path_rev']}
    for extra in ({'path': '/etc/passwd'}, {'action': 'delete'}, {'content_rev': True}):
        assert client.post(path + '/open', headers=headers, json={**valid, **extra}).status_code == 422
    source = settings.ROOT_PATH / row['relpath']
    source.unlink()
    source.symlink_to(settings.DATA_DIR / 'private-secret.txt')
    assert client.post(path + '/open', headers=headers, json=valid).status_code == 409
    with database_session(settings.DATA_DIR) as db:
        db.execute('UPDATE roots SET enabled=0')
    assert client.get(path + '/preview', headers=headers).status_code == 403
    assert calls == []


# 验证 Mac 适配器以参数列表处理特殊文件名，使用固定程序、无 shell、超时和失败传播。
def test_mac_adapter_arguments_and_failures(monkeypatch):
    calls = []
    monkeypatch.setattr(platform_ops.sys, 'platform', 'darwin')
    monkeypatch.setattr(platform_ops.subprocess, 'run', lambda args, **kwargs: calls.append((args, kwargs)))
    path = Path('/example/中文 空格(测试);$(echo unsafe).txt')
    platform_ops.mac_open(path, 'reveal')
    assert calls[0][0] == ['/usr/bin/open', '-R', str(path)]
    assert calls[0][1]['shell'] is False and calls[0][1]['check'] is True and calls[0][1]['timeout'] == 10
    with pytest.raises(ValueError):
        platform_ops.mac_open(path, 'delete')


# 验证适配器失败返回固定错误码，不暴露程序异常中的个人路径。
def test_adapter_error_is_sanitized(session, monkeypatch):
    client, headers, settings, _, _ = session
    row = next(r for r in read_file_records(settings.DATA_DIR, 'demo') if r['status'] == 'ready')
    # 模拟操作系统打开失败，异常可能带路径，但响应只返回固定错误码。
    def failed(*args):
        raise subprocess.CalledProcessError(1, str(settings.ROOT_PATH))
    monkeypatch.setattr(platform_ops, 'mac_open', failed)
    response = client.post('/api/files/' + row['id'] + '/open', headers=headers,
                           json={'content_rev': 1, 'path_rev': 1})
    assert response.status_code == 502 and response.json()['detail'] == 'open_failed'
    assert str(settings.ROOT_PATH) not in response.text


# 验证切换本机授权后旧索引与 ID 不能继续提供正文。
def test_old_grant_cannot_be_used(session, tmp_path):
    _, _, settings, _, app = session
    other = tmp_path / 'other'
    other.mkdir()
    manager: ScanManager = app.state.scan_manager
    index = manager.search_index
    index.configuration = replace(settings, ROOT_PATH=other)
    response = None
    with pytest.raises(PermissionError):
        from app.schemas import SearchRequest
        response = index.search(SearchRequest(root_id='demo', query='特征值'))
    assert response is None


# 验证网页显式扫描后单 worker 自动重建搜索快照，重建不要求第二次扫描。
def test_scan_rebuilds_search_in_existing_worker(session):
    client, headers, settings, _, app = session
    (settings.ROOT_PATH / 'new.txt').write_text('新增搜索主题', encoding='utf-8')
    scan_and_wait(client, headers, app, 'rebuild')
    response = client.post('/api/search', headers=headers, json={'root_id': 'demo', 'query': '新增搜索主题'})
    assert response.json()['hits'][0]['display_name'] == 'new.txt'


# 验证合格改名后旧卡片路径版本失效，当前卡片仍能打开新路径且不改变文件身份。
def test_open_binds_path_version_after_rename(session):
    client, headers, settings, calls, app = session
    old = next(r for r in read_file_records(settings.DATA_DIR, 'demo') if r['status'] == 'ready')
    (settings.ROOT_PATH / old['relpath']).rename(settings.ROOT_PATH / 'renamed.txt')
    scan_and_wait(client, headers, app, 'rename')
    new = next(r for r in read_file_records(settings.DATA_DIR, 'demo') if r['id'] == old['id'])
    assert new['path_rev'] == old['path_rev'] + 1 and new['content_rev'] == old['content_rev']
    url = '/api/files/' + old['id'] + '/open'
    assert client.post(url, headers=headers, json={'content_rev': old['content_rev'],
                                                  'path_rev': old['path_rev']}).status_code == 409
    assert calls == []
    assert client.post(url, headers=headers, json={'content_rev': new['content_rev'],
                                                  'path_rev': new['path_rev']}).status_code == 200
    assert calls[-1][0] == settings.ROOT_PATH / 'renamed.txt'
