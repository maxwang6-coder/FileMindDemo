<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'
import { ElAlert, ElButton, ElCard, ElInput, ElTag, ElSelect, ElOption } from 'element-plus'

defineProps({
  writeMode: { type: String, required: true },
  modelMode: { type: String, required: true },
})

const tokenInput = ref('')
const connected = ref(false)
const connecting = ref(false)
const message = ref('尚未连接')
const error = ref(false)
// 会话凭证只存组件内存，不写 URL、浏览器存储、cookie 或控制台。
let sessionToken = null
let activeRequest = null
const roots = ref([])
const selectedRoot = ref('')
const job = ref(null)
const scanning = ref(false)
const scanMessage = ref('')
const submitting = ref(false)
let scanController = null
let pollTimer = null
let pendingKey = null
let pendingRoot = null
let sessionEpoch = 0
const freshness = ref(null)
let freshnessTimer = null
let freshnessController = null
let evidenceRevision = null
const freshnessNotice = ref('')
let observedUpdate = false
const managedRoots = ref([])
const rootSelection = ref(null)
const rootAlias = ref('')
const rootMessage = ref('')
const rootBusy = ref(false)
const rootReport = ref(null)
let rootTimer = null
let rootController = null
let rootOperation = null
let rootRequestKey = null
let rootRequestBody = null
let rootPollSequence = 0
const rootLabels = { healthy: '位置可用', disabled: '授权已停用', not_found: '原位置未找到',
  unavailable: '目录不可访问', device_changed: '设备信息变化，需要确认', identity_changed: '目录身份变化，需要确认' }
const rootErrorLabels = { overlapping_roots: '所选目录与已有根相同或互相包含；请选择独立目录，或从原根条目更换位置。',
  unsafe_root: '所选目录与应用数据/临时目录冲突，或被现有扫描规则排除。',
  selected_directory_changed: '所选目录已变化，请重新选择。', root_binding_changed: '旧根授权版本已变化，请重新选择并确认。',
  selection_expired: '选择已过期，请重新选择。', invalid_or_unavailable_root: '目录不可访问或不符合安全规则，请检查权限和位置。',
  native_picker_timeout: '本机目录窗口已超时，请重试。', native_picker_unavailable_use_cli: '当前平台不能打开系统窗口，请使用本机 roots CLI。',
  native_picker_failed_use_cli: '本机目录窗口失败或权限被拒绝，请重试或使用本机 roots CLI。' }

// 历史扫描报告只含计数/诊断，异常根也可查看；不借此访问旧正文。
async function showRootReport(root) {
  const epoch = sessionEpoch
  rootController ||= new AbortController()
  try {
    const data = await fileFetch(`/api/roots/${encodeURIComponent(root.id)}/report`, rootController)
    if (epoch === sessionEpoch) rootReport.value = { alias: root.alias, job: data.job }
  } catch {
    if (epoch === sessionEpoch) rootMessage.value = '无法读取目录报告。'
  }
}

// 根管理独立轮询：异常根仍可恢复；绑定变更/停用清除旧授权内容，普通文件变化保留阅读副本。
async function pollRoots() {
  clearTimeout(rootTimer)
  if (!connected.value) return
  const epoch = sessionEpoch
  const sequence = ++rootPollSequence
  const controller = rootController || new AbortController()
  rootController = controller
  try {
    const data = await fileFetch('/api/roots', controller)
    if (epoch !== sessionEpoch || rootController !== controller || sequence !== rootPollSequence) return
    const old = managedRoots.value.find(root => root.id === selectedRoot.value)
    const current = data.roots.find(root => root.id === selectedRoot.value)
    if (old && (!current || current.availability !== 'healthy' || old.binding_rev !== current.binding_rev)) clearSearch()
    managedRoots.value = data.roots
    roots.value = data.roots.filter(root => root.availability === 'healthy').map(root => ({ id: root.id, alias: root.alias }))
    if (!roots.value.some(root => root.id === selectedRoot.value)) selectedRoot.value = roots.value[0]?.id || ''
    if (rootSelection.value?.state === 'choosing') {
      const selection = await fileFetch(`/api/root-selections/${encodeURIComponent(rootSelection.value.selection_id)}`, controller)
      if (epoch !== sessionEpoch || sequence !== rootPollSequence) return
      rootSelection.value = selection
      if (selection.state === 'ready') rootAlias.value = selection.old?.alias || selection.candidate.path.split('/').filter(Boolean).at(-1)
      if (selection.state === 'failed') rootMessage.value = rootErrorLabels[selection.error_code] || '无法选择目录，请重试；无桌面环境请使用本机 roots CLI。'
      if (selection.state === 'cancelled') rootMessage.value = '已取消，没有更改授权。'
    }
    if (rootOperation) {
      const operation = await fileFetch(`/api/root-operations/${encodeURIComponent(rootOperation)}`, controller)
      if (epoch !== sessionEpoch || sequence !== rootPollSequence) return
      if (!['queued', 'running'].includes(operation.state)) {
        rootOperation = null
        rootBusy.value = false
        rootMessage.value = operation.state === 'succeeded'
          ? '管理操作已完成；新增或恢复的目录将完整核验，结果请查看扫描报告。'
          : rootErrorLabels[operation.error_code] || '管理操作未完成，请重新选择并确认。'
        if (operation.state === 'succeeded') {
          rootSelection.value = null
          rootRequestKey = null
          rootRequestBody = null
        }
      }
    }
  } catch {
    if (epoch === sessionEpoch) rootMessage.value = '无法取得目录状态，请检查连接；没有自动扩大授权。'
  } finally {
    if (connected.value && epoch === sessionEpoch && sequence === rootPollSequence) rootTimer = setTimeout(pollRoots, 1500)
  }
}

