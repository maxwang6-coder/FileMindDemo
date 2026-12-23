# FileMind 根授权与位置恢复

本功能延续 A 阶段只读资料规则。产品不改名、不移动、不删除资料，也不写身份标记文件。授权的是用户确认的逻辑资料集合；系统没有证明新位置与旧位置在物理上完全相同。

## 使用体验与入口

过去根路径与 dev 必须同时匹配单一 ROOT_PATH，异常根被过滤出列表；设备号改变时用户只能看到没有可用根。现在已鉴权页面有“资料目录授权”，显示全部登记：位置可用、原位置未找到、不可访问、设备/目录身份变化、授权停用。异常根的管理信息与历史扫描报告仍可看，正文与打开访问仍拒绝。

| 需求 | 页面动作 | 结果 |
| --- | --- | --- |
| 新增第二个目录 | 添加资料目录 → 系统窗口选择 → 填别名 → 确认授权并核验 | 新 root_id，持久授权，完整核验；原根继续可用 |
| 路径不变、设备信息变化 | 找到新位置 / 重新确认 → 重新选当前目录 → 看旧/新设备与目录编号 → 确认 | 同 root_id，新绑定版本，旧正文失效，再核验 |
| 根目录改名或移动 | 在旧根条目选择新位置并确认 | 同 root_id；旧路径仍在时明确提示停止使用旧绑定 |
| 不想后台更新 | 停止自动更新 | 保留授权与当前索引，手动刷新仍可用 |
| 清掉索引 | 清除派生索引，再确认 | 清除 chunks/解析诊断并暂停；保留文件身份、授权、扫描/管理历史，不删除源文件 |
| 不再允许程序读取这个根 | 停用此根授权，再确认 | 停扫描/正文/打开，清除当前派生正文；恢复必须重新选择确认 |

异常根不会被当成全库删除；目录丢失、权限失败与 confirmed missing 不同。每根显示真正的核验待办、最近整根完整成功时间及错误提示，不编造进度。目录核验成功前不能把“授权已保存”说成“索引全部最新”。

普通文件修改仍沿用已实现的“保留页面阅读副本并标记过时”交互；根重绑/停用使原授权上下文失效，页面会清除该根旧卡片与预览。切根、断开也清理。鉴权前不会公开本机路径。

## 授权来源与启动兼容

- SQLite roots 是服务运行时的授权事实来源。`load_settings(..., service=True)` 开启内部 USE_SAVED_ROOTS；这个内部字段不能从 TOML 输入。普通 `python -m app.main --config ...` 和直接 Uvicorn 入口使用已确认多根。
- 旧 TOML ROOT_PATH 作为位置提示保留，不每次请求否决第二个根、不因重启恢复旧路径或启用停用根。服务配置加载允许旧位置不存在、不可访问或已变链接，实际访问仍按数据库绑定逐层核验；语法、类型、DATA_DIR 和目录隔离危险配置仍拒绝。没有数据库时普通启动不建授权根。
- 普通 `load_settings()`、现有扫描 CLI 仍保留单次显式根范围；CLI `--root-path` 不因其他 roots 行扩大授权。服务若显式传入 --root-path 也保持这个范围，新增不同位置应使用不带该覆盖的普通多根启动方式。
- 本机 roots 管理 CLI 使用保存的授权并要求明确动作/目标/预览属性，服务运行时必须因 DATA_DIR 进程锁拒绝。旧 init_db 正常登记/迁移行为保留，仍不自动覆盖不同路径、设备或已观察 inode。
- 启动已接受的 A4 行为保留：有库时唯一 worker 先轻扫有效且未暂停的根，再建索引；关闭自动更新不轻扫。旧 queued/running 扫描与根管理操作标 interrupted，不重放；旧选择会话因仅在内存而消失。
- 首次没有库时，只启动选择会话；取消不建库。明确点击确认后才初始化空应用表并登记管理任务；不是自动授权 TOML 提示中的资料根。

## 真实调用链与锁

