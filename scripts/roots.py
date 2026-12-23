"""本机根授权管理；服务运行时拒绝并行操作，永不修改源资料。"""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sqlite3

from app.config import load_settings
from app.db import DB_NAME, check_existing_database, initialize_database, read_database, database_session, utc_now
from app.process_lock import data_directory_lock
from app.root_grants import apply_operation, enqueue_operation, inspect_candidate, list_roots, read_operation


# 预览仅看目录属性；确认必须显式绑定预览中的设备/目录编号和旧授权版本。
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list')
    preview = commands.add_parser('preview')
    preview.add_argument('--path', required=True, type=Path)
    preview.add_argument('--root-id')
    for name in ('add', 'rebind'):
        command = commands.add_parser(name)
        command.add_argument('--path', required=True, type=Path)
        command.add_argument('--root-id', required=name == 'rebind')
        command.add_argument('--expected-rev', type=int, required=name == 'rebind')
        command.add_argument('--expect-dev', type=int, required=True)
        command.add_argument('--expect-ino', type=int, required=True)
        command.add_argument('--alias', required=True)
        command.add_argument('--confirm', required=True, action='store_true')
        command.add_argument('--idempotency-key', required=True)
    for name in ('pause', 'resume', 'clear', 'disable'):
        command = commands.add_parser(name)
        command.add_argument('--root-id', required=True)
        command.add_argument('--expected-rev', required=True, type=int)
        command.add_argument('--confirm', required=True, action='store_true')
        command.add_argument('--idempotency-key', required=True)
    args = parser.parse_args(argv)
    try:
        configuration = load_settings(['--config', args.config], service=True)
        with data_directory_lock(configuration.DATA_DIR):
            check_existing_database(configuration.DATA_DIR)
            cli_request = json.loads(json.dumps(vars(args), default=str))
            if hasattr(args, 'idempotency_key') and (configuration.DATA_DIR / DB_NAME).is_file():
                with read_database(configuration.DATA_DIR) as db:
                    prior = db.execute("SELECT response_json FROM idempotency WHERE scope='root_action' AND key=?", (args.idempotency_key,)).fetchone()
                    if prior:
                        receipt = json.loads(prior[0])
                        payload = json.loads(db.execute('SELECT payload_json FROM root_operations WHERE id=?', (receipt['operation_id'],)).fetchone()[0])
                        if payload.get('cli_request') != cli_request:
                            raise ValueError('idempotency_conflict')
                        print(json.dumps(read_operation(configuration, receipt['operation_id']), ensure_ascii=False))
                        return
            if args.command == 'list':
                print(json.dumps({'roots': list_roots(configuration)}, ensure_ascii=False))
                return
            if args.command == 'preview':
                candidate = inspect_candidate(configuration, args.path, replacing=args.root_id)
                previous = next((r for r in list_roots(configuration) if r['id'] == args.root_id), None)
                if args.root_id and previous is None:
                    raise ValueError('unknown_root')
                print(json.dumps({'candidate': candidate, 'previous': previous,
                                  'notice': '仅预览，未授权；请按观察到的 dev/ino 和旧 binding_rev 明确确认。'}, ensure_ascii=False))
                return
            payload = {'root_id': args.root_id, 'expected_rev': args.expected_rev, 'source': 'cli', 'cli_request': cli_request}
            if args.command in ('add', 'rebind'):
                candidate = inspect_candidate(configuration, args.path, replacing=args.root_id if args.command == 'rebind' else None)
                if (candidate['dev'], candidate['ino']) != (args.expect_dev, args.expect_ino):
                    raise ValueError('preview_changed')
                payload.update(candidate=candidate, alias=args.alias)
                if args.command == 'add':
                    payload['new_root_id'] = args.root_id
                    payload['root_id'] = None
            initialize_database(replace(configuration, ROOT_PATH=None))
            receipt, created = enqueue_operation(configuration, args.command, payload, args.idempotency_key)
            if created:
                try:
                    result = apply_operation(configuration, receipt['operation_id'])
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    with database_session(configuration.DATA_DIR) as db:
                        db.execute("UPDATE root_operations SET state='failed',error_code='root_confirmation_failed',finished_at=? WHERE id=?", (utc_now(), receipt['operation_id']))
                    raise
                if result.get('verification_job_id'):
                    from app.scan import scan_root
                    scan_root(configuration, result['root_id'], scan_id=result['verification_job_id'],
                              verify_content=True, stable_sample_seconds=configuration.STABLE_SAMPLE_SECONDS,
                              acquire_process_lock=False)
            print(json.dumps(read_operation(configuration, receipt['operation_id']), ensure_ascii=False))
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        parser.exit(1, '根管理未完成：请核对预览属性/版本、配置及目录权限，并确认已停止使用同一 DATA_DIR 的服务。\n')


if __name__ == '__main__':
    main()
