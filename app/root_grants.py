"""本机根授权：只检查用户所选目录属性，确认后由唯一 worker 修改登记。"""

import hashlib
import json
from pathlib import Path
import secrets
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from app import paths
from app.db import (DB_NAME, database_session, get_registered_root, read_database,
                    register_root, utc_now)


class RootConflict(ValueError):
    pass


# 异常消息可能带路径，只公开明确的结构化代码，其余使用固定错误。
def management_error(error):
    message = str(error)
    return message if isinstance(error, ValueError) and re.fullmatch(r'[a-z_]{1,80}', message) else 'invalid_or_unavailable_root'


# 根管理专用摘要包含本机位置；仅鉴权管理接口使用，普通搜索不公开绝对路径。
def list_roots(configuration):
    if not (configuration.DATA_DIR / DB_NAME).is_file():
        return []
    with read_database(configuration.DATA_DIR) as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM roots ORDER BY id')]
        states = {row['root_id']: dict(row) for row in db.execute('SELECT * FROM freshness')}
        pending = {row[0] for row in db.execute("SELECT DISTINCT root_id FROM jobs WHERE state IN ('queued','running')")}
    result = []
    for row in rows:
        state = 'healthy'
        try:
            if not row['enabled']:
                state = 'disabled'
            else:
                root = paths.checked_directory(row['path'])
                info = root.stat()
                if info.st_dev != row['dev']:
                    state = 'device_changed'
                elif row['ino'] is None or info.st_ino != row['ino']:
                    state = 'identity_changed'
                else:
                    get_registered_root(configuration, row['id'])
        except FileNotFoundError:
            state = 'not_found'
        except PermissionError:
            state = 'unavailable'
        except (OSError, ValueError):
            try:
                exists = Path(row['path']).exists()
            except OSError:
                exists = True
            state = 'unavailable' if exists else 'not_found'
        freshness = states.get(row['id'], {})
        result.append({**row, 'alias': row['alias'] or row['id'], 'availability': state,
                       'paused': bool(freshness.get('paused', 0)), 'last_full': freshness.get('last_full'),
                       'error_code': freshness.get('error_code'), 'verification_pending': row['id'] in pending})
    return result


# 候选只能来自本机选择器/CLI；确认前不遍历目录、不读取文件或写入资料身份标记。
def inspect_candidate(configuration, path, *, replacing=None):
    from app.scan import _excluded
    _, root = paths.validate_data_root(configuration.DATA_DIR, Path(path))
    temporary = paths.checked_directory(paths.PARSE_TEMP_DIR, must_exist=False)
    if (root == Path('/') or root.is_relative_to('/Volumes') or root.is_relative_to('/Network')
            or any(_excluded(p) for p in (root, *root.parents) if p.name)
            or temporary.is_relative_to(root) or root.is_relative_to(temporary)
            or root.is_relative_to(configuration.DATA_DIR)):
        raise ValueError('unsafe_root')
    if (configuration.DATA_DIR / DB_NAME).is_file():
        with read_database(configuration.DATA_DIR) as db:
            for row in db.execute('SELECT id,path FROM roots'):
                if row['id'] == replacing:
                    continue
                other = Path(row['path'])
                if root.is_relative_to(other) or other.is_relative_to(root):
                    raise ValueError('overlapping_roots')
    info = root.stat()
    return {'path': str(root), 'dev': info.st_dev, 'ino': info.st_ino}


