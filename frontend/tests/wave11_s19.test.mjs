import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { describe, it } from 'node:test'
import { createRequire } from 'node:module'

function resolveFrontendPkg() {
  const fromRepoRoot = path.resolve(process.cwd(), 'frontend/package.json')
  if (fs.existsSync(fromRepoRoot)) return fromRepoRoot
  return path.resolve(process.cwd(), 'package.json')
}

function resolveComponentPath(filename) {
  const fromRepoRoot = path.resolve(process.cwd(), 'frontend/src/components', filename)
  if (fs.existsSync(fromRepoRoot)) return fromRepoRoot
  return path.resolve(process.cwd(), 'src/components', filename)
}

const req = createRequire(resolveFrontendPkg())
const sfc = req('@vue/compiler-sfc')
const ts = req('typescript')
const vue = req('vue')

function compileComponentSetup(filename, mocks) {
  const fullPath = resolveComponentPath(filename)
  const source = fs.readFileSync(fullPath, 'utf8')
  const { descriptor } = sfc.parse(source, { filename: fullPath })
  const compiled = sfc.compileScript(descriptor, {
    id: filename,
    inlineTemplate: false,
  })
  const js = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  }).outputText

  const mod = { exports: {} }
  const customRequire = (spec) => {
    if (spec === 'vue') return vue
    if (Object.prototype.hasOwnProperty.call(mocks, spec)) return mocks[spec]
    throw new Error(`Unmocked import ${spec} in ${filename}`)
  }
  const fn = new Function('require', 'module', 'exports', js)
  fn(customRequire, mod, mod.exports)
  return { comp: mod.exports.default, source }
}

function mountSetup(comp, initialProps = {}) {
  const emitted = []
  const noop = () => {}
  const renderer = vue.createRenderer({
    patchProp: noop,
    insert: noop,
    remove: noop,
    createElement: (tag) => ({ tag, children: [] }),
    createText: (text) => ({ text }),
    createComment: (text) => ({ comment: text }),
    setText: noop,
    setElementText: noop,
    parentNode: () => null,
    nextSibling: () => null,
  })
  let exposed = null
  let setupState = null
  const reactiveProps = vue.reactive({ ...initialProps })

  const Child = vue.defineComponent({
    props: comp.props,
    emits: comp.emits,
    setup(props, ctx) {
      const wrappedCtx = {
        ...ctx,
        emit: (ev, ...args) => {
          emitted.push([ev, ...args])
          ctx.emit(ev, ...args)
        },
        expose: (obj) => {
          exposed = obj
          ctx.expose(obj)
        },
      }
      setupState = comp.setup(props, wrappedCtx)
      return setupState
    },
    render() {
      return null
    },
  })

  const Host = vue.defineComponent({
    setup() {
      return () => vue.h(Child, reactiveProps)
    },
  })

  const app = renderer.createApp(Host)
  app.mount({ tag: 'root', children: [] })
  return {
    state: setupState,
    props: reactiveProps,
    emitted,
    get exposed() {
      return exposed
    },
    unmount: () => app.unmount(),
  }
}

function withGlobals(overrides, fn) {
  const saved = new Map()
  for (const [k, v] of Object.entries(overrides)) {
    saved.set(k, Object.getOwnPropertyDescriptor(globalThis, k))
    Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true })
  }
  const restore = () => {
    for (const [k, desc] of saved.entries()) {
      if (desc) Object.defineProperty(globalThis, k, desc)
      else delete globalThis[k]
    }
  }
  return Promise.resolve()
    .then(fn)
    .finally(restore)
}

