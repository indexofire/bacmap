import assert from 'node:assert/strict'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import test from 'node:test'

const hasFrontendSubdir = fs.existsSync(path.resolve(process.cwd(), 'frontend/package.json'))
const frontendRoot = hasFrontendSubdir
  ? path.resolve(process.cwd(), 'frontend')
  : path.resolve(process.cwd())
const viewPath = (name) =>
  hasFrontendSubdir
    ? path.resolve(process.cwd(), 'frontend/src/views', name)
    : path.resolve(process.cwd(), 'src/views', name)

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
// W11-S20-1: SampleDetailView CheckM2 & species-conflict banners
// =============================================================================
test('W11-S20-1: SampleDetailView renders CheckM2 and species-conflict banners independently without duplication', async () => {
  const { fullPath, descriptor } = parseSfc('SampleDetailView.vue')
  const compiled = sfc.compileTemplate({
    source: descriptor.template.content,
    filename: fullPath,
    id: 'sample-detail-banners',
    compilerOptions: {
      mode: 'function',
      isTS: true,
      expressionPlugins: ['typescript'],
    },
  })
  assert.equal(compiled.errors.length, 0)
  const jsBody = ts.transpileModule(compiled.code, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText
  const renderFn = new Function('Vue', jsBody)(vue)

  async function renderCase(qcStatus, conflictLevel) {
    const Stub = { template: '<span />' }
    const app = vue.createSSRApp({
      components: {
        Icon: Stub,
        AssemblyQcPanel: Stub,
        LongId: Stub,
        TaskProgressSteps: Stub,
        SpeciesName: Stub,
        RouterLink: { template: '<a><slot /></a>' },
      },
      setup() {
        return {
          id: 'S001',
          loading: false,
          error: '',
          progressRunning: false,
          progressSteps: [],
          progressTaskId: '',
          activeTab: 'summary',
          hasAnyReport: false,
          reportUrl: '',
          embeddedReportUrl: '',
          reportDownload: '',
          digest: {
            sample_id: 'S001',
            verdict: 'Klebsiella_pneumoniae',
            qc_status: qcStatus,
            checkm2_completeness: 88.5,
            checkm2_contamination: 6.2,
            qc_reasons: ['contamination > 5%'],
            species_conflict_level: conflictLevel,
            species_conflict_summary: 'marker=K.pneumoniae vs ani=E.coli',
            species_ambiguity_reason: 'near-species complex',
            n_card: 0,
            n_vfdb: 0,
            n_plasmid: 0,
            card_genes: [],
            vfdb_genes: [],
            plasmids: [],
          },
          genomeQcStatus: qcStatus,
          genomeQcLabel:
            qcStatus === 'red'
              ? 'CheckM2 未通过'
              : qcStatus === 'yellow'
                ? 'CheckM2 风险'
                : qcStatus === 'green'
                  ? 'CheckM2 通过'
                  : '',
          genomeQcReasons: ['contamination > 5%'],
          hasCheckm2Metrics: true,
          speciesConflictLevel: conflictLevel,
          speciesTierResults: [],
          speciesAttempts: [],
          speciesDbs: [],
          showSpeciesEvidence: false,
          gvixbLinks: [],
          annotation: null,
          quast: '',
          contigStats: null,
          topGenes: [],
          annotationRate: '0.0',
          speciesText: 'Klebsiella pneumoniae',
          stText: '',
          serovarText: '',
          serogroupText: '',
          decText: '',
          typingPanels: [],
          activeGeneGroups: [],
          expandedGeneGroups: {},
          latestRun: null,
          latestRunStartedAt: '',
          runsLoaded: false,
          runsError: '',
          data: { summary: {} },
          openReport: () => {},
          load: () => {},
          loadLatestRun: () => {},
          toggleGeneGroup: () => {},
          visibleGenes: () => [],
          appUrl: (u) => u,
          fmtTime: (t) => t,
          jsonText: (v) => JSON.stringify(v),
          shortId: (v) => v,
          MAX_GENE_CHIPS: 24,
        }
      },
      render: renderFn,
    })
    return renderToString(app)
  }

  const count = (html, text) => html.split(text).length - 1
  const RED_QC = 'CheckM2 质控未通过（红色）'
  const YELLOW_QC = 'CheckM2 质控提示存在风险（黄色）'
  const HARD = '多档位物种鉴定存在跨种硬冲突'
  const COMPLEX = '近缘复合群歧义提示'

  const cases = [
    ['yellow', 'hard_conflict', { red: 0, yellow: 1, hard: 1, complex: 0 }],
    ['yellow', 'complex', { red: 0, yellow: 1, hard: 0, complex: 1 }],
    ['yellow', 'none', { red: 0, yellow: 1, hard: 0, complex: 0 }],
    ['red', 'hard_conflict', { red: 1, yellow: 0, hard: 1, complex: 0 }],
    ['red', 'complex', { red: 1, yellow: 0, hard: 0, complex: 1 }],
    ['green', 'hard_conflict', { red: 0, yellow: 0, hard: 1, complex: 0 }],
    ['green', 'none', { red: 0, yellow: 0, hard: 0, complex: 0 }],
  ]

  for (const [qc, conflict, expected] of cases) {
    const html = await renderCase(qc, conflict)
    assert.deepEqual(
      {
        red: count(html, RED_QC),
        yellow: count(html, YELLOW_QC),
        hard: count(html, HARD),
        complex: count(html, COMPLEX),
      },
      expected,
      `Mismatch for qc=${qc}, conflict=${conflict}`,
    )
  }
})

// =============================================================================
// W11-S20-2: SampleDetailView typingPanels empty-string type fallback to locus
// =============================================================================
test('W11-S20-2: SampleDetailView typingPanels falls back to locus when rec.type is empty/whitespace', () => {
  const { descriptor } = parseSfc('SampleDetailView.vue')
  const scriptSrc = descriptor.scriptSetup.content
  const startIdx = scriptSrc.indexOf('const TYPING_LABELS')
  const endIdx = scriptSrc.indexOf('const geneGroups = computed')
  assert.ok(startIdx >= 0 && endIdx > startIdx)

  const jsSnippet = ts.transpileModule(scriptSrc.slice(startIdx, endIdx), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText

  const runSnippet = new Function('computed', 'data', `${jsSnippet}\nreturn typingPanels.value`)

  const dataRef = vue.ref({
    steps: {
      gspec_typing: {
        databases: {
          aba_ok: {
            kind: 'cluster',
            status: 'ran',
            phenotype: '',
            loci_count: 2,
            loci: [
              { locus: 'KL3', type: '' },
              { locus: 'OCL1', type: '' },
            ],
          },
          vpa_pai: {
            kind: 'cluster',
            status: 'ran',
            phenotype: '',
            loci: [
              { locus: 'VPaI-1', type: '   ' },
              { locus: 'VPaI-5', type: null },
            ],
          },
          kpn_ok: {
            kind: 'cluster',
            status: 'ran',
            phenotype: '',
            loci_count: 2,
            loci: [
              { locus: 'KL2', type: 'K2' },
              { locus: 'O1v1', type: 'O1' },
            ],
          },
        },
      },
    },
  })

  const rows = runSnippet(vue.computed, dataRef)
  const byName = Object.fromEntries(rows.map((r) => [r.name, r]))

  assert.equal(byName.aba_ok.phenotype, 'KL3, OCL1')
  assert.equal(byName.aba_ok.loci, 2)
  assert.equal(byName.vpa_pai.phenotype, 'VPaI-1, VPaI-5')
  assert.equal(byName.vpa_pai.loci, 2)
  assert.equal(byName.kpn_ok.phenotype, 'K2, O1')
})

// =============================================================================
// W11-S20-3: DashboardView LIVE WIRE fetches tail events + stale/unmount guard
// =============================================================================
test('W11-S20-3: DashboardView LIVE WIRE loads newest 10 events via max_seq tail window and ignores stale loads', async () => {
  const { descriptor } = parseSfc('DashboardView.vue')
  const jsBody = stripImportsAndTranspile(descriptor.scriptSetup.content)

  const allEvents = Array.from({ length: 350 }, (_, idx) => ({
    seq: idx + 1,
    event_id: `ev-${idx + 1}`,
    type: 'task.state',
    occurred_at: '2026-12-29T10:00:00Z',
    actor: 'alice',
    task_id: `task-${idx + 1}`,
    data_class: 'D1',
    payload: { state: 'succeeded', message: `event-${idx + 1}` },
  }))

  let unmountHook = null
  const mockApi = {
    listTasks: async () => [],
    overview: async () => null,
    stats: async () => null,
    capabilities: async () => ({ bacmap_version: '0.2.2' }),
    listEvents: async ({ after = 0, limit = 100 } = {}) => {
      const visible = allEvents.filter((e) => e.seq > after).slice(0, limit)
      return {
        events: visible,
        last_seq: visible.length ? visible[visible.length - 1].seq : after,
        max_seq: allEvents[allEvents.length - 1].seq,
      }
    },
  }

  const factory = new Function(
    'computed', 'nextTick', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
    'useRoute', 'useRouter', 'ApiError', 'api',
    'fmtRelative', 'fmtTime', 'shortId', 'submitterShort', 'taskTypeIcon', 'taskTypeLabel',
    'formatWireEvent', 'mountChart', 'useThemeColors', 'useAuth', 'useTaskDrawer',
    'publishPageContext', 'useLatestRequest', 'window',
    `${jsBody}\nreturn { load, wireEvents, tasks, loading }`,
  )

  const vm = factory(
    vue.computed, vue.nextTick, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
    () => ({ fullPath: '/', query: {} }), () => ({ replace: () => {}, push: () => {} }),
    class ApiError extends Error {}, mockApi,
    () => '', () => '', (s) => s, (s) => s, () => '', (s) => s,
    () => ({ label: '', badge: '', badgeTone: '', summary: '', fullText: '', meta: [], toneClass: '' }),
    async () => ({ setOption: () => {}, resize: () => {}, dispose: () => {}, getDom: () => null }),
    () => vue.ref({}),
    () => ({ isManager: vue.ref(true), hasPermission: () => true }),
    () => ({ openTaskDrawer: () => {} }),
    () => {},
    useLatestRequest,
    { addEventListener: () => {}, removeEventListener: () => {} },
  )

  await vm.load()
  assert.deepEqual(
    vm.wireEvents.value.map((e) => e.seq),
    [350, 349, 348, 347, 346, 345, 344, 343, 342, 341],
  )

  // Sparse tail: events 300..350 filtered out (invisible), only seq <= 299 visible -> widens window
  const sparseVisible = allEvents.filter((e) => e.seq <= 140)
  mockApi.listEvents = async ({ after = 0, limit = 100 } = {}) => {
    const visible = sparseVisible.filter((e) => e.seq > after).slice(0, limit)
    return {
      events: visible,
      last_seq: visible.length ? visible[visible.length - 1].seq : after,
      max_seq: 350,
    }
  }
  await vm.load()
  assert.deepEqual(
    vm.wireEvents.value.map((e) => e.seq),
    [140, 139, 138, 137, 136, 135, 134, 133, 132, 131],
  )

  // Stale load ignored after unmount
  const slowTasks = deferred()
  mockApi.listTasks = () => slowTasks.promise
  const staleLoadP = vm.load()
  unmountHook()
  slowTasks.resolve([{ task_id: 'stale', state: 'running', task_type: 'analyze', submitted_by: 'x', created_at: '2026-12-29T10:00:00Z' }])
  await staleLoadP
  assert.deepEqual(vm.tasks.value, [])
})

// =============================================================================
// W11-S20-4: AdminDatabasesView anti-rebound & install-race epoch protection
// =============================================================================
test('W11-S20-4: AdminDatabasesView prevents stale pollStatus/dismissFailed from clobbering installs or rebounding buttons', async () => {
  const { descriptor } = parseSfc('AdminDatabasesView.vue')
  const jsBody = stripImportsAndTranspile(descriptor.scriptSetup.content)

  function createHarness(mockApi) {
    let unmountHook = null
    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'api',
      'useBreadcrumbs', 'useToast', 'useLatestRequest', 'window', 'document',
      `${jsBody}
       return {
         options, installs, activeJob, failedJobs, installBusy,
         install, dismissFailed, pollStatus, installLabel, canInstall, setJob, applyInstalls, load
       }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, mockApi,
      () => ({ set: () => {} }),
      () => ({ ok: () => {}, err: () => {}, info: () => {} }),
      useLatestRequest,
      { setTimeout: () => 1, clearTimeout: () => {} },
      { hidden: false },
    )
    return { vm, unmount: () => unmountHook?.() }
  }

  const baseOptions = {
    panels: { amr: ['card'] },
    panel_defaults: { amr: ['card'] },
    panel_groups: { amr: { label: 'AMR', databases: ['card'] } },
    panel_options: [{ name: 'card', category: 'amr', category_label: 'AMR', description: '', installed: false, available: true }],
    all_panel_databases: ['card'],
    installs: [],
    selection_path: '/tmp/tool_selection.yaml',
    species: [],
    databases: [{ name: 'card', description: '', kind: 'gene', installed: false }],
    catalog_available: true,
    gmlst_catalog_available: true,
  }

  // Race A: in-flight pollStatus() must not wipe newly-started install or trigger spurious silent load
  {
    const stalePollDef = deferred()
    let silentLoadCalls = 0
    const { vm } = createHarness({
      selectionOptions: async () => {
        silentLoadCalls += 1
        return { ...baseOptions, installs: [] }
      },
      selectionGside: async () => ({ available: true, databases: [], installs: [] }),
      selectionGmlst: async () => ({ available: true, schemes: [], downloaded: 0, installs: [] }),
      selectionStatus: () => stalePollDef.promise,
      installDatabase: async (name) => ({
        name,
        tool: 'gspec',
        action: 'install',
        state: 'queued',
        started_at: '2026-12-29T10:00:00Z',
        finished_at: '',
        message: 'queued',
        returncode: null,
        output: '',
      }),
    })
    vm.options.value = baseOptions
    const pollP = vm.pollStatus()
    await vm.install('card')
    stalePollDef.resolve({ catalog_available: true, databases: {}, installs: [] })
    await pollP

    assert.equal(vm.activeJob.value?.name, 'card')
    assert.equal(vm.canInstall('card'), false)
    assert.equal(silentLoadCalls, 0)
  }

  // Race B: in-flight pollStatus() with failed job must not rebound dismissed button to '重试安装'
  {
    const failedCard = {
      name: 'card',
      tool: 'gspec',
      action: 'install',
      state: 'failed',
      started_at: '2026-12-29T09:59:00Z',
      finished_at: '2026-12-29T09:59:30Z',
      message: 'NETWORK_ERROR',
      returncode: 1,
      output: '',
    }
    const stalePollDef = deferred()
    const { vm } = createHarness({
      selectionOptions: async () => ({ ...baseOptions, installs: [] }),
      selectionGside: async () => ({ available: true, databases: [], installs: [] }),
      selectionGmlst: async () => ({ available: true, schemes: [], downloaded: 0, installs: [] }),
      selectionStatus: () => stalePollDef.promise,
      dismissFailedInstalls: async () => ({ dismissed: 1, installs: [] }),
    })
    vm.options.value = baseOptions
    vm.applyInstalls([failedCard])

    const pollP = vm.pollStatus()
    await vm.dismissFailed(failedCard)
    stalePollDef.resolve({ catalog_available: true, databases: {}, installs: [failedCard] })
    await pollP

    assert.equal(vm.installLabel('card'), '安装')
    assert.equal(vm.failedJobs.value.length, 0)
  }

  // Race C: in-flight dismissFailed() must not clobber an install started before dismiss resolves
  {
    const failedVfdb = {
      name: 'vfdb',
      tool: 'gspec',
      action: 'install',
      state: 'failed',
      started_at: '2026-12-29T09:58:00Z',
      finished_at: '2026-12-29T09:58:30Z',
      message: 'TIMEOUT',
      returncode: 1,
      output: '',
    }
    const dismissDef = deferred()
    const { vm } = createHarness({
      selectionOptions: async () => ({ ...baseOptions, installs: [] }),
      selectionGside: async () => ({ available: true, databases: [], installs: [] }),
      selectionGmlst: async () => ({ available: true, schemes: [], downloaded: 0, installs: [] }),
      selectionStatus: async () => ({ catalog_available: true, databases: {}, installs: [] }),
      dismissFailedInstalls: () => dismissDef.promise,
    })
    vm.options.value = baseOptions
    vm.applyInstalls([failedVfdb])

    const dismissP = vm.dismissFailed(failedVfdb)
    vm.setJob({
      name: 'card',
      tool: 'gspec',
      action: 'install',
      state: 'queued',
      started_at: '2026-12-29T10:00:00Z',
      finished_at: '',
      message: 'queued',
      returncode: null,
      output: '',
    })
    dismissDef.resolve({ dismissed: 1, installs: [] })
    await dismissP

    assert.equal(vm.activeJob.value?.name, 'card')
  }
})

// =============================================================================
// W11-S20-5: Paginated views invalidate request guards on unmount (no route corruption or loop leak)
// =============================================================================
test('W11-S20-5: SamplesView, TasksView, IsolatesView, SpecimensView, SearchView abort stale work on unmount', async () => {
  // 1. SamplesView
  {
    const { descriptor } = parseSfc('SamplesView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
    const pageDef = deferred()
    let calls = 0
    let unmountHook = null
    const currentRoute = vue.reactive({ path: '/samples', fullPath: '/samples?offset=100', query: { offset: '100' } })
    const replaces = []

    const factory = new Function(
      'computed', 'nextTick', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'displaySpecies',
      'firstQuery', 'intQuery', 'queryRecordFromRoute', 'sameStringRecord',
      'safeGetStorage', 'safeSetStorage', 'useLatestRequest', 'useTableSort', 'publishPageContext',
      `${js}\nreturn { load }`,
    )
    const vm = factory(
      vue.computed, vue.nextTick, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => currentRoute,
      () => ({ replace: (loc) => { replaces.push(loc); currentRoute.query = { ...loc.query } }, push: () => {} }),
      {
        samplesPage: () => {
          calls += 1
          return calls === 1 ? pageDef.promise : Promise.resolve({ items: [], total: 10, offset: 0, limit: 50, indexed: true })
        },
        speciesSummary: async () => ({ items: [] }),
      },
      (s) => s,
      queryHelpers.firstQuery, queryHelpers.intQuery, queryHelpers.queryRecordFromRoute, queryHelpers.sameStringRecord,
      () => null, () => {}, useLatestRequest, useTableSort, () => {},
    )

    const p = vm.load()
    unmountHook()
    currentRoute.path = '/tasks'
    currentRoute.query = { state: 'running' }
    pageDef.resolve({ items: [], total: 10, offset: 100, limit: 50, indexed: true })
    await p

    assert.equal(replaces.length, 0)
    assert.deepEqual(currentRoute.query, { state: 'running' })
    assert.equal(calls, 1)
  }

  // 2. TasksView (fetchAllTaskPages loop + route protection)
  {
    const { descriptor } = parseSfc('TasksView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
    const page1Def = deferred()
    let calls = 0
    let unmountHook = null
    const currentRoute = vue.reactive({
      path: '/tasks',
      fullPath: '/tasks?state=failed&offset=100',
      query: { state: 'failed', offset: '100' },
    })
    const replaces = []

    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'useTableSort', 'useLatestRequest', 'useTaskDrawer',
      'publishPageContext', 'sortRows',
      'firstQuery', 'intQuery', 'queryRecordFromRoute', 'sameStringRecord',
      'appUrl', 'fmtDuration', 'fmtTime', 'shortId', 'stepLabel', 'submitterShort', 'taskTypeIcon', 'taskTypeLabel', 'failureReason',
      `${js}\nreturn { load }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => currentRoute,
      () => ({ replace: (loc) => { replaces.push(loc); currentRoute.query = { ...loc.query } }, push: () => {} }),
      {
        taskPage: () => {
          calls += 1
          return calls === 1 ? page1Def.promise : Promise.resolve({ items: [], total: 1000, offset: 500, limit: 500 })
        },
      },
      useTableSort, useLatestRequest, () => ({ openTaskDrawer: () => {} }),
      () => {}, (rows) => rows,
      queryHelpers.firstQuery, queryHelpers.intQuery, queryHelpers.queryRecordFromRoute, queryHelpers.sameStringRecord,
      (u) => u, () => '', () => '', (s) => s, (s) => s, (s) => s, () => '', (s) => s, () => '',
    )

    const p = vm.load(true, true)
    unmountHook()
    currentRoute.path = '/samples'
    currentRoute.query = { qc_status: 'red' }
    page1Def.resolve({
      items: Array.from({ length: 500 }, (_, i) => ({
        task_id: `t${i}`,
        state: 'succeeded',
        task_type: 'analyze',
        submitted_by: 'a',
        created_at: '2026-01-01T00:00:00Z',
      })),
      total: 1000,
      offset: 0,
      limit: 500,
    })
    await p

    assert.equal(calls, 1)
    assert.equal(replaces.length, 0)
    assert.deepEqual(currentRoute.query, { qc_status: 'red' })
  }

  // 3. IsolatesView
  {
    const { descriptor } = parseSfc('IsolatesView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
    const pageDef = deferred()
    let calls = 0
    let unmountHook = null
    const currentRoute = vue.reactive({ path: '/isolates', params: {}, query: { offset: '100' } })
    const replaces = []

    const factory = new Function(
      'computed', 'nextTick', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'useTableSort', 'useAuth', 'useBreadcrumbs',
      'displaySpecies', 'waitForTask',
      'firstQuery', 'intQuery', 'queryRecordFromRoute', 'sameStringRecord', 'useLatestRequest',
      `${js}\nreturn { load }`,
    )
    const vm = factory(
      vue.computed, vue.nextTick, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => currentRoute,
      () => ({ replace: (loc) => { replaces.push(loc); currentRoute.query = { ...loc.query } }, push: () => {} }),
      {
        isolatesPage: () => {
          calls += 1
          return calls === 1 ? pageDef.promise : Promise.resolve({ items: [], total: 10, offset: 0, limit: 50 })
        },
      },
      useTableSort, () => ({ auth: vue.ref(null), hasPermission: () => false }), () => ({ set: () => {} }),
      (s) => s, async () => ({ outcome: 'succeeded' }),
      queryHelpers.firstQuery, queryHelpers.intQuery, queryHelpers.queryRecordFromRoute, queryHelpers.sameStringRecord, useLatestRequest,
    )

    const p = vm.load()
    unmountHook()
    currentRoute.path = '/tasks'
    currentRoute.query = { state: 'failed' }
    pageDef.resolve({ items: [], total: 10, offset: 100, limit: 50 })
    await p

    assert.equal(calls, 1)
    assert.equal(replaces.length, 0)
    assert.deepEqual(currentRoute.query, { state: 'failed' })
  }

  // 4. SpecimensView
  {
    const { descriptor } = parseSfc('SpecimensView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
    const pageDef = deferred()
    let calls = 0
    let unmountHook = null
    const currentRoute = vue.reactive({ path: '/specimens', query: { offset: '100' } })
    const replaces = []

    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api', 'useTableSort', 'useAuth',
      'firstQuery', 'intQuery', 'queryRecordFromRoute', 'sameStringRecord', 'useLatestRequest',
      `${js}\nreturn { load }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => currentRoute,
      () => ({ replace: (loc) => { replaces.push(loc); currentRoute.query = { ...loc.query } }, push: () => {} }),
      {
        specimensPage: () => {
          calls += 1
          return calls === 1 ? pageDef.promise : Promise.resolve({ items: [], total: 10, offset: 0, limit: 50 })
        },
        listIsolates: async () => [],
      },
      useTableSort, () => ({ auth: vue.ref(null), hasPermission: () => false }),
      queryHelpers.firstQuery, queryHelpers.intQuery, queryHelpers.queryRecordFromRoute, queryHelpers.sameStringRecord, useLatestRequest,
    )

    const p = vm.load()
    unmountHook()
    currentRoute.path = '/tasks'
    currentRoute.query = { state: 'running' }
    pageDef.resolve({ items: [], total: 10, offset: 100, limit: 50 })
    await p

    assert.equal(calls, 1)
    assert.equal(replaces.length, 0)
    assert.deepEqual(currentRoute.query, { state: 'running' })
  }

  // 5. SearchView
  {
    const { descriptor } = parseSfc('SearchView.vue')
    const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
    const pageDef = deferred()
    let calls = 0
    let unmountHook = null
    const currentRoute = vue.reactive({ path: '/search', query: { q: 'KPN', offset: '100' } })
    const replaces = []

    const factory = new Function(
      'computed', 'onBeforeUnmount', 'onMounted', 'ref', 'watch',
      'useRoute', 'useRouter', 'api',
      'firstQuery', 'intQuery', 'queryRecordFromRoute', 'sameStringRecord', 'useLatestRequest',
      `${js}\nreturn { fetchResults, resultsParams }`,
    )
    const vm = factory(
      vue.computed, (fn) => { unmountHook = fn }, () => {}, vue.ref, () => {},
      () => currentRoute,
      () => ({ replace: (loc) => { replaces.push(loc); currentRoute.query = { ...loc.query } }, push: () => {} }),
      {
        searchPage: () => {
          calls += 1
          return calls === 1 ? pageDef.promise : Promise.resolve({ items: [], total: 10, offset: 0, limit: 25 })
        },
        searchIdentityPage: async () => ({ specimens: [], isolates: [], specimen_total: 0, isolate_total: 0 }),
      },
      queryHelpers.firstQuery, queryHelpers.intQuery, queryHelpers.queryRecordFromRoute, queryHelpers.sameStringRecord, useLatestRequest,
    )

    assert.equal(typeof unmountHook, 'function', 'SearchView must register onBeforeUnmount')
    const p = vm.fetchResults(vm.resultsParams())
    unmountHook()
    currentRoute.path = '/tasks'
    currentRoute.query = { state: 'running' }
    pageDef.resolve({ items: [], total: 10, offset: 100, limit: 25 })
    await p

    assert.equal(calls, 1)
    assert.equal(replaces.length, 0)
    assert.deepEqual(currentRoute.query, { state: 'running' })
  }
})