```text
已鉴权页面 POST /api/root-selections（仅旧 root_id/expected_rev 或空对象）
  → RootSelections.start：会话幂等、单活跃窗口、频率/容量限制
  → filemind-picker 独立交互线程：MacFolderPicker.choose
      固定 /usr/bin/osascript -e <choose folder 脚本>，shell=False，最多 120 秒
      取得所选路径 → inspect_candidate 只查目录/祖先属性与重叠边界
  → GET 选择回执：ready/cancelled/failed；五分钟过期
用户预览后 POST /api/root-confirmations（selection_id、alias、Idempotency-Key）
  → claim：原子占用选择，取消与确认不能同时成功
  → 接单锁 + 短 SQLite 事务：root_operations queued、幂等回执
  → 唯一扫描 worker 的 _root_operation 等待安全执行点
      change_lock → apply_operation 的一个短事务
        重查候选 path/dev/ino、旧 binding_rev、隔离和重叠
        更新/新增 roots；清除旧 chunks、失效旧文件位置版本与旧待办
        在同事务登记完整核验 scan job、成功管理事件及旧绑定摘要
      → 丢弃该根派生快照 → 重建可用快照
      → 同一 worker 接着 _run 完整核验，保留原暂停意愿
      → 稳定采样、哈希、必要解析、正文事务与快照发布
页面轮询管理回执、根状态及 A4 新鲜度；用户主动搜索/刷新结果
```

选择窗口不占扫描 worker、不持 change_lock 或 SQLite 写事务；HTTP 不等待选择或长扫描。管理接单锁只保护登记/幂等/关闭，和原扫描接单协议一致；实际授权与资料状态变更由 change_lock 下的唯一 worker 执行。SQLite 连接在线程内创建，WAL、foreign_keys、busy_timeout 沿用，不靠增加超时掩盖死锁。快照锁仅交换/取得不可变引用，不等待旧查询结束。

停机先关闭选择接单、杀掉当前选择子进程并等待交互线程退出，再关闭扫描管理器、等待已受理管理动作与其核验收尾，最后释放进程锁。选择器失败/超时不扫描、不建立授权，异常正文与路径不透传到普通错误。

## 数据、迁移与并发保护

schema 4→5 增加 roots.alias/ino/binding_rev/grant_source/confirmed_at、jobs.binding_rev，以及 root_operations。后者同时保存管理待办与无正文事件（queued/running/succeeded/failed/interrupted、目标/旧新绑定摘要、结果、错误、时间）；复用 idempotency 表，不另造全文历史表或备份库。成功事件与绑定变更同事务提交；失败不半重绑。

1→2→3→4→5 逐级迁移；旧文件 UUID、版本、chunks、诊断和扫描报告保留。迁移仅在旧路径安全且 dev 仍匹配时采集新 ino 观察值，来源标为 legacy；不接受已经改变的设备，不自动启用根。无法安全采集时 ino=null，须重新确认；未知版本拒绝。

| 对象/动作 | 保持 | 变化/校验 |
| --- | --- | --- |
| 新增根 | 其他根的全部身份 | 新 root_id、绑定版本 1、独立快照 |
| 根重新确认/换位置 | root_id、既有相对路径文件 ID、哈希诊断/扫描历史 | binding_rev +1；旧 chunks 清除，文件 stale；path_rev +1 使旧版客户端的打开/预览失效 |
| 设备号单独变化 | 不声称文件已改名，不直接改 files.dev/ino | 仍是授权绑定确认；path_rev 的增加表示旧位置授权引用失效，扫描改名计数不因此增加 |
| 新位置同相对路径、同稳定哈希 | file_id、content_rev | 刷新真实 dev/ino 等来源信息；旧块已清除时重新解析，不保留历史全文来强行复用 |
| 新位置正文不同 | file_id、root_id | 真实哈希变化才增加 content_rev；不会每次重试无依据地增版 |
| 新位置文件缺失 | 历史登记 | 仅完整成功枚举并复核消失范围后 missing；不可访问为 unavailable |
| 跨设备且内部文件也改名 | 无法仅用旧 inode/hash 证明改名 | 相对路径优先；无既有唯一同设备证据的新相对路径建立新 ID，不合并同内容副本 |
| 已排队旧任务 | 完成历史 | 重绑/停用时未完成任务 interrupted；开始和提交检查 binding_rev，不能回填 |
| 旧查询 S1 | 查询仍可持有旧引用 | 返回前根绑定版本及文件行复核；旧正文、旧名称卡片不能越过根授权失效 |

