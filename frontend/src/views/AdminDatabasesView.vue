<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import { api } from '../api'
import type {
  DatabaseInstallJob,
  DatabaseStatusEntry,
  GmlstPayload,
  GsidePayload,
  SelectionOptions,
  SelectionSpecies,
} from '../types'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useToast } from '../composables/useToast'

const breadcrumbs = useBreadcrumbs()
const toast = useToast()
const loadGuard = useLatestRequest()
const loading = ref(true)
const saving = ref(false)
const error = ref('')
const installError = ref('')
const options = ref<SelectionOptions | null>(null)
const savedSnapshot = ref('')
const gside = ref<GsidePayload | null>(null)
const gmlst = ref<GmlstPayload | null>(null)
const activeTool = ref<'gspec' | 'gside' | 'gmlst'>('gspec')
const panels = ref<Record<string, string[]>>({})
const speciesCode = ref('')
const speciesDraft = ref<Record<string, string[]>>({})
const query = ref('')
const onlySelected = ref(false)
const installs = ref<Record<string, DatabaseInstallJob>>({})
const installBusy = ref('')
const gmlstQuery = ref('')
const onlyDownloaded = ref(false)
let statusTimer: number | undefined
let unmounted = false
let pollInFlight = false
let installsEpoch = 0

const panelOptions = computed(() => options.value?.panel_options ?? [])
const panelNames = computed(() => new Set(options.value?.all_panel_databases ?? []))

const currentSpecies = computed<SelectionSpecies | undefined>(() =>
  options.value?.species.find((row) => row.code === speciesCode.value),
)

const selectedForSpecies = computed(() => speciesDraft.value[speciesCode.value] ?? [])

const typingDatabases = computed(() => {
  const q = query.value.trim().toLowerCase()
  return (options.value?.databases ?? [])
    .filter((db) => !panelNames.value.has(db.name))
    .filter((db) => !q || db.name.toLowerCase().includes(q) || (db.description ?? '').toLowerCase().includes(q))
    .filter((db) => {
      if (!onlySelected.value) return true
      return selectedForSpecies.value.includes(db.name) || (currentSpecies.value?.defaults ?? []).includes(db.name)
    })
})

const allDatabases = computed(() => [
  ...panelOptions.value.map((row) => ({ name: row.name, installed: row.installed })),
  ...(options.value?.databases ?? []).map((row) => ({
    name: row.name,
    installed: Boolean(row.installed),
  })),
])

const installedCount = computed(() => {
  const seen = new Set<string>()
  let count = 0
  for (const row of allDatabases.value) {
    if (seen.has(row.name)) continue
    seen.add(row.name)
    if (row.installed) count += 1
  }
  return count
})

const selectedDefaultCount = computed(
  () => Object.values(panels.value).reduce((sum, values) => sum + values.length, 0),
)

const activeJob = computed<DatabaseInstallJob | undefined>(() =>
  Object.values(installs.value).find((job) => job.state === 'queued' || job.state === 'running'),
)

const gsideDatabases = computed(() => gside.value?.databases ?? [])
const gsideReady = computed(
  () => gsideDatabases.value.filter((row) => row.ready).length,
)

const gmlstSchemes = computed(() => {
  const q = gmlstQuery.value.trim().toLowerCase()
  return (gmlst.value?.schemes ?? [])
    .filter((row) => !onlyDownloaded.value || row.downloaded)
    .filter(
      (row) =>
        !q ||
        row.name.toLowerCase().includes(q) ||
        row.organism.toLowerCase().includes(q) ||
        row.display_name.toLowerCase().includes(q),
    )
    .sort((a, b) => Number(a.downloaded) - Number(b.downloaded) || a.name.localeCompare(b.name))
})

const dismissedFailedKeys = ref<Set<string>>(new Set())

function failedJobSignature(job: DatabaseInstallJob): string {
  return `${job.tool ?? 'gspec'}:${job.name}:${job.finished_at || job.started_at || ''}`
}

const failedJobs = computed(() =>
  Object.values(installs.value).filter(
    (job) => job.state === 'failed' && !dismissedFailedKeys.value.has(failedJobSignature(job)),
  ),
)

const ERROR_CODE_LABELS: Record<string, string> = {
  DOWNLOAD_FAILED: '下载失败',
  NETWORK_ERROR: '网络异常',
  TIMEOUT: '请求超时',
  DATADIR_CREATE_FAILED: '目录创建失败',
  INVALID_DATABASE: '数据库校验失败',
  INDEX_FAILED: '索引构建失败',
}

function formatInstallMessage(raw: string | null | undefined): string {
  const text = (raw ?? '').trim()
  if (!text) return '未知错误'
  if (text.startsWith('{') && text.endsWith('}')) {
    try {
      const parsed = JSON.parse(text) as Record<string, unknown>
      const code = typeof parsed.code === 'string' ? parsed.code.trim() : ''
      const msg =
        (typeof parsed.message === 'string' ? parsed.message.trim() : '') ||
        (typeof parsed.error === 'string' ? parsed.error.trim() : '')
      if (msg) {
        const prefix = ERROR_CODE_LABELS[code] ?? code
        let out = prefix ? `${prefix}：${msg}` : msg
        if (msg.includes('UNEXPECTED_EOF_WHILE_READING')) {
          out += '（上游服务器提前断开 TLS 连接，属源站网络/协议波动，可稍后重试）'
        }
        return out
      }
    } catch {
      // keep plain text
    }
  }
  return text
}

