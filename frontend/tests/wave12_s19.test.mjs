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

function resolveFrontendSrcPath(relPath) {
  const fromRepoRoot = path.resolve(process.cwd(), 'frontend/src', relPath)
  if (fs.existsSync(fromRepoRoot)) return fromRepoRoot
  return path.resolve(process.cwd(), 'src', relPath)
}

const req = createRequire(resolveFrontendPkg())
const sfc = req('@vue/compiler-sfc')
const ts = req('typescript')
const vue = req('vue')

function loadTsModule(relPath, mocks) {
  const fullPath = resolveFrontendSrcPath(relPath)
  const source = fs.readFileSync(fullPath, 'utf8')
  const js = ts.transpileModule(source, {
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
    throw new Error(`Unmocked import ${spec} in ${relPath}`)
  }
  new Function('require', 'module', 'exports', js)(customRequire, mod, mod.exports)
  return mod.exports
}

function compileComponent(filename, mocks, { withTemplate = false } = {}) {
  const fullPath = resolveComponentPath(filename)
  const source = fs.readFileSync(fullPath, 'utf8')
  const { descriptor } = sfc.parse(source, { filename: fullPath })
  const compiled = sfc.compileScript(descriptor, {
    id: filename,
    inlineTemplate: false,
  })
  let renderFn = null
  if (withTemplate && descriptor.template) {
    const tpl = sfc.compileTemplate({
      source: descriptor.template.content,
      filename: fullPath,
      id: filename,
      compilerOptions: { bindingMetadata: compiled.bindings },
    })
    const tplJs = ts.transpileModule(tpl.code, {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        esModuleInterop: true,
      },
    }).outputText
    const tplMod = { exports: {} }
    new Function('require', 'module', 'exports', tplJs)(
      (spec) => {
        if (spec === 'vue') return vue
        throw new Error(`Unmocked template import ${spec}`)
      },
      tplMod,
      tplMod.exports,
    )
    renderFn = tplMod.exports.render
  }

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
  new Function('require', 'module', 'exports', js)(customRequire, mod, mod.exports)
  const comp = mod.exports.default
  if (renderFn) comp.render = renderFn
  return { comp, source }
}

function makeNode(tag) {
  return {
    tag,
    props: {},
    children: [],
    parentNode: null,
    text: '',
    value: '',
    addEventListener() {},
    removeEventListener() {},
    getRootNode: () => ({ activeElement: null }),
    hasAttribute: () => false,
    setAttribute() {},
    focus() {},
  }
}

function mountComponent(comp, initialProps = {}, { renderTree = false } = {}) {
  const emitted = []
  const teleportBody = makeNode('body')
  const renderer = vue.createRenderer({
    patchProp(el, key, _prev, next) {
      el.props[key] = next
    },
    insert(child, parent, anchor) {
      child.parentNode = parent
      const idx = anchor ? parent.children.indexOf(anchor) : -1
      if (idx >= 0) parent.children.splice(idx, 0, child)
      else parent.children.push(child)
    },
    remove(child) {
      const parent = child.parentNode
      if (!parent) return
      const idx = parent.children.indexOf(child)
      if (idx >= 0) parent.children.splice(idx, 1)
      child.parentNode = null
    },
    createElement: (tag) => makeNode(tag),
    createText: (text) => ({ tag: '#text', text, props: {}, children: [], parentNode: null }),
    createComment: (text) => ({ tag: '#comment', text, props: {}, children: [], parentNode: null }),
    setText(node, text) {
      node.text = text
    },
    setElementText(el, text) {
      el.children = [{ tag: '#text', text, props: {}, children: [], parentNode: null }]
    },
    parentNode: (node) => node.parentNode ?? null,
    nextSibling(node) {
      const siblings = node.parentNode?.children
      if (!siblings) return null
      const idx = siblings.indexOf(node)
      return idx >= 0 && idx + 1 < siblings.length ? siblings[idx + 1] : null
    },
    querySelector: () => teleportBody,
  })

  let setupState = null
  let exposed = null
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
    render: renderTree && comp.render ? comp.render : () => null,
  })

  const Host = vue.defineComponent({
    setup() {
      return () => vue.h(Child, reactiveProps)
    },
  })

  const root = makeNode('root')
  const app = renderer.createApp(Host)
  app.mount(root)
  return {
    state: setupState,
    props: reactiveProps,
    emitted,
    root,
    teleportBody,
    get exposed() {
      return exposed
    },
    unmount: () => app.unmount(),
  }
}