# 固定 AppleScript 仅选择文件夹；不把输入拼成脚本，超时/关闭必须终止并回收子进程。
class MacFolderPicker:
    # 只管理本次选择的子进程句柄，关闭标志阻止停机后再打开窗口。
    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.closed = False

    # 在独立交互线程运行，不占扫描 worker；stderr 只识别固定取消码，不向页面透传。
    def choose(self):
        if sys.platform != 'darwin':
            raise ValueError('native_picker_unavailable_use_cli')
        script = 'return POSIX path of (choose folder with prompt "FileMind：选择要授权的资料目录")'
        with self.lock:
            if self.closed:
                raise ValueError('picker_closed')
            self.process = process = subprocess.Popen(['/usr/bin/osascript', '-e', script],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, shell=False)
        try:
            output, error = process.communicate(timeout=120)
            if process.returncode:
                if '-128' in error:
                    return None
                raise ValueError('native_picker_failed_use_cli')
            return Path(output.rstrip('\n'))
        except subprocess.TimeoutExpired:
            raise ValueError('native_picker_timeout') from None
        finally:
            with self.lock:
                if process.poll() is None:
                    process.kill()
                process.communicate()
                self.process = None

    # 关闭先拒绝新窗口，再回收当前子进程；选择线程随后退出。
    def close(self):
        with self.lock:
            self.closed = True
            if self.process is not None and self.process.poll() is None:
                self.process.kill()


# 短期选择仅在本次服务会话内存在；POST 幂等、有限容量和时限，GET 只读取结果。
class RootSelections:
    # 会话内选择编号与回执不写入凭证或磁盘；交互线程仅用于等待用户选择。
    def __init__(self, configuration, *, picker=None, clock=time.monotonic):
        self.configuration = configuration
        self.picker = picker or MacFolderPicker()
        self.clock = clock
        self.lock = threading.Lock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='filemind-picker')
        self.items = {}
        self.receipts = {}
        self.active = None
        self.closed = False
        self.last_started = float('-inf')

    # 同一幂等键返回原窗口申请；每两秒至多一次，整个会话最多保留 64 个受限回执。
    def start(self, key, root_id=None, expected_rev=None):
        request = (root_id, expected_rev)
        with self.lock:
            if key in self.receipts:
                previous, selection_id = self.receipts[key]
                if previous != request:
                    raise RootConflict('idempotency_conflict')
                return {'selection_id': selection_id}
            if self.closed or self.active is not None or self.clock() - self.last_started < 2 or len(self.items) >= 64:
                raise RootConflict('picker_busy_or_session_limit')
            old = None
            if root_id is not None:
                old = next((r for r in list_roots(self.configuration) if r['id'] == root_id), None)
                if old is None or old['binding_rev'] != expected_rev:
                    raise RootConflict('root_binding_changed')
            selection_id = secrets.token_urlsafe(24)
            item = {'selection_id': selection_id, 'state': 'choosing', 'root_id': root_id,
                    'expected_rev': expected_rev, 'old': old, 'expires': self.clock() + 300}
            self.items[selection_id] = item
            self.receipts[key] = (request, selection_id)
            self.active = selection_id
            self.last_started = self.clock()
            self.worker.submit(self._choose, selection_id)
            return {'selection_id': selection_id}

    # 选择结果只转成目录属性快照；任何失败不改授权表，也不启动扫描。
    def _choose(self, selection_id):
        try:
            path = self.picker.choose()
            with self.lock:
                item = self.items[selection_id]
                if path is None:
                    item['state'] = 'cancelled'
                elif not self.closed:
                    item['candidate'] = inspect_candidate(self.configuration, path, replacing=item['root_id'])
                    try:
                        item['old_location_exists'] = bool(item['old'] and Path(item['old']['path']).exists())
                    except OSError:
                        item['old_location_exists'] = False
                    item['state'] = 'ready'
        except (OSError, ValueError) as error:
            with self.lock:
                self.items[selection_id].update(state='failed', error_code=management_error(error))
        finally:
            with self.lock:
                self.active = None

    # GET 不改变会话或资料，过期返回固定错误；内部确认同样使用该检查。
    def get(self, selection_id):
        with self.lock:
            item = self.items.get(selection_id)
            if item is None or self.closed or self.clock() >= item['expires']:
                raise RootConflict('selection_expired_or_unknown')
            return json.loads(json.dumps(item))

    # 页面取消已选目录后该选择不能再确认；窗口仍打开时应在系统窗口中取消。
    def cancel(self, selection_id):
        with self.lock:
            item = self.items.get(selection_id)
            if item is None or item['state'] not in ('ready', 'cancelled', 'failed'):
                raise RootConflict('selection_not_cancellable')
            item['state'] = 'cancelled'
            return {'selection_id': selection_id, 'state': 'cancelled'}

    # 确认与取消在同一短锁内争用选择；成功接单后不可再把确认误称为取消。
    def claim(self, selection_id):
        with self.lock:
            item = self.items.get(selection_id)
            if self.closed or item is None or self.clock() >= item['expires'] or item['state'] != 'ready':
                raise RootConflict('selection_expired_or_not_ready')
            item['state'] = 'confirming'
            return json.loads(json.dumps(item))

    # 未受理成功时恢复选择，网络丢回执则由持久幂等回执识别已受理操作。
    def release(self, selection_id):
        with self.lock:
            item = self.items.get(selection_id)
            if item and item['state'] == 'confirming':
                item['state'] = 'ready'

    # 停机先停交互，回收线程；不会等待用户完成整个选择超时。
    def close(self):
        with self.lock:
            self.closed = True
        self.picker.close()
        self.worker.shutdown(wait=True, cancel_futures=True)