async function dismissFailed(job?: DatabaseInstallJob) {
  installError.value = ''
  const myEpoch = ++installsEpoch
  const nextDismissed = new Set(dismissedFailedKeys.value)
  const next = { ...installs.value }
  if (job) {
    nextDismissed.add(failedJobSignature(job))
    delete next[`${job.tool ?? 'gspec'}:${job.name}`]
  } else {
    for (const [key, item] of Object.entries(next)) {
      if (item.state === 'failed') {
        nextDismissed.add(failedJobSignature(item))
        delete next[key]
      }
    }
  }
  dismissedFailedKeys.value = nextDismissed
  installs.value = next
  try {
    const res = await api.dismissFailedInstalls(
      job ? { name: job.name, tool: job.tool ?? 'gspec' } : undefined,
    )
    if (unmounted || installsEpoch !== myEpoch) return
    applyInstalls(res.installs)
  } catch {
    // 后端不可用或旧守护进程时依赖 dismissedFailedKeys 保持隐藏
  }
}

function currentSnapshot(): string {
  const species: Record<string, string[]> = {}
  for (const [code, values] of Object.entries(speciesDraft.value)) {
    species[code] = values.filter((name) => !panelNames.value.has(name))
  }
  return JSON.stringify({ panels: panels.value, species })
}

const dirty = computed(
  () =>
    options.value !== null &&
    savedSnapshot.value !== '' &&
    currentSnapshot() !== savedSnapshot.value,
)

function installed(name: string): boolean {
  const panel = panelOptions.value.find((row) => row.name === name)
  if (panel) return panel.installed
  return Boolean(options.value?.databases.find((row) => row.name === name)?.installed)
}

function jobFor(
  name: string,
  tool: 'gspec' | 'gside' | 'gmlst' = 'gspec',
): DatabaseInstallJob | undefined {
  return installs.value[`${tool}:${name}`]
}

function setJob(job: DatabaseInstallJob, fallbackTool: 'gspec' | 'gside' | 'gmlst' = 'gspec'): void {
  installsEpoch += 1
  const tool = job.tool ?? fallbackTool
  installs.value = { ...installs.value, [`${tool}:${job.name}`]: job }
}

function installLabel(
  name: string,
  action: 'install' | 'update' = 'install',
  tool: 'gspec' | 'gside' | 'gmlst' = 'gspec',
): string {
  const job = jobFor(name, tool)
  const updating = action === 'update'
  if (job?.state === 'queued') return updating ? '更新排队中…' : '排队中…'
  if (job?.state === 'running') return updating ? '更新中…' : '安装中…'
  if (job?.state === 'failed') return updating ? '重试更新' : '重试安装'
  return updating ? '更新' : '安装'
}

function canInstall(name: string): boolean {
  if (installed(name)) return false
  return !activeJob.value && !installBusy.value
}

function canUpdate(name: string): boolean {
  if (!installed(name)) return false
  return !activeJob.value && !installBusy.value
}

function canInstallGside(database: string): boolean {
  const row = gside.value?.databases.find((item) => item.database === database)
  return Boolean(
    row && row.installable && !row.ready && !activeJob.value && !installBusy.value,
  )
}

function canUpdateGside(database: string): boolean {
  const row = gside.value?.databases.find((item) => item.database === database)
  return Boolean(
    row && row.installable && row.ready && !activeJob.value && !installBusy.value,
  )
}

function canInstallGmlst(name: string): boolean {
  const row = gmlst.value?.schemes.find((item) => item.name === name)
  return Boolean(row && !row.downloaded && !activeJob.value && !installBusy.value)
}

function canUpdateGmlst(name: string): boolean {
  const row = gmlst.value?.schemes.find((item) => item.name === name)
  return Boolean(row && row.downloaded && !activeJob.value && !installBusy.value)
}

function togglePanel(group: string, name: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  const current = panels.value[group] ?? []
  panels.value = {
    ...panels.value,
    [group]: checked
      ? [...current.filter((item) => item !== name), name]
      : current.filter((item) => item !== name),
  }
}

function toggleTyping(name: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  const current = speciesDraft.value[speciesCode.value] ?? []
  speciesDraft.value = {
    ...speciesDraft.value,
    [speciesCode.value]: checked
      ? [...current.filter((item) => item !== name), name]
      : current.filter((item) => item !== name),
  }
}

function applyInstalls(jobs: DatabaseInstallJob[]): void {
  installs.value = Object.fromEntries(
    jobs.map((job) => [`${job.tool ?? 'gspec'}:${job.name}`, job]),
  )
}