// 浏览器只提交旧根 ID/版本；具体位置来自系统窗口，不提供任意路径文本框。
async function chooseRoot(root = null) {
  if (rootBusy.value || rootSelection.value?.state === 'choosing') return
  const epoch = sessionEpoch
  const controller = rootController || new AbortController()
  rootController = controller
  try {
    const value = await fileFetch('/api/root-selections', controller, { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() },
      body: JSON.stringify(root ? { root_id: root.id, expected_rev: root.binding_rev } : {}) })
    if (epoch !== sessionEpoch) return
    rootSelection.value = { ...value, state: 'choosing' }
    rootRequestKey = null
    rootRequestBody = null
    rootMessage.value = '请在本机系统窗口选择资料目录；此时尚未授权或扫描。'
    await pollRoots()
  } catch {
    if (epoch === sessionEpoch) rootMessage.value = '目录窗口无法打开或已有窗口，请稍后重试；也可使用本机 roots CLI。'
  }
}

// 确认回执丢失时保留同一请求/幂等键供重试，不重复新增根或递增授权版本。
async function confirmRoot() {
  if (rootBusy.value || rootSelection.value?.state !== 'ready') return
  rootRequestKey ||= crypto.randomUUID()
  rootRequestBody ||= { selection_id: rootSelection.value.selection_id, alias: rootAlias.value }
  rootBusy.value = true
  const epoch = sessionEpoch
  try {
    const value = await fileFetch('/api/root-confirmations', rootController, { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': rootRequestKey }, body: JSON.stringify(rootRequestBody) })
    if (epoch !== sessionEpoch) return
    rootOperation = value.operation_id
    rootMessage.value = '已受理确认，等待后台安全执行。'
    await pollRoots()
  } catch (error) {
    if (epoch === sessionEpoch) {
      rootBusy.value = false
      rootMessage.value = ['HTTP 409', 'HTTP 422'].includes(error.message)
        ? '确认被拒绝：请检查别名并重新选择目录；选择可能过期或版本不符，显式 --root-path 服务只允许该范围。'
        : '确认未收到成功回执，可原样重试。'
    }
  }
}

// 取消选择同时使后端短期选择失效，不只隐藏确认表单。
async function cancelRootSelection() {
  if (rootBusy.value || !rootSelection.value) return
  const epoch = sessionEpoch
  rootBusy.value = true
  try {
    await fileFetch(`/api/root-selections/${encodeURIComponent(rootSelection.value.selection_id)}/cancel`, rootController,
      { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() } })
    if (epoch !== sessionEpoch) return
    rootSelection.value = null
    rootRequestKey = null
    rootRequestBody = null
    rootMessage.value = '已取消，没有更改授权。'
  } catch {
    if (epoch === sessionEpoch) rootMessage.value = '取消回执未收到，请重试；尚未确认授权。'
  } finally {
    if (epoch === sessionEpoch) rootBusy.value = false
  }
}

// 暂停、清除与停用含义不同；清除/停用由用户再次确认，源文件始终不删除。
async function rootAction(root, action) {
  if (rootBusy.value) return
  if (['clear', 'disable'].includes(action) && !window.confirm(action === 'clear'
    ? '清除数据库派生索引并暂停自动更新？原文件不删除。' : '停用此目录授权？停止扫描和正文访问，恢复须重新选择确认。')) return
  const epoch = sessionEpoch
  rootBusy.value = true
  rootController ||= new AbortController()
  try {
    const value = await fileFetch(`/api/roots/${encodeURIComponent(root.id)}/actions`, rootController,
      { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() },
        body: JSON.stringify({ action, expected_rev: root.binding_rev }) })
    if (epoch !== sessionEpoch) return
    rootOperation = value.operation_id
    await pollRoots()
  } catch {
    if (epoch === sessionEpoch) { rootBusy.value = false; rootMessage.value = '管理操作未受理，请刷新目录状态后重试。' }
  }
}
const fileTaskLabels = { queued: '等待采样或重试', running: '正在更新', failed: '更新失败', interrupted: '已中断' }

// 保留已展示的阅读副本；只标记受影响卡片，目录与已发布索引都稳定后再提示可刷新。
function applyFreshness(value) {
  if (freshness.value?.binding_rev !== undefined && freshness.value.binding_rev !== value.binding_rev) clearSearch()
  const changed = (freshness.value && freshness.value.revision !== value.revision) ||
    (evidenceRevision !== null && evidenceRevision !== value.revision)
  if (changed || !value.settled) observedUpdate = true
  const records = new Map((value.files || []).map(file => [file.file_id, file]))
  for (const hit of hits.value) {
    const current = records.get(hit.file_id)
    if (current && (current.content_rev !== hit.content_rev || current.path_rev !== hit.path_rev ||
        !['ready', 'unsupported'].includes(current.status) ||
        (hit.chunks?.length && current.indexed_at !== hit.indexed_at))) hit.outdated = true
    if (!current && value.files) hit.outdated = true
  }
  if (value.updating ?? !value.settled) {
    freshnessNotice.value = '文件夹正在变化，搜索内容可能有误'
  } else if (value.has_issues) {
    freshnessNotice.value = value.index_ready
      ? '部分文件未能完成索引，其他可用内容已可搜索，请查看报告。'
      : '部分文件未能完成索引，搜索索引尚未就绪，请查看报告。'
  } else if (value.index_ready === false) {
    freshnessNotice.value = '搜索索引尚未就绪，请稍后重试。'
  } else {
    freshnessNotice.value = observedUpdate ? '新内容已可搜索' : ''
  }
  freshness.value = value
}

