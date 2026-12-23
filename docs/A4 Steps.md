# A4 实现步骤：增量更新与新鲜度

2026-11-24 新增根授权与位置恢复：schema 升至 5，普通服务使用 SQLite 多根授权，前端经本机系统窗口选择并明确确认可新增/重绑；异常根不消失，旧 TOML 不覆盖新位置或复活停用授权。A4 待办、扫描、搜索/预览/打开新增绑定版本保护，管理动作仍在唯一 worker。每根独立搜索快照，重绑保留逻辑根和相对路径身份但清理旧派生正文、完整核验；清除/停用与普通文件修改的页面处理不同。完整说明与验收集中在 [根授权实现](<Root Authorization.md>)，本文其他 schema 4 检查数量属于当时历史记录。

本轮依据 [PDF 手册](reference/个人文件检索找回与整理助手开发手册.pdf)第 11 章，以及第 21、23—27、30、32 章实现。保留 D18 的来源指纹与 D25 的名称候选规则，不接入 A5、模型、OCR、整理或恢复，不修改原资料。工程结果、浏览器人工验收和用户独立练习分别记录。

## 1. A3 到 A4 增加了什么

A3 已能搜索、预览并在返回前拒绝失效正文，但需要主动扫描才能取得新内容。A4 在服务运行时主动发现变化，先阻止旧正文继续成为证据，再安排稳定采样、哈希、必要解析和索引更新；页面保留正在阅读的副本并标记过时状态，不自动替换结果。

这里有两类工作：轻扫只看文件属性，完整校验才读取所有候选的字节。不能把每 30 秒完整读一遍文件称为轻扫，也不能把搜索时拒绝旧片段称为已经更新索引。

| 手册第 11 章要求 | 实现位置与行为 | 验证 |
| --- | --- | --- |
| 1 刷新、30 秒轻扫、恢复协调 | [任务管理](../app/jobs.py)、[协调器](../app/freshness.py)、[页面](../app/static/src/App.vue)；恢复执行后补一次到期协调 | 真实计时线程测试、长调度空档测试；实际休眠仍待人工验收 |
| 2 先 stale、再哈希/解析 | [discover/process](../app/freshness.py)、[scan_root](../app/scan.py)；相同哈希可恢复受保护的完整当前块 | 修改失效顺序、同哈希复用、缺块重解析 |
| 3 每日完整校验、CLI | [freshness 表](../app/db.py)、[CLI](../scripts/scan.py)；保存尝试及完整成功时间 | 元数据保留改写、重建协调器不重置每日期限、部分失败不记完整成功 |
| 4 去重、2 秒采样、有限退避 | 文件待办、活跃路径唯一索引、due_at；首次加最多两次重试 | 同路径合并、三轮不稳定采样、2/4 秒退避、读取前失败预算、健康文件继续 |
| 5 改名、删除、清除派生索引 | 原身份规则、范围隔离；[本机清理命令](../scripts/clear_index.py)暂停自动更新 | 改名保号与 path_rev、副本独立 ID、删除、不可访问范围、清理后源字节不变 |
| 6 持久任务与启动中断 | jobs 的 queued/running/succeeded/failed/interrupted；启动将未完成项中断 | 既有重启测试及清理/中断测试；不重放旧操作 |

## 2. 谁创建谁，谁在哪个线程工作

[应用生命周期](../app/main.py)先持有 DATA_DIR 的操作系统进程锁，核对/迁移数据库，然后构造一个 [ScanManager](../app/jobs.py)。它持有配置、搜索索引、应用变更锁、接单锁、单线程执行器和一个 FreshnessCoordinator。

构造函数中的 `self` 是本次创建的管理器实例；`self.freshness = FreshnessCoordinator(self)` 把同一个管理器引用交给协调器。协调器保存 `self.manager`，因此它调用 `self.manager._rebuild_search()` 时，调用的是原管理器实例的方法，没有复制管理器或创建第二个 worker。

- `filemind-clock` 计时线程每 0.25 秒尝试提交一次维护唤醒；它不扫描、不写数据库。只容许一个尚未完成的维护唤醒，避免休眠后积压所有错过的 tick。
- `filemind-scan_0` 是唯一执行 worker。它串行处理手动扫描、轻扫、到期文件任务与快照构建。
- 解析仍使用一次一个独立子进程，默认 30 秒超时；子进程终止与回收沿用 A2。
- HTTP 请求可以查询、搜索或受理任务，不等待后台采样、解析完成。

