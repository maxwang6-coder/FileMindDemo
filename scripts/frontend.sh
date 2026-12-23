#!/bin/sh
# npm 启动包装：由用户级 nvm 选择 .nvmrc 中的 Node 及配套 npm，依赖仍安装在本项目。
set -eu
project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$project_dir"
export NVM_DIR="${NVM_DIR:-$HOME/.nvm}"
if [ ! -s "$NVM_DIR/nvm.sh" ]; then
    echo '未找到 nvm。请先按 README 安装用户级 nvm，再在项目根目录执行 nvm install。' >&2
    exit 1
fi
# nvm 是第三方 shell 函数；加载及切换期间不对其内部变量启用 nounset。
set +u
. "$NVM_DIR/nvm.sh" --no-use
if ! nvm use --silent; then
    echo '项目所需 Node.js 尚未安装。请在项目根目录执行 nvm install，然后重试。' >&2
    exit 1
fi
set -u
exec npm "$@"
