# A2 实现步骤：从原文件到可追溯正文

本文记录 A2 的交付与解释；当前项目后续已增加搜索、预览与本机打开，见 [A3 实现步骤](<A3 Steps.md>)。

本轮按手册第 9 章完成 A2，依据第 5、22—27 章约束接入既有 A1。只读取源资料，长期数据写入应用 DATA_DIR；根据 2026-11-10 的用户要求，临时副本与子进程结果改放项目根 `temp/`。没有接入搜索、OCR、模型、定时扫描或文件整理。工程测试和程序自动核对不代表用户已完成人工点击验收或独立掌握。

## 1. A2 的交付物

A1 相当于登记图书：知道文件在哪里、编号是什么、字节是否变了。A2 相当于在不改书的情况下，摘录文字、写清来源，再把摘录分成方便后续查找的小卡片。

现在并没有搜索引擎。A2 的交付物是可靠的“正文卡片”；之后 A3 才负责按问题寻找这些卡片。

```mermaid
flowchart TD
    A[本机授权的源文件] --> B[A1 扫描、稳定哈希、身份与版本]
    B --> R{未变化且已有完整当前正文？}
    R -->|否| C[安全打开并复制有界快照，再核对 SHA256]
    R -->|是| K[保留正文，不创建副本或解析子进程]
    K --> G
    C --> D[逐个启动解析子进程]
    D --> E[Block：原文、页序或段落位置、顺序]
    E --> F[Chunk：800 字符窗口、120 字符重叠]
    F --> G[复核来源与授权]
    G --> H[一个事务保存文件状态、新块、诊断和报告]
    D --> I[失败、超时、不支持：只保存明确原因]
    I --> G
```

“原文”指解析器直接从文档提取的文字，不是 PDF/DOCX 的二进制字节，也不是模型生成的摘要。PDF 视觉排版与文字提取顺序可能不同，文本层解析不等于完整排版还原。

## 2. 实施顺序与文件职责

| 步骤 | 实际工作 | 主要位置 |
| --- | --- | --- |
| 1 | 先写正常/失败契约测试，再实现三类 Parser | [parse.py](../app/parse.py)、[解析测试](../tests/integration/test_document_parsing.py) |
| 2 | 原文与规范化副本、分块、稳定块编号 | [chunks.py](../app/chunks.py)、[分块测试](../tests/integration/test_text_chunks.py) |
| 3 | 安全快照、spawn 子进程、超时终止回收 | [parse.py](../app/parse.py)、[进程隔离测试](../tests/integration/test_parse_isolation.py) |
| 4 | schema 3、当前块、诊断记录与原子切换 | [db.py](../app/db.py)、[完整链路测试](../tests/integration/test_content_pipeline.py) |
| 5 | 扫描 CLI、后台任务和报告页面 | [scan.py](../app/scan.py)、[CLI](../scripts/scan.py)、[jobs.py](../app/jobs.py)、[App.vue](../app/static/src/App.vue) |
| 6 | 回归安全边界，更新规格、决策与说明 | [spec.md](spec.md)、[decisions.md](decisions.md)、[README](../README.md) |

没有新增依赖；沿用已锁定的 pypdf、python-docx 和 Python 标准库。TXT 与 Markdown 共用文本解析器，所以四种扩展名对应三类 Parser。

2026-11-11 性能优化：PDF 与 Office 依赖改在对应解析方法内加载；TXT/MD 子进程不再初始化无关格式库。每个文件仍独立 spawn，保持并发 1 和超时回收，不改变提取、定位、分块、失败隔离及事务协议。调试时可以选择本机新增的“调试扫描主流程（不跟踪解析子进程）”，减少自动跟踪子进程的开销；此模式仍可在父进程扫描、副本、分块和入库处断点，不能在子进程格式解析器内部断点。原“调试网页扫描”保留完整子进程调试能力。调试器的暂停时间不代表正常运行耗时。

## 3. Block 与 Chunk 不一样

### Block 是来源自然单位

[Block](../app/parse.py) 保存 seq、text、locator，并提供 normalized_text 属性。

- seq：在这份文件中第几个来源块，从 0 开始。
- text：直接提取的原文。
- locator：结构化的原文位置。
- normalized_text：计算出的规范化副本，不修改 text。