停机先设置关闭标志、停止并 join 计时线程，再等待已经受理的 worker 工作收尾，最后由生命周期清除会话并释放进程锁。长扫描的协调安全点在关闭后不再产生新的周期工作。

## 3. 一个完整例子：30 天变成 14 天

下面的 F1、r1、S1 以及数值指纹是讲解用的简化记号，不是用户资料或本机运行日志。测试用例实际创建相同的自写 receipt.txt，验证 30→14 的流程。

初始状态：F1 的正文是“退货期限 30 天”，正文版本为 1，路径版本为 1，文件状态 ready。chunks 表保存该版本的原文、规范化文本和位置；搜索快照 S1 保存 TF-IDF 数值矩阵与块身份，不保存原文。假设旧登记指纹为 `[dev=1, ino=101, size=19, mtime_ns=1000000000]`。

用户将原文件改成“退货期限 14 天”。两个字符串字节数可以一样，但修改时间通常改变；新观察指纹假设为 `[1,101,19,2000000000]`。ctime 仍会采集，但遵守 D18，不把它放入来源指纹。

```text
计时线程提交维护唤醒（不读资料）
  → 唯一 worker 进入 cycle，发现 30 秒期限已到
  → discover 安全枚举目录，只取得属性和成功范围
  → 读取数据库旧 files 行，比较 dev/ino/size/mtime_ns
  → 短事务 A：登记 F1 的文件待办 + files.status=stale + 根 revision 增加
  → 提交事务 A：此刻旧正文退出有效证据
  → 返回 worker；F1 的待办保存在 jobs，due_at 指向两秒之后
  → 后续 tick：process 安全打开 F1，只读属性，核对第二次采样
       不同：更新采样和到期时间；连续三轮不同则 unstable
       相同且间隔足够：任务 running，attempts 增加
  → scan_root(target_paths={receipt.txt})，只读目标字节，其他候选只保留登记
  → 稳定哈希、身份计划；确认内容改变，准备 content_rev=2
  → 安全临时副本 → 独立 Parser 子进程 → 新 chunks
  → 复核来源、授权、旧数据库整行
  → 短事务 B：切换文件版本、新块、诊断和扫描报告
  → 文件待办 succeeded；确有正文变化才构建并发布 S2
  → 页面轮询文件状态/版本，保留结果，为受影响的阅读副本标记过时
```

“任务排队”是把受限目标、采样指纹、到期时间和状态写入 jobs；不是把整份正文复制到待办单。它类似一张“稍后核对这份资料”的单据，而 files 是当前登记簿，chunks 才是当前正文表。

### 从变量形状看执行顺序

| 变量或对象 | 数据从哪里来、保存在哪里 | 后面谁用 |
| --- | --- | --- |
| candidates | 安全枚举返回的 FileMetadata 列表，当前根全部候选，暂存 Python 内存 | discover 比较；正式扫描构造观察 |
| previous / by_path | SELECT files 取得全部旧登记；by_path 只含非 missing 的活跃路径，内存字典 | 身份与变化比较，不是新的授权来源 |
| payload | 如 `sample=[1,101,19,2000000000]`、采样时刻、samples=0；JSON 写 jobs | process 判断是否到了二次采样时间及是否同一观察 |
| due_at | UTC 墙上时间的秒数，写 jobs | worker 只挑已到期工作，不睡住等待该文件 |
| stable / plan / records | 本轮稳定哈希观察及身份计划；文件级任务 stable 只包含目标文件 | 解析与提交前复核，尚未写 files |
| parsed / reused | 实际新解析结果列表、可复用文件 ID→块数量；都在内存 | 同一提交事务写正文或恢复有效当前块 |
| S1 / S2 | 进程内不可变快照，数据库中没有这两个 Python 对象 | 每个搜索持有其中一份完整引用 |

列表下标通常从 0 开始，chunks.seq 也从 0 开始；content_rev/path_rev 的初始版本是 1，PDF 的 locator.page 从 1 开始。这几种数字含义不同。

### 为什么要有两个事务

