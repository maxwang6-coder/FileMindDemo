import pytest

from app import paths


# 把测试父进程的解析工作目录映射到 tmp_path，避免单元与 API 测试使用真实项目 temp。
# CLI 子进程仍使用项目默认目录，但输入均为自生成测试资料，结束后清理自己的子目录。
@pytest.fixture
def parse_temp_dir(tmp_path, monkeypatch):
    directory = tmp_path / 'temp'
    monkeypatch.setattr(paths, 'PARSE_TEMP_DIR', directory)
    return directory
