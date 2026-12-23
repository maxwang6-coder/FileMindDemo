"""A4 运行期协调：计时器只唤醒，所有扫描和持久状态变化仍在唯一 worker。"""

import json
import sqlite3
import time
from uuid import uuid4
from contextlib import nullcontext

from app.db import (database_session, get_registered_root, read_database,
                    read_file_records, root_binding, utc_now)
from app import scan

RETRYABLE_ERRORS = frozenset({'parse_timeout', 'parse_worker_crashed', 'read_failed',
                             'source_changed', 'changed_during_read', 'changed_during_sampling',
                             'unsafe_or_unreadable_source', 'parse_worker_start_failed'})


# 统一把磁盘观察与登记记录转换为 D18 来源指纹，不比较 ctime。
def fingerprint(value):
    if isinstance(value, dict):
        return [value['dev'], value['ino'], value['size'], value['mtime_ns']]
    return list(scan._signature(value))


# 只读取得根的新鲜度，GET 不创建记录、触发扫描或更新调度时间。
def read_freshness(configuration, root_id, *, search_index=None):
    get_registered_root(configuration, root_id)
    with read_database(configuration.DATA_DIR) as db:
        # 同一次读取取得状态、文件版本和索引来源，避免拼接不同事务时刻的数据。
        db.execute('BEGIN')
        row = db.execute('SELECT * FROM freshness WHERE root_id=?', (root_id,)).fetchone()
        files = [dict(item) for item in db.execute('''SELECT f.id AS file_id,f.status,f.content_rev,f.path_rev,
            (SELECT j.state FROM jobs j WHERE j.root_id=f.root_id AND j.relpath=f.relpath AND j.kind='file'
             ORDER BY j.rowid DESC LIMIT 1) AS work_state,
            (SELECT MAX(c.indexed_at) FROM chunks c WHERE c.file_id=f.id AND c.content_rev=f.content_rev) AS indexed_at
            FROM files f WHERE f.root_id=?''', (root_id,))]
        pending = db.execute("SELECT 1 FROM jobs WHERE root_id=? AND state IN ('queued','running') LIMIT 1", (root_id,)).fetchone()
        from app.parse import PARSER_VERSION
        versions = tuple(tuple(item) for item in db.execute('''SELECT c.id,c.indexed_at,c.parser_version
            FROM chunks c JOIN files f ON f.id=c.file_id WHERE f.root_id=? AND f.status='ready'
            AND c.content_rev=f.content_rev AND c.parser_version=? ORDER BY c.file_id,c.seq''',
            (root_id, PARSER_VERSION)))
        tasks = [dict(item) for item in db.execute("""SELECT id,relpath,state,attempts,error_code,due_at
            FROM jobs WHERE root_id=? AND kind='file' AND state IN ('queued','running','failed','interrupted')
            AND rowid IN (SELECT MAX(rowid) FROM jobs WHERE root_id=? AND kind='file' GROUP BY relpath)
            ORDER BY created_at DESC LIMIT 500""", (root_id, root_id))]
    index_ready = search_index is not None and search_index.matches_source(root_id, versions)
    # 终止重试的失败不是“仍在变化”；单独报告问题，不让正常资料永远显示更新中。
    updating = bool(pending or any(item['status'] in ('discovered', 'parsing', 'stale', 'moving')
                                  and item['work_state'] not in ('failed', 'interrupted') for item in files)
                    or (search_index is not None and search_index.state_for(root_id) == 'building'))
    has_issues = bool((row and row['error_code']) or any(
        item['status'] in ('failed', 'unstable', 'unavailable', 'unsupported')
        or (item['status'] in ('stale', 'discovered') and item['work_state'] in ('failed', 'interrupted'))
        for item in files))
    settled = (not pending and not (row and row['error_code'])
               and all(item['status'] in ('ready', 'missing', 'unsupported') for item in files))
    return {**(dict(row) if row else {'root_id': root_id, 'paused': 0, 'revision': 0,
             'last_light': None, 'last_full': None, 'error_code': None}),
            'automatic': configuration.AUTO_UPDATE_ENABLED,
            'light_seconds': configuration.LIGHT_SCAN_SECONDS,
            'full_seconds': configuration.FULL_VERIFY_SECONDS, 'tasks': tasks,
            'files': files, 'binding_rev': root_binding(configuration.DATA_DIR, root_id)[-1],
            'index_ready': index_ready, 'settled': bool(settled and index_ready),
            'updating': updating, 'has_issues': has_issues}