async function load(silent = false) {
  const token = loadGuard.next()
  const startEpoch = installsEpoch
  if (!silent) loading.value = true
  error.value = ''
  try {
    const [data, gsideData, gmlstData] = await Promise.all([
      api.selectionOptions(),
      api.selectionGside().catch(() => null),
      api.selectionGmlst().catch(() => null),
    ])
    if (unmounted || !loadGuard.isCurrent(token)) return
    options.value = data
    gside.value = gsideData
    gmlst.value = gmlstData
    if (!silent) {
      panels.value = Object.fromEntries(
        Object.entries(data.panels).map(([key, values]) => [key, [...values]]),
      )
      const draft: Record<string, string[]> = {}
      for (const row of data.species) {
        draft[row.code] = row.effective.filter((name) => !panelNames.value.has(name))
      }
      speciesDraft.value = draft
    }
    if (!speciesCode.value || !data.species.some((row) => row.code === speciesCode.value)) {
      speciesCode.value = data.species[0]?.code ?? ''
    }
    if (!silent) savedSnapshot.value = currentSnapshot()
    if (installsEpoch === startEpoch) {
      applyInstalls([
        ...(data.installs ?? []),
        ...(gsideData?.installs ?? []),
        ...(gmlstData?.installs ?? []),
      ])
    }
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载数据库配置失败'
  } finally {
    if (!silent && !unmounted && loadGuard.isCurrent(token)) loading.value = false
  }
}

async function save() {
  if (!options.value || saving.value) return
  if (!dirty.value) return
  const startEpoch = installsEpoch
  saving.value = true
  error.value = ''
  try {
    const species: Record<string, string[]> = {}
    for (const [code, values] of Object.entries(speciesDraft.value)) {
      species[code] = values.filter((name) => !panelNames.value.has(name))
    }
    const data = await api.updateSelection({ panels: panels.value, species })
    if (unmounted) return
    options.value = data
    savedSnapshot.value = currentSnapshot()
    if (installsEpoch === startEpoch) {
      installsEpoch += 1
      const preservedOtherTools = Object.values(installs.value).filter(
        (job) => (job.tool ?? 'gspec') !== 'gspec',
      )
      applyInstalls([...preservedOtherTools, ...(data.installs ?? [])])
    }
    toast.ok('数据库默认值已保存')
  } catch (err) {
    if (unmounted) return
    error.value = err instanceof Error ? err.message : '保存失败'
  } finally {
    if (!unmounted) saving.value = false
  }
}

async function install(name: string) {
  installError.value = ''
  installBusy.value = name
  try {
    const job = await api.installDatabase(name)
    setJob(job, 'gspec')
    toast.info(`开始安装 ${name}…`)
    void pollStatus()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : `安装 ${name} 失败`
  } finally {
    installBusy.value = ''
  }
}

async function updateDatabase(name: string) {
  installError.value = ''
  installBusy.value = name
  try {
    const job = await api.updateDatabase(name)
    setJob(job, 'gspec')
    toast.info(`开始更新 ${name}…`)
    void pollStatus()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : `更新 ${name} 失败`
  } finally {
    installBusy.value = ''
  }
}

async function installGside(name: string) {
  installError.value = ''
  installBusy.value = `gside:${name}`
  try {
    const job = await api.installGsideLayer(name)
    setJob(job, 'gside')
    toast.info(`开始安装 gside ${name}…`)
    void pollStatus()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : `安装 gside ${name} 失败`
  } finally {
    installBusy.value = ''
  }
}

async function updateGside(name: string) {
  installError.value = ''
  installBusy.value = `gside:${name}`
  try {
    const job = await api.updateGsideLayer(name)
    setJob(job, 'gside')
    toast.info(`开始更新 gside ${name}…`)
    void pollStatus()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : `更新 gside ${name} 失败`
  } finally {
    installBusy.value = ''
  }
}

async function installGmlst(name: string) {
  installError.value = ''
  installBusy.value = `gmlst:${name}`
  try {
    const job = await api.installGmlstScheme(name)
    setJob(job, 'gmlst')
    toast.info(`开始下载 gmlst ${name}…`)
    void pollStatus()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : `下载 gmlst ${name} 失败`
  } finally {
    installBusy.value = ''
  }
}

async function updateGmlst(name: string) {
  installError.value = ''
  installBusy.value = `gmlst:${name}`
  try {
    const job = await api.updateGmlstScheme(name)
    setJob(job, 'gmlst')
    toast.info(`开始更新 gmlst ${name}…`)
    void pollStatus()
  } catch (err) {
    installError.value = err instanceof Error ? err.message : `更新 gmlst ${name} 失败`
  } finally {
    installBusy.value = ''
  }
}

function applyInstalled(databases: Record<string, DatabaseStatusEntry>): void {
  if (!options.value) return
  const patch = <T extends { name: string; installed?: boolean }>(row: T): T => ({
    ...row,
    installed: databases[row.name]?.installed ?? row.installed,
  })
  options.value = {
    ...options.value,
    panel_options: options.value.panel_options.map(patch),
    databases: options.value.databases.map(patch),
  }
}