# 持久受理管理动作，返回相同幂等回执；调用方持应用接单锁，不等待 worker 完成。
def enqueue_operation(configuration, action, payload, key):
    encoded = json.dumps({'action': action, **payload}, sort_keys=True)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    with database_session(configuration.DATA_DIR) as db:
        old = db.execute("SELECT * FROM idempotency WHERE scope='root_action' AND key=?", (key,)).fetchone()
        if old:
            if old['request_hash'] != digest:
                raise RootConflict('idempotency_conflict')
            return json.loads(old['response_json']), False
        if db.execute("SELECT count(*) FROM root_operations WHERE state IN ('queued','running')").fetchone()[0] >= 16:
            raise RootConflict('root_operation_queue_full')
        operation_id = str(uuid4())
        result = {'operation_id': operation_id}
        db.execute('INSERT INTO root_operations(id,action,root_id,state,payload_json,created_at) VALUES(?,?,?,\'queued\',?,?)',
                   (operation_id, action, payload.get('root_id'), json.dumps(payload), utc_now()))
        db.execute('INSERT INTO idempotency VALUES(?,?,?,?)', ('root_action', key, digest, json.dumps(result)))
    return result, True


# 只读管理回执保留成功/失败/中断；payload 属于内部确认资料，不直接返回网页。
def read_operation(configuration, operation_id):
    if not (configuration.DATA_DIR / DB_NAME).is_file():
        raise RootConflict('unknown_root_operation')
    with read_database(configuration.DATA_DIR) as db:
        row = db.execute('SELECT id,action,root_id,state,result_json,error_code,created_at,finished_at FROM root_operations WHERE id=?', (operation_id,)).fetchone()
    if row is None:
        raise RootConflict('unknown_root_operation')
    value = dict(row)
    value['result'] = json.loads(value.pop('result_json') or 'null')
    return value


