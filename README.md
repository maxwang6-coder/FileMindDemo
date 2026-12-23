# FileMindDemo

本机运行的个人文件检索与整理助手，依据《个人文件检索找回与整理助手开发手册》逐阶段开发。

当前实现 A0（本地安全入口）、A1 五步（安全扫描、身份协调、范围故障处理与报告）、A2（正文解析与版本切换）、A3（文件名/字符 TF-IDF 搜索、原文预览、Mac 打开）及 A4（周期轻扫、每日校验、文件级待办与页面新鲜度）。真实模型、跨语言语义检索、整理与恢复尚未实现。浏览器人工点击验收和用户独立练习仍待记录。

## 环境与首次安装

当前开发环境使用 Python 3.13、Vue 3、Element Plus、Vite。其他 Python 版本尚未在本文中声明为已验证。Node.js 使用用户级 nvm 统一管理，[.nvmrc](.nvmrc)固定本项目版本为 `24.22.3`，npm 使用该 Node 配套版本；`package.json` 保留工具链的最低兼容要求 `>=22.12.0`。

先按 [前端说明](docs/frontend.md#安装与构建)安装一次用户级 nvm，再在仓库根目录的本机交互终端执行：

```sh
nvm install
nvm use
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock.txt
sh scripts/frontend.sh ci
sh scripts/frontend.sh run build
```

已有可用的 `.venv` 和 `node_modules` 时无需每次重装。nvm 将每个 Node 版本安装在用户目录中，同版本可被多个项目共用；项目只保存版本声明，不复制 Node。依赖通过 npm 在本项目 `node_modules` 中独立安装，不使用 `npm install -g`。安装、构建、自动构建和前端测试共用辅助脚本，由它显式加载 nvm 并选择 `.nvmrc` 版本，不依赖 VS Code 继承的 PATH；缺少 nvm 或指定版本时明确报错，不自动下载安装或回退。Python 与前端依赖分别锁定于 `requirements.lock.txt` 和 `package-lock.json`。

## 启动与停止

```sh
source .venv/bin/activate
python -m app.main
```

打开 <http://127.0.0.1:8765>，将本机终端显示的 Session token 粘贴到网页。每次服务重启生成新 token，刷新页面也需要重新输入。用启动服务的终端按 `Ctrl+C` 停止。

手册验收的另一种启动方式：

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

两种方式一次只运行一种，使用相同的应用生命周期、鉴权和数据目录锁。需要 `--config`、`--root-path` 或开发重载时使用项目 CLI：

```sh
python -m app.main --phase A --reload
```

CLI 默认 `--phase B` 表示关闭重载的启动限制，不表示项目进入 B 阶段。开发重载会重启服务并更换 token。B 执行测试与试用不得启用 reload；不要直接为 Uvicorn 添加多 worker 或 reload 参数。

### 在 VS Code 中点击运行

后端：在左侧“运行和调试”选择 [启动配置](.vscode/launch.json)，点击“运行 → 以非调试方式运行”（`Control+F5`）。沿用配置中的项目虚拟环境、样例配置与启动参数，不启用断点调试。需要断点时改用绿色三角或 `F5`。启动后照常打开页面并填写会话 token；在对应终端按 `Ctrl+C` 停止，不要同时启动第二个服务。

前端：点击“终端 → 运行任务 → FileMind：构建前端”，或直接按 `Command+Shift+B`。该 [任务](.vscode/tasks.json)运行 `sh scripts/frontend.sh run build`，由辅助脚本加载 nvm 并选择 `.nvmrc` 版本，任务不写死 Node 安装路径。构建完成后任务退出；后端已运行时刷新网页即可，无需重启后端，也可以在后端运行期间另行构建。

首次运行需要先完成上述依赖安装及样例配置准备；点击运行不会自动安装依赖或创建样例。已有数据库且自动更新开启时，启动会先在后台轻扫已授权且未暂停的根，再构建搜索索引。前端有修改时先选择构建前端，再启动后端或刷新已运行的页面。已有调试配置也可通过“运行 → 以非调试方式运行”（`Control+F5`）直接运行。

## 配置与数据范围

没有本机配置时，默认 DATA_DIR 为仓库的 `data`，ROOT_PATH 未授权、云关闭、Mock、只读、最多 500 文件。无授权或无数据库时启动不扫描、不自动登记根。已有本机授权及数据库时，自动更新默认先执行启动轻扫；也可由本机 CLI 或鉴权后的网页主动完整刷新。

需要本机配置时，将 [配置模板](config.local.example.toml)复制为根目录的 `config.local.toml`，填写本机值。授权 ROOT_PATH 也可使用项目 CLI 的 `--root-path`。本机配置不提交 Git；不要在公开说明、截图或日志中填写真实个人路径。

DATA_DIR 保存程序数据，ROOT_PATH 指向允许读取的资料；两者必须分开。本机配置与数据库根登记已拒绝 DATA_DIR 位于资料根内、根路径或祖先包含符号链接。目录遍历跳过链接、排除目录与跨设备子目录；文件读取逐层不跟随链接，检查设备号、普通文件、稳定指纹与哈希，正文解析使用通过校验的应用快照。

### 添加资料目录与恢复旧位置

已鉴权页面的“资料目录授权”支持多个根：点击“添加资料目录”，在本机系统窗口选择，预览位置后确认；确认前不会扫描所选目录。目录改名、移动、设备/目录身份变化时，原根仍留在管理列表，用“找到新位置 / 重新确认”恢复，不再手改数据库。普通服务使用 SQLite 中已确认的多个根，旧 TOML ROOT_PATH 不会覆盖新位置或重新启用停用根；显式 CLI --root-path 仍限制该次调用。

“停止自动更新”保留授权；“清除派生索引”清理数据库索引并暂停；“停用此根授权”停止扫描/正文/打开访问，恢复必须重新选择确认。操作不移动或删除原文件。新增/恢复后还需完成完整核验，页面显示真实任务与报告，其他健康根仍可搜索。无桌面或系统窗口不可用时，停服务后使用 `.venv/bin/python -m scripts.roots --config <本机配置> list/preview/add/rebind/pause/resume/clear/disable`。完整参数和可照做的外部 DATA_DIR 练习见 [根授权与位置恢复](<docs/Root Authorization.md>)。

当前不读取 `.env` 授权目录；真实模型和密钥加载尚未接入，无需为 A0 填写 API key。

## 页面与接口

FastAPI 提供 Vite 构建后的 HTML、JavaScript 和 CSS，浏览器执行 Vue 页面，再请求同源 API，因此不需要另开前端服务器。

| 请求 | 鉴权 | 当前返回 |
| --- | --- | --- |
| `GET /` | 无需 token，仍校验 Host/Origin | 页面及只读、模型模式标签 |
| `GET /health` | 无需 token，仍校验 Host/Origin | `status`、`version` |
| `GET /api/status` | Bearer token | 会话状态及允许公开的模式字段 |
| `POST /api/scans` | Bearer 与 Idempotency-Key | root_id 与 verify_content；202 job_id，默认解析正文 |
| `GET /api/jobs/{id}` | Bearer token | 实际阶段、计数、错误与无正文报告 |
| `GET /api/scans/latest/{root_id}` | Bearer token | 当前授权根最近任务，不启动扫描 |
| `POST /api/search` | Bearer token | 当前有效文件与原文片段；默认最多 10 份，可指定正整数数量或全部 |
| `GET /api/files/{id}/preview` | Bearer token | 按 ID 复核当前原文与位置，不打开文档 |
| `POST /api/files/{id}/open` | Bearer token | 绑定内容/路径版本，Mac 打开或 Finder 定位 |

首页和 API 不返回真实资料根或模型密钥。所有 `/api` 路由要求 token。使用精确地址 `127.0.0.1:8765`，不要替换为 `localhost` 或其他端口。

## 修改前端与验证

修改前端后执行一次：

```sh
sh scripts/frontend.sh run build
```

或者另开终端执行 `sh scripts/frontend.sh run build:watch` 自动构建，之后刷新网页；现有后端终端无需重新启动。详情见 [前端说明](docs/frontend.md)。

运行现有测试前先构建页面：

```sh
sh scripts/frontend.sh run build
.venv/bin/python -m pytest -q
```

现有测试覆盖鉴权、Host/Origin、公开页面、进程锁、安全扫描、身份与版本、正文解析、引用分块、超时回收、事务回滚、搜索、失效引用、预览与假打开适配器。前端异步状态测试运行 `sh scripts/frontend.sh run test`。测试使用临时数据目录，不代表用户已独立掌握或浏览器人工验收已完成。测试结果必须以实际运行输出为准。

## 修改代码后的 Git 保存与上传

以下操作在仓库根目录执行，适用于已经初始化 Git 并连接 GitHub 远程仓库的项目。先在编辑器中保存文件（macOS 为 `Command+S`）；Git 记录的是磁盘上的内容。Git 命令不要求激活 Python 虚拟环境。

### 1. 查看本次修改

```sh
git status
git --no-pager diff
```

`git status` 显示已修改、未跟踪和已暂存的文件；`git diff` 查看已跟踪文件尚未暂存的具体修改。新文件的内容需直接打开检查，或暂存后检查。`--no-pager` 将内容直接输出，不用逐页按 Enter；普通 `git diff` 进入翻页界面后可按 `q` 退出。

提交前按修改范围验证：前端改动先构建，代码行为改动运行相关测试；需要完整检查时使用上文的构建与 pytest 命令。仅修改文档时检查内容、链接和命令即可。

### 2. 选择这次要保存的文件（暂存）

例如，本次只准备提交 README 的修改：

```sh
git add README.md
```

提交其他文件时，将 `README.md` 换成实际文件路径，也可在一条命令中列出多个路径。`git add` 把当时的文件内容放入“暂存区”，相当于准备本次提交的清单；之后再次修改该文件，需要重新 `git add` 才会纳入后续修改。

确认所有改动都属于本次提交时，也可以执行 `git add .`，它会暂存当前目录下未被忽略的新增、修改和删除。不要未经检查就全部暂存：`.gitignore` 不会阻止已跟踪文件中的敏感内容被提交。

### 3. 检查真正准备提交的内容

```sh
git status
git diff --cached --stat
git --no-pager diff --cached
```

`--cached` 查看暂存区与上一次提交之间的差异，也就是这次 commit 准备保存的修改。只看某个文件可执行：

```sh
git --no-pager diff --cached -- README.md
```

确认没有真实资料、个人绝对路径、token、API key、本机配置、数据库或运行日志。二进制文件的 diff 通常不展示内容，需要单独检查文件。若误暂存 README，可执行下面命令取消暂存，文件修改仍保留：

```sh
git restore --staged -- README.md
```

### 4. 保存到本地仓库（commit）

```sh
git commit -m "docs: 补充 Git 保存与上传教程"
git status
```

提交说明应换成这次实际做的事。`git commit` 只保存暂存区中的内容，形成一条本地历史记录，不会上传 GitHub；没有暂存的修改会继续留在工作目录。以后再次修改、add、commit，会在已有历史后追加新的提交，之前未 push 的提交也会保留。

### 5. 上传到 GitHub（push，可稍后执行）

如果当前分支已经设置远程跟踪关系：

```sh
git push
```

若提示当前分支没有 upstream，先用 `git remote -v` 确认 `origin` 指向自己的目标仓库，再执行：

```sh
git push -u origin HEAD
```

这会把当前分支推送到 `origin` 的同名分支，并设置跟踪关系，后续直接 `git push`。如果提示远程有本地没有的提交，先检查差异并合并或变基，不要直接使用强制推送。

上传后可以检查：

```sh
git status
git log -5 --oneline
```

`working tree clean` 只说明没有未提交的文件改动；本地仍可能有尚未上传的提交。设置跟踪关系后，`ahead ...` 表示比本地记录的远程分支多出提交。`up to date` 依据最近一次获取的远程信息，并不表示从未修改过代码。

日常顺序是：**保存文件 → 检查改动和验证 → add → 检查暂存内容 → commit → 按需 push**。commit 是保存本地版本历史，push 才是上传；不用为了关机而每次都 push。

## 文档与开发范围

- [开发守则](AGENTS.md)：AI 协作与安全约束。
- [项目规格](docs/spec.md)：当前行为、阶段范围及验收。
- [设计决策](docs/decisions.md)：实现选择及与手册的差异。
- [数据库字段说明](app/db.py)：当前八张表，schema 5；包括文件、任务、正文块、无全文诊断、新鲜度与根管理待办/授权事件。SQLite 无独立列 COMMENT，源码 SQL 注释不会自动显示在数据库查看器的字段备注栏。
- [A2 实现与入门解释](<docs/A2 Steps.md>)：从原文件到正文块的流程、核心函数、失败状态、测试与限制。
- [A3 实现步骤](<docs/A3 Steps.md>)：从正文索引到搜索结果、原文预览和 Mac 打开的流程与验证。
- [本机会话说明](docs/local-session.md)：启动、token 与进程锁细节。
- [学习记录](docs/learning.md)与[失败案例](docs/badcases.md)：持续积累理解和可复现问题。

## A1 第一步：数据库与样例

在项目根目录执行（本机已执行，不需要重复生成样例）：

```sh
.venv/bin/python -m scripts.init_db
.venv/bin/python -m scripts.seed_demo --dest ./demo_docs
```

初始化可重复执行；样例生成遇到已有目标、边界目录或本机配置就拒绝覆盖。生成 9 个手册样例和 4 个文件名边界样例、`fixture_manifest.json`，将样例目录登记为 root_id `demo`。这是样例登记，不是扫描。

数据库为 `data/filemind.sqlite3`；本机授权配置为 `data/config.local.demo.toml`，含个人路径，已被忽略。若要用这套样例配置启动：

```sh
.venv/bin/python -m app.main --config data/config.local.demo.toml
```

服务在同一个后台 worker 中先完成一次元数据轻扫、提交失效与待办，再构建搜索索引；后续待办经过稳定采样后处理。下一次周期检查从启动轻扫完成后约 30 秒开始，每日完整校验到期判断仍在周期检查中进行。存在数据库时服务启动会检查 schema version，不支持的版本拒绝启动，不自动重置数据库。只需手动更新时在本机 TOML 设置 AUTO_UPDATE_ENABLED=false，此时启动仅从数据库建索引，暂停根也不启动轻扫。

详见 [A1 实现步骤：第一步](<docs/A1 Steps.md#step-1>)。

## A1 第二步：只读清点文件元数据

```sh
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --metadata-only
```

输出 JSON，`mode=metadata_only`，列出相对路径、字节数、纳秒时间、设备号与 inode。当前只接纳普通 TXT/MD/PDF/DOCX 文件（扩展名不区分大小写），跳过隐藏项、排除目录、链接和其他类型。

必须在本机配置或 CLI 明确授权 ROOT_PATH，且它与数据库中 root_id 对应的路径、设备号一致，记录启用；数据库中的旧记录本身不能扩大本次授权。不带样例配置时，默认 ROOT_PATH 为空会被拒绝，也可用 `--root-path ./demo_docs` 明确授权。

该命令不读正文、不算哈希、不分配或改变 file_id、不更新数据库、不改 manifest，不打开网页或启动后台任务。MAX_FILES 超限或遍历失败时返回失败（`complete=false`、非零退出码），不返回一个冒充完整结果的截断列表。服务运行时先正常停止，再运行 CLI；不要删除锁文件。

详见 [A1 实现步骤：第二步](<docs/A1 Steps.md#step-2>)。

## A1 第三步：分块哈希与读取稳定性

```sh
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --verify-hash
```

本节的 `--verify-hash` 和下文正式扫描都会读取源文件字节：按 1MiB 更新同一个 SHA256 状态，比较读取前后设备号、inode、大小、mtime_ns，并复核路径当前仍指向同一文件。ctime/atime 不作为来源失效条件，仅 ctime 变化也不触发重复解析。发现其余指纹变化丢弃该次哈希，等待 1 秒重试一次；仍变化返回 unstable，sha256=null。

结果模式为 content_hashes。stable 表示本次读取通过检查，不等于正文 ready；failed、unstable、too_large 均不提供可用哈希。只要有一个候选未稳定读取，complete=false，命令返回非零退出码，其他稳定结果仍保留供诊断。

原哈希检查参数 `--verify-content` 已改名为 `--verify-hash`。A2 现在使用 `--verify-content` 扫描、解析并保存正文块；它会更新应用数据库，不是只读哈希检查别名。

默认每文件上限 20MiB，超限明确返回 too_large，不截断后计算哈希。需要调整时本机命令可增加 `--max-file-mib 30`；输入必须为正整数。文件读取权限不变，不解析正文、不上传资料、不修改文件或数据库、不改变 UUID。读取后的未来修改仍需后续版本校验。

详见 [A1 实现步骤：第三步](<docs/A1 Steps.md#step-3>)。该模式不写数据库。

## A1 第四步：身份协调与同步入库

```sh
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --sync
```

`--sync` 自动进行稳定哈希检查，并更新应用 SQLite 的 files 表；第五步已支持按范围隔离故障。新文件分配 UUID；同路径保留编号，内容变化增加 content_rev；旧路径消失后，唯一设备号/inode/哈希匹配且无硬链接歧义时保留编号并增加 path_rev。相同内容副本有不同编号。确认消失的旧记录标 missing，保留历史，不删除源文件。

`--metadata-only` 与 `--verify-hash` 两种检查不更新文件记录。同步不会重写 manifest，也不会修改源文件；WRITE_ENABLED=false 不妨碍更新应用自己的登记簿。运行中的服务持有同一 DATA_DIR 锁时，先停止服务再运行此命令。

第四步的身份规则见 [A1 实现步骤：第四步](<docs/A1 Steps.md#step-4>)；故障隔离和默认命令已由第五步完善，见下文。运行期间的自动更新已在 A4 接入。

## A1 第五步：范围故障、报告与页面

```sh
# 正式扫描，默认等同于 --sync；必须由本机配置授权目录
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo

# 使用页面扫描：先启动服务，再打开 http://127.0.0.1:8765 并输入终端 token
.venv/bin/python -m app.main --config data/config.local.demo.toml --phase A --reload
```

页面只可选已授权 root_id；点击“扫描目录”启动单后台 worker。A2 页面还会解析正文，显示真实处理阶段、解析成功/失败/不支持及文本块计数。一个目录不可读不影响其他目录；失败范围的旧记录 unavailable，只有成功完整枚举并复核消失才 missing。文件超限/读取失败/不稳定单独隐藏；MAX_FILES 总量超限或提交前状态变化整批不应用。

每次正式扫描保存 scan_id、UTC 起止时间、数量、错误码与报告，刷新页面可查看最近报告；服务重启不自动重放未完成任务。数据库迁移到 schema 2，保留 roots/files，新增 jobs/idempotency。旧 schema 1 会在服务启动、init_db 或正式扫描 CLI 持进程锁时迁移；未知版本仍拒绝，不重置数据。

正式扫描 JSON 的 mode=root_scan；部分成功 complete=false、applied=true，CLI 非零退出，已成功范围的结果仍保存。完全中止 applied=false。正式命令、页面与文件身份集成测试统一调用 scan_root；第四步旧同步入口及报告类型已删除。详见 [A1 实现步骤：第五步与验收](<docs/A1 Steps.md#step-5>)。A1 历史 schema 2 已由 A2 的已知迁移升级到 schema 3，保留原文件与扫描报告。

## A2：正文解析与引用位置

在本机终端先停止持有相同 DATA_DIR 的服务，再执行：

```sh
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --verify-content
```

该命令先做正式扫描和稳定 SHA256，再通过安全临时快照逐个启动解析子进程。TXT/MD 严格支持 UTF-8/BOM，PDF 只提取文本层，DOCX 按正文顺序提取段落和表格单元格。目标每块 800 字符、重叠 120，不跨来源块拼接；原文、规范化文本、页序或段落/表格位置分别保存。成功文件为 ready；错误文件无当前正文，其他健康文件继续处理。

解析副本和子进程结果位于项目根的 `temp/parse-*/`，不再放在 DATA_DIR。`temp/` 按需创建，已排除 Git 和扫描，不对外作为静态文件提供。正常、失败或超时结束后清理本次子目录，保留空的 temp 根目录和其他既有内容；不自动清除旧 DATA_DIR 残留副本。临时目录不能是符号链接，也不能放在当前资料授权根内。该调整只分离存储位置，不提供操作系统权限沙箱。

样例中 empty.pdf 和 broken.pdf 是有意准备的失败资料，因此解析整个样例集预期为 `complete=false, applied=true`，CLI 退出码 1；报告应显示 11 个正文成功文件、13 个文本块，以及空文本与损坏 PDF 的不同错误。该结果不代表用户已经人工验收。

网页 A4 将“扫描目录”统一改为“刷新索引”，发送 `verify_content=true`，先失效与稳定采样再执行正文流程；API 显式 false 仍完整哈希但不解析正文。CLI 默认/`--sync` 仍只同步文件登记，`--verify-hash` 与 `--metadata-only` 仍不写库；`--verify-content` 增加两次稳定采样。自动协调另见 A4。

解析上限可在本机 TOML 配置：`MAX_PDF_PAGES=200`、`MAX_TEXT_CHARS=200000`、`MAX_CHUNKS=20000`（全库）、`MAX_DOCX_UNCOMPRESSED_MIB=64`、`PARSE_TIMEOUT_SECONDS=30`。修改服务配置后重启；单文件字节上限继续使用 CLI 的 `--max-file-mib`，默认 20MiB。超限明确报错，不截断为成功。A2 不包含 OCR 或搜索；解析解释见 [A2 实现步骤](<docs/A2 Steps.md>)，后续已接入的搜索与预览见下文。

## A3：搜索、预览与打开

构建页面后，用已有本机授权配置启动服务并连接，选择授权根；未解析时先点“扫描目录”。在“找回文件”输入中文或英文线索，可选类型、修改时间下限；默认最多 10 个文件，可填写任意正整数或勾选“返回全部相关文件”。结果展示相对路径、版本、最后索引时间及最多两个原文片段；“查看原文”重新复核当前版本，“打开文件”或“在 Finder 中显示”由用户主动点击。

服务启动在自动更新开启时先轻扫，再从数据库后台构建搜索快照；A4 随后继续运行期协调。正文集合变化后才重建数值快照，仅改名/同哈希复用不必重新拟合。搜索本身仍只剔除失效正文，不自动扫描或写库。单字只能匹配文件名，文字相似不等于语义或跨语言理解。Mac 打开仅调用本机固定程序；自动测试使用假适配器，真实打开与浏览器人工验收仍待记录。搜索接口见 [A3 实现步骤](<docs/A3 Steps.md>)，自动更新见下文。

## A4：运行期间自动更新

本机 TOML 新增可选项，以下为默认值：

```toml
AUTO_UPDATE_ENABLED = true
LIGHT_SCAN_SECONDS = 30
FULL_VERIFY_SECONDS = 86400
STABLE_SAMPLE_SECONDS = 2
```

每次轻扫只观察元数据；发现变化先使旧正文失效，再由唯一 worker 在稳定采样后逐文件处理。每日完整哈希发现轻扫遗漏的变化；失败最多首次加两次自动重试，持续变化或预算耗尽后用“刷新索引”主动重试。应用关闭时不更新；恢复执行时补一次到期协调，不补齐所有错过的 tick。仅 ctime 变化不触发失效。页面每秒读取新鲜度，保留已显示结果与预览，仅标记受影响文件的旧内容，并提示“文件夹正在变化，搜索内容可能有误”。文件处理稳定且新索引发布后提示“新内容已可搜索”；点击“刷新结果”才重新搜索，不自动替换阅读内容。普通断网保留内容并警告，失去授权或断开会话仍清除。

需清理派生索引时先正常停止服务，再执行：

```sh
.venv/bin/python -m scripts.clear_index --config data/config.local.demo.toml --root-id demo
```

该命令只删除正文块和解析诊断，保留文件身份、根授权与任务历史，并暂停该根自动更新。原文件不删除；下次页面“刷新索引”恢复并重建。仅停止自动更新用 AUTO_UPDATE_ENABLED=false；撤销根授权需修改本机配置，清理索引不会撤销授权。

仅用新建临时自写 TXT 测量默认周期：`.venv/bin/python -m scripts.measure_freshness`。完整调用链、验收和新建练习配置见 [A4 实现步骤](<docs/A4 Steps.md>)。

公开仓库仅放源码、自写样例与脱敏结果。真实资料、密钥、数据库、缓存和运行日志保留本机；Git 提交前检查暂存差异。文件操作日志不等于备份，未来 B 阶段也必须先使用测试副本。