事务可以理解为应用数据库的一组操作“全部提交，或者本组回滚”。事务 A 已提交 stale，保证等待与失败期间不放行旧证据；事务 B 才保存准备好的新正文。

如果解析后文件又被修改，提交前复核会拒绝事务 B，或者本组 SQL 失败后回滚。这不会撤销早已提交的事务 A：F1 仍不可作为 ready 正文，不能因为“新版本没写成”又回退到 30 天旧证据。

content_rev 仅在稳定哈希确认内容不同后按原规则递增。失败重试看到已经登记的相同新哈希时，不再次凭空增加版本。仅改名增加 path_rev；同内容副本始终有不同 UUID。

| 时刻 | files.status（数据库） | 文件任务状态（数据库） | content_rev / path_rev（数据库） | 当前快照（内存） |
| --- | --- | --- | --- | --- |
| 修改前 | ready | 无未完成任务 | 1 / 1 | S1 |
| 事务 A 提交后 | stale | queued | 1 / 1 | S1，正文读取受阻 |
| 等待二次采样 | stale | queued | 1 / 1 | S1 |
| 哈希/解析时 | stale | running | 1 / 1；内存计划已准备 2 / 1 | S1 |
| 事务 B 提交后 | ready | running，等待收尾 | 2 / 1 | 可暂时仍是 S1，旧版本引用被剔除 |
| 任务/索引更新后 | ready | succeeded | 2 / 1 | S2；旧查询可仍持有 S1 |

文件变 ready 不等于新快照已经发布；任务完成、文件版本、页面 revision 和快照 generation 也不是同一个计数。

### 什么地方实际读写了什么

1. 轻扫枚举、stat/fstat 只读取文件属性，不读取正文、不计算全文哈希。
2. 哈希阶段只读源字节；解析阶段把安全快照写入项目 temp 下本次任务自己的目录，Parser 读的是副本。最终只清理该任务子目录，不清空 temp 或删除旧残留。
3. 当前正文和索引构建读的是数据库 chunks，而不是搜索时重新解析原文件。原文展示使用 text，TF-IDF 使用 normalized_text。
4. SQLite 写入保存的是应用自己的登记、正文和任务数据。产品不改写 receipt.txt，测试或练习中修改自写副本是为了模拟外部编辑。

## 4. 同哈希复用与失败分支

失效时当前块可暂留原 chunks 表，但只在该路径存在未完成文件待办时受保护；所有正文入口仍要求 ready，不能凭旧 sha256 或旧快照读取 stale 块。这里没有新建历史全文缓存。

处理后哈希相同，且块版本、解析规则、连续序号、数量和成功诊断均完整一致，才恢复 ready 并复用这些块。哈希改变、最终失败或无待办保护的失效块被清除。缺块、旧解析规则、无有效成功诊断都要重解析。

| 情形 | 文件状态与影响 | 任务/重试 |
| --- | --- | --- |
| 仅 ctime 改变 | 不失效、不读全文，登记不更新 | 不产生待办 |
| 指纹变化但哈希相同 | 只更新必要元数据；完整当前块可恢复 ready，正文版本不变 | 成功，不无谓重解析 |
| 内容哈希变化 | 准备新 content_rev，提交新正文后 ready | 成功或独立文件错误 |
| 二次采样不断变化 | 最多三轮重采样后 unstable；旧正文不可用 | failed，停止，手动可重试 |
| 临时解析超时/进程崩溃等 | 只影响当前文件，健康文件继续 | 首次加最多两次，2/4 秒退避 |
| 读取前文件已不可访问 | 同样消耗有限处理预算，不能停在 attempts=0 无限重试 | 最多三次；后续轻扫再确认 missing/unavailable |
| 损坏、编码不支持等永久错误 | 保留 failed 或 unsupported，不虚构正文 | 首次后终止；手动或每日完整校验可开启新周期 |
| 一个目录无权限 | 该范围 unavailable，其他范围继续；不误标全库删除 | 范围错误，不能记完整成功 |
| 真正删除 | 完整枚举且路径复核消失才 missing，清除当前块 | 默认搜索无已删除文件 |
| 服务重启 | 不假设旧线程还在运行 | queued/running→interrupted，不重放；同指纹中断项等待用户刷新 |