describe('W11-S19-1: AssemblyQcPanel ECharts lifecycle & resize safety', () => {
  it('serializes concurrent renderCharts calls without disposing active shared instance or leaking refs', async () => {
    const domInstances = new Map()
    const createdCharts = []
    let resolveEchartsCore
    const corePromise = new Promise((r) => {
      resolveEchartsCore = r
    })
    const fakeCore = {
      getInstanceByDom(el) {
        const inst = domInstances.get(el)
        return inst && !inst.isDisposed() ? inst : undefined
      },
      init(el) {
        let disposed = false
        const inst = {
          id: createdCharts.length + 1,
          options: [],
          resizes: 0,
          getDom: () => el,
          isDisposed: () => disposed,
          setOption(opt) {
            if (disposed) throw new Error('setOption called on disposed ECharts instance')
            this.options.push(opt)
          },
          resize() {
            if (disposed) throw new Error('resize called on disposed ECharts instance')
            this.resizes += 1
          },
          dispose() {
            disposed = true
            if (domInstances.get(el) === inst) domInstances.delete(el)
          },
        }
        domInstances.set(el, inst)
        createdCharts.push(inst)
        return inst
      },
    }

    async function mountChart(el, option) {
      const core = await corePromise
      const chart = core.getInstanceByDom(el) ?? core.init(el)
      chart.setOption(option)
      return chart
    }

    const colors = vue.ref({
      chart1: '#111111',
      chart2: '#222222',
      chart5: '#555555',
      textStrong: '#000',
      text: '#111',
      muted: '#666',
      axis: '#aaa',
      split: '#eee',
      tooltipBg: '#fff',
      tooltipBorder: '#ccc',
      fontSans: 'sans-serif',
    })

    const listeners = new Map()
    const observerRecords = []
    class FakeResizeObserver {
      constructor(cb) {
        this.cb = cb
        this.observed = []
        this.disconnected = false
        observerRecords.push(this)
      }
      observe(el) {
        this.observed.push(el)
      }
      disconnect() {
        this.disconnected = true
      }
    }

    await withGlobals(
      {
        window: {
          addEventListener(type, fn) {
            listeners.set(type, fn)
          },
          removeEventListener(type, fn) {
            if (listeners.get(type) === fn) listeners.delete(type)
          },
        },
        ResizeObserver: FakeResizeObserver,
      },
      async () => {
        const { comp } = compileComponentSetup('AssemblyQcPanel.vue', {
          './Icon.vue': {},
          '../lib/echarts': { mountChart },
          '../lib/themeColors': { useThemeColors: () => colors },
        })

        const stats = {
          count: 5,
          total_length: 5_000_000,
          largest: 2_000_000,
          n50: 1_500_000,
          l50: 2,
          n75: 800_000,
          l75: 3,
          n90: 400_000,
          l90: 4,
          gc_mean: 51.2,
          length_bins: [{ label: '10k+', count: 5, bp: 5_000_000 }],
          gc_bins: [{ label: '50-55%', count: 5, bp: 5_000_000 }],
          nx: [{ x: 50, length: 1_500_000 }],
          top_contigs: [],
        }

        const inst = mountSetup(comp, { stats })
        const elCharts = vue.markRaw({ name: 'chartsEl' })
        const elLen = vue.markRaw({ name: 'lengthEl' })
        const elGc = vue.markRaw({ name: 'gcEl' })
        const elNx = vue.markRaw({ name: 'nxEl' })
        if (inst.state.chartsEl) inst.state.chartsEl.value = elCharts
        inst.state.lengthEl.value = elLen
        inst.state.gcEl.value = elGc
        inst.state.nxEl.value = elNx

        await vue.nextTick()
        // Trigger a second renderCharts while echartsCore() is still loading
        colors.value = { ...colors.value, chart1: '#999999' }
        await vue.nextTick()
        await vue.nextTick()

        resolveEchartsCore(fakeCore)
        await new Promise((r) => setTimeout(r, 20))

        // Every canvas has a live, non-disposed chart with latest theme color applied
        const lenChart = domInstances.get(elLen)
        const gcChart = domInstances.get(elGc)
        const nxChart = domInstances.get(elNx)
        assert.ok(lenChart && !lenChart.isDisposed(), 'lengthEl must hold a live chart')
        assert.ok(gcChart && !gcChart.isDisposed(), 'gcEl must hold a live chart')
        assert.ok(nxChart && !nxChart.isDisposed(), 'nxEl must hold a live chart')
        const lastLenOpt = lenChart.options[lenChart.options.length - 1]
        assert.equal(lastLenOpt.series[0].itemStyle.color, '#999999')

        // Window resize and container ResizeObserver both resize all 3 live charts without error
        listeners.get('resize')?.()
        assert.equal(lenChart.resizes, 1)
        assert.equal(gcChart.resizes, 1)
        assert.equal(nxChart.resizes, 1)

        const activeObs = observerRecords.find((o) => !o.disconnected && o.observed.includes(elCharts))
        assert.ok(activeObs, 'ResizeObserver should observe chartsEl container')
        activeObs.cb()
        assert.equal(lenChart.resizes, 2)

        // Unmount disposes every chart and disconnects ResizeObserver
        inst.unmount()
        assert.equal(lenChart.isDisposed(), true)
        assert.equal(gcChart.isDisposed(), true)
        assert.equal(nxChart.isDisposed(), true)
        assert.equal(activeObs.disconnected, true)
      },
    )
  })
})