async function pollStatus() {
  if (unmounted || document.hidden || pollInFlight) return
  pollInFlight = true
  const startEpoch = installsEpoch
  const prevActive = activeJob.value
  const activeKey = prevActive
    ? Object.entries(installs.value).find(([, job]) => job === prevActive)?.[0] ?? ''
    : ''
  try {
    const data = await api.selectionStatus()
    if (unmounted) return
    applyInstalled(data.databases)
    if (data.gside) {
      gside.value = {
        ...(gside.value ?? { available: true, databases: [], installs: [] }),
        databases: (gside.value?.databases ?? []).map((row) => ({
          ...row,
          ready: data.gside?.[row.database]?.ready ?? row.ready,
        })),
      }
    }
    if (data.gmlst) {
      const nextSchemes = (gmlst.value?.schemes ?? []).map((row) => ({
        ...row,
        downloaded: data.gmlst?.[row.name]?.downloaded ?? row.downloaded,
      }))
      gmlst.value = {
        ...(gmlst.value ?? { available: true, schemes: [], downloaded: 0, installs: [] }),
        schemes: nextSchemes,
        downloaded: nextSchemes.filter((s) => s.downloaded).length,
      }
    }
    if (installsEpoch !== startEpoch) return
    applyInstalls(data.installs)
    if (activeKey && !activeJob.value) {
      const finished = installs.value[activeKey]
      if (finished && finished.state === 'failed') {
        toast.err(`${finished.name} ${finished.action === 'update' ? '更新' : '安装'}失败`)
      } else if (finished && finished.state === 'succeeded') {
        toast.ok(`${finished.name} ${finished.action === 'update' ? '更新' : '安装'}完成`)
      }
      await load(true)
    }
  } catch {
    // 轮询失败不打断页面；下次重试。外部 CLI 安装完成后会在这里自动出现。
  } finally {
    pollInFlight = false
  }
}

function scheduleNextPoll() {
  if (unmounted) return
  statusTimer = window.setTimeout(async () => {
    statusTimer = undefined
    await pollStatus()
    scheduleNextPoll()
  }, 4000)
}

function startStatusPolling() {
  if (statusTimer || unmounted) return
  scheduleNextPoll()
}

function stopStatusPolling() {
  unmounted = true
  loadGuard.invalidate()
  installsEpoch += 1
  if (statusTimer) {
    window.clearTimeout(statusTimer)
    statusTimer = undefined
  }
}

onMounted(() => {
  breadcrumbs.set([{ label: '数据库管理' }])
  void load()
  startStatusPolling()
})

onBeforeUnmount(stopStatusPolling)
</script>