例如 PDF 第 2 页可得到 `seq=1`、`locator={"kind":"pdf_page","page":2}`。第 2 页若是空白，第 3 页仍记为 page=3，不能按有文字页重新编号。

DOCX 没有可靠固定页码：不同字体和打印设置可改变分页。正文用 paragraph，表格用 table/row/column，位置编号从 1 开始。空段落占段落号，但不生成空白正文块。

### Chunk 是后续检索的小窗口

[Chunk](../app/chunks.py) 还保存 file_id、content_rev、全文件 seq、来源 block_seq、start_char/end_char 和确定性 id。

一页有 1500 个字符时默认切成：

```text
块 0：[0, 800)
块 1：[680, 1480)
块 2：[1360, 1500)
```

区间包含左边界、不包含右边界。第一块是下标 0 到 799；`原文[0:800]` 正好取 800 个字符。相邻块重叠 120，避免边界附近的一句话完全失去上下文；最后 140 字的短尾块也保留。

这里是 Python 字符串字符下标，不是 UTF-8 字节数。一个汉字可占多个 UTF-8 字节，二者不能混用。每个来源块独立处理，不会把两个短页拼成一页的引用。

### 为什么保留两份文字

文本可能使用 CRLF、LF 或 CR 换行；é 可能是一个字符，也可能是 e 加组合重音。换行规范化与 Unicode NFC 统一这些等价表现，便于之后检索。

但规范化可能改变长度，不能用规范化后的下标去截原文。因此先按原文切片并保存原文偏移，再单独规范化每块。展示引用使用 text，检索准备使用 normalized_text。CRLF 恰好在窗口边界时最多顺延一个字符，避免拆成两次换行。

## 4. 核心函数的实际流程

### 4.1 三个 Parser.parse：不同格式进入同一个出口

[Parser](../app/parse.py) 是抽象基类，类似 Java 抽象父类：约定必须实现 parse(path)，复用源文件和字符总量检查。

- TextParser.parse 严格用 utf-8-sig 解码。它接受 UTF-8，也去掉开头 BOM；未知编码报 unsupported_encoding，不用替换字符硬凑成功。
- PdfParser.parse 使用 pypdf，先拒绝加密与超页数，再逐页 extract_text，记录真实页序。整份无可提取文字报 pdf_no_text，不做 OCR。
- DocxParser.parse 先检查容器与解压规模，再按正文顺序访问段落和表格。合并格只提取一次；嵌套表格保留父格坐标；单元格中内表前后的正文分别标记 segment，避免位置含糊。没有 DOCX 假页码。

Office 加密 DOCX 常见为 OLE 容器。实现识别头和加密包流标记并拒绝解密；测试模拟这些标记，不等于对各种 Office 加密格式做了兼容认证。

ParseError 携带稳定错误码与状态，已知库异常保留异常链。进程结果记录异常类名，不把可能含私人正文或路径的异常消息写进报告。

### 4.2 parse_file：确保解析的是刚才登记的版本

[parse_file](../app/parse.py) 是生产安全入口，按顺序：

1. 再核对当前本机授权和 root_id 登记，root_id 本身不授予读取权。
2. 复用 A1 逐层 O_NOFOLLOW 打开，拒绝链接或路径替换。
3. 对比设备号、inode、大小、mtime，与本次稳定哈希观察一致才继续。按 2026-11-11 用户要求，ctime/atime 不参与来源稳定性及正文有效性判定。
4. 在项目根 `temp/parse-*/` 临时子目录内按 1MiB 复制，同时重算 SHA256，增长超限就失败；结果 JSON 也放在这次的子目录内，不使用 DATA_DIR。
5. 对比读后属性、总字节和哈希，再安全重开原路径复核。
6. 将应用快照交给 parse_snapshot，结束后清理快照。

快照像受控复印件，解析器不会重新追随一个可能已经换掉的源路径。最终提交前仍复核原路径，变化就不把旧复印件登记成当前正文。

这不是整个文件系统的原子快照，也不防御同账号恶意竞态。来源不稳定时不偷偷把新字节绑定到旧内容版本；提交前变化仍整批拒绝。