describe('W11-S19-2: Popover async computePosition cleanup & Escape safety', () => {
  it('never leaks capture-phase listeners or autoUpdate when closed or unmounted mid-positioning', async () => {
    let resolvePos
    let autoUpdateStarted = 0
    let autoUpdateStopped = 0
    const winListeners = []
    const docListeners = []

    await withGlobals(
      {
        window: {
          addEventListener(type, fn, capture) {
            winListeners.push({ type, fn, capture: Boolean(capture) })
          },
          removeEventListener(type, fn, capture) {
            const idx = winListeners.findIndex(
              (l) => l.type === type && l.fn === fn && l.capture === Boolean(capture),
            )
            if (idx >= 0) winListeners.splice(idx, 1)
          },
        },
        document: {
          addEventListener(type, fn, capture) {
            docListeners.push({ type, fn, capture: Boolean(capture) })
          },
          removeEventListener(type, fn, capture) {
            const idx = docListeners.findIndex(
              (l) => l.type === type && l.fn === fn && l.capture === Boolean(capture),
            )
            if (idx >= 0) docListeners.splice(idx, 1)
          },
        },
      },
      async () => {
        const { comp } = compileComponentSetup('Popover.vue', {
          '@floating-ui/dom': {
            offset: () => ({}),
            flip: () => ({}),
            shift: () => ({}),
            computePosition: () =>
              new Promise((r) => {
                resolvePos = r
              }),
            autoUpdate: () => {
              autoUpdateStarted += 1
              return () => {
                autoUpdateStopped += 1
              }
            },
          },
        })

        // Case A: open then close before computePosition settles
        const instA = mountSetup(comp, {})
        instA.state.triggerWrap.value = { firstElementChild: { focus() {} }, contains: () => false }
        instA.state.panelEl.value = { contains: () => false }
        instA.exposed.toggle()
        await vue.nextTick()
        await vue.nextTick()
        instA.exposed.close(false)
        await vue.nextTick()
        resolvePos({ x: 100, y: 40 })
        await new Promise((r) => setTimeout(r, 10))

        assert.equal(instA.exposed.open.value, false)
        assert.equal(winListeners.length, 0, 'no window listeners should leak after close')
        assert.equal(docListeners.length, 0, 'no document listeners should leak after close')
        assert.equal(autoUpdateStarted - autoUpdateStopped, 0, 'no autoUpdate handle should leak after close')
        instA.unmount()

        // Case B: open then unmount before computePosition settles
        resolvePos = null
        const instB = mountSetup(comp, {})
        instB.state.triggerWrap.value = { firstElementChild: { focus() {} }, contains: () => false }
        instB.state.panelEl.value = { contains: () => false }
        instB.exposed.toggle()
        await vue.nextTick()
        await vue.nextTick()
        instB.unmount()
        resolvePos({ x: 120, y: 50 })
        await new Promise((r) => setTimeout(r, 10))

        assert.equal(winListeners.length, 0, 'no window listeners should leak after unmount')
        assert.equal(docListeners.length, 0, 'no document listeners should leak after unmount')
        assert.equal(autoUpdateStarted - autoUpdateStopped, 0, 'no autoUpdate handle should leak after unmount')
      },
    )
  })
})

