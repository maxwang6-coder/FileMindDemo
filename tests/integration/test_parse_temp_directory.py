from pathlib import Path

import pytest

from app import parse, paths, scan
from app.config import Settings
from app.db import initialize_database
from app.parse import ParseLimits


# 准备临时资料和独立数据库，供验证快照位置与工作目录失败边界。
@pytest.fixture
def source(tmp_path):
    root = tmp_path / 'documents'
    root.mkdir()
    path = root / 'notes.txt'
    path.write_bytes(b'controlled snapshot')
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root)
    initialize_database(settings, root_id='demo')
    observation = scan.collect_file_hashes(settings, 'demo').files[0]
    return settings, observation


# 验证默认路径确实固定在项目根 temp，而不是随 DATA_DIR 或工作目录变化。
def test_default_parse_temp_directory_is_project_root_temp():
    assert paths.PARSE_TEMP_DIR == Path(paths.__file__).resolve().parent.parent / 'temp'


# 验证源副本和解析结果都在独立 temp 下，正常结束清理自己的子目录且不动其他文件。
def test_snapshot_and_result_use_separate_temp_and_cleanup(source, tmp_path, monkeypatch):
    settings, observation = source
    temp_dir = tmp_path / 'temp'
    temp_dir.mkdir()
    sentinel = temp_dir / 'keep.txt'
    sentinel.write_bytes(b'keep unrelated file')
    monkeypatch.setattr(paths, 'PARSE_TEMP_DIR', temp_dir)
    original = parse.parse_snapshot
    observed = []
    # 在真实子进程启动前核对源副本位置与内容，随后复用实际解析与结果文件流程。
    def inspect_snapshot(snapshot, limits, **kwargs):
        assert snapshot.parent.parent == temp_dir
        assert not snapshot.is_relative_to(settings.DATA_DIR)
        assert snapshot.read_bytes() == b'controlled snapshot'
        observed.append(snapshot)
        return original(snapshot, limits, **kwargs)
    monkeypatch.setattr(parse, 'parse_snapshot', inspect_snapshot)
    result = parse.parse_file(settings, 'demo', observation, limits=ParseLimits())
    assert result.status == 'ready' and len(observed) == 1
    assert not observed[0].parent.exists()
    assert list(temp_dir.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b'keep unrelated file'
    assert list(settings.DATA_DIR.glob('parse-*')) == []


# 验证解析超时后同样清理 temp 中的副本与结果，不在 DATA_DIR 留下副本。
def test_parse_timeout_cleans_separate_work_directory(source, tmp_path, monkeypatch):
    settings, observation = source
    temp_dir = tmp_path / 'temp'
    monkeypatch.setattr(paths, 'PARSE_TEMP_DIR', temp_dir)
    result = parse.parse_file(settings, 'demo', observation, limits=ParseLimits(), timeout=0.001)
    assert result.error_code == 'parse_timeout'
    assert list(temp_dir.iterdir()) == []
    assert list(settings.DATA_DIR.glob('parse-*')) == []


# 验证 temp 或祖先是符号链接时拒绝写入，不把副本落到链接指向的位置。
@pytest.mark.parametrize('linked_ancestor', [False, True])
def test_symlink_temp_is_rejected_before_writing(source, tmp_path, monkeypatch, linked_ancestor):
    settings, observation = source
    outside = tmp_path / 'outside'
    outside.mkdir()
    link = tmp_path / 'linked'
    link.symlink_to(outside, target_is_directory=True)
    temp_dir = link / 'temp' if linked_ancestor else link
    monkeypatch.setattr(paths, 'PARSE_TEMP_DIR', temp_dir)
    with pytest.raises(ValueError, match='symbolic link'):
        parse.parse_file(settings, 'demo', observation, limits=ParseLimits())
    assert list(outside.iterdir()) == []


# 验证 temp 若位于授权资料内，解析在创建目录前失败，避免向源资料写入副本。
def test_temp_inside_authorized_root_is_rejected(source, monkeypatch):
    settings, observation = source
    temp_dir = settings.ROOT_PATH / 'temp'
    monkeypatch.setattr(paths, 'PARSE_TEMP_DIR', temp_dir)
    with pytest.raises(ValueError, match='outside ROOT_PATH'):
        parse.parse_file(settings, 'demo', observation, limits=ParseLimits())
    assert not temp_dir.exists()


# 验证扫描和安全打开都排除准确的应用 temp，其他同名资料目录仍可正常扫描。
def test_application_temp_is_excluded_without_hiding_other_temp_folders(tmp_path, monkeypatch):
    root = tmp_path / 'documents'
    root.mkdir()
    app_temp = root / 'application-temp'
    app_temp.mkdir()
    (app_temp / 'secret.txt').write_bytes(b'must not index')
    ordinary = root / 'temp'
    ordinary.mkdir()
    (ordinary / 'notes.txt').write_bytes(b'ordinary user document')
    monkeypatch.setattr(paths, 'PARSE_TEMP_DIR', app_temp)
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root)
    initialize_database(settings, root_id='demo')
    report = scan.collect_file_hashes(settings, 'demo')
    assert [item.relpath for item in report.files] == ['temp/notes.txt']
    assert app_temp not in list(scan.iter_scan_directories(root))
    with pytest.raises(PermissionError, match='Excluded'):
        with scan._open_hash_source(root, 'application-temp/secret.txt'):
            pytest.fail('Application temp must not be opened as source material')
