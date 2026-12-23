"""持久扫描报告与容量受限的单线程后台任务管理。"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading
import time
from uuid import uuid4

from app.config import Settings
from app.db import database_session, get_registered_root, read_database, utc_now


# 分配扫描编号并写入等待任务，可复用调用方的数据库事务。
def create_scan_job(data_dir, root_id, *, db=None):
    scan_id = str(uuid4())
    # 在给定数据库连接中登记这次等待扫描的根目录与创建时间。
    def insert(connection):
        connection.execute('INSERT INTO jobs(id,root_id,state,created_at,binding_rev) VALUES(?,?,?,?,(SELECT binding_rev FROM roots WHERE id=?))',
                           (scan_id, root_id, 'queued', utc_now(), root_id))
    if db is not None:
        insert(db)
    else:
        with database_session(data_dir) as connection:
            insert(connection)
    return scan_id


# 把等待任务切换为运行中，记录开始时间和尝试次数。
def start_scan_job(data_dir, scan_id):
    with database_session(data_dir) as db:
        cursor = db.execute("UPDATE jobs SET state='running',attempts=attempts+1,started_at=? WHERE id=? AND state='queued' AND binding_rev=(SELECT binding_rev FROM roots WHERE roots.id=jobs.root_id)",
                            (utc_now(), scan_id))
        if cursor.rowcount != 1:
            raise RuntimeError('Scan job is not queued')


# 保存实际正在执行的阶段供 GET 轮询读取，不伪造百分比或文件级就绪状态。
def set_scan_phase(data_dir, scan_id, phase):
    if phase not in ('hashing', 'parsing', 'committing'):
        raise ValueError('Unknown scan phase')
    with database_session(data_dir) as db:
        db.execute("UPDATE jobs SET phase=? WHERE id=? AND state='running'", (phase, scan_id))


# 在文件更新所在事务中保存最终报告、结束时间和任务完成状态。
def save_scan_result(db, scan_id, report):
    row = db.execute('SELECT started_at FROM jobs WHERE id=?', (scan_id,)).fetchone()
    report['started_at'] = row['started_at']
    report['finished_at'] = utc_now()
    code = None if report['complete'] else 'partial_scan'
    db.execute("UPDATE jobs SET state='succeeded',finished_at=?,error_code=?,result_json=? WHERE id=?",
               (report['finished_at'], code, json.dumps(report, ensure_ascii=False), scan_id))


# 为未结束任务保存失败状态与错误回执，不覆盖已经完成的结果。
def fail_scan_job(data_dir, scan_id, code):
    with database_session(data_dir) as db:
        # 终态任务直接返回，不重复构造失败报告；UPDATE 仍保留状态条件，防止覆盖已有结果。
        row = db.execute("SELECT root_id,started_at FROM jobs WHERE id=? AND state IN ('queued','running')",
                         (scan_id,)).fetchone()
        if row is None:
            return
        finished = utc_now()
        result = {'mode': 'root_scan', 'scan_id': scan_id, 'root_id': row['root_id'],
                  'complete': False, 'applied': False, 'counts': {}, 'file_count': None,
                  'skipped': {}, 'errors': [{'relpath': '', 'error_code': code}],
                  'started_at': row['started_at'], 'finished_at': finished}
        db.execute("UPDATE jobs SET state='failed',error_code=?,finished_at=?,result_json=? WHERE id=? AND state IN ('queued','running')",
                   (code, finished, json.dumps(result), scan_id))


# 按编号读取任务，并将保存的报告 JSON 转为可返回前端的结构。
def read_job(data_dir, scan_id):
    with read_database(data_dir) as db:
        row = db.execute('SELECT * FROM jobs WHERE id=?', (scan_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    raw_result = result.pop('result_json')
    result['result'] = json.loads(raw_result) if raw_result else None
    result['progress'] = 'finished' if result['state'] in ('succeeded', 'failed', 'interrupted') else result['phase']
    return result


# 查找指定根最近创建的任务，并读取其状态和报告。
def latest_job(data_dir, root_id):
    with read_database(data_dir) as db:
        row = db.execute("SELECT id FROM jobs WHERE root_id=? AND kind='scan' ORDER BY created_at DESC LIMIT 1", (root_id,)).fetchone()
    return read_job(data_dir, row['id']) if row else None


class ScanConflict(Exception):
    pass


class ScanQueueFull(Exception):
    pass

# 负责安排扫描，把实际遍历文件和计算哈希和更新清单工作交给scan_root()
class ScanManager:
    # 准备单工作线程、接单锁和变更锁，并将重启遗留任务标为中断。
    def __init__(self, configuration: Settings):
        from app.search import SearchIndex
        self.configuration = configuration
        self.search_index: SearchIndex = SearchIndex(configuration)
        self.change_lock = threading.Lock()
        self._submission_lock = threading.Lock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='filemind-scan')
        self._pending = set()
        self._closing = False
        self._maintenance_pending = False
        self._stop = threading.Event()
        with database_session(configuration.DATA_DIR) as db:
            # 遗留等待或运行任务统一标中断，不能把数据库旧状态当成仍有线程执行。
            db.execute("UPDATE jobs SET state='interrupted',error_code='service_restarted',finished_at=? WHERE state IN ('queued','running')",
                       (utc_now(),))
            db.execute("UPDATE root_operations SET state='interrupted',error_code='service_restarted',finished_at=? WHERE state IN ('queued','running')", (utc_now(),))
        from app.freshness import FreshnessCoordinator
        self.freshness = FreshnessCoordinator(self)
        self._timer = None
        # 管理器已准备完整后接单；首次轻扫与索引构建在同一 worker 中有序执行。
        self._worker.submit(self._initialize_search)
        if configuration.AUTO_UPDATE_ENABLED:
            self._timer = threading.Thread(target=self._schedule, name='filemind-clock', daemon=True)
            self._timer.start()

    # 启动先观察当前磁盘并使旧正文失效，再构建快照；采样/正文处理仍由后续待办完成。
    def _initialize_search(self):
        with self.change_lock:
            if self.configuration.AUTO_UPDATE_ENABLED:
                for root_id in self.freshness.roots():
                    if self.freshness.state(root_id)['paused']:
                        continue
                    try:
                        self.freshness.discover(root_id)
                    except (OSError, ValueError, RuntimeError):
                        # 单根枚举失败不阻止索引启动，错误供页面读取，不能标成整根删除。
                        with database_session(self.configuration.DATA_DIR) as db:
                            db.execute("UPDATE freshness SET error_code='coordination_failed',revision=revision+1 WHERE root_id=?", (root_id,))
                self.freshness.next_light = self.freshness.clock() + self.configuration.LIGHT_SCAN_SECONDS
            self._rebuild_search()

    # 计时线程只提交一次唤醒，不扫描、不接触数据库；墙上时钟跨过休眠后立刻到期。
    def _schedule(self):
        while not self._stop.wait(0.25):
            with self._submission_lock:
                if self._closing or self._maintenance_pending:
                    continue
                self._maintenance_pending = True
                self._worker.submit(self._maintain)

    # 唯一 worker 串行运行轻扫及一个到期文件；采样和退避均以到期时间等待。
    def _maintain(self):
        try:
            with self.change_lock:
                self.freshness.cycle()
        finally:
            with self._submission_lock:
                self._maintenance_pending = False

    # 只为当前本机授权且启用的根构建快照；失败不覆盖已经提交的扫描报告。
    def _rebuild_search(self) -> None:
        try:
            with read_database(self.configuration.DATA_DIR) as db:
                roots = [row['id'] for row in db.execute('SELECT id FROM roots WHERE enabled=1')]
            for root_id in roots:
                try:
                    get_registered_root(self.configuration, root_id)
                except (OSError, ValueError):
                    continue
                self.search_index.rebuild(root_id)
        except Exception:
            # 查询明确报告索引不可用/旧快照状态，不伪造扫描或后台成功。
            self.search_index.state = 'failed'

    # 校验授权与幂等申请，限制并发受理后创建任务并交给后台线程。
    def submit(self, root_id: str, verify_content: bool, key: str) -> dict:
        # 1. 校验本机根授权，将请求参数规范化后计算摘要，用于判断同一申请是否换了内容。
        get_registered_root(self.configuration, root_id)
        payload = json.dumps({'root_id': root_id, 'verify_content': verify_content}, sort_keys=True)
        request_hash = hashlib.sha256(payload.encode()).hexdigest()
        with self._submission_lock:
            if self._closing:
                raise ScanQueueFull('Service is stopping')
            # 2. 接单检查与登记必须串行，避免两个请求同时认为当前没有扫描任务。
            with database_session(self.configuration.DATA_DIR) as db:
                # 3. 优先查幂等回执：同键同参数直接返回原任务编号，同键异参数拒绝。
                previous = db.execute("SELECT request_hash,response_json FROM idempotency WHERE scope='scan' AND key=?", (key,)).fetchone()
                if previous:
                    if previous['request_hash'] != request_hash:
                        raise ScanConflict('Idempotency key reused with different input')
                    return json.loads(previous['response_json'])
                # 重复申请已优先返回原回执；只有真正的新申请才需要检查当前受理容量。
                if self._pending:
                    raise ScanQueueFull('A scan is already queued or running')
                # 4. 空闲时新建等待任务；任务登记与申请回执在同一个事务中保存。
                scan_id = create_scan_job(self.configuration.DATA_DIR, root_id, db=db)
                response = {'job_id': scan_id}
                db.execute('INSERT INTO idempotency(scope,key,request_hash,response_json) VALUES(?,?,?,?)',
                           ('scan', key, request_hash, json.dumps(response)))
            self._pending.add(scan_id)
            try:
                # 5. 占用受理容量后交给单后台线程，不等待扫描完成即可返回 202 所需的任务编号。
                self._worker.submit(self._run, scan_id, root_id, verify_content)
            except RuntimeError:
                # 6. 若线程池无法接单，释放容量并保存失败，不能留下永远等待的任务。
                self._pending.discard(scan_id)
                fail_scan_job(self.configuration.DATA_DIR, scan_id, 'worker_unavailable')
                raise
            return response

    # 持应用变更锁执行扫描，记录异常并在结束时释放任务受理容量。
    def _run(self, scan_id: str, root_id: str, verify_content: bool, *, resume_auto=True) -> None:
        from app.scan import scan_root
        try:
            # 1. 进入实际扫描前取得共享变更锁，后续执行器也须使用同一个锁对象。
            with self.change_lock:
                from app.db import root_binding
                with read_database(self.configuration.DATA_DIR) as db:
                    accepted = db.execute('SELECT state,binding_rev FROM jobs WHERE id=?', (scan_id,)).fetchone()
                if accepted is None or accepted['state'] != 'queued' or accepted['binding_rev'] != root_binding(self.configuration.DATA_DIR, root_id)[-1]:
                    return
                # 服务生命周期已经持有数据目录进程锁；工作线程只需持应用变更锁。
                # 手动刷新先失效并取得第一次采样，协作等待期间仍可处理其他到期文件。
                if verify_content:
                    self.freshness.discover(root_id, full=True, manual=resume_auto)
                    deadline = time.monotonic() + self.configuration.STABLE_SAMPLE_SECONDS
                    while time.monotonic() < deadline:
                        if self.configuration.AUTO_UPDATE_ENABLED:
                            self.freshness.cycle(exclude_root=root_id)
                        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
                    with database_session(self.configuration.DATA_DIR) as db:
                        db.execute("UPDATE jobs SET attempts=1 WHERE root_id=? AND kind='file' AND state='queued'", (root_id,))
                report = scan_root(self.configuration, root_id, scan_id=scan_id, acquire_process_lock=False,
                                   verify_content=verify_content, checkpoint=self.freshness.checkpoint,
                                   sample_guard=(lambda item: self.freshness.sample_matches(root_id, item)) if verify_content else None)
                with database_session(self.configuration.DATA_DIR) as db:
                    db.execute("""UPDATE jobs SET state='succeeded',finished_at=? WHERE root_id=? AND kind='file'
                        AND state='queued' AND relpath IN (SELECT relpath FROM files WHERE root_id=? AND status='ready')""",
                               (utc_now(), root_id, root_id))
                    db.execute('UPDATE freshness SET revision=revision+1 WHERE root_id=?', (root_id,))
                    if verify_content and report['complete']:
                        db.execute('UPDATE freshness SET last_full=?,full_pending=0 WHERE root_id=?', (utc_now(), root_id))
                # 手动首轮失败也进入同一预算；不支持/损坏等永久错误直接终止，不能再自动解析一次。
                if verify_content:
                    from app.freshness import RETRYABLE_ERRORS
                    codes = {item['relpath']: item['error_code'] for item in report['errors']}
                    with read_database(self.configuration.DATA_DIR) as db:
                        failed_tasks = [dict(row) for row in db.execute("SELECT * FROM jobs WHERE root_id=? AND kind='file' AND state='queued'", (root_id,))]
                    for task in failed_tasks:
                        code = codes.get(task['relpath'], 'source_not_found')
                        self.freshness.fail(task, json.loads(task['payload_json']), code,
                                            retry=code in RETRYABLE_ERRORS)
                self._rebuild_search()
        except Exception:
            # 2. 扫描异常时补记未结束任务失败；已有终态不会被重复覆盖。
            fail_scan_job(self.configuration.DATA_DIR, scan_id, 'scan_aborted')
        finally:
            # 3. 无论成功失败都在接单锁内释放容量，允许受理下一次新的扫描。
            with self._submission_lock:
                self._pending.discard(scan_id)

    # 管理动作进入同一 worker，HTTP 只持短接单锁登记，不等待扫描或选择窗口。
    def submit_root_operation(self, action, payload, key):
        from app.root_grants import enqueue_operation
        with self._submission_lock:
            if self._closing:
                raise ScanQueueFull('Service is stopping')
            response, created = enqueue_operation(self.configuration, action, payload, key)
            if created:
                self._worker.submit(self._root_operation, response['operation_id'])
            return response

    # 确认绑定与核验任务原子登记，退出变更锁后排入扫描；保持用户原有暂停意愿。
    def _root_operation(self, operation_id):
        from app.root_grants import apply_operation, management_error
        import sqlite3
        try:
            with self.change_lock:
                with database_session(self.configuration.DATA_DIR) as db:
                    db.execute("UPDATE root_operations SET state='running' WHERE id=? AND state='queued'", (operation_id,))
                    action = db.execute('SELECT action FROM root_operations WHERE id=?', (operation_id,)).fetchone()[0]
                result = apply_operation(self.configuration, operation_id)
                if action in ('add', 'rebind', 'disable', 'clear'):
                    self.search_index.discard(result['root_id'])
                    self._rebuild_search()
            if 'verification_job_id' in result:
                scan_id = result['verification_job_id']
                with self._submission_lock:
                    self._pending.add(scan_id)
                # 本身已在唯一 worker；直接接着核验，关闭时 shutdown 会等待此已受理动作收尾。
                self._run(scan_id, result['root_id'], True, resume_auto=False)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            with database_session(self.configuration.DATA_DIR) as db:
                db.execute("UPDATE root_operations SET state='failed',error_code=?,finished_at=? WHERE id=? AND state IN ('queued','running')",
                           (management_error(error), utc_now(), operation_id))

    # 等待已受理的后台扫描收尾，再关闭工作线程池。
    def close(self) -> None:
        with self._submission_lock:
            self._closing = True
        self._stop.set()
        if self._timer is not None:
            self._timer.join()
        self._worker.shutdown(wait=True)
