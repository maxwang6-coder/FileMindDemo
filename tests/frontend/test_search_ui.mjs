import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import { webcrypto } from 'node:crypto'
import { effectScope, ref, watch } from 'vue'

const source = readFileSync(new URL('../../app/static/src/App.vue', import.meta.url), 'utf8')

// 用真实 Vue ref/watch 执行页面脚本，替换网络和浏览器事件，不启动服务或读取真实资料。
function page(t, fetch) {
  const scope = effectScope()
  const script = source.match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
  const context = { ref, watch, fetch, AbortController, console, setTimeout, clearTimeout, crypto: webcrypto,
    defineProps() {}, onBeforeUnmount() {}, window: { addEventListener() {}, removeEventListener() {} } }
  scope.run(() => vm.runInNewContext(script + `
    globalThis.state = { connected, selectedRoot, query, resultLimit, allResults, hits,
      searching, searchMessage, preview, previewMessage, runSearch, showPreview,
      freshness, freshnessNotice, selectedHit, pollFreshness,
      roots, managedRoots, rootSelection, rootAlias, rootMessage, rootBusy,
      pollRoots, chooseRoot, confirmRoot, cancelRootSelection,
      clearSession, locatorLabel, setToken(value) { sessionToken = value } }
  `, context))
  t.after(() => { context.state.clearSession(); scope.stop() })
  context.state.connected.value = true
  context.state.selectedRoot.value = 'demo'
  context.state.setToken('test-token')
  return context.state
}

// 准备可控制先后顺序的响应，模拟旧请求比新请求更晚返回。
function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

// 构造正常 JSON 响应；响应中的正文仅来自测试自写字符串。
function response(name) {
  return { ok: true, json: async () => ({ hits: [{ file_id: name }], total: 1, index_state: 'ready' }) }
}

// 验证新搜索先返回、旧搜索后返回时，页面保持新结果，取消旧请求信号。
test('slow previous search cannot overwrite current results', async t => {
  const old = deferred()
  const calls = []
  const state = page(t, (path, options) => {
    calls.push(options)
    return calls.length === 1 ? old.promise : Promise.resolve(response('new'))
  })
  state.query.value = '退货'
  const first = state.runSearch()
  state.query.value = '设备'
  await state.runSearch()
  old.resolve(response('old'))
  await first
  assert.equal(state.hits.value[0].file_id, 'new')
  assert.equal(calls[0].signal.aborted, true)
  assert.equal(state.searching.value, false)
})

// 验证默认十份、指定正整数及全部选项实际发送不同参数，大整数不丢精度。
test('default custom unlimited count and all are sent correctly', async t => {
  const bodies = []
  const state = page(t, async (path, options) => { bodies.push(options.body); return response('hit') })
  state.query.value = '特征值'
  await state.runSearch()
  assert.equal(JSON.parse(bodies.at(-1)).top_k, 10)
  state.resultLimit.value = '50'
  await state.runSearch()
  assert.equal(JSON.parse(bodies.at(-1)).top_k, 50)
  state.resultLimit.value = '1000000000000000000000000000000'
  await state.runSearch()
  assert.match(bodies.at(-1), /"top_k":1000000000000000000000000000000}/)
  state.allResults.value = true
  await state.runSearch()
  assert.equal(JSON.parse(bodies.at(-1)).top_k, null)
  assert.equal(bodies.some(body => body.includes('test-token')), false)
})

// 验证数量非正整数时不请求网络，避免错误被无意解释为全部。
test('invalid counts never submit search', async t => {
  let calls = 0
  const state = page(t, async () => { calls++; return response('hit') })
  state.query.value = '退货'
  for (const value of ['0', '-1', '1.5', 'Infinity', '', '1e3']) {
    state.resultLimit.value = value
    await state.runSearch()
  }
  assert.equal(calls, 0)
  assert.match(state.searchMessage.value, /正整数/)
})

// 验证切根和断开会话使旧响应失效、清除原文，凭证不进入 URL 或浏览器持久存储。
test('root changes and disconnect invalidate in flight responses', async t => {
  const pending = []
  const state = page(t, () => { const value = deferred(); pending.push(value); return value.promise })
  state.query.value = '退货'
  const first = state.runSearch()
  state.selectedRoot.value = 'other'
  pending[0].resolve(response('wrong-root'))
  await first
  assert.equal(state.hits.value.length, 0)
  const second = state.runSearch()
  state.clearSession()
  pending[1].resolve(response('disconnected'))
  await second
  assert.equal(state.hits.value.length, 0)
  assert.equal(state.preview.value, null)
  assert.equal(state.connected.value, false)
  assert.doesNotMatch(source, /localStorage|sessionStorage|v-html\s*=/)
})

