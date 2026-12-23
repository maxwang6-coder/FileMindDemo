from fastapi.testclient import TestClient

from app import main
from app.config import Settings
from app.db import initialize_database, read_database


# 新鲜度接口只读、须鉴权、拒绝越界根；即使无记录也不能通过 GET 新建调度状态。
def test_freshness_get_is_authorized_and_has_no_write_side_effect(tmp_path, monkeypatch):
    root = tmp_path / 'documents'
    root.mkdir()
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root, AUTO_UPDATE_ENABLED=False)
    initialize_database(settings)
    tokens = []
    monkeypatch.setattr(main, 'print_session_token', lambda token, origin: tokens.append(token))
    with TestClient(main.create_app(settings), base_url=main.ORIGIN) as client:
        headers = {'Authorization': 'Bearer ' + tokens[0]}
        assert client.get('/api/freshness/demo').status_code == 401
        assert client.get('/api/freshness/demo', headers={**headers, 'Origin': 'https://invalid.example'}).status_code == 403
        assert client.get('/api/freshness/unknown', headers=headers).status_code == 404
        response = client.get('/api/freshness/demo', headers=headers)
        assert response.status_code == 200 and response.json()['revision'] == 0
        assert str(root) not in response.text and tokens[0] not in response.text
        with read_database(settings.DATA_DIR) as db:
            assert db.execute('SELECT count(*) FROM freshness').fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM jobs').fetchone()[0] == 0
