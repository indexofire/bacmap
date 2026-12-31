import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync } from 'node:fs'
import { registerHooks } from 'node:module'
import { performance } from 'node:perf_hooks'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

// Portable path resolution: works from BOTH repo root and frontend/.
const frontendSrcDir = existsSync(resolve(process.cwd(), 'frontend/src'))
  ? resolve(process.cwd(), 'frontend/src')
  : resolve(process.cwd(), 'src')
const srcUrl = (rel: string) => pathToFileURL(resolve(frontendSrcDir, rel)).href

// ---- Deterministic Intl.RelativeTimeFormat constructor spy -------------------
let rtfConstructorCount = 0
const RealRelativeTimeFormat = Intl.RelativeTimeFormat
class SpyRelativeTimeFormat extends RealRelativeTimeFormat {
  constructor(locales?: Intl.LocalesArgument, options?: Intl.RelativeTimeFormatOptions) {
    rtfConstructorCount += 1
    super(locales, options)
  }
}
Object.defineProperty(Intl, 'RelativeTimeFormat', {
  value: SpyRelativeTimeFormat,
  configurable: true,
  writable: true,
})

// ---- Deterministic browser & router shims ------------------------------------
interface MockLink {
  rel: string
  href: string
  dataset: Record<string, string>
  listeners: Record<string, Array<() => void>>
  getAttribute: (name: string) => string | null
  addEventListener: (ev: string, cb: () => void) => void
  remove: () => void
}

interface MockEs {
  url: string
  readyState: number
  closed: boolean
  onopen: (() => void) | null
  onerror: (() => void) | null
  listeners: Record<string, Array<(ev: { data: string }) => void>>
  addEventListener: (type: string, fn: (ev: { data: string }) => void) => void
  emitRaw: (type: string, raw: string) => void
  close: () => void
}

const storageMap = new Map<string, string>()
const sessionMap = new Map<string, string>()
let sessionStorageThrows = false
const assignedUrls: string[] = []
const headLinks: MockLink[] = []
const esInstances: MockEs[] = []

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
  emitRaw(type: string, raw: string) {
    for (const fn of this.listeners[type] ?? []) fn({ data: raw })
  }
  close() {
    this.readyState = MockEventSource.CLOSED
    this.closed = true
  }
}

const mockWindow = {
  __BACMAP_MOUNT__: '',
  __BACMAP_ROUTER_BASE__: '/console/',
  location: {
    origin: 'http://localhost:8080',
    pathname: '/console/tasks',
    search: '',
    assign(url: string) {
      assignedUrls.push(url)
    },
  },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  setTimeout: (fn: () => void, ms: number) => globalThis.setTimeout(fn, ms),
  clearTimeout: (id: ReturnType<typeof setTimeout>) => globalThis.clearTimeout(id),
}

const mockDocument = {
  title: '',
  cookie: '',
  documentElement: {
    dataset: {} as Record<string, string>,
    style: {
      colorScheme: '',
      removeProperty() {
        this.colorScheme = ''
      },
    },
  },
  head: {
    appendChild(el: MockLink) {
      headLinks.push(el)
    },
    querySelectorAll() {
      return [...headLinks]
    },
  },
  createElement(): MockLink {
    return {
      rel: '',
      href: '',
      dataset: {},
      listeners: {},
      getAttribute(name: string) {
        return name === 'href' ? this.href : null
      },
      addEventListener(ev: string, cb: () => void) {
        ;(this.listeners[ev] ??= []).push(cb)
      },
      remove() {
        const idx = headLinks.indexOf(this)
        if (idx >= 0) headLinks.splice(idx, 1)
      },
    }
  },
  getElementById: () => null,
}

type FetchHandler = (url: string, init?: RequestInit) => Promise<Response>
let fetchHandler: FetchHandler = async () => new Response('{}', { status: 200 })

interface RouterHookCapture {
  beforeHooks: Array<(to: Record<string, unknown>) => Promise<unknown> | unknown>
  afterHooks: Array<(to: Record<string, unknown>) => void>
  errorHooks: Array<(err: unknown, to?: Record<string, unknown>) => void>
}