// 验证预览版本冲突后保留卡片位置，但明确标记它已经过时。
test('stale preview marks the retained old card', async t => {
  const state = page(t, async () => ({ ok: false, status: 409 }))
  const hit = { file_id: 'old', content_rev: 1, path_rev: 1 }
  state.hits.value = [hit]
  await state.showPreview(hit)
  assert.equal(state.hits.value.length, 1)
  assert.equal(state.hits.value[0].outdated, true)
  assert.equal(state.preview.value, null)
})

// 验证位置使用真实解析器的类型名称，PDF 页序与 DOCX 表格坐标不会被混淆。
test('locators display PDF page and DOCX paragraph or table', t => {
  const state = page(t, async () => response('hit'))
  assert.equal(state.locatorLabel({ kind: 'pdf_page', page: 2 }), 'PDF 第 2 页')
  assert.equal(state.locatorLabel({ kind: 'docx_paragraph', paragraph: 3 }), 'DOCX 第 3 段')
  assert.match(state.locatorLabel({ kind: 'docx_table_cell', table: 1, row: 2, column: 3 }), /第 2 行第 3 列/)
})

// receipt 修改时保留卡片顺序和已打开预览，仅标记受影响文件；稳定后也不自动替换。
test('freshness retains reading copies and marks only changed files until explicit refresh', async t => {
  let value = { revision: 2, settled: false, index_ready: false, tasks: [], files: [
    { file_id: 'receipt', status: 'stale', content_rev: 1, path_rev: 1 },
    { file_id: 'healthy', status: 'ready', content_rev: 1, path_rev: 1 },
  ] }
  let searches = 0
  const state = page(t, async path => {
    if (path === '/api/search') { searches++; return { ok: true, json: async () => ({
      freshness_revision: 3, hits: [{ file_id: 'receipt', content_rev: 2, path_rev: 1,
        indexed_at: 'new', chunks: [{ text: '14天' }] }], total: 1, index_state: 'ready' }) } }
    return { ok: true, json: async () => value }
  })
  state.freshness.value = { revision: 1 }
  state.query.value = '退货'
  state.hits.value = [{ file_id: 'receipt', content_rev: 1, path_rev: 1, chunks: [{ text: '30天' }] },
    { file_id: 'healthy', content_rev: 1, path_rev: 1, chunks: [] }]
  state.selectedHit.value = state.hits.value[0]
  state.preview.value = { chunks: [{ text: '30天' }] }
  await state.pollFreshness()
  assert.deepEqual(Array.from(state.hits.value, hit => hit.file_id), ['receipt', 'healthy'])
  assert.equal(state.hits.value[0].outdated, true)
  assert.equal(state.hits.value[1].outdated, undefined)
  assert.equal(state.selectedHit.value.outdated, true)
  assert.equal(state.preview.value.chunks[0].text, '30天')
  assert.equal(state.freshnessNotice.value, '文件夹正在变化，搜索内容可能有误')
  value = { ...value, revision: 3, files: [{ file_id: 'receipt', status: 'ready', content_rev: 2, path_rev: 1, indexed_at: 'new' }, value.files[1]] }
  await state.pollFreshness()
  assert.equal(state.freshnessNotice.value, '文件夹正在变化，搜索内容可能有误')
  value = { ...value, settled: true, index_ready: true }
  await state.pollFreshness()
  assert.equal(state.freshnessNotice.value, '新内容已可搜索')
  assert.equal(state.hits.value[0].chunks[0].text, '30天')
  assert.equal(searches, 0)
  await state.runSearch()
  assert.equal(searches, 1)
  assert.equal(state.hits.value[0].chunks[0].text, '14天')
  assert.equal(state.hits.value[0].outdated, undefined)
  state.clearSession()
})

// 普通网络故障保留正在阅读的内容，并明确提示其新鲜度无法确认。
test('freshness failure retains preview with a warning', async t => {
  const state = page(t, async () => { throw new Error('offline') })
  state.preview.value = { chunks: [{ text: '30天' }] }
  await state.pollFreshness()
  assert.equal(state.preview.value.chunks[0].text, '30天')
  assert.match(state.freshnessNotice.value, /无法确认/)
  state.clearSession()
})

