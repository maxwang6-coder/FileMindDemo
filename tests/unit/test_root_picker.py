import subprocess
import threading
from pathlib import Path

import pytest

from app import root_grants


# 固定脚本只能调原生目录选择，不把路径或别名拼入代码；正常结束会回收进程。
def test_native_picker_uses_fixed_script_and_separate_program(monkeypatch):
    calls = []
    class Process:
        returncode = 0
        def communicate(self, timeout=None):
            return '/private/tmp/chosen folder/\n', ''
        def poll(self):
            return 0
    def popen(args, **kwargs):
        calls.append((args, kwargs))
        return Process()
    monkeypatch.setattr(root_grants.sys, 'platform', 'darwin')
    monkeypatch.setattr(root_grants.subprocess, 'Popen', popen)
    picker = root_grants.MacFolderPicker()
    assert picker.choose() == Path('/private/tmp/chosen folder')
    assert calls[0][0][0] == '/usr/bin/osascript'
    assert 'choose folder' in calls[0][0][2]
    assert 'chosen folder' not in calls[0][0][2]
    assert calls[0][1]['shell'] is False
    assert picker.process is None


# 超时只终止本选择进程并回收；不可能为测试真的等待 120 秒。
def test_native_picker_timeout_kills_and_reaps(monkeypatch):
    class Process:
        returncode = None
        reaped = False
        def communicate(self, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired('osascript', timeout)
            self.reaped = True
            return '', ''
        def poll(self):
            return self.returncode
        def kill(self):
            self.returncode = -9
    process = Process()
    monkeypatch.setattr(root_grants.sys, 'platform', 'darwin')
    monkeypatch.setattr(root_grants.subprocess, 'Popen', lambda *a, **k: process)
    picker = root_grants.MacFolderPicker()
    with pytest.raises(ValueError, match='timeout'):
        picker.choose()
    assert process.returncode == -9 and process.reaped
    assert picker.process is None


# 关闭时主动 kill 唤醒 communicate，选择线程随后回收；不会等待用户点窗口。
def test_native_picker_close_terminates_waiting_process(monkeypatch):
    entered, killed = threading.Event(), threading.Event()
    class Process:
        returncode = None
        def communicate(self, timeout=None):
            entered.set()
            assert killed.wait(3)
            return '', 'cancelled'
        def poll(self):
            return self.returncode
        def kill(self):
            self.returncode = -9
            killed.set()
    process = Process()
    monkeypatch.setattr(root_grants.sys, 'platform', 'darwin')
    monkeypatch.setattr(root_grants.subprocess, 'Popen', lambda *a, **k: process)
    picker = root_grants.MacFolderPicker()
    errors = []
    def choose():
        try:
            picker.choose()
        except ValueError as error:
            errors.append(error)
    thread = threading.Thread(target=choose)
    thread.start()
    assert entered.wait(2)
    picker.close()
    thread.join(timeout=3)
    assert not thread.is_alive() and errors and picker.process is None


# 非 Mac 明确走 CLI 提示，不尝试启动原生选择命令。
def test_picker_on_unsupported_platform_requires_cli(monkeypatch):
    monkeypatch.setattr(root_grants.sys, 'platform', 'linux')
    monkeypatch.setattr(root_grants.subprocess, 'Popen', lambda *a, **k: pytest.fail('must not run native process'))
    with pytest.raises(ValueError, match='use_cli'):
        root_grants.MacFolderPicker().choose()


# 同键不再弹窗、限频不靠 sleep；有效旧编号在另一个服务会话里也必须失效。
def test_selection_receipts_are_idempotent_rate_limited_and_session_local(tmp_path):
    from app.config import Settings
    root = tmp_path / 'documents'
    root.mkdir()
    class Picker:
        calls = 0
        def choose(self):
            self.calls += 1
            return root
        def close(self):
            pass
    settings = Settings(DATA_DIR=tmp_path / 'data', USE_SAVED_ROOTS=True)
    picker = Picker()
    first = root_grants.RootSelections(settings, picker=picker, clock=lambda: 100)
    second = root_grants.RootSelections(settings, picker=Picker(), clock=lambda: 100)
    try:
        receipt = first.start('once')
        assert first.start('once') == receipt
        first.worker.submit(lambda: None).result(timeout=3)
        assert picker.calls == 1
        assert first.get(receipt['selection_id'])['state'] == 'ready'
        with pytest.raises(root_grants.RootConflict):
            first.start('too-soon')
        with pytest.raises(root_grants.RootConflict):
            second.get(receipt['selection_id'])
        assert not (settings.DATA_DIR / 'filemind.sqlite3').exists()
    finally:
        first.close()
        second.close()