普通 30 秒轻扫不会把同指纹的 failed/interrupted 项不断创建为全新任务。指纹确实变化、用户主动刷新或每日完整校验，可以重新开启有限周期。哈希内部“读取变化后最多再读一次”是既有稳定读取机制，和文件任务的三次总处理预算分开计数，两者都是有限的。

新增文件的身份在稳定哈希后分配。可能的改名先暂缓判 missing，再经旧规则的唯一 dev/inode/hash 与无硬链接歧义确认；不是只凭 inode 就认为是同一文件。

## 5. 三类锁、旧查询与旧页面

| 机制 | 保护范围 | 不保证的事情 |
| --- | --- | --- |
| DATA_DIR 操作系统进程锁 | 服务或独立 CLI 独占应用数据目录 | 不锁住外部编辑器修改原文件 |
| `_submission_lock` | 手动申请幂等检查、受理容量、关闭与维护唤醒标志 | 不包住实际解析 |
| `change_lock` | worker 的扫描/协调变更；后续执行也必须共享 | 不阻塞普通查询直至整个扫描结束 |
| 搜索 `_lock` | 查询取得快照引用、后台交换完整快照；范围很短 | 不等待所有旧查询完成后才交换 |
| 搜索 `_build_lock` | 防止并发构建交错发布 | 不替代返回前证据校验 |

假设旧查询已取得 S1。后台在短锁里把当前引用换为 S2，旧查询局部变量仍指向 S1，Python 会让被引用的对象继续存在；新查询取得 S2。没有在查询中间原地修改 S1 的词表和矩阵，也没有等待旧查询全部结束。

S1 的候选只是块身份。正文仍须经数据库 SQL 筛选当前 ready、块归属、content_rev 和解析规则，再比较绑定整行与当前行、安全打开源文件比较 D18 指纹。整批结果返回前还会重新读 files，防止早先处理的候选在处理后续文件时被后台置 stale；正常路径不增加源文件打开次数。

纯正文候选失效就剔除。文件名命中可在独立位置核验通过后保留卡片，但清空旧片段、分数与索引时间；不能把名称命中当成 30 天正文仍然有效。

页面每秒读一次只读新鲜度接口。2026-11-24 按用户要求调整：后台变化保留卡片顺序、已显示片段与预览；按 file_id 比较状态、content_rev、path_rev、indexed_at，为受影响卡片与选中预览标注“文件已修改，以下为修改前的内容”，标记保留至主动重搜。旧卡片的原文/打开动作禁用，后端版本与来源检查不变。其他文件变化只显示固定目录提示，不标记健康卡片。普通网络失败保留阅读副本并提示无法确认；鉴权/根授权失败、切根和断开仍清除。

接口新增 files（不含正文的文件版本摘要）、index_ready、settled。settled 要求没有 queued/running 任务，没有 discovered/stale/parsing/failed/unstable/unavailable 等未就绪文件或根错误，同时 SearchIndex.matches_source 比较当前 ready 正文块版本集合与已发布快照来源；missing/unsupported 属于已确认不提供有效正文的终态，不会仅因其存在一直等待。不能仅用任务终态或全局 state=ready 宣称新索引可用。条件不满足时固定提示“文件夹正在变化，搜索内容可能有误”；观察到更新且条件满足后改为“新内容已可搜索”。“刷新结果”只重新提交用户当前查询，与“刷新索引”职责不同。

随后修正上述“条件不满足”的提示规则：settled=false 并不意味着仍在处理。只读接口增加 updating 和 has_issues，文件摘要增加最近文件任务 work_state。失败、unsupported、不可访问以及重试耗尽/中断后遗留的 stale 不再被当成无限更新；只有活动任务、未结束的采样/处理、正在构建的索引触发“文件夹正在变化”。无活动处理但有问题时，显示部分文件未完成索引，并根据 index_ready 告知其他有效内容是否可搜索；没有就绪快照则明确提示索引尚未就绪。仍保留所有失败诊断、重试限制和严格 settled 判断，不修改源文件或删除失败登记。

