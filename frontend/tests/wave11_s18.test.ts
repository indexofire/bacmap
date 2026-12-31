import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import { performance } from 'node:perf_hooks'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

// ---- Shared test state & browser/API shims -----------------------------------

interface MockLink {
  rel: string
  href: string
  dataset: Record<string, string>
  listeners: Record<string, Array<() => void>>
  getAttribute: (name: string) => string | null
  addEventListener: (ev: string, cb: () => void) => void
  remove: () => void
}

interface ScheduledTimer {
  fn: () => Promise<void> | void
  ms: number
}

const headLinks: MockLink[] = []
const bootThemeLink: MockLink = {
  rel: 'stylesheet',
  href: 'http://localhost/api/v1/themes/ocean/theme.css',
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
headLinks.push(bootThemeLink)

const storageMap = new Map<string, string>([['bacmap-theme', 'ocean']])
const scheduledTimers = new Map<number, ScheduledTimer>()
let nextTimerId = 1
let createdEventSourceUrls: string[] = []

const pollingHarness = {
  mountedCbs: [] as Array<() => void>,
  unmountedCbs: [] as Array<() => void>,
  watchers: [] as Array<{ getter: () => boolean; cb: (val: boolean) => void; prev: boolean }>,
}

const apiState = {
  calls: [] as Array<{ fn: string; args: unknown[] }>,
  chatConfig: {
    enabled: true,
    mode: 'external' as const,
    default_backend: 'opencode',
    backends: [
      {
        id: 'opencode',
        name: 'OpenCode',
        kind: 'external' as const,
        protocol: 'acp',
        available: true,
        reason: '',
      },
    ],
    can_confirm_plans: true,
  },
  chatSessionResponse: {
    session: {
      session_id: 'sess-retired-builtin',
      owner_user_id: 'u1',
      title: 'Legacy Builtin Session',
      backend_id: 'builtin',
      linked_tasks: [] as string[],
      created_at: '2026-12-20T00:00:00Z',
      updated_at: '2026-12-20T00:00:00Z',
    },
    messages: [] as unknown[],
  },
  eventsPages: [] as Array<{ events: unknown[]; last_seq: unknown; max_seq: unknown }>,
  eventCallCount: 0,
  themeItems: [
    {
      id: 'ocean',
      name: 'Ocean',
      description: 'Third-party test theme',
      author: 'test',
      version: '1.0.0',
      colorScheme: 'light' as const,
      order: 10,
      swatch: '#0055aa',
      builtin: false,
    },
  ] as Array<Record<string, unknown>>,
}

class MockEventSource {
  static readonly CLOSED = 2
  url: string
  readyState = 1
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  constructor(url: string) {
    this.url = url
    createdEventSourceUrls.push(url)
  }
  addEventListener() {}
  close() {
    this.readyState = 2
  }
}

const g = globalThis as Record<string, unknown>
g.__W11_S18_API__ = apiState
g.__W11_S18_POLLING__ = pollingHarness
g.EventSource = MockEventSource
g.localStorage = {
  getItem: (k: string) => storageMap.get(k) ?? null,
  setItem: (k: string, v: string) => void storageMap.set(k, v),
  removeItem: (k: string) => void storageMap.delete(k),
}
g.window = {
  __BACMAP_MOUNT__: '',
  __BACMAP_ROUTER_BASE__: '/console/',
  location: { pathname: '/console/', search: '', origin: 'http://localhost', assign: () => {} },
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
  setTimeout: (fn: () => Promise<void> | void, ms: number) => {
    const id = nextTimerId++
    scheduledTimers.set(id, { fn, ms })
    return id
  },
  clearTimeout: (id: number) => {
    scheduledTimers.delete(id)
  },
}
g.document = {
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
}

const mockApiModule = `
const st = globalThis.__W11_S18_API__;
export class ApiError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}
export const csrfToken = () => '';
export const handleUnauthorized = () => {};
export const parseApiError = () => new ApiError(500, 'err', 'err');
export const readResponseBody = async () => null;
export const api = {
  chatConfig: async () => st.chatConfig,
  listChatSessions: async () => ({ items: [] }),
  getChatSession: async (id) => {
    st.calls.push({ fn: 'getChatSession', args: [id] });
    return st.chatSessionResponse;
  },
  createChatSession: async (payload) => {
    st.calls.push({ fn: 'createChatSession', args: [payload] });
    if (payload.backend_id && payload.backend_id !== 'opencode') {
      throw new ApiError(404, 'http_error', 'chat backend not available for this user');
    }
    return {
      session_id: 'sess-created-ok',
      owner_user_id: 'u1',
      title: '',
      backend_id: payload.backend_id || 'opencode',
      linked_tasks: [],
      created_at: '2026-12-29T00:00:00Z',
      updated_at: '2026-12-29T00:00:00Z',
    };
  },
  listEvents: async (params) => {
    st.calls.push({ fn: 'listEvents', args: [params] });
    const idx = st.eventCallCount++;
    return st.eventsPages[idx] ?? { events: [], last_seq: 0, max_seq: 0 };
  },
  listThemes: async () => ({ items: st.themeItems }),
  authStatus: async () => ({
    enabled: false,
    mode: 'disabled',
    authenticated: true,
    operator: 'local',
    login_url: '/login',
  }),
};
`

const mockPollingVueModule = `
const h = globalThis.__W11_S18_POLLING__;
export function ref(v) { return { value: v }; }
export function onMounted(cb) { h.mountedCbs.push(cb); }
export function onBeforeUnmount(cb) { h.unmountedCbs.push(cb); }
export function watch(getter, cb) { h.watchers.push({ getter, cb, prev: getter() }); }
`

const repoRoot = resolve(process.cwd())
const srcUrl = (rel: string) => pathToFileURL(resolve(repoRoot, 'frontend/src', rel)).href

registerHooks({
  resolve(specifier, context, nextResolve) {
    const parent = context.parentURL ?? ''
    if (specifier === '../api' && parent.includes('/frontend/src/')) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(mockApiModule) }
    }
    if (specifier === 'vue' && parent.endsWith('/composables/usePolling.ts')) {
      return {
        shortCircuit: true,
        url: 'data:text/javascript,' + encodeURIComponent(mockPollingVueModule),
      }
    }
    if (
      (specifier.startsWith('./') || specifier.startsWith('../')) &&
      parent.includes('/frontend/src/') &&
      !specifier.endsWith('.ts') &&
      !specifier.endsWith('.js')
    ) {
      return nextResolve(`${specifier}.ts`, context)
    }
    return nextResolve(specifier, context)
  },
})