### 4.3 parse_snapshot / _parse_worker：让卡住的解析器可以被终止

[parse_snapshot](../app/parse.py) 用 multiprocessing 的 spawn 启动独立 Python 进程。父进程负责计时和回收，[_parse_worker](../app/parse.py) 负责选择 Parser、解析并写结构化 JSON。

正常路径：启动 → 等待结束 → 检查退出码 → 读完整结果 → 校验结构 → 返回 ParseResult → join/close。

超时路径：到期仍活着 → 返回前进入 finally → terminate → 等待回收 → 必要时 kill → join/close → 返回 parse_timeout。默认解析期限 30 秒，终止回收可有额外短暂等待；超时进程不会继续占着下一文件的名额。

结果写唯一临时文件，不用管道传整份正文，避免“子进程等管道空位、父进程等子进程退出”的互相等待。不会意外复用旧成功结果；坏 JSON 或假称 ready 却没有正文都会失败。

生产只有一个后台工作线程，前一个解析进程回收后才处理下一个，并发 1。HTTP 线程仍能查询健康与任务状态。Mac spawn 正常、超时、崩溃和串行回收都有实际测试。

### 4.4 chunk_blocks：把来源块裁成卡片

[chunk_blocks](../app/chunks.py) 先检查 `0 <= overlap < target`，避免零步长；逐个来源块从零切片，保存原文区间、规范化副本、位置与编号，下一窗口从 end-120 开始，到尾部停止。全块数超限抛错，不返回截断列表。

块 ID 用 file_id、content_rev、seq 生成确定性 UUID。同文件同版本重复处理，ID 不变；换内容版本或换同内容副本文件，ID 不同。不是用内容哈希合并文件。解析规则版本另存 parser_version，并在读取时过滤，规则升级后不混用旧块。

### 4.5 _prepare_content / scan_root：组织整次扫描

[_prepare_content](../app/scan.py) 先筛选可复用正文，再依次解析其余文件并切块，把状态与块暂存在内存计划。成功为 ready，损坏为 failed，加密、未知编码、空文本和单文档超限为 unsupported。坏文件不阻止健康文件继续。

根据 2026-11-10 的优化要求，`scan_root` 将 A1 身份计划中 action=unchanged 的文件 ID 交给正文准备函数。只有旧记录为 ready、正文块非空且全属于当前 content_rev/PARSER_VERSION、序号连续、块数量匹配该版本最近成功解析诊断时才复用。检查只读取块元数据，不加载正文全文。返回值是 `(parsed, reused)`：前者保存实际解析尝试，后者为复用文件 ID 到保留块数的映射。

复用文件不进入 `parse_file`，所以不会复制快照、启动子进程或重新分块；旧块的 ID、indexed_at 和解析历史保持原样。报告增加 reused（复用文件数）和 reused_chunks（保留块数），原 parsed/chunks 只计本次实际处理；content.results 也不会伪造一次解析尝试。全库块预算先包含其他根已有块与当前根复用块，再累计新块。

新文件、内容修改、上次失败、从未解析、缺块或解析规则升级仍走解析。改名或仅元数据更新也暂不复用；本次只优化“文件登记完全不变”的情况。每次扫描仍完整检查稳定哈希，提交前也复核全部稳定来源，包括已复用的文件。因此这不是 A4 的轻扫或定时增量队列。

[scan_root](../app/scan.py) 仍是唯一正式入口：A1 观察与身份协调 → 按 verify_content 决定正文处理 → 复核来源与旧数据库快照 → 在一个短事务内保存全部结果。

没有提前单独提交某个文件为 parsing，以免整批失败留下半份版本。jobs.phase 表示正在处理哪个阶段；files.status 表示最后完整提交的状态。读取正文另查源指纹，所以磁盘变了而事务尚未提交时也不能读出旧证据。

### 4.6 apply_content_records：一次切换，不留下半份版本

[apply_content_records](../app/db.py) 与文件登记共用一个 SQLite 事务：清理非 ready/非当前版本块 → 按文件整份替换正文 → 保存无全文诊断 → 复查全库总块数 → 外层同时提交报告。