describe('W11-S19-3: TaskDrawer species_db parsing, reload reset & species retry', () => {
  it('flushes pending customSpeciesDb on submit, splits comma/newline selectors, clears stale options on error, and retries speciesSummary', async () => {
    const submittedPayloads = []
    let failPanels = false
    let failSpecies = true
    let speciesCalls = 0
    const mockApi = {
      selectionPanels: async () => {
        if (failPanels) throw new Error('network down')
        return {
          panels: { amr: ['card'] },
          panel_groups: { amr: { label: 'AMR', databases: ['card'] } },
          panel_options: [{ name: 'card', installed: true, description: 'CARD', category_label: 'AMR' }],
          gside_databases: [
            {
              mode: 'marker',
              name: 'cpin',
              selector: 'marker:cpin',
              database: 'cpin',
              default: false,
              ready: true,
              description: '',
            },
          ],
        }
      },
      listPipelines: async () => {
        if (failPanels) throw new Error('pipelines down')
        return {
          default: 'full',
          items: [{ name: 'full', title: 'Full', valid: true, is_default: true }],
        }
      },
      speciesSummary: async () => {
        speciesCalls += 1
        if (failSpecies) throw new Error('temporary 503')
        return { items: [{ species: 'Salmonella_enterica', n_samples: 3, n_isolates: 2 }] }
      },
      submitTask: async (payload) => {
        submittedPayloads.push(payload)
        return { task_id: 'task-123456789012' }
      },
    }

    await withGlobals(
      {
        window: { addEventListener() {}, removeEventListener() {} },
        document: { activeElement: null },
      },
      async () => {
        const { comp } = compileComponentSetup('TaskDrawer.vue', {
          './Icon.vue': {},
          './CurateCandidatePanel.vue': {},
          './SpeciesCombobox.vue': {},
          '../lib/combobox': { COMBOBOX_CUSTOM: '__custom__' },
          '../api': { api: mockApi },
          '../lib/format': {
            appUrl: (p) => p,
            displaySpecies: (s) => s.replaceAll('_', ' '),
            fmtBytes: (n) => `${n}B`,
          },
          '../composables/useAuth': {
            useAuth: () => ({
              role: vue.ref('admin'),
              hasPermission: () => true,
              fullAccess: vue.ref(true),
            }),
          },
          '../composables/useLatestRequest': {
            useLatestRequest: () => {
              let token = 0
              return {
                next: () => ++token,
                isCurrent: (t) => t === token,
                invalidate: () => {
                  token += 1
                },
              }
            },
          },
          '../composables/useToast': { useToast: () => ({ ok() {}, err() {} }) },
        })

        const inst = mountSetup(comp, { open: false, initialSeq: 0 })
        inst.props.open = true
        inst.props.initialSeq = 1
        await new Promise((r) => setTimeout(r, 15))

        // 1. Pending un-added customSpeciesDb with comma/newline is flushed and split on submit
        inst.state.samples.value = 'SAM-001'
        inst.state.customSpeciesDb.value = 'marker:cpin, ani:ref\nsourmash:gtdb'
        await inst.state.submit()
        assert.deepEqual(submittedPayloads[0].species_db, ['marker:cpin', 'ani:ref', 'sourmash:gtdb'])
        assert.equal(inst.state.customSpeciesDb.value, '')

        // 2. addCustomSpeciesDb splits & deduplicates
        inst.state.customSpeciesDb.value = 'ani:ref, mash:custom'
        inst.state.addCustomSpeciesDb()
        assert.deepEqual(inst.state.speciesDbs.value, [
          'marker:cpin',
          'ani:ref',
          'sourmash:gtdb',
          'mash:custom',
        ])

        // 3. Failed reload clears stale gsideDatabases & pipelines
        inst.props.open = false
        await vue.nextTick()
        failPanels = true
        inst.props.open = true
        inst.props.initialSeq = 2
        await new Promise((r) => setTimeout(r, 15))
        assert.deepEqual(inst.state.gsideDatabases.value, [])
        assert.deepEqual(inst.state.pipelines.value, [])

        // 4. Transient speciesSummary error does not permanently lock out retries on reopen
        inst.state.taskType.value = 'curate'
        await new Promise((r) => setTimeout(r, 15))
        assert.equal(speciesCalls, 1)
        assert.equal(inst.state.speciesOptions.value.length, 0)

        failSpecies = false
        inst.props.open = false
        await vue.nextTick()
        inst.props.open = true
        inst.props.initialSeq = 3
        await vue.nextTick()
        inst.state.taskType.value = 'curate'
        await new Promise((r) => setTimeout(r, 15))
        assert.equal(speciesCalls, 2)
        assert.equal(inst.state.speciesOptions.value.length, 1)
        assert.equal(inst.state.speciesOptions.value[0].value, 'Salmonella enterica')

        inst.unmount()
      },
    )
  })
})