// 轮询仅取状态，不重新搜索、不替换正在阅读的内容；网络故障保留内容并明确提示。
async function pollFreshness() {
  clearTimeout(freshnessTimer)
  freshnessController?.abort()
  if (!connected.value || !selectedRoot.value) return
  const root = selectedRoot.value
  const epoch = sessionEpoch
  const controller = new AbortController()
  freshnessController = controller
  try {
    const value = await fileFetch(`/api/freshness/${encodeURIComponent(root)}`, controller)
    if (epoch !== sessionEpoch || root !== selectedRoot.value || freshnessController !== controller) return
    applyFreshness(value)
  } catch (error) {
    if (epoch === sessionEpoch && freshnessController === controller) {
      if (['HTTP 401', 'HTTP 403', 'HTTP 404'].includes(error.message)) clearSearch()
      freshnessNotice.value = '无法确认资料新鲜度，当前内容可能已过时，请检查连接或授权。'
    }
  } finally {
    if (connected.value && epoch === sessionEpoch && freshnessController === controller) {
      freshnessTimer = setTimeout(pollFreshness, 1000)
    }
  }
}

const query = ref('')
const resultLimit = ref('10')
const allResults = ref(false)
const extension = ref('')
const modifiedAfter = ref('')
const searching = ref(false)
const searchMessage = ref('输入文件名或正文关键词进行搜索。')
const hits = ref([])
const selectedHit = ref(null)
const preview = ref(null)
const previewMessage = ref('选择文件查看原文。')
const opening = ref(false)
let querySequence = 0
let searchController = null
let detailController = null
const matchLabels = { filename_exact: '文件名精确匹配', content: '正文内容匹配', filename_contains: '文件名包含匹配' }
const searchReasons = { empty_library: '尚无已登记文件，请先扫描目录。', no_matches: '没有找到相关文件。',
  stale_results: '相关结果已失效，请扫描目录更新正文后重新搜索。',
  query_too_short_for_content: '单个字符只能匹配文件名；正文搜索请至少输入两个字符。' }

// 更换条件、根或会话时取消旧页面请求，旧响应不能覆盖新查询或展示其他根的片段。
function clearSearch() {
  evidenceRevision = null
  querySequence += 1
  searchController?.abort()
  detailController?.abort()
  searchController = null
  detailController = null
  searching.value = false
  opening.value = false
  hits.value = []
  selectedHit.value = null
  preview.value = null
  searchMessage.value = '输入文件名或正文关键词进行搜索。'
  previewMessage.value = '选择文件查看原文。'
}

watch([selectedRoot, query, extension, modifiedAfter, resultLimit, allResults], clearSearch, { flush: 'sync' })
// 切根后丢弃上一根的新鲜度基线，取消其轮询，防止混用两个根的修订号。
watch(selectedRoot, () => {
  freshness.value = null
  freshnessNotice.value = ''
  observedUpdate = false
  if (freshnessTimer !== null || managedRoots.value.length) pollFreshness()
}, { flush: 'sync' })

// 搜索/预览/打开统一使用同源凭证头；错误只显示固定提示，不输出原文或 token 日志。
async function fileFetch(path, controller, options = {}) {
  const response = await fetch(path, { ...options,
    headers: { ...options.headers, Authorization: `Bearer ${sessionToken}` },
    credentials: 'omit', cache: 'no-store', redirect: 'error', signal: controller.signal })
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  return response.json()
}

// 验证用户数量输入后提交搜索；用十进制整数字面量保留大整数，不把它转换为浮点数。
async function runSearch() {
  if (!connected.value || !selectedRoot.value) return
  clearSearch()
  if (!query.value.trim()) { searchMessage.value = '请输入搜索内容。'; return }
  if (!allResults.value && (!/^\d+$/.test(resultLimit.value) || !/[1-9]/.test(resultLimit.value))) {
    searchMessage.value = '结果数量请输入正整数，或选择返回全部相关文件。'
    return
  }
  const sequence = querySequence
  const epoch = sessionEpoch
  const controller = new AbortController()
  searchController = controller
  searching.value = true
  searchMessage.value = '正在搜索当前有效文件…'
  try {
    // 数量不设固定上限；null 表示全部。只有经过数字校验的内容才作为 JSON 数字拼入。
    const payload = JSON.stringify({ root_id: selectedRoot.value, query: query.value, mode: 'sparse',
      filters: { extensions: extension.value ? [extension.value] : [],
        modified_after: modifiedAfter.value ? new Date(modifiedAfter.value).toISOString() : null } })
    const count = allResults.value ? 'null' : resultLimit.value.replace(/^0+(?=\d)/, '')
    const body = payload.slice(0, -1) + ',"top_k":' + count + '}'
    const data = await fileFetch('/api/search', controller, { method: 'POST',
      headers: { 'Content-Type': 'application/json' }, body })
    if (!connected.value || epoch !== sessionEpoch || sequence !== querySequence) return
    if (data.freshness_revision !== undefined && freshness.value && data.freshness_revision !== freshness.value.revision) {
      clearSearch()
      searchMessage.value = '搜索期间资料已更新，请重新搜索。'
      return
    }
    evidenceRevision = data.freshness_revision ?? null
    hits.value = data.hits
    observedUpdate = false
    if (freshness.value) applyFreshness(freshness.value)
    searchMessage.value = data.total ? `找到 ${data.total} 份相关文件，显示 ${data.hits.length} 份。` : searchReasons[data.reason] || '没有找到相关文件。'
    if (data.skipped_stale) searchMessage.value += ' 已剔除失效结果，可扫描目录后重新搜索。'
    if (data.index_state !== 'ready') searchMessage.value += ' 索引正在更新或更新失败，当前使用上一次完整索引。'
  } catch (error) {
    if (epoch !== sessionEpoch || sequence !== querySequence) return
    searchMessage.value = error.message === 'HTTP 409' ? '索引尚未准备好，请稍后重新搜索；若持续失败请重新扫描。'
      : '搜索失败，请检查会话、输入格式和授权目录后重试。'
  } finally {
    if (epoch === sessionEpoch && sequence === querySequence) searching.value = false
  }
}

