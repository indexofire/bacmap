import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { registerHooks } from 'node:module'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

// Resolve frontend/src relative to cwd (works from repo root and from frontend/).
const frontendSrcDir = existsSync(resolve(process.cwd(), 'frontend/src'))
  ? resolve(process.cwd(), 'frontend/src')
  : resolve(process.cwd(), 'src')
const srcUrl = (rel: string) => pathToFileURL(resolve(frontendSrcDir, rel)).href

// ---- Deterministic browser & API shims ---------------------------------------

interface MockEs {
  url: string
  readyState: number
  closed: boolean
  onopen: (() => void) | null
  onerror: (() => void) | null
  listeners: Record<string, Array<(ev: { data: string }) => void>>
  addEventListener: (type: string, fn: (ev: { data: string }) => void) => void
  emit: (type: string, payload: unknown) => void
  close: () => void
}

interface ScheduledTimer {
  fn: () => void
  ms: number
}

const esInstances: MockEs[] = []
const scheduledTimers = new Map<number, ScheduledTimer>()
let nextTimerId = 1

class MockEventSource {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSED = 2
  url: string
  readyState = 1
  closed = false
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  listeners: Record<string, Array<(ev: { data: string }) => void>> = {}
  constructor(url: string) {
    this.url = url
    esInstances.push(this)
  }
  addEventListener(type: string, fn: (ev: { data: string }) => void) {
    ;(this.listeners[type] ??= []).push(fn)
  }
  emit(type: string, payload: unknown) {
    const data = JSON.stringify(payload)
    for (const fn of this.listeners[type] ?? []) fn({ data })
  }
  close() {
    this.readyState = MockEventSource.CLOSED
    this.closed = true
  }
}

interface Deferred<T> {
  promise: Promise<T>
  resolve: (v: T) => void
  reject: (e: unknown) => void
}

function deferred<T>(): Deferred<T> {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve()
  }
}

const mockRoute = { path: '/research/sessions/S-1' }

const mockState = {
  authStatusImpl: async () => ({
    enabled: true,
    mode: 'accounts' as const,
    authenticated: true,
    operator: 'alice',
    login_url: '/console/login',
    role: 'analyst' as const,
  }),
  listEventsCalls: [] as Array<Record<string, unknown>>,
  listEventsImpl: async (_params: Record<string, unknown>) => ({
    events: [] as unknown[],
    last_seq: 0,
    max_seq: 100,
  }),
  createChatSessionImpl: async (_payload: Record<string, unknown>) => ({
    session_id: 'sess-default',
    owner_user_id: 'u1',
    title: '',
    backend_id: 'builtin',
    linked_tasks: [] as string[],
    created_at: '2026-12-30T00:00:00Z',
    updated_at: '2026-12-30T00:00:00Z',
  }),
  getChatSessionImpl: async (_id: string) => ({
    session: {
      session_id: _id,
      owner_user_id: 'u1',
      title: 'Test',
      backend_id: 'builtin',
      linked_tasks: [] as string[],
      created_at: '2026-12-30T00:00:00Z',
      updated_at: '2026-12-30T00:00:00Z',
    },
    messages: [] as Array<Record<string, unknown>>,
  }),
  streamChatRunImpl: async (_opts: {
    sessionId: string
    message: string
    signal?: AbortSignal
    onOpen?: () => void
    onEvent: (ev: Record<string, unknown>) => void
  }) => {},
}

const mockWindow = {
  __BACMAP_MOUNT__: '',
  __BACMAP_ROUTER_BASE__: '/console/',
  location: {
    origin: 'http://localhost:8080',
    pathname: '/console/',
    search: '',
    assign: () => {},
  },
  setTimeout: (fn: () => void, ms: number) => {
    const id = nextTimerId++
    scheduledTimers.set(id, { fn, ms })
    return id
  },
  clearTimeout: (id: number) => {
    scheduledTimers.delete(id)
  },
}

const g = globalThis as Record<string, unknown>
g.__W12_S18_MOCK__ = mockState
g.__W12_S18_ROUTE__ = mockRoute
g.EventSource = MockEventSource
g.localStorage = {
  getItem: () => null,
  setItem: () => {},
  removeItem: () => {},
}
g.window = mockWindow

