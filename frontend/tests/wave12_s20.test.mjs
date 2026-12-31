import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import test from 'node:test'

const hasFrontendSubdir = fs.existsSync(path.resolve(process.cwd(), 'frontend/package.json'))
const frontendRoot = hasFrontendSubdir
  ? path.resolve(process.cwd(), 'frontend')
  : path.resolve(process.cwd())
const srcPath = (...parts) =>
  hasFrontendSubdir
    ? path.resolve(process.cwd(), 'frontend/src', ...parts)
    : path.resolve(process.cwd(), 'src', ...parts)
const viewPath = (name) => srcPath('views', name)

const require = createRequire(path.join(frontendRoot, 'package.json'))
const sfc = require('@vue/compiler-sfc')
const ts = require('typescript')
const vue = require('vue')
const { renderToString } = require('@vue/server-renderer')

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function flushMicrotasks(rounds = 6) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve()
  }
}

function parseSfc(viewFile) {
  const fullPath = viewPath(viewFile)
  const source = fs.readFileSync(fullPath, 'utf8')
  return { fullPath, ...sfc.parse(source, { filename: fullPath }) }
}

function stripImportsAndTranspile(scriptContent) {
  const stripped = scriptContent
    .replace(/import\s+type\s*\{[\s\S]*?\}\s*from\s*['"][^'"]+['"]\s*;?/g, '')
    .replace(/import\s*\{[\s\S]*?\}\s*from\s*['"][^'"]+['"]\s*;?/g, '')
    .replace(/^import\s+.*$/gm, '')
  return ts.transpileModule(stripped, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText
}

function loadTsHelper(relPath, injectedDeps, exportName) {
  const fullPath = srcPath(relPath)
  const src = fs.readFileSync(fullPath, 'utf8')
  const js = stripImportsAndTranspile(src)
    .replace(/\bexport\s+(?=(?:async\s+)?function|const|let|var|class)/g, '')
    .replace(/^export\s*\{[^}]*\}\s*;?/gm, '')
  return new Function(...Object.keys(injectedDeps), `${js}\nreturn ${exportName}`)(
    ...Object.values(injectedDeps),
  )
}

function useLatestRequest() {
  let current = 0
  return {
    next() {
      current += 1
      return current
    },
    isCurrent(token) {
      return token === current
    },
    invalidate() {
      current += 1
    },
  }
}

function makeRealUseEventFeed(mockApi) {
  return loadTsHelper(
    'composables/useEventFeed.ts',
    { computed: vue.computed, ref: vue.ref, api: mockApi, useLatestRequest },
    'useEventFeed',
  )
}

function makeRealFindRun(mockApi) {
  return loadTsHelper('lib/runs.ts', { api: mockApi }, 'findRun')
}

function makeRealWaitForTask(mockApi) {
  return loadTsHelper('lib/tasks.ts', { api: mockApi }, 'waitForTask')
}

const queryHelpers = {
  firstQuery: (v) => (Array.isArray(v) ? String(v[0] ?? '') : v == null ? '' : String(v)),
  intQuery: (v, fallback, min = 0) => {
    const raw = Array.isArray(v) ? v[0] : v
    const n = Number(raw)
    return Number.isFinite(n) && n >= min ? Math.floor(n) : fallback
  },
  queryRecordFromRoute: (query, keys) => {
    const out = {}
    for (const k of keys) {
      const v = Array.isArray(query[k]) ? query[k][0] : query[k]
      if (v != null && v !== '') out[k] = String(v)
    }
    return out
  },
  sameStringRecord: (a, b) => {
    const ka = Object.keys(a)
    const kb = Object.keys(b)
    if (ka.length !== kb.length) return false
    return ka.every((k) => a[k] === b[k])
  },
}

function useTableSort(_key, defaultSort, defaultOrder = 'asc') {
  const sort = vue.ref(defaultSort)
  const order = vue.ref(defaultOrder)
  return {
    sort,
    order,
    changeSort: (k) => {
      if (sort.value === k) order.value = order.value === 'asc' ? 'desc' : 'asc'
      else {
        sort.value = k
        order.value = 'asc'
      }
    },
    ariaSort: () => 'none',
    sortArrow: () => '',
  }
}