该提示修复实际检查：`sh scripts/frontend.sh test` 12 passed，`sh scripts/frontend.sh run build` 成功，`.venv/bin/python -m pytest -q` 282 passed、1 个既有 Starlette 弃用警告；相关编辑器诊断无错误。`git diff --check` 仍因系统 Command Line Tools 缺失不能运行。未操作正在运行的用户服务，浏览器页面点击待人工验收，需重启后端并刷新页面加载新代码。

搜索响应仍携带开始时的 freshness_revision，避免首次轮询与延迟旧搜索交错时重新引入过时结果。轮询不读源文件字节、不启动扫描、不重建索引；仍有发现/轮询/网络延迟，不保证文件落盘瞬间同步。旧片段只保留在已有页面内存，不新增数据库历史全文、持久浏览器缓存或旧正文读取接口。

本次交互调整的实际验证（2026-11-24）：`sh scripts/frontend.sh test` 11 passed；`sh scripts/frontend.sh run build` 成功；`.venv/bin/python -m pytest -q tests/integration/test_freshness.py tests/security/test_freshness_api.py` 25 passed；`.venv/bin/python -m pytest -q` 281 passed、1 个已有 Starlette TestClient 弃用警告。新增集成用例故意阻止快照发布，证明文件 ready 但旧索引仍在时 settled=false，发布后才变 true；前端用例覆盖无关文件变化、receipt 旧卡片/预览保留、更新完成后不自动搜索、主动刷新取得 14 天，以及普通断网保留/授权失败清理。修改的业务文件与集成测试编辑器诊断无错误。首次前端命令受沙箱限制无法读取用户级 nvm，经提权后使用原脚本成功，未安装新依赖。`git diff --check` 因系统缺少 Command Line Tools 无法执行。浏览器人工点击未执行；未提交或推送。

## 6. 周期、每日校验、Mac 恢复与清理

默认本机配置如下；时间项必须是有限正数，布尔值不能冒充秒数：

```toml
AUTO_UPDATE_ENABLED = true
LIGHT_SCAN_SECONDS = 30
FULL_VERIFY_SECONDS = 86400
STABLE_SAMPLE_SECONDS = 2
```

2026-11-24 按用户要求调整启动顺序：ScanManager 完整构造 FreshnessCoordinator 后，将 _initialize_search 提交至唯一 worker；该方法持 change_lock，先对已授权、启用且未暂停的根 discover(full=False)，提交失效和文件待办，再调用 _rebuild_search 构建快照。首次索引因此排除启动时已发现变化的旧正文。启动轻扫不哈希、不解析、不等两秒；两秒稳定采样及正文处理由后续文件待办执行，不必等完整更新结束才能使用健康文件的索引。目录枚举失败记录 coordination_failed，继续构建，不能把失败范围标 missing。

启动轻扫结束后将 next_light 设为当前时间加 LIGHT_SCAN_SECONDS，约 30 秒后的周期检查再判断每日校验；没有完整校验尝试记录或已到期时安排全体候选校验。AUTO_UPDATE_ENABLED=false 时启动仅重建数据库快照；暂停根不启动轻扫；无数据库不创建管理器，无授权不遍历源文件。启动任务在后台执行，HTTP 不等待枚举，索引发布前搜索明确未就绪。已校验过的根按持久 last_full_attempt 判断每日到期，重启不会归零。last_full 仅表示上一次整根实际完整成功；部分失败不覆盖它，成功范围和文件结果保留在扫描报告/文件任务中。失败的每日尝试至少间隔一个完整周期再自动重新开始，用户可随时主动刷新。

启动顺序调整验证：新测试直接构造真实 ScanManager，在 _rebuild_search 入口读取文件状态，断言自动更新时已是 stale、关闭自动更新或暂停时仍为 ready；禁止启动轻扫调用哈希/Parser，验证新快照不含失效块。测试只替换计时循环避免后台抢跑，原有真实计时线程集成用例继续保留。首轮完整回归 284 passed、1 failed，揭示未变化 unsupported 被轻扫重置 stale；修正为普通轻扫保留未变的 failed/unsupported/unstable，另补三种终态回归，不放宽原名称卡片断言。随后相关测试 41 passed，最终 `.venv/bin/python -m pytest -q` 288 passed、1 个已有 Starlette 弃用警告。相关编辑器诊断无错误。前端未变且已确认现有构建产物存在，未重装依赖或重复构建。`git diff --check` 因系统缺少 Command Line Tools 未能执行。未重启用户服务，真实浏览器启动验收待用户操作。

