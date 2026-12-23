# Vue 前端

前端使用 Vue 3、Element Plus 和 Vite。后端继续使用 FastAPI。
Element UI 主要用于 Vue 2，因此本项目安装 Vue 3 对应的 Element Plus。

## 文件位置

- `app/static/index.html`：Vue 入口页面，保留后端填写的模式标签。
- `app/static/src/App.vue`：页面组件、token 连接、授权根选择、扫描报告、搜索筛选、结果与原文预览。
- `app/static/src/main.js`：加载 Vue、组件样式并挂载页面。
- `app/static/src/style.css`：页面布局和颜色。
- `package.json` / `package-lock.json`：前端依赖和锁定版本。
- `vite.config.js`：把源码构建到 `app/static/dist/`。

浏览器只访问构建产物，不直接执行 `.vue` 文件。原来的 `session.js` 已由 Vue 组件替代。
构建产物、node_modules、.tools 不提交 Git；前端源码和 package-lock.json 提交 Git。

## 安装与构建

Node.js 由用户级 [nvm](https://github.com/nvm-sh/nvm)统一管理，同一版本只安装一次供多个项目共用；项目 [.nvmrc](../.nvmrc)固定为 `24.22.3`，npm 随该版本提供。JavaScript 依赖通过 npm 安装在本项目 node_modules；Python 依赖仍位于 .venv。切换 Node 管理方式不修改或升级 package-lock.json 中的依赖。

新电脑先安装一次 nvm（已有时跳过克隆），并将下面两行加载配置加入 `~/.zshrc`，以便新终端可以使用 nvm：

```sh
git clone --depth 1 --branch v0.41.0 https://github.com/nvm-sh/nvm.git "$HOME/.nvm"
export NVM_DIR="$HOME/.nvm"
. "$NVM_DIR/nvm.sh"
```

其中需加入 `~/.zshrc` 的是 `export NVM_DIR=...` 和加载 `nvm.sh` 两行，克隆命令只执行一次。更多安装方式及目录自动切换见 [nvm 官方说明](https://github.com/nvm-sh/nvm#deeper-shell-integration)。本机已经配置 zsh 进入带 `.nvmrc` 的项目时自动切换，离开该范围后恢复 nvm 默认版本；缺少版本只提示 `nvm install`，不自动下载。新电脑未配置目录钩子时，进入项目后运行 `nvm use`。

安装依赖、构建、自动构建和前端测试统一调用 `scripts/frontend.sh`。脚本显式加载 `${NVM_DIR:-$HOME/.nvm}/nvm.sh` 并执行 `nvm use`，即使 VS Code 的旧 PATH 指向别的 Node 版本也会选择本项目版本；缺少 nvm 或所需版本时明确失败，不自动安装、不回退到全局或项目私有 Node。

```sh
# 安装 .nvmrc 指定版本；用户目录中已有同版本时直接复用
nvm install
nvm use
# 首次下载项目或更新锁文件后，按锁定版本安装依赖
sh scripts/frontend.sh ci
# 构建网页
sh scripts/frontend.sh run build
# 启动后端
.venv/bin/python -m app.main
```

终端已经通过 `nvm use` 选择项目版本时，也可以直接使用 `npm ci` 和 `npm run build`；VS Code 任务及自动化命令推荐使用统一脚本。项目依赖不使用 `npm install -g`；npm 的下载缓存可以共用，但各项目的 node_modules 和锁文件独立。
当前本机已完成安装与首次构建，无须每次重装依赖。

打开 http://127.0.0.1:8765，粘贴本机终端中的 token。
不要双击 index.html，也不需要另开 Vite 开发服务器或开放 CORS。
前后端始终使用相同的协议、主机和端口。

## 开发时更新页面

```sh
sh scripts/frontend.sh run build:watch
```

另一个终端运行后端。前端源文件保存后会自动重新构建，手动刷新网页查看。
刷新会清除页面会话，需重新输入 token。停止监测构建时按 Ctrl+C。
单次修改也可以运行 `sh scripts/frontend.sh run build`，不需要开启监测。

## 安全约束

- token 仅在组件内存中保存；通过 Authorization: Bearer 传递。
- 不写入 URL、cookie、localStorage、sessionStorage 或 console。
- 断开、页面离开和组件卸载时清除会话和报告，取消页面请求及任务轮询；不强行取消已受理后台扫描。
- 前端接收模式标签、当前授权根的 ID/别名与鉴权后的扫描报告，不接收模型密钥或根的绝对路径，没有任意路径授权输入。
- 浏览器使用本地打包的脚本与样式，不依赖外部 CDN。
- 为 Element Plus 运行时布局允许内联样式；脚本策略仍只有 self，不允许内联脚本或 unsafe-eval。

运行 Python 安全测试前先构建前端：

```sh
sh scripts/frontend.sh run build
.venv/bin/python -m pytest -q
```

扫描页面的运行、任务协议与验收统一见 [A1 第五步](<A1 Steps.md#step-5>)。

A2 后点击“扫描目录”同时提取正文并保存本机文本块；页面显示真实的哈希/解析/保存阶段，以及正文成功、失败、不支持和块数。空文本 PDF 明确提示尚不支持正文检索；扫描报告不包含全文。A2 尚无搜索或正文预览页面，详见 [A2 实现步骤](<A2 Steps.md>)。构建和 API 工程测试不能替代浏览器人工点击验收。

A3 已增加独立的搜索栏、筛选、候选列表与原文预览，见 [A3 实现步骤](<A3 Steps.md>)。默认最多 10 个文件，可填写任意正整数数量，或勾选返回全部相关文件；页面只发送 root_id 和受限条件，不提供任意路径。文件名精确匹配优先，正文按相关度排序，每文件最多两个片段。英文忽略大小写；不承诺跨语言或语义理解。单字只能匹配文件名。

原文使用 Vue 文本插值，文件中的 HTML 不会作为页面代码执行。修改条件、切根或断开会话立即清除旧结果并取消请求，查询序号阻止慢响应覆盖新搜索。预览/打开绑定卡片所见版本；文件变化时提示扫描并重新搜索。搜索本身不会自动扫描或更新资料记录。测试使用真实 Vue ref/watch 与模拟网络运行页面脚本：

```sh
sh scripts/frontend.sh run test
```

这类测试验证参数及异步页面状态，不替代真实浏览器排版、系统文件打开及用户操作验收。

## 历史：全局 Node/npm 切换验证（2026-11-16，已由 nvm 方案替代）

环境加载统一放在 `scripts/frontend.sh`，构建任务、依赖安装、构建监测和前端测试共享同一入口；没有保留项目 Node 回退，也不硬编码全局安装版本。后端缺少前端构建产物时，提示同一脚本命令。切换全局 Node 不要求修改 Python 启动配置、Vite 配置或 npm 锁文件。

实际验证：将继承 PATH 限制为 `/usr/bin:/bin` 后，脚本成功加载登录环境并完成前端构建，前端测试6 passed；禁止再次加载登录环境且 PATH 仍缺少 Node 时，脚本按预期报错退出，不循环重试。公开页面回归测试6 passed、1条既有 Starlette/httpx 弃用提示；任务 JSON、脚本语法、编辑器检查和 `git diff --check` 通过。未重新安装依赖、运行长期 watch 或执行全量 Python 测试。

## nvm 方案验证（2026-11-16）

本机已安装 nvm 0.41.0、Node 24.22.3 及配套 npm 11.19.1；实际 Node/npm 路径均属于 nvm 的该版本，npm root 指向项目 node_modules。最小继承 PATH 下构建成功、前端测试6 passed；缺少 nvm 或指定版本时错误路径验证通过。原全局 PATH 加载方案已由显式 nvm 选择替代，详见 [D26](decisions.md#d26-用户级-nvm-与项目-node-版本声明-2026-11-16)。