const routerCapture: RouterHookCapture = {
  beforeHooks: [],
  afterHooks: [],
  errorHooks: [],
}

const g = globalThis as Record<string, unknown>
g.__W13_S18_ROUTER__ = routerCapture
g.EventSource = MockEventSource
g.window = mockWindow
g.document = mockDocument
g.localStorage = {
  getItem: (k: string) => storageMap.get(k) ?? null,
  setItem: (k: string, v: string) => void storageMap.set(k, v),
  removeItem: (k: string) => void storageMap.delete(k),
}
g.sessionStorage = {
  getItem(k: string) {
    if (sessionStorageThrows) throw new Error('SecurityError')
    return sessionMap.get(k) ?? null
  },
  setItem(k: string, v: string) {
    if (sessionStorageThrows) throw new Error('SecurityError')
    sessionMap.set(k, v)
  },
  removeItem(k: string) {
    if (sessionStorageThrows) throw new Error('SecurityError')
    sessionMap.delete(k)
  },
}
g.fetch = (input: string | URL | Request, init?: RequestInit) =>
  fetchHandler(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, init)

const mockVueRouter = `
export function createWebHistory(base) { return { base }; }
export function createRouter(opts) {
  const c = globalThis.__W13_S18_ROUTER__;
  return {
    options: opts,
    beforeEach(fn) { c.beforeHooks.push(fn); },
    afterEach(fn) { c.afterHooks.push(fn); },
    onError(fn) { c.errorHooks.push(fn); },
  };
}
`

registerHooks({
  resolve(specifier, context, nextResolve) {
    const parent = context.parentURL ?? ''
    if (specifier === 'vue-router' && parent.endsWith('/src/router.ts')) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(mockVueRouter) }
    }
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      parent.includes('/src/') &&
      !specifier.endsWith('.ts') &&
      !specifier.endsWith('.js') &&
      !specifier.endsWith('.vue')
    ) {
      return nextResolve(`${specifier}.ts`, context)
    }
    return nextResolve(specifier, context)
  },
})

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const { api, ApiError, csrfToken, handleUnauthorized } = await import(srcUrl('api.ts'))
const { appUrl, fmtRelative } = await import(srcUrl('lib/format.ts'))
const { isLoginPathname, safeNextPath } = await import(srcUrl('lib/navigation.ts'))
const { consumeSseStream } = await import(srcUrl('lib/agui.ts'))
const { useTheme } = await import(srcUrl('composables/useTheme.ts'))
const { useChat } = await import(srcUrl('composables/useChat.ts'))
const { useEventFeed } = await import(srcUrl('composables/useEventFeed.ts'))
const { useTaskEvents, closeTaskEvents } = await import(srcUrl('composables/useTaskEvents.ts'))
await import(srcUrl('router.ts'))