function collectNodes(node, pred, out = []) {
  if (!node) return out
  if (pred(node)) out.push(node)
  for (const child of node.children ?? []) collectNodes(child, pred, out)
  return out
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
  return Promise.resolve().then(fn).finally(restore)
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function flushMicrotasks(rounds = 5) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve()
  }
  await vue.nextTick()
}

describe('W12-S19-1: RunPicker stale selection, scanRuns cancellation & reactive excludeRunId', () => {
  it('clears stale selected on modelValue switch, cancels scanRuns on close/pick, and reactively filters excludeRunId', async () => {
    const runA = { run_id: 'run-A', started_at: '2026-01-01T00:00:00Z', strain_ids: ['S1'], usable: true }
    const runB = { run_id: 'run-B', started_at: '2026-01-02T00:00:00Z', strain_ids: ['S2'], usable: true }
    const runC = { run_id: 'run-C', started_at: '2026-01-03T00:00:00Z', strain_ids: ['S3'], usable: true }

    const getRunBDef = deferred()
    const page1Def = deferred()
    const runsPageCalls = []
    let failGetRunC = true

    const mockApi = {
      getRun: async (id) => {
        if (id === 'run-A') return runA
        if (id === 'run-B') return getRunBDef.promise
        if (id === 'run-C' && failGetRunC) throw new Error('404')
        return runC
      },
      runsPage: async (offset, limit) => {
        runsPageCalls.push({ offset, limit })
        if (runsPageCalls.length === 1) return page1Def.promise
        return { items: [runA, runB, runC], total: 3 }
      },
    }

    const runsLib = loadTsModule('lib/runs.ts', { '../api': { api: mockApi } })
    const { comp } = compileComponent('RunPicker.vue', {
      './Icon.vue': {},
      '../api': { api: mockApi },
      '../lib/format': { fmtTime: (s) => s, shortId: (s) => s },
      '../lib/runs': runsLib,
    })

    const inst = mountComponent(comp, { modelValue: 'run-A', excludeRunId: '' })
    await flushMicrotasks()
    assert.equal(inst.state.selected.value?.run_id, 'run-A')

    // 1. Switching modelValue to run-B while getRun('run-B') is pending immediately clears stale run-A
    inst.props.modelValue = 'run-B'
    await flushMicrotasks()
    assert.equal(inst.state.selected.value, null)

    // Switching again to run-C (which fails) while run-B resolves late: stale run-B must NOT overwrite run-C
    inst.props.modelValue = 'run-C'
    await flushMicrotasks()
    getRunBDef.resolve(runB)
    await flushMicrotasks()
    assert.equal(inst.state.selected.value, null)

    // 2. Picking a run mid-scan cancels scanRuns immediately so page 2 is never fetched
    inst.state.open.value = true
    inst.state.query.value = 'NO_MATCH'
    const scanPromise = inst.state.searchAll()
    await flushMicrotasks()
    assert.equal(runsPageCalls.length, 1)

    inst.state.pick('run-A')
    assert.equal(inst.state.open.value, false)
    assert.equal(inst.state.loading.value, false)

    page1Def.resolve({
      items: Array.from({ length: 200 }, (_, i) => ({
        run_id: `other-${i}`,
        strain_ids: ['X'],
        usable: true,
      })),
      total: 400,
    })
    await scanPromise
    await flushMicrotasks()
    assert.equal(runsPageCalls.length, 1, 'page 2 must NOT be fetched after pick/close')

    // 3. Dynamic excludeRunId reactively hides and restores runs without refetching
    inst.state.open.value = true
    await inst.state.loadInitial()
    assert.deepEqual(
      inst.state.visibleRuns.value.map((r) => r.run_id),
      ['run-A', 'run-B', 'run-C'],
    )
    inst.props.excludeRunId = 'run-C'
    await vue.nextTick()
    assert.deepEqual(
      inst.state.visibleRuns.value.map((r) => r.run_id),
      ['run-A', 'run-B'],
    )
    inst.props.excludeRunId = 'run-A'
    await vue.nextTick()
    assert.deepEqual(
      inst.state.visibleRuns.value.map((r) => r.run_id),
      ['run-B', 'run-C'],
    )

    inst.unmount()
  })
})

