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
const vueRouter = req('vue-router')

function loadTsModule(relPath, mocks = {}) {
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
    if (spec === 'vue-router') return vueRouter
    throw new Error(`Unmocked import ${spec} in ${relPath}`)
  }
  new Function('require', 'module', 'exports', js)(customRequire, mod, mod.exports)
  return mod.exports
}

function compileComponent(filename, mocks = {}, { withTemplate = true } = {}) {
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
    if (spec === 'vue-router') return vueRouter
    throw new Error(`Unmocked import ${spec} in ${filename}`)
  }
  new Function('require', 'module', 'exports', js)(customRequire, mod, mod.exports)
  const comp = mod.exports.default
  if (renderFn) comp.render = renderFn
  return { comp, source }
}

function makeNode(tag, docState) {
  const listeners = new Map()
  const node = {
    tag,
    props: {},
    children: [],
    parentNode: null,
    text: '',
    value: '',
    checked: false,
    selected: false,
    selectedIndex: -1,
    multiple: false,
    className: '',
    id: '',
    focusCount: 0,
    get options() {
      const opts = []
      const walk = (n) => {
        for (const c of n.children ?? []) {
          if (c.tag === 'option') opts.push(c)
          else walk(c)
        }
      }
      walk(node)
      return opts
    },
    getRootNode: () => docState,
    hasAttribute: () => false,
    setAttribute() {},
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, [])
      listeners.get(type).push(fn)
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type)
      if (!list) return
      const idx = list.indexOf(fn)
      if (idx >= 0) list.splice(idx, 1)
    },
    dispatch(type, event = {}) {
      const ev = {
        target: node,
        currentTarget: node,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() {
          this.defaultPrevented = true
        },
        stopPropagation() {
          this.propagationStopped = true
        },
        ...event,
      }
      for (const fn of [...(listeners.get(type) ?? [])]) fn(ev)
      return ev
    },
    focus() {
      node.focusCount += 1
      if (docState.activeElement === node) return
      docState.activeElement = node
      node.dispatch('focus')
    },
    contains(other) {
      let cur = other
      while (cur) {
        if (cur === node) return true
        cur = cur.parentNode
      }
      return false
    },
    querySelectorAll(sel) {
      const out = []
      const walk = (n) => {
        if (!n) return
        if (sel.startsWith('.')) {
          const cls = sel.slice(1)
          const classes = String(n.className || n.props?.class || '').split(/\s+/)
          if (classes.includes(cls)) out.push(n)
        } else if (n.tag === sel) {
          out.push(n)
        }
        for (const c of n.children ?? []) walk(c)
      }
      walk(node)
      return out
    },
    querySelector(sel) {
      return node.querySelectorAll(sel)[0] ?? null
    },
    scrollIntoView() {},
    click({ skipMousedownPrevent = false } = {}) {
      if (node.tag === 'input' && node.props.type === 'checkbox') {
        if (node.props.disabled) return
        node.checked = !node.checked
        node.dispatch('change', { target: node })
        return
      }
      const md = node.dispatch('mousedown')
      if ((skipMousedownPrevent || !md.defaultPrevented) && (node.tag === 'button' || node.tag === 'input')) {
        node.focus()
      }
      node.dispatch('click')
    },
  }
  return node
}

