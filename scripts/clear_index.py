"""停服务后清除指定根的派生索引并暂停自动更新；永不删除源文件。"""

import argparse

from app.config import load_settings
from app.db import check_existing_database
from app.freshness import clear_index
from app.process_lock import data_directory_lock


# 只有本机参数可提供授权；取得同一数据目录进程锁后清理，不能与服务并行回填。
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--root-id', required=True)
    args = parser.parse_args()
    configuration = load_settings(['--config', args.config])
    with data_directory_lock(configuration.DATA_DIR):
        check_existing_database(configuration.DATA_DIR)
        clear_index(configuration, args.root_id)
    print('派生索引已清除，自动更新已暂停；原文件与身份登记保留。页面刷新索引可重新建立。')


if __name__ == '__main__':
    main()