<template>
  <div>
    <header class="pagehead">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="database" :size="14" /></span>
          系统
        </div>
        <h1 class="pagehead__title">数据库管理</h1>
        <p class="pagehead__sub">
          管理 gspec/gside/gmlst 三类参考数据：gspec 负责基因、血清型与毒素面板，
          gside 负责物种鉴定分层库，gmlst 负责 MLST/cgMLST 方案。未安装的库可直接在此安装，
          已安装/已下载的库可点击「更新」刷新（后台执行对应工具更新命令）。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load()">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="activeTool === 'gspec'"
          class="btn btn--primary"
          type="button"
          :disabled="loading || saving || !options || !dirty"
          @click="save"
        >
          <span v-if="saving" class="spinner" />
          <Icon v-else name="save" />
          保存默认值
        </button>
      </div>
    </header>

    <div v-if="error" class="form-error db-alert db-alert--dismiss" role="alert">
      <span>{{ error }}</span>
      <button class="btn btn--ghost btn--sm" type="button" @click="error = ''">
        <Icon name="x" :size="14" />
        关闭
      </button>
    </div>
    <div v-if="installError" class="form-error db-alert db-alert--dismiss" role="alert">
      <span>{{ installError }}</span>
      <button class="btn btn--ghost btn--sm" type="button" @click="installError = ''">
        <Icon name="x" :size="14" />
        关闭
      </button>
    </div>

    <div class="settings-layout">
      <nav class="settings-nav" aria-label="参考库家族">
        <button
          type="button"
          class="settings-nav__item"
          :class="{ 'is-active': activeTool === 'gspec' }"
          @click="activeTool = 'gspec'"
        >
          <Icon name="database" :size="15" />
          <span>gspec 参考库</span>
          <span v-if="options" class="settings-nav__meta mono">{{ installedCount }}</span>
        </button>
        <button
          type="button"
          class="settings-nav__item"
          :class="{ 'is-active': activeTool === 'gside' }"
          @click="activeTool = 'gside'"
        >
          <Icon name="layers" :size="15" />
          <span>gside 物种鉴定</span>
          <span v-if="gside" class="settings-nav__meta mono">{{ gsideReady }}/{{ gsideDatabases.length }}</span>
        </button>
        <button
          type="button"
          class="settings-nav__item"
          :class="{ 'is-active': activeTool === 'gmlst' }"
          @click="activeTool = 'gmlst'"
        >
          <Icon name="git-branch" :size="15" />
          <span>gmlst 分型方案</span>
          <span v-if="gmlst" class="settings-nav__meta mono">{{ gmlst.downloaded }}</span>
        </button>

        <div v-if="dirty && activeTool === 'gspec'" class="settings-nav__note">
          <span class="settings-nav__dot" aria-hidden="true" />
          有未保存的默认值变更
        </div>
      </nav>

      <div class="db-main">
        <section v-if="activeJob" class="install-banner" role="status">
          <span class="spinner" />
          <div class="install-banner__body">
            <strong>正在{{ activeJob.action === 'update' ? '更新' : '安装' }} {{ activeJob.name }}…</strong>
            <span class="card__hint">{{ activeJob.message || '下载并构建数据库，可能需要几分钟。' }}</span>
          </div>
        </section>

        <section v-if="failedJobs.length && !activeJob" class="install-banner install-banner--failed" role="alert">
          <Icon name="alert-circle" class="install-banner__icon" />
          <div class="install-banner__body">
            <strong>最近有 {{ failedJobs.length }} 个数据库安装/更新失败</strong>
            <div
              v-for="job in failedJobs"
              :key="`${job.tool ?? 'gspec'}:${job.name}`"
              class="install-banner__row"
            >
              <span class="card__hint">
                <strong>{{ job.name }}</strong>（{{ job.action === 'update' ? '更新' : '安装' }}失败）：{{ formatInstallMessage(job.message) }}
              </span>
              <button
                v-if="failedJobs.length > 1"
                class="icon-btn install-banner__row-close"
                type="button"
                :aria-label="`关闭 ${job.name} 失败提示`"
                title="关闭此条提示"
                @click="dismissFailed(job)"
              >
                <Icon name="x" :size="13" />
              </button>
            </div>
          </div>
          <button
            class="btn btn--ghost btn--sm install-banner__dismiss"
            type="button"
            @click="dismissFailed()"
          >
            <Icon name="x" :size="14" />
            关闭
          </button>
        </section>

        <template v-if="options && activeTool === 'gspec'">
          <section class="kpi-grid" aria-label="gspec 状态概览">
            <div class="kpi kpi--ok">
              <div class="kpi__label"><Icon name="check-circle" /> 已安装</div>
              <div class="kpi__value">{{ installedCount }}</div>
              <div class="kpi__foot">可用参考库数量</div>
            </div>
            <div class="kpi">
              <div class="kpi__label"><Icon name="layers" /> 默认面板库</div>
              <div class="kpi__value">{{ selectedDefaultCount }}</div>
              <div class="kpi__foot">通用筛查已勾选</div>
            </div>
            <div class="kpi">
              <div class="kpi__label"><Icon name="microscope" /> 物种特异库</div>
              <div class="kpi__value">{{ options.databases.filter((db) => !panelNames.has(db.name)).length }}</div>
              <div class="kpi__foot">血清型 / 毒素 / 分型</div>
            </div>
            <div class="kpi">
              <div class="kpi__label"><Icon name="folder" /> gspec 目录</div>
              <div class="kpi__value kpi__value--status">{{ options.catalog_available ? '可用' : '不可用' }}</div>
              <div class="kpi__foot">本地目录检查</div>
            </div>
          </section>

          <section class="card db-card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> 通用筛查面板</h2>
              <span class="card__hint">所有物种默认执行；提交任务时可逐个改选</span>
            </div>
            <div class="table-wrap">
              <table class="table db-table">
                <thead>
                  <tr>
                    <th scope="col" style="width: 56px">选择</th>
                    <th scope="col">数据库</th>
                    <th scope="col">分组</th>
                    <th scope="col">说明</th>
                    <th scope="col">状态</th>
                    <th scope="col" style="width: 126px">操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="db in panelOptions" :key="db.name">
                    <td data-label="选择">
                      <input
                        class="db-check"
                        type="checkbox"
                        :checked="(panels[db.category] ?? []).includes(db.name)"
                        :aria-label="`选择 ${db.name}`"
                        @change="togglePanel(db.category, db.name, $event)"
                      />
                    </td>
                    <td data-label="数据库"><code class="db-name">{{ db.name }}</code></td>
                    <td data-label="分组"><span class="db-kind">{{ db.category_label }}</span></td>
                    <td data-label="说明" class="db-desc">{{ db.description || '—' }}</td>
                    <td data-label="状态">
                      <span class="badge" :class="installed(db.name) ? 'badge--succeeded' : 'badge--failed'">
                        <span class="badge__dot" aria-hidden="true" />
                        {{ installed(db.name) ? '已安装' : '未安装' }}
                      </span>
                      <span
                        v-if="!installed(db.name) && (panels[db.category] ?? []).includes(db.name)"
                        class="db-pending-hint"
                        title="已勾选为默认筛查库，但尚未下载到本地，请点击右侧「安装」"
                      >
                        已设为默认 · 待安装
                      </span>
                    </td>
                    <td data-label="操作">
                      <button
                        v-if="installed(db.name)"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="!canUpdate(db.name)"
                        @click="updateDatabase(db.name)"
                      >
                        <span v-if="jobFor(db.name)?.state === 'running' || jobFor(db.name)?.state === 'queued'" class="spinner" />
                        <Icon v-else name="refresh-cw" />
                        {{ installLabel(db.name, 'update') }}
                      </button>
                      <button
                        v-else
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="!canInstall(db.name)"
                        @click="install(db.name)"
                      >
                        <span v-if="jobFor(db.name)?.state === 'running' || jobFor(db.name)?.state === 'queued'" class="spinner" />
                        <Icon v-else name="download" />
                        {{ installLabel(db.name) }}
                      </button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="card__foot">
              <p class="card__hint">
                未安装的库仍可保存为默认值，但分析预检会失败并提示
                <code>gspec db fetch -d &lt;库&gt;</code>。
              </p>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="microscope" /> 物种特异库</h2>
              <span class="card__hint">血清型 / 毒素 / 分子分型；不包含通用面板</span>
            </div>
            <div class="card__body stack">
              <div class="db-toolbar">
                <label class="field db-toolbar__field">
                  <span class="field__label">物种</span>
                  <select v-model="speciesCode" class="select">
                    <option v-for="row in options.species" :key="row.code" :value="row.code">
                      {{ row.code }} · {{ row.display_name }}
                    </option>
                  </select>
                </label>
                <label class="field db-toolbar__field">
                  <span class="field__label">筛选数据库</span>
                  <input v-model="query" class="input" placeholder="按库名或说明筛选…" />
                </label>
                <label class="db-toggle">
                  <input v-model="onlySelected" class="db-check" type="checkbox" />
                  只看已选/默认
                </label>
                <span v-if="currentSpecies" class="default-chips">
                  <span class="card__hint">注册表默认：</span>
                  <code v-for="name in currentSpecies.defaults" :key="name" class="db-chip">{{ name }}</code>
                  <span v-if="!currentSpecies.defaults.length" class="card__hint">无</span>
                </span>
              </div>

              <div class="table-wrap">
                <table class="table db-table">
                  <thead>
                    <tr>
                      <th scope="col" style="width: 56px">选择</th>
                      <th scope="col">数据库</th>
                      <th scope="col">类型</th>
                      <th scope="col">说明</th>
                      <th scope="col">状态</th>
                      <th scope="col" style="width: 126px">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="db in typingDatabases" :key="db.name">
                      <td data-label="选择">
                        <input
                          class="db-check"
                          type="checkbox"
                          :checked="selectedForSpecies.includes(db.name)"
                          :aria-label="`选择 ${db.name}`"
                          @change="toggleTyping(db.name, $event)"
                        />
                      </td>
                      <td data-label="数据库"><code class="db-name">{{ db.name }}</code></td>
                      <td data-label="类型"><span class="db-kind">{{ db.kind || 'gene' }}</span></td>
                      <td data-label="说明" class="db-desc">{{ db.description || '—' }}</td>
                      <td data-label="状态">
                        <span class="badge" :class="db.installed ? 'badge--succeeded' : 'badge--failed'">
                          <span class="badge__dot" aria-hidden="true" />
                          {{ db.installed ? '已安装' : '未安装' }}
                        </span>
                      </td>
                      <td data-label="操作">
                        <button
                          v-if="db.installed"
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="!canUpdate(db.name)"
                          @click="updateDatabase(db.name)"
                        >
                          <span v-if="jobFor(db.name)?.state === 'running' || jobFor(db.name)?.state === 'queued'" class="spinner" />
                          <Icon v-else name="refresh-cw" />
                          {{ installLabel(db.name, 'update') }}
                        </button>
                        <button
                          v-else
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="!canInstall(db.name)"
                          @click="install(db.name)"
                        >
                          <span v-if="jobFor(db.name)?.state === 'running' || jobFor(db.name)?.state === 'queued'" class="spinner" />
                          <Icon v-else name="download" />
                          {{ installLabel(db.name) }}
                        </button>
                      </td>
                    </tr>
                    <tr v-if="!typingDatabases.length">
                      <td colspan="6" class="muted" style="padding: 20px">没有匹配的数据库。</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div class="card__foot">
              <p class="card__hint">
                保存后写入 <code>{{ options.selection_path }}</code>；未修改的物种沿用注册表默认值。
              </p>
            </div>
          </section>
        </template>

        <template v-if="activeTool === 'gside'">
          <section class="kpi-grid kpi-grid--2" aria-label="gside 状态概览">
            <div class="kpi kpi--ok">
              <div class="kpi__label"><Icon name="check-circle" /> 已就绪层</div>
              <div class="kpi__value">{{ gsideReady }} / {{ gsideDatabases.length }}</div>
              <div class="kpi__foot">已检测到本地索引</div>
            </div>
            <div class="kpi">
              <div class="kpi__label"><Icon name="folder" /> gside 目录</div>
              <div class="kpi__value kpi__value--status">{{ gside?.available ? '可用' : '不可用' }}</div>
              <div class="kpi__foot">物种鉴定工具环境</div>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> gside 物种鉴定数据库</h2>
              <span class="card__hint">marker / ANI / mash / sourmash / GTDB-Tk 分层</span>
            </div>
            <div class="table-wrap">
              <table class="table db-table">
                <thead>
                  <tr>
                    <th scope="col">数据库</th>
                    <th scope="col">层级 / 说明</th>
                    <th scope="col">体积</th>
                    <th scope="col">输入</th>
                    <th scope="col">状态</th>
                    <th scope="col" style="width: 150px">操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="db in gsideDatabases" :key="db.database">
                    <td data-label="数据库">
                      <code class="db-name">{{ db.database }}</code>
                      <div class="db-desc">{{ db.default ? '默认库' : '命名库' }}</div>
                    </td>
                    <td data-label="层级 / 说明">
                      <span class="db-kind">{{ db.mode }}</span>
                      <div class="db-desc">{{ db.description || '—' }}</div>
                    </td>
                    <td data-label="体积" class="mono">{{ db.size || '—' }}</td>
                    <td data-label="输入" class="mono">{{ db.inputs || '—' }}</td>
                    <td data-label="状态">
                      <span class="badge" :class="db.ready ? 'badge--succeeded' : 'badge--failed'">
                        <span class="badge__dot" aria-hidden="true" />
                        {{ db.ready ? '已就绪' : '未安装' }}
                      </span>
                    </td>
                    <td data-label="操作">
                      <span v-if="db.ready && !db.installable" class="muted card__hint">本地库</span>
                      <button
                        v-else-if="db.ready"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="!canUpdateGside(db.database)"
                        @click="updateGside(db.mode)"
                      >
                        <span v-if="jobFor(db.mode, 'gside')?.state === 'running' || jobFor(db.mode, 'gside')?.state === 'queued'" class="spinner" />
                        <Icon v-else name="refresh-cw" />
                        {{ installLabel(db.mode, 'update', 'gside') }}
                      </button>
                      <button
                        v-else-if="db.installable"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="!canInstallGside(db.database)"
                        @click="installGside(db.mode)"
                      >
                        <span v-if="jobFor(db.mode, 'gside')?.state === 'running' || jobFor(db.mode, 'gside')?.state === 'queued'" class="spinner" />
                        <Icon v-else name="download" />
                        {{ installLabel(db.mode, 'install', 'gside') }}
                      </button>
                      <span v-else class="card__hint">自定义库：需本地 source</span>
                    </td>
                  </tr>
                  <tr v-if="!gsideDatabases.length">
                    <td colspan="6" class="muted" style="padding: 20px">
                      gside 不可用或没有返回数据库信息。
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="card__foot">
              <p class="card__hint">
                gside 的命名库（如 <code>marker:cpin</code>）是本地 bundled/自定义库，不通过 catalog 下载；
                未就绪时需要 <code>gside db setup --source &lt;本地目录&gt;</code>。<code>mash</code>/<code>sourmash</code> 体积较大；
                <code>gtdbtk</code> 约 98 GB，需要外部 GTDB-Tk 参考数据。安装后还需在 config 的
                <code>species_mode</code>/升级阶梯中选择对应库。
              </p>
            </div>
          </section>
        </template>

        <template v-if="activeTool === 'gmlst'">
          <section class="kpi-grid kpi-grid--2" aria-label="gmlst 状态概览">
            <div class="kpi kpi--ok">
              <div class="kpi__label"><Icon name="download" /> 已下载方案</div>
              <div class="kpi__value">{{ gmlst?.downloaded ?? 0 }} / {{ gmlst?.schemes.length ?? 0 }}</div>
              <div class="kpi__foot">本地 MLST / cgMLST 目录</div>
            </div>
            <div class="kpi">
              <div class="kpi__label"><Icon name="folder" /> gmlst 目录</div>
              <div class="kpi__value kpi__value--status">{{ gmlst?.available ? '可用' : '不可用' }}</div>
              <div class="kpi__foot">分型工具环境</div>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="git-branch" /> gmlst 分型方案</h2>
              <span class="card__hint">MLST / cgMLST / wgMLST 方案按需下载，已下载方案可更新</span>
            </div>
            <div class="card__body stack">
              <div class="db-toolbar">
                <label class="field db-toolbar__field">
                  <span class="field__label">搜索方案</span>
                  <input v-model="gmlstQuery" class="input" placeholder="方案名 / 物种 / 描述…" />
                </label>
                <label class="db-toggle">
                  <input v-model="onlyDownloaded" class="db-check" type="checkbox" />
                  只看已下载
                </label>
                <span class="filter-spacer" />
                <span class="card__hint">{{ gmlstSchemes.length }} 个方案</span>
              </div>

              <div class="table-wrap db-scroll-table">
                <table class="table db-table">
                  <thead>
                    <tr>
                      <th scope="col">方案</th>
                      <th scope="col">类型</th>
                      <th scope="col">物种</th>
                      <th scope="col" class="num">位点</th>
                      <th scope="col">状态</th>
                      <th scope="col" style="width: 126px">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="scheme in gmlstSchemes" :key="scheme.name">
                      <td data-label="方案">
                        <code class="db-name">{{ scheme.name }}</code>
                        <div class="db-desc">{{ scheme.display_name }}</div>
                      </td>
                      <td data-label="类型"><span class="db-kind">{{ scheme.scheme_type }}</span></td>
                      <td data-label="物种" class="db-desc">{{ scheme.organism || '—' }}</td>
                      <td data-label="位点" class="num">{{ scheme.n_loci ?? '—' }}</td>
                      <td data-label="状态">
                        <span class="badge" :class="scheme.downloaded ? 'badge--succeeded' : 'badge--failed'">
                          <span class="badge__dot" aria-hidden="true" />
                          {{ scheme.downloaded ? '已下载' : '未下载' }}
                        </span>
                      </td>
                      <td data-label="操作">
                        <button
                          v-if="scheme.downloaded"
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="!canUpdateGmlst(scheme.name)"
                          @click="updateGmlst(scheme.name)"
                        >
                          <span v-if="jobFor(scheme.name, 'gmlst')?.state === 'running' || jobFor(scheme.name, 'gmlst')?.state === 'queued'" class="spinner" />
                          <Icon v-else name="refresh-cw" />
                          {{ installLabel(scheme.name, 'update', 'gmlst') }}
                        </button>
                        <button
                          v-else
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="!canInstallGmlst(scheme.name)"
                          @click="installGmlst(scheme.name)"
                        >
                          <span v-if="jobFor(scheme.name, 'gmlst')?.state === 'running' || jobFor(scheme.name, 'gmlst')?.state === 'queued'" class="spinner" />
                          <Icon v-else name="download" />
                          {{ installLabel(scheme.name, 'install', 'gmlst') }}
                        </button>
                      </td>
                    </tr>
                    <tr v-if="!gmlstSchemes.length">
                      <td colspan="6" class="muted" style="padding: 20px">没有匹配的 gmlst 方案。</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div class="card__foot">
              <p class="card__hint">
                gmlst 方案下载后还需在 <code>tool_selection.yaml</code> 或
                <code>bacmap selection select</code> 中为该物种声明，才会进入分析流程；
                点击「更新」会执行 <code>gmlst scheme update</code> 刷新已下载方案的目录与数据。
              </p>
            </div>
          </section>
        </template>

        <div v-if="loading" class="card card--pad">
          <div class="skeleton" style="height: 220px" />
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.db-alert {
  margin-bottom: var(--sp-4);
}