describe('Wave 13 S18 regressions', () => {
  it('W13-S18-1: router.beforeEach blocks unauthenticated non-role routes, safeNextPath blocks //login loops, and router.onError prevents infinite reloads & re-arms after recovery', async () => {
    mockWindow.__BACMAP_MOUNT__ = ''
    mockWindow.__BACMAP_ROUTER_BASE__ = '/console/'
    const guard = routerCapture.beforeHooks[0]
    const onError = routerCapture.errorHooks[0]
    const afterEach = routerCapture.afterHooks[0]

    // Unauthenticated users across accounts/cookie/personal/bearer redirect to /login even on non-role routes
    for (const mode of ['accounts', 'cookie', 'personal', 'bearer'] as const) {
      fetchHandler = async () =>
        new Response(
          JSON.stringify({
            enabled: true,
            mode,
            authenticated: false,
            operator: '',
            login_url: '/console/login',
          }),
          { status: 200 },
        )
      const res = await guard({
        path: '/tasks',
        fullPath: '/tasks?page=2',
        meta: { title: '任务' },
      })
      assert.deepEqual(res, {
        path: '/login',
        query: { next: '/console/tasks?page=2' },
      })
    }

    // Login route (bare: true) never loops
    assert.equal(await guard({ path: '/login', fullPath: '/login', meta: { bare: true } }), true)

    // Disabled auth, authenticated cookie, legacy null /auth/status, and authenticated user on non-role routes remain allowed
    fetchHandler = async () =>
      new Response(
        JSON.stringify({
          enabled: false,
          mode: 'disabled',
          authenticated: false,
          operator: 'local',
          login_url: '/console/login',
        }),
        { status: 200 },
      )
    assert.equal(await guard({ path: '/admin/users', fullPath: '/admin/users', meta: { roles: ['admin'] } }), true)

    fetchHandler = async () =>
      new Response(
        JSON.stringify({
          enabled: true,
          mode: 'accounts',
          authenticated: true,
          role: 'user',
          operator: 'bob',
          login_url: '/console/login',
        }),
        { status: 200 },
      )
    assert.equal(await guard({ path: '/tasks', fullPath: '/tasks', meta: { title: '任务' } }), true)
    assert.deepEqual(
      await guard({ path: '/admin/users', fullPath: '/admin/users', meta: { roles: ['admin'] } }),
      { path: '/', query: { denied: '1' } },
    )

    // Legacy server without /auth/status (404 -> null) stays non-blocking
    fetchHandler = async () => new Response('Not Found', { status: 404 })
    assert.equal(await guard({ path: '/tasks', fullPath: '/tasks', meta: { title: '任务' } }), true)

    // safeNextPath rejects repeated-slash & encoded-slash login loop targets
    assert.equal(isLoginPathname('/console//login', '/console/login'), true)
    assert.equal(isLoginPathname('/console/LOGIN//', '/console/login'), true)
    assert.equal(safeNextPath('/console//login', '/console/'), '/console/')
    assert.equal(safeNextPath('/console///login/', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/%2flogin', '/console/'), '/console/')
    assert.equal(safeNextPath('/console/tasks?q=95%25', '/console/'), '/console/tasks?q=95%25')

    // router.onError: does NOT loop when sessionStorage is blocked
    assignedUrls.length = 0
    sessionStorageThrows = true
    const chunkErr = new Error('Failed to fetch dynamically imported module: /assets/TasksView.js')
    onError(chunkErr, { fullPath: '/tasks' })
    onError(chunkErr, { fullPath: '/tasks' })
    assert.equal(assignedUrls.length, 0)

    // router.onError: reloads once per target, stops on repeated failure, re-arms after afterEach recovery
    sessionStorageThrows = false
    sessionMap.clear()
    onError(chunkErr, { fullPath: '/tasks' })
    onError(chunkErr, { fullPath: '/tasks' })
    assert.equal(assignedUrls.length, 1)
    assert.equal(assignedUrls[0], '/console/')

    // Navigating to '/' after reload does NOT prematurely clear '/tasks'
    afterEach({ fullPath: '/', meta: { title: '仪表盘' } })
    assert.equal(sessionMap.get('bacmap-chunk-reload'), '/tasks')

    // Once '/tasks' succeeds, key is cleared so future upgrades can recover '/tasks' again
    afterEach({ fullPath: '/tasks', meta: { title: '任务' } })
    assert.equal(sessionMap.get('bacmap-chunk-reload'), undefined)
    onError(chunkErr, { fullPath: '/tasks' })
    assert.equal(assignedUrls.length, 2)
  })

  it('W13-S18-2: api.ts rejects 2xx non-JSON payloads, handles malformed csrf cookies, normalizes appUrl mounts, and matches login path variants in handleUnauthorized', async () => {
    // 200 OK HTML / truncated JSON throws ApiError('invalid_json')
    fetchHandler = async () =>
      new Response('<!DOCTYPE html><html><body>Proxy Login</body></html>', {
        status: 200,
        headers: { 'Content-Type': 'text/html' },
      })
    await assert.rejects(
      () => api.authStatus(),
      (err: unknown) => err instanceof ApiError && err.code === 'invalid_json' && err.status === 200,
    )
    await assert.rejects(
      () => api.listTasks(),
      (err: unknown) => err instanceof ApiError && err.code === 'invalid_json',
    )

    // Empty 204 response still succeeds cleanly
    fetchHandler = async () => new Response(null, { status: 204 })
    assert.equal(await api.revokeUserToken('u1', 'tok1'), undefined)

    // Malformed percent-encoding in bacmap_csrf cookie falls back safely without URIError
    mockDocument.cookie = 'bacmap_csrf=bad%ZZtoken'
    assert.equal(csrfToken(), 'bad%ZZtoken')
    mockDocument.cookie = 'other=1; bacmap_csrf=tok%2B123'
    assert.equal(csrfToken(), 'tok+123')
    mockDocument.cookie = ''

    // appUrl normalizes missing leading slash and respects query/hash boundaries
    mockWindow.__BACMAP_MOUNT__ = 'bacmap'
    mockWindow.__BACMAP_ROUTER_BASE__ = '/bacmap/console/'
    assert.equal(appUrl('/api/v1/tasks'), '/bacmap/api/v1/tasks')
    assert.equal(appUrl('/bacmap/console/login?next=%2F'), '/bacmap/console/login?next=%2F')
    assert.equal(appUrl('/bacmap?tab=1'), '/bacmap?tab=1')
    assert.equal(appUrl('/bacmap#top'), '/bacmap#top')
    assert.equal(appUrl('/bacmap-other/x'), '/bacmap/bacmap-other/x')

    assignedUrls.length = 0
    mockWindow.location.pathname = '/bacmap/console/tasks'
    mockWindow.location.search = ''
    handleUnauthorized('/tasks')
    assert.equal(assignedUrls.length, 1)
    assert.equal(assignedUrls[0], '/bacmap/console/login?next=%2Fbacmap%2Fconsole%2Ftasks')

    // handleUnauthorized skips case/slash variants of login page
    mockWindow.__BACMAP_MOUNT__ = ''
    mockWindow.__BACMAP_ROUTER_BASE__ = '/console/'
    for (const loginPath of ['/console/LOGIN', '/console//login', '/console/login//']) {
      assignedUrls.length = 0
      mockWindow.location.pathname = loginPath
      handleUnauthorized('/tasks')
      assert.equal(assignedUrls.length, 0, `expected no redirect on ${loginPath}`)
    }
  })

  it('W13-S18-3: useChat guards cross-session plan resume & dedups confirm/reject; consumeSseStream halts on mid-stream abort and parses 512KB chunked frames in O(N)', async () => {
    const sentUrls: string[] = []
    let confirmGate = deferred<void>()
    let confirmPostCount = 0
    let rejectGate = deferred<void>()
    let rejectPostCount = 0

    fetchHandler = async (url, init) => {
      const method = init?.method ?? 'GET'
      sentUrls.push(`${method} ${url}`)
      if (url.includes('/chat/config')) {
        return new Response(
          JSON.stringify({
            enabled: true,
            mode: 'builtin',
            default_backend: 'builtin',
            backends: [
              { id: 'builtin', name: 'Built-in', kind: 'builtin', protocol: 'agui', available: true, reason: '' },
            ],
            can_confirm_plans: true,
          }),
          { status: 200 },
        )
      }
      if (url.includes('/chat/sessions?')) {
        return new Response(JSON.stringify({ items: [] }), { status: 200 })
      }
      if (url.includes('/chat/sessions/sess-A') && method === 'GET') {
        return new Response(
          JSON.stringify({
            session: { session_id: 'sess-A', owner_user_id: 'u1', title: 'A', backend_id: 'builtin', linked_tasks: [], created_at: '', updated_at: '' },
            messages: [],
          }),
          { status: 200 },
        )
      }
      if (url.includes('/chat/sessions/sess-B') && method === 'GET') {
        return new Response(
          JSON.stringify({
            session: { session_id: 'sess-B', owner_user_id: 'u1', title: 'B', backend_id: 'builtin', linked_tasks: [], created_at: '', updated_at: '' },
            messages: [],
          }),
          { status: 200 },
        )
      }
      if (url.includes('/plans/plan-A/confirm')) {
        confirmPostCount += 1
        await confirmGate.promise
        return new Response(
          JSON.stringify({ plan_id: 'plan-A', version: 1, state: 'submitted', task_ids: ['task-99'] }),
          { status: 200 },
        )
      }
      if (url.includes('/plans/plan-R/reject')) {
        rejectPostCount += 1
        await rejectGate.promise
        return new Response(
          JSON.stringify({ plan_id: 'plan-R', version: 1, state: 'rejected', task_ids: [] }),
          { status: 200 },
        )
      }
      if (url.includes('/run')) {
        const encoder = new TextEncoder()
        return new Response(
          new ReadableStream({
            start(c) {
              c.enqueue(encoder.encode('data: {"type":"RUN_FINISHED","threadId":"t","runId":"r"}\n\n'))
              c.close()
            },
          }),
          { status: 200, headers: { 'Content-Type': 'text/event-stream' } },
        )
      }
      return new Response(JSON.stringify({ events: [], last_seq: 0, max_seq: 0 }), { status: 200 })
    }

    const chat = useChat()
    await chat.init()
    await chat.selectSession('sess-A')

    const planCard = {
      kind: 'bacmap.plan_card' as const,
      plan_id: 'plan-A',
      version: 1,
      state: 'awaiting_confirmation',
      plan_hash: 'h1',
      short_hash: 'h1',
      rationale: '',
      tasks: [],
      task_ids: [],
      created_by: 'u1',
    }

    // Concurrent confirmPlanCard + switch to Session B:
    // - Only 1 confirm POST sent (deduped)
    // - Resume sendMessage MUST NOT fire into Session B
    const pResume = chat.confirmAndResumePlanCard(planCard, null)
    const pDup = chat.confirmPlanCard(planCard)
    await chat.selectSession('sess-B')
    confirmGate.resolve()
    const [resumed, dupRec] = await Promise.all([pResume, pDup])
    assert.equal(confirmPostCount, 1)
    assert.equal(resumed, false)
    assert.equal(dupRec?.plan_id, 'plan-A')
    assert.deepEqual(
      sentUrls.filter((u) => u.includes('/run')),
      [],
    )

    // Same-session confirmAndResumePlanCard still resumes normally
    confirmGate = deferred<void>()
    await chat.selectSession('sess-A')
    const pSame = chat.confirmAndResumePlanCard(planCard, null)
    confirmGate.resolve()
    assert.equal(await pSame, true)
    assert.deepEqual(
      sentUrls.filter((u) => u.includes('/run')),
      ['POST /api/v1/chat/sessions/sess-A/run'],
    )

    // Concurrent rejectPlanCard deduplicates to 1 POST
    const rejectCard = { ...planCard, plan_id: 'plan-R' }
    const r1 = chat.rejectPlanCard(rejectCard, 'no')
    const r2 = chat.rejectPlanCard(rejectCard, 'no')
    rejectGate.resolve()
    await Promise.all([r1, r2])
    assert.equal(rejectPostCount, 1)

    // Mid-stream abort halts remaining buffered frames immediately & cancels stream
    const encoder = new TextEncoder()
    const ac = new AbortController()
    let streamCancelled = false
    const multiFrame = [
      'data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"first"}',
      '',
      'data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"SECOND_MUST_NOT_ARRIVE"}',
      '',
      'data: {"type":"RUN_ERROR","message":"POST_ABORT_ERROR"}',
      '',
    ].join('\n')
    const midAbortEvents: Array<{ type: string; delta?: string }> = []
    const abortableStream = new ReadableStream<Uint8Array>({
      start(c) {
        c.enqueue(encoder.encode(multiFrame))
        c.enqueue(
          encoder.encode('data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"NEXT_CHUNK_NEVER_READ"}\n\n'),
        )
      },
      cancel() {
        streamCancelled = true
      },
    })
    await consumeSseStream(abortableStream, {
      signal: ac.signal,
      onEvent(ev) {
        midAbortEvents.push(ev as { type: string; delta?: string })
        if (midAbortEvents.length === 1) ac.abort()
      },
    })
    assert.equal(midAbortEvents.length, 1)
    assert.equal(midAbortEvents[0].delta, 'first')
    assert.equal(streamCancelled, true)
    assert.equal(abortableStream.locked, false)

    // Pre-aborted signal compatibility (mirrors frontend/tests/agui.test.ts:161)
    const preAc = new AbortController()
    preAc.abort()
    const preEvents: unknown[] = []
    const preStream = new ReadableStream<Uint8Array>({
      start(c) {
        c.enqueue(encoder.encode('data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"cut"}\n\n'))
        c.close()
      },
    })
    await consumeSseStream(preStream, { signal: preAc.signal, onEvent: (ev) => preEvents.push(ev) })
    assert.equal(preEvents.length, 1)

    // O(N) large chunked frame (512 KB in 256-byte chunks) with split CRLF & UTF-8
    const bigBody = `沙门氏菌-${'A'.repeat(512 * 1024)}`
    const bigPayload =
      `data: {"type":"TEXT_MESSAGE_CONTENT","messageId":"m1","delta":"${bigBody}"}\r\n\r\n` +
      `data: {"type":"RUN_FINISHED","threadId":"t1","runId":"r1"}\r\n\r\n`
    const bigBytes = encoder.encode(bigPayload)
    let pos = 0
    const bigStream = new ReadableStream<Uint8Array>({
      pull(c) {
        if (pos >= bigBytes.length) {
          c.close()
          return
        }
        c.enqueue(bigBytes.slice(pos, pos + 256))
        pos += 256
      },
    })
    const bigEvents: Array<{ type: string; delta?: string }> = []
    const t0 = performance.now()
    await consumeSseStream(bigStream, {
      onEvent(ev) {
        bigEvents.push(ev as { type: string; delta?: string })
      },
    })
    const elapsedMs = performance.now() - t0
    assert.equal(bigEvents.length, 2)
    assert.equal(bigEvents[0].delta, bigBody)
    assert.equal(bigEvents[1].type, 'RUN_FINISHED')
    assert.ok(elapsedMs < 1500, `Expected O(N) chunked SSE (<1500ms), took ${elapsedMs.toFixed(1)}ms`)
  })

  it('W13-S18-4: useTheme ignores stale loadInstalledThemes responses and preserves pending reloadId eviction across concurrent refreshes', async () => {
    storageMap.clear()
    headLinks.length = 0

    const req1 = deferred<Response>()
    const req2 = deferred<Response>()
    let reqCount = 0
    fetchHandler = (url) => {
      if (url.includes('/themes')) {
        reqCount += 1
        if (reqCount === 1) return req1.promise
        return req2.promise
      }
      return Promise.resolve(new Response('{}', { status: 200 }))
    }

    const theme = useTheme() // fires initial loadInstalledThemes -> req1
    const forest = {
      id: 'forest',
      name: 'Forest',
      description: 'New theme',
      author: 'test',
      version: '1.0.0',
      colorScheme: 'light' as const,
      order: 10,
      swatch: '#225522',
      builtin: false,
    }
    const p2 = theme.refreshThemes('forest') // -> req2
    req2.resolve(new Response(JSON.stringify({ items: [forest] }), { status: 200 }))
    await p2
    theme.setTheme('forest')
    assert.deepEqual(
      theme.installed.value.map((t) => t.id),
      ['forest'],
    )
    assert.equal(theme.preference.value, 'forest')
    assert.equal(headLinks.length, 1)

    // Stale req1 resolves later with empty list -> MUST be ignored
    req1.resolve(new Response(JSON.stringify({ items: [] }), { status: 200 }))
    await new Promise((r) => globalThis.setTimeout(r, 15))
    assert.deepEqual(
      theme.installed.value.map((t) => t.id),
      ['forest'],
    )
    assert.equal(theme.preference.value, 'forest')
    assert.equal(storageMap.get('bacmap-theme'), 'forest')
    assert.equal(headLinks.length, 1)

    // Concurrent refreshThemes('forest') + refreshThemes() retains pending 'forest' reload eviction
    const oldLink = headLinks[0]
    const req3 = deferred<Response>()
    const req4 = deferred<Response>()
    let c2 = 0
    fetchHandler = () => {
      c2 += 1
      return c2 === 1 ? req3.promise : req4.promise
    }
    const p3 = theme.refreshThemes('forest')
    const p4 = theme.refreshThemes()
    req4.resolve(new Response(JSON.stringify({ items: [forest] }), { status: 200 }))
    await p4
    req3.resolve(new Response(JSON.stringify({ items: [forest] }), { status: 200 }))
    await p3
    assert.equal(headLinks.length, 1)
    assert.notEqual(headLinks[0], oldLink)
  })

  it('W13-S18-5: fmtRelative caches Intl.RelativeTimeFormat, useEventFeed commits bySeq atomically, and useTaskEvents ignores primitive SSE frames', async () => {
    // 5A: Deterministic constructor count spy on Intl.RelativeTimeFormat
    rtfConstructorCount = 0
    const iso = new Date(Date.now() - 3600_000).toISOString()
    let lastOut = ''
    for (let i = 0; i < 2000; i += 1) {
      lastOut = fmtRelative(iso)
    }
    assert.ok(lastOut.length > 0 && lastOut !== '—')
    assert.ok(
      rtfConstructorCount <= 1,
      `Expected cached Intl.RelativeTimeFormat (<=1 construction across 2000 calls), got ${rtfConstructorCount}`,
    )

    // 5B: useEventFeed stages multi-page fetches and leaves bySeq untouched when page 2 fails
    let pageCalls = 0
    fetchHandler = async () => {
      pageCalls += 1
      if (pageCalls === 1) {
        return new Response(
          JSON.stringify({
            events: [
              { seq: 1, event_id: 'e1', type: 'task.state', occurred_at: '', actor: 'a', payload: {} },
              { seq: 2, event_id: 'e2', type: 'task.state', occurred_at: '', actor: 'a', payload: {} },
            ],
            last_seq: 2,
            max_seq: 3,
          }),
          { status: 200 },
        )
      }
      if (pageCalls === 2) {
        return new Response('Internal Server Error', { status: 500 })
      }
      return new Response(
        JSON.stringify({
          events: [
            { seq: 3, event_id: 'e3', type: 'task.state', occurred_at: '', actor: 'a', payload: {} },
          ],
          last_seq: 3,
          max_seq: 3,
        }),
        { status: 200 },
      )
    }
    const feed = useEventFeed({ taskId: 'task-atomic', pageLimit: 2 })
    await assert.rejects(() => feed.refresh())
    assert.equal(feed.events.value.length, 0)
    assert.equal(feed.cursor.value, 0)
    await feed.refresh()
    assert.deepEqual(
      feed.events.value.map((e) => e.seq),
      [3],
    )

    // 5C: useTaskEvents onState/onStep safely ignore "null" / primitive JSON SSE frames without throwing
    closeTaskEvents()
    esInstances.length = 0
    fetchHandler = async () =>
      new Response(JSON.stringify({ events: [], last_seq: 0, max_seq: 0 }), { status: 200 })
    const te = useTaskEvents()
    await te.ensureStream()
    assert.equal(esInstances.length, 1)
    assert.doesNotThrow(() => {
      esInstances[0].emitRaw('task.state', 'null')
      esInstances[0].emitRaw('task.state', '123')
      esInstances[0].emitRaw('task.state', '[]')
      esInstances[0].emitRaw('task.step', 'null')
      esInstances[0].emitRaw(
        'task.state',
        JSON.stringify({
          seq: 1,
          event_id: 'ev-ok',
          type: 'task.state',
          occurred_at: '2026-12-30T00:00:00Z',
          actor: 'engine',
          task_id: 'task-ok-1',
          payload: { state: 'running' },
        }),
      )
    })
    assert.equal(te.states['task-ok-1'], 'running')
    closeTaskEvents()
  })
})
