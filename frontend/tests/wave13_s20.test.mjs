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

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve()
  }
}

function useLatestRequest() {
  let generation = 0
  return {
    next() {
      generation += 1
      return generation
    },
    isCurrent(token) {
      return token === generation
    },
    invalidate() {
      generation += 1
    },
  }
}

function parseView(viewFile) {
  const fullPath = viewPath(viewFile)
  const source = fs.readFileSync(fullPath, 'utf8')
  return { fullPath, source, ...sfc.parse(source, { filename: fullPath }) }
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

function compileSetup(viewFile, exportExpr, extraDeps = {}) {
  const { descriptor } = parseView(viewFile)
  const js = stripImportsAndTranspile(descriptor.scriptSetup.content)
  const mountedHooks = []
  const unmountHooks = []
  const deps = {
    computed: vue.computed,
    ref: vue.ref,
    watch: vue.watch,
    nextTick: vue.nextTick,
    onMounted: (fn) => mountedHooks.push(fn),
    onBeforeUnmount: (fn) => unmountHooks.push(fn),
    onUnmounted: (fn) => unmountHooks.push(fn),
    useLatestRequest,
    ...extraDeps,
  }
  const fn = new Function(...Object.keys(deps), `${js}\nreturn (${exportExpr})`)
  const exposed = fn(...Object.values(deps))
  return {
    exposed,
    mount: () => {
      for (const h of mountedHooks) h()
    },
    unmount: () => {
      for (const h of unmountHooks) h()
    },
    unmountHookCount: unmountHooks.length,
  }
}

async function renderViewTemplate(viewFile, setupState, components = {}) {
  const { fullPath, descriptor } = parseView(viewFile)
  const compiled = sfc.compileTemplate({
    source: descriptor.template.content,
    filename: fullPath,
    id: viewFile.replace(/\W+/g, '-'),
    compilerOptions: {
      mode: 'function',
      isTS: true,
      expressionPlugins: ['typescript'],
    },
  })
  assert.equal(compiled.errors.length, 0, `Template compile errors: ${compiled.errors}`)
  const jsCode = ts.transpileModule(compiled.code, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText
  const render = new Function('Vue', jsCode)(vue)
  const stubComp = (name) =>
    vue.defineComponent({
      name,
      render() {
        return vue.h('div', { 'data-stub': name }, this.$slots.default?.())
      },
    })
  const defaultComponents = {
    Icon: stubComp('Icon'),
    EmptyState: stubComp('EmptyState'),
    LongId: stubComp('LongId'),
    RouterLink: vue.defineComponent({
      props: ['to'],
      render() {
        return vue.h('a', { href: this.to }, this.$slots.default?.())
      },
    }),
    StatusBadge: stubComp('StatusBadge'),
    Pager: stubComp('Pager'),
    SortableTh: stubComp('SortableTh'),
    ConfirmDialog: stubComp('ConfirmDialog'),
    RunPicker: stubComp('RunPicker'),
    CurateCandidatePanel: stubComp('CurateCandidatePanel'),
    PlanBadge: stubComp('PlanBadge'),
    MetadataFieldsEditor: stubComp('MetadataFieldsEditor'),
    BrandMark: stubComp('BrandMark'),
    ...components,
  }
  const app = vue.createSSRApp({
    components: defaultComponents,
    setup() {
      return setupState
    },
    render,
  })
  return renderToString(app)
}

// =============================================================================
// W13-S20-1: ResearchSessionView.vue
// =============================================================================
test('W13-S20-1: ResearchSessionView formats non-finite/undefined stats safely, prevents post-unmount breadcrumb corruption, and guards createClaim', async () => {
  const crumbsLog = []
  const toasts = []
  const req1 = deferred()
  const req2 = deferred()
  const ledger1 = deferred()
  const ledger2 = deferred()
  let sessionCalls = 0
  let ledgerCalls = 0
  let claimCalls = 0
  const claimDef = deferred()
  const canWriteFlag = vue.ref(true)

  const api = {
    getResearchSession: () => {
      sessionCalls += 1
      return sessionCalls === 1 ? req1.promise : req2.promise
    },
    getResearchLedger: () => {
      ledgerCalls += 1
      return ledgerCalls === 1 ? ledger1.promise : ledger2.promise
    },
    claimResearchFromSession: () => {
      claimCalls += 1
      return claimDef.promise
    },
  }

  const inst = compileSetup(
    'ResearchSessionView.vue',
    '{ id, view, loading, error, canWrite, fmt, fmtExp, hasFiniteCi, ciText, openClaim, createClaim, claimForm, claimOpen, claimBusy, claimError, load, loadLedger, session, stat, result, isGeneric, sessionTitle, scopeText, figureUrl, hasFigure, hasArtifactSize, ledger, ledgerError, ledgerLoading, artifactLabel, artifactSize, artifactLink, ledgerEvent, ledgerObject, ledgerActor, ledgerAt }',
    {
      useRoute: () => ({ params: { id: 'sess-1' }, query: {} }),
      useAuth: () => ({ hasPermission: () => canWriteFlag.value }),
      useBreadcrumbs: () => ({ set: (c) => crumbsLog.push(c) }),
      useToast: () => ({ ok: (m) => toasts.push(m), err: (m) => toasts.push(m) }),
      appUrl: (p) => p,
      fmtBytes: (n) => `${n} B`,
      fmtTime: (v) => String(v ?? ''),
      jsonText: (v) => JSON.stringify(v),
      shortId: (v) => String(v ?? '').slice(0, 12),
      EVIDENCE_LEVEL_OPTIONS: [{ value: 'E2', label: 'E2' }],
      api,
    },
  )

  assert.ok(inst.unmountHookCount >= 1)

  // 1. Safe formatting for undefined / NaN / Infinity / non-number
  assert.equal(inst.exposed.fmt(Number.NaN), 'NA')
  assert.equal(inst.exposed.fmt(Number.POSITIVE_INFINITY), 'NA')
  assert.equal(inst.exposed.fmt(undefined), 'NA')
  assert.equal(inst.exposed.fmt('not-a-number'), 'NA')
  assert.equal(inst.exposed.fmt(2.3456), '2.35')
  assert.equal(inst.exposed.fmtExp(Number.NaN), 'NA')
  assert.equal(inst.exposed.fmtExp(0.00123), '1.23e-3')
  assert.equal(inst.exposed.ciText({ ci_low: undefined, ci_high: undefined }), 'NA')
  assert.equal(inst.exposed.ciText({ ci_low: Number.NaN, ci_high: 2.0 }), 'NA')
  assert.equal(inst.exposed.ciText({ ci_low: 1.2, ci_high: 3.4 }), '1.2–3.4')

  // 2. openClaim & SSR render cleanly with NaN/undefined stats & missing diagnostics
  inst.exposed.view.value = {
    session: {
      session_id: 'sess-1',
      run_id: 'run-1',
      gene: 'blaKPC',
      test_name: 'meropenem',
      profile: 'research',
      status: 'done',
      data_class: 2,
      created_by: 'alice',
      created_at: '2026-01-01',
      updated_at: '2026-01-01',
      label: '',
      study_id: 'study-1',
      cohort_id: '',
      plan_id: '',
      note: '',
    },
    stat: {
      session_id: 'sess-1',
      table: {
        gene_pos_resistant: 1,
        gene_pos_susceptible: 0,
        gene_neg_resistant: 0,
        gene_neg_susceptible: 1,
      },
      odds_ratio: Number.NaN,
      ci_low: undefined,
      ci_high: undefined,
      p_value: Number.POSITIVE_INFINITY,
      n: 2,
      diagnostics: undefined,
    },
    result: {
      analysis_type: 'association',
      scope: {},
      spec: {},
      rows: [
        {
          exposure: 'blaKPC',
          exposure_kind: 'gene',
          outcome: 'meropenem',
          table: {},
          odds_ratio: Number.NaN,
          ci_low: undefined,
          ci_high: undefined,
          p_value: Number.NaN,
          q_value: Number.NaN,
          n: 2,
          diagnostics: [],
        },
      ],
      diagnostics: undefined,
    },
    artifacts: [],
  }
  inst.exposed.loading.value = false
  inst.exposed.openClaim()
  assert.equal(inst.exposed.claimForm.value.wording, 'blaKPC 与 meropenem 相关（OR=NA, q=NA）')

  const html = await renderViewTemplate('ResearchSessionView.vue', {
    ...inst.exposed,
    appUrl: (p) => p,
    fmtTime: (v) => String(v ?? ''),
    jsonText: (v) => JSON.stringify(v),
    EVIDENCE_LEVEL_OPTIONS: [{ value: 'E2', label: 'E2' }],
  })
  assert.equal(html.includes('95% CI –'), false)
  assert.equal(html.includes('NA–NA'), false)
  assert.equal(html.includes('>NaN<'), false)
  assert.equal(html.includes('>Infinity<'), false)

  // 3. RBAC gate hides & blocks createClaim when research.write is absent
  canWriteFlag.value = false
  inst.exposed.claimOpen.value = false
  inst.exposed.openClaim()
  assert.equal(inst.exposed.claimOpen.value, false)
  await inst.exposed.createClaim()
  assert.equal(claimCalls, 0)
  canWriteFlag.value = true

  // 4. Stale async load/ledger race ignored
  const l1 = inst.exposed.load()
  const l2 = inst.exposed.load()
  req2.resolve({
    session: { ...inst.exposed.view.value.session, gene: 'FRESH' },
    stat: null,
    result: null,
    artifacts: [],
  })
  ledger2.resolve([{ seq: 2, event: 'fresh' }])
  await l2
  req1.resolve({
    session: { ...inst.exposed.view.value.session, gene: 'STALE' },
    stat: null,
    result: null,
    artifacts: [],
  })
  ledger1.resolve([{ seq: 1, event: 'stale' }])
  await l1
  assert.equal(inst.exposed.view.value.session.gene, 'FRESH')
  assert.equal(inst.exposed.ledger.value[0]?.event, 'fresh')

  // 5. Re-entrancy lock on createClaim + unmount cancels toast & breadcrumb overwrite
  const req3 = deferred()
  api.getResearchSession = () => req3.promise
  api.getResearchLedger = async () => []
  const l3 = inst.exposed.load()
  inst.exposed.claimForm.value.wording = 'valid claim'
  const c1 = inst.exposed.createClaim()
  const c2 = inst.exposed.createClaim()
  assert.equal(claimCalls, 1)

  inst.unmount()
  crumbsLog.push([{ label: 'OTHER_PAGE' }])
  req3.resolve({
    session: { ...inst.exposed.view.value.session, gene: 'ZOMBIE' },
    stat: null,
    result: null,
    artifacts: [],
  })
  claimDef.resolve({ claim_id: 'c-1' })
  await Promise.all([l3, c1, c2])
  assert.deepEqual(crumbsLog[crumbsLog.length - 1], [{ label: 'OTHER_PAGE' }])
  assert.equal(toasts.length, 0)
})

// =============================================================================
// W13-S20-2: ResearchView, ResearchHotspotsView, ResearchReferencesView, ResearchWorklistView
// =============================================================================
test('W13-S20-2: Research hub/list views prevent missing-stats crash, stale races, double-submit, and post-unmount navigation', async () => {
  // --- A. ResearchView.vue ---
  {
    const navs = []
    const toasts = []
    const studyDef = deferred()
    let createStudyCalls = 0
    let sessionListCall = 0
    const sDef1 = deferred()
    const sDef2 = deferred()

    // Missing stats.research must not throw or leave loading stuck
    const instSafe = compileSetup(
      'ResearchView.vue',
      '{ loading, refreshing, loadedOnce, load }',
      {
        useRouter: () => ({ push: async (p) => navs.push(p) }),
        useAuth: () => ({ hasPermission: () => true }),
        useToast: () => ({ ok: (m) => toasts.push(m), err: (m) => toasts.push(m) }),
        fmtTime: (v) => String(v ?? ''),
        shortId: (v) => String(v ?? ''),
        api: {
          listResearchHotspots: async () => [],
          listResearchSessions: async () => [],
          listResearchStudies: async () => [],
          listResearchCohorts: async () => [],
          listResearchPlans: async () => [],
          listResearchClaims: async () => [],
          stats: async () => ({}),
        },
      },
    )
    await instSafe.exposed.load()
    assert.equal(instSafe.exposed.loading.value, false)
    assert.equal(instSafe.exposed.refreshing.value, false)
    assert.equal(instSafe.exposed.loadedOnce.value, true)

    // Stale load race + double-submit + post-unmount navigation suppression
    const inst = compileSetup(
      'ResearchView.vue',
      '{ sessions, loading, refreshing, load, studyForm, createStudy }',
      {
        useRouter: () => ({ push: async (p) => navs.push(p) }),
        useAuth: () => ({ hasPermission: () => true }),
        useToast: () => ({ ok: (m) => toasts.push(m), err: (m) => toasts.push(m) }),
        fmtTime: (v) => String(v ?? ''),
        shortId: (v) => String(v ?? ''),
        api: {
          listResearchHotspots: async () => [],
          listResearchSessions: () => {
            sessionListCall += 1
            return sessionListCall === 1 ? sDef1.promise : sDef2.promise
          },
          listResearchStudies: async () => [],
          listResearchCohorts: async () => [],
          listResearchPlans: async () => [],
          listResearchClaims: async () => [],
          stats: async () => ({ research: { sessions: 1, studies: 0, cohorts: 0, claims: 0 } }),
          createResearchStudy: () => {
            createStudyCalls += 1
            return studyDef.promise
          },
        },
      },
    )
    const l1 = inst.exposed.load()
    const l2 = inst.exposed.load()
    sDef2.resolve([{ session_id: 'FRESH' }])
    await l2
    sDef1.resolve([{ session_id: 'STALE' }])
    await l1
    assert.equal(inst.exposed.sessions.value[0]?.session_id, 'FRESH')

    inst.exposed.studyForm.value.question = 'q'
    const c1 = inst.exposed.createStudy()
    const c2 = inst.exposed.createStudy()
    assert.equal(createStudyCalls, 1)
    inst.unmount()
    studyDef.resolve({ study_id: 'ST-99' })
    await Promise.all([c1, c2])
    assert.deepEqual(navs, [])
    assert.deepEqual(toasts, [])
  }

  // --- B. ResearchHotspotsView.vue ---
  {
    const navs = []
    const toasts = []
    const createDef = deferred()
    let createCalls = 0
    const inst = compileSetup(
      'ResearchHotspotsView.vue',
      '{ form, create, load }',
      {
        useRouter: () => ({ push: async (p) => navs.push(p) }),
        useToast: () => ({ ok: (m) => toasts.push(m), err: (m) => toasts.push(m) }),
        useAuth: () => ({ hasPermission: () => true }),
        fmtTime: (v) => String(v ?? ''),
        api: {
          listResearchHotspots: async () => [],
          createResearchHotspot: () => {
            createCalls += 1
            return createDef.promise
          },
        },
      },
    )
    inst.exposed.form.value.title = 'KPC alert'
    const p1 = inst.exposed.create()
    const p2 = inst.exposed.create()
    assert.equal(createCalls, 1)
    inst.unmount()
    createDef.resolve({ hotspot_id: 'hs-1', title: 'KPC alert' })
    await Promise.all([p1, p2])
    assert.deepEqual(navs, [])
    assert.deepEqual(toasts, [])
  }

  // --- C. ResearchReferencesView.vue ---
  {
    const q1Def = deferred()
    const q2Def = deferred()
    let listCalls = 0
    const capDef = deferred()
    let lookupProbeCalls = 0
    let addCalls = 0
    const addDef = deferred()
    const inst = compileSetup(
      'ResearchReferencesView.vue',
      '{ query, rows, form, load, addReference, probeLookupAvailability }',
      {
        useToast: () => ({ ok: () => {}, err: () => {} }),
        useAuth: () => ({ hasPermission: () => true }),
        ApiError: class ApiError extends Error {
          constructor(status) {
            super('err')
            this.status = status
          }
        },
        api: {
          researchReferenceExportUrl: () => '/export',
          listResearchReferences: () => {
            listCalls += 1
            return listCalls === 1 ? q1Def.promise : q2Def.promise
          },
          createResearchReference: () => {
            addCalls += 1
            return addDef.promise
          },
          capabilities: () => capDef.promise,
          lookupResearchReference: async () => {
            lookupProbeCalls += 1
            return { reference_id: 'r1', deduplicated: false }
          },
        },
      },
    )
    inst.exposed.query.value = 'KPC'
    const p1 = inst.exposed.load()
    inst.exposed.query.value = 'NDM'
    const p2 = inst.exposed.load()
    q2Def.resolve([{ reference_id: 'ref-NDM', title: 'NDM paper' }])
    await p2
    q1Def.resolve([{ reference_id: 'ref-KPC', title: 'KPC paper' }])
    await p1
    assert.equal(inst.exposed.rows.value[0]?.reference_id, 'ref-NDM')

    inst.exposed.form.value.title = 'Paper A'
    const a1 = inst.exposed.addReference()
    const a2 = inst.exposed.addReference()
    assert.equal(addCalls, 1)

    const probe = inst.exposed.probeLookupAvailability()
    inst.unmount()
    capDef.resolve({ features: [] })
    addDef.resolve({ reference_id: 'r-new', deduplicated: false })
    await Promise.all([probe, a1, a2])
    assert.equal(lookupProbeCalls, 0)
  }

  // --- D. ResearchWorklistView.vue ---
  {
    const w1 = deferred()
    const w2 = deferred()
    let call = 0
    const inst = compileSetup(
      'ResearchWorklistView.vue',
      '{ data, load }',
      {
        fmtTime: (v) => String(v ?? ''),
        shortId: (v) => String(v ?? ''),
        taskTypeIcon: () => 'tasks',
        taskTypeLabel: (t) => t,
        api: {
          researchWorklist: () => {
            call += 1
            return call === 1 ? w1.promise : w2.promise
          },
        },
      },
    )
    assert.ok(inst.unmountHookCount >= 1)
    const p1 = inst.exposed.load()
    const p2 = inst.exposed.load()
    w2.resolve({
      totals: { total: 2, claims: 2, plans: 0, hotspots: 0, imports: 0, task_approvals: 0 },
      claims: [],
      plans: [],
      hotspots: [],
      imports: [],
      task_approvals: [],
    })
    await p2
    w1.resolve({
      totals: { total: 99, claims: 99, plans: 0, hotspots: 0, imports: 0, task_approvals: 0 },
      claims: [],
      plans: [],
      hotspots: [],
      imports: [],
      task_approvals: [],
    })
    await p1
    assert.equal(inst.exposed.data.value?.totals.total, 2)
  }
})

// =============================================================================
// W13-S20-3: ImportView.vue & RecordsView.vue
// =============================================================================
test('W13-S20-3: ImportView & RecordsView enforce RBAC write gates, close stale preview, clear recovered errors, and clean up on unmount', async () => {
  // --- A. ImportView.vue ---
  {
    const authRef = vue.ref(null)
    const fullAccessRef = vue.ref(false)
    const perms = vue.ref(new Set())
    let uploadCalls = 0
    const inst = compileSetup(
      'ImportView.vue',
      '{ jobs, loading, uploading, error, message, file, fileInputRef, dragOver, specimenTemplateHref, isolateTemplateHref, specimenSheet, isolateSheet, librarySheet, labSheet, labSubject, filter, offset, limit, total, auth, canSubmit, isReviewer, isAdmin, canWithdraw, preview, advice, advising, pendingAction, actionTitle, actionMessage, actionConfirmLabel, actionBusy, actionReason, actionError, jobBusy, sort, order, changeSort, statusLabel, statusClass, summaryLine, kindLabel, onPick, onDrop, clearFile, load, upload, requestAction, closeAction, confirmAction, openPreview, requestAdvice, closePreview, changePage, changeLimit }',
      {
        useTableSort: () => ({ sort: vue.ref('created_at'), order: vue.ref('desc'), changeSort: () => {} }),
        useAuth: () => ({
          auth: authRef,
          fullAccess: fullAccessRef,
          hasPermission: (p) => fullAccessRef.value || perms.value.has(p),
        }),
        fmtBytes: (n) => `${n} B`,
        shortId: (v) => String(v ?? ''),
        api: {
          listImports: async () => ({ items: [], total: 0 }),
          uploadImport: async () => {
            uploadCalls += 1
            return { job_id: 'j1', filename: 'a.csv', status: 'pending_review', created_by: 'alice' }
          },
          previewImport: async () => ({ rows: [{ id: 1 }] }),
          approveImport: async () => ({ task_id: 't1' }),
          rejectImport: async () => ({}),
          withdrawImport: async () => ({}),
          adviseImport: async () => ({
            endpoint: 'e',
            location: 'local',
            data_class: 'D1',
            included_values: false,
            columns: [],
          }),
        },
      },
    )

    assert.ok(inst.unmountHookCount >= 1)

    // 1. Degraded read-only auth hides upload form and withdraw (even if created_by is undefined)
    inst.exposed.loading.value = false
    inst.exposed.jobs.value = [
      {
        job_id: 'job-1',
        filename: 'test.csv',
        status: 'pending_review',
        created_by: undefined,
        created_at: '',
        updated_at: '',
      },
    ]
    const html = await renderViewTemplate('ImportView.vue', {
      ...inst.exposed,
      fmtBytes: (n) => `${n} B`,
      shortId: (v) => String(v ?? ''),
    })
    assert.equal(html.includes('上传并生成提案'), false)
    assert.equal(inst.exposed.canWithdraw(inst.exposed.jobs.value[0]), false)
    assert.equal(/>\s*撤回\s*<\/button>/.test(html), false)

    // upload() blocked without import.submit
    inst.exposed.file.value = { name: 'a.csv', size: 10 }
    await inst.exposed.upload()
    assert.equal(uploadCalls, 0)

    // clearFile resets file input value
    const fakeInput = { value: 'C:\\fakepath\\a.csv' }
    inst.exposed.fileInputRef.value = fakeInput
    inst.exposed.clearFile()
    assert.equal(inst.exposed.file.value, null)
    assert.equal(fakeInput.value, '')

    // 2. Local fullAccess mode allows withdrawing 'web'-submitted job
    fullAccessRef.value = true
    authRef.value = { enabled: false, authenticated: true, username: '' }
    assert.equal(
      inst.exposed.canWithdraw({
        job_id: 'job-local',
        filename: 'x.csv',
        status: 'pending_review',
        created_by: 'web',
        created_at: '',
        updated_at: '',
      }),
      true,
    )

    // 3. Finalizing previewed job closes stale preview
    fullAccessRef.value = false
    perms.value = new Set(['import.submit', 'import.review', 'user.manage'])
    authRef.value = { enabled: true, authenticated: true, username: 'bob', role: 'admin' }
    const job = {
      job_id: 'job-2',
      kind: 'import',
      filename: 'data.csv',
      status: 'pending_review',
      created_by: 'alice',
      created_at: '',
      updated_at: '',
    }
    await inst.exposed.openPreview(job)
    assert.equal(inst.exposed.preview.value?.job.job_id, 'job-2')
    inst.exposed.requestAction('reject', job)
    await inst.exposed.confirmAction()
    assert.equal(inst.exposed.preview.value, null)
  }

  // --- B. RecordsView.vue ---
  {
    let req = 0
    let createCalls = 0
    const toasts = []
    const canWriteFlag = vue.ref(false)
    const inst = compileSetup(
      'RecordsView.vue',
      '{ tabs, active, tasks, loading, busy, error, canWrite, load, submit }',
      {
        useRouter: () => ({ push: () => {} }),
        useAuth: () => ({ hasPermission: () => canWriteFlag.value }),
        useToast: () => ({ ok: (m) => toasts.push(m), err: (m) => toasts.push(m) }),
        useTableSort: () => ({ sort: vue.ref('created_at'), order: vue.ref('desc'), changeSort: () => {} }),
        fmtTime: (v) => String(v ?? ''),
        shortId: (v) => String(v ?? ''),
        validateMetadataValue: () => '',
        api: {
          recordSchema: async () => ({ metadata: ['city'], lab_result: [] }),
          recordPage: async () => {
            req += 1
            if (req === 1) throw new Error('temporary network glitch')
            return { items: [], total: 0 }
          },
          createRecord: async () => {
            createCalls += 1
            return { task_id: 'task-123456789012', state: 'pending', created_at: '' }
          },
        },
      },
    )
    assert.ok(inst.unmountHookCount >= 1)

    // 1. Subsequent successful load() clears stale error banner
    await inst.exposed.load()
    assert.equal(inst.exposed.error.value, 'temporary network glitch')
    await inst.exposed.load()
    assert.equal(inst.exposed.error.value, '')

    // 2. submit() blocked when record.write is false or after unmount
    inst.exposed.active.value = 'knowledge-approve'
    await inst.exposed.submit()
    assert.equal(createCalls, 0)

    canWriteFlag.value = true
    inst.unmount()
    await inst.exposed.submit()
    assert.equal(createCalls, 0)
    assert.equal(toasts.length, 0)
  }
})

// =============================================================================
// W13-S20-4: BaselinesView.vue, LoginView.vue, PlansView.vue
// =============================================================================
test('W13-S20-4: BaselinesView renders paused curate tasks & guards unmount, LoginView blocks double-submit/unmount redirect, PlansView guards concurrent loads', async () => {
  // --- A. BaselinesView.vue ---
  {
    let capturedOnCreated = null
    let baselineListCalls = 0
    const inst = compileSetup(
      'BaselinesView.vue',
      '{ list, loading, refreshing, error, notice, noticeTaskId, pending, detail, detailLoading, detailError, canBuild, canApprove, latest, selectedVersion, pendingApproval, pendingRunning, pendingOther, orderedPending, pendingStateLabel, statRows, scopeText, scopeTitle, load, loadDetail, showVersion, closeDetail, openBuildDrawer }',
      {
        useRoute: () => ({ query: {}, fullPath: '/baselines' }),
        useRouter: () => ({ push: () => {}, replace: () => {} }),
        useAuth: () => ({
          hasPermission: () => true,
          role: vue.ref('admin'),
          fullAccess: vue.ref(false),
        }),
        useTaskDrawer: () => ({
          openTaskDrawer: (opts) => {
            capturedOnCreated = opts.onCreated
          },
        }),
        useToast: () => ({ ok: () => {}, err: () => {} }),
        publishPageContext: () => {},
        fmtTime: (v) => String(v ?? ''),
        shortId: (v) => String(v ?? ''),
        api: {
          listBaselines: async () => {
            baselineListCalls += 1
            return { items: [], latest: null }
          },
          taskPage: async () => ({
            items: [
              {
                task_id: 'curate-paused-1',
                task_type: 'curate',
                state: 'paused',
                submitted_by: 'admin',
                created_at: '2026-01-01',
                updated_at: '2026-01-01',
                current_step: null,
                message: 'paused by operator',
              },
            ],
            total: 1,
          }),
          getBaseline: async () => null,
        },
      },
    )

    assert.ok(inst.unmountHookCount >= 1)
    await inst.exposed.load()
    const html = await renderViewTemplate('BaselinesView.vue', {
      ...inst.exposed,
      fmtTime: (v) => String(v ?? ''),
      shortId: (v) => String(v ?? ''),
    })
    assert.equal(html.includes('baseline-pending-card'), true)
    assert.equal(html.includes('curate-paused-1'), true)
    assert.equal(html.includes('已暂停'), true)

    const callsBefore = baselineListCalls
    inst.exposed.openBuildDrawer('KPN')
    inst.unmount()
    capturedOnCreated('curate-new-2')
    await flushMicrotasks()
    assert.equal(baselineListCalls - callsBefore, 0)
  }

  // --- B. LoginView.vue ---
  {
    const assignedUrls = []
    const origWindow = globalThis.window
    globalThis.window = { location: { assign: (url) => assignedUrls.push(url) } }
    try {
      const authRef = vue.ref({
        enabled: true,
        authenticated: false,
        mode: 'accounts',
        accounts_ready: true,
      })
      const loginDef = deferred()
      let loginCalls = 0
      const refreshDef = deferred()
      const inst = compileSetup(
        'LoginView.vue',
        '{ username, password, submitting, refresh, submit }',
        {
          useRoute: () => ({ query: { next: '/console/tasks' } }),
          useAuth: () => ({
            auth: authRef,
            refreshAuth: () => refreshDef.promise,
          }),
          consoleRootPath: () => '/console/',
          safeNextPath: (raw, fb) =>
            typeof raw === 'string' && raw.startsWith('/console/') ? raw : fb,
          api: {
            loginAccount: () => {
              loginCalls += 1
              return loginDef.promise
            },
            login: async () => ({ next: '/console/' }),
          },
        },
      )

      assert.ok(inst.unmountHookCount >= 1)
      inst.exposed.username.value = 'alice'
      inst.exposed.password.value = 'secret'
      const p1 = inst.exposed.submit()
      const p2 = inst.exposed.submit()
      assert.equal(loginCalls, 1)

      const r1 = inst.exposed.refresh()
      inst.unmount()
      loginDef.resolve({ next: '/console/tasks' })
      refreshDef.resolve({ enabled: true, authenticated: true, mode: 'accounts' })
      await Promise.all([p1, p2, r1])
      assert.equal(assignedUrls.length, 0)
    } finally {
      globalThis.window = origWindow
    }
  }

  // --- C. PlansView.vue ---
  {
    const req1 = deferred()
    const req2 = deferred()
    let calls = 0
    const inst = compileSetup(
      'PlansView.vue',
      '{ plans, loading, refreshing, load, planPath }',
      {
        useRouter: () => ({ push: () => {} }),
        useTableSort: () => ({ sort: vue.ref('created_at'), order: vue.ref('desc'), changeSort: () => {} }),
        sortRows: (r) => r,
        fmtRelative: () => '',
        fmtTime: () => '',
        shortId: (v) => String(v ?? ''),
        planIntent: () => 'intent',
        api: {
          listPlans: () => {
            calls += 1
            return calls === 1 ? req1.promise : req2.promise
          },
        },
      },
    )
    assert.ok(inst.unmountHookCount >= 1)
    assert.equal(
      inst.exposed.planPath({ plan_id: 'plan#1', version: 2 }),
      '/plans/plan%231?version=2',
    )

    const p1 = inst.exposed.load(true)
    const p2 = inst.exposed.load(false)
    req2.resolve([{ plan_id: 'FRESH_PLAN', version: 2, state: 'confirmed', tasks: [] }])
    await p2
    req1.resolve([{ plan_id: 'STALE_PLAN', version: 1, state: 'awaiting_confirmation', tasks: [] }])
    await p1
    assert.equal(inst.exposed.plans.value[0]?.plan_id, 'FRESH_PLAN')

    // Template disables Refresh while initial loading is true
    const src = parseView('PlansView.vue').source
    assert.equal(src.includes(':disabled="loading || refreshing"'), true)
  }
})

// =============================================================================
// W13-S20-5: RunDetailView, RunsView, GomDetailView, GomView, AdminPipelinesView
// =============================================================================
test('W13-S20-5: Run/GOM/AdminPipelines views guard races, missing strain_ids, version 404 stale object, NaN digest, and post-unmount leaks', async () => {
  // --- A. RunDetailView.vue ---
  {
    const cmp1 = deferred()
    const cmp2 = deferred()
    let cmpCalls = 0
    const inst = compileSetup(
      'RunDetailView.vue',
      '{ id, run, compareWith, compare, loading, comparing, purging, confirmPurgeOpen, purgeNotice, error, compareError, isAdmin, toolVersions, refDatabases, gvixbViews, expanded, isExpanded, toggleExpanded, clippedRows, strainsExpanded, strainIds, shownStrains, legacyDuration, sectionLines, sectionHint, sections, load, compareRuns, purgeArtifacts, confirmPurgeRun }',
      {
        useRoute: () => ({ params: { id: 'run-1' }, query: {} }),
        useBreadcrumbs: () => ({ set: () => {} }),
        useAuth: () => ({ hasPermission: () => true }),
        appUrl: (p) => p,
        fmtTime: (v) => String(v ?? ''),
        jsonText: (v) => JSON.stringify(v),
        runDuration: () => '1s',
        shortId: (v) => String(v ?? ''),
        api: {
          getRun: async () => ({ run_id: 'run-1', strain_ids: undefined, started_at: '2026-01-01' }),
          compareRuns: () => {
            cmpCalls += 1
            return cmpCalls === 1 ? cmp1.promise : cmp2.promise
          },
          purgeRun: async () => ({ purged: true, files: 1, bytes: 1024, already_purged: false }),
        },
      },
    )
    assert.ok(inst.unmountHookCount >= 1)

    inst.exposed.compareWith.value = 'run-old'
    const c1 = inst.exposed.compareRuns()
    inst.exposed.compareWith.value = 'run-new'
    const c2 = inst.exposed.compareRuns()
    cmp2.resolve({ diff: 'NEW_COMPARE' })
    await c2
    cmp1.resolve({ diff: 'STALE_COMPARE' })
    await c1
    assert.equal(inst.exposed.compare.value?.diff, 'NEW_COMPARE')

    // Missing strain_ids must not crash SSR
    inst.exposed.run.value = { run_id: 'run-1', strain_ids: undefined, started_at: '2026-01-01' }
    inst.exposed.loading.value = false
    const htmlUndef = await renderViewTemplate('RunDetailView.vue', {
      ...inst.exposed,
      appUrl: (p) => p,
      fmtTime: (v) => String(v ?? ''),
      jsonText: (v) => JSON.stringify(v),
      runDuration: () => '1s',
      shortId: (v) => String(v ?? ''),
    })
    assert.equal(htmlUndef.includes('运行详情'), true)

    // Special chars in strain ID encoded in sample href
    inst.exposed.run.value = { run_id: 'run-1', strain_ids: ['EC#1'], started_at: '2026-01-01' }
    const htmlEnc = await renderViewTemplate('RunDetailView.vue', {
      ...inst.exposed,
      appUrl: (p) => p,
      fmtTime: (v) => String(v ?? ''),
      jsonText: (v) => JSON.stringify(v),
      runDuration: () => '1s',
      shortId: (v) => String(v ?? ''),
    })
    assert.equal(htmlEnc.includes('href="/samples/EC%231"'), true)
  }

  // --- B. GomDetailView.vue ---
  {
    const route = vue.reactive({ params: { id: 'obj-1' }, query: { version: '1' } })
    const inst = compileSetup(
      'GomDetailView.vue',
      '{ object, loading, error, stepDigest, load }',
      {
        useRoute: () => route,
        useBreadcrumbs: () => ({ set: () => {} }),
        appUrl: (p) => p,
        fmtTime: (v) => String(v ?? ''),
        jsonText: (v) => JSON.stringify(v),
        shortId: (v) => String(v ?? ''),
        objectTypeMeta: () => ({ label: '样本', icon: 'file' }),
        payloadKeyMeta: () => ({ label: 'k', icon: 'file', category: 'core', hint: '' }),
        api: {
          getGom: async (_id, ver) => {
            if (ver === 1) {
              return { object_id: 'obj-1', object_type: 'sample', version: 1, created_at: '', payload: {} }
            }
            throw new Error('version 99 not found')
          },
        },
      },
    )
    assert.ok(inst.unmountHookCount >= 1)
    await inst.exposed.load()
    assert.equal(inst.exposed.object.value?.version, 1)

    route.query.version = '99'
    await flushMicrotasks()
    assert.equal(inst.exposed.object.value, null)
    assert.equal(inst.exposed.error.value, 'version 99 not found')

    const digest = inst.exposed.stepDigest('assembly_contig_stats', {
      count: 'N/A',
      total_length: 'N/A',
      n50: 'N/A',
    })
    assert.equal(digest.text.includes('NaN'), false)
    assert.equal(digest.text, '— contigs · — Mb · N50 —')
  }

  // --- C. RunsView.vue & GomView.vue ---
  {
    let runsLoadCalls = 0
    const purgeDef = deferred()
    const runsInst = compileSetup(
      'RunsView.vue',
      '{ confirmRun, purging, confirmPurgeRun, load }',
      {
        useRouter: () => ({ push: () => {} }),
        useTableSort: () => ({ sort: vue.ref('started_at'), order: vue.ref('desc'), changeSort: () => {} }),
        useAuth: () => ({ hasPermission: () => true }),
        fmtTime: (v) => String(v ?? ''),
        runDuration: () => '1s',
        shortId: (v) => String(v ?? ''),
        api: {
          runsPage: async () => {
            runsLoadCalls += 1
            return { items: [], total: 0 }
          },
          purgeRun: () => purgeDef.promise,
        },
      },
    )
    assert.ok(runsInst.unmountHookCount >= 1)
    runsInst.exposed.confirmRun.value = { run_id: 'run-p1', strain_ids: [], started_at: '' }
    const pPurge = runsInst.exposed.confirmPurgeRun()
    runsInst.unmount()
    purgeDef.resolve({ purged: true, files: 1, bytes: 1024, already_purged: false })
    await pPurge
    assert.equal(runsLoadCalls, 0)

    const gomDef = deferred()
    const gomInst = compileSetup(
      'GomView.vue',
      '{ objects, load }',
      {
        useRouter: () => ({ push: () => {} }),
        useTableSort: () => ({ sort: vue.ref('created_at'), order: vue.ref('desc'), changeSort: () => {} }),
        fmtTime: (v) => String(v ?? ''),
        objectTypeMeta: () => ({ label: '样本', icon: 'file' }),
        payloadKeyMeta: () => ({ label: 'k', icon: 'file', category: 'core', hint: '' }),
        api: {
          gomPage: () => gomDef.promise,
        },
      },
    )
    assert.ok(gomInst.unmountHookCount >= 1)
    const pGom = gomInst.exposed.load()
    gomInst.unmount()
    gomDef.resolve({
      items: [{ object_id: 'obj#1', object_type: 'sample', version: 1, created_at: '' }],
      total: 1,
    })
    await pGom
    assert.equal(gomInst.exposed.objects.value.length, 0)
  }

  // --- D. AdminPipelinesView.vue ---
  {
    const toasts = []
    const saveDef = deferred()
    let saveCalls = 0
    let loadAllListCalls = 0
    const fileTextDef = deferred()
    let validateCalls = 0

    const origWindow = globalThis.window
    globalThis.window = {
      addEventListener: () => {},
      removeEventListener: () => {},
      setTimeout: (fn) => setTimeout(fn, 0),
    }
    try {
      const inst = compileSetup(
        'AdminPipelinesView.vue',
        '{ currentName, draftName, isBuiltin, nodes, edges, selectedNodeId, selectedEdgeId, saving, saveDraft, applyYamlToCanvas, onImportYamlFile }',
        {
          useBreadcrumbs: () => ({ set: () => {} }),
          useToast: () => ({
            ok: (m) => toasts.push(`ok:${m}`),
            err: (m) => toasts.push(`err:${m}`),
            info: (m) => toasts.push(`info:${m}`),
          }),
          api: {
            savePipeline: () => {
              saveCalls += 1
              return saveDef.promise
            },
            listPipelineModules: async () => ({
              items: [],
              custom_rules_dir_hint: '',
              custom_count: 0,
            }),
            listPipelines: async () => {
              loadAllListCalls += 1
              return { items: [], default: 'full' }
            },
            selectionGside: async () => ({ databases: [] }),
            getPipeline: async () => ({
              pipeline: { name: 'my-pipe', title: 'My', description: '', builtin: false, nodes: [], edges: [] },
              validation: { valid: true, errors: [], enabled_modules: [], topological_order: [] },
              yaml: '',
            }),
            validatePipeline: async () => {
              validateCalls += 1
              return {
                valid: true,
                errors: [],
                enabled_modules: [],
                topological_order: [],
                pipeline: { name: 'imported', title: 'Imp', description: '', builtin: false, nodes: [], edges: [] },
                yaml: 'name: imported',
              }
            },
          },
        },
      )

      // 1. applyYamlToCanvas clears stale selectedNodeId & selectedEdgeId while mounted
      inst.exposed.selectedNodeId.value = 'stale-node'
      inst.exposed.selectedEdgeId.value = 'stale-edge'
      await inst.exposed.applyYamlToCanvas()
      assert.equal(inst.exposed.selectedNodeId.value, null)
      assert.equal(inst.exposed.selectedEdgeId.value, null)
      validateCalls = 0
      toasts.length = 0

      // 2. Concurrent saveDraft locked + post-unmount saveDraft & onImportYamlFile suppressed
      inst.exposed.isBuiltin.value = false
      inst.exposed.draftName.value = 'my-pipe'
      const s1 = inst.exposed.saveDraft(false)
      const s2 = inst.exposed.saveDraft(false)
      assert.equal(saveCalls, 1)

      const inputEl = {
        files: [{ text: () => fileTextDef.promise }],
        value: 'picked.yaml',
      }
      const imp = inst.exposed.onImportYamlFile({ target: inputEl })
      inst.unmount()

      saveDef.resolve({ pipeline: { name: 'my-pipe' } })
      fileTextDef.resolve('name: imported')
      await Promise.all([s1, s2, imp])
      assert.equal(loadAllListCalls, 0)
      assert.equal(validateCalls, 0)
      assert.deepEqual(toasts, [])
      assert.equal(inputEl.value, '')
    } finally {
      globalThis.window = origWindow
    }
  }
})