// 已知旧卡片不再请求其过时版本；已有预览仅作为标明过时的页面阅读副本保留。
async function showPreview(hit) {
  if (hit.outdated) return
  detailController?.abort()
  const controller = new AbortController()
  detailController = controller
  selectedHit.value = hit
  preview.value = null
  previewMessage.value = '正在复核当前版本并读取原文…'
  try {
    const data = await fileFetch(`/api/files/${encodeURIComponent(hit.file_id)}/preview?content_rev=${hit.content_rev}&path_rev=${hit.path_rev}${hit.binding_rev ? `&binding_rev=${hit.binding_rev}` : ''}`, controller)
    if (detailController !== controller || !connected.value || hit.outdated) return
    preview.value = data
    previewMessage.value = data.chunks.length ? '以下为提取原文。' : '该文件尚无可用正文，仅支持文件名查找。'
  } catch {
    if (detailController === controller && connected.value) {
      hit.outdated = true
      previewMessage.value = '无法读取当前正文，文件可能已变化或不可用，请扫描后重新搜索。'
    }
  }
}

// 用户主动点击才发送打开请求，不自动重试；成功表示系统打开命令执行成功。
async function openHit(hit, action) {
  if (opening.value) return
  detailController?.abort()
  const controller = new AbortController()
  detailController = controller
  opening.value = true
  try {
    await fileFetch(`/api/files/${encodeURIComponent(hit.file_id)}/open`, controller,
      { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, content_rev: hit.content_rev, path_rev: hit.path_rev, ...(hit.binding_rev ? { binding_rev: hit.binding_rev } : {}) }) })
    if (detailController === controller && connected.value) previewMessage.value = action === 'reveal' ? '已请求在 Finder 中显示文件。' : '已请求系统打开文件。'
  } catch {
    if (detailController === controller && connected.value) {
      hit.outdated = true
      previewMessage.value = '打开失败，文件可能已变化、不可用或系统打开命令失败，请重新搜索或扫描。'
    }
  } finally {
    if (detailController === controller) opening.value = false
  }
}

// 把已提取的位置转成可阅读说明，PDF 使用实际页序，DOCX 不编造页码。
function locatorLabel(locator) {
  if (locator.kind === 'pdf_page') return `PDF 第 ${locator.page} 页`
  if (locator.kind === 'text') return `第 ${locator.start_line}—${locator.end_line} 行`
  if (locator.kind === 'docx_paragraph') return `DOCX 第 ${locator.paragraph} 段`
  if (locator.kind === 'docx_table_cell') {
    const parents = (locator.parents || []).map(item => `表 ${item.table} 第 ${item.row} 行第 ${item.column} 列内`).join(' / ')
    return `DOCX ${parents}表 ${locator.table} 第 ${locator.row} 行第 ${locator.column} 列`
  }
  return `原文位置：${JSON.stringify(locator)}`
}

const reasonLabels = {
  partial_verification: '部分文件未通过完整校验', partial_coordination: '部分目录无法协调',
  coordination_failed: '协调未成功，请检查目录是否可用', unstable: '文件持续变化，请停止编辑后刷新重试',
  changed_during_sampling: '两次采样不一致，暂不使用正文', root_not_authorized: '目录当前未获授权',
  excluded_name: '隐藏项或排除目录', symbolic_link: '符号链接',
  different_device: '其他设备', not_regular_file: '非普通文件',
  extension_not_allowed: '扩展名不支持', unavailable_directory: '无法遍历的目录',
  directory_unavailable: '目录无法访问，未将其中旧文件标为缺失',
  stat_failed: '无法获取文件信息', changed_during_read: '读取期间持续变化',
  file_too_large: '超过单文件大小上限', unsafe_or_unreadable_source: '文件不可读或路径不安全',
  source_not_found: '读取前文件已消失', read_failed: '读取失败',
  unsafe_source_path: '路径校验失败', previous_paths_not_observable: '旧路径当前不可扫描',
  max_files_exceeded: '候选文件超过本机配置上限，本批未应用',
  invalid_scan_configuration: '扫描配置无效', database_error: '数据库操作失败，本批已回滚',
  source_unavailable: '来源无法访问，本批未应用', scan_state_changed: '扫描期间来源或登记状态变化，请重试',
  scan_aborted: '扫描中止，本批未应用', partial_scan: '部分扫描未成功', service_restarted: '服务重启，任务已中断',
  unsupported_encoding: '编码不支持，仅接受 UTF-8 或 UTF-8 BOM', empty_text: '没有可提取的正文',
  pdf_no_text: 'PDF 没有可提取文字，尚未支持正文检索（可能是扫描件）',
  encrypted_pdf: 'PDF 已加密，尚不支持正文解析', encrypted_docx: 'DOCX 已加密，尚不支持正文解析',
  corrupt_pdf: 'PDF 损坏或格式无效', corrupt_docx: 'DOCX 损坏或格式无效',
  pdf_too_many_pages: 'PDF 超过本机页数上限', text_too_large: '提取文字超过本机字符上限',
  docx_expanded_too_large: 'DOCX 解压规模超过本机上限',
  parse_timeout: '正文解析超时，已终止解析进程，可重新扫描重试',
  parse_worker_crashed: '解析进程异常退出，可重新扫描重试',
  parse_worker_start_failed: '解析进程无法启动', parse_worker_invalid_result: '解析结果不完整或格式无效',
  parse_failed: '正文解析失败，可重新扫描重试', source_changed: '源文件已变化，本次正文不可用',
  unsupported_extension: '文档类型不支持', max_chunks_exceeded: '文本块总量超过本机上限，本批未应用',
}
const countLabels = {
  scanned: '候选文件', stable: '稳定读取', added: '新增身份', initialized: '首次补哈希',
  modified: '内容更新', renamed: '确认改名', metadata_updated: '元数据更新',
  unchanged: '未变化', missing: '确认缺失', unavailable: '暂不可用', failed: '读取失败', skipped: '跳过项',
  parsed: '正文解析成功', parse_failed: '正文解析失败', unsupported: '正文不支持', chunks: '本次生成文本块',
  reused: '复用正文文件', reused_chunks: '复用文本块',
}
const contentLabels = { ready: '正文可用', failed: '解析失败', unsupported: '正文不支持', unstable: '来源不稳定' }
const phaseLabels = { queued: '等待扫描', hashing: '正在检查目录与稳定哈希',
  parsing: '正在提取正文与记录引用位置', committing: '正在保存正文与扫描结果' }