搜索现在按 root_id 保存独立快照/来源版本/状态；第二个根不会覆盖第一个。被停用或重绑的根派生引用丢弃，其他根仍可检索。新搜索响应和卡片含 binding_rev；前端预览/打开携带该版本。旧客户端仍受 path_rev 失效保护。文件/根检查后仍可能被外部再次改变，未声称原子文件系统快照或防御同账号恶意并发替换。

## API 和 CLI

所有下列 API 均保留 Bearer、Host、Origin 校验、同源和 no-store；所有 POST 都要求 Idempotency-Key。网页不得提供任意路径字段。

| 方法 | 入口 | 用途 |
| --- | --- | --- |
| GET | /api/roots | 含有限本机位置的管理列表，包括异常/停用根 |
| GET | /api/roots/{root_id}/report | 无正文历史扫描报告，异常根也能读取 |
| POST | /api/root-selections | 请求原生选择；空对象新增，root_id/expected_rev 恢复旧根 |
| GET | /api/root-selections/{selection_id} | 当前会话选择结果，GET 不弹窗 |
| POST | /api/root-selections/{selection_id}/cancel | 取消尚未确认的 ready 选择，使其失效 |
| POST | /api/root-confirmations | selection_id + alias，接单后返回 operation_id |
| POST | /api/roots/{root_id}/actions | action=pause/resume/clear/disable + expected_rev |
| GET | /api/root-operations/{operation_id} | 受理结果与结构化失败，不公开内部候选载荷 |

选择编号不可猜测，仅保留本次会话内存，五分钟后失效。只有一个活跃原生窗口，两秒至多新建一个申请，每次服务会话最多保留 64 个选择回执。已发起同键请求返回同回执，不再弹窗；确认同键重发即使重启也返回原持久结果，不重放旧操作。别名校验并按文本渲染，不用 v-html。选择器失败时页面提供重试或 CLI 说明。

正式本机命令为 `python -m scripts.roots --config <本机TOML> <子命令>`：list、preview、add、rebind、pause、resume、clear、disable。恢复停用根使用 rebind，没有绕过系统选择/CLI 确认的直接 enable。preview 只看目录属性、不授权；add/rebind 必须给预览时的 expect-dev/expect-ino，rebind 还必须给旧 expected-rev；所有变更要求 --confirm 和 --idempotency-key。不兼容旧设备的 init_db 仍拒绝覆盖，并提示此入口。