// 其他文件变化不使健康 receipt 或其预览被标记为修改，也不触发搜索。
test('unrelated changes leave current cards and preview untouched', async t => {
  const state = page(t, async () => ({ ok: true, json: async () => ({ revision: 2, settled: false,
    files: [{ file_id: 'receipt', status: 'ready', content_rev: 1, path_rev: 1, indexed_at: 'original' },
      { file_id: 'diary', status: 'stale', content_rev: 1, path_rev: 1 }] }) }))
  state.hits.value = [{ file_id: 'receipt', content_rev: 1, path_rev: 1, indexed_at: 'original', chunks: [{ text: '30天' }] }]
  state.preview.value = { chunks: [{ text: '30天' }] }
  await state.pollFreshness()
  assert.equal(state.hits.value[0].outdated, undefined)
  assert.equal(state.preview.value.chunks[0].text, '30天')
  assert.equal(state.freshnessNotice.value, '文件夹正在变化，搜索内容可能有误')
  state.clearSession()
})

// 授权失效与普通断网不同，不能保留该会话此前显示的正文。
test('freshness authorization failure still clears private reading copies', async t => {
  const state = page(t, async () => ({ ok: false, status: 403 }))
  state.hits.value = [{ file_id: 'receipt', chunks: [{ text: '30天' }] }]
  state.preview.value = { chunks: [{ text: '30天' }] }
  await state.pollFreshness()
  assert.equal(state.hits.value.length, 0)
  assert.equal(state.preview.value, null)
  state.clearSession()
})

// 损坏文件已停止处理时展示部分失败，而不是无限显示文件夹正在变化。
test('terminal file failures show partial completion instead of perpetual updating', async t => {
  const state = page(t, async () => ({ ok: true, json: async () => ({ revision: 2,
    settled: false, updating: false, has_issues: true, index_ready: true,
    files: [{ file_id: 'receipt', status: 'ready', content_rev: 1, path_rev: 1 }] }) }))
  state.hits.value = [{ file_id: 'receipt', content_rev: 1, path_rev: 1, chunks: [] }]
  await state.pollFreshness()
  assert.match(state.freshnessNotice.value, /部分文件未能完成索引，其他可用内容已可搜索/)
  assert.doesNotMatch(state.freshnessNotice.value, /正在变化/)
  assert.equal(state.hits.value.length, 1)
  assert.equal(state.hits.value[0].outdated, undefined)
  state.clearSession()
})

// 初次轮询已取得新修订时，旧搜索响应也不能利用“尚无旧轮询基线”显示旧片段。
test('first freshness baseline rejects a late older search revision', async t => {
  const pending = deferred()
  const state = page(t, path => path === '/api/search' ? pending.promise : Promise.resolve({
    ok: true, json: async () => ({ revision: 2, tasks: [] }) }))
  state.query.value = '退货'
  const request = state.runSearch()
  await state.pollFreshness()
  pending.resolve({ ok: true, json: async () => ({ freshness_revision: 1,
    hits: [{ file_id: 'old', chunks: [{ text: '30天' }] }], total: 1, index_state: 'ready' }) })
  await request
  assert.equal(state.hits.value.length, 0)
  assert.match(state.searchMessage.value, /搜索期间资料已更新/)
  state.clearSession()
})

// 新增目录只发送选择编号/别名；两个根保持可选，异常根仍保留供重新确认。
test('root picker confirmation adds a second usable root without submitting filesystem paths', async t => {
  const calls = []
  let confirmed = false
  const json = data => ({ ok: true, json: async () => data })
  const first = { id: 'demo', alias: '原资料', path: '/private/test/first', availability: 'healthy', binding_rev: 1 }
  const second = { id: 'second', alias: '新资料', path: '/private/test/second', availability: 'healthy', binding_rev: 1 }
  const state = page(t, async (path, options = {}) => {
    calls.push({ path, ...options })
    if (path === '/api/root-selections') return json({ selection_id: 'choice' })
    if (path === '/api/root-selections/choice') return json({ selection_id: 'choice', state: 'ready', candidate: { path: second.path }, root_id: null })
    if (path === '/api/root-confirmations') { confirmed = true; return json({ operation_id: 'op' }) }
    if (path === '/api/root-operations/op') return json({ state: 'succeeded', root_id: 'second' })
    if (path === '/api/roots') return json({ roots: confirmed ? [first, second] : [first] })
    assert.fail('unexpected request ' + path)
  })
  await state.chooseRoot()
  assert.equal(state.rootSelection.value.state, 'ready')
  assert.equal(confirmed, false)
  state.rootAlias.value = '新资料'
  await state.confirmRoot()
  assert.equal(state.roots.value.length, 2)
  const body = JSON.parse(calls.find(call => call.path === '/api/root-confirmations').body)
  assert.deepEqual(body, { selection_id: 'choice', alias: '新资料' })
  assert.equal(calls.filter(call => call.method === 'POST').every(call => !!call.headers['Idempotency-Key']), true)
  assert.equal(calls.some(call => call.body?.includes('/private/test')), false)
})

