"""按文件 ID 复核本机来源；打开仅由 POST 主动调用，不接受网页磁盘路径。"""

from pathlib import Path
import subprocess
import sys

from app.db import StaleReference, current_file, read_file_evidence, read_file_record, root_binding
from app.config import Settings
from app.schemas import OpenRequest


class OpenFailed(Exception):
    pass


# 只序列化可公开的相对路径与版本，绝不返回授权根绝对路径。
def file_metadata(record: dict) -> dict:
    return {'file_id': record['id'], 'display_name': Path(record['relpath']).name,
            'relpath': record['relpath'], 'content_rev': record['content_rev'],
            'path_rev': record['path_rev'], 'status': record['status']}


# 取得当前原文预览并复核调用方版本；无正文文件明确返回原因，不虚构引用。
def preview_file(configuration: Settings, file_id: str, *, content_rev: int | None = None,
                 path_rev: int | None = None, binding_rev: int | None = None) -> dict:
    initial = read_file_record(configuration.DATA_DIR, file_id)
    grant = root_binding(configuration.DATA_DIR, initial['root_id']) if initial else None
    record, blocks = read_file_evidence(configuration, file_id)
    if ((content_rev is not None and content_rev != record['content_rev'])
            or (path_rev is not None and path_rev != record['path_rev'])):
        raise StaleReference('stale_reference')
    if root_binding(configuration.DATA_DIR, record['root_id']) != grant or (binding_rev is not None and binding_rev != grant[-1]):
        raise StaleReference('root_binding_changed')
    if record['status'] == 'ready' and not blocks:
        raise StaleReference('current_content_unavailable')
    return {**file_metadata(record), 'chunks': [public_chunk(block) for block in blocks],
            'reason': None if blocks else 'body_not_available'}


# 展示原文与来源位置，不将 normalized_text 当作原文或暴露内部诊断数据。
def public_chunk(block: dict) -> dict:
    return {'chunk_id': block['id'], 'text': block['text'], 'locator': block['locator'],
            'content_rev': block['content_rev'], 'start_char': block['start_char'],
            'end_char': block['end_char'], 'indexed_at': block['indexed_at']}


# Mac 只调用固定程序及独立参数，限制期限、不捕获可能含用户路径的程序输出。
def mac_open(path: Path, action: str) -> None:
    if action not in ('open', 'reveal'):
        raise ValueError('unknown_action')
    if sys.platform != 'darwin':
        raise OSError('platform_not_supported')
    args = ['/usr/bin/open'] + (['-R'] if action == 'reveal' else []) + [str(path)]
    subprocess.run(args, shell=False, check=True, timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# 打开绑定用户所见的正文/路径版本，并允许测试注入假适配器，绝不自动重试打开。
def open_file(configuration: Settings, file_id: str, request: OpenRequest, adapter=mac_open) -> dict:
    record, path = current_file(configuration, file_id)
    grant = root_binding(configuration.DATA_DIR, record['root_id'])
    if request.binding_rev is not None and request.binding_rev != grant[-1]:
        raise StaleReference('root_binding_changed')
    if request.content_rev != record['content_rev'] or request.path_rev != record['path_rev']:
        raise StaleReference('stale_reference')
    current_file(configuration, file_id, expected=record)
    if root_binding(configuration.DATA_DIR, record['root_id']) != grant:
        raise StaleReference('root_binding_changed')
    try:
        adapter(path, request.action)
    except (OSError, subprocess.SubprocessError):
        raise OpenFailed('open_failed') from None
    return {'file_id': file_id, 'action': request.action, 'opened': True}
