# FileMindDemo 项目规格

## 依据与阶段

业务依据：《个人文件检索找回与整理助手开发手册》第 5—7、22—30 章。仓库名采用 FileMindDemo。明确的用户变更与 [设计决策](decisions.md)共同记录对手册的调整，不依赖聊天记忆重定义协议。

当前实现 A0、A1 五步和 A2—A4：安全扫描、身份协调、范围级故障处理、报告与 UI，三类正文解析与事务版本切换、字符 TF-IDF 搜索、原文预览与 Mac 打开，以及运行期间轻扫、每日校验、文件待办与页面新鲜度。工程检查不代表用户已完成独立练习或浏览器人工验收。CLI 默认扫描入库，--sync 是别名；--metadata-only 只看元数据，--verify-hash 只检查稳定哈希；--verify-content 扫描并解析正文入库。均不调用模型、不修改原资料。服务自动更新开启时先在唯一 worker 中完成启动轻扫、提交失效/待办，再构建快照；轻扫结束后约 30 秒开始下一次周期协调，没有完整校验记录或每日到期时安排完整校验。关闭自动更新时启动仅从数据库建索引，可只用手动入口；暂停根不轻扫。详见 [A4 实现步骤](<A4 Steps.md>)。

哈希只读检查参数为 `--verify-hash`，报告仍为 `content_hashes`。`--verify-content` 已接入手册 A2 的正文解析流程，不作为哈希别名。网页 API 的 `verify_content` 字段名不变，现在 true 解析正文、false 只扫描与哈希。