周期/持久 due_at 使用 time.time 墙上时间，应用恢复执行后会发现期限已过，一次协调后把下一期限设为“现在+30秒”，不积压休眠期间所有 tick。两次采样间隔使用独立 monotonic 时钟，防止墙上时间前跳绕过两秒稳定要求；旧进程的采样计时不跨重启复用。参照 [Python 3.13 时间文档](https://docs.python.org/3.13/library/time.html)。这采用到期协调，不是系统唤醒通知；实际合盖休眠尚未人工验证。系统时间回拨可能推迟墙上时间期限，应恢复时钟或手动刷新，不承诺抵御任意时钟修改。

唯一 worker 正在执行某个文件时不会并行轻扫。手动长扫描在每次哈希/解析之间设置协调安全点，当前单个解析可能占到超时上限；不能声称已经排队但尚未执行的轻扫完成了失效。30 秒是调度目标，60 秒是常见小文件试用目标，都不是任意资料规模的延迟保证。

清理索引使用本机命令，要求先停止同一 DATA_DIR 服务：

```sh
.venv/bin/python -m scripts.clear_index --config config.local.a4-practice.toml --root-id practice
```

它删除该根 chunks 和 parse_attempts，保留文件 ID、根授权、历史任务，将未完成项标 interrupted，把未缺失文件标 discovered，并暂停该根自动更新。进程锁阻止服务和清理命令并行，因此不存在旧 worker 在清理后回填；重启也不会重放中断项。页面刷新索引才恢复协调和正文重建。

清理索引不删除原文件；关闭自动更新不删除索引；撤销授权通过本机配置完成。这三件事不互相替代。

## 7. 三个关键测试怎么读

测试位于 [A4 集成测试](../tests/integration/test_freshness.py)、[接口安全测试](../tests/security/test_freshness_api.py)与 [Vue 状态测试](../tests/frontend/test_search_ui.mjs)。

1. `test_changed_file_invalidates_before_sampling_then_switches_version`：fixture 在 tmp_path 建立自写 TXT 与外部 DATA_DIR，先正式解析；修改成 14 天，调用真实 discover。先断言 stale、content_rev 尚未增加、当前证据列表为空、待办 attempts=0。把注入时钟推进 1 秒仍不得处理，再前进 1.1 秒才断言 ready/r2/14 天以及数据库无 30 天旧块。它证明顺序与状态转换，不是实际耗时测量。
2. `test_old_query_cannot_return_invalidated_body`：Event 是跨线程的“暂停/放行信号”。查询持有 S1 后在打分入口等待，测试修改文件并让唯一 worker 提交 stale，然后放行查询；断言正文搜索无旧片段，名称搜索仍可有无片段卡片。另有测试让第一个候选取完正文后、读取第二个候选时才失效，验证整批返回前核验。它们证明指定交错下的行为，不宣称检查后外部永远不能再修改。
3. `test_retry_budget_and_healthy_file_progress`：monkeypatch 仅把一个文件的解析结果模拟为超时，另一个文件仍调用真实 Parser。注入时钟前进到 due_at，依次断言健康文件 ready、故障文件两次退避后 attempts=3/failed，再轻扫没有新增无限任务。真实解析子进程终止/回收仍由既有隔离测试覆盖，模拟超时不能代替它。

fixture 是 pytest 在测试前准备并在结束后收尾的环境；tmp_path 是每个测试独立的临时目录；monkeypatch 的替换只在该测试中生效。测试辅助 execute 把协调提交到真实单 worker 并持 change_lock，没有在测试中暗开第二个扫描 worker。另有缩短间隔的真实计时线程集成测试，证明生产调度链确实运行。

## 8. 实测与检查记录

本轮真实测量使用 [measure_freshness](../scripts/measure_freshness.py)，仅创建/清理自己的系统临时目录；路径先 resolve，保留拒绝祖先链接的项目安全检查。设备记录：macOS 27.0.1、arm64/arm，Python 3.13.16；1 份自写 UTF-8 TXT、1 块，初始解析完成且服务索引已加载后修改。生产参数为 30 秒轻扫、2 秒采样。

- 最终独立测量，修改到观察到 stale：29.5255 秒。
- 修改到可检索到 14 天正文：31.7303 秒。
- 使用真实时钟与实际扫描/解析，不使用模拟时钟当性能结果；首次计时线程在索引加载前已经启动，因此第一项略小于 30 秒。
- 此结果只代表本次热服务单 TXT；未测大型目录、复杂 PDF、峰值内存或真实资料，不宣称统一保证。

最终检查：

- `sh scripts/frontend.sh run build` 成功，Vite 8.3.5，1599 个模块；未重新安装或升级依赖。
- `sh scripts/frontend.sh run test`：9 passed，覆盖旧响应、旧预览、轮询失败及首次修订号交错。
- `.venv/bin/python -m pytest -q`：280 passed，1 条已有 Starlette/httpx 弃用提示，39.91 秒。
- 编辑器检查本轮后端、页面、CLI 和新增测试未发现错误；只读 AST 校验 12 个 Python 文件、核对 73 个文档本地链接均通过，示例 TOML 解析通过、文档无行尾空白。
- `.venv/bin/python -m scripts.measure_freshness`：在全量测试结束后独立执行，真实结果如上；前一次探索测量为 29.6095/31.8843 秒，最终记录不采用该次数据。
- Git 命令因系统缺少 Command Line Tools 不能运行，git diff --check 未执行；未暂存、提交、推送或重置工作区。

最初回归暴露了旧版本迁移夹具未去除新增结构、旧测试将提前发布的失效快照当成扫描结束、未变化正文跳过构建后故障注入不再触发等问题。修正夹具并保留核心断言；失效无需重建数值索引，真正新正文提交后才发布。真实调度测试也改为等待文件任务收尾与完整校验时间，不能把文件 ready 的中间时刻当成整个协调结束。工程检查不替代浏览器人工点击、真实打开、实际合盖休眠和用户练习。

## 9. 可亲手做的独立练习（待用户执行）

以下操作在仓库根执行，先正常停止其他使用本练习 DATA_DIR 的实例。先确认 private/a4-practice 与 config.local.a4-practice.toml 不存在；若已存在，换一个新名称并同步配置，不覆盖旧练习。不要修改 demo_docs。

```sh
mkdir -p private
mkdir private/a4-practice
printf '退货期限 30 天\n' > private/a4-practice/receipt.txt
```

新建本机 config.local.a4-practice.toml，内容如下；路径相对该配置文件所在的仓库根：

```toml
ROOT_PATH = "./private/a4-practice"
DATA_DIR = "./data/a4-practice"
WRITE_ENABLED = false
MODEL_PROVIDER = "mock"
CLOUD_ENABLED = false
AUTO_UPDATE_ENABLED = true
```

```sh
.venv/bin/python -m scripts.init_db --config config.local.a4-practice.toml --root-id practice
sh scripts/frontend.sh run build
.venv/bin/python -m app.main --config config.local.a4-practice.toml
```

打开 http://127.0.0.1:8765，粘贴本机终端 token，选择 practice，点“刷新索引”。搜索“退货期限”，观察 30 天片段；只将本练习文件改为 14 天，等待自动协调，观察卡片与预览保留且标注修改前内容、固定提示先说明文件夹正在变化，稳定且索引发布后提示新内容已可搜索。点击“刷新结果”后查看 14 天新正文。TF-IDF 可能仍因“期限”等共同字串返回文件，验收应检查新结果正文不再有 30 天，不能只要求搜索“30天”必定零文件。再修改另一份不在结果中的自写文件，确认 receipt 保留且不被误标。上述浏览器点击仍待人工验收。

再删除自己新建的练习 receipt.txt，等待协调，检查默认结果不再包含它。健康检查、最近协调、完整成功时间和错误报告应各有实际含义。终端 Ctrl+C 正常停止后，可执行本节前面的清理命令，验证资料目录没有被产品删除；再次启动时自动更新暂停，刷新索引才恢复。练习中人为删除的是自己的测试文件，不是产品提供自动删除能力。

独立画出“修改→stale→等待→r2→新快照→旧查询剔除”的顺序，指出事务 A 与事务 B；解释哪些数据只在内存、哪些写入 SQLite。以上尚待用户实际操作与讲述，不能记录为已独立掌握。