describe('W12-S19-2: SpecimenDrawer unmount/reopen cancellation, assign re-entrancy & partial-failure link', () => {
  it('cancels waitForTask on unmount/reopen, blocks duplicate assign POSTs, and renders recovery link when metadata fails', async () => {
    let getTaskCalls = 0
    let saveMetaCalls = 0
    let assignCalls = 0
    let getTaskGate = deferred()
    const assignDef = deferred()
    let failMeta = false

    const mockApi = {
      createSpecimen: async () => ({ task_id: 'task-create-1' }),
      getTask: async (id) => {
        getTaskCalls += 1
        return getTaskGate.promise.then((state) => ({ task_id: id, state, message: '' }))
      },
      saveSpecimenMetadata: async () => {
        saveMetaCalls += 1
        if (failMeta) throw new Error('metadata write failed')
        return { task_id: 'task-meta-1' }
      },
      assignSpecimen: async () => {
        assignCalls += 1
        return assignDef.promise
      },
      proposeWetlab: async () => ({}),
    }

    const tasksLib = loadTsModule('lib/tasks.ts', { '../api': { api: mockApi } })
    const RouterLinkStub = vue.defineComponent({
      name: 'RouterLink',
      props: ['to'],
      setup(props, { slots }) {
        return () => vue.h('a', { href: props.to }, slots.default?.())
      },
    })

    await withGlobals(
      {
        Document: class Document {},
        ShadowRoot: class ShadowRoot {},
        HTMLElement: class HTMLElement {},
        window: { addEventListener() {}, removeEventListener() {} },
        document: { activeElement: null },
      },
      async () => {
        const { comp } = compileComponent(
          'SpecimenDrawer.vue',
          {
            'vue-router': { RouterLink: RouterLinkStub },
            './Icon.vue': vue.defineComponent({ render: () => null }),
            '../api': { api: mockApi },
            '../lib/tasks': tasksLib,
          },
          { withTemplate: true },
        )

        // 1. Unmount while waitForTask is awaiting poll #1 cancels polling & skips post-unmount metadata write + emit
        const instA = mountComponent(comp, {
          open: true,
          isolates: [],
          canWrite: true,
          canPropose: false,
        })
        instA.state.createForm.value = {
          specimen_id: 'SP-001',
          origin: 'hospital',
          note: '',
          sample_type: 'stool',
        }
        const createP = instA.state.create()
        await flushMicrotasks()
        assert.equal(getTaskCalls, 1)

        instA.unmount()
        getTaskGate.resolve('succeeded')
        await createP
        assert.equal(getTaskCalls, 1, 'no additional polls after unmount')
        assert.equal(saveMetaCalls, 0, 'saveSpecimenMetadata must not run after unmount')
        assert.equal(instA.emitted.filter(([e]) => e === 'done').length, 0)

        // 2. Concurrent double assign() sends only ONE POST request
        const instB = mountComponent(comp, {
          open: true,
          isolates: [{ isolate_id: 'ISO-1', specimen_id: null }],
          canWrite: true,
          canPropose: false,
        })
        instB.state.assignForm.value = { specimen_id: 'SP-001', datasets: 'DS-1' }
        const p1 = instB.state.assign()
        const p2 = instB.state.assign()
        await flushMicrotasks()
        assert.equal(assignCalls, 1)
        assignDef.resolve({ updated: 1, missing: [] })
        await Promise.all([p1, p2])
        assert.equal(instB.state.busy.value, false)
        instB.unmount()

        // 3. Reopening while previous create() is awaiting invalidates the old run so its finally cannot clobber new state
        getTaskGate = deferred()
        const instC = mountComponent(comp, {
          open: true,
          isolates: [],
          canWrite: true,
          canPropose: false,
        })
        instC.state.createForm.value = {
          specimen_id: 'SP-OLD',
          origin: 'hospital',
          note: '',
          sample_type: 'stool',
        }
        const oldCreate = instC.state.create()
        await flushMicrotasks()
        assert.equal(instC.state.busy.value, true)

        instC.props.open = false
        await vue.nextTick()
        instC.props.open = true
        await vue.nextTick()
        instC.state.busy.value = true // simulate new in-flight action in reopened session
        getTaskGate.resolve('succeeded')
        await oldCreate
        assert.equal(instC.state.busy.value, true, 'stale create() finally must not clobber reopened busy state')
        assert.equal(saveMetaCalls, 0, 'stale create() must not fire saveSpecimenMetadata after reopen')
        instC.unmount()

        // 4. Partial failure (createSpecimen ok, saveSpecimenMetadata fails): rendered tree includes specimen detail link
        failMeta = true
        getTaskGate = deferred()
        getTaskGate.resolve('succeeded')
        const instD = mountComponent(
          comp,
          {
            open: true,
            isolates: [],
            canWrite: true,
            canPropose: false,
          },
          { renderTree: true },
        )
        instD.state.createForm.value = {
          specimen_id: 'SP#002',
          origin: 'hospital',
          note: '',
          sample_type: 'stool',
        }
        await instD.state.create()
        await vue.nextTick()
        assert.equal(instD.state.createdSpecimenId.value, 'SP#002')
        assert.equal(instD.state.message.value, '')
        const links = collectNodes(instD.teleportBody, (n) => n.tag === 'a')
        assert.ok(
          links.some((a) => a.props.href === '/specimens/SP%23002'),
          'recovery link to created specimen must render even when message is empty',
        )
        instD.unmount()
      },
    )
  })
})