.db-alert--dismiss {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}

.db-main {
  min-width: 0;
}

.db-card {
  margin-bottom: var(--sp-5);
}

.kpi-grid--2 {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.kpi__value--status {
  font-size: clamp(22px, 2.2vw, var(--fs-xl));
  line-height: 1.25;
}

.settings-nav__meta {
  margin-left: auto;
  color: var(--text-4);
  font-size: var(--fs-2xs);
}

.settings-nav__note {
  display: flex;
  align-items: center;
  gap: 7px;
  margin-top: var(--sp-3);
  padding: 8px 10px;
  border-top: 1px solid var(--border-subtle);
  color: var(--accent);
  font-size: var(--fs-xs);
  line-height: 1.4;
}

.settings-nav__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--accent);
  flex: none;
}

.install-banner {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: var(--sp-5);
  padding: 13px 16px;
  border: 1px solid var(--accent-line);
  border-left: 3px solid var(--accent);
  border-radius: var(--r-card);
  background: var(--accent-soft);
  color: var(--text-1);
}

.install-banner--failed {
  border-color: var(--st-fail-line);
  border-left-color: var(--st-fail-dot);
  background: var(--st-fail-bg);
}

.install-banner__icon {
  color: var(--st-fail-dot);
  margin-top: 2px;
}