// 清除页面凭证、报告和待确认申请，取消页面请求与轮询，不取消已受理的后台任务。
function clearSession() {
  sessionEpoch += 1
  clearTimeout(rootTimer)
  rootController?.abort()
  rootController = null
  managedRoots.value = []
  rootSelection.value = null
  rootOperation = null
  rootBusy.value = false
  rootRequestKey = null
  rootRequestBody = null
  rootMessage.value = ''
  rootReport.value = null
  clearTimeout(freshnessTimer)
  freshnessController?.abort()
  freshnessController = null
  freshness.value = null
  freshnessNotice.value = ''
  observedUpdate = false
  clearSearch()
  scanController?.abort()
  clearTimeout(pollTimer)
  scanController = null
  pollTimer = null
  roots.value = []
  selectedRoot.value = ''
  job.value = null
  scanning.value = false
  submitting.value = false
  scanMessage.value = ''
  pendingKey = null
  pendingRoot = null
  activeRequest?.abort()
  activeRequest = null
  sessionToken = null
  tokenInput.value = ''
  connected.value = false
  connecting.value = false
}

// 用输入的 token 验证本机会话，加载授权根并自动查询最近扫描报告。
async function connect() {
  if (connecting.value) return
  const candidate = tokenInput.value.trim()
  tokenInput.value = ''
  if (!candidate) {
    error.value = true
    message.value = '请粘贴终端中的会话 token。'
    return
  }
  connecting.value = true
  error.value = false
  message.value = '正在验证会话…'
  const controller = new AbortController()
  activeRequest = controller
  sessionToken = candidate
  try {
    const response = await fetch('/api/status', {
      headers: { Authorization: `Bearer ${sessionToken}` },
      credentials: 'omit', cache: 'no-store', redirect: 'error',
      signal: controller.signal,
    })
    if (!response.ok) throw new Error('authentication failed')
    const status = await response.json()
    if (status.authenticated !== true) throw new Error('authentication failed')
    if (activeRequest !== controller) return
    connected.value = true
    roots.value = status.roots || []
    selectedRoot.value = roots.value[0]?.id || ''
    message.value = '已连接，可以使用本机会话。'
    await pollRoots()
    if (selectedRoot.value) await loadLatest()
    if (selectedRoot.value) await pollFreshness()
  } catch {
    if (activeRequest !== controller) return
    sessionToken = null
    error.value = true
    message.value = '连接失败，请确认服务已启动并重新输入终端中的 token。'
  } finally {
    if (activeRequest === controller) {
      activeRequest = null
      connecting.value = false
    }
  }
}

// 统一携带会话凭证发送扫描相关请求，校验响应并解析 JSON。
async function scanFetch(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { ...options.headers, Authorization: `Bearer ${sessionToken}` },
    credentials: 'omit', cache: 'no-store', redirect: 'error',
    signal: scanController.signal,
  })
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  return response.json()
}

// 更新页面任务和提示，仅在任务等待或运行时安排下一次状态查询。
function showJob(value) {
  job.value = value
  scanning.value = value && ['queued', 'running'].includes(value.state)
  const labels = { queued: '等待扫描', running: phaseLabels[value?.progress] || '正在扫描，完成后显示实际计数',
    succeeded: value?.result?.complete ? '扫描完成' : '扫描结束，部分范围或文件未成功',
    failed: '扫描中止，未应用本批文件更新', interrupted: '上次扫描被中断，请重新扫描' }
  scanMessage.value = value ? labels[value.state] : '尚无扫描记录'
  if (scanning.value) pollTimer = setTimeout(pollJob, 500)
}