describe('W12-S19-3: CommandPalette immediate focus, stale-open guard, reactive recents, parallel search & encoding', () => {
  it('focuses immediately, ignores stale listTasks, refreshes recentItems, runs parallel encoded searches, and stops Escape propagation', async () => {
    const store = new Map()
    const listTasksCalls = []
    let searchPageStarted = false
    let searchIdentityStarted = false
    const searchPageDef = deferred()
    const searchIdentityDef = deferred()
    const pushed = []

    const mockApi = {
      listTasks: async () => {
        const d = deferred()
        listTasksCalls.push(d)
        return d.promise
      },
      searchPage: async () => {
        searchPageStarted = true
        return searchPageDef.promise
      },
      searchIdentityPage: async () => {
        searchIdentityStarted = true
        return searchIdentityDef.promise
      },
    }

    const { comp } = compileComponent('CommandPalette.vue', {
      'vue-router': { useRouter: () => ({ push: (to) => pushed.push(to) }) },
      './Icon.vue': {},
      './StatusBadge.vue': {},
      './SpeciesName.vue': {},
      '../api': { api: mockApi },
      '../lib/format': {
        displaySpecies: (s) => s,
        shortId: (s) => s,
        taskTypeLabel: (s) => s,
      },
      '../lib/storage': {
        safeGetStorage: (k) => store.get(k) ?? null,
        safeSetStorage: (k, v) => store.set(k, v),
      },
    })

    const inst = mountComponent(comp, {
      open: false,
      navItems: [
        { to: '/tasks', label: '任务', icon: 'tasks' },
        { to: '/plans', label: '计划', icon: 'plans' },
      ],
    })
    let focusCount = 0
    inst.state.input.value = {
      focus() {
        focusCount += 1
      },
    }

    // 1. Focus runs immediately on open without waiting for api.listTasks(200)
    inst.props.open = true
    await flushMicrotasks()
    assert.equal(listTasksCalls.length, 1)
    assert.equal(focusCount, 1, 'input.focus() must run before listTasks settles')

    // 2. Stale listTasks from an earlier open cannot overwrite newer session's taskRows
    inst.props.open = false
    await vue.nextTick()
    inst.props.open = true
    await flushMicrotasks()
    assert.equal(listTasksCalls.length, 2)

    listTasksCalls[1].resolve([{ task_id: 'task-fresh-0001', task_type: 'analyze', state: 'running' }])
    await flushMicrotasks()
    assert.equal(inst.state.taskRows.value[0].task_id, 'task-fresh-0001')

    listTasksCalls[0].resolve([{ task_id: 'task-stale-9999', task_type: 'analyze', state: 'failed' }])
    await flushMicrotasks()
    assert.equal(inst.state.taskRows.value[0].task_id, 'task-fresh-0001')

    // 3. Picking an item without typing refreshes recentItems reactively
    assert.equal(inst.state.recentItems.value.length, 0)
    inst.state.pick(inst.state.pageItems.value[0])
    assert.equal(pushed[0], '/tasks')
    assert.equal(inst.state.recentItems.value.length, 1)
    assert.equal(inst.state.recentItems.value[0].to, '/tasks')

    // 4. Remote searches run concurrently and encode special characters in IDs
    inst.state.query.value = 'S#1'
    const searchP = inst.state.searchRemote()
    await vue.nextTick()
    assert.equal(searchPageStarted, true)
    assert.equal(searchIdentityStarted, true, 'searchIdentityPage must start concurrently with searchPage')

    searchPageDef.resolve({
      items: [{ sample_id: 'S#1/2?x=1', st: 'ST1', verdict: 'E_coli' }],
    })
    searchIdentityDef.resolve({
      specimens: [{ specimen_id: 'SP#1/A', species: '' }],
      isolates: [{ isolate_id: 'ISO?1', species: '' }],
    })
    await searchP
    assert.equal(inst.state.samples.value[0].to, '/samples/S%231%2F2%3Fx%3D1')
    assert.equal(inst.state.specimens.value[0].to, '/specimens/SP%231%2FA')
    assert.equal(inst.state.isolates.value[0].to, '/isolates/ISO%3F1')

    // 5. Escape stops propagation so underlying drawers/dialogs are not closed simultaneously
    let stopped = false
    let prevented = false
    inst.state.onInputKey({
      key: 'Escape',
      preventDefault() {
        prevented = true
      },
      stopPropagation() {
        stopped = true
      },
    })
    assert.equal(prevented, true)
    assert.equal(stopped, true)

    inst.unmount()
  })
})

