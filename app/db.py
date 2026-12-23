"""A1—A3 数据库、文件身份及当前正文证据；读取只在统一复核通过后放行。"""

from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import json
import re
import sqlite3

from app.config import Settings
from app.paths import checked_directory, validate_data_root


DB_NAME = 'filemind.sqlite3'
SCHEMA_VERSION = 5

# 根授权版本与受限管理待办；不保存新旧正文或扩展后续文件写操作。
ROOT_SCHEMA = (
    "ALTER TABLE roots ADD COLUMN alias TEXT NOT NULL DEFAULT ''",
    'ALTER TABLE roots ADD COLUMN ino INTEGER',
    'ALTER TABLE roots ADD COLUMN binding_rev INTEGER NOT NULL DEFAULT 1',
    "ALTER TABLE roots ADD COLUMN grant_source TEXT NOT NULL DEFAULT 'legacy'",
    'ALTER TABLE roots ADD COLUMN confirmed_at TEXT',
    'ALTER TABLE jobs ADD COLUMN binding_rev INTEGER',
    '''CREATE TABLE root_operations (
        id TEXT PRIMARY KEY, action TEXT NOT NULL, root_id TEXT,
        state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','interrupted')),
        payload_json TEXT NOT NULL, result_json TEXT, error_code TEXT,
        created_at TEXT NOT NULL, finished_at TEXT
    )''',
)

# A4 只扩展任务与根级调度状态，不保存另一份全文或扩大资料授权。
FRESHNESS_SCHEMA = (
    "ALTER TABLE jobs ADD COLUMN relpath TEXT",
    "ALTER TABLE jobs ADD COLUMN payload_json TEXT",
    "ALTER TABLE jobs ADD COLUMN due_at REAL",
    "CREATE UNIQUE INDEX active_file_job ON jobs(root_id,relpath) WHERE kind='file' AND state IN ('queued','running')",
    '''CREATE TABLE freshness (
        root_id TEXT PRIMARY KEY REFERENCES roots(id),
        paused INTEGER NOT NULL DEFAULT 0,
        revision INTEGER NOT NULL DEFAULT 0,
        last_light TEXT,
        last_full TEXT,
        last_full_attempt REAL,
        full_pending INTEGER NOT NULL DEFAULT 0,
        error_code TEXT
    )''',
)


class StaleReference(Exception):
    pass