describe('W11-S19-4: ChatWorkspace instant auto-scroll & auth-gated SSE', () => {
  it('keeps pinnedBottom across large chunks without smooth-scroll unpinning and gates SSE/backfill on auth permissions', async () => {
    let ensureStreamCalls = 0
    const backfillCalls = []
    const authRef = vue.ref({ enabled: true, authenticated: false })
    const perms = vue.ref(new Set())
    const messages = vue.ref([
      {
        message_id: 'm0',
        session_id: 's1',
        role: 'assistant',
        content: 'init',
        thinking: '',
        tool_calls: [],
        cards: [{ kind: 'bacmap.task_ref', task_id: 't-1' }],
      },
    ])
    const activeSessionId = vue.ref('s1')
    const loadingSession = vue.ref(false)
    const chatMock = {
      config: vue.ref({ enabled: true, backends: [] }),
      sessions: vue.ref([]),
      sessionsLoading: vue.ref(false),
      sessionsHasMore: vue.ref(false),
      activeSessionId,
      messages,
      streaming: vue.ref(false),
      sessionCreating: vue.ref(false),
      queueWaiting: vue.ref(false),
      activeStep: vue.ref(null),
      runtimeMeta: vue.ref(null),
      selectedBackendId: vue.ref(''),
      includePageContext: vue.ref(true),
      error: vue.ref(''),
      loadingSession,
      effectivePageContext: () => null,
    }
    const taskEventsMock = {
      states: vue.reactive({}),
      ensureStream: () => {
        ensureStreamCalls += 1
        return Promise.resolve()
      },
      backfill: (id) => {
        backfillCalls.push(id)
        return Promise.resolve()
      },
    }

    await withGlobals(
      { window: { addEventListener() {}, removeEventListener() {} } },
      async () => {
        const { comp, source } = compileComponentSetup('ChatWorkspace.vue', {
          'vue-router': {
            useRoute: () => ({ path: '/chat', fullPath: '/chat', meta: {} }),
            useRouter: () => ({ push() {}, resolve: () => ({}) }),
          },
          './Icon.vue': {},
          './ChatPlanCard.vue': {},
          './ChatFigureCard.vue': {},
          './ChatUiActionCard.vue': {},
          './ChatDataCard.vue': {},
          './TaskProgressSteps.vue': {},
          '../api': { api: {} },
          '../lib/markdown': { renderSafeMarkdown: (t) => t },
          '../lib/navigation': { consoleBase: () => '/console', consoleRootPath: () => '/console/' },
          '../composables/useAuth': {
            useAuth: () => ({
              auth: authRef,
              hasPermission: (p) => perms.value.has(p),
            }),
          },
          '../composables/useChat': { useChat: () => chatMock },
          '../composables/useTaskEvents': { useTaskEvents: () => taskEventsMock },
          '../lib/format': { shortId: (s) => s },
        })

        // .ws__feed must not enforce scroll-behavior: smooth (causes mid-animation unpin loop)
        assert.doesNotMatch(source, /\.ws__feed\s*\{[^}]*scroll-behavior:\s*smooth/s)

        const inst = mountSetup(comp, { mode: 'page' })
        // Unauthenticated -> zero SSE/backfill calls
        assert.equal(ensureStreamCalls, 0)
        assert.deepEqual(backfillCalls, [])

        // Once authenticated with data.read -> SSE & backfill activate
        perms.value = new Set(['data.read'])
        authRef.value = { enabled: true, authenticated: true }
        await vue.nextTick()
        assert.equal(ensureStreamCalls, 1)
        assert.deepEqual(backfillCalls, ['t-1'])

        // Programmatic scroll keeps pinnedBottom=true across large chunks & session load
        let currentScrollTop = 0
        let currentScrollHeight = 600
        const clientHeight = 600
        const scrollTargets = []
        const feedEl = {
          clientHeight,
          get scrollHeight() {
            return currentScrollHeight
          },
          get scrollTop() {
            return currentScrollTop
          },
          set scrollTop(target) {
            const clamped = Math.max(0, Math.min(target, currentScrollHeight - clientHeight))
            currentScrollTop = clamped
            scrollTargets.push({ top: clamped, behavior: 'setter' })
            inst.state.onScroll()
          },
          scrollTo(opts) {
            const top = typeof opts === 'object' ? opts.top : opts
            const behavior = typeof opts === 'object' ? opts.behavior : 'auto'
            const clamped = Math.max(0, Math.min(top, currentScrollHeight - clientHeight))
            currentScrollTop = clamped
            scrollTargets.push({ top: clamped, behavior })
            inst.state.onScroll()
          },
        }
        inst.state.feed.value = feedEl
        await vue.nextTick()

        // Large card/chunk arrives (+400px)
        currentScrollHeight = 1000
        messages.value = [
          {
            message_id: 'm1',
            session_id: 's1',
            role: 'assistant',
            content: 'A'.repeat(200),
            thinking: '',
            tool_calls: [{ id: 'tc1', name: 'q', args: '', result: '', done: false }],
            cards: [{ kind: 'bacmap.plan_card' }],
          },
        ]
        await vue.nextTick()
        await vue.nextTick()
        assert.equal(inst.state.pinnedBottom.value, true)
        assert.equal(currentScrollTop, 400)
        assert.equal(scrollTargets[scrollTargets.length - 1].behavior, 'instant')

        // Subsequent tool-call result growth also auto-scrolls while pinned
        currentScrollHeight = 1400
        messages.value[0].tool_calls[0].result = 'R'.repeat(300)
        await vue.nextTick()
        await vue.nextTick()
        assert.equal(currentScrollTop, 800)

        // Session load completion (loadingSession true -> false) scrolls to bottom
        loadingSession.value = true
        await vue.nextTick()
        currentScrollTop = 0
        currentScrollHeight = 2000
        loadingSession.value = false
        await vue.nextTick()
        await vue.nextTick()
        assert.equal(inst.state.pinnedBottom.value, true)
        assert.equal(currentScrollTop, 1400)

        inst.unmount()
      },
    )
  })
})