describe('W12-S19-4: KeyValueEditor prop reactivity, rename/boolean coercion safety & prototype guard', () => {
  it('syncs external modelValue updates without clobbering self-edits, avoids corrupting renamed/boolean rows, and skips prototype keys', async () => {
    const { comp } = compileComponent('KeyValueEditor.vue', {
      './Icon.vue': {},
    })

    const inst = mountComponent(comp, {
      modelValue: {
        is_resistant: true,
        count: 5,
      },
    })

    // 1. Self-emitted update passed back via reactive v-model does NOT drop an empty in-progress row
    inst.state.addRow()
    assert.equal(inst.state.rows.value.length, 3)
    inst.state.rows.value[1].value = '42'
    inst.state.emitValue()
    const selfEmitted = inst.emitted[inst.emitted.length - 1][1]
    assert.strictEqual(selfEmitted.count, 42)
    // Simulate Vue reactive parent assigning v-model (reactive wrapper around emitted object)
    inst.props.modelValue = selfEmitted
    await vue.nextTick()
    assert.equal(inst.state.rows.value.length, 3, 'in-progress empty row must survive self-emitted v-model echo')

    // 2. External replacement of modelValue resyncs rows completely
    inst.props.modelValue = { is_resistant: true, count: 5 }
    await vue.nextTick()
    assert.deepEqual(
      inst.state.rows.value.map((r) => r.key),
      ['is_resistant', 'count'],
    )

    // 3. Non-boolean text on boolean row stays text; 'false' -> false; 'true' -> true
    inst.state.rows.value[0].value = 'unknown'
    inst.state.emitValue()
    assert.strictEqual(inst.emitted[inst.emitted.length - 1][1].is_resistant, 'unknown')
    inst.state.rows.value[0].value = 'false'
    inst.state.emitValue()
    assert.strictEqual(inst.emitted[inst.emitted.length - 1][1].is_resistant, false)

    // 4. Renaming boolean/numeric keys disables old-type coercion
    inst.state.rows.value[0].key = 'notes'
    inst.state.rows.value[0].value = 'clinical isolate'
    inst.state.rows.value[1].key = 'zip_code'
    inst.state.rows.value[1].value = '00123'
    inst.state.emitValue()
    const renamedOut = inst.emitted[inst.emitted.length - 1][1]
    assert.strictEqual(renamedOut.notes, 'clinical isolate')
    assert.strictEqual(renamedOut.zip_code, '00123')

    // 5. Reserved prototype keys are skipped and never pollute prototype
    inst.state.addRow()
    const protoRow = inst.state.rows.value[inst.state.rows.value.length - 1]
    protoRow.key = '__proto__'
    protoRow.originalKey = '__proto__'
    protoRow.original = { a: 1 }
    protoRow.value = '{"polluted":true}'
    inst.state.emitValue()
    const safeOut = inst.emitted[inst.emitted.length - 1][1]
    assert.equal(Object.prototype.hasOwnProperty.call(safeOut, '__proto__'), false)
    assert.equal(safeOut.polluted, undefined)

    inst.unmount()
  })
})