# 字段中文说明使用 SQL 注释；SQLite 没有独立的列 COMMENT 元数据。
# 修改注释不升级结构版本，也不会给已有数据库自动补写建表文本中的注释。
CONTENT_SCHEMA = (
    '''CREATE TABLE chunks (
        -- 由 file_id、content_rev、seq 确定的 UUID；同版本重复解析不生成新编号。
        id TEXT PRIMARY KEY,
        -- 所属文件身份；删除应用文件记录时级联删除派生正文，不影响源文件。
        file_id TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        -- 正文所属内容版本；读取时必须等于 files.content_rev。
        content_rev INTEGER NOT NULL CHECK(content_rev > 0),
        -- 全文件文本块序号，从 0 开始；同文件同版本不能重复。
        seq INTEGER NOT NULL CHECK(seq >= 0),
        -- 解析器来源块的序号，从 0 开始；一页可以产生多个检索块。
        block_seq INTEGER NOT NULL CHECK(block_seq >= 0),
        -- 逐字提取的原文切片，用作展示和引用，不放入扫描报告或历史日志。
        text TEXT NOT NULL,
        -- 统一换行和 NFC 的检索副本，不能用它的下标截取原文。
        normalized_text TEXT NOT NULL,
        -- PDF 实际页序、DOCX 段落/表格坐标或 TXT 行号的 JSON，不含绝对路径。
        locator_json TEXT NOT NULL,
        -- 在来源块原文中的左闭右开字符区间；不是 UTF-8 字节位置。
        start_char INTEGER NOT NULL CHECK(start_char >= 0),
        end_char INTEGER NOT NULL CHECK(end_char > start_char),
        -- 解析/切块规则版本；规则升级后不可混用旧结果。
        parser_version TEXT NOT NULL,
        -- 本次正文完成入库的 ISO 8601 UTC 时间。
        indexed_at TEXT NOT NULL,
        UNIQUE(file_id,content_rev,seq)
    )''',
    '''CREATE TABLE parse_attempts (
        -- 一次文件解析尝试的 UUID；只留诊断元数据，不保存历史全文。
        id TEXT PRIMARY KEY,
        -- 关联的文件身份与本次观察到的内容版本、稳定哈希。
        file_id TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        content_rev INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        parser_version TEXT NOT NULL,
        -- ready/failed/unsupported/unstable：本次解析的结构化结果。
        status TEXT NOT NULL CHECK(status IN ('ready','failed','unsupported','unstable')),
        error_code TEXT,
        -- 原异常类名，不保存可能包含私人正文或绝对路径的异常消息。
        exception_type TEXT,
        -- 本次成功取得的来源块数、生成的检索块数；失败不产生可用正文块。
        block_count INTEGER NOT NULL,
        chunk_count INTEGER NOT NULL,
        -- 单文件处理的开始和结束时间，ISO 8601 UTC。
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL
    )''',
    'CREATE INDEX parse_attempts_file ON parse_attempts(file_id,finished_at)',
    # 实际执行阶段 queued/hashing/parsing/committing；终态进度由 jobs.state 推导。
    "ALTER TABLE jobs ADD COLUMN phase TEXT NOT NULL DEFAULT 'queued'",
)
SCAN_SCHEMA = (
    '''CREATE TABLE jobs (
        -- 任务唯一编号，当前由 UUID 生成；不是前端提交的幂等申请编号。
        id TEXT PRIMARY KEY,
        -- 任务种类，默认 scan（扫描）；当前程序仅创建 scan，数据库未限定枚举。
        kind TEXT NOT NULL DEFAULT 'scan',
        -- 任务所属授权根编号，关联 roots.id；查询报告仍须重新校验本机授权。
        root_id TEXT NOT NULL REFERENCES roots(id),
        -- queued=已登记待执行；running=执行中；succeeded=完成处理，可能存在部分失败；
        -- failed=整批失败；interrupted=服务重启时发现遗留未结束任务，不自动重放。
        state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','interrupted')),
        -- 任务开始执行的次数，默认 0；开始时加 1，当前没有自动重放机制。
        attempts INTEGER NOT NULL DEFAULT 0,
        -- 错误原因，正常完整成功为 NULL；此列无枚举约束，当前写入值如下：
        -- partial_scan=部分范围或文件失败；service_restarted=重启遗留任务中断；
        -- worker_unavailable=线程池无法接单；max_files_exceeded=候选数量超限；
        -- max_chunks_exceeded=全库正文块超限，文件与正文计划均未应用；
        -- invalid_scan_configuration=扫描配置或输入校验失败；database_error=数据库异常；
        -- source_unavailable=来源访问异常；scan_state_changed=来源、授权或快照变化；
        -- scan_aborted=其他扫描异常。单文件具体错误另见 result_json.errors。
        error_code TEXT,
        -- 任务创建时间，ISO 8601 UTC 文本。
        created_at TEXT NOT NULL,
        -- 开始执行时间，ISO 8601 UTC；尚未开始时为 NULL。
        started_at TEXT,
        -- 任务结束或被标记中断的时间，ISO 8601 UTC；未结束时为 NULL。
        finished_at TEXT,
        -- 扫描报告 JSON 文本，含计数、文件动作、跳过和错误；尚无报告时为 NULL。
        -- API 读取后将其解码为 result；重启标 interrupted 不会凭空补造扫描报告。
        result_json TEXT
    )''',
    '''CREATE TABLE idempotency (
        -- 幂等业务范围，当前仅使用 scan（扫描）；数据库未限定枚举。
        scope TEXT NOT NULL,
        -- 前端 Idempotency-Key 申请编号；与 scope 共同唯一，不等于 jobs.id。
        key TEXT NOT NULL,
        -- 规范化请求参数的 SHA256，识别同一申请编号是否被用于不同参数。
        request_hash TEXT NOT NULL,
        -- 已受理回执的 JSON，当前内容为 job_id；重复申请返回它，不重新扫描。
        response_json TEXT NOT NULL,
        PRIMARY KEY(scope,key)
    )''',
)
SCHEMA = (
    '''CREATE TABLE roots (
        -- 本机 CLI 指定的授权根编号，如 demo；不是路径，也不单独授予访问权。
        id TEXT PRIMARY KEY,
        -- 授权根的规范化绝对路径，唯一；属于本机私人配置，不向页面公开。
        path TEXT NOT NULL UNIQUE,
        -- 登记时根目录的设备号，用于检查目录所在设备是否变化。
        dev INTEGER NOT NULL,
        -- 是否启用：0=禁用，1=启用（默认）；启用仍须匹配当前本机 ROOT_PATH。
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
        -- 根级云许可标记：0=不允许（默认），1=许可标记；当前尚未接入云调用，
        -- 此标记不代表已经上传，也不能代替全局配置与云调用前的资料范围确认。
        cloud_allowed INTEGER NOT NULL DEFAULT 0 CHECK(cloud_allowed IN (0,1))
    )''',
    '''CREATE TABLE files (
        -- 文件身份 UUID；同内容副本不合并，符合改名证据时保留原编号。
        id TEXT PRIMARY KEY,
        -- 所属授权根编号，关联 roots.id。
        root_id TEXT NOT NULL REFERENCES roots(id),
        -- 相对于授权根的文件路径；同名文件可因目录不同而具有不同路径。
        relpath TEXT NOT NULL,
        -- 最后登记的文件设备号；故障时可能保留旧值，并非当前可用性证明。
        dev INTEGER NOT NULL,
        -- 最后登记的 inode 编号；配合设备号、哈希和唯一性证据辅助确认改名。
        ino INTEGER NOT NULL,
        -- 最后登记的文件大小，单位字节，非负；故障旧记录可保留历史属性。
        size INTEGER NOT NULL CHECK(size >= 0),
        -- 文件内容修改时间，纳秒整数；用于读取稳定性检查，不是扫描时间。
        mtime_ns INTEGER NOT NULL,
        -- 文件状态变化时间，纳秒整数；当前 Mac/Unix 语义下不是创建时间。
        -- 仅记录观察值，不参与来源指纹；只有其他登记字段变化时才随记录刷新。
        ctime_ns INTEGER NOT NULL,
        -- 稳定读取后计算的 SHA256；初次未取得哈希时为 NULL。
        -- 故障旧记录可保留历史哈希，不能绕过 status 将其当作当前可用内容。
        sha256 TEXT,
        -- 内容版本，默认 1；已知哈希发生变化时递增，首次补哈希不递增。
        content_rev INTEGER NOT NULL DEFAULT 1,
        -- 路径版本，默认 1；确认改名且保留身份时递增。
        path_rev INTEGER NOT NULL DEFAULT 1,
        -- discovered=已发现，尚未完成正文处理；parsing=保留的解析中状态值；
        -- A2 不提前单独提交 parsing，实际进行阶段保存在 jobs.phase。
        -- ready=正文处理完成，当前正文读取仍须核验授权、版本与源指纹；
        -- stale=内容已变，旧正文或索引需更新；missing=完整枚举并复核后确认缺失；
        -- unavailable=本次无法观察或不再符合扫描边界，不能当作删除；
        -- unsupported=当前不能处理，A1 用于单文件大小超限；failed=文件读取失败；
        -- moving=文件移动处理中（B 阶段预留）；unstable=重试后读取仍不稳定。
        -- 以上是 CHECK 允许的全部值；预留值不代表对应功能已经实现。
        status TEXT NOT NULL DEFAULT 'discovered' CHECK(status IN (
            'discovered','parsing','ready','stale','missing','unavailable',
            'unsupported','failed','moving','unstable')),
        -- 首次登记此身份的时间，ISO 8601 UTC；后续扫描或保号改名不重置。
        first_seen TEXT NOT NULL
    )''',
    "CREATE UNIQUE INDEX active_file_path ON files(root_id, relpath) WHERE status != 'missing'",
)


