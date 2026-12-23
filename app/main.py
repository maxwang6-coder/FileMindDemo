"""仅监听 127.0.0.1:8765 的本地服务。

手册入口：python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
项目入口：python -m app.main [--config ...] [--root-path ...]"""

from contextlib import asynccontextmanager
from dataclasses import replace
import argparse
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import time

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from app.auth import LocalSessionMiddleware, print_session_token
from app.config import Settings, load_settings, settings
from app.process_lock import data_directory_lock
from app.db import check_existing_database, DB_NAME, get_registered_root, read_database, initialize_database
from app.jobs import ScanManager, ScanConflict, ScanQueueFull, read_job, latest_job
from app.schemas import OpenRequest, ScanRequest, SearchRequest, RootSelectionRequest, RootConfirmRequest, RootActionRequest
from app.root_grants import RootSelections, RootConflict, list_roots, read_operation
from app import platform_ops
from app.search import SearchNotReady
from app.freshness import read_freshness


HOST = '127.0.0.1'
PORT = 8765
ORIGIN = f'http://{HOST}:{PORT}'
VERSION = '0.1.0'
STATIC_DIR = Path(__file__).resolve().parent / 'static'
FRONTEND_DIST = STATIC_DIR / 'dist'


# 按给定配置创建 FastAPI 应用，登记生命周期、鉴权、页面和 API 路由。
def create_app(configuration: Settings = settings, *, picker=None) -> FastAPI:
    # 1. 为本次应用创建独立的内存会话容器；定义生命周期时尚未取得锁或生成凭证。
    session = {}
    # 路由使用有明确类型的管理器引用，编辑器可追踪其方法；实例仍只在生命周期中创建。
    scan_manager: ScanManager | None = None
    selections = None
    setup_lock = threading.Lock()

    # 启动时取得进程锁并准备任务管理器与会话，停机时等待任务收尾并清理会话。
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal scan_manager, selections
        # 先取得进程锁，再初始化会话和后台任务，避免同一数据目录被同时使用。
        with data_directory_lock(configuration.DATA_DIR):
            check_existing_database(configuration.DATA_DIR)
            # 保留状态入口供现有测试/诊断读取同一实例，业务调用不再经过动态 state 长链。
            app.state.scan_manager = scan_manager
            # 生命周期启动：数据库与后台管理器准备好后才创建凭证，通过 yield 交出服务运行期。
            token = secrets.token_urlsafe(32)
            try:
                scan_manager = ScanManager(configuration) if (configuration.DATA_DIR / DB_NAME).is_file() else None
                selections = RootSelections(configuration, picker=picker)
                app.state.root_selections = selections
                app.state.scan_manager = scan_manager
                print_session_token(token, ORIGIN)
                session['token'] = token
                yield
            finally:
                # 生命周期结束：先等后台任务收尾，再清除凭证，最后离开外层并释放进程锁。
                if selections is not None:
                    selections.close()
                if scan_manager is not None:
                    scan_manager.close()
                session.clear()

    # 2. 创建应用并登记鉴权中间件，使后面所有 API 统一经过本机会话检查。
    app = FastAPI(version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = configuration
    app.add_middleware(LocalSessionMiddleware, session=session, origin=ORIGIN)

    # 3. 登记公开健康接口与首页，静态资源只公开构建产物。
    # 公开返回固定健康状态和版本，不泄露配置、目录或凭证。
    @app.get('/health')
    async def health():

        return {'status': 'ok', 'version': VERSION}

    # 读取构建后的首页并填入固定模式标签，未构建时返回明确提示。
    @app.get('/', response_class=HTMLResponse)
    async def index():
        # 只填入固定模式标签，不把原始配置值或路径写进公开页面。
        entry = FRONTEND_DIST / 'index.html'
        if not entry.is_file():
            return HTMLResponse('前端尚未构建，请在项目根目录执行 sh scripts/frontend.sh run build。', status_code=503)
        page = entry.read_text(encoding='utf-8')
        return HTMLResponse(page.replace('{{WRITE_MODE}}',
                            '允许写入' if configuration.WRITE_ENABLED else '只读')
                            .replace('{{MODEL_MODE}}',
                            'Mock（模拟）' if configuration.MODEL_PROVIDER == 'mock'
                            else '真实模型（尚未接入）'))

    # 只公开构建产物，不直接提供 Vue 源码和 npm 依赖目录。
    app.mount('/static', StaticFiles(directory=FRONTEND_DIST, check_dir=False), name='static')

    # 4. 登记会话状态与根筛选逻辑，网页仅拿到当前授权的编号/别名。
    # 向已鉴权页面返回模式、限制与当前可选择的授权根别名。
    @app.get('/api/status')
    async def status():
        return {'authenticated': True, 'cloud_enabled': configuration.CLOUD_ENABLED,
                'model_provider': 'mock' if configuration.MODEL_PROVIDER == 'mock' else 'real',
                'write_enabled': configuration.WRITE_ENABLED, 'max_files': configuration.MAX_FILES,
                'roots': authorized_roots()}

    # 筛选数据库中与当前本机授权一致且启用的根，仅返回编号和别名。
    def authorized_roots():
        if (configuration.ROOT_PATH is None and not configuration.USE_SAVED_ROOTS) or not (configuration.DATA_DIR / DB_NAME).is_file():
            return []
        with read_database(configuration.DATA_DIR) as db:
            ids = [(row['id'], row['alias']) for row in db.execute('SELECT id,alias FROM roots WHERE enabled=1')]
        result = []
        for root_id, alias in ids:
            try:
                get_registered_root(configuration, root_id)
            except (OSError, ValueError):
                continue
            result.append({'id': root_id, 'alias': alias or root_id})
        return result

    # 把根授权校验失败转换为接口错误，阻止访问未知或未授权的目录。
    def require_root(root_id):
        try:
            get_registered_root(configuration, root_id)
        except PermissionError:
            raise HTTPException(403, detail='root_not_authorized') from None
        except (OSError, ValueError):
            raise HTTPException(404, detail='unknown_or_unavailable_root') from None

    # 管理列表保留异常和停用的根，仅在鉴权后公开恢复所需位置，不读取资料正文。
    @app.get('/api/roots')
    def roots_status():
        return {'roots': list_roots(configuration)}

    # 失效/停用根仍可读取不含全文的历史报告，不因此恢复任何文件读取授权。
    @app.get('/api/roots/{root_id}/report')
    def root_report(root_id: str):
        if not any(root['id'] == root_id for root in list_roots(configuration)):
            raise HTTPException(404, detail='unknown_root')
        return {'job': latest_job(configuration.DATA_DIR, root_id)}

    # 目录窗口独立运行；HTTP 立即返回受限选择编号，不接收路径。
    @app.post('/api/root-selections', status_code=202)
    def choose_root(request: RootSelectionRequest, idempotency_key: str = Header(min_length=1, max_length=128)):
        try:
            return selections.start(idempotency_key, request.root_id, request.expected_rev)
        except (OSError, ValueError):
            raise HTTPException(409, detail='root_selection_unavailable_or_conflict') from None

    # 读取已发起选择的结果，不能借 GET 弹窗或新增授权。
    @app.get('/api/root-selections/{selection_id}')
    def selection_status(selection_id: str):
        try:
            return selections.get(selection_id)
        except RootConflict:
            raise HTTPException(409, detail='selection_expired_or_unknown') from None

    # 取消仅改变当前服务会话中的选择，不持久新增授权或读取目录。
    @app.post('/api/root-selections/{selection_id}/cancel')
    def cancel_selection(selection_id: str, idempotency_key: str = Header(min_length=1, max_length=128)):
        try:
            return selections.cancel(selection_id)
        except RootConflict:
            raise HTTPException(409, detail='selection_not_cancellable') from None

    # 首次明确确认时才创建空应用数据库；取消选择不会初始化根或应用表。
    def management_worker():
        nonlocal scan_manager
        with setup_lock:
            if scan_manager is None:
                initialize_database(replace(configuration, ROOT_PATH=None))
                scan_manager = ScanManager(configuration)
                app.state.scan_manager = scan_manager
        return scan_manager

    # 确认仅引用本会话选择快照；幂等重发可读取持久原回执，重启不重放操作。
    @app.post('/api/root-confirmations', status_code=202)
    def confirm_root(request: RootConfirmRequest, idempotency_key: str = Header(min_length=1, max_length=128)):
        claimed = False
        try:
            key = 'confirm:' + idempotency_key
            requested = request.model_dump()
            request_digest = hashlib.sha256(json.dumps(requested, sort_keys=True).encode()).hexdigest()
            if (configuration.DATA_DIR / DB_NAME).is_file():
                with read_database(configuration.DATA_DIR) as db:
                    prior = db.execute("SELECT response_json FROM idempotency WHERE scope='root_action' AND key=?", (key,)).fetchone()
                    if prior:
                        response = json.loads(prior['response_json'])
                        payload = json.loads(db.execute('SELECT payload_json FROM root_operations WHERE id=?', (response['operation_id'],)).fetchone()[0])
                        if payload.get('request_digest') != request_digest:
                            raise RootConflict('idempotency_conflict')
                        return response
            item = selections.claim(request.selection_id)
            claimed = True
            if not configuration.USE_SAVED_ROOTS and item['candidate']['path'] != str(configuration.ROOT_PATH):
                raise RootConflict('explicit_cli_scope')
            payload = {'root_id': item['root_id'], 'expected_rev': item['expected_rev'],
                       'candidate': item['candidate'], 'alias': request.alias,
                       'request_digest': request_digest, 'expires_at': time.time() + max(0, item['expires'] - selections.clock())}
            return management_worker().submit_root_operation('rebind' if item['root_id'] else 'add', payload, key)
        except (OSError, ValueError, RuntimeError, sqlite3.Error, ScanQueueFull):
            if claimed:
                selections.release(request.selection_id)
            raise HTTPException(409, detail='confirmation_expired_changed_or_conflicting') from None

    # 管理动作按 ID/版本接单；禁用根仍可查看诊断，但恢复必须重新选择确认。
    @app.post('/api/roots/{root_id}/actions', status_code=202)
    def root_action(root_id: str, request: RootActionRequest, idempotency_key: str = Header(min_length=1, max_length=128)):
        if scan_manager is None:
            raise HTTPException(404, detail='unknown_root')
        try:
            return scan_manager.submit_root_operation(request.action,
                {'root_id': root_id, 'expected_rev': request.expected_rev}, 'action:' + idempotency_key)
        except (OSError, ValueError, ScanQueueFull):
            raise HTTPException(409, detail='root_action_conflict') from None

    # 只读管理事件回执，不要求异常根仍具正文访问许可。
    @app.get('/api/root-operations/{operation_id}')
    def operation_status(operation_id: str):
        try:
            return read_operation(configuration, operation_id)
        except (OSError, ValueError):
            raise HTTPException(404, detail='unknown_root_operation') from None

    # 5. 登记扫描 POST 与任务查询 GET；实际扫描交给管理器，GET 只读取已有状态和报告。
    # 受理带幂等编号的扫描申请，返回任务编号并转换冲突或容量错误。
    @app.post('/api/scans', status_code=202)
    def create_scan(request: ScanRequest, idempotency_key: str = Header(min_length=1, max_length=128)):
        require_root(request.root_id)
        manager = scan_manager
        if manager is None:
            raise HTTPException(409, detail='initialize_database_first')
        try:
            return manager.submit(request.root_id, request.verify_content, idempotency_key)
        except ScanConflict:
            raise HTTPException(409, detail='idempotency_conflict') from None
        except ScanQueueFull:
            raise HTTPException(429, detail='scan_queue_full') from None

    # 读取指定任务，重新校验所属根授权后返回状态和报告。
    @app.get('/api/jobs/{job_id}')
    def get_job(job_id: str):
        if scan_manager is None:
            raise HTTPException(404, detail='unknown_job')
        job = read_job(configuration.DATA_DIR, job_id)
        if job is None:
            raise HTTPException(404, detail='unknown_job')
        require_root(job['root_id'])
        return job

    # 校验根授权后返回该根最近一次任务，供页面恢复或刷新报告。
    @app.get('/api/scans/latest/{root_id}')
    def get_latest_scan(root_id: str):
        require_root(root_id)
        return {'job': latest_job(configuration.DATA_DIR, root_id)}

    # 新鲜度 GET 只读持久状态；周期协调由 worker 独立驱动。
    @app.get('/api/freshness/{root_id}')
    def get_freshness(root_id: str):
        require_root(root_id)
        return read_freshness(configuration, root_id,
                              search_index=scan_manager.search_index if scan_manager else None)

    # 把文件操作的安全错误转为固定错误码，避免异常文本泄露本机路径。
    def file_error(exc):
        if isinstance(exc, FileNotFoundError):
            return HTTPException(404, detail='unknown_file')
        if isinstance(exc, PermissionError):
            return HTTPException(403, detail='root_not_authorized')
        return HTTPException(409, detail='stale_reference')

    # 搜索不扫描、不解析、不写库；索引由启动及显式扫描后的单 worker 重建。
    @app.post('/api/search')
    def search_files(request: SearchRequest):
        require_root(request.root_id)
        manager = scan_manager
        if manager is None:
            raise HTTPException(409, detail='index_not_ready')
        search_index = manager.search_index
        try:
            with read_database(configuration.DATA_DIR) as db:
                row = db.execute('SELECT revision FROM freshness WHERE root_id=?', (request.root_id,)).fetchone()
            result = search_index.search(request)
            result['freshness_revision'] = row['revision'] if row else 0
            return result
        except SearchNotReady:
            raise HTTPException(409, detail='index_not_ready') from None
        except (OSError, ValueError) as exc:
            raise file_error(exc) from None

    # GET 只读当前原文，携带所见版本时拒绝已过期卡片，不触发原文件打开。
    @app.get('/api/files/{file_id}/preview')
    def preview_file(file_id: str, content_rev: int | None = Query(default=None, gt=0),
                     path_rev: int | None = Query(default=None, gt=0), binding_rev: int | None = Query(default=None, gt=0)):
        if scan_manager is None:
            raise HTTPException(404, detail='unknown_file')
        try:
            return platform_ops.preview_file(configuration, file_id, content_rev=content_rev, path_rev=path_rev, binding_rev=binding_rev)
        except (platform_ops.StaleReference, OSError, ValueError) as exc:
            raise file_error(exc) from None

    # 用户主动 POST 打开，绑定正文与路径版本；假适配器由测试注入，不接受任意路径。
    @app.post('/api/files/{file_id}/open')
    def open_file(file_id: str, request: OpenRequest):
        if scan_manager is None:
            raise HTTPException(404, detail='unknown_file')
        try:
            return platform_ops.open_file(configuration, file_id, request, adapter=platform_ops.mac_open)
        except platform_ops.OpenFailed:
            raise HTTPException(502, detail='open_failed') from None
        except (platform_ops.StaleReference, OSError, ValueError) as exc:
            raise file_error(exc) from None

    return app


# 解析启动配置和阶段参数，并限制自动重载只能用于只读的 A 阶段。
def startup_options(argv):
    parser = argparse.ArgumentParser(description='FileMindDemo local server')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--root-path')
    parser.add_argument('--phase', choices=('A', 'B'), default='B',
                        help='A: development; B: execution tests and trials (default)')
    parser.add_argument('--reload', action='store_true', help='Auto-restart on Python edits (phase A only)')
    args = parser.parse_args(argv)
    if args.reload and args.phase != 'A':
        parser.error('--reload 仅允许在 --phase A 开发阶段使用')
    config_args = []
    if args.config is not None:
        config_args.extend(['--config', str(args.config)])
    if args.root_path is not None:
        config_args.extend(['--root-path', args.root_path])
    configuration = load_settings(config_args, service=True)
    if args.reload and configuration.WRITE_ENABLED:
        parser.error('--reload 要求 WRITE_ENABLED=false；写入执行测试请使用阶段 B')
    return args, configuration


# 供重载工作进程重新读取原启动参数，创建使用相同授权配置的应用。
def create_app_from_cli():

    _, configuration = startup_options(sys.argv[1:])
    return create_app(configuration)


# 读取启动参数并启动仅监听本机回环地址的 Uvicorn 服务。
def main():
    args, configuration = startup_options(sys.argv[1:])
    options = dict(host=HOST, port=PORT, proxy_headers=False, access_log=False, workers=1)
    if args.reload:
        uvicorn.run('app.main:create_app_from_cli', factory=True, reload=True,
                    reload_dirs=[str(STATIC_DIR.parent)], **options)
    else:
        uvicorn.run(create_app(configuration), reload=False, **options)


# 为 Uvicorn 的模块入口创建应用对象；这里只登记结构，锁和会话凭证在实际启动时初始化。
app = create_app()


if __name__ == '__main__':
    main()