// 查询所选根最近一次任务，供重新连接、切换根或手动刷新报告使用。
async function loadLatest() {
  const epoch = sessionEpoch
  clearTimeout(pollTimer)
  scanController?.abort()
  scanController = new AbortController()
  try {
    const data = await scanFetch(`/api/scans/latest/${encodeURIComponent(selectedRoot.value)}`)
    if (connected.value && epoch === sessionEpoch) showJob(data.job)
  } catch {
    if (connected.value && epoch === sessionEpoch) scanMessage.value = '无法读取历史扫描报告。'
  }
}

// 按当前任务编号查询状态和报告，查询失败时停止自动轮询并提示用户。
async function pollJob() {
  const epoch = sessionEpoch
  if (!connected.value || !job.value) return
  try {
    const value = await scanFetch(`/api/jobs/${encodeURIComponent(job.value.id)}`)
    if (connected.value && epoch === sessionEpoch) showJob(value)
  } catch {
    if (connected.value && epoch === sessionEpoch) {
      scanning.value = false
      scanMessage.value = '查询中断；后台任务可能仍在执行，请刷新扫描报告。'
    }
  }
}

// 准备或复用申请编号提交扫描，收到任务编号后启动状态查询。
async function startScan() {
  // 1. 页面必须已连接并选定根，且没有正在提交或执行的任务，才允许继续。
  if (!connected.value || scanning.value || submitting.value || !selectedRoot.value) return
  clearSearch()
  const epoch = sessionEpoch
  submitting.value = true
  scanController?.abort()
  scanController = new AbortController()
  // 2. 新申请生成编号；结果不确定的同一根申请保留旧编号供安全重试。
  if (!pendingKey || pendingRoot !== selectedRoot.value) {
    pendingKey = crypto.randomUUID()
    pendingRoot = selectedRoot.value
  }
  try {
    // 3. POST 只申请后台任务，提交根编号、校验开关与幂等编号，不等待全部扫描完成。
    const result = await scanFetch('/api/scans', { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': pendingKey },
      body: JSON.stringify({ root_id: selectedRoot.value, verify_content: true }) })
    if (!connected.value || epoch !== sessionEpoch) return
    // 4. 收到任务编号后清除待确认申请，先显示等待状态，再由 showJob 安排真实状态查询。
    pendingKey = null
    pendingRoot = null
    showJob({ id: result.job_id, state: 'queued' })
  } catch {
    // 5. 未收到明确受理结果时不丢弃申请编号；页面提示刷新报告或用原编号重试。
    if (connected.value && epoch === sessionEpoch) scanMessage.value = '提交失败或状态未知，请刷新报告；重试会复用本次请求编号。'
  } finally {
    if (epoch === sessionEpoch) submitting.value = false
  }
}

// 清空本页面会话及查询状态，并显示已断开连接提示。
function disconnect() {
  clearSession()
  error.value = false
  message.value = '已断开连接'
}

window.addEventListener('pagehide', disconnect)
onBeforeUnmount(() => {
  clearSession()
  window.removeEventListener('pagehide', disconnect)
})
</script>