# 生成带 UTC 时区的当前时间字符串，统一任务与记录的时间格式。
def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# 打开独立只读数据库连接，并在读取结束后关闭连接。
@contextmanager
def read_database(data_dir: Path):
    connection = sqlite3.connect(_database_path(data_dir).as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


# 确定应用数据库位置，并拒绝把符号链接作为数据库文件。
def _database_path(data_dir: Path) -> Path:
    path = checked_directory(data_dir, must_exist=False) / DB_NAME
    if path.is_symlink():
        raise ValueError('Database cannot be a symbolic link')
    return path


# 创建独立写连接和短事务，正常提交、异常回滚并始终关闭连接。
@contextmanager
def database_session(data_dir: Path):
    connection = sqlite3.connect(_database_path(data_dir), timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('PRAGMA busy_timeout=5000')
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('BEGIN IMMEDIATE')
        with connection:
            yield connection
    finally:
        connection.close()


# 校验并登记授权根的路径和设备号，拒绝根重叠或编号换绑。
def register_root(db: sqlite3.Connection, root_id: str, root: Path, data_dir: Path):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', root_id):
        raise ValueError('root_id must use 1-64 letters, digits, underscores or hyphens')
    _, root = validate_data_root(data_dir, root)
    for row in db.execute('SELECT id,path,dev,ino FROM roots'):
        existing = Path(row['path'])
        if row['id'] == root_id:
            info = root.stat()
            if existing != root or row['dev'] != info.st_dev or (row['ino'] is not None and row['ino'] != info.st_ino):
                raise ValueError('root_id is already bound to another directory or device')
            return
        if root.is_relative_to(existing) or existing.is_relative_to(root):
            raise ValueError('Authorized roots cannot overlap')
    db.execute('INSERT INTO roots(id,path,dev) VALUES(?,?,?)',
               (root_id, str(root), root.stat().st_dev))
    info = root.stat()
    db.execute("UPDATE roots SET alias=?,ino=?,grant_source='cli',confirmed_at=? WHERE id=?",
               (root_id, info.st_ino, utc_now(), root_id))


# 创建或迁移已知数据库结构，并按本机配置登记根目录，保留既有记录。
# 调用方须持有数据目录进程锁，只迁移已知结构，不清空原有数据。
def initialize_database(configuration: Settings, *, root_id: str = 'demo') -> Path:
    # 1. 先检查路径隔离规则，通过后才创建应用数据目录。
    data = checked_directory(configuration.DATA_DIR, must_exist=False)
    if configuration.ROOT_PATH is not None:
        validate_data_root(data, configuration.ROOT_PATH)
    data.mkdir(parents=True, exist_ok=True)
    with database_session(data) as db:
        # 2. 在同一事务内读取版本；空库创建基础表，有未知表时拒绝猜测结构。
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == 0:
            if db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone():
                raise ValueError('Unrecognized database version: refusing existing tables')
            for statement in SCHEMA:
                db.execute(statement)
            version = 1
        if version == 1:
            # 3. 已知版本 1 仅新增扫描任务与幂等表，再升级版本，不重建原根与文件表。
            for statement in SCAN_SCHEMA:
                db.execute(statement)
            db.execute('PRAGMA user_version=2')
            version = 2
        if version == 2:
            # A2 仅增加派生块、诊断记录与真实处理阶段，不重建已有文件身份。
            for statement in CONTENT_SCHEMA:
                db.execute(statement)
            db.execute('PRAGMA user_version=3')
            version = 3
        if version == 3:
            for statement in FRESHNESS_SCHEMA:
                db.execute(statement)
            db.execute('PRAGMA user_version=4')
            version = 4
        if version == 4:
            for statement in ROOT_SCHEMA:
                db.execute(statement)
            # 仅为旧路径、设备仍符合登记的根采集新观察，不接受已经改变的绑定。
            for row in db.execute('SELECT id,path,dev FROM roots').fetchall():
                try:
                    root = checked_directory(row['path'])
                    info = root.stat()
                    if info.st_dev == row['dev']:
                        db.execute('UPDATE roots SET ino=? WHERE id=?', (info.st_ino, row['id']))
                except (OSError, ValueError):
                    pass
            db.execute('PRAGMA user_version=5')
            version = 5
        if version != SCHEMA_VERSION:
            raise ValueError(f'Unsupported database version: {version}')
        if configuration.ROOT_PATH is not None:
            # 4. 只有当前本机明确授权根时才登记，检查重叠和编号换绑后返回数据库位置。
            register_root(db, root_id, configuration.ROOT_PATH, data)
    return data / DB_NAME


# 检查已有数据库版本，迁移已知旧版并拒绝未知版本，不强制创建新库。
def check_existing_database(data_dir: Path):
    path = _database_path(data_dir)
    if not path.exists():
        return
    with read_database(data_dir) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
    # 读连接关闭后才迁移，连接生命周期统一交给 read_database 管理。
    if version in (1, 2, 3, 4):
        initialize_database(Settings(DATA_DIR=data_dir))
    elif version != SCHEMA_VERSION:
        raise ValueError(f'Unsupported database version: {version}')


# 核对根登记与当前本机授权的路径、设备号和启用状态，返回可访问的根。
def get_registered_root(configuration: Settings, root_id: str) -> Path:
    if configuration.ROOT_PATH is None and not configuration.USE_SAVED_ROOTS:
        raise PermissionError('ROOT_PATH has not been authorized locally')
    path = _database_path(configuration.DATA_DIR)
    if not path.is_file():
        raise ValueError('Initialize the database and register the root first')
    with read_database(configuration.DATA_DIR) as connection:
        version = connection.execute('PRAGMA user_version').fetchone()[0]
        if version != SCHEMA_VERSION:
            raise ValueError(f'Unsupported database version: {version}')
        row = connection.execute('SELECT path,dev,enabled,ino FROM roots WHERE id=?',
                                 (root_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown root_id; register it through the local CLI first')
    if not row['enabled']:
        raise PermissionError('The registered root is disabled')
    if not configuration.USE_SAVED_ROOTS and row['path'] != str(configuration.ROOT_PATH):
        raise PermissionError('Registered root does not match the current ROOT_PATH grant')
    _, root = validate_data_root(configuration.DATA_DIR, Path(row['path']))
    info = root.stat()
    if row['dev'] != info.st_dev:
        raise PermissionError('Registered root device has changed')
    if row['ino'] is None or row['ino'] != info.st_ino:
        raise PermissionError('Registered root directory identity requires confirmation')
    return root


# 读取逻辑授权版本；长操作在开始和提交/返回前比较，不把路径相同当作授权未变。
def root_binding(data_dir, root_id):
    with read_database(data_dir) as db:
        row = db.execute('SELECT path,dev,ino,enabled,binding_rev FROM roots WHERE id=?', (root_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown root')
    return tuple(row)


# 按 ID 读取当前完整文件记录；只取应用数据库，不访问源文件或扩大根授权。
def read_file_record(data_dir: Path, file_id: str) -> dict | None:
    with read_database(data_dir) as connection:
        row = connection.execute('SELECT * FROM files WHERE id=?', (file_id,)).fetchone()
    return dict(row) if row is not None else None


# 读取指定根的全部文件登记，作为本次身份协调的旧记录快照。
def read_file_records(data_dir: Path, root_id: str) -> list[dict]:
    with read_database(data_dir) as connection:
        return [dict(row) for row in connection.execute(
            'SELECT * FROM files WHERE root_id=? ORDER BY id', (root_id,))]


# 核对旧记录未被并发修改后，在当前事务中应用文件新增、更新与缺失状态。
def apply_file_records(db: sqlite3.Connection, root_id: str, *, records: list[dict],
                       missing_ids: list[str], previous: list[dict]):
    # 1. 读取当前文件表与扫描前快照比较；外部已修改时拒绝覆盖。
    current = [dict(row) for row in db.execute(
        'SELECT * FROM files WHERE root_id=? ORDER BY id', (root_id,))]
    if current != previous:
        raise RuntimeError('Database records changed during scan; run again')
    # 2. 先标记本次确认缺失的旧行，保留历史并释放这些路径的活跃唯一约束。
    for file_id in missing_ids:
        db.execute("UPDATE files SET status='missing' WHERE root_id=? AND id=?", (root_id, file_id))
    old_by_id = {row['id']: row for row in previous}
    columns = ('id', 'root_id', 'relpath', 'dev', 'ino', 'size', 'mtime_ns', 'ctime_ns',
               'sha256', 'content_rev', 'path_rev', 'status', 'first_seen')
    update_columns = columns[2:]
    # 3. 按固定列写入新行或更新改变的旧行，拒绝跨根计划；提交由外层事务统一负责。
    for row in records:
        if row['root_id'] != root_id:
            raise ValueError('Cross-root identity update is forbidden')
        old = old_by_id.get(row['id'])
        if old is None:
            db.execute(f'INSERT INTO files({",".join(columns)}) VALUES({",".join("?" for _ in columns)})',
                       tuple(row[name] for name in columns))
        elif row != old:
            # 列名来自固定常量，文件值通过参数绑定，不把用户内容拼成 SQL 代码。
            db.execute(f'UPDATE files SET {",".join(name+"=?" for name in update_columns)} WHERE root_id=? AND id=?',
                       (*[row[name] for name in update_columns], root_id, row['id']))


# 在文件协调所在事务中替换整份正文并保存诊断；不把旧版本或非 ready 文本留在当前块表。
# 调用方必须先 apply_file_records，提交与回滚由同一外层事务负责。
def apply_content_records(db: sqlite3.Connection, parsed: list[dict], *, max_chunks: int | None = None):
    from app.parse import PARSER_VERSION
    # 1. 即使本次只扫描不解析，内容变更、缺失和不可用也必须清除旧派生正文。
    db.execute('''DELETE FROM chunks WHERE NOT EXISTS (
        SELECT 1 FROM files f WHERE f.id=chunks.file_id AND (f.status='ready' OR
        (f.status='stale' AND EXISTS (SELECT 1 FROM jobs j WHERE j.root_id=f.root_id
            AND j.relpath=f.relpath AND j.kind='file' AND j.state IN ('queued','running'))))
        AND f.content_rev=chunks.content_rev)''')
    indexed_at = utc_now()
    # 2. 按文件整份替换；失败结果也删旧块，但只写无正文的诊断记录。
    for item in parsed:
        db.execute('DELETE FROM chunks WHERE file_id=?', (item['file_id'],))
        for chunk in item['chunks']:
            db.execute('''INSERT INTO chunks
                (id,file_id,content_rev,seq,block_seq,text,normalized_text,locator_json,
                 start_char,end_char,parser_version,indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                (chunk.id, chunk.file_id, chunk.content_rev, chunk.seq, chunk.block_seq,
                 chunk.text, chunk.normalized_text, json.dumps(chunk.locator, ensure_ascii=False),
                 chunk.start_char, chunk.end_char, PARSER_VERSION, indexed_at))
        db.execute('''INSERT INTO parse_attempts
            (id,file_id,content_rev,sha256,parser_version,status,error_code,exception_type,
             block_count,chunk_count,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
            (item['id'], item['file_id'], item['content_rev'], item['sha256'], PARSER_VERSION,
             item['status'], item['error_code'], item['exception_type'], item['block_count'],
             len(item['chunks']), item['started_at'], item['finished_at']))
    # 3. 提交事务内再次检查全库总量，避免准备阶段之后其他根的变化绕过上限。
    if max_chunks is not None and db.execute('SELECT count(*) FROM chunks').fetchone()[0] > max_chunks:
        raise ValueError('MAX_CHUNKS exceeded; entire scan aborted')


# 统一核对内存绑定记录与当前数据库行、数据库指纹与实际源文件属性。
# 每次仅安全打开源文件一次，不读取全文；属性检查后仍复查授权及数据库行，避免跨版本放行。
def current_file(configuration: Settings, file_id: str, *, expected: dict | None = None) -> tuple[dict, Path]:
    from app.scan import ALLOWED_EXTENSIONS, FileMetadata, _metadata, _open_hash_source, _signature
    import os
    import stat
    # 1. 用数据库当前整行与调用方原先绑定的记录比较，不能只确认同一 ID 仍然存在。
    record = read_file_record(configuration.DATA_DIR, file_id)
    if record is None:
        raise FileNotFoundError('unknown_file')
    root = get_registered_root(configuration, record['root_id'])
    grant = root_binding(configuration.DATA_DIR, record['root_id'])
    if expected is not None and record != expected:
        raise StaleReference('stale_reference')
    if record['status'] not in ('ready', 'discovered', 'unsupported'):
        raise StaleReference('file_unavailable')
    if Path(record['relpath']).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise StaleReference('unsupported_extension')
    expected_source = FileMetadata(record['relpath'], record['size'], record['mtime_ns'],
                                   record['ctime_ns'], record['dev'], record['ino'])
    try:
        # 2. 磁盘只比较 dev/ino/size/mtime_ns；安全打开继续拒绝链接、排除路径及非普通文件。
        with _open_hash_source(root, record['relpath']) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or _signature(_metadata(record['relpath'], info)) != _signature(expected_source):
                raise StaleReference('source_changed')
    except OSError:
        raise StaleReference('source_unavailable') from None
    # 3. 磁盘属性检查期间，授权或文件登记也可能变化；这里复查数据库，不再重复打开源文件。
    get_registered_root(configuration, record['root_id'])
    if root_binding(configuration.DATA_DIR, record['root_id']) != grant:
        raise StaleReference('root_binding_changed')
    if read_file_record(configuration.DATA_DIR, file_id) != record:
        raise StaleReference('stale_reference')
    return record, root / record['relpath']


# 核对文件名结果仍指向原授权位置；允许内容更新或编辑器同名替换，不读取正文。
# 路径/根/路径版本必须保持绑定，且当前路径仍是可安全打开的白名单普通文件。
def current_named_file(configuration: Settings, file_id: str, *, expected: dict) -> dict:
    from app.scan import ALLOWED_EXTENSIONS, _open_hash_source
    import os
    import stat

    # 1. 名称结果只绑定身份和位置，不把旧内容版本、大小或修改时间作为返回条件。
    record = read_file_record(configuration.DATA_DIR, file_id)
    binding = ('id', 'root_id', 'relpath', 'path_rev')
    if record is None or any(record[key] != expected[key] for key in binding):
        raise StaleReference('stale_reference')
    root = get_registered_root(configuration, record['root_id'])
    grant = root_binding(configuration.DATA_DIR, record['root_id'])
    if Path(record['relpath']).suffix.lower() not in ALLOWED_EXTENSIONS:
        raise StaleReference('unsupported_extension')

    # 2. 逐层拒绝链接及越界路径，确认同名文件仍存在；不要求旧正文指纹仍然一致。
    try:
        with _open_hash_source(root, record['relpath']) as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_dev != root.stat().st_dev:
                raise StaleReference('source_unavailable')
    except OSError:
        raise StaleReference('source_unavailable') from None

    # 3. 检查期间登记的路径或授权若已变化仍拒绝；内容变化时返回最新登记的元数据。
    get_registered_root(configuration, record['root_id'])
    latest = read_file_record(configuration.DATA_DIR, file_id)
    if latest is None or any(latest[key] != record[key] for key in binding):
        raise StaleReference('stale_reference')
    if root_binding(configuration.DATA_DIR, record['root_id']) != grant:
        raise StaleReference('root_binding_changed')
    return latest


# 按绑定文件记录查询有效块，再一次性复核整份来源；只有通过后才能输出原文。
# chunk_ids=None 读取全部当前块，空集合只核对文件；任何失败均抛异常，不混成“无正文”。
def read_file_evidence(configuration: Settings, file_id: str, *, expected: dict | None = None,
                       chunk_ids: Sequence[str] | None = None) -> tuple[dict, list[dict]]:
    from app.parse import PARSER_VERSION
    # 1. 绑定调用方所见的完整记录；没有绑定时在本次读取开始取得，之后不换成新版基线。
    record = expected if expected is not None else read_file_record(configuration.DATA_DIR, file_id)
    if record is None:
        raise FileNotFoundError('unknown_file')
    if record['id'] != file_id:
        raise StaleReference('stale_reference')
    get_registered_root(configuration, record['root_id'])
    blocks = []
    # 2. 一条参数化查询同时核验块 ID、所属文件/根、内容版本、当前解析规则及 ready 状态。
    if chunk_ids is None or chunk_ids:
        sql = '''SELECT c.* FROM chunks c JOIN files f ON f.id=c.file_id
            WHERE c.file_id=? AND f.root_id=? AND f.status='ready'
            AND f.content_rev=? AND c.content_rev=f.content_rev AND c.parser_version=?'''
        parameters = [file_id, record['root_id'], record['content_rev'], PARSER_VERSION]
        if chunk_ids is not None:
            sql += ' AND c.id IN (' + ','.join('?' for _ in chunk_ids) + ')'
            parameters.extend(chunk_ids)
        with read_database(configuration.DATA_DIR) as db:
            rows = db.execute(sql + ' ORDER BY c.seq', parameters).fetchall()
        blocks = [{**dict(row), 'locator': json.loads(row['locator_json'])} for row in rows]
    # 3. 对原始绑定记录做最终统一复核；数据库和磁盘同时更新为新版也不能放行旧块。
    current_file(configuration, file_id, expected=record)
    return record, blocks


# 保留 A2 的列表读取约定；复用统一证据入口，不再自行前后打开源文件。
# 首次根授权失败继续向上传递；已授权读取中失效返回空列表，不保留历史正文。
def read_current_chunks(configuration: Settings, file_id: str) -> list[dict]:
    record = read_file_record(configuration.DATA_DIR, file_id)
    if record is None:
        return []
    get_registered_root(configuration, record['root_id'])
    if record['status'] != 'ready':
        return []
    try:
        _, blocks = read_file_evidence(configuration, file_id, expected=record)
        return blocks
    except (StaleReference, OSError, ValueError):
        return []