describe('W11-S19-5: CurateCandidatePanel saveEdit guards, unmount cancellation & row key isolation', () => {
  it('blocks unauthorized/duplicate saveEdit, cancels waitForTask on unmount, isolates same-isolate rows, and guards switchRepresentative while loading', async () => {
    const waitOptsList = []
    const resolveWaits = []
    let saveApiCalls = 0
    let toastOkCalls = 0
    const canWrite = vue.ref(false)

    const { comp, source } = compileComponentSetup('CurateCandidatePanel.vue', {
      'vue-router': { RouterLink: {} },
      './Icon.vue': {},
      '../api': {
        api: {
          saveIsolateMetadata: async () => {
            saveApiCalls += 1
            return { task_id: `meta-task-${saveApiCalls}` }
          },
        },
      },
      '../lib/tasks': {
        waitForTask: (_id, opts) => {
          waitOptsList.push(opts)
          return new Promise((r) => {
            resolveWaits.push(r)
          })
        },
      },
      '../lib/metadata': {
        METADATA_FIELD_LABELS: { isolation_date: '分离日期' },
        metadataFieldKind: () => 'date',
        validateMetadataValue: () => '',
      },
      '../composables/useAuth': { useAuth: () => ({ hasPermission: () => canWrite.value }) },
      '../composables/useToast': {
        useToast: () => ({
          ok: () => {
            toastOkCalls += 1
          },
        }),
      },
    })

    const row1 = { isolate_id: 'ISO-1', strain_id: 'S-1', reason: 'metadata_ok', missing: ['isolation_date'] }
    const row2 = { isolate_id: 'ISO-1', strain_id: 'S-2', reason: 'metadata_ok', missing: ['isolation_date'] }
    const view = {
      scope: {},
      n_scanned: 2,
      n_strains: 0,
      n_excluded: 2,
      n_superseded: 0,
      computed_in_ms: 10,
      gate: { gate: 'g', verdict: 'reject', problems: ['empty_candidate'], manifest_sha256: '' },
      strains: [],
      excluded: [row1, row2],
      superseded: [],
      representative_runs: {
        'ISO-1': { dataset_id: 'S-1', alternatives: ['S-2'], reason: 'latest', run_id: 'r1' },
      },
    }

    const inst = mountSetup(comp, { view, interactive: true, loading: true })

    // 1. switchRepresentative ignored while loading
    inst.state.switchRepresentative('ISO-1', 'S-2')
    assert.equal(inst.emitted.filter(([e]) => e === 'update:scope').length, 0)

    // 2. editing key distinguishes two datasets belonging to the same isolate
    inst.state.startEdit(row1)
    assert.equal(inst.state.editing.value, 'ISO-1:S-1')
    assert.doesNotMatch(source, /v-if="editing === row\.isolate_id"/)
    inst.state.draft.value.isolation_date = '2026-01-01'

    // 3. saveEdit blocked when lacking record.write permission
    await inst.state.saveEdit(row1)
    assert.equal(saveApiCalls, 0)

    // 4. Concurrent double saveEdit triggers only ONE write request and passes shouldCancel
    canWrite.value = true
    const p1 = inst.state.saveEdit(row1)
    const p2 = inst.state.saveEdit(row1)
    await vue.nextTick()
    await vue.nextTick()
    assert.equal(saveApiCalls, 1)
    assert.equal(waitOptsList.length, 1)
    assert.equal(typeof waitOptsList[0]?.shouldCancel, 'function')
    assert.equal(waitOptsList[0].shouldCancel(), false)

    // 5. Unmounting flips shouldCancel() to true and suppresses post-unmount toast & refresh
    inst.unmount()
    assert.equal(waitOptsList[0].shouldCancel(), true)
    resolveWaits[0]({ outcome: 'succeeded', taskId: 'meta-task-1', task: null, reason: '', awaitingApproval: false })
    await Promise.all([p1, p2])
    assert.equal(toastOkCalls, 0)
    assert.equal(inst.emitted.filter(([e]) => e === 'refresh').length, 0)
  })
})