// =============================================================================
// W12-S20-1: TaskDetailView cancels findRun + useEventFeed on unmount, gates
//            loadRun on data.read_all, and gates controls on task.control
// =============================================================================
test('W12-S20-1: TaskDetailView stops findRun & useEventFeed on unmount, skips /runs without data.read_all, and gates controls on task.control', async () => {
  const { fullPath, descriptor } = parseSfc('TaskDetailView.vue')
  const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

  function createTaskVm({ perms, mockApi }) {
    let unmountHook = null
    const toasts = []
    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref',
      'useRoute', 'api',
      'fmtDuration', 'fmtTime', 'jsonText', 'runDuration', 'shortId', 'stepLabel', 'submitterShort', 'taskTypeIcon', 'taskTypeLabel',
      'failureReason', 'usePolling', 'useTaskEvents', 'useEventFeed', 'findRun',
      'useToast', 'useBreadcrumbs', 'useAuth', 'useLatestRequest',
      `${js}\nreturn { load, task, run, canApprove, canControl, canReadRuns, pauseTask, resumeTask, cancelTask, confirmCancelTask, actionError }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref,
      () => ({ params: { id: 'task-1' } }),
      mockApi,
      () => '', () => '', (v) => JSON.stringify(v), () => '', (s) => s, (s) => s, (s) => s, () => '', (s) => s,
      () => '', () => ({ busy: vue.ref(false) }), () => ({ ingest: () => {}, stepsFor: () => [] }),
      makeRealUseEventFeed(mockApi), makeRealFindRun(mockApi),
      () => ({ ok: (m) => toasts.push(m), err: (m) => toasts.push(m), info: (m) => toasts.push(m) }),
      () => ({ set: () => {} }),
      () => ({ hasPermission: (p) => perms.has(p) }),
      useLatestRequest,
    )
    return { vm, unmount: () => unmountHook?.(), toasts }
  }

  // A. Unmounting stops useEventFeed multi-page pagination after page 1
  {
    const eventsPage1 = deferred()
    let eventsCalls = 0
    const mockApi = {
      getTask: async (id) => ({
        task_id: id, task_type: 'analyze', state: 'running', submitted_by: 'alice',
        created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:00:01Z',
      }),
      listEvents: async () => {
        eventsCalls += 1
        if (eventsCalls === 1) return eventsPage1.promise
        return { events: [], last_seq: 200 }
      },
      runsPage: async () => ({ items: [], total: 0 }),
      taskBaselineCandidate: async () => null,
    }
    const { vm, unmount } = createTaskVm({ perms: new Set(['data.read']), mockApi })
    const p = vm.load()
    assert.equal(eventsCalls, 1)
    unmount()
    eventsPage1.resolve({
      events: Array.from({ length: 200 }, (_, i) => ({
        seq: i + 1, event_id: `e-${i + 1}`, type: 'task.step', occurred_at: '2026-12-30T00:00:00Z',
        actor: 'sys', task_id: 'task-1', payload: {},
      })),
      last_seq: 200,
    })
    await p
    assert.equal(eventsCalls, 1, 'useEventFeed must stop after unmount without fetching page 2')
  }

  // B. Role.USER without data.read_all makes 0 runsPage calls on terminal task
  {
    let runsCalls = 0
    const mockApi = {
      getTask: async (id) => ({
        task_id: id, task_type: 'analyze', state: 'failed', submitted_by: 'user1',
        created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:01:00Z', message: 'err',
      }),
      listEvents: async () => ({ events: [], last_seq: 0 }),
      runsPage: async () => {
        runsCalls += 1
        return { items: [], total: 0 }
      },
      taskBaselineCandidate: async () => null,
    }
    const { vm } = createTaskVm({ perms: new Set(['data.read']), mockApi })
    await vm.load()
    assert.equal(runsCalls, 0, 'Role.USER without data.read_all must not scan /runs')
  }

  // C. Admin/analyst with data.read_all stops findRun immediately on unmount
  {
    const runsPage1 = deferred()
    let runsCalls = 0
    const mockApi = {
      getTask: async (id) => ({
        task_id: id, task_type: 'analyze', state: 'failed', submitted_by: 'admin',
        created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:01:00Z', message: 'err',
      }),
      listEvents: async () => ({ events: [], last_seq: 0 }),
      runsPage: async (offset) => {
        runsCalls += 1
        if (runsCalls === 1) return runsPage1.promise
        return { items: [], total: 600, offset, limit: 200 }
      },
      taskBaselineCandidate: async () => null,
    }
    const { vm, unmount } = createTaskVm({ perms: new Set(['data.read_all']), mockApi })
    const p = vm.load()
    await flushMicrotasks()
    assert.equal(runsCalls, 1)
    unmount()
    runsPage1.resolve({
      items: Array.from({ length: 200 }, (_, i) => ({
        run_id: `r-${i}`, task_id: 'other', strain_ids: [], workflow: 'analyze', started_at: '2026-12-30T00:00:00Z',
      })),
      total: 600, offset: 0, limit: 200,
    })
    await p
    assert.equal(runsCalls, 1, 'findRun must stop scanning after unmount')
  }

  // D. Control handlers and template hide/block actions when task.control is missing
  {
    let pauseCalls = 0
    const mockApi = {
      getTask: async (id) => ({
        task_id: id, task_type: 'analyze', state: 'running', submitted_by: 'alice',
        created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:00:01Z',
      }),
      listEvents: async () => ({ events: [], last_seq: 0 }),
      runsPage: async () => ({ items: [], total: 0 }),
      pauseTask: async () => { pauseCalls += 1; return {} },
      taskBaselineCandidate: async () => null,
    }
    const { vm } = createTaskVm({ perms: new Set(['data.read']), mockApi })
    await vm.load()
    assert.equal(vm.canControl.value, false)
    await vm.pauseTask()
    assert.equal(pauseCalls, 0)
    assert.ok(vm.actionError.value.includes('无权'))

    const compiled = sfc.compileTemplate({
      source: descriptor.template.content,
      filename: fullPath,
      id: 'task-detail-ctrl-green',
      compilerOptions: { mode: 'function', isTS: true, expressionPlugins: ['typescript'] },
    })
    assert.equal(compiled.errors.length, 0)
    const renderFn = new Function('Vue', ts.transpileModule(compiled.code, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText)(vue)
    const Stub = { inheritAttrs: false, template: '<span />' }
    const renderTaskHtml = async (canControlVal) =>
      renderToString(vue.createSSRApp({
        components: { ConfirmDialog: Stub, CopyButton: Stub, CurateCandidatePanel: Stub, Icon: Stub, StatusBadge: Stub, TaskProgressSteps: Stub, RouterLink: { template: '<a><slot /></a>' } },
        setup() {
          return {
            id: 't1', loading: false, error: '', active: true, canApprove: false, canControl: canControlVal, submitting: false,
            actionError: '', pendingConfirm: '', showFailCallout: false, failEmpty: false, failMissing: false,
            failReason: '', gateContext: null, sampleGates: [], singleGate: false, messageText: '',
            baselineCandidate: null, planRef: null, run: null, submitterActor: 'alice',
            taskEvents: { stepsFor: () => [] }, visibleEvents: [], eventTotal: 0, hasMoreOlder: false, eventError: '',
            task: { task_id: 't1', task_type: 'analyze', state: 'running', submitted_by: 'alice', created_at: '2026-12-30T00:00:00Z', updated_at: '2026-12-30T00:00:00Z' },
            taskTypeLabel: (t) => t, taskTypeIcon: () => 'dna', shortId: (s) => s, submitterShort: (s) => s,
            stepLabel: (s) => s, fmtDuration: () => '1s', fmtTime: (t) => t, durationText: () => '1s',
            eventLabels: {}, eventTone: () => '', eventDetail: () => '',
            load: () => {}, loadOlder: () => {}, approve: () => {}, cancelTask: () => {}, pauseTask: () => {}, resumeTask: () => {},
            confirmCancelTask: () => {}, submitApproval: () => {},
          }
        },
        render: renderFn,
      }))
    const htmlNoCtrl = await renderTaskHtml(false)
    assert.equal(htmlNoCtrl.includes('运行操作'), false)
    assert.equal(htmlNoCtrl.includes('暂停任务'), false)
    assert.equal(htmlNoCtrl.includes('取消任务'), false)
    const htmlWithCtrl = await renderTaskHtml(true)
    assert.equal(htmlWithCtrl.includes('运行操作'), true)
    assert.equal(htmlWithCtrl.includes('暂停任务'), true)
    assert.equal(htmlWithCtrl.includes('取消任务'), true)
  }
})

// =============================================================================
// W12-S20-2: PlanDetailView resets review/reject state across ?version= changes
//            and cleans up useEventFeed & rAF on unmount
// =============================================================================
test('W12-S20-2: PlanDetailView resets review/reject state on version change and cancels useEventFeed on unmount', async () => {
  const { descriptor } = parseSfc('PlanDetailView.vue')
  const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

  const currentRoute = vue.reactive({ params: { id: 'plan-abc' }, query: { version: '1' } })
  const eventsPage1 = deferred()
  let eventsCalls = 0
  let unmountHook = null
  let cancelledRafId = null

  const mockApi = {
    getPlan: async (id, ver) => ({
      plan_id: id,
      version: ver ?? 1,
      plan_hash: ver === 2 ? 'hash_v2_deadbeef9999' : 'hash_v1_cafebabe1111',
      state: 'awaiting_confirmation',
      created_by: 'agent',
      created_at: '2026-12-30T00:00:00Z',
      updated_at: '2026-12-30T00:00:00Z',
      rationale: `Plan v${ver}`,
      tasks: [{ task_type: 'analyze', samples: ver === 2 ? ['S2'] : ['S1'] }],
      inputs: {},
      task_ids: [],
    }),
    listEvents: async ({ after = 0 } = {}) => {
      eventsCalls += 1
      if (eventsCalls === 3) return eventsPage1.promise
      return { events: [], last_seq: after }
    },
    confirmPlan: async () => ({}),
    rejectPlan: async () => ({}),
  }

  const factory = new Function(
    'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
    'useRoute', 'api', 'fmtTime', 'jsonText', 'shortId', 'planIntent',
    'useToast', 'useBreadcrumbs', 'useAuth', 'useEventFeed', 'useLatestRequest',
    'requestAnimationFrame', 'cancelAnimationFrame',
    `${js}\nreturn { load, openReject, plan, reviewed, rejectOpen, rejectReason, actionError }`,
  )

  const vm = factory(
    vue.computed,
    (fn) => { unmountHook = fn },
    () => {},
    vue.ref,
    vue.watch,
    () => currentRoute,
    mockApi,
    (t) => t, (v) => JSON.stringify(v), (s) => s, () => '分析',
    () => ({ ok: () => {}, err: () => {}, info: () => {} }),
    () => ({ set: () => {} }),
    () => ({ auth: vue.ref({ username: 'admin' }), hasPermission: () => true }),
    makeRealUseEventFeed(mockApi),
    useLatestRequest,
    () => 42,
    (id) => { cancelledRafId = id },
  )

  assert.equal(typeof unmountHook, 'function', 'PlanDetailView must register onBeforeUnmount')

  await vm.load()
  assert.equal(vm.plan.value.version, 1)
  vm.reviewed.value = true
  vm.openReject()
  vm.rejectReason.value = 'v1 issue'
  vm.actionError.value = 'v1 error'

  // Switch ?version=1 -> ?version=2 on the same route instance
  currentRoute.query = { version: '2' }
  await vue.nextTick()
  await flushMicrotasks()

  assert.equal(vm.plan.value.version, 2)
  assert.equal(vm.reviewed.value, false, 'reviewed must reset when switching plan version')
  assert.equal(vm.rejectOpen.value, false, 'rejectOpen must close when switching plan version')
  assert.equal(vm.rejectReason.value, '', 'rejectReason must reset when switching plan version')
  assert.equal(vm.actionError.value, '', 'actionError must reset when switching plan version')
  assert.equal(cancelledRafId, 42, 'pending reject focus rAF must be cancelled')

  // Unmount mid-event-feed pagination -> must stop after page 1
  const loadP = vm.load()
  assert.equal(eventsCalls, 3)
  unmountHook()
  eventsPage1.resolve({
    events: Array.from({ length: 200 }, (_, i) => ({
      seq: i + 1, event_id: `pe-${i}`, type: 'plan.created', occurred_at: '2026-12-30T00:00:00Z', actor: 'agent', payload: {},
    })),
    last_seq: 200,
  })
  await loadP
  assert.equal(eventsCalls, 3, 'useEventFeed must not fetch page 2 after PlanDetailView unmounts')
})

// =============================================================================
// W12-S20-3: IsolatesView, IsolateDetailView, SpecimenDetailView cancel
//            waitForTask on unmount, prevent post-unmount router mutation,
//            guard detail loads, and reject non-numeric passage
// =============================================================================
test('W12-S20-3: IsolatesView, IsolateDetailView, SpecimenDetailView cancel waitForTask and prevent post-unmount navigation/clobbering', async () => {
  // 1) IsolatesView
  {
    const { descriptor } = parseSfc('IsolatesView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

    let unmountHook = null
    let taskPollCount = 0
    let isolatesPageCalls = 0
    let createCalls = 0
    const replaces = []
    const currentRoute = vue.reactive({ path: '/isolates', params: {}, query: { offset: '100' } })
    const poll1 = deferred()

    const mockApi = {
      createIsolate: async () => {
        createCalls += 1
        return { task_id: 'rec-iso-1' }
      },
      getTask: async () => {
        taskPollCount += 1
        if (taskPollCount === 1) return poll1.promise
        return { task_id: 'rec-iso-1', state: 'succeeded' }
      },
      isolatesPage: async () => {
        isolatesPageCalls += 1
        return { items: [], total: 10, offset: 100, limit: 50 }
      },
    }
    const fastWait = (taskId, opts = {}) =>
      makeRealWaitForTask(mockApi)(taskId, { ...opts, sleep: () => Promise.resolve(), attempts: 10 })

    const factory = new Function(
      'computed', 'nextTick', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'useTableSort', 'useAuth', 'useBreadcrumbs',
      'displaySpecies', 'waitForTask',
      'firstQuery', 'intQuery', 'queryRecordFromRoute', 'sameStringRecord', 'useLatestRequest',
      `${js}\nreturn { newIsolate, createIsolate, error }`,
    )
    const vm = factory(
      vue.computed, vue.nextTick, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => currentRoute,
      () => ({ replace: (loc) => { replaces.push(loc); currentRoute.query = { ...loc.query } }, push: () => {} }),
      mockApi,
      useTableSort,
      () => ({ auth: vue.ref({ mode: 'accounts', role: 'admin' }), hasPermission: () => true }),
      () => ({ set: () => {} }),
      (s) => s,
      fastWait,
      queryHelpers.firstQuery, queryHelpers.intQuery, queryHelpers.queryRecordFromRoute, queryHelpers.sameStringRecord, useLatestRequest,
    )

    // Non-numeric passage is rejected before API call
    vm.newIsolate.value = { isolate_id: 'ISO-9', specimen_id: 'SP-1', lineage_id: '', passage: 'P3' }
    await vm.createIsolate()
    assert.equal(createCalls, 0)
    assert.ok(vm.error.value.includes('传代'))

    // Valid integer passage -> unmount mid-waitForTask -> stops polling & never calls load/router.replace
    vm.newIsolate.value = { isolate_id: 'ISO-9', specimen_id: 'SP-1', lineage_id: '', passage: '3' }
    const p = vm.createIsolate()
    await flushMicrotasks()
    assert.equal(createCalls, 1)
    assert.equal(taskPollCount, 1)

    unmountHook()
    currentRoute.path = '/tasks'
    currentRoute.query = { state: 'running' }

    poll1.resolve({ task_id: 'rec-iso-1', state: 'running' })
    await p

    assert.equal(taskPollCount, 1, 'waitForTask must stop polling immediately on unmount')
    assert.equal(isolatesPageCalls, 0, 'unmounted IsolatesView must not reload isolatesPage')
    assert.equal(replaces.length, 0, 'unmounted IsolatesView must not call router.replace')
    assert.deepEqual(currentRoute.query, { state: 'running' })
  }

  // 2) IsolateDetailView
  {
    const { descriptor } = parseSfc('IsolateDetailView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

    let unmountHook = null
    let taskPollCount = 0
    const pushes = []
    const poll1 = deferred()
    const delDef = deferred()
    const slowGet = deferred()
    let getCalls = 0

    const mockApi = {
      getIsolate: () => {
        getCalls += 1
        if (getCalls === 1) return slowGet.promise
        return Promise.resolve({ isolate: { isolate_id: 'ISO-1', species: 'fresh' }, specimen: null, libraries: [], lab_results: [], metadata: {} })
      },
      saveIsolateMetadata: async () => ({ task_id: 't-meta-1' }),
      getTask: async () => {
        taskPollCount += 1
        if (taskPollCount === 1) return poll1.promise
        return { task_id: 't-meta-1', state: 'succeeded' }
      },
      deleteIsolate: () => delDef.promise,
    }
    const fastWait = (taskId, opts = {}) =>
      makeRealWaitForTask(mockApi)(taskId, { ...opts, sleep: () => Promise.resolve(), attempts: 10 })

    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref',
      'useRoute', 'useRouter', 'useBreadcrumbs', 'api', 'waitForTask',
      'displaySpecies', 'METADATA_FIELDS', 'metadataLabel', 'useAuth', 'useLatestRequest',
      `${js}\nreturn { load, data, saveMetadata, remove, runConfirm }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref,
      () => ({ params: { id: 'ISO-1' } }),
      () => ({ push: async (p) => { pushes.push(p) } }),
      () => ({ set: () => {} }),
      mockApi,
      fastWait,
      (s) => s, new Set(), (k) => k,
      () => ({ auth: vue.ref({ mode: 'accounts', role: 'admin' }), hasPermission: () => true }),
      useLatestRequest,
    )

    // Overlapping load() rejects stale earlier detail
    const staleLoadP = vm.load()
    await vm.load()
    assert.equal(vm.data.value.isolate.species, 'fresh')
    slowGet.resolve({ isolate: { isolate_id: 'ISO-1', species: 'stale' }, specimen: null, libraries: [], lab_results: [], metadata: {} })
    await staleLoadP
    assert.equal(vm.data.value.isolate.species, 'fresh')

    // Unmount cancels waitForTask and prevents post-unmount router.push
    const saveP = vm.saveMetadata()
    vm.remove()
    const delP = vm.runConfirm()
    await flushMicrotasks()
    unmountHook()

    poll1.resolve({ task_id: 't-meta-1', state: 'running' })
    delDef.resolve({})
    await Promise.all([saveP, delP])

    assert.equal(taskPollCount, 1)
    assert.equal(pushes.length, 0)
  }

  // 3) SpecimenDetailView
  {
    const { descriptor } = parseSfc('SpecimenDetailView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

    let unmountHook = null
    let taskPollCount = 0
    const pushes = []
    const poll1 = deferred()
    const delDef = deferred()
    const slowGet = deferred()
    let getCalls = 0

    const mockApi = {
      getSpecimen: () => {
        getCalls += 1
        if (getCalls === 1) return slowGet.promise
        return Promise.resolve({ specimen: { specimen_id: 'SP-1', origin: 'fresh' }, isolates: [], libraries: [], lab_results: [], metadata: {} })
      },
      saveSpecimenMetadata: async () => ({ task_id: 't-sp-1' }),
      getTask: async () => {
        taskPollCount += 1
        if (taskPollCount === 1) return poll1.promise
        return { task_id: 't-sp-1', state: 'succeeded' }
      },
      deleteSpecimen: () => delDef.promise,
    }
    const fastWait = (taskId, opts = {}) =>
      makeRealWaitForTask(mockApi)(taskId, { ...opts, sleep: () => Promise.resolve(), attempts: 10 })

    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref',
      'useRoute', 'useRouter', 'api', 'waitForTask', 'useBreadcrumbs', 'useAuth', 'useLatestRequest',
      `${js}\nreturn { load, data, saveMetadata, remove, runConfirm }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref,
      () => ({ params: { id: 'SP-1' } }),
      () => ({ push: async (p) => { pushes.push(p) } }),
      mockApi,
      fastWait,
      () => ({ set: () => {} }),
      () => ({ auth: vue.ref({ mode: 'accounts', role: 'admin' }), hasPermission: () => true }),
      useLatestRequest,
    )

    const staleLoadP = vm.load()
    await vm.load()
    assert.equal(vm.data.value.specimen.origin, 'fresh')
    slowGet.resolve({ specimen: { specimen_id: 'SP-1', origin: 'stale' }, isolates: [], libraries: [], lab_results: [], metadata: {} })
    await staleLoadP
    assert.equal(vm.data.value.specimen.origin, 'fresh')

    const saveP = vm.saveMetadata()
    vm.remove(false)
    const delP = vm.runConfirm()
    await flushMicrotasks()
    unmountHook()

    poll1.resolve({ task_id: 't-sp-1', state: 'running' })
    delDef.resolve({})
    await Promise.all([saveP, delP])

    assert.equal(taskPollCount, 1)
    assert.equal(pushes.length, 0)
  }
})

// =============================================================================
// W12-S20-4: AdminUsersView preserves one-time API token on list refresh error
//            and guards load() + unmount + concurrent per-user mutations
// =============================================================================
test('W12-S20-4: AdminUsersView displays one-time API token even if list refresh fails and ignores stale load()', async () => {
  const { descriptor } = parseSfc('AdminUsersView.vue')
  const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

  const slowList = deferred()
  const slowRole = deferred()
  let listCalls = 0
  let roleCalls = 0
  let unmountHook = null

  const mockApi = {
    listUsers: () => {
      listCalls += 1
      if (listCalls === 1) return slowList.promise
      return Promise.resolve([{ user_id: 'u2', username: 'fresh', role: 'admin', disabled: false, created_at: '2026-12-30' }])
    },
    createUserToken: async () => ({ token: 'bm_ONCE_ONLY_SECRET_TOKEN_XYZ', warning: 'shown once' }),
    listUserTokens: async () => {
      throw new Error('502 transient gateway error')
    },
    setUserRole: () => {
      roleCalls += 1
      return slowRole.promise
    },
  }

  const factory = new Function(
    'computed', 'nextTick', 'onBeforeUnmount', 'onMounted', 'ref',
    'api', 'useTableSort', 'sortRows', 'useAuth', 'useLatestRequest',
    `${js}\nreturn { load, rows, selected, tokenName, newToken, error, createToken, changeRole }`,
  )
  const vm = factory(
    vue.computed, vue.nextTick, (fn) => { unmountHook = fn }, () => {}, vue.ref,
    mockApi, useTableSort, (r) => r,
    () => ({ auth: vue.ref({ mode: 'accounts' }) }),
    useLatestRequest,
  )

  assert.equal(typeof unmountHook, 'function')

  // One-time secret must still be displayed when listUserTokens fails
  const targetUser = { user_id: 'u1', username: 'alice', role: 'analyst', disabled: false, created_at: '2026-12-01' }
  vm.selected.value = targetUser
  vm.tokenName.value = 'ci-runner'
  await vm.createToken()
  assert.equal(vm.newToken.value, 'bm_ONCE_ONLY_SECRET_TOKEN_XYZ')
  assert.equal(vm.tokenName.value, '')
  assert.ok(vm.error.value.includes('502'))

  // Stale load() must not overwrite fresher rows
  const slowP = vm.load()
  await vm.load()
  assert.deepEqual(vm.rows.value.map((u) => u.username), ['fresh'])
  slowList.resolve([{ user_id: 'u1', username: 'stale-old', role: 'user', disabled: false, created_at: '2026-01-01' }])
  await slowP
  assert.deepEqual(vm.rows.value.map((u) => u.username), ['fresh'])

  // Per-user busy lock blocks overlapping changeRole on same user
  const r1 = vm.changeRole(targetUser, 'researcher')
  const r2 = vm.changeRole(targetUser, 'admin')
  assert.equal(roleCalls, 1)
  slowRole.resolve({})
  await Promise.all([r1, r2])
})

// =============================================================================
// W12-S20-5: Research workspace views (DagView, ResearchStudyView,
//            ResearchHotspotView, ResearchClaimView)
// =============================================================================
test('W12-S20-5: DagView, ResearchStudyView, ResearchHotspotView, ResearchClaimView guard stale races, unmount nav, and undefined p/q render', async () => {
  // 1) DagView: openArtifact ignores stale/closed responses & gates controls on task.control
  {
    const { descriptor } = parseSfc('DagView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

    const artA = deferred()
    let unmountHook = null
    const mockApi = {
      researchDag: async () => ({ run: { state: 'paused', data_class: 2, dag_hash: 'h', created_at: '', updated_at: '' }, nodes: [], artifacts: [] }),
      researchDagArtifact: (_id, aid) =>
        aid === 'A' ? artA.promise : Promise.resolve({ type: 'Json', value: { which: 'B' } }),
    }
    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref',
      'useRoute', 'ApiError', 'api', 'fmtBytes', 'fmtTime', 'jsonText', 'shortId',
      'useBreadcrumbs', 'useToast', 'publishPageContext', 'useAuth', 'useLatestRequest', 'window',
      `${js}\nreturn { load, openArtifact, closePreview, preview, canResume, canCancel }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref,
      () => ({ params: { id: 'dag-1' }, fullPath: '/research/dag/dag-1' }),
      class ApiError extends Error {},
      mockApi,
      () => '', () => '', (v) => JSON.stringify(v), (s) => s,
      () => ({ set: () => {} }),
      () => ({ ok: () => {}, err: () => {}, info: () => {} }),
      () => {},
      () => ({ hasPermission: () => false }),
      useLatestRequest,
      { setTimeout: () => 1, clearTimeout: () => {} },
    )

    await vm.load()
    assert.equal(vm.canResume.value, false)
    assert.equal(vm.canCancel.value, false)

    const pA = vm.openArtifact({ artifact_id: 'A', type: 'Json', sha256: 'aaa' })
    await vm.openArtifact({ artifact_id: 'B', type: 'Json', sha256: 'bbb' })
    assert.equal(vm.preview.value.row.artifact_id, 'B')
    vm.closePreview()
    assert.equal(vm.preview.value, null)
    artA.resolve({ type: 'Json', value: { which: 'A' } })
    await pA
    assert.equal(vm.preview.value, null, 'stale openArtifact must not reopen closed preview')
    unmountHook()
  }

  // 2) ResearchStudyView: post-unmount runPlan does not router.push, and loaded claims default reviewDecisions to 'support'
  {
    const { descriptor } = parseSfc('ResearchStudyView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

    let unmountHook = null
    const runPlanDef = deferred()
    const pushes = []
    const mockApi = {
      getResearchStudy: async () => ({ study_id: 'study-1', question: 'Q', status: 'active', data_class: 2 }),
      listResearchCohorts: async () => [],
      listResearchPlans: async () => [],
      listResearchClaims: async () => [{ claim_id: 'claim-1', claim_type: 'association', evidence_level: 'E2', status: 'proposed', wording: 'w', evidence: {} }],
      listResearchExperiments: async () => [],
      researchReadiness: async () => null,
      runResearchPlan: () => runPlanDef.promise,
      runsPage: async () => ({ items: [], total: 0 }),
    }
    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'fmtTime', 'jsonText', 'shortId',
      'useToast', 'useBreadcrumbs', 'useLatestRequest', 'EVIDENCE_LEVEL_OPTIONS', 'RUN_PAGE_LIMIT', 'scanRuns',
      `${js}\nreturn { load, runPlan, reviewDecisions }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => ({ params: { id: 'study-1' } }),
      () => ({ push: async (p) => { pushes.push(p) } }),
      mockApi,
      () => '', (v) => JSON.stringify(v), (s) => s,
      () => ({ ok: () => {}, err: () => {}, info: () => {} }),
      () => ({ set: () => {} }),
      useLatestRequest, [], 200, async () => ({ items: [], total: 0, scanned: 0, truncated: false }),
    )

    await vm.load()
    assert.equal(vm.reviewDecisions.value['claim-1'], 'support')

    const p = vm.runPlan('plan-1')
    unmountHook()
    runPlanDef.resolve({ session: { session_id: 'sess-99' } })
    await p
    assert.equal(pushes.length, 0, 'unmounted ResearchStudyView must not call router.push')
  }

  // 3) ResearchHotspotView: unmount prevents child fetches and router.push, and fmtExp handles undefined/NaN
  {
    const { descriptor } = parseSfc('ResearchHotspotView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)

    let unmountHook = null
    const hsDef = deferred()
    const promoteDef = deferred()
    const slowPreview = deferred()
    let previewCalls = 0
    let childCalls = 0
    const pushes = []
    const mockApi = {
      getResearchHotspot: () => hsDef.promise,
      listResearchHotspotMatches: async () => { childCalls += 1; return { items: [], total: 0 } },
      researchHotspotMining: async () => { childCalls += 1; return null },
      listResearchHotspotReports: async () => { childCalls += 1; return [] },
      promoteResearchHotspot: () => promoteDef.promise,
      previewResearchQuery: () => {
        previewCalls += 1
        if (previewCalls === 1) return slowPreview.promise
        return Promise.resolve({ count: 5, scanned: 10, truncated: false, items: [] })
      },
    }
    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'fmtTime', 'shortId', 'EVIDENCE_LEVEL_OPTIONS',
      'useToast', 'useAuth', 'useLatestRequest',
      `${js}\nreturn { load, promote, runConfirm, previewQuery, preview, fmtExp }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => ({ params: { id: 'hs-1' } }),
      () => ({ push: async (p) => { pushes.push(p) } }),
      mockApi,
      () => '', (s) => s, [],
      () => ({ ok: () => {}, err: () => {}, info: () => {} }),
      () => ({ hasPermission: () => true }),
      useLatestRequest,
    )

    assert.equal(vm.fmtExp(undefined), '—')
    assert.equal(vm.fmtExp(Number.NaN), '—')
    assert.equal(vm.fmtExp(0.00123), '1.23e-3')

    // Stale previewQuery ignored
    const prevP1 = vm.previewQuery()
    await vm.previewQuery()
    assert.equal(vm.preview.value.count, 5)
    slowPreview.resolve({ count: 99, scanned: 100, truncated: false, items: [] })
    await prevP1
    assert.equal(vm.preview.value.count, 5)

    // Unmount prevents 3 child loads and post-unmount router.push
    const loadP = vm.load()
    vm.promote()
    const promP = vm.runConfirm()
    unmountHook()
    hsDef.resolve({ hotspot: { hotspot_id: 'hs-1', title: 'T', queryer_count: 0, match_count: 1, unread_count: 0, updated_at: '' }, queryers: [] })
    promoteDef.resolve({ study: { study_id: 'study-new' }, members: 1, plan: null })
    await Promise.all([loadP, promP])

    assert.equal(childCalls, 0)
    assert.equal(pushes.length, 0)
  }

  // 4) ResearchClaimView: undefined/non-finite p_value/q_value renders 'NA' without crash + stale searchReferences ignored
  {
    const { fullPath, descriptor } = parseSfc('ResearchClaimView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
    const slowRef = deferred()
    let refCalls = 0
    let unmountHook = null

    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'useRoute', 'api', 'appUrl', 'fmtTime', 'shortId', 'useToast', 'useLatestRequest',
      `${js}\nreturn { fmt, fmtExp, ciText, referenceQuery, referenceOptions, referenceId, searchReferences }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => ({ params: { id: 'c1' } }),
      {
        listResearchReferences: (q) => {
          refCalls += 1
          if (refCalls === 1) return slowRef.promise
          return Promise.resolve([{ reference_id: 'ref-new', title: `Match ${q}` }])
        },
      },
      (u) => u, (t) => t, (s) => s, () => ({ ok: () => {} }), useLatestRequest,
    )

    assert.equal(typeof unmountHook, 'function')
    assert.equal(vm.fmt(Number.POSITIVE_INFINITY), 'NA')
    assert.equal(vm.fmtExp(undefined), 'NA')
    assert.equal(vm.fmtExp(Number.NaN), 'NA')
    assert.equal(vm.fmtExp(0.00456), '4.56e-3')

    // Stale searchReferences ignored
    vm.referenceQuery.value = 'old'
    const p1 = vm.searchReferences()
    vm.referenceQuery.value = 'new'
    await vm.searchReferences()
    assert.equal(vm.referenceId.value, 'ref-new')
    slowRef.resolve([{ reference_id: 'ref-stale', title: 'Stale' }])
    await p1
    assert.equal(vm.referenceId.value, 'ref-new')

    // SSR template render with undefined p_value & q_value must succeed cleanly with 'NA'
    const compiled = sfc.compileTemplate({
      source: descriptor.template.content,
      filename: fullPath,
      id: 'claim-safe-render',
      compilerOptions: { mode: 'function', isTS: true, expressionPlugins: ['typescript'] },
    })
    assert.equal(compiled.errors.length, 0)
    const renderFn = new Function('Vue', ts.transpileModule(compiled.code, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText)(vue)
    const Stub = { template: '<span />' }
    const html = await renderToString(vue.createSSRApp({
      components: { EmptyState: Stub, Icon: Stub, LongId: Stub, RouterLink: { template: '<a><slot /></a>' } },
      setup() {
        return {
          claimId: 'c1', loading: false, error: '', exportError: '', exportBusy: false, exportUrl: '',
          context: { edges: [], ledger: [] },
          claim: { claim_id: 'c1', study_id: 's1', claim_type: 'association', evidence_level: 'E2', status: 'proposed', wording: 'w', created_by: 'a', created_at: '' },
          report: {
            report_id: 'rep1', hotspot_id: 'hs1', sha256: 'abc', background: 'all', created_at: '',
            summary: { n_matches: 2, n_unique_strains: 2, n_background: 10, genes: { enrichment: [] } },
          },
          session: { session: { session_id: 'sess1', analysis_type: 'association', status: 'done', label: '' } },
          resultRows: [{ exposure: 'blaKPC', outcome: 'meropenem', odds_ratio: 4.5, ci_low: 1.2, ci_high: 9.8, p_value: undefined, q_value: undefined, n: 20 }],
          topGenes: [{ gene: 'blaNDM', in_matches: 2, match_total: 2, match_pct: 100, in_background: 1, background_total: 10, background_pct: 10, odds_ratio: null, ci_low: null, ci_high: null, q_value: undefined }],
          references: [], claimLocked: false, referenceExportFormat: 'bibtex', referenceExportUrl: '#',
          referenceError: '', referenceQuery: '', referenceOptions: [], referenceId: '', referenceRole: 'supporting',
          referenceBusy: false, referenceSearchBusy: false, showAddReference: false,
          newReference: { title: '', doi: '', pmid: '', authors: '', journal: '', year: null, url: '' },
          decision: 'support', message: '', busy: false, exports: [],
          api: { researchHotspotReportUrl: () => '#', researchClaimEvidenceUrl: () => '#' },
          appUrl: (u) => u, fmtTime: (t) => t, shortId: (s) => s,
          fmt: vm.fmt, fmtExp: vm.fmtExp, ciText: vm.ciText, ledgerText: () => '',
          exportEvidence: () => {}, load: () => {}, searchReferences: () => {}, linkReference: () => {},
          unlinkReference: () => {}, addReference: () => {}, review: () => {},
        }
      },
      render: renderFn,
    }))
    assert.ok(html.includes('blaKPC'))
    assert.ok(html.includes('blaNDM'))
    assert.ok(html.includes('>NA<'))
  }
})