.install-banner__body {
  display: grid;
  gap: 3px;
  flex: 1;
  min-width: 0;
  font-size: var(--fs-sm);
  overflow-wrap: anywhere;
}

.install-banner__dismiss {
  flex: none;
  margin-left: auto;
}

.install-banner__row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-2);
}

.install-banner__row-close {
  flex: none;
  padding: 2px;
}

.db-pending-hint {
  display: inline-block;
  margin-left: 6px;
  color: var(--st-await-fg, var(--text-3));
  font-size: var(--fs-2xs);
}

.db-check {
  width: 15px;
  height: 15px;
  accent-color: var(--accent);
  cursor: pointer;
}

.db-table td {
  vertical-align: middle;
}

.db-name {
  font-size: var(--fs-xs);
}

.db-kind {
  display: inline-block;
  padding: 1px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-inset);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
}

.db-desc {
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.45;
}

.db-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: var(--sp-3);
}

.db-toolbar__field {
  min-width: 190px;
}

.db-toggle {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding-bottom: 9px;
  color: var(--text-2);
  font-size: var(--fs-sm);
  cursor: pointer;
}

.default-chips {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  padding-bottom: 8px;
}

.db-chip {
  padding: 1px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-inset);
  color: var(--text-2);
  font-size: var(--fs-2xs);
}

.db-scroll-table {
  max-height: 560px;
  overflow: auto;
}
</style>