describe('W12-S19-5: AppShell auth-drop race, unmount guard, modal shortcut isolation & bounded toast dedup', () => {
  it('ignores stale pendingApprovals & post-unmount capabilities, blocks shortcuts over open modals, and bounds handledTaskStates', async () => {
    const statsDef = deferred()
    const capDef = deferred()
    let chatInitCalls = 0
    let toastOkCalls = 0
    const winListeners = new Map()
    let domModalOpen = false

    const authRef = vue.ref({ enabled: true, authenticated: true, operator: 'admin' })
    const isManagerRef = vue.ref(true)
    const taskDrawerOpenRef = vue.ref(false)

    await withGlobals(
      {
        HTMLElement: class HTMLElement {},
        navigator: { platform: 'Linux' },
        window: {
          scrollY: 0,
          addEventListener(type, fn) {
            winListeners.set(type, fn)
          },
          removeEventListener(type, fn) {
            if (winListeners.get(type) === fn) winListeners.delete(type)
          },
          location: { assign() {} },
        },
        document: {
          activeElement: null,
          querySelector: (sel) => (domModalOpen && sel === '[aria-modal="true"]' ? {} : null),
        },
      },
      async () => {
        const { comp } = compileComponent('AppShell.vue', {
          'vue-router': {
            RouterLink: {},
            RouterView: {},
            useRoute: () => ({ path: '/', fullPath: '/', meta: { title: '仪表盘' } }),
          },
          './Icon.vue': {},
          './ToastHost.vue': {},
          './ChatDrawer.vue': {},
          './TaskDrawer.vue': {},
          './BrandMark.vue': {},
          './SettingsDialog.vue': {},
          './LoginDialog.vue': {},
          './CommandPalette.vue': {},
          './Popover.vue': {},
          '../api': {
            api: {
              capabilities: () => capDef.promise,
              stats: () => statsDef.promise,
              logout: async () => {},
            },
          },
          '../lib/navigation': { consoleLoginPath: () => '/login' },
          '../lib/storage': { safeGetStorage: () => null, safeSetStorage() {} },
          '../composables/useToast': {
            useToast: () => ({
              ok() {
                toastOkCalls += 1
              },
              err() {},
            }),
          },
          '../composables/useChat': {
            useChat: () => ({
              config: vue.ref({ enabled: true }),
              drawerOpen: vue.ref(false),
              unreadCount: vue.ref(0),
              toggleDrawer() {},
              init: () => {
                chatInitCalls += 1
              },
            }),
          },
          '../composables/useAuth': {
            useAuth: () => ({
              auth: authRef,
              isManager: isManagerRef,
              hasPermission: () => true,
              ensureAuth: async () => {},
            }),
          },
          '../composables/useTheme': {
            useTheme: () => ({ resolved: vue.ref('light'), setTheme() {} }),
          },
          '../composables/useBreadcrumbs': { activeCrumbs: () => [] },
          '../composables/useTaskDrawer': {
            useTaskDrawer: () => ({
              open: taskDrawerOpenRef,
              initial: vue.ref({}),
              seq: vue.ref(0),
              openTaskDrawer() {},
              closeTaskDrawer() {},
              notifyCreated() {},
            }),
          },
          '../composables/useTaskEvents': {
            useTaskEvents: () => ({
              ensureStream: async () => {},
              closeTaskEvents() {},
              onTaskStateEvent: () => () => {},
            }),
          },
        })

        const inst = mountComponent(comp, {})
        let isUnmounted = false
        try {
          await flushMicrotasks()

          // 1. De-authenticating while api.stats() is in-flight keeps pendingApprovals === 0
          authRef.value = { enabled: true, authenticated: false, operator: '' }
          isManagerRef.value = false
          await vue.nextTick()
          assert.equal(inst.state.pendingApprovals.value, 0)

          statsDef.resolve({ tasks: { by_state: { awaiting_approval: 5 } } })
          await flushMicrotasks()
          assert.equal(inst.state.pendingApprovals.value, 0)

          // 2. '/' and Ctrl+K are blocked while LoginDialog / SettingsDialog / TaskDrawer / aria-modal is open
          const keydown = winListeners.get('keydown')
          const fireKey = (opts) =>
            keydown({
              ctrlKey: false,
              metaKey: false,
              altKey: false,
              defaultPrevented: false,
              target: { tagName: 'BUTTON', isContentEditable: false },
              preventDefault() {},
              ...opts,
            })

          inst.state.loginOpen.value = true
          fireKey({ key: '/' })
          fireKey({ key: 'k', ctrlKey: true })
          assert.equal(inst.state.paletteOpen.value, false)
          inst.state.loginOpen.value = false

          domModalOpen = true
          fireKey({ key: '/' })
          fireKey({ key: 'k', ctrlKey: true })
          assert.equal(inst.state.paletteOpen.value, false)
          domModalOpen = false

          // 3. Ctrl+/ and defaultPrevented Escape do not trigger palette shortcuts
          fireKey({ key: '/', ctrlKey: true })
          assert.equal(inst.state.paletteOpen.value, false)

          fireKey({ key: '/' })
          assert.equal(inst.state.paletteOpen.value, true)
          fireKey({ key: 'Escape', defaultPrevented: true })
          assert.equal(inst.state.paletteOpen.value, true)
          fireKey({ key: 'Escape', defaultPrevented: false })
          assert.equal(inst.state.paletteOpen.value, false)

          // 4. handledTaskStates is bounded (<= 500 entries)
          for (let i = 0; i < 600; i += 1) {
            inst.state.onTaskStateToast({ task_id: `t-${i}`, payload: { state: 'succeeded' } })
          }
          assert.equal(toastOkCalls, 600)
          assert.ok(inst.state.handledTaskStates.size <= 500)

          // 5. Post-unmount capabilities() does NOT call chat.init()
          inst.unmount()
          isUnmounted = true
          capDef.resolve({ bacmap_version: '1.10.112', agent_embeds: [], chat: { enabled: true } })
          await flushMicrotasks()
          assert.equal(chatInitCalls, 0)
        } finally {
          if (!isUnmounted) inst.unmount()
        }
      },
    )
  })
})