function mountComponent(comp, initialProps = {}, { renderTree = true } = {}) {
  const emitted = []
  const docState = { activeElement: null }
  const teleportBody = makeNode('body', docState)
  const renderer = vue.createRenderer({
    patchProp(el, key, prev, next) {
      if (key.startsWith('on')) {
        const type = key.slice(2).toLowerCase()
        if (prev) el.removeEventListener(type, prev)
        if (next) el.addEventListener(type, next)
        el.props[key] = next
        return
      }
      if (key === 'checked') el.checked = Boolean(next)
      if (key === 'value') el.value = next == null ? '' : String(next)
      if (key === 'class') el.className = Array.isArray(next) ? next.join(' ') : String(next ?? '')
      if (key === 'id') el.id = String(next ?? '')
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
    createElement: (tag) => makeNode(tag, docState),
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

  const root = makeNode('root', docState)
  const app = renderer.createApp(Host)
  app.mount(root)
  return {
    state: setupState,
    props: reactiveProps,
    emitted,
    root,
    teleportBody,
    docState,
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

function textContent(node) {
  if (!node) return ''
  if (node.tag === '#text') return node.text ?? ''
  return (node.children ?? []).map(textContent).join('')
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

if (typeof globalThis.Document === 'undefined') globalThis.Document = class Document {}
if (typeof globalThis.ShadowRoot === 'undefined') globalThis.ShadowRoot = class ShadowRoot {}

const IconStub = vue.defineComponent({ render: () => null })

describe('W13-S19-1: MetadataFieldsEditor v-model hydration, scoped focus & prototype safety', () => {
  it('hydrates initial/external modelValue, preserves in-progress rows, scopes focus to root, blocks prototype keys, and renders single datalist', async () => {
    const metadataLib = loadTsModule('lib/metadata.ts')
    const { comp } = compileComponent('MetadataFieldsEditor.vue', {
      './Icon.vue': IconStub,
      '../lib/metadata': metadataLib,
    })

    let currentModel = { hospital: 'First Hospital', patient_age: '45' }
    const inst = mountComponent(comp, {
      allowed: ['hospital', 'patient_age', 'province', 'patient_gender'],
      modelValue: currentModel,
      'onUpdate:modelValue': (v) => {
        currentModel = v
        inst.props.modelValue = v
      },
    })

    // 1. Initial modelValue is hydrated into rows (tab remount in RecordsView preserves data)
    assert.deepEqual(inst.exposed.rows.value, [
      { key: 'hospital', value: 'First Hospital' },
      { key: 'patient_age', value: '45' },
    ])
    assert.equal(typeof inst.exposed.reset, 'function')
    assert.ok(Array.isArray(inst.exposed.errors.value))

    // 2. addRow preserves pre-existing entries, keeps blank row across self-echo, and scopes focus to root (never global document)
    let globalQueryCalled = false
    await withGlobals(
      {
        document: {
          querySelectorAll() {
            globalQueryCalled = true
            return [{ focus() {} }]
          },
        },
      },
      async () => {
        await inst.state.addRow('province')
        await vue.nextTick()
      },
    )
    assert.equal(globalQueryCalled, false, 'addRow must not query global document.querySelectorAll')
    assert.deepEqual(currentModel, {
      hospital: 'First Hospital',
      patient_age: '45',
      province: '',
    })
    assert.equal(inst.exposed.rows.value.length, 3)

    // Adding an empty row (key='') and editing another field must preserve the blank row across v-model self-echo
    await inst.state.addRow('')
    await vue.nextTick()
    assert.equal(inst.exposed.rows.value.length, 4)
    const ownInputs = collectNodes(inst.root, (n) => String(n.className ?? '').split(/\s+/).includes('md-editor__value'))
    assert.ok(ownInputs[ownInputs.length - 1].focusCount >= 1, 'newly added own value input should be focused')

    // 3. External modelValue replacement resyncs rows
    inst.props.modelValue = { hospital: 'Updated Hospital' }
    await vue.nextTick()
    assert.deepEqual(inst.exposed.rows.value, [{ key: 'hospital', value: 'Updated Hospital' }])

    // reset() clears to single blank row and emits {}
    inst.exposed.reset()
    await vue.nextTick()
    assert.deepEqual(inst.exposed.rows.value, [{ key: '', value: '' }])
    assert.deepEqual(currentModel, {})

    // 4. Free-text mode blocks forbidden prototype keys and renders a single datalist
    let freeModel = {}
    const instFree = mountComponent(comp, {
      allowed: [],
      modelValue: freeModel,
      'onUpdate:modelValue': (v) => {
        freeModel = v
        instFree.props.modelValue = v
      },
    })
    instFree.exposed.rows.value = [
      { key: '__proto__', value: 'bad' },
      { key: 'constructor', value: 'bad' },
      { key: 'prototype', value: 'bad' },
      { key: 'patient_gender', value: '男' },
      { key: 'patient_gender', value: '女' },
    ]
    instFree.state.sync()
    await vue.nextTick()
    assert.equal(Object.prototype.hasOwnProperty.call(freeModel, '__proto__'), false)
    assert.equal(Object.prototype.hasOwnProperty.call(freeModel, 'constructor'), false)
    assert.equal(Object.prototype.hasOwnProperty.call(freeModel, 'prototype'), false)
    assert.equal(freeModel.patient_gender, '女')

    const datalists = collectNodes(instFree.root, (n) => n.tag === 'datalist')
    assert.equal(datalists.length, 1, 'only one datalist must exist regardless of gender row count')

    inst.unmount()
    instFree.unmount()
  })
})

describe('W13-S19-2: SpeciesCombobox toggle/focus safety, valid option IDs, clamping & disabled close', () => {
  it('closes cleanly via toggle/choose/immediate-hide, clamps active on options shrink, closes on disabled, and uses whitespace-free IDs', async () => {
    const comboboxLib = loadTsModule('lib/combobox.ts')
    const formatLib = loadTsModule('lib/format.ts')

    await withGlobals(
      {
        document: {
          addEventListener() {},
          removeEventListener() {},
        },
      },
      async () => {
        const { comp } = compileComponent('SpeciesCombobox.vue', {
          './Icon.vue': IconStub,
          '../lib/combobox': comboboxLib,
          '../lib/format': formatLib,
        })

        const inst = mountComponent(comp, {
          id: 'task-pathogen',
          modelValue: '',
          'onUpdate:modelValue': (v) => {
            inst.props.modelValue = v
          },
          options: [
            { value: 'Salmonella enterica', label: 'Salmonella enterica', sub: '10 样本' },
            { value: 'Vibrio parahaemolyticus', label: 'Vibrio parahaemolyticus', sub: '5 样本' },
            { value: 'Escherichia coli', label: 'Escherichia coli', sub: '3 样本' },
          ],
        })

        const input = collectNodes(inst.root, (n) => n.tag === 'input')[0]
        const toggleBtn = collectNodes(inst.root, (n) => n.tag === 'button')[0]

        // 1. Open on focus, then clicking toggle button closes without reopening
        input.focus()
        await vue.nextTick()
        assert.equal(inst.state.open.value, true)

        toggleBtn.click()
        await vue.nextTick()
        assert.equal(inst.state.open.value, false, 'toggle button must close dropdown')

        // Even if focus shifted off input before toggle click, hide(true) must not trigger focus-reopen loop
        inst.docState.activeElement = null
        input.focus()
        await vue.nextTick()
        assert.equal(inst.state.open.value, true)
        toggleBtn.click({ skipMousedownPrevent: true })
        await vue.nextTick()
        assert.equal(inst.state.open.value, false, 'hide(true) must suppress focus-triggered reopen')
        assert.equal(inst.docState.activeElement, input, 'focus should return to input after close')

        // Subsequent real focus still opens normally
        inst.docState.activeElement = null
        input.focus()
        await vue.nextTick()
        assert.equal(inst.state.open.value, true)

        // 2. choose() closes without reopening even if input was not focused
        inst.docState.activeElement = null
        inst.state.choose('Salmonella enterica')
        await vue.nextTick()
        assert.equal(inst.state.open.value, false)
        assert.equal(inst.props.modelValue, 'Salmonella enterica')

        // 3. Deferred nextTick in show() does not reopen after immediate hide()
        inst.docState.activeElement = null
        inst.state.show()
        inst.state.hide(false)
        await vue.nextTick()
        assert.equal(inst.state.open.value, false)

        // 4. Option IDs & aria-activedescendant contain no whitespace for binomial species
        inst.state.show()
        await vue.nextTick()
        inst.state.active.value = 1
        await vue.nextTick()
        const optionNodes = collectNodes(inst.root, (n) => n.props.role === 'option')
        assert.ok(inst.state.activeId.value)
        assert.equal(/\s/.test(inst.state.activeId.value), false, 'activeId must not contain whitespace')
        for (const opt of optionNodes) {
          assert.equal(/\s/.test(opt.id), false, `option id "${opt.id}" must not contain whitespace`)
        }
        assert.equal(inst.state.activeId.value, optionNodes[1].id)

        // 5. Shrinking options clamps active index within bounds
        inst.state.active.value = 3
        inst.props.options = [{ value: 'Salmonella enterica', label: 'Salmonella enterica' }]
        await vue.nextTick()
        assert.equal(inst.state.active.value, 1)
        assert.equal(inst.state.activeItem.value?.value, 'Salmonella enterica')

        // 6. Becoming disabled closes open listbox immediately
        inst.props.disabled = true
        await vue.nextTick()
        assert.equal(inst.state.open.value, false)

        inst.unmount()
      },
    )
  })
})

describe('W13-S19-3: ColumnMenu last-column invariant, stale-key sanitization, storage order & Escape isolation', () => {
  it('disables/resyncs last checked checkbox, strips stale keys to prevent 0-column wipeout, writes storage before emit, and isolates Escape', async () => {
    const storage = new Map()
    const docListeners = new Map()

    await withGlobals(
      {
        document: {
          addEventListener(type, fn) {
            if (!docListeners.has(type)) docListeners.set(type, [])
            docListeners.get(type).push(fn)
          },
          removeEventListener(type, fn) {
            const list = docListeners.get(type) ?? []
            const idx = list.indexOf(fn)
            if (idx >= 0) list.splice(idx, 1)
          },
        },
      },
      async () => {
        const { comp } = compileComponent('ColumnMenu.vue', {
          './Icon.vue': IconStub,
          '../lib/storage': {
            safeSetStorage: (k, v) => storage.set(k, v),
            safeRemoveStorage: (k) => storage.delete(k),
          },
        })

        // 1. Last remaining checked checkbox is disabled and DOM stays checked even if toggle() invoked directly
        const instA = mountComponent(comp, {
          columns: [
            { key: 'sample_id', label: '样本' },
            { key: 'species', label: '物种' },
          ],
          modelValue: ['sample_id'],
          'onUpdate:modelValue': (v) => {
            instA.props.modelValue = v
          },
          storageKey: 'cols-a',
        })
        instA.state.open.value = true
        await vue.nextTick()
        const checkboxes = collectNodes(instA.root, (n) => n.tag === 'input' && n.props.type === 'checkbox')
        assert.equal(checkboxes[0].props.disabled, true, 'last checked checkbox must be disabled')
        assert.equal(checkboxes[1].props.disabled, false)
        const fakeEvent = { target: { checked: false } }
        instA.state.toggle('sample_id', fakeEvent)
        assert.equal(fakeEvent.target.checked, true, 'forced toggle on last column must restore DOM checked=true')
        assert.deepEqual(instA.props.modelValue, ['sample_id'])

        // 2. Stale/duplicate localStorage keys cannot allow 0 visible columns and badge counts only valid unique keys
        let storageAtToggleEmit = null
        let storageAtResetEmit = 'unset'
        const instB = mountComponent(comp, {
          columns: [
            { key: 'sample_id', label: '样本' },
            { key: 'species', label: '物种' },
          ],
          modelValue: ['legacy_removed_col', 'sample_id', 'sample_id'],
          'onUpdate:modelValue': (v) => {
            storageAtToggleEmit = storage.get('cols-b') ?? null
            storageAtResetEmit = storage.has('cols-b') ? storage.get('cols-b') : null
            instB.props.modelValue = v
          },
          storageKey: 'cols-b',
        })
        const badge = collectNodes(instB.root, (n) => String(n.className ?? '').split(/\s+/).includes('chip__count'))[0]
        assert.equal(textContent(badge).trim(), '1/2')
        instB.state.toggle('sample_id')
        await vue.nextTick()
        assert.deepEqual(instB.props.modelValue, ['legacy_removed_col', 'sample_id', 'sample_id'])

        // Adding a valid column emits deduplicated known columns and writes storage BEFORE emit
        instB.state.toggle('species')
        await vue.nextTick()
        assert.deepEqual(instB.props.modelValue, ['sample_id', 'species'])
        assert.equal(storageAtToggleEmit, 'sample_id,species')

        // Reset removes storage BEFORE emit (compatible with SamplesView synchronous & nextTick checks)
        instB.state.reset()
        await vue.nextTick()
        assert.equal(storageAtResetEmit, null)
        assert.equal(storage.has('cols-b'), false)

        // 3. Escape while open stops propagation, prevents default, closes menu, and focuses trigger; while closed does nothing
        const trigger = collectNodes(instA.root, (n) => n.tag === 'button')[0]
        let stopped = false
        let prevented = false
        for (const fn of docListeners.get('keydown') ?? []) {
          fn({
            key: 'Escape',
            stopPropagation() {
              stopped = true
            },
            preventDefault() {
              prevented = true
            },
          })
        }
        assert.equal(instA.state.open.value, false)
        assert.equal(stopped, true)
        assert.equal(prevented, true)
        assert.equal(instA.docState.activeElement, trigger)

        stopped = false
        prevented = false
        for (const fn of docListeners.get('keydown') ?? []) {
          fn({
            key: 'Escape',
            stopPropagation() {
              stopped = true
            },
            preventDefault() {
              prevented = true
            },
          })
        }
        assert.equal(stopped, false, 'Escape while closed must not stopPropagation')
        assert.equal(prevented, false, 'Escape while closed must not preventDefault')

        instA.unmount()
        instB.unmount()
      },
    )
  })
})

describe('W13-S19-4: ChatUiActionCard RBAC gating, query/hash merging & SPA route normalization', () => {
  it('enforces task.submit/canCurate RBAC, merges inline query+hash with card.query, normalizes /console/, and rejects non-SPA/not-found routes', async () => {
    const aguiLib = loadTsModule('lib/agui.ts', {
      '../api': {
        ApiError: Error,
        csrfToken: () => '',
        handleUnauthorized: () => {},
        parseApiError: () => new Error('err'),
        readResponseBody: async () => '',
      },
      './format': { appUrl: (p) => p },
    })
    const navLib = loadTsModule('lib/navigation.ts')

    const router = vueRouter.createRouter({
      history: vueRouter.createMemoryHistory('/console/'),
      routes: [
        { path: '/', name: 'dashboard', component: { template: '<div/>' } },
        { path: '/samples', name: 'samples', component: { template: '<div/>' } },
        { path: '/samples/:id', name: 'sample-detail', component: { template: '<div/>' } },
        { path: '/:pathMatch(.*)*', name: 'not-found', component: { template: '<div/>' } },
      ],
    })
    await router.push('/')
    await router.isReady()
    const origPush = router.push.bind(router)
    let lastPushPromise = Promise.resolve()
    router.push = (...args) => {
      lastPushPromise = origPush(...args)
      return lastPushPromise
    }

    const roleRef = vue.ref('viewer')
    const fullAccessRef = vue.ref(false)
    const permsRef = vue.ref(new Set())
    const drawerOpened = []

    await withGlobals(
      {
        window: { __BACMAP_MOUNT__: '', __BACMAP_ROUTER_BASE__: '/console/' },
      },
      async () => {
        const { comp } = compileComponent('ChatUiActionCard.vue', {
          'vue-router': { useRouter: () => router },
          './Icon.vue': IconStub,
          '../lib/agui': aguiLib,
          '../lib/navigation': navLib,
          '../composables/useAuth': {
            useAuth: () => ({
              role: roleRef,
              fullAccess: fullAccessRef,
              hasPermission: (p) => permsRef.value.has(p),
            }),
          },
          '../composables/useTaskDrawer': {
            useTaskDrawer: () => ({
              openTaskDrawer: (opts) => drawerOpened.push(opts),
            }),
          },
        })

        // 1. RBAC on ui_prefill_task_drawer
        const curateCard = mountComponent(comp, {
          card: {
            type: 'bacmap.ui_action',
            action: 'ui_prefill_task_drawer',
            label: '构建沙门菌基线',
            task_type: 'curate',
            scope: { pathogen: 'Salmonella' },
          },
        })
        const analyzeCard = mountComponent(comp, {
          card: {
            type: 'bacmap.ui_action',
            action: 'ui_prefill_task_drawer',
            label: '提交分析',
            task_type: 'analyze',
          },
        })

        // viewer: neither allowed
        assert.equal(curateCard.state.canExecute.value, false)
        assert.equal(analyzeCard.state.canExecute.value, false)
        curateCard.state.execute()
        analyzeCard.state.execute()
        assert.equal(drawerOpened.length, 0)

        // user: analyze allowed, curate blocked
        roleRef.value = 'user'
        permsRef.value = new Set(['task.submit'])
        await vue.nextTick()
        assert.equal(analyzeCard.state.canExecute.value, true)
        assert.equal(curateCard.state.canExecute.value, false)
        curateCard.state.execute()
        assert.equal(drawerOpened.length, 0)
        analyzeCard.state.execute()
        assert.equal(drawerOpened.length, 1)
        assert.equal(drawerOpened[0].taskType, 'analyze')

        // analyst: curate allowed
        roleRef.value = 'analyst'
        await vue.nextTick()
        assert.equal(curateCard.state.canExecute.value, true)
        curateCard.state.execute()
        assert.equal(drawerOpened.length, 2)
        assert.equal(drawerOpened[1].taskType, 'curate')

        // 2. ui_navigate merges inline query + hash with card.query
        const navMerge = mountComponent(comp, {
          card: {
            type: 'bacmap.ui_action',
            action: 'ui_navigate',
            label: '筛选样本',
            route: '/samples?species=Salmonella&order=asc#results',
            query: { st: '11', order: 'desc' },
          },
        })
        assert.equal(navMerge.state.canExecute.value, true)
        navMerge.state.execute()
        await lastPushPromise
        assert.equal(router.currentRoute.value.name, 'samples')
        assert.deepEqual(router.currentRoute.value.query, {
          species: 'Salmonella',
          order: 'desc',
          st: '11',
        })
        assert.equal(router.currentRoute.value.hash, '#results')

        // 3. /console/ mount prefix is normalized cleanly
        const navConsole = mountComponent(comp, {
          card: {
            type: 'bacmap.ui_action',
            action: 'ui_navigate',
            label: '测序数据页',
            route: '/console/samples?species=E_coli',
          },
        })
        assert.equal(navConsole.state.canExecute.value, true)
        assert.equal(navConsole.state.targetRoute.value, '/samples?species=E_coli')
        navConsole.state.execute()
        await lastPushPromise
        assert.equal(router.currentRoute.value.name, 'samples')
        assert.equal(router.currentRoute.value.query.species, 'E_coli')

        // 4. Non-SPA backend paths & unknown routes are disabled; ui_open_entity falls back to entityRoutePath
        for (const badRoute of ['/api/v1/tasks', '/static/x.js', '/reports/1', '/gvixb/tree', '/no-such-page']) {
          const bad = mountComponent(comp, {
            card: {
              type: 'bacmap.ui_action',
              action: 'ui_navigate',
              label: 'Bad',
              route: badRoute,
            },
          })
          assert.equal(bad.state.canExecute.value, false, `${badRoute} must not be executable`)
          bad.unmount()
        }

        const entityFallback = mountComponent(comp, {
          card: {
            type: 'bacmap.ui_action',
            action: 'ui_open_entity',
            label: '样本 S1',
            route: '/api/v1/samples/S1',
            entity_type: 'sample',
            entity_id: 'S1',
          },
        })
        assert.equal(entityFallback.state.canExecute.value, true)
        assert.equal(entityFallback.state.targetRoute.value, '/samples/S1')

        curateCard.unmount()
        analyzeCard.unmount()
        navMerge.unmount()
        navConsole.unmount()
        entityFallback.unmount()
      },
    )
  })
})

describe('W13-S19-5: SettingsDialog RBAC, upload re-entrancy, unmount guards, ConfirmDialog cleanup & Escape isolation', () => {
  it('enforces canManageThemes, blocks concurrent uploads, suppresses post-unmount effects, clears orphaned ConfirmDialog, and isolates Escape', async () => {
    const winListeners = []
    const installCalls = []
    const deleteCalls = []
    const setThemeCalls = []
    const toastCalls = []
    let currentDensity = 'comfortable'

    const ConfirmStub = vue.defineComponent({
      props: ['open', 'title', 'message', 'confirmLabel', 'danger', 'busy'],
      emits: ['confirm', 'cancel'],
      render() {
        return null
      },
    })

    class FakeHTMLElement {
      constructor() {
        this.focused = 0
      }
      focus() {
        this.focused += 1
      }
    }
    const priorTrigger = new FakeHTMLElement()

    await withGlobals(
      {
        HTMLElement: FakeHTMLElement,
        document: {
          activeElement: priorTrigger,
        },
        window: {
          addEventListener(type, fn) {
            winListeners.push({ type, fn })
          },
          removeEventListener(type, fn) {
            const idx = winListeners.findIndex((l) => l.type === type && l.fn === fn)
            if (idx >= 0) winListeners.splice(idx, 1)
          },
        },
      },
      async () => {
        const prefRef = vue.ref('custom-1')
        const resolvedRef = vue.ref('custom-1')
        const { comp } = compileComponent('SettingsDialog.vue', {
          './ConfirmDialog.vue': ConfirmStub,
          './Icon.vue': IconStub,
          '../api': {
            api: {
              installTheme: async (file) => {
                const d = deferred()
                installCalls.push({ file, d })
                return d.promise
              },
              deleteTheme: async (id) => {
                const d = deferred()
                deleteCalls.push({ id, d })
                return d.promise
              },
            },
          },
          '../composables/useTheme': {
            useTheme: () => ({
              preference: prefRef,
              resolved: resolvedRef,
              builtins: vue.ref([]),
              installed: vue.ref([{ id: 'custom-1', name: 'Custom 1', swatch: '#123' }]),
              setTheme: (id) => setThemeCalls.push(id),
              refreshThemes: async () => {},
            }),
          },
          '../composables/useToast': {
            useToast: () => ({
              ok: (m) => toastCalls.push(['ok', m]),
              err: (m) => toastCalls.push(['err', m]),
            }),
          },
          '../lib/prefs': {
            applyDensity(v) {
              currentDensity = v
            },
            readDensity: () => currentDensity,
          },
        })

        // 1. canManageThemes=false blocks openInstall, onFile, removeTheme, confirmRemoveTheme
        const instA = mountComponent(comp, { open: true, canManageThemes: false })
        let filePickerClicked = false
        instA.state.fileInput.value = { click() { filePickerClicked = true } }
        instA.state.openInstall()
        assert.equal(filePickerClicked, false)
        const fakeInputA = { files: [{ name: 'bad.zip' }], value: 'bad.zip' }
        await instA.state.onFile({ target: fakeInputA })
        assert.equal(installCalls.length, 0)
        assert.equal(fakeInputA.value, '')
        instA.state.removeTheme({ id: 'custom-1', name: 'Custom 1', swatch: '#123' })
        assert.equal(instA.state.themeToDelete.value, null)
        await instA.state.confirmRemoveTheme()
        assert.equal(deleteCalls.length, 0)
        instA.unmount()

        // 2. Concurrent double onFile() sends only 1 request & unmount suppresses post-unmount setTheme/toast
        const instB = mountComponent(comp, { open: true, canManageThemes: true })
        const in1 = { files: [{ name: 'a.zip' }], value: 'a.zip' }
        const in2 = { files: [{ name: 'b.zip' }], value: 'b.zip' }
        const p1 = instB.state.onFile({ target: in1 })
        const p2 = instB.state.onFile({ target: in2 })
        await flushMicrotasks()
        assert.equal(installCalls.length, 1, 'concurrent double upload must be locked')
        assert.equal(in2.value, '')
        instB.unmount()
        installCalls[0].d.resolve({ id: 'theme-a', name: 'Theme A' })
        await Promise.all([p1, p2])
        assert.equal(setThemeCalls.length, 0, 'unmounted upload must not call setTheme')
        assert.equal(toastCalls.length, 0, 'unmounted upload must not toast')

        // 3. confirmRemoveTheme suppresses post-unmount setTheme/toast
        const instC = mountComponent(comp, { open: true, canManageThemes: true })
        instC.state.removeTheme({ id: 'custom-1', name: 'Custom 1', swatch: '#123' })
        const pDel = instC.state.confirmRemoveTheme()
        await flushMicrotasks()
        assert.equal(deleteCalls.length, 1)
        instC.unmount()
        deleteCalls[0].d.resolve({})
        await pDel
        assert.equal(setThemeCalls.length, 0, 'unmounted delete must not call setTheme')
        assert.equal(toastCalls.length, 0, 'unmounted delete must not toast')

        // 4. Escape isolation, orphaned ConfirmDialog cleanup, stale error/density reset & focus restoration
        const instD = mountComponent(comp, { open: false, canManageThemes: true })
        currentDensity = 'compact'
        instD.state.installError.value = 'stale error'
        instD.props.open = true
        await flushMicrotasks()
        assert.equal(instD.state.installError.value, '', 'reopen must clear stale installError')
        assert.equal(instD.state.density.value, 'compact', 'reopen must refresh density')

        // Open delete confirm -> Escape must NOT close SettingsDialog
        instD.state.removeTheme({ id: 'custom-1', name: 'Custom 1', swatch: '#123' })
        await vue.nextTick()
        let escPrevented = false
        let escStopped = false
        winListeners[winListeners.length - 1].fn({
          key: 'Escape',
          defaultPrevented: false,
          preventDefault() {
            escPrevented = true
          },
          stopPropagation() {
            escStopped = true
          },
        })
        assert.equal(instD.emitted.filter(([e]) => e === 'close').length, 0)
        assert.equal(escStopped, false)

        // Revoking canManageThemes clears themeToDelete
        instD.props.canManageThemes = false
        await vue.nextTick()
        assert.equal(instD.state.themeToDelete.value, null)

        // Re-enable, set themeToDelete, then close SettingsDialog -> clears themeToDelete & restores focus
        instD.props.canManageThemes = true
        await vue.nextTick()
        instD.state.removeTheme({ id: 'custom-1', name: 'Custom 1', swatch: '#123' })
        await vue.nextTick()
        instD.props.open = false
        await flushMicrotasks()
        assert.equal(instD.state.themeToDelete.value, null, 'closing SettingsDialog must clear themeToDelete')
        assert.equal(priorTrigger.focused, 1, 'closing SettingsDialog must restore previous focus')

        // Reopen without ConfirmDialog -> Escape prevents default, stops propagation & emits close
        instD.props.open = true
        await flushMicrotasks()
        winListeners[winListeners.length - 1].fn({
          key: 'Escape',
          defaultPrevented: false,
          preventDefault() {
            escPrevented = true
          },
          stopPropagation() {
            escStopped = true
          },
        })
        assert.equal(escPrevented, true)
        assert.equal(escStopped, true)
        assert.equal(instD.emitted.filter(([e]) => e === 'close').length, 1)

        instD.unmount()
      },
    )
  })
})
