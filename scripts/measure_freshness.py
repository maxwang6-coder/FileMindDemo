"""仅用新建临时自写 TXT，测量生产默认周期下的更新延迟，不读取现有资料。"""

import json
from pathlib import Path
import platform
import tempfile
import time

from app.config import Settings
from app.db import initialize_database, read_file_records
from app.jobs import ScanManager
from app.scan import scan_root
from app.schemas import SearchRequest


# 完整冷建一个 TXT 后启动热服务；修改发生在首个 30 秒 tick 前，最多观察 60 秒。
def main():
    with tempfile.TemporaryDirectory(prefix='filemind-a4-measure-') as directory:
        base = Path(directory).resolve()
        root = base / 'documents'
        root.mkdir()
        source = root / 'receipt.txt'
        source.write_text('退货期限 30 天', encoding='utf-8')
        settings = Settings(DATA_DIR=base / 'data', ROOT_PATH=root)
        initialize_database(settings)
        scan_root(settings, 'demo', verify_content=True)
        manager = ScanManager(settings)
        try:
            manager._worker.submit(lambda: None).result(timeout=10)
            source.write_text('退货期限 14 天', encoding='utf-8')
            started = time.perf_counter()
            stale_after = None
            ready_after = None
            while time.perf_counter() - started < 60:
                row = read_file_records(settings.DATA_DIR, 'demo')[0]
                elapsed = time.perf_counter() - started
                if row['status'] == 'stale' and stale_after is None:
                    stale_after = elapsed
                if row['status'] == 'ready' and row['content_rev'] == 2:
                    result = manager.search_index.search(SearchRequest(root_id='demo', query='退货期限'))
                    if any('14 天' in chunk['text'] for hit in result['hits'] for chunk in hit['chunks']):
                        ready_after = elapsed
                        break
                time.sleep(0.05)
            print(json.dumps({'platform': platform.platform(), 'processor': platform.processor(),
                              'python': platform.python_version(), 'files': 1, 'chunks': 1,
                              'light_seconds': settings.LIGHT_SCAN_SECONDS,
                              'stable_seconds': settings.STABLE_SAMPLE_SECONDS,
                              'mode': 'warm service, self-written UTF-8 TXT, real wall time',
                              'invalidated_after_seconds': stale_after,
                              'searchable_after_seconds': ready_after}, ensure_ascii=False, indent=2))
            if ready_after is None:
                raise SystemExit('未在 60 秒观测窗口内成为可检索状态')
        finally:
            manager.close()


if __name__ == '__main__':
    main()