任一 SQL 错误都会回滚本次文件状态、版本、正文与诊断。旧数据库状态可留下供排查；磁盘若已变化，读取函数仍拒绝旧证据。失败任务另记无正文的错误报告。

“删除旧块”是删应用数据库中的摘录，不是删原文件。

### 4.7 read_current_chunks：取卡片前检查是否过期

[read_current_chunks](../app/db.py) 只收 file_id，后端从数据库定位。2026-11-15 按用户确认的精简方案改为复用统一的 read_file_evidence：初始根授权通过后，SQL 筛选 ready、文件归属、绑定 content_rev 及当前 parser_version 的块，最后一次安全打开源文件核对指纹，并比较绑定记录与数据库当前整行；属性核对后再复查授权与数据库行，不重复打开源文件。授权失败/失效的原列表接口约定保留，见 [D24](decisions.md#d24-集中正文证据核验与一次来源复核-2026-11-15)。这不改变解析副本复制、哈希、扫描提交前复核等写入正文时的独立安全检查。

这是 A2 内部读取函数，不是 A3 搜索接口。数据库仍有历史哈希，或者有人手动标 ready，也不能绕过版本和真实来源检查。

## 5. 数据库、状态与历史

schema 2→3 保留 roots/files/jobs/idempotency，新增 chunks、parse_attempts 和 jobs.phase。版本 1→2→3 迁移也有测试，未知版本仍拒绝。

| 表 | 可以理解成 | 职责 |
| --- | --- | --- |
| files | 登记簿 | 文件身份、内容版本和可用状态 |
| chunks | 当前卡片盒 | 原文、规范化副本、版本、位置和偏移 |
| parse_attempts | 处理记录单 | 版本、哈希、错误码、异常类名、计数和时间，不留全文 |
| jobs | 扫描回执 | 实际阶段与无正文报告 |

手册 A2 的“保留历史记录”按第 23 章落实为诊断元数据，不是永久保存历史全文。

| 情况 | 结果 | 当前正文 |
| --- | --- | --- |
| 稳定且解析成功 | ready | 只读当前版本 |
| 未知编码、空文本、加密、单文档超限 | unsupported / 各自错误码 | 无，不截断成功 |
| 损坏文档、超时、进程崩溃/启动失败/结果损坏 | failed / 各自错误码 | 无，健康兄弟文件继续 |
| 快照来源变化 | unstable / source_changed | 无，提交前变化仍整批拒绝 |
| 全库 MAX_CHUNKS 超限 | 整批失败、不应用计划 | 不插入截断结果 |
| 写库失败 | 整批回滚 | 不出现半份新版本 |

`complete=false, applied=true` 是部分失败，但健康结果和明确故障状态已经保存；不是全部工作失败。CLI 退出码 1 提醒仍有未完成项。

## 6. 怎样运行与调整上限

独立 CLI 之前正常停止持有同一 DATA_DIR 锁的服务，不删锁文件绕过。

```sh
# A2：扫描、解析、分块、保存
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --verify-content
# A1：只检查哈希、不写库
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --verify-hash
# A1：只清点元数据、不读源正文、不写库
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo --metadata-only
# 默认或 --sync：同步登记，不启动正文解析
.venv/bin/python -m scripts.scan --config data/config.local.demo.toml --root-id demo
```

网页默认发送 verify_content=true，点击扫描进入 A2；API 显式 false 只扫描登记。启动不自动扫描，GET 无扫描副作用。

| 本机 TOML 配置项 | 默认 | 作用 |
| --- | --- | --- |
| MAX_PDF_PAGES | 200 | 单 PDF 实际页数 |
| MAX_TEXT_CHARS | 200000 | 单文件提取原文字符数 |
| MAX_CHUNKS | 20000 | 同一数据库总块数，包含其他根 |
| MAX_DOCX_UNCOMPRESSED_MIB | 64 | DOCX 声明解压总量 |
| PARSE_TIMEOUT_SECONDS | 30 | 单进程解析期限 |

模板见 [config.local.example.toml](../config.local.example.toml)。服务配置改后重启，CLI 每次读取。单文件字节上限沿用 `--max-file-mib`，默认 20MiB。网页不能更改根授权与本机配置。

## 7. 测试怎样证明行为

测试是自动实验：准备资料 → 调用真实函数 → assert 断言结果。pytest 收集 test_ 开头的函数；断言不满足就失败。

- tmp_path：pytest 提供的独立临时目录，不碰真实资料。
- fixture：`@pytest.fixture` 标记准备步骤。测试参数写 authorized 时，pytest 先调用夹具，把返回值交给测试；不是把函数对象直接当数据。
- monkeypatch：只在本测试临时替换函数，精确制造故障时机，结束后恢复，不改生产源码。
- parametrize：同一行为用多组输入重复验证，如普通/BOM 文本、空白/损坏/加密 PDF。
- raises：声明操作必须抛指定异常；没抛或类型错都失败。

### 7.1 解析器与分块

[解析测试](../tests/integration/test_document_parsing.py) 断言原文与规范化副本、PDF 中间空页后的真实页序、DOCX 段落与表格顺序、合并/嵌套格位置及各类错误。

[分块测试](../tests/integration/test_text_chunks.py) 使用能逐字区分的 1500 字符文本，精确核对三个区间、120 字符重叠、短尾块、`原文[start:end]`、同版本 ID 稳定和不同版本/副本 ID 分离，不是只检查“返回了列表”。

### 7.2 重点：版本变化、失败与恢复

[test_content_change_failure_and_recovery_never_reuse_old_text](../tests/integration/test_content_pipeline.py) 的过程：

1. 写“退货期限30天”，真实扫描解析，记下 file_id、版本 1 与块 ID。
2. 改成无法按 UTF-8 解码的字节。扫描前读取当前块，就应因源指纹改变而返回空。
3. 真实扫描解析失败；file_id 保留，版本变 2，unsupported，块表为空。
4. 修复成“退货期限14天”，真实解析成功，版本变 3，新块 ID 不同，正文只能是 14 天。
5. 历史状态为 ready→unsupported→ready，当前块和诊断均不能保留旧的“30天”正文。

这一次验证了身份、版本、失败、失效、恢复与诊断，不靠修改搜索答案通过。

### 7.3 重点：真正终止超时子进程

[test_timeout_terminates_and_reaps_process_then_allows_retry](../tests/integration/test_parse_isolation.py) 的过程：

1. 临时把下一次真实 spawn 的目标换为 stalled_worker。
2. 子进程先写启动标记，再停留 60 秒模拟卡住。
3. 测试期限为 1.5 秒，仅缩短测试等待，生产默认仍是 30 秒。
4. 断言有真实启动标记、结果为 parse_timeout，耗时远小于 60 秒。
5. active_children 中不能再有刚才的 PID。
6. 恢复真实解析器，下一份正常 TXT 必须成功，临时结果文件必须清理。

它验证“真的启动、终止、回收、之后还能用”，不是只返回一个假的 TimeoutError。

### 7.4 重点：写库一半时出错

[test_content_sql_error_rolls_back_version_and_chunks](../tests/integration/test_content_pipeline.py) 先保存旧正文，再改源文件。包装函数调用真实 apply_content_records，让新块确实执行过 SQL，再故意抛 OperationalError。

随后必须验证文件登记和块表完全回到操作前，诊断次数不增加；磁盘已变，所以内部读取仍返回空。若文件状态、块和诊断分开提交，这个测试会暴露半份切换。

### 7.5 其他关键测试

[完整链路测试](../tests/integration/test_content_pipeline.py) 还覆盖 13 个样例的真实解析、TXT/PDF/DOCX 逐字核对、重复无重复块、改名保号、扫描清除变更/删除的旧块、超时可重试、全库超限整批回滚、跨根计数、解析后来源变化、无全文报告、授权/版本过滤、真实 schema 2 迁移和 CLI 正常/失败。

[API 测试](../tests/security/test_scan_api.py) 证明 true/false 实际控制正文解析、报告无正文、进入 parsing 后健康接口仍响应。原有鉴权、Host/Origin、ID、幂等、容量、锁、链接与稳定哈希测试继续执行。

## 8. 实际验证与限制

修改前完整基线为 116 passed，1 条已有 Starlette/httpx 弃用提示。先写解析/分块测试时因缺少 DocxParser、chunk_blocks 而收集失败；实现后这组为 24 passed。阶段中完整链路为 18 passed，全量为 167 passed；补充边界后继续检查，最终结果记录在下方。历史数量只代表对应时点。

限制：PDF 复杂版面提取顺序不保证，混合扫描页没有 OCR；DOCX 处理正文段落和表格，不宣传覆盖页眉页脚、浮动文本框、批注等所有 Office 对象。没有启用系统硬内存上限或测量峰值内存；超时和解压保护不等于完整资源沙箱。普通结束与超时清理快照；父进程被强制杀死时可能留下项目根 temp 中的临时子目录，不自动重放未结束任务。旧 DATA_DIR 中可能存在的历史残留不会被本次改动自动删除。

本轮未扫描私人资料、调用真实模型/云、打开本机文档或修改本机数据库与原有 demo 资料；样例解析均在测试临时目录。未新增依赖、提交或推送 Git。浏览器人工点击、用户人工逐字抽查与无 AI 独立讲解仍待用户进行，不标为已掌握。

### 最终检查 2026-11-09

| 实际命令或检查 | 结果 |
| --- | --- |
| `sh scripts/frontend.sh run build` | 成功，Vite 产物已更新 |
| `.venv/bin/python -m pytest -q` | 172 passed，1 条已有 Starlette/httpx 弃用提示，12.39 秒 |
| `git diff --check` | 通过 |
| `git status --short` | 已核对已有修改及新增 A2 文件；没有暂存、提交或推送 |
| 编辑器诊断 | 解析、分块、数据库、扫描、配置、任务、CLI、新测试与 Vue 页面未发现错误 |
| Markdown 本地链接检查 | 检查 89 个本地目标，缺失 0 |

前一轮沙箱中 Git 无法定位系统开发工具，本轮在获准的沙箱外只读检查中成功运行，不安装或改动开发工具。测试通过数量从基线 116 增加到 172，共新增 56 个测试用例（含参数化输入和新增 API 用例）；没有为通过测试而删除原有行为测试。

### 临时目录独立 2026-11-10

用户要求将副本从 DATA_DIR 移到项目根 temp，并排除 Git。路径由 [paths.py](../app/paths.py) 的 PARSE_TEMP_DIR 固定；prepare_parse_temp_directory 检查链接和资料根边界后按需创建，parse_file 继续使用 TemporaryDirectory 管理每次的 parse-* 子目录。只变更临时数据位置，不改源读取、哈希、版本或超时规则。

扫描与安全源打开会跳过这个应用临时目录及其子树，资料中其他同名 temp 目录不受影响；[.gitignore](../.gitignore) 使用 `/temp/` 排除整棵目录。清理只针对本次子目录，不删除其他内容，不搬移或删除历史残留。目录分离只便于管理和限制误用，不是操作系统沙箱。此前生成的 PDF 是 2026-11-09 的解释记录，位置说明以本节和当前规格为准。

新增 [临时目录测试](../tests/integration/test_parse_temp_directory.py) 覆盖默认项目路径、实际副本位置、正常/超时清理、保留其他文件、符号链接及祖先链接拒绝、资料根内写入拒绝、扫描排除与普通同名目录保留。既有解析/API 测试使用 [测试夹具](../tests/conftest.py) 将父进程临时根映射到 tmp_path；CLI 子进程使用项目默认 temp，输入均为自生成测试资料，结束后清理自己的子目录。

实际检查：目录/解析/正文/API 相关测试 42 passed；`.venv/bin/python -m pytest -q` 为 179 passed、1 条已有弃用提示。Git check-ignore 确认临时根、输入副本与结果 JSON 都命中 `/temp/`，git ls-files 确认没有已跟踪 temp 文件，git diff --check 通过，编辑器未发现错误。前端未改，沿用已存在构建；项目 temp 已创建且测试后为空。没有修改依赖、原文档或历史 PDF，没有提交或推送。

## 2026-11-10：未变化正文复用验证

先用重复扫描测试证明原流程仍调用解析器，再实现正文复用。相关正文链路与 API 测试 35 passed；补充规则升级及失败重试断言后，全量 `.venv/bin/python -m pytest -q` 为 189 passed、1 条已有弃用提示。`sh scripts/frontend.sh run build` 成功；`git diff --check` 通过，编辑器未发现修改代码的错误。

重点阅读 [完整链路测试](../tests/integration/test_content_pipeline.py)：重复扫描时把解析入口替换成“一旦调用就失败”，证明真正跳过；逐项删除正文、删除尾块、污染块版本或删除成功诊断，证明不会错误复用；降低总块数上限，证明保留块仍计入预算；在复用判断后修改源文件，证明提交前仍能拒绝变化来源。另有混合新增/修改、解析器版本升级和失败文件重试测试。本次没有测量性能提升比例，也没有执行浏览器人工点击。

## 2026-11-11：忽略 ctime 单独变化

来源指纹统一只比较 dev、ino、size、mtime_ns；ctime 继续作为观察数据保留，但不会单独使正文失效。身份协调对仅 ctime 变化沿用旧登记值，所以完整正文仍可复用，不更新文件行或新增解析尝试。所有使用 `_signature` 的哈希、副本、提交前及当前正文读取检查一起生效。数据库并发快照比较不属于来源指纹，仍核对完整记录。

新增 [完整链路回归](../tests/integration/test_content_pipeline.py) 在每次元数据观察中模拟不同 ctime，验证首次扫描及解析成功、当前正文可读、再次扫描复用且文件行/块/诊断不重写。[隔离测试](../tests/integration/test_parse_isolation.py) 补充等长改写并恢复 mtime 的情况，验证副本仍由哈希核对拒绝。边界明确为：只比较元数据的检查无法检测等长且恢复 mtime 的改写，不能承诺读取接口在这种情况下自动发现变化。

实际检查：相关测试 93 passed，全量 `.venv/bin/python -m pytest -q` 为 191 passed、1 条已有弃用提示；`git diff --check` 通过，编辑器未发现修改代码错误。前端未改，沿用已有构建产物；用户调试进程未操作。旧进程需由用户结束并重新启动，才会使用新逻辑。

## 2026-11-11：解析启动成本优化与测量

优化前，每个新解析进程都会导入 PDF 和 Office 库，纯文本也承担这部分成本。现在对应库移入相应 Parser.parse，解析输出及子进程生命周期不变。新增 [依赖加载测试](../tests/integration/test_document_parsing.py) 在全新解释器中验证 TXT 不加载 docx/lxml/pypdf、PDF 只加载 pypdf、DOCX 加载 docx/lxml，并检查提取文本相同。

仅使用自生成 13 文件，每组在独立临时数据库中运行三次首次正文扫描。普通独立脚本中位数 1.6904→1.0415 秒；模拟服务入口重复导入时，旧全量加载与按需加载中位数 3.8677→3.2378 秒。均生成 13 个块，11 成功、1 失败、1 不支持；相关完整 counts 一致。测量不含人工断点停留，未采样用户当前调试进程，不能把这些数字当作真实资料或调试模式的保证。

相关测试 62 passed，全量 `.venv/bin/python -m pytest -q` 为 194 passed、1 条已有弃用提示；git diff --check 通过，编辑器无本轮错误。前端未改，沿用已有构建产物。未改变单进程并发、超时、安全校验、分块或事务协议。

## 2026-11-14：按 karpathy-guidelines 局部精简

扫描流程和数据协议保持原样。报告生成从“每个文件都循环查最终状态”改为“解析后建立一次 ID→状态索引”，继续展示解析之后的 ready/failed/unsupported 等实际状态。元数据采集复用已有构造函数，只读数据库调用复用既有连接管理器。任务失败补记仍保留两层兜底和 SQL 终态保护，只是已结束任务在查询时就返回，不再构造无用报告。CLI 合并锁范围，前端删除重复赋值；初始化成功提示修正为当前数据库版本。

修改前全量 194 passed，修改后相关测试 108 passed、全量 201 passed（各有 1 条已有弃用提示）。前端已重新构建；git diff --check 及编辑器检查通过。新增断言覆盖终态保护和报告实际状态，未删测试或放宽来源校验，未改解析器、分块、依赖或目录结构。详细取舍见 [D20](decisions.md#d20-局部精简与行为回归-2026-11-14)。