const { useChat, pageContextFromRoute } = await import(srcUrl('composables/useChat.ts'))
const { useTaskEvents, STEP_ORDER, closeTaskEvents } = await import(
  srcUrl('composables/useTaskEvents.ts')
)
const { useEventFeed } = await import(srcUrl('composables/useEventFeed.ts'))
const { usePolling } = await import(srcUrl('composables/usePolling.ts'))
const { useTheme } = await import(srcUrl('composables/useTheme.ts'))
const { formatWireEvent } = await import(srcUrl('lib/events.ts'))
const { stepLabel } = await import(srcUrl('lib/format.ts'))
const { sortRows } = await import(srcUrl('lib/sortRows.ts'))
const { renderSafeMarkdown } = await import(srcUrl('lib/markdown.ts'))

describe('Wave 11 S18 regressions', () => {
  it('W11-S18-1A: useChat falls back to available backend on retired session selectSession/newSession and clears stale ID on empty backends', async () => {
    const chat = useChat()
    await chat.init(apiState.chatConfig)
    assert.equal(chat.selectedBackendId.value, 'opencode')

    // Selecting an older session whose backend ('builtin') is retired must NOT poison selectedBackendId
    const ok = await chat.selectSession('sess-retired-builtin')
    assert.equal(ok, true)
    assert.equal(chat.selectedBackendId.value, 'opencode')

    // Creating a new session succeeds using the healthy fallback backend
    assert.equal(chat.newSession(), true)
    assert.equal(chat.selectedBackendId.value, 'opencode')
    const createdId = await chat.ensureSession()
    assert.equal(createdId, 'sess-created-ok')
    assert.equal(chat.error.value, '')

    // Re-init with empty backends list clears stale selectedBackendId
    await chat.init({ ...apiState.chatConfig, backends: [] })
    assert.equal(chat.selectedBackendId.value, '')
    // Restore valid config for any subsequent tests
    await chat.init(apiState.chatConfig)
    assert.equal(chat.selectedBackendId.value, 'opencode')
  })

  it('W11-S18-1B: pageContextFromRoute excludes /isolates/species/:species and safely decodes malformed percent strings', () => {
    assert.equal(
      pageContextFromRoute({
        path: '/isolates/species/Salmonella_enterica',
        fullPath: '/isolates/species/Salmonella_enterica',
        meta: { title: '菌株' },
      }),
      null,
    )
    assert.equal(
      pageContextFromRoute({
        path: '/isolates/species',
        fullPath: '/isolates/species',
        meta: { title: '菌株' },
      }),
      null,
    )
    // Legitimate isolate IDs starting with 'species-' still match cleanly
    assert.deepEqual(
      pageContextFromRoute({
        path: '/isolates/species-01',
        fullPath: '/isolates/species-01',
        meta: { title: '菌株详情' },
      }),
      {
        route: '/isolates/species-01',
        entity_type: 'isolate',
        entity_id: 'species-01',
        title: '菌株详情',
      },
    )
    // Study package sub-route still resolves study entity_id
    assert.deepEqual(
      pageContextFromRoute({
        path: '/research/studies/ST-42/package',
        fullPath: '/research/studies/ST-42/package',
        meta: { title: 'Study 打包' },
      }),
      {
        route: '/research/studies/ST-42/package',
        entity_type: 'study',
        entity_id: 'ST-42',
        title: 'Study 打包',
      },
    )
    // Malformed percent-encoding does not throw URIError
    assert.deepEqual(
      pageContextFromRoute({
        path: '/samples/100%',
        fullPath: '/samples/100%',
        meta: { title: '测序数据详情' },
      }),
      {
        route: '/samples/100%',
        entity_type: 'sample',
        entity_id: '100%',
        title: '测序数据详情',
      },
    )
  })

  it('W11-S18-2A: useTaskEvents STEP_ORDER and format.ts STEP_LABELS cover all 18 backend step_watch.STEP_SPECS keys', () => {
    const stepWatchPy = readFileSync(
      resolve(repoRoot, 'src/bacmap/tasks/engine/step_watch.py'),
      'utf-8',
    )
    const backendSteps = [...stepWatchPy.matchAll(/^\s*\("([a-z0-9_]+)",\s*"([^"]+)",/gm)].map(
      (m) => m[1],
    )
    assert.equal(backendSteps.length, 18)

    const frontendSteps = STEP_ORDER.map(([k]) => k)
    assert.deepEqual(frontendSteps, backendSteps)

    const taskEvents = useTaskEvents()
    const panelSteps = ['victors', 'argannot', 'bacmet2', 'ncbi', 'megares', 'resfinder']
    taskEvents.ingest(
      panelSteps.map((step, i) => ({
        seq: 500 + i,
        event_id: `ev-p-${i}`,
        type: 'task.step',
        occurred_at: '2026-12-29T00:00:00Z',
        actor: 'step_watcher',
        task_id: 'task-all-panels',
        payload: { step, subject: 'SAM-01', result: { hits: i + 1 } },
      })),
    )
    const stored = taskEvents.stepsFor('task-all-panels').map((e) => e.step)
    assert.deepEqual(stored, panelSteps)

    for (const key of panelSteps) {
      assert.notEqual(stepLabel(key), key, `stepLabel(${key}) should return Chinese label`)
    }
  })

  it('W11-S18-2B: useTaskEvents.backfill/ensureStream and useEventFeed guard non-finite cursors and skip idle re-sorts', async () => {
    apiState.calls.length = 0
    apiState.eventCallCount = 0
    const fullPage = Array.from({ length: 200 }, (_, i) => ({
      seq: i + 1,
      event_id: `ev-${i}`,
      type: 'task.step',
      occurred_at: '2026-12-29T00:00:00Z',
      actor: 'step_watcher',
      task_id: 'task-safe-seq',
      payload: { step: 'species', subject: 'S1', result: {} },
    }))
    // Corrupt last_seq on page 1, then empty page 2
    apiState.eventsPages = [
      { events: fullPage, last_seq: 'corrupt', max_seq: 200 },
      { events: [], last_seq: 200, max_seq: 200 },
    ]
    const taskEvents = useTaskEvents()
    await taskEvents.backfill('task-safe-seq')
    const listCalls = apiState.calls.filter((c) => c.fn === 'listEvents')
    assert.equal(listCalls.length, 2)
    // Cursor advanced safely from item seq=200 instead of NaN
    assert.equal((listCalls[1].args[0] as { after?: number }).after, 200)

    // ensureStream coerces undefined/NaN max_seq to after=0
    createdEventSourceUrls = []
    apiState.eventCallCount = 0
    apiState.eventsPages = [{ events: [], last_seq: 0, max_seq: undefined }]
    await taskEvents.ensureStream()
    assert.equal(createdEventSourceUrls.length, 1)
    assert.equal(createdEventSourceUrls[0], '/api/v1/events/stream?after=0')
    closeTaskEvents()

    // useEventFeed: guards non-finite last_seq AND keeps events.value ref stable on empty polls
    apiState.eventCallCount = 0
    apiState.eventsPages = [
      {
        events: [
          { seq: 10, event_id: 'e10', type: 'task.state', occurred_at: '2026-12-29T00:00:00Z', actor: 'a', payload: {} },
          { seq: 11, event_id: 'e11', type: 'task.state', occurred_at: '2026-12-29T00:00:01Z', actor: 'a', payload: {} },
        ],
        last_seq: 'bad-seq',
        max_seq: 11,
      },
      { events: [], last_seq: 11, max_seq: 11 },
    ]
    const feed = useEventFeed({ taskId: 'task-feed-guard', pageLimit: 200 })
    const first = await feed.refresh()
    assert.equal(first.length, 2)
    assert.equal(feed.cursor.value, 11)
    const refAfterFirst = feed.events.value

    const second = await feed.refresh()
    assert.equal(second.length, 0)
    assert.equal(feed.events.value, refAfterFirst)
  })

  it('W11-S18-3: events.ts links imports to /imports, reads StepWatcher payload.subject, fixes red unblocked QC copy, and encodes IDs', () => {
    const importEv = formatWireEvent({
      seq: 1,
      event_id: 'e1',
      type: 'import.uploaded',
      occurred_at: '2026-12-29T00:00:00Z',
      actor: 'alice',
      task_id: null,
      plan_id: null,
      payload: { filename: 'wetlab.xlsx', rows: 8 },
    })
    assert.equal(importEv.to, '/imports')

    const wetlabEv = formatWireEvent({
      seq: 2,
      event_id: 'e2',
      type: 'wetlab.proposed',
      occurred_at: '2026-12-29T00:00:00Z',
      actor: 'alice',
      task_id: null,
      plan_id: null,
      payload: { rows: 3 },
    })
    assert.equal(wetlabEv.to, '/imports')

    const stepEv = formatWireEvent({
      seq: 3,
      event_id: 'e3',
      type: 'task.step',
      occurred_at: '2026-12-29T00:00:00Z',
      actor: 'step_watcher',
      task_id: 'task/with space',
      plan_id: null,
      payload: { step: 'resfinder', subject: 'SAM-REAL-01', result: { hits: 2 } },
    })
    assert.ok(stepEv.meta.includes('SAM-REAL-01'))
    assert.equal(stepEv.to, '/tasks/task%2Fwith%20space')
    assert.ok(stepEv.summary.includes('ResFinder'))

    const qcUnblocked = formatWireEvent({
      seq: 4,
      event_id: 'e4',
      type: 'genome.qc_alert',
      occurred_at: '2026-12-29T00:00:00Z',
      actor: 'checkm2_qc',
      task_id: 't-qc',
      plan_id: null,
      payload: { sample_id: 'SAM-QC-01', status: 'red', blocked: false, reasons: [] },
    })
    assert.equal(qcUnblocked.badge, '质控未通过')
    assert.equal(qcUnblocked.summary, 'SAM-QC-01 未通过 CheckM2 质控')
    assert.ok(!qcUnblocked.summary.includes('已阻止后续分析'))

    const qcBlocked = formatWireEvent({
      seq: 5,
      event_id: 'e5',
      type: 'genome.qc_alert',
      occurred_at: '2026-12-29T00:00:00Z',
      actor: 'checkm2_qc',
      task_id: 't-qc',
      plan_id: null,
      payload: { sample_id: 'SAM-QC-02', status: 'red', blocked: true, reasons: [] },
    })
    assert.equal(qcBlocked.badge, '红灯阻断')
    assert.equal(qcBlocked.summary, 'SAM-QC-02 未通过 CheckM2 质控，已阻止后续分析')
  })

  it('W11-S18-4: sortRows uses cached Intl.Collator with identical order and fast 5k-row throughput', () => {
    const rows = Array.from({ length: 5000 }, (_, i) => ({
      id: `SAM-${String((i * 7919) % 5000).padStart(4, '0')}`,
      species: i % 3 === 0 ? '沙门氏菌' : i % 3 === 1 ? '大肠埃希菌' : '肺炎克雷伯菌',
      score: i % 11 === 0 ? null : i % 50,
    }))
    const t0 = performance.now()
    const sorted = sortRows(rows, 'species', 'asc', 'id')
    const elapsedMs = performance.now() - t0
    assert.equal(sorted.length, 5000)
    // Verify missing values stay last regardless of sort order
    const byScoreDesc = sortRows(rows.slice(0, 100), 'score', 'desc', 'id')
    assert.equal(byScoreDesc[byScoreDesc.length - 1].score, null)
    assert.ok(elapsedMs < 100, `Expected fast cached collator sort (<100ms), took ${elapsedMs.toFixed(1)}ms`)
  })

  it('W11-S18-5: usePolling avoids duplicate timers, stops idle wakeups, and cleans up on unmount', async () => {
    scheduledTimers.clear()
    pollingHarness.mountedCbs.length = 0
    pollingHarness.unmountedCbs.length = 0
    pollingHarness.watchers.length = 0

    let isActive = false
    let ticks = 0
    usePolling(() => {
      ticks += 1
    }, 2000, () => isActive)

    const flushWatchers = () => {
      for (const w of pollingHarness.watchers) {
        const cur = w.getter()
        if (cur !== w.prev) {
          w.prev = cur
          w.cb(cur)
        }
      }
    }

    // Active flips before onMounted: must NOT schedule prematurely or create duplicates on mount
    isActive = true
    flushWatchers()
    assert.equal(scheduledTimers.size, 0)

    for (const cb of pollingHarness.mountedCbs) cb()
    assert.equal(scheduledTimers.size, 1)

    // Execute one tick while active -> invokes fn() and reschedules exactly 1 timer
    const [[id1, entry1]] = [...scheduledTimers.entries()]
    scheduledTimers.delete(id1)
    await entry1.fn()
    assert.equal(ticks, 1)
    assert.equal(scheduledTimers.size, 1)

    // Deactivate -> clears pending timer immediately (zero idle wakeups)
    isActive = false
    flushWatchers()
    assert.equal(scheduledTimers.size, 0)

    // Reactivate -> schedules 1 timer again; unmount clears it cleanly
    isActive = true
    flushWatchers()
    assert.equal(scheduledTimers.size, 1)
    for (const cb of pollingHarness.unmountedCbs) cb()
    assert.equal(scheduledTimers.size, 0)
  })

  it('Minor 1: markdown.ts renderTable trims indented and trailing-space table rows without ghost columns', () => {
    const md = ['  | Sample | ST |  ', '  | --- | --- |  ', '  | S1 | 11 |  '].join('\n')
    const html = renderSafeMarkdown(md)
    assert.equal(
      html,
      '<div class="md-table-wrap"><table><thead><tr><th>Sample</th><th>ST</th></tr></thead><tbody><tr><td>S1</td><td>11</td></tr></tbody></table></div>',
    )
  })

  it('Minor 2: useTheme adopts preloaded theme-init.js <link> without duplicating and evicts it cleanly on delete', async () => {
    const theme = useTheme()
    // Must adopt existing bootThemeLink instead of injecting a second stylesheet
    assert.equal(headLinks.length, 1)
    assert.equal(headLinks[0], bootThemeLink)
    assert.equal(bootThemeLink.dataset.themeCss, 'ocean')

    // Deleting the third-party theme must remove the adopted bootThemeLink from document.head
    apiState.themeItems = []
    await theme.refreshThemes('ocean')
    assert.equal(headLinks.length, 0)
  })

  it('Minor 3: styles/app.css .btn--danger:hover uses var(--on-accent) for dark-mode WCAG contrast', () => {
    const appCss = readFileSync(resolve(repoRoot, 'frontend/src/styles/app.css'), 'utf-8')
    const match = appCss.match(/\.btn--danger:hover\s*\{[^}]*\}/)
    assert.ok(match, 'expected .btn--danger:hover rule in app.css')
    assert.ok(match[0].includes('color: var(--on-accent);'), match[0])
    assert.ok(!match[0].includes('#fffaf3'), match[0])
  })
})