<template>
  <main class="workspace">
    <header class="heading">
      <p class="eyebrow">本地文件助手</p>
      <h1>FileMind</h1>
      <p class="subtitle">在你的电脑上，安全地开始。</p>
    </header>

    <ElCard class="session-card" shadow="never">
      <div class="card-heading">
        <h2>本机会话</h2>
        <ElTag :type="connected ? 'success' : 'info'" effect="light">
          {{ connected ? '已连接' : '未连接' }}
        </ElTag>
      </div>
      <div class="modes">
        <span>文件操作模式：<ElTag>{{ writeMode }}</ElTag></span>
        <span>模型模式：<ElTag type="warning">{{ modelMode }}</ElTag></span>
      </div>
      <p class="hint">Mock 使用模拟结果，不调用真实 AI。真实模型功能接入后由后端调用。</p>

      <form v-if="!connected" class="session-form" autocomplete="off" @submit.prevent="connect">
        <label for="session-token">会话 token</label>
        <p id="token-help" class="hint">从启动程序的本机终端复制 token。刷新页面或重启服务后，请重新输入。</p>
        <ElInput
          id="session-token"
          v-model="tokenInput"
          type="password"
          autocomplete="off"
          :spellcheck="false"
          aria-describedby="token-help"
          placeholder="粘贴终端中的会话 token"
          :disabled="connecting"
        />
        <ElButton type="primary" native-type="submit" :loading="connecting">连接本地服务</ElButton>
      </form>
      <ElButton v-else @click="disconnect">断开连接</ElButton>
      <div class="feedback" role="status" aria-live="polite">
        <ElAlert :title="message" :type="error ? 'error' : connected ? 'success' : 'info'" :closable="false" />
      </div>
    </ElCard>
    <ElCard v-if="connected" class="scan-card" shadow="never">
      <h2>资料目录授权</h2>
      <p class="hint">停止自动更新保留授权；清除索引仅清理数据库派生数据并暂停更新；停用授权会停止正文访问，恢复须重新选择确认。所有操作都不删除或移动原文件。</p>
      <ElButton :disabled="rootBusy || rootSelection?.state === 'choosing'" @click="chooseRoot()">添加资料目录</ElButton>
      <p role="status" aria-live="polite">{{ rootMessage }}</p>
      <article v-for="root in managedRoots" :key="root.id" class="search-hit">
        <h3>{{ root.alias }}</h3>
        <p>{{ root.path }}</p>
        <p>{{ rootLabels[root.availability] }} · 授权版本 {{ root.binding_rev }} · {{ root.paused ? '自动更新已暂停' : '自动更新未暂停' }}</p>
        <p>{{ root.verification_pending ? '已受理任务，等待核验或更新中' : root.last_full ? `最近整根完整校验成功：${new Date(root.last_full).toLocaleString()}` : '尚无整根完整成功记录' }}</p>
        <p v-if="root.error_code">最近协调或核验未完整成功，可查看报告并主动刷新索引。</p>
        <div class="file-actions">
          <ElButton :disabled="rootBusy || rootSelection?.state === 'choosing'" @click="chooseRoot(root)">{{ root.availability === 'healthy' ? '重新确认 / 更换位置' : '找到新位置 / 重新确认' }}</ElButton>
          <ElButton v-if="root.availability === 'healthy'" :disabled="rootBusy" @click="rootAction(root, root.paused ? 'resume' : 'pause')">{{ root.paused ? '恢复自动更新' : '停止自动更新' }}</ElButton>
          <ElButton v-if="root.availability === 'healthy'" :disabled="rootBusy" @click="rootAction(root, 'clear')">清除派生索引</ElButton>
          <ElButton v-if="root.enabled" :disabled="rootBusy" @click="rootAction(root, 'disable')">停用此根授权</ElButton>
          <ElButton @click="showRootReport(root)">查看目录报告</ElButton>
        </div>
      </article>
      <section v-if="rootSelection?.state === 'ready'" aria-label="确认资料目录授权">
        <h3>{{ rootSelection.root_id ? '确认这是已登记资料目录的新位置或当前设备' : '新增独立资料目录' }}</h3>
        <p v-if="rootSelection.old">原位置：{{ rootSelection.old.path }} · 设备 {{ rootSelection.old.dev }} · 目录编号 {{ rootSelection.old.ino }}</p>
        <p>所选位置：{{ rootSelection.candidate.path }} · 设备 {{ rootSelection.candidate.dev }} · 目录编号 {{ rootSelection.candidate.ino }}</p>
        <p v-if="rootSelection.old_location_exists">原位置仍存在。确认后将停止使用旧绑定，改用所选目录。</p>
        <p>请确认只读索引范围。选择本身尚未授权或读取正文；确认代表你认可该资料集合，不代表程序已证明它与原目录完全相同。之后会重新核验文件。</p>
        <label>目录别名<ElInput v-model="rootAlias" maxlength="80" :disabled="rootBusy || !!rootRequestKey" /></label>
        <ElButton :loading="rootBusy" :disabled="!rootAlias.trim()" @click="confirmRoot">确认授权并核验</ElButton>
        <ElButton :disabled="rootBusy" @click="cancelRootSelection">取消</ElButton>
      </section>
      <section v-if="rootReport" aria-label="目录历史报告">
        <h3>{{ rootReport.alias }}：历史扫描报告</h3>
        <p v-if="!rootReport.job">尚无扫描报告。</p>
        <template v-else>
          <p>状态：{{ rootReport.job.state }}；{{ rootReport.job.result?.complete ? '整批成功' : '未完整成功或尚未完成' }}</p>
          <p v-for="(count, name) in rootReport.job.result?.counts" :key="name">{{ countLabels[name] || name }}：{{ count }}</p>
          <p v-for="(issue, i) in rootReport.job.result?.errors" :key="i">{{ issue.relpath }}：{{ reasonLabels[issue.error_code] || issue.error_code }}</p>
        </template>
      </section>
    </ElCard>
    <ElCard v-if="connected" class="scan-card" shadow="never">
      <div class="card-heading"><h2>扫描授权资料</h2></div>
      <p class="hint">读取本机已授权目录中的文档正文，保存可追溯的本机文本片段；不会修改资料，也不会调用模型。</p>
      <p v-if="!roots.length">没有可用的授权根。请在上方添加资料目录，或重新确认异常目录的位置。</p>
      <template v-else>
        <div class="scan-actions">
          <ElSelect v-model="selectedRoot" aria-label="授权根别名" :disabled="scanning || submitting" @change="loadLatest">
            <ElOption v-for="root in roots" :key="root.id" :label="root.alias" :value="root.id" />
          </ElSelect>
          <ElButton type="primary" :loading="scanning || submitting" @click="startScan">刷新索引</ElButton>
          <ElButton :disabled="submitting" @click="loadLatest">刷新扫描报告</ElButton>
        </div>
        <p role="status" aria-live="polite">{{ scanMessage }}</p>
        <template v-if="freshness">
          <p class="hint">{{ freshness.paused ? '自动更新已暂停；刷新索引可恢复。' : freshness.automatic ? `运行期间每 ${freshness.light_seconds} 秒轻扫；完整校验间隔 ${freshness.full_seconds / 3600} 小时。` : '自动更新已关闭。' }}</p>
          <p class="hint">最近协调：{{ freshness.last_light ? new Date(freshness.last_light).toLocaleString() : '尚未完成' }}；最近完整校验成功：{{ freshness.last_full ? new Date(freshness.last_full).toLocaleString() : '尚无整根成功记录' }}</p>
          <p v-if="freshness.error_code" class="hint">协调提示：{{ reasonLabels[freshness.error_code] || '更新未完成' }}，可刷新索引重试。</p>
          <p v-for="task in freshness.tasks" :key="task.id" class="hint">{{ task.relpath }}：{{ fileTaskLabels[task.state] || '等待更新' }}，尝试 {{ task.attempts }} 次。{{ reasonLabels[task.error_code] || '' }}；失败或中断后可刷新索引重试。</p>
        </template>
        <template v-if="job">
          <p class="hint">扫描编号：{{ job.id }}</p>
          <p v-if="job.started_at" class="hint">开始：{{ new Date(job.started_at).toLocaleString() }}</p>
          <p v-if="job.finished_at" class="hint">结束：{{ new Date(job.finished_at).toLocaleString() }}</p>
          <p v-if="job.error_code" class="hint">任务说明：{{ reasonLabels[job.error_code] || job.error_code }}</p>
          <template v-if="job.result">
            <dl class="scan-counts">
              <div v-for="(value, key) in job.result.counts" :key="key"><dt>{{ countLabels[key] || key }}</dt><dd>{{ value }}</dd></div>
            </dl>
            <h3>跳过原因</h3>
            <p v-if="!Object.keys(job.result.skipped).length">没有跳过项。</p>
            <ul v-else><li v-for="(value, key) in job.result.skipped" :key="key">{{ reasonLabels[key] || key }}：{{ value }}</li></ul>
            <h3>未成功项</h3>
            <p v-if="!job.result.errors.length">没有错误。</p>
            <ul v-else><li v-for="(item, index) in job.result.errors" :key="index">{{ item.relpath || '授权根' }}：{{ reasonLabels[item.error_code] || item.error_code }}</li></ul>
            <template v-if="job.result.content">
              <h3>正文处理结果</h3>
              <ul><li v-for="item in job.result.content.results" :key="item.file_id">{{ item.relpath }}：{{ contentLabels[item.status] || item.status }}，{{ item.chunk_count }} 个文本块</li></ul>
              <p class="hint">超出解析限制时可在本机配置中调整上限，重启服务后重新扫描。扫描件暂不做文字识别。</p>
            </template>
            <p class="hint">暂不可用和读取失败的文件不会作为可用内容；确认缺失只改变登记状态，不删除原文件。</p>
          </template>
        </template>
      </template>
    </ElCard>
    <ElCard v-if="connected && roots.length" class="search-card" shadow="never">
      <h2>找回文件</h2>
      <div role="status" aria-live="polite" class="hint">
        <p v-if="freshnessNotice">{{ freshnessNotice }}</p>
        <ElButton v-if="freshnessNotice" :disabled="searching || !query.trim()" @click="runSearch">刷新结果</ElButton>
      </div>
      <p class="hint">在当前授权根 {{ selectedRoot }} 中按文件名或正文文字匹配；匹配分数不代表找对文件的概率。中文查中文，英文查英文。</p>
      <form class="search-form" @submit.prevent="runSearch">
        <label for="file-query">搜索内容</label>
        <ElInput id="file-query" v-model="query" maxlength="1000" placeholder="例如：特征值、退货30天、Eigenvalues" />
        <div class="search-filters">
          <label>文件类型<select v-model="extension"><option value="">全部支持类型</option><option v-for="ext in ['.txt', '.md', '.pdf', '.docx']" :key="ext" :value="ext">{{ ext }}</option></select></label>
          <label>修改时间晚于<input v-model="modifiedAfter" type="datetime-local" /></label>
          <label>最多返回文件数<input v-model="resultLimit" inputmode="numeric" :disabled="allResults" aria-label="最多返回文件数" /></label>
          <label class="all-results"><input v-model="allResults" type="checkbox" />返回全部相关文件</label>
        </div>
        <ElButton type="primary" native-type="submit" :loading="searching">搜索</ElButton>
      </form>
      <p role="status" aria-live="polite">{{ searchMessage }}</p>
      <div class="search-layout">
        <section aria-label="候选文件列表">
          <article v-for="hit in hits" :key="hit.file_id" class="search-hit">
            <h3>{{ hit.display_name }}</h3>
            <p v-if="hit.outdated" role="status">文件已修改，以下为修改前的内容</p>
            <p class="hint">相对路径：{{ hit.relpath }}</p>
            <p class="hint">{{ matchLabels[hit.match_kind] }} · 内容版本 {{ hit.content_rev }} · 路径版本 {{ hit.path_rev }}</p>
            <p class="hint">最后正文索引：{{ hit.indexed_at ? new Date(hit.indexed_at).toLocaleString() : '无可用正文索引' }}</p>
            <div v-for="chunk in hit.chunks" :key="chunk.chunk_id">
              <p class="hint">{{ locatorLabel(chunk.locator) }}</p>
              <pre class="original-text">{{ chunk.text }}</pre>
            </div>
            <p v-if="!hit.chunks.length" class="hint">文件名匹配，没有正文匹配片段。</p>
            <div class="file-actions">
              <ElButton :disabled="opening || hit.outdated" @click="showPreview(hit)">查看原文</ElButton>
              <ElButton :disabled="opening || hit.outdated" @click="openHit(hit, 'open')">打开文件</ElButton>
              <ElButton :disabled="opening || hit.outdated" @click="openHit(hit, 'reveal')">在 Finder 中显示</ElButton>
            </div>
          </article>
        </section>
        <section class="preview-panel" aria-label="原文预览">
          <h3>原文预览<span v-if="selectedHit">：{{ selectedHit.display_name }}</span></h3>
          <p v-if="selectedHit?.outdated" role="status">文件已修改，以下为修改前的内容</p>
          <p role="status" aria-live="polite">{{ previewMessage }}</p>
          <template v-if="preview">
            <div v-for="chunk in preview.chunks" :key="chunk.chunk_id">
              <p class="hint">{{ locatorLabel(chunk.locator) }} · 内容版本 {{ chunk.content_rev }}</p>
              <pre class="original-text">{{ chunk.text }}</pre>
            </div>
          </template>
        </section>
      </div>
    </ElCard>
    <footer>会话凭证仅保存在当前页面内存中。</footer>
  </main>
</template>