// 根绑定变化清理原授权内容；同根普通文件变化仍由另一组保留阅读副本的测试验证。
test('root management keeps unavailable entries and clears old binding evidence', async t => {
  const root = { id: 'demo', alias: '资料', binding_rev: 1, availability: 'healthy' }
  let value = [root]
  const state = page(t, async () => ({ ok: true, json: async () => ({ roots: value }) }))
  await state.pollRoots()
  state.hits.value = [{ file_id: 'old', chunks: [{ text: '30天' }] }]
  state.preview.value = { chunks: [{ text: '30天' }] }
  value = [{ ...root, binding_rev: 2 }]
  await state.pollRoots()
  assert.equal(state.hits.value.length, 0)
  assert.equal(state.preview.value, null)
  value = [{ ...root, availability: 'device_changed' }]
  await state.pollRoots()
  assert.equal(state.managedRoots.value.length, 1)
  assert.equal(state.roots.value.length, 0)
})

// 确认回执丢失后原样重试必须沿用幂等键和请求，不因网络故障重复登记。
test('root confirmation retry preserves its original idempotency key', async t => {
  const calls = []
  let attempts = 0
  const state = page(t, async (path, options = {}) => {
    if (path === '/api/root-selections') return { ok: true, json: async () => ({ selection_id: 'choice' }) }
    if (path === '/api/root-selections/choice') return { ok: true, json: async () => ({ selection_id: 'choice', state: 'ready', candidate: { path: '/private/test/new' } }) }
    if (path === '/api/root-confirmations') {
      calls.push(options)
      if (++attempts === 1) throw new Error('lost response')
      return { ok: true, json: async () => ({ operation_id: 'op' }) }
    }
    if (path === '/api/root-operations/op') return { ok: true, json: async () => ({ state: 'succeeded' }) }
    return { ok: true, json: async () => ({ roots: [] }) }
  })
  await state.chooseRoot()
  await state.confirmRoot()
  assert.equal(state.rootBusy.value, false)
  await state.confirmRoot()
  assert.equal(calls[0].headers['Idempotency-Key'], calls[1].headers['Idempotency-Key'])
  assert.equal(calls[0].body, calls[1].body)
})

// 根管理慢旧响应不能覆盖新状态，断开后也不能把私人位置重新填回页面。
test('older root status responses cannot overwrite current root state', async t => {
  const first = deferred()
  let count = 0
  const state = page(t, async () => ++count === 1 ? first.promise : { ok: true, json: async () => ({ roots: [
    { id: 'demo', alias: '当前', availability: 'healthy', binding_rev: 2 }] }) })
  const old = state.pollRoots()
  await state.pollRoots()
  first.resolve({ ok: true, json: async () => ({ roots: [{ id: 'demo', alias: '旧位置', availability: 'healthy', binding_rev: 1 }] }) })
  await old
  assert.equal(state.managedRoots.value[0].alias, '当前')
  state.clearSession()
  assert.equal(state.managedRoots.value.length, 0)
})

// 初始无根时，前端新增第一个根也必须启动新鲜度轮询，不依赖曾经存在的旧计时器。
test('first newly added root starts freshness polling', async t => {
  const calls = []
  const state = page(t, async path => {
    calls.push(path)
    return { ok: true, json: async () => path === '/api/roots' ? { roots: [
      { id: 'new-root', alias: '新目录', availability: 'healthy', binding_rev: 1 }] }
      : { revision: 1, binding_rev: 1, files: [], index_ready: true, settled: true, updating: false } }
  })
  state.selectedRoot.value = ''
  await state.pollRoots()
  assert.equal(state.selectedRoot.value, 'new-root')
  assert.equal(calls.includes('/api/freshness/new-root'), true)
})

// 页面取消必须通知后端使选择失效；不能只是隐藏表单后仍能提交旧选择。
test('cancelled root selection cannot be confirmed by the page', async t => {
  const calls = []
  const state = page(t, async (path, options = {}) => {
    calls.push({ path, ...options })
    const value = path === '/api/root-selections' ? { selection_id: 'choice' }
      : path === '/api/root-selections/choice' ? { selection_id: 'choice', state: 'ready', candidate: { path: '/private/test/chosen' } }
      : path === '/api/root-selections/choice/cancel' ? { state: 'cancelled' } : { roots: [] }
    return { ok: true, json: async () => value }
  })
  await state.chooseRoot()
  await state.cancelRootSelection()
  await state.confirmRoot()
  assert.equal(state.rootSelection.value, null)
  assert.equal(calls.some(call => call.path.endsWith('/cancel') && call.headers['Idempotency-Key']), true)
  assert.equal(calls.some(call => call.path === '/api/root-confirmations'), false)
})