const mockApiJs = `
const s = globalThis.__W12_S18_MOCK__;
export class ApiError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}
export const csrfToken = () => '';
export const handleUnauthorized = () => {};
export const parseApiError = () => new ApiError(500, 'err', 'err');
export const readResponseBody = async () => null;
export const api = {
  authStatus: () => s.authStatusImpl(),
  listEvents: (params) => { s.listEventsCalls.push(params); return s.listEventsImpl(params); },
  chatConfig: async () => ({
    enabled: true,
    mode: 'builtin',
    default_backend: 'builtin',
    backends: [{ id: 'builtin', name: 'Built-in', kind: 'builtin', protocol: 'agui', available: true, reason: '' }],
    can_confirm_plans: true,
  }),
  listChatSessions: async () => ({ items: [] }),
  createChatSession: (payload) => s.createChatSessionImpl(payload),
  getChatSession: (id) => s.getChatSessionImpl(id),
};
`

const mockRouterJs = `
export function useRoute() { return globalThis.__W12_S18_ROUTE__; }
`

const mockAguiJs = `
import { applyJsonPatch } from '${srcUrl('lib/agui.ts')}';
export { applyJsonPatch };
export const streamChatRun = (opts) => globalThis.__W12_S18_MOCK__.streamChatRunImpl(opts);
`

registerHooks({
  resolve(specifier, context, nextResolve) {
    const parent = context.parentURL ?? ''
    if (specifier === '../api' && parent.includes('/src/')) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(mockApiJs) }
    }
    if (specifier === 'vue-router' && parent.endsWith('/composables/useBreadcrumbs.ts')) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(mockRouterJs) }
    }
    if (specifier === '../lib/agui' && parent.endsWith('/composables/useChat.ts')) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(mockAguiJs) }
    }
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      parent.includes('/src/') &&
      !specifier.endsWith('.ts') &&
      !specifier.endsWith('.js')
    ) {
      return nextResolve(`${specifier}.ts`, context)
    }
    return nextResolve(specifier, context)
  },
})

const { useTaskEvents, closeTaskEvents } = await import(srcUrl('composables/useTaskEvents.ts'))
const { useChat } = await import(srcUrl('composables/useChat.ts'))
const { safeNextPath } = await import(srcUrl('lib/navigation.ts'))
const { useBreadcrumbs, activeCrumbs } = await import(srcUrl('composables/useBreadcrumbs.ts'))
const { renderSafeMarkdown } = await import(srcUrl('lib/markdown.ts'))