2026-11-14 局部维护按 [D20](decisions.md#d20-局部精简与行为回归-2026-11-14) 执行：复用现有元数据构造与只读连接管理，扫描报告按文件 ID 查最终状态，CLI 各模式共用进程锁范围。接口、数据库结构、来源校验、事务边界和解析规则不变；初始化 CLI 的成功提示使用实际 SCHEMA_VERSION，不再固定显示版本 1。

2026-11-14 调用可读性调整见 [D22](decisions.md#d22-明确调用对象类型与编辑器溯源-2026-11-14)：路由通过每个应用独立的有类型管理器引用调用业务方法，不再经 app.state 长链；state 保留同一实例供测试/诊断读取。搜索快照、管理器、文件操作入口补充真实类型，解析器选择与实例调用分开。数值库仍按需加载；接口、单 worker、锁、来源复核及业务排序规则不变。

## A0 当前契约

### 配置

`app/config.py` 定义不可变 Settings；本机 TOML 覆盖默认值，CLI `--root-path` 覆盖 TOML 中的授权根。默认值：

| 字段 | 默认值 | 含义 |
| --- | --- | --- |
| DATA_DIR | 仓库下 `data` | 应用运行数据，不是待扫描资料 |
| ROOT_PATH | 未授权 | CLI 的当前根范围；普通服务将旧值作为兼容位置提示，访问取已确认 roots |
| CLOUD_ENABLED | false | 不允许云调用 |
| MODEL_PROVIDER | mock | 测试用模拟模式 |
| WRITE_ENABLED | false | 不启用资料写入 |
| MAX_FILES | 500 | 后续扫描的文件数上限配置 |

默认读取仓库根的 `config.local.toml`（存在时）；支持 CLI 指定配置。TOML 相对路径以配置所在目录为基准，CLI 相对路径以当前工作目录为基准。根授权持久保存在 SQLite；允许鉴权前端发起本机系统目录选择并明确确认，HTTP 不接收任意磁盘路径，环境变量不授予根权限。普通服务加载已确认多根，旧 ROOT_PATH 不覆盖重绑/停用状态；显式 --root-path 限制该次调用。候选/实际使用继续拒绝根及祖先链接、DATA_DIR/temp 冲突和重叠。旧位置不可访问时服务保留根级恢复页面，不自动授予新位置。完整协议见 [根授权实现](<Root Authorization.md>)。

### 会话与 HTTP

- 精确同源地址：`http://127.0.0.1:8765`。项目 CLI 固定监听回环地址，直接使用 Uvicorn 时显式填写相同 host/port。
- 服务启动生命周期中取得 DATA_DIR 进程锁，生成随机 token，仅打印到本机交互终端；无可用本机终端时启动失败。停机清除会话引用。
- `/api` 及 `/api/` 下所有路径与方法均要求 `Authorization: Bearer ...`，包括未知 API 路由。不接受 URL token。
- 所有 HTTP 请求校验 Host；Origin 存在且非空时精确匹配。缺少或空 Origin 不自动拒绝，但仍检查 Host 和 API token。重复安全头按现有规则拒绝。
- 未授权 API 返回 401；不允许的 Host 返回 400；不允许的 Origin 返回 403。通过中间件后，路由仍可返回自己的 404/405 等状态。
- 不开放 CORS，WebSocket 暂不支持。响应禁止缓存，脚本仅同源；Element Plus 布局需要允许内联样式，不允许内联脚本或 unsafe-eval。

| 当前路由 | 返回内容 | 边界 |
| --- | --- | --- |
| GET /health | `{"status":"ok","version":"0.1.0"}` | 无需 token，不含根目录或密钥 |
| GET / | Vue 构建页面与固定模式标签 | 未构建时 503；非 Mock 标注“真实模型（尚未接入）” |
| GET /api/status | 会话、模式、限制与当前授权根 ID/别名 | token 必须有效；不序列化 Settings 或绝对路径 |
| POST /api/scans | root_id、verify_content；202 job_id | Bearer 与 Idempotency-Key；拒绝额外路径字段，单任务容量，满时 429 |
| GET /api/jobs/{id} | 状态、阶段、起止时间、报告与错误码 | 重新校验任务 root 当前授权；未知 ID 404，无扫描副作用 |
| GET /api/scans/latest/{root_id} | 最近任务或 null | 仅已授权根，只读历史 |
| POST /api/search | 文件卡片、最多两个当前原文片段、位置与版本、有效命中总数 | 仅 sparse，默认 10 份，正整数不设固定上限，top_k=null 返回全部；不扫描、不写库 |
| GET /api/files/{id}/preview | 当前原文块、位置与版本，或无正文原因 | 可用 content_rev/path_rev 绑定所见版本；GET 不打开应用 |
| POST /api/files/{id}/open | 系统打开命令的执行结果 | action=open/reveal，必须绑定 content_rev/path_rev；只接受 ID，不接受路径 |
| /static | 构建产物 | 不公开 Vue 源码、配置或 npm 依赖 |

网页 token 仅在组件内存中保存；通过请求头发送，不放 URL、cookie、localStorage、sessionStorage 或 console。断开与页面离开清理会话。当前 GET 路由不修改用户文件、不打开本机程序。

### 启动与锁

支持 `python -m app.main` 与手册的 `python -m uvicorn app.main:app --host 127.0.0.1 --port 8765`。导入模块登记应用结构；取得锁、生成 token 发生于服务生命周期。

同一 DATA_DIR 只允许一个服务持有操作系统锁；崩溃后操作系统释放锁，残留空锁文件不代表仍有服务。不要删除运行中的锁文件。

CLI 默认 phase B、单 worker、无 reload；仅 phase A 且 WRITE_ENABLED=false 时可使用 reload。这是启动策略，不是开发进度。服务持有进程锁，ScanManager 用单后台 worker 和应用变更锁串行扫描；后续执行须共享该锁。CLI 独立取得进程锁，不与服务同时运行。

项目 CLI 关闭 Uvicorn 访问日志和代理头信任；直接调用 Uvicorn 使用其自身启动选项，不能假定两种入口的服务器选项完全相同。

## A0 验证与当前限制

现有安全测试检查未授权 401、错误 token/URL token、Host/Origin、公开页面字段与模式、静态文件；进程测试检查同目录排斥、独立目录与锁释放。检查以实际测试输出为准，本规格不记录未经本轮执行的通过数量。

验证命令见 [README](../README.md)。网页测试依赖已构建前端；只构建前端不会启动服务。

## 后续阶段约束

- A1：初始化数据库、自写样例与 manifest、扫描身份协调；先列状态表和临时目录测试。DATA_DIR 在资料根外；根及祖先链接、每层符号链接、排除目录、边界文件必须验证。不得 chmod 或修改扫描源文件。
- A2—A4：受限解析子进程、可追溯分块、稀疏检索、增量版本失效；源文件打开使用 POST、ID 与后端校验。
- A5—A7：真实 embedding/模型 Provider、受限只读工具、独立评测与试用。Mock 不计入真实模型效果，公开结果不包含私人资料。
- B0—B1：建议、虚拟标签、预览与版本绑定确认，仍不移动文件。
- B2—B5：仅测试副本起步；同盘普通文件、不覆盖、持久 journal、恢复核对与条件撤销。未通过故障测试不得开放写功能。

数据库采用手册第 23 章的版本、状态及外键约定；当前为 roots/files/jobs/idempotency/chunks/parse_attempts/freshness/root_operations 八张表，PRAGMA user_version=5。已知迁移 1→2→3→4→5 保留旧根、文件、正文与扫描报告；3→4 增加文件待办/新鲜度，4→5 增加根别名、ino 观察、绑定版本、授权来源/时间、jobs.binding_rev 和管理待办/无正文事件表。迁移不接受新设备或启用停用根，仅在原路径/dev 安全匹配时采集 ino；否则需确认。未知版本拒绝，未初始化的 A0 仍可启动。初始化/正式 CLI/服务启动持进程锁时迁移，不创建后续阶段的表。

## 数据与评测准备

样例资料与源码文件、DATA_DIR 分开。已实现 `scripts.init_db` 与 `scripts.seed_demo`，详见 [A1 实现步骤：第一步](<A1 Steps.md#step-1>)。根不可重叠；普通初始化不覆盖路径/设备绑定，用户明确确认新位置/设备时可保留逻辑 root_id 重绑，binding_rev 递增并重新核验。manifest 使用 UUID、相对路径和逻辑别名，不写用户绝对路径。

生成器只登记自己创建的 13 个文件，状态为 discovered，sha256 为 NULL。它不是对任意资料目录的扫描，D08/D09 本轮也不会被判为 unsupported/failed。已有目标、根外边界目录或本机样例配置一律拒绝覆盖；意外失败保留现场、数据库事务回滚，不自动删目录重试。

目录遍历基础只枚举允许的目录，不跟随链接，跳过隐藏目录、常见系统/云目录、应用包及跨设备子目录。早期严格检查函数仍向上传递遍历错误；正式 scan_root 按目录隔离故障，不能转换成 missing。该边界不抵御同账号恶意并发路径替换，也不能识别所有第三方同步软件的自定义目录。

第二步新增 `collect_file_metadata` 及 CLI，见 [A1 实现步骤：第二步](<A1 Steps.md#step-2>)。仅处理普通文件，允许 .txt/.md/.pdf/.docx（不区分大小写），用 lstat 收集 relpath、size、mtime_ns、ctime_ns、st_dev、st_ino。名称相同的不同相对路径分别返回；不推断文件身份，不读正文，不校验文件格式，不更新数据库或 manifest。

查询根记录使用只读 SQLite 连接。普通服务按 roots 解析每根授权，CLI 仍检查当前 ROOT_PATH 范围；实际路径须安全且 dev/ino 与启用登记匹配。未知、禁用、范围不符或设备/目录身份变化拒绝访问，但管理列表与无正文历史报告仍可查。长任务/查询开始及提交/返回前校验 binding_rev；重绑也使文件 path_rev 增加以拒绝旧版客户端的位置引用。只读清点不新增授权。

MAX_FILES 是允许的候选文件数上限；超限立即失败，不截断后宣称完整。单个 lstat 或目录遍历异常仍使严格元数据检查失败；正式扫描按第五步规则隔离故障，不把不可见旧项标 missing。

第三步增加 `collect_file_hashes`，命令加 --verify-hash 才读取字节，结果为 content_hashes，仍不写数据库。每次 read 请求 1MiB，逐块更新同一个 SHA256。比较枚举/打开、读取前后和路径复核时的 dev/ino/size/mtime_ns，不比较 ctime/atime，且已读字节数必须等于读取前 size；首次变化丢弃哈希、等待 1 秒重试一次，第二次仍变化为 unstable。

按 2026-11-11 用户要求，所有来源稳定性检查（哈希、解析副本、提交前复核、当前正文读取）共用不含 ctime 的指纹。仅 ctime 变化时沿用上次登记值，仍记 unchanged，不更新 files 或重建有效正文；其他记录字段改变时才随记录刷新 ctime。ctime 仍用于元数据展示，不删除数据库字段或迁移数据。数据库旧行快照比较属于并发写入保护，仍比较完整行。内容被等长改写且 mtime 被恢复时，元数据检查不能识别；副本复制仍与扫描哈希核对，下一次完整扫描仍重算哈希。只比较指纹的当前正文读取和提交前复核不承诺识别此类变化。

只读打开使用目录描述符、每层 O_NOFOLLOW、最终 O_NONBLOCK，并在读取前 fstat 验证普通文件及设备号；读完安全重开路径验证它仍指向同一对象。该实现针对当前 Mac/Unix，不宣称防御同账号恶意并发篡改，也不能阻止检查后再次修改。

文件结果状态 stable/unstable/failed/too_large 属于本次哈希报告，不是直接写入 files.status。仅 stable 有 sha256；其他状态为 null。哈希阶段单文件失败保留其他稳定结果，但 complete=false，CLI 非零退出；元数据枚举阶段的失败仍中止整次检查。未稳定读取的文件不得作为正文索引输入；A2 只接收 stable 观察。

每文件默认 20MiB，本机 --max-file-mib 可调整为其他正整数；超过上限或读取中增长超限均不给出截断哈希。哈希不代表格式有效，不证明引用内容或当前可用版本，更不能作为 file_id。

第四步新增显式 --sync，自动哈希并协调 files；原 metadata_only/content_hashes 仍不写库。实现与验证见 [A1 第四步](<A1 Steps.md#step-4>)。新文件 UUID，优先匹配同一 root 下非 missing 的相对路径；已知哈希变化增加 content_rev、置 stale。旧哈希为 NULL 时只补初始基线，不推测历史内容变化。同路径不因 inode 改变而换号，路径优先支持编辑器替换保存。

仅在旧路径已确认消失、dev/ino/sha256 三者一致、旧候选和当前候选均唯一且当前 st_nlink=1 时推断同盘改名，保留 UUID、first_seen 与 content_rev，path_rev 增一。其他新路径新 UUID，旧记录 missing；同内容副本、改名同时改内容、硬链接歧义均不合并。历史 missing 不因同名再出现自动复活。

身份协调和正式扫描统一通过 scan_root 使用下文第五步策略；第四步旧同步入口、专用报告类型与未接入的 Settings 路径方法已移除。正式流程复核来源与授权、短事务比对旧快照、失败回滚；只写应用数据库，不改源文件与 manifest，无需启用 WRITE_ENABLED。身份及安全测试验证正式流程，不再维护旧版整批拒绝规则。

现有文件身份与范围状态规则：

| 情况 | 预期行为 |
| --- | --- |
| 新增 | 新 file_id |
| 同路径内容修改 | 保留身份，更新内容版本与指纹 |
| 合格的唯一同盘改名 | 保留 ID，更新路径版本 |
| 相同内容副本 | 新 ID，相同哈希 |
| 完整遍历后确认消失 | missing，不删磁盘文件 |
| 无权限或遍历失败 | unavailable，不批量标缺失 |
| 读取中持续变化 | unstable，暂不索引 |

第五步 scan_root 每个目录完整枚举成功后才保存其精确目录项集合；中途迭代失败丢弃该目录的缺失证据。未观察到的旧路径只有在成功父目录中确实缺少对应项，且安全路径复核仍缺失时才 missing；失败目录及其子树、stat 失败或不再符合策略的旧路径置 unavailable。正常兄弟范围继续协调。结果 files 只包含稳定成功项，不把隐藏旧记录返回为当前可用文件。

单文件失败分别记录 failed/unstable；too_large 在数据库映射 unsupported，报告保留具体原因。旧记录保留最后已知哈希用于恢复后的版本比较，它只是历史值，当前状态不允许作为可用内容；失败观察 sha256=null，新失败文件无哈希。恢复稳定后按原 UUID 和旧哈希协调，内容变化增加 content_rev。

正式扫描的文件更新与成功/部分成功报告在同一个事务提交；全局异常回滚文件更新并另记 failed 报告，未知候选总数为 null，不伪造为零。complete=false/applied=true 表示已应用成功范围和不可用状态；complete=false/applied=false 表示本批未应用。CLI 非完整结果非零退出，API 任务成功执行但不完整时 state=succeeded、error_code=partial_scan。

POST /api/scans 立即返回 202，单后台 worker，不阻塞 HTTP；幂等键同参数复用 job_id，异参数 409，新任务满额 429。verify_content 接受严格布尔值，默认 true；A2 中 true 同步正文、false 只同步文件登记，两种都完整稳定哈希，不是 A4 轻扫。报告 verify_content 反映是否启用正文同步（可能复用已有正文），verified_hashes=true 表示已检查哈希。报告存 jobs.result_json，时间 UTC；界面按本机时区显示，GET progress 报告 hashing/parsing/committing 或终态 finished，不伪造百分比。服务重启将 queued/running 标 interrupted，用户主动重试，不自动重放。页面只显示当前本机授权的根 ID/别名，没有任意路径输入，断开只清除页面状态、不取消已受理任务。

## A2 正文契约

- A4 扩展正文复用：本轮已稳定哈希且哈希/内容版本与旧记录相同，现有块非空、解析规则当前、序号连续且数量与该版本成功诊断一致时，可复用 ready 或受文件待办保护的 stale 当前块；仅改名/元数据变化也可复用。缺块、失败或规则不匹配仍解析，不跳过来源与提交前复核。失效待办期间块仍受 ready 查询条件封锁，确认内容变化或最终失败清理旧块，不新增历史全文。
- 报告 `parsed` / `chunks` 仅统计本次实际解析成功文件及生成块；`reused` / `reused_chunks` 单独统计保留正文的文件及块，`content.results` 仅含实际解析尝试。复用块也计入全库 `MAX_CHUNKS`，包括全复用的扫描；`verify_content=true` 表示启用正文同步，可能全部复用而无新解析。

- Parser.parse(path) 返回顺序 Block(seq,text,locator)，normalized_text 为不改原文的规范化副本。生产只接收项目根 `temp/parse-*/` 下的安全快照，子进程结果也位于同一临时子目录；数据库与诊断仍保存在 DATA_DIR。Parser 本身不是任意路径 HTTP 接口。
- 项目根 temp 路径由代码固定，不受网页、环境变量或 DATA_DIR 设置影响；按需创建，拒绝目录及祖先的符号链接，若位于当前授权资料根内则在写入前拒绝。扫描与源文件安全打开均排除这个准确路径及子树，不一概排除用户资料中的其他同名 temp 目录。Git 使用 `/temp/` 忽略整棵临时目录；每次任务只清理自己的 parse-* 子目录，不清空 temp，也不迁移或删除旧 DATA_DIR 的残留副本。目录分离不代表操作系统权限隔离。
- TXT/MD 使用 UTF-8/BOM 严格解码；PDF 用 pypdf 逐页文本提取，locator 页序从 1 开始；DOCX 用 python-docx 提取正文段落和表格，空段落仍占编号，合并格不重复，嵌套格保存父坐标，不虚构页码。
- 格式依赖在对应 Parser.parse 内按需加载：TXT/MD 不导入 PDF/Office 库，PDF 不导入 Office 库，DOCX 不导入 PDF 库。保留逐文件 spawn、单进程并发、超时回收、输出数据及事务规则，不使用进程池或改为主进程解析。
- 每来源块独立分块，目标 800 原文字符、重叠 120，短块保留；CRLF 边界最多顺延一个字符。chunks.text 为原文切片，normalized_text 统一换行/NFC；start_char/end_char 始终是来源块原文的左闭右开 Python 字符下标。chunk_id 使用 file_id/content_rev/seq 的确定性 UUID，解析规则版本另存 parser_version。
- 默认字节上限沿用 20MiB、PDF 200 页、提取原文 200000 字符、全库 20000 块；DOCX 解压声明总量默认 64MiB，是新增的本机防护限制。所有上限拒绝截断成功；本机配置调整入口见 README。总块数在准备期及最终事务内检查，超限整批不应用。
- parse_file 先重新校验本机根授权，再逐层 O_NOFOLLOW 打开源文件、比较扫描指纹、限量复制并重算哈希，读后及原路径再复核。parse_snapshot 用 spawn 启动独立进程，并发 1；默认 30 秒总期限，超时 terminate、必要时 kill，join 后才清理快照。没有开启未经验证的系统硬内存限制，子进程不是同账号恶意进程的安全沙箱。
- 支持的单文件失败状态与错误码：unsupported_encoding/empty_text/pdf_no_text/encrypted_pdf/encrypted_docx/pdf_too_many_pages/text_too_large/docx_expanded_too_large → unsupported；corrupt_pdf/corrupt_docx/parse_timeout/parse_worker_crashed/parse_worker_invalid_result/parse_worker_start_failed/parse_failed → failed。快照来源变化为 unstable，提交前发现变化仍遵守整批拒绝规则。
- files.status=ready 与同 content_rev 的块在一次事务切换；不单独提前提交 parsing 状态，避免整批失败后留下半份版本。处理中的真实阶段由 jobs.phase 表示。任何 SQL 失败同时回滚文件、块和解析诊断。
- chunks 只保留当前正文；内容变化、缺失、不可用或解析失败时清除旧块。parse_attempts 保留文件版本、哈希、错误码、异常类名、数量与时间，不保存异常消息和历史全文。报告只含这些元数据，不返回正文。read_current_chunks 保留 A2 的列表接口及失效返回空列表约定，现复用 read_file_evidence：SQL 核验块归属、当前版本/解析规则和 ready，再统一核验授权、绑定文件记录与来源指纹；正常只打开源文件一次，不允许凭旧哈希绕过状态。首次授权拒绝仍向上传递，见 [D24](decisions.md#d24-集中正文证据核验与一次来源复核-2026-11-15)。
- A2 不提供 OCR、搜索、HTTP 原文预览、本机文档打开或定时扫描；空文本 PDF 的后续文件名检索属于 A3。完整步骤、核心函数解释与实际验证见 [A2 实现步骤](<A2 Steps.md>)。

可先记录 20 个真实找文件问题及人工基线，答案先于结果确定，私人内容本机保存。正式评测按第 29 章建立 60 条查询，按文档家族切分 36 开发/24 测试；不使用测试答案调参。当前 eval 文件为空，不是已完成评测集。

## A3 搜索与文件找回契约

- 用户确认的范围见 [D21](decisions.md#d21-a3-搜索数量排序与安全打开-2026-11-14)。中文查中文、英文查英文；无语义、跨语言、embedding、Agent、OCR、分类或定时扫描。
- `SearchRequest`：root_id、query（去首尾空白后不能为空，输入 1—1000 字符）、mode（只接受 sparse）、top_k（默认 10，严格正整数且无固定上限，null 为全部）、filters。未知字段拒绝；filters 仅 extensions（.txt/.md/.pdf/.docx）和 modified_after（带时区日期时间，严格晚于）。category_id 不支持，不能静默忽略。
- TF-IDF 使用 analyzer=char、ngram_range=(2,4)、max_features=50000，默认小写和 L2 归一化；仅 JOIN 当前 ready、内容版本一致及当前解析规则的 normalized_text。矩阵始终保持稀疏，正余弦才参与正文命中。单字只可文件名查找；无可用 n-gram 时不会拟合空词表。
- 查询先按用户指定扩展名和修改时间下限筛选文件记录，再将其中当前 ready 的文件 ID 交给正文排名；名称候选不按旧状态提前排除。只对合格 ready 文件在快照中的行执行稀疏点积和排序。时间下限每次请求只转换一次。子集计算沿用原快照词表、IDF 和归一化向量，不重新拟合、不改变当前快照；子矩阵局部行号映射回原块，避免错配引用。没有合格行时不转换查询或点积，全量行通过时直接复用原矩阵，见 [D23](decisions.md#d23-搜索筛选前移到正文打分之前-2026-11-14)。提前筛选不代替后续来源、授权和版本复核。
- 为满足返回全部文件，用户要求覆盖手册固定块级 top30、文件级 top10 限制：对符合筛选范围的全部正分块按 file_id 聚合最高分，每文件最多 2 个命中原文片段，最终才应用 top_k。相同内容不同 ID 不合并。排序：完整文件名精确匹配、文件名包含匹配、纯正文命中；同时命中名称和正文仍归文件名组。各组按有效正文得分降序，最后按 file_id 稳定排序。文件名匹配忽略大小写、使用 NFC，见 [D25](decisions.md#d25-文件名优先排序与独立位置核验-2026-11-15)。
- 文件名候选不按数据库旧正文或可用性状态提前剔除，最终核验实际位置；这不更新状态或重新协调文件身份。只有当前 ready 文件参与正文打分。纯正文候选继续通过 read_file_evidence 严格绑定本次查询的完整文件记录，由 SQL 核验块 ID、文件/根、内容版本、解析规则及 ready，再通过 current_file 核验数据库整行、授权与来源指纹，失败剔除。文件名独有命中改用 current_named_file：绑定 id/root_id/relpath/path_rev，在原授权位置安全打开白名单同设备普通文件，再复查授权及路径绑定；内容版本、大小、时间或 inode 变化不单独阻断名称结果。名称和正文同时命中时，正文通过原严格核验才展示片段；StaleReference 触发独立名称复核，通过后只保留无正文卡片（chunks=[]、score=0），删除、改名、越界或链接仍拒绝。正常候选只打开来源一次；正文失效后保留名称可能额外打开一次。total/top_k 在有效性过滤及排序后应用。查询不写库、不读取源文件全文、不重算哈希，仍保留 D18 的元数据检测边界及检查后外部变化的限制。预览、主动打开和 A2 正文读取不放宽。
- 一个 ScanManager worker 在启动时和显式扫描结束后构建完整内存快照，复用服务变更锁协调扫描后的重建；自动更新开启时启动先轻扫当前已授权且未暂停的根，然后从数据库构建快照；索引构建本身不读源正文。快照不保存原文；矩阵数组发布后只读，锁内交换引用。构建失败保留旧快照、状态 failed；首次无快照搜索返回 409 index_not_ready。旧快照可继续搜索，但所有候选仍须复核，响应公开 index_state，界面提示重建或失败；查询不自动触发扫描、解析或数据库写入。
- 命中含 file_id/display_name/relpath/content_rev/path_rev/status/score/retrieval_mode/degraded/match_kind/indexed_at/chunks；每块含 chunk_id/text/locator/content_rev/start_char/end_char/indexed_at。文件名独有命中可无片段，score=0 不改变文件名通道优先级；unsupported 不提供原文证据。分数不是概率，列表展示匹配类型。
- 预览只读当前原文块，ready 正文缺失或版本不符返回 409；无正文的 discovered/unsupported 返回 chunks=[] 与 body_not_available。未知 ID 404、授权拒绝 403、来源或状态变化 409。Mac 打开仅用户主动 POST，重新验证卡片内容与路径版本，再调用固定 `/usr/bin/open`，reveal 加 -R；shell=False、10 秒期限、无自动重试。打开命令失败 502 open_failed，不泄露系统错误中的私人路径；非 Mac 也不尝试其他程序。
- 页面条件或授权根变化、断开会话时取消旧请求并清除搜索与预览；查询序号防慢请求覆盖新搜索。预览失败移除旧卡片。原文使用 Vue 文本插值，不使用 v-html。凭证仅在内存，经 Authorization 头传送。用户扫描后主动重新搜索；无自动轮询索引/文件或自动重放打开。
- 当前无 schema 或依赖变更，不建 queries/embeddings 等后续表，不保存私人查询日志。实现流程、测试及人工验收限制见 [A3 实现步骤](<A3 Steps.md>)。

## A4 增量更新与新鲜度契约

- 配置新增 AUTO_UPDATE_ENABLED=true、LIGHT_SCAN_SECONDS=30、FULL_VERIFY_SECONDS=86400、STABLE_SAMPLE_SECONDS=2；时间必须为有限正数。根授权仍只从本机 TOML/CLI 与 roots 共同取得，无数据库时不自动初始化。
- 计时线程只投递有界维护唤醒；唯一 worker 持 change_lock 执行轻扫及每次一个到期文件。手动长扫描在哈希/解析之间设协调安全点，不能并行扫描，也不保证越过当前单个解析立即执行轻扫。
- 轻扫使用 D18 的 dev/ino/size/mtime_ns，先提交文件待办与 stale，再等待两次一致采样；不读未变化健康文件的全文。采样等待和指数退避保存在 jobs.due_at；墙上时间用于周期/持久期限，独立单调时间守住采样间隔，不复用重启前采样。
- jobs.kind=file 绑定精确 root_id/相对路径/观察指纹、次数及到期时间，活跃路径唯一。首次加最多两次重试，2/4 秒退避；持续变化最多三轮重采样后 unstable。相同指纹的失败/中断不被普通轻扫重置；新变化、每日完整校验或主动刷新可开启新周期。
- 稳定文件任务调用原 scan_root，仅哈希/解析目标，其他登记原样保留；报告 verified_hashes=false，不能冒充全根完整哈希。完整 CLI/API 仍 verified_hashes=true，verify_content=false 的完整哈希含义不变。CLI --verify-content 也执行稳定采样。
- 同哈希/版本与完整当前块可复用，改名只变 path_rev；缺块或解析规则变化需重解析。确认内容变化、最终失败、missing/unavailable 清理旧正文；受未完成文件待办保护的 stale 块暂留但不能成为证据。不同内容副本不合并。
- freshness 保存根修订号、暂停、最近协调、完整校验尝试与成功时间。部分校验不覆盖 last_full；重启不重置每日期限。遗留 queued/running 统一 interrupted，不直接重放；启动轻扫从磁盘重新发现当前状态并建立新待办，不代表重放旧任务。启动轻扫仅枚举属性，不等待稳定采样、不执行哈希或 Parser；后续待办才处理正文。
- GET /api/freshness/{root_id} 只读且需鉴权/当前根授权，公开相对路径任务与时间，不含全文或本机绝对路径。搜索响应增加 freshness_revision；每文件复核外再作整批数据库绑定复核。正常来源打开次数不增加；名称分支只在独立位置核验通过后保留无旧片段卡片。
- 页面“刷新索引”统一承担手动完整刷新/恢复/重试；每秒轮询文件版本与目录状态，后台变化保留现有结果、顺序和预览，只为受影响卡片/预览标注“文件已修改，以下为修改前的内容”。固定提示“文件夹正在变化，搜索内容可能有误”；无待处理任务、无异常文件/根级错误且已发布快照与当前有效正文集合一致后，改为“新内容已可搜索”。“刷新结果”由用户主动重新搜索，后台不替换阅读内容。普通网络失败保留内容并提示无法确认，授权丢失/切根/断开会话仍清除；延迟旧搜索响应仍拒绝。保留的旧正文只是当前页面内存中的阅读副本，不作为有效证据，不持久化、不从后端重新读取旧全文。
- 新鲜度的 updating 与 has_issues 独立：queued/running、未结束的采样处理或索引构建才属于正在更新；已失败/不支持/不可访问、重试耗尽或中断的文件属于问题，不能无限显示正在变化。无活动处理且有问题时，按 index_ready 显示“部分文件未能完成索引，其他可用内容已可搜索”或“搜索索引尚未就绪”，不冒充全部成功；settled 仍保留严格的整体就绪语义。
- scripts.clear_index 仅在本机持进程锁、服务停止时清除 chunks/parse_attempts、保留根/文件身份和任务历史，暂停该根并中断未完成项；不删原文件。手动刷新恢复，清理不等于撤销授权。不添加 A5/B 阶段表、Provider、写操作或新依赖。

详细执行链、状态示例、真实耗时和待用户练习见 [A4 实现步骤](<A4 Steps.md>)。