# 一个短事务确认绑定、失效旧正文和任务、记录事件并登记核验；不在事务里读源字节。
def apply_operation(configuration, operation_id):
    from app.jobs import create_scan_job
    from app.freshness import clear_index
    with database_session(configuration.DATA_DIR) as db:
        operation = db.execute('SELECT * FROM root_operations WHERE id=?', (operation_id,)).fetchone()
        if operation is None or operation['state'] not in ('queued', 'running'):
            raise RootConflict('operation_not_pending')
        payload = json.loads(operation['payload_json'])
        if payload.get('expires_at', float('inf')) <= time.time():
            raise RootConflict('selection_expired')
        action = operation['action']
        root_id = payload.get('root_id')
        old = db.execute('SELECT * FROM roots WHERE id=?', (root_id,)).fetchone() if root_id else None
        if action != 'add' and (old is None or old['binding_rev'] != payload['expected_rev']):
            raise RootConflict('root_binding_changed')
        if action in ('add', 'rebind'):
            candidate = inspect_candidate(configuration, payload['candidate']['path'], replacing=root_id)
            if candidate != payload['candidate']:
                raise RootConflict('selected_directory_changed')
            alias = payload.get('alias', '').strip()
            if not alias or len(alias) > 80 or any(ord(c) < 32 for c in alias):
                raise ValueError('invalid_root_alias')
            if action == 'add':
                root_id = payload.get('new_root_id') or ('root_' + uuid4().hex[:12])
                register_root(db, root_id, Path(candidate['path']), configuration.DATA_DIR)
            else:
                db.execute("UPDATE jobs SET state='interrupted',error_code='root_rebound',finished_at=? WHERE root_id=? AND state IN ('queued','running')", (utc_now(), root_id))
                db.execute('DELETE FROM chunks WHERE file_id IN (SELECT id FROM files WHERE root_id=?)', (root_id,))
                # 旧版本打开/预览请求也必须失效；这是绑定变更，不声称文件发生了改名。
                db.execute("UPDATE files SET path_rev=path_rev+1,status=CASE WHEN status='missing' THEN status ELSE 'stale' END WHERE root_id=?", (root_id,))
                db.execute('UPDATE roots SET path=?,dev=?,ino=?,enabled=1,binding_rev=binding_rev+1 WHERE id=?',
                           (candidate['path'], candidate['dev'], candidate['ino'], root_id))
            db.execute("UPDATE roots SET alias=?,grant_source=?,confirmed_at=? WHERE id=?", (alias, payload.get('source', 'native_picker'), utc_now(), root_id))
            db.execute('INSERT OR IGNORE INTO freshness(root_id) VALUES(?)', (root_id,))
            db.execute('UPDATE freshness SET revision=revision+1,last_full=NULL,last_full_attempt=NULL,full_pending=0,error_code=NULL WHERE root_id=?', (root_id,))
            scan_id = create_scan_job(configuration.DATA_DIR, root_id, db=db)
            result = {'root_id': root_id, 'verification_job_id': scan_id}
        elif action == 'disable':
            db.execute('UPDATE roots SET enabled=0,binding_rev=binding_rev+1 WHERE id=?', (root_id,))
            db.execute('DELETE FROM chunks WHERE file_id IN (SELECT id FROM files WHERE root_id=?)', (root_id,))
            db.execute("UPDATE files SET status='stale',path_rev=path_rev+1 WHERE root_id=? AND status!='missing'", (root_id,))
            db.execute("UPDATE jobs SET state='interrupted',error_code='root_disabled',finished_at=? WHERE root_id=? AND state IN ('queued','running')", (utc_now(), root_id))
            result = {'root_id': root_id}
        elif action == 'clear':
            clear_index(configuration, root_id, db=db)
            result = {'root_id': root_id}
        elif action in ('pause', 'resume'):
            get_registered_root(configuration, root_id)
            db.execute('INSERT OR IGNORE INTO freshness(root_id) VALUES(?)', (root_id,))
            db.execute('UPDATE freshness SET paused=?,revision=revision+1 WHERE root_id=?', (int(action == 'pause'), root_id))
            result = {'root_id': root_id}
        else:
            raise ValueError('unknown_root_action')
        # 回执同时作为无正文授权事件；保留旧绑定供本机审计，不构建全文历史。
        payload['previous_binding'] = dict(old) if old else None
        db.execute("UPDATE root_operations SET state='succeeded',root_id=?,payload_json=?,result_json=?,finished_at=? WHERE id=?",
                   (root_id, json.dumps(payload), json.dumps(result), utc_now(), operation_id))
    return result