class FreshnessCoordinator:
    # 时钟可注入；持久到期时间采用墙上 UTC 时间，包含休眠时间且重启后不会归零。
    def __init__(self, manager, *, clock=time.time, steady_clock=None):
        self.manager = manager
        self.configuration = manager.configuration
        self.clock = clock
        self.steady_clock = steady_clock or (time.monotonic if clock is time.time else clock)
        self.next_light = clock() + self.configuration.LIGHT_SCAN_SECONDS
        self.in_cycle = False

    # 从启用根中重新核对本机授权；数据库登记本身不授予扫描权限。
    def roots(self):
        with read_database(self.configuration.DATA_DIR) as db:
            ids = [row['id'] for row in db.execute('SELECT id FROM roots WHERE enabled=1')]
        for root_id in ids:
            try:
                get_registered_root(self.configuration, root_id)
            except (OSError, ValueError):
                continue
            yield root_id

    # 取得调度状态；调用方位于 worker 并持有应用变更锁。
    def state(self, root_id):
        with database_session(self.configuration.DATA_DIR) as db:
            db.execute('INSERT OR IGNORE INTO freshness(root_id) VALUES(?)', (root_id,))
            return dict(db.execute('SELECT * FROM freshness WHERE root_id=?', (root_id,)).fetchone())

    # 每个 tick 最多处理一个到期文件，等待采样/退避用 due_at，不睡住执行 worker。
    def cycle(self, *, exclude_root=''):
        if self.in_cycle:
            return
        self.in_cycle = True
        try:
            now = self.clock()
            if now >= self.next_light:
                self.next_light = now + self.configuration.LIGHT_SCAN_SECONDS
                for root_id in self.roots():
                    state = self.state(root_id)
                    if state['paused']:
                        continue
                    due = state['last_full_attempt'] is None or now - state['last_full_attempt'] >= self.configuration.FULL_VERIFY_SECONDS
                    try:
                        self.discover(root_id, full=due)
                    except (OSError, ValueError, RuntimeError):
                        with database_session(self.configuration.DATA_DIR) as db:
                            db.execute("UPDATE freshness SET error_code='coordination_failed',revision=revision+1 WHERE root_id=?", (root_id,))
            with read_database(self.configuration.DATA_DIR) as db:
                task = db.execute("""SELECT j.* FROM jobs j JOIN freshness f ON f.root_id=j.root_id
                    WHERE j.kind='file' AND j.state='queued' AND j.due_at<=? AND f.paused=0 AND j.root_id!=?
                    ORDER BY j.due_at,j.created_at LIMIT 1""", (now, exclude_root)).fetchone()
            if task is not None:
                self.process(dict(task))
        finally:
            self.in_cycle = False

    # 扫描长任务的安全点只协调元数据，不递归解析；最多等当前单个解析进程结束。
    def checkpoint(self):
        now = self.clock()
        if self.manager._closing or now < self.next_light or not self.configuration.AUTO_UPDATE_ENABLED:
            return
        self.next_light = now + self.configuration.LIGHT_SCAN_SECONDS
        for root_id in self.roots():
            if not self.state(root_id)['paused']:
                self.discover(root_id)

    # 手动完整扫描也必须有相隔指定时长的一致采样；不稳定项留给文件级协调。
    def sample_matches(self, root_id, item):
        with read_database(self.configuration.DATA_DIR) as db:
            row = db.execute("SELECT payload_json FROM jobs WHERE root_id=? AND relpath=? AND kind='file' ORDER BY rowid DESC LIMIT 1",
                             (root_id, item.relpath)).fetchone()
        if row is None:
            return False
        payload = json.loads(row['payload_json'])
        return (payload['sample'] == fingerprint(item)
                and self.steady_clock() - payload['sampled_tick'] >= self.configuration.STABLE_SAMPLE_SECONDS)

    # 完整枚举后先提交失效与文件待办；本阶段不读全文、不算哈希。
    def discover(self, root_id, *, full=False, manual=False):
        root = get_registered_root(self.configuration, root_id)
        binding = root_binding(self.configuration.DATA_DIR, root_id)
        candidates, directories, _, errors = scan._enumerate_scan_scope(self.configuration, root)
        previous = read_file_records(self.configuration.DATA_DIR, root_id)
        by_path = {row['relpath']: row for row in previous if row['status'] != 'missing'}
        observed = {item.relpath: item for item in candidates}
        now = self.clock()
        changed = False
        get_registered_root(self.configuration, root_id)
        with database_session(self.configuration.DATA_DIR) as db:
            latest_binding = db.execute('SELECT path,dev,ino,enabled,binding_rev FROM roots WHERE id=?', (root_id,)).fetchone()
            if latest_binding is None or tuple(latest_binding) != binding:
                raise RuntimeError('Root binding changed during discovery')
            db.execute('INSERT OR IGNORE INTO freshness(root_id) VALUES(?)', (root_id,))
            if full:
                db.execute('UPDATE freshness SET last_full_attempt=?,full_pending=1 WHERE root_id=?', (now, root_id))
            if manual:
                db.execute('UPDATE freshness SET paused=0 WHERE root_id=?', (root_id,))
            # 1. 先登记任务，再置 stale；当前版本块暂留但所有证据入口都要求 ready。
            for item in candidates:
                old = by_path.get(item.relpath)
                different = old is not None and fingerprint(old) != fingerprint(item)
                # 元数据未变的已结束处理不因启动重新开启预算；手动/每日校验可显式重试。
                if not (full or manual) and not different and old is not None and old['status'] in ('ready', 'failed', 'unsupported', 'unstable'):
                    continue
                active = db.execute("SELECT * FROM jobs WHERE root_id=? AND relpath=? AND kind='file' AND state IN ('queued','running')",
                                    (root_id, item.relpath)).fetchone()
                payload = {'sample': fingerprint(item), 'sampled_at': now,
                           'sampled_tick': self.steady_clock(), 'samples': 0}
                if active is not None:
                    saved = json.loads(active['payload_json'])
                    if saved['sample'] != payload['sample']:
                        db.execute("UPDATE jobs SET payload_json=?,due_at=?,attempts=0 WHERE id=?",
                                   (json.dumps(payload), now + self.configuration.STABLE_SAMPLE_SECONDS, active['id']))
                    continue
                latest = db.execute("SELECT * FROM jobs WHERE root_id=? AND relpath=? AND kind='file' ORDER BY rowid DESC LIMIT 1",
                                    (root_id, item.relpath)).fetchone()
                if latest is not None and latest['binding_rev'] == binding[-1] and not (full or manual):
                    saved = json.loads(latest['payload_json'])
                    if saved['sample'] == payload['sample'] and latest['state'] in ('failed', 'interrupted'):
                        continue
                db.execute("""INSERT INTO jobs(id,kind,root_id,relpath,state,created_at,payload_json,due_at)
                    VALUES(?,'file',?,?,'queued',?,?,?)""",
                           (str(uuid4()), root_id, item.relpath, utc_now(), json.dumps(payload),
                            now + self.configuration.STABLE_SAMPLE_SECONDS))
                db.execute('UPDATE jobs SET binding_rev=(SELECT binding_rev FROM roots WHERE id=?) WHERE root_id=? AND binding_rev IS NULL', (root_id, root_id))
                if old is not None and old['status'] != 'stale':
                    db.execute("UPDATE files SET status='stale' WHERE id=?", (old['id'],))
                    changed = True
            # 2. 新路径尚待哈希时保留可能的改名身份；只有哈希确认后才继承 UUID。
            for path, old in by_path.items():
                if path in observed:
                    continue
                absent = scan._absent_in_complete_scope(path, directories) and scan._path_is_missing(root, path)
                possible_rename = any((item.st_dev, item.st_ino) == (old['dev'], old['ino'])
                                      for item in candidates if item.relpath not in by_path)
                status = 'stale' if absent and possible_rename else 'missing' if absent else 'unavailable'
                if old['status'] != status:
                    db.execute('UPDATE files SET status=? WHERE id=?', (status, old['id']))
                    changed = True
                if status in ('missing', 'unavailable'):
                    db.execute('DELETE FROM chunks WHERE file_id=?', (old['id'],))
            db.execute('UPDATE freshness SET last_light=?,revision=revision+?,error_code=? WHERE root_id=?',
                       (utc_now(), int(changed), 'partial_coordination' if errors else None, root_id))
        # 失效由数据库状态立即生效，旧快照只含块 ID；等新内容提交后才重建数值索引。
        self.finish_full(root_id)

    # 二次采样后仅处理当前文件；其他文件的稳定采样或退避不会阻止它执行。
    def process(self, task):
        with read_database(self.configuration.DATA_DIR) as db:
            latest = db.execute("SELECT * FROM jobs WHERE id=? AND state='queued'", (task['id'],)).fetchone()
        if latest is None:
            return
        task = dict(latest)
        if task['binding_rev'] != root_binding(self.configuration.DATA_DIR, task['root_id'])[-1]:
            with database_session(self.configuration.DATA_DIR) as db:
                db.execute("UPDATE jobs SET state='interrupted',error_code='root_rebound',finished_at=? WHERE id=? AND state='queued'", (utc_now(), task['id']))
            return
        root_id, path = task['root_id'], task['relpath']
        payload = json.loads(task['payload_json'])
        now = self.clock()
        started = False
        try:
            root = get_registered_root(self.configuration, root_id)
            with scan._open_hash_source(root, path) as stream:
                import os
                current = scan._metadata(path, os.fstat(stream.fileno()))
            if fingerprint(current) != payload['sample']:
                payload.update(sample=fingerprint(current), sampled_at=now,
                               sampled_tick=self.steady_clock(), samples=payload['samples'] + 1)
                if payload['samples'] >= 3:
                    self.fail(task, payload, 'unstable', retry=False)
                else:
                    with database_session(self.configuration.DATA_DIR) as db:
                        db.execute('UPDATE jobs SET payload_json=?,due_at=? WHERE id=?',
                                   (json.dumps(payload), now + self.configuration.STABLE_SAMPLE_SECONDS, task['id']))
                return
            # 单调时钟再次确认采样间隔，墙上时间前跳不能提前放行。
            if self.steady_clock() - payload['sampled_tick'] < self.configuration.STABLE_SAMPLE_SECONDS:
                with database_session(self.configuration.DATA_DIR) as db:
                    db.execute('UPDATE jobs SET due_at=? WHERE id=?',
                               (now + self.configuration.STABLE_SAMPLE_SECONDS, task['id']))
                return
            with database_session(self.configuration.DATA_DIR) as db:
                db.execute("UPDATE jobs SET state='running',attempts=attempts+1,started_at=? WHERE id=? AND state='queued'",
                           (utc_now(), task['id']))
            task['attempts'] += 1
            started = True
            before = read_file_records(self.configuration.DATA_DIR, root_id)
            report = scan.scan_root(self.configuration, root_id, acquire_process_lock=False,
                                    verify_content=True, target_paths={path},
                                    sample_guard=lambda item: self.sample_matches(root_id, item),
                                    expected_binding_rev=task['binding_rev'])
            errors = [item['error_code'] for item in report['errors'] if item['relpath'] == path]
            if errors:
                code = errors[0]
                self.fail(task, payload, code, retry=code in RETRYABLE_ERRORS)
            else:
                with database_session(self.configuration.DATA_DIR) as db:
                    db.execute("UPDATE jobs SET state='succeeded',finished_at=?,error_code=NULL WHERE id=?", (utc_now(), task['id']))
                    db.execute('UPDATE freshness SET revision=revision+1 WHERE root_id=?', (root_id,))
                if read_file_records(self.configuration.DATA_DIR, root_id) != before or report['counts'].get('parsed'):
                    self.manager._rebuild_search()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            if not started:
                task['attempts'] += 1
                with database_session(self.configuration.DATA_DIR) as db:
                    db.execute('UPDATE jobs SET attempts=? WHERE id=?', (task['attempts'], task['id']))
            self.fail(task, payload, 'root_not_authorized' if isinstance(error, PermissionError)
                      else 'scan_state_changed', retry=not isinstance(error, (PermissionError, ValueError)))
        finally:
            self.finish_full(root_id)

    # 首次外加最多两次指数退避，失败预算保存在 jobs，不被普通轻扫重置。
    def fail(self, task, payload, code, *, retry):
        again = retry and task['attempts'] < 3
        with database_session(self.configuration.DATA_DIR) as db:
            db.execute('UPDATE jobs SET state=?,error_code=?,finished_at=?,due_at=?,payload_json=? WHERE id=?',
                       ('queued' if again else 'failed', code, None if again else utc_now(),
                        self.clock() + 2 ** max(task['attempts'], 1), json.dumps(payload), task['id']))
            if not again:
                db.execute("UPDATE files SET status=CASE WHEN status='unsupported' THEN status ELSE ? END WHERE root_id=? AND relpath=? AND status!='missing'",
                           ('unstable' if code == 'unstable' else 'failed', task['root_id'], task['relpath']))
                db.execute('DELETE FROM chunks WHERE file_id IN (SELECT id FROM files WHERE root_id=? AND relpath=?)',
                           (task['root_id'], task['relpath']))
            db.execute('UPDATE freshness SET revision=revision+1 WHERE root_id=?', (task['root_id'],))

    # 仅整个根当前都完成且无范围/文件错误时记完整校验成功；失败仍保留尝试时间。
    def finish_full(self, root_id):
        with database_session(self.configuration.DATA_DIR) as db:
            state = db.execute('SELECT * FROM freshness WHERE root_id=?', (root_id,)).fetchone()
            if state is None or not state['full_pending']:
                return
            pending = db.execute("SELECT 1 FROM jobs WHERE root_id=? AND kind='file' AND state IN ('queued','running') LIMIT 1", (root_id,)).fetchone()
            if pending:
                return
            bad = db.execute("SELECT 1 FROM files WHERE root_id=? AND status NOT IN ('ready','missing') LIMIT 1", (root_id,)).fetchone()
            if not bad and not state['error_code']:
                db.execute('UPDATE freshness SET last_full=?,full_pending=0 WHERE root_id=?', (utc_now(), root_id))
            else:
                db.execute("UPDATE freshness SET full_pending=0,error_code='partial_verification' WHERE root_id=?", (root_id,))


# 清理仅删除派生正文与诊断，保留文件身份/任务审计；暂停自动更新防止立即重新建立。
# 调用方必须持进程锁及应用变更锁，服务通过同一 worker 排队执行。
def clear_index(configuration, root_id, *, db=None):
    get_registered_root(configuration, root_id)
    with (database_session(configuration.DATA_DIR) if db is None else nullcontext(db)) as db:
        db.execute('INSERT OR IGNORE INTO freshness(root_id) VALUES(?)', (root_id,))
        db.execute("UPDATE freshness SET paused=1,revision=revision+1,last_full=NULL,full_pending=0 WHERE root_id=?", (root_id,))
        db.execute("UPDATE jobs SET state='interrupted',error_code='index_cleared',finished_at=? WHERE root_id=? AND state IN ('queued','running')", (utc_now(), root_id))
        db.execute('DELETE FROM chunks WHERE file_id IN (SELECT id FROM files WHERE root_id=?)', (root_id,))
        db.execute('DELETE FROM parse_attempts WHERE file_id IN (SELECT id FROM files WHERE root_id=?)', (root_id,))
        db.execute("UPDATE files SET status='discovered' WHERE root_id=? AND status!='missing'", (root_id,))