系统选择采用 Apple 官方 [choose folder](https://developer.apple.com/library/archive/documentation/LanguagesUtilities/Conceptual/MacAutomationScriptingGuide/PromptforaFileorFolder.html) 和 [POSIX path](https://developer.apple.com/library/archive/documentation/LanguagesUtilities/Conceptual/MacAutomationScriptingGuide/ReferenceFilesandFolders.html)。本轮没有真实弹窗；无桌面、权限拒绝或非 Mac 时应使用 CLI，不回退网页任意路径框。现有系统/隐藏/包/外部与网络目录排除、祖先链接、DATA_DIR/temp 隔离仍保留；没有因此承诺支持 /Volumes 或 /Network。

## 本机验收与独立练习（待用户亲自操作）

在仓库根目录执行。以下创建全新的自写练习，DATA_DIR 在两个资料根之外；不改原 demo_docs。若 8765 已被其他服务使用，请先由你自己正常停止该服务，本文命令不会替你停服务。

```sh
practice_base=$(mktemp -d /private/tmp/filemind-roots.XXXXXX)
printf '%s\n' "$practice_base"
mkdir "$practice_base/receipts" "$practice_base/notes"
printf '退货期限 30 天\n' > "$practice_base/receipts/receipt.txt"
printf 'Eigenvalues and eigenvectors\n' > "$practice_base/notes/notes.txt"
printf 'DATA_DIR="%s/data"\n' "$practice_base" > "$practice_base/local.toml"
.venv/bin/python -m scripts.init_db --config "$practice_base/local.toml"
.venv/bin/python -m app.main --config "$practice_base/local.toml" --phase A
```

浏览器连接本机地址并输入终端 token。添加 receipts，再添加 notes；确认列表同时保留两个根，分别搜索“退货期限”和“eigen”，刷新报告检查真实结果。新根核验未结束时不要把受理成功当解析完成。

终端运行服务时，在另一个终端先将 practice_base 设置成前面实际打印/使用的目录路径，再只编辑自己的练习文件：

```sh
printf '退货期限 14 天\n' > "$practice_base/receipts/receipt.txt"
```

等待轻扫，旧片段保留并标记过时，新内容可搜索后点击刷新结果。再由你手动将练习 receipts 目录改名或移动到另一个练习位置：旧根应显示未找到，在同一条目重新选择新位置并确认；root_id 保持，文件身份/内容版本按真实内容保留，旧预览/打开请求不再有效。notes 根继续搜索。暂停/恢复自动更新、清除索引、停用和重新确认分别试一次，查看各自效果；确认源文件仍在且字节未被产品改动。

正常 Ctrl+C 停止服务后可练习 CLI；同一个 shell 若还保存着 practice_base，可以直接运行：

```sh
.venv/bin/python -m scripts.roots --config "$practice_base/local.toml" list
.venv/bin/python -m scripts.roots --config "$practice_base/local.toml" preview --path "$practice_base/notes"
```

要练习 CLI 新增，用一个新的自写目录，不重复新增已登记 notes：

```sh
mkdir "$practice_base/third"
printf '这是一份 CLI 自写练习\n' > "$practice_base/third/practice.txt"
.venv/bin/python -m scripts.roots --config "$practice_base/local.toml" preview --path "$practice_base/third" > "$practice_base/preview.json"
expected_dev=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["candidate"]["dev"])' "$practice_base/preview.json")
expected_ino=$(.venv/bin/python -c 'import json,sys; print(json.load(open(sys.argv[1]))["candidate"]["ino"])' "$practice_base/preview.json")
.venv/bin/python -m scripts.roots --config "$practice_base/local.toml" add --path "$practice_base/third" --root-id practice3 --alias 'CLI练习' --expect-dev "$expected_dev" --expect-ino "$expected_ino" --confirm --idempotency-key practice3-add
```

相同命令原样重跑返回同一事件，不重复登记。要恢复某个旧根，先 `list` 取得 root_id/binding_rev，再 `preview --path <新位置> --root-id <旧编号>`；运行 `rebind` 时给相同的 --root-id、--expected-rev、预览的 --expect-dev/--expect-ino、--alias、--confirm 和新 --idempotency-key。不要凭空猜版本或把同内容目录当已被系统证明是原目录。

独立练习目标：能够分辨“新增独立根”和“确认旧根新位置”，以及“暂停自动更新”“清除索引”“停用授权”。本文不代表用户已完成或掌握。

## 检查与限制

自动化只使用 tmp_path、自写内容、假选择器和可控 Event，不对真实资料 chmod、不实际弹原生窗口、不调用模型。浏览器真实点击、真实 Mac 系统授权弹窗、用户独立练习单独待验收；模拟设备号变化不代表已经测试真实卸载/重挂载。

按需求验收的工程证据：

| 项 | 结果与证据 |
| --- | --- |
| 1 旧库迁移/兼容 | 原 v1/v2/v3 迁移夹具补齐真实旧结构；新 v4→5 用例保留文件和报告，设备不符不采集 ino；未知版本沿用既有拒绝回归 |
| 2 异常根可管理 | 模拟 dev/ino 改变、真实测试目录改名、注入权限失败；异常根仍列出并可查无全文报告，另一健康根可搜 |
| 3 选择边界 | 取消、过期、陌生会话选择、HTTP 路径注入、候选替换均拒绝；预览禁止调用枚举；未确认不建根 |
| 4 身份与版本 | 同路径设备确认、改名、旧路径仍存在时重绑，保留 root/file ID 与同哈希 content_rev；旧 path_rev/binding_rev 的预览/打开拒绝；模拟旧 files.dev 同时改变 |
| 5 失败隔离 | 链接、DATA_DIR/temp 包含边界、权限注入；SQL trigger 故障证明重绑回滚，旧正文和文件行保留 |
| 6 并发/旧工作 | Event 控制旧 S1 的正文/名称查询，在重绑或停用后释放，均不能返回；旧排队 scan 被中断，提交前根版本变化拒绝整批；清除后旧文件待办不能回填 |
| 7 幂等/竞争/重启 | 同键确认只增一次版本/事件；两个相同旧版本的排队确认只有一个成功；遗留管理操作重启中断，不重放 |
| 8 源资料不变 | 两根添加前后源文件哈希相同；清除前后哈希相同，重绑不调用文件移动函数；测试中的 rename 是准备动作 |
| 9 前端 | 两根选择列表、确认仅提交编号/别名、确认网络重试复用幂等键、旧响应拒绝、异常根保留、首个新根启动轮询、取消通知后端；根绑定变化清旧副本，普通更新仍保留阅读副本 |
| 10 CLI/线程/关闭 | 实际 argparse preview/add/list 与幂等、服务进程锁拒绝；原生适配器假进程验证固定脚本、超时 kill/reap、关闭回收、非 Mac CLI 提示；阻塞选择时 health/search 响应 |

关键测试如何证明安全：

- `test_old_query_cannot_cross_root_rebind`：先生成 receipt 的“退货期限 30 天”、建立 S1；在真实 _rank 入口用 Event 暂停搜索。后台完成重绑或停用后再放行，分别用正文查询和文件名查询断言旧请求抛出 StaleReference/PermissionError。这证明指定交错不会返回旧正文或旧名称卡片，不证明检查后源文件不再改变。
- `test_queued_old_scan_cannot_refill_rebound_root`：用 Event 暂停唯一 worker，先排重绑，再受理绑定旧版本的手动 scan；HTTP health 和旧合法根搜索仍响应。放行后核对旧 scan=interrupted、新正文为 14 天且 content_rev 只增一次。它证明接单不等待长任务以及排队旧工作不能覆盖新位置；运行中提交保护另由绑定版本故障注入测试验证。
- `test_rebind_transaction_failure_rolls_back_source_binding_and_chunks`：在 roots 更新阶段注入 SQLite trigger 中止，核对管理事件失败、旧路径/文件行/正文都还在。它证明 SQL 事务边界，不表示系统会回滚外部编辑器对源文件的改动。

本轮先运行既有回归时发现旧迁移夹具只移除了 schema 4 字段却仍残留 schema 5 列，导致 duplicate column alias；已修正为真正的旧表结构再迁移，未删除断言或接受损坏混合结构。旧库字段与扫描历史断言继续保留。后续完整既有回归 288 passed；逐步新增根管理测试后，完整回归曾为 310/311 passed；最终数量以下方记录为准。

实际最终检查：

| 命令/检查 | 实际结果 |
| --- | --- |
| `sh scripts/frontend.sh test` | 18 passed，包括原 12 项页面回归和新增根管理交互 |
| `sh scripts/frontend.sh run build` | 成功，生成最新 Vite 静态产物；依赖/锁文件未变，没有运行 ci 或安装新依赖 |
| `.venv/bin/python -m pytest -q` | 最终 315 passed，45.16 秒，1 个已有 Starlette TestClient/httpx 弃用警告 |
| 修改业务模块、CLI、前端与新增测试的编辑器诊断 | 无错误 |
| 本轮文档本地链接目标检查 | passed |
| `git status --short`、`git diff --check` | 系统缺少 Command Line Tools，命令未能执行；不声称差异检查通过 |

最后补齐确认请求摘要：root_operations 不保留 selection_id 原文，只保存用于持久幂等比较的请求摘要；测试同时断言选择编号与会话 Bearer token 都不在管理载荷中。新绑定不会被旧绑定的失败待办预算阻止，仍不会用普通同绑定周期无界重置预算。

没有对真实资料目录重新登记、没有迁移当前用户正在运行的数据库、没有停止用户服务、没有提交或推送。源文件始终只读。真实 Mac 窗口与浏览器人工点击、真实休眠/重新挂载，以及用户独立练习仍未执行，不把自动化假选择器或模拟 dev 当成这些验收。