describe('Wave 12 S18 regressions', () => {
  it('W12-S18-1: useTaskEvents recovers from EventSource.CLOSED with backoff, cancels on close/logout, dedups backfill, and bounds states', async () => {
    closeTaskEvents()
    esInstances.length = 0
    scheduledTimers.clear()
    mockState.listEventsCalls.length = 0
    mockState.listEventsImpl = async () => ({ events: [], last_seq: 10, max_seq: 10 })
    mockState.authStatusImpl = async () => ({
      enabled: true,
      mode: 'accounts',
      authenticated: true,
      operator: 'alice',
      login_url: '/console/login',
      role: 'analyst',
    })

    const te = useTaskEvents()
    await te.ensureStream()
    assert.equal(esInstances.length, 1)
    assert.equal(esInstances[0].url, '/api/v1/events/stream?after=10')

    // Receive a live event at seq=42 so reconnect resumes from 42 without dropping events.
    esInstances[0].emit('task.state', {
      seq: 42,
      event_id: 'ev-42',
      type: 'task.state',
      occurred_at: '2026-12-30T00:00:00Z',
      actor: 'engine',
      task_id: 'task-live-1',
      payload: { state: 'running' },
    })

    // Simulate HTTP 502/503: EventSource transitions permanently to CLOSED and fires onerror once.
    esInstances[0].readyState = MockEventSource.CLOSED
    esInstances[0].onerror?.()
    await flushMicrotasks()

    // Backoff reconnect timer is scheduled (not wedged on dead EventSource).
    assert.equal(scheduledTimers.size, 1)
    const [[timerId, entry]] = [...scheduledTimers.entries()]
    assert.equal(entry.ms, 2000)
    scheduledTimers.delete(timerId)
    entry.fn()
    await flushMicrotasks()

    // Reconnect opened a brand-new EventSource resuming from seq=42.
    assert.equal(esInstances.length, 2)
    assert.equal(esInstances[1].url, '/api/v1/events/stream?after=42')

    // When unauthenticated (401/expired session), CLOSED must close cleanly and schedule ZERO reconnects.
    mockState.authStatusImpl = async () => ({
      enabled: true,
      mode: 'accounts',
      authenticated: false,
      operator: '',
      login_url: '/console/login',
      role: '',
    })
    esInstances[1].readyState = MockEventSource.CLOSED
    esInstances[1].onerror?.()
    await flushMicrotasks()
    assert.equal(scheduledTimers.size, 0)

    // Manual ensureStream() after CLOSED + recovery works immediately without being wedged.
    mockState.authStatusImpl = async () => ({
      enabled: true,
      mode: 'accounts',
      authenticated: true,
      operator: 'alice',
      login_url: '/console/login',
      role: 'analyst',
    })
    await te.ensureStream()
    assert.equal(esInstances.length, 3)

    // closeTaskEvents() cancels any pending reconnect timer cleanly.
    esInstances[2].readyState = MockEventSource.CLOSED
    esInstances[2].onerror?.()
    await flushMicrotasks()
    assert.equal(scheduledTimers.size, 1)
    closeTaskEvents()
    assert.equal(scheduledTimers.size, 0)

    // Concurrent backfill(taskId) deduplicates in-flight requests to a single API call.
    mockState.listEventsCalls.length = 0
    const gate = deferred<{ events: unknown[]; last_seq: number; max_seq: number }>()
    mockState.listEventsImpl = () => gate.promise
    const p1 = te.backfill('task-dedup-1')
    const p2 = te.backfill('task-dedup-1')
    gate.resolve({ events: [], last_seq: 5, max_seq: 5 })
    await Promise.all([p1, p2])
    assert.equal(mockState.listEventsCalls.length, 1)

    // Non-step task.state events are bounded in `states` (<= 200 entries).
    for (let i = 0; i < 260; i += 1) {
      te.ingest([
        {
          seq: i + 100,
          event_id: `ev-bound-${i}`,
          type: 'task.state',
          occurred_at: '2026-12-30T00:00:00Z',
          actor: 'engine',
          task_id: `state-only-${i}`,
          payload: { state: 'succeeded' },
        },
      ])
    }
    assert.ok(
      Object.keys(te.states).length <= 200,
      `expected bounded states (<=200), got ${Object.keys(te.states).length}`,
    )
    closeTaskEvents()
  })

  it('W12-S18-2: useChat preserves partial replies on stream_truncated/abort, isolates ensureSession, and guards malformed wire payloads', async () => {
    const chat = useChat()
    await chat.init()
    chat.newSession()

    mockState.createChatSessionImpl = async () => ({
      session_id: 'sess-w12',
      owner_user_id: 'u1',
      title: '',
      backend_id: 'builtin',
      linked_tasks: [],
      created_at: '2026-12-30T00:00:00Z',
      updated_at: '2026-12-30T00:00:00Z',
    })
    mockState.getChatSessionImpl = async (id) => ({
      session: {
        session_id: id,
        owner_user_id: 'u1',
        title: '',
        backend_id: 'builtin',
        linked_tasks: [],
        created_at: '2026-12-30T00:00:00Z',
        updated_at: '2026-12-30T00:00:00Z',
      },
      // Backend only persisted the user message before stream crashed.
      messages: [
        {
          message_id: 'srv-u1',
          session_id: id,
          role: 'user',
          content: '分析耐药基因',
          thinking: '',
          tool_calls: [],
          cards: [],
          backend_id: 'builtin',
          created_at: '2026-12-30T00:00:00Z',
        },
      ],
    })
    mockState.streamChatRunImpl = async (opts) => {
      opts.onOpen?.()
      opts.onEvent({ type: 'RUN_STARTED', threadId: 't1', runId: 'r1' })
      opts.onEvent({
        type: 'TEXT_MESSAGE_CONTENT',
        messageId: 'm1',
        delta: '检测到 blaNDM-1 碳青霉烯酶基因',
      })
      opts.onEvent({
        type: 'RUN_ERROR',
        code: 'stream_truncated',
        message: '对话流意外中断（未收到结束事件）',
      })
    }

    // 2A: Partial assistant draft is preserved on stream_truncated when server has not persisted it.
    await chat.sendMessage('分析耐药基因', null)
    const assistantAfterTrunc = chat.messages.value.filter((m) => m.role === 'assistant')
    assert.equal(assistantAfterTrunc.length, 1)
    assert.equal(assistantAfterTrunc[0].content, '检测到 blaNDM-1 碳青霉烯酶基因')
    assert.equal(assistantAfterTrunc[0].streaming, false)
    assert.match(chat.error.value, /意外中断/)

    // 2B: User clicking stopStreaming() when stream throws non-DOMException TypeError keeps partial content & no error banner.
    mockState.streamChatRunImpl = async (opts) => {
      opts.onOpen?.()
      opts.onEvent({ type: 'TEXT_MESSAGE_CONTENT', messageId: 'm2', delta: '部分输出内容' })
      chat.stopStreaming()
      throw new TypeError('terminated')
    }
    await chat.sendMessage('继续分析', null)
    assert.equal(chat.error.value, '')
    const lastAssistant = chat.messages.value[chat.messages.value.length - 1]
    assert.equal(lastAssistant.role, 'assistant')
    assert.equal(lastAssistant.content, '部分输出内容')

    // 2C: Normal completed run (RUN_FINISHED) still syncs cleanly from server persistence.
    mockState.getChatSessionImpl = async (id) => ({
      session: {
        session_id: id,
        owner_user_id: 'u1',
        title: '',
        backend_id: 'builtin',
        linked_tasks: [],
        created_at: '2026-12-30T00:00:00Z',
        updated_at: '2026-12-30T00:00:00Z',
      },
      messages: [
        {
          message_id: 'srv-a1',
          session_id: id,
          role: 'assistant',
          content: '服务端持久化回复',
          thinking: '',
          tool_calls: [],
          cards: [],
          backend_id: 'builtin',
          created_at: '2026-12-30T00:00:00Z',
        },
      ],
    })
    mockState.streamChatRunImpl = async (opts) => {
      opts.onOpen?.()
      opts.onEvent({ type: 'TEXT_MESSAGE_CONTENT', messageId: 'm3', delta: '流式草稿' })
      opts.onEvent({ type: 'RUN_FINISHED', threadId: 't1', runId: 'r3' })
    }
    await chat.sendMessage('正常完成', null)
    assert.equal(chat.messages.value[0].message_id, 'srv-a1')
    assert.equal(chat.messages.value[0].content, '服务端持久化回复')

    // 2D: Stale ensureSession() settling after newSession() must NOT clobber active ensureSessionPromise,
    // sessionCreating, or error.value.
    chat.newSession()
    const create1 = deferred<Record<string, unknown>>()
    const create2 = deferred<Record<string, unknown>>()
    let createCount = 0
    mockState.createChatSessionImpl = () => {
      createCount += 1
      return (createCount === 1 ? create1.promise : create2.promise) as ReturnType<
        typeof mockState.createChatSessionImpl
      >
    }
    const e1 = chat.ensureSession()
    chat.newSession()
    assert.equal(chat.sessionCreating.value, false)
    const e2 = chat.ensureSession()
    assert.equal(chat.sessionCreating.value, true)

    create1.reject(new Error('old session failed'))
    await e1
    assert.equal(chat.sessionCreating.value, true)
    assert.equal(chat.error.value, '')

    // Concurrent caller reuses e2 instead of creating a 3rd duplicate session.
    const e3 = chat.ensureSession()
    assert.equal(createCount, 2)
    create2.resolve({
      session_id: 'sess-new-2',
      owner_user_id: 'u1',
      title: '',
      backend_id: 'builtin',
      linked_tasks: [],
      created_at: '2026-12-30T00:00:00Z',
      updated_at: '2026-12-30T00:00:00Z',
    })
    const [id2, id3] = await Promise.all([e2, e3])
    assert.equal(id2, 'sess-new-2')
    assert.equal(id3, 'sess-new-2')
    assert.equal(chat.sessionCreating.value, false)

    // 2E: Malformed wire events (null STATE_SNAPSHOT, null CUSTOM queue_status, undefined delta) never crash stream.
    mockState.streamChatRunImpl = async (opts) => {
      opts.onOpen?.()
      opts.onEvent({ type: 'STATE_SNAPSHOT', snapshot: null })
      opts.onEvent({ type: 'STATE_DELTA', delta: 'not-an-array' })
      opts.onEvent({ type: 'CUSTOM', name: 'bacmap.queue_status', value: null })
      opts.onEvent({ type: 'CUSTOM', name: 'bacmap.plan_card', value: null })
      opts.onEvent({ type: 'TEXT_MESSAGE_CONTENT', messageId: 'm4', delta: undefined })
      opts.onEvent({ type: 'TEXT_MESSAGE_CONTENT', messageId: 'm4', delta: '安全文本' })
      opts.onEvent({ type: 'RUN_FINISHED', threadId: 't1', runId: 'r4' })
    }
    mockState.getChatSessionImpl = async () => {
      throw new Error('skip sync')
    }
    await chat.sendMessage('测试异常载荷', null)
    assert.equal(chat.error.value, '')
    assert.equal(chat.messages.value[chat.messages.value.length - 1].content, '安全文本')
  })

  it('W12-S18-3: safeNextPath blocks %2f..%2f traversal, encoded login loops, and deep-encoded backslashes while preserving valid %25 URLs', () => {
    mockWindow.__BACMAP_MOUNT__ = ''
    mockWindow.__BACMAP_ROUTER_BASE__ = '/console/'

    // Security rejections
    assert.equal(safeNextPath('/console/x%2f..%2f..%2fapi/v1/users', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/%252e%252e/admin', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/..%2fadmin', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/%6cogin', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/LOGIN', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/login%2fsub', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/foo%2525255cbar', '/console/'), '/console/')
    assert.equal(safeNextPath(`/console/${'%25'.repeat(16)}5c`, '/console/'), '/console/')
    assert.equal(safeNextPath('/console/foo%7fbar', '/console/'), '/console/')
    assert.equal(safeNextPath('//evil.example/phish', '/console/'), '/console/')

    // Valid console URLs (including encoded literal `%`, CJK UTF-8, and encoded slashes without `..`)
    assert.equal(safeNextPath('/console/search?q=95%25', '/console/'), '/console/search?q=95%25')
    assert.equal(safeNextPath('/console/samples/100%25', '/console/'), '/console/samples/100%25')
    assert.equal(
      safeNextPath('/console/search?q=95%25+100%2520', '/console/'),
      '/console/search?q=95%25+100%2520',
    )
    assert.equal(
      safeNextPath('/console/samples/%E6%B2%99%E9%97%A8%E6%B0%8F%E8%8F%8C', '/console/'),
      '/console/samples/%E6%B2%99%E9%97%A8%E6%B0%8F%E8%8F%8C',
    )
    assert.equal(
      safeNextPath('/console/samples/batch%2f01', '/console/'),
      '/console/samples/batch%2f01',
    )

    // Reverse-proxy mounted console prefix (/bacmap/console/)
    mockWindow.__BACMAP_MOUNT__ = '/bacmap'
    mockWindow.__BACMAP_ROUTER_BASE__ = '/bacmap/console/'
    assert.equal(
      safeNextPath('/bacmap/console/tasks?q=50%25'),
      '/bacmap/console/tasks?q=50%25',
    )
    assert.equal(
      safeNextPath('/bacmap/console/x%2f..%2f..%2fapi/v1/tasks'),
      '/bacmap/console/',
    )
    assert.equal(safeNextPath('/bacmap/console/%6cogin'), '/bacmap/console/')

    mockWindow.__BACMAP_MOUNT__ = ''
    mockWindow.__BACMAP_ROUTER_BASE__ = '/console/'
  })

  it('W12-S18-4: useBreadcrumbs ignores stale async set() after route change so active page breadcrumbs stay intact', () => {
    mockRoute.path = '/research/sessions/S-1'
    const pageA = useBreadcrumbs()
    pageA.set([{ label: '研究', to: '/research' }, { label: 'S-1' }])
    assert.equal(activeCrumbs('/research/sessions/S-1').length, 2)

    // Navigate to Page B and set Page B's breadcrumbs
    mockRoute.path = '/tasks/T-99'
    const pageB = useBreadcrumbs()
    const expectedB = [{ label: '任务', to: '/tasks' }, { label: 'T-99' }]
    pageB.set(expectedB)
    assert.deepEqual(activeCrumbs('/tasks/T-99'), expectedB)

    // Late async completion from Page A must NOT overwrite or wipe Page B's breadcrumbs
    pageA.set([{ label: '研究', to: '/research' }, { label: 'blaCTX × AMP' }])
    assert.deepEqual(activeCrumbs('/tasks/T-99'), expectedB)
    assert.deepEqual(activeCrumbs('/research/sessions/S-1'), [])
  })

  it('W12-S18-5: renderSafeMarkdown renders inline-code/emphasis links, balanced-paren URLs, and pipe-safe tables without XSS regressions', () => {
    // Inline code and emphasis inside link labels
    assert.equal(
      renderSafeMarkdown('请查看 [`SAM-001`](/samples/SAM-001) 详情'),
      '<p>请查看 <a href="/samples/SAM-001"><code>SAM-001</code></a> 详情</p>',
    )
    assert.equal(
      renderSafeMarkdown('[**SAM-001**](/samples/SAM-001) 与 [*E. coli*](/isolates/species/Escherichia_coli)'),
      '<p><a href="/samples/SAM-001"><strong>SAM-001</strong></a> 与 <a href="/isolates/species/Escherichia_coli"><em>E. coli</em></a></p>',
    )
    // Link syntax inside inline code stays literal code
    assert.equal(
      renderSafeMarkdown('示例 `[x](https://example.org)` 原样显示'),
      '<p>示例 <code>[x](https://example.org)</code> 原样显示</p>',
    )
    // Balanced parentheses in URLs are preserved cleanly
    assert.equal(
      renderSafeMarkdown('[E. coli](https://en.wikipedia.org/wiki/Escherichia_coli_(strain)) (说明)'),
      '<p><a href="https://en.wikipedia.org/wiki/Escherichia_coli_(strain)" target="_blank" rel="noopener noreferrer">E. coli</a> (说明)</p>',
    )
    // XSS inside code-in-link and dangerous protocols remain strictly neutralized
    const xss = renderSafeMarkdown(
      '[`<script>alert(1)</script>`](/samples/S1) [bad](`javascript:alert(1)`) [bad2](javascript:alert(1))',
    )
    assert.ok(!xss.includes('<script>'))
    assert.ok(!xss.includes('javascript:'))
    assert.ok(xss.includes('<a href="/samples/S1"><code>&lt;script&gt;alert(1)&lt;/script&gt;</code></a>'))

    // Table cells preserve pipes inside inline code and backslash-escaped pipes
    const table = renderSafeMarkdown(
      [
        '| Gene | Pattern | Note |',
        '| --- | --- | --- |',
        '| blaCTX-M | `A|B` | left \\| right |',
      ].join('\n'),
    )
    assert.equal(
      table,
      '<div class="md-table-wrap"><table><thead><tr><th>Gene</th><th>Pattern</th><th>Note</th></tr></thead><tbody><tr><td>blaCTX-M</td><td><code>A|B</code></td><td>left | right</td></tr></tbody></table></div>',
    )
  })
})
