<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import type { ECharts } from 'echarts/core'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import { ApiError, api } from '../api'
import type { CountItem, DatabaseStats, Overview, TaskRow } from '../types'
import SpeciesName from '../components/SpeciesName.vue'
import { fmtRelative, fmtTime, shortId, submitterShort, taskTypeIcon, taskTypeLabel } from '../lib/format'
import { mountChart } from '../lib/echarts'
import { useThemeColors } from '../lib/themeColors'
import { useAuth } from '../composables/useAuth'
import { publishPageContext } from '../composables/usePageContext'

const colors = useThemeColors()
const route = useRoute()
const router = useRouter()
function clearDenied() {
  const next = { ...route.query }
  delete next.denied
  void router.replace({ query: next })
}
const { isManager } = useAuth()

const tasks = ref<TaskRow[]>([])
const overview = ref<Overview | null>(null)
const stats = ref<DatabaseStats | null>(null)
const loading = ref(true)
const error = ref('')
const tasksError = ref('')

const statusEl = ref<HTMLElement>()
const trendEl = ref<HTMLElement>()
let statusChart: ECharts | undefined
let trendChart: ECharts | undefined

// 任务列表只取最近 200 条；统计接口可用时以统计库全量计数为准。
const listCounts = computed(() => {
  const out: Record<string, number> = {
    pending: 0,
    running: 0,
    paused: 0,
    awaiting_approval: 0,
    succeeded: 0,
    failed: 0,
    cancelled: 0,
  }
  for (const task of tasks.value) out[task.state] = (out[task.state] ?? 0) + 1
  return out
})

const statsAvailable = computed(() => stats.value !== null)

function stateCount(state: string): number {
  if (stats.value) return stats.value.tasks.by_state[state] ?? 0
  return listCounts.value[state] ?? 0
}

const total = computed(() => (stats.value ? stats.value.tasks.total : tasks.value.length))
const awaitingCount = computed(() => stateCount('awaiting_approval'))
const pending = computed(() => tasks.value.filter((t) => t.state === 'awaiting_approval'))
const shownPending = computed(() => pending.value.slice(0, 3))

// “最近任务”分页：每页 5 条（与趋势图/状态环图等高的一行三栏布局）。
const RECENT_PAGE_SIZE = 5
const recentPage = ref(1)
const recentTotal = computed(() => tasks.value.length)
const recentPageCount = computed(() =>
  Math.max(1, Math.ceil(recentTotal.value / RECENT_PAGE_SIZE)),
)
const recentPaged = computed(() => {
  const start = (recentPage.value - 1) * RECENT_PAGE_SIZE
  return tasks.value.slice(start, start + RECENT_PAGE_SIZE)
})
watch(recentPageCount, (n) => {
  if (recentPage.value > n) recentPage.value = n
})
function recentPrev() {
  if (recentPage.value > 1) recentPage.value -= 1
}
function recentNext() {
  if (recentPage.value < recentPageCount.value) recentPage.value += 1
}

const chartPalette = computed(() => ({
  tooltipBg: colors.value.tooltipBg,
  tooltipBorder: colors.value.tooltipBorder,
  text: colors.value.text,
  muted: colors.value.muted,
  axis: colors.value.axis,
  split: colors.value.split,
  pieBorder: colors.value.panel,
  bar: colors.value.accent,
  barTop: colors.value.accentSoft,
  running: colors.value.running,
  await: colors.value.await,
  ok: colors.value.ok,
  fail: colors.value.fail,
  cancel: colors.value.cancel,
  pending: colors.value.pending,
}))

const statusItems = computed(() => [
  { key: 'running', label: '运行中', value: stateCount('running'), color: chartPalette.value.running },
  { key: 'paused', label: '已暂停', value: stateCount('paused'), color: chartPalette.value.pending },
  { key: 'awaiting_approval', label: '待审批', value: stateCount('awaiting_approval'), color: chartPalette.value.await },
  { key: 'succeeded', label: '已完成', value: stateCount('succeeded'), color: chartPalette.value.ok },
  { key: 'failed', label: '已失败', value: stateCount('failed'), color: chartPalette.value.fail },
  { key: 'cancelled', label: '已取消', value: stateCount('cancelled'), color: chartPalette.value.cancel },
  { key: 'pending', label: '排队中', value: stateCount('pending'), color: chartPalette.value.pending },
])

const trend = computed(() => {
  const days: Array<{ label: string; value: number }> = []
  const now = new Date()
  for (let i = 6; i >= 0; i--) {
    const day = new Date(now.getFullYear(), now.getMonth(), now.getDate() - i)
    const key = `${day.getFullYear()}-${day.getMonth() + 1}-${day.getDate()}`
    days.push({
      label: `${String(day.getMonth() + 1).padStart(2, '0')}-${String(day.getDate()).padStart(2, '0')}`,
      value: tasks.value.filter((t) => {
        const d = new Date(t.created_at)
        return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}` === key
      }).length,
    })
  }
  return days
})

/** 全部 7 天都是 0（但确实有任务）：旧任务不在窗口内，空图坐标轴没有信息量。 */
const trendEmpty = computed(
  () => tasks.value.length > 0 && trend.value.every((d) => d.value === 0),
)

// 任务 KPI 与数据库概览同构：可点击进入对应筛选结果（此前只有数据库卡片可点）。
const taskKpis = computed(() => [
  {
    key: 'total',
    label: '总任务',
    value: total.value,
    foot: statsAvailable.value ? '全部任务记录' : '最近 200 条任务记录',
    icon: 'tasks',
    tone: '',
    to: { path: '/tasks' },
  },
  {
    key: 'running',
    label: '运行中',
    value: stateCount('running'),
    foot: '正在执行的分析管线',
    icon: 'runs',
    tone: 'kpi--running',
    to: { path: '/tasks', query: { state: 'running' } },
  },
  {
    key: 'awaiting',
    label: '待审批',
    value: awaitingCount.value,
    foot: '等待人工签名的门',
    icon: 'clock',
    tone: awaitingCount.value > 0 ? 'kpi--await kpi--alert' : 'kpi--await',
    to: { path: '/tasks', query: { state: 'awaiting_approval' } },
  },
  {
    key: 'succeeded',
    label: '已完成',
    value: stateCount('succeeded'),
    foot: '成功结束的任务',
    icon: 'check-circle',
    tone: 'kpi--ok',
    to: { path: '/tasks', query: { state: 'succeeded' } },
  },
  {
    key: 'failed',
    label: '已失败',
    value: stateCount('failed'),
    foot: '执行失败的任务',
    icon: 'alert-triangle',
    tone: stateCount('failed') > 0 ? 'kpi--fail kpi--alert' : 'kpi--fail',
    to: { path: '/tasks', query: { state: 'failed' } },
  },
  {
    key: 'cancelled',
    label: '已取消',
    value: stateCount('cancelled'),
    foot: '人工取消的任务',
    icon: 'ban',
    tone: 'kpi--cancel',
    to: { path: '/tasks', query: { state: 'cancelled' } },
  },
])

const dbKpis = computed(() => {
  const s = stats.value
  return [
    {
      label: '已分析菌株',
      value: s ? s.strains.total : '—',
      icon: 'records',
      foot: `已登记 ${s?.strains.registered ?? '—'} 株`,
      to: '/samples',
    },
    {
      label: '基因组对象',
      value: s ? s.gom.genome_objects : '—',
      icon: 'server',
      foot: `${s ? s.gom.isolates : '—'} 个分离物 · 版本不可变`,
      to: '/gom',
    },
    {
      label: '样本报告',
      value: s ? s.results.sample_reports : '—',
      icon: 'file-text',
      foot: '已完成分析样本',
      to: '/samples',
    },
    {
      label: '计划',
      value: s ? s.tasks.plans : '—',
      icon: 'plans',
      foot: '版本化任务提案',
      to: '/plans',
    },
    {
      label: '研究会话',
      value: s ? s.research.sessions : '—',
      icon: 'chart',
      foot: `研究 ${s ? s.research.studies : '—'} · 队列 ${s ? s.research.cohorts : '—'} · 断言 ${s ? s.research.claims : '—'}`,
      to: '/research',
    },
    {
      label: '知识库条目',
      value: s ? s.knowledge.entries : '—',
      icon: 'terminal',
      foot: '已审核知识条目',
      to: '/search',
    },
    {
      label: '运行记录',
      value: s ? s.runs.total : '—',
      icon: 'runs',
      foot: '可复现的运行证据',
      to: '/runs',
    },
    {
      label: '化验结果',
      value: s ? s.lab_results.total : '—',
      icon: 'check-circle',
      foot: `覆盖 ${s ? s.lab_results.strains : '—'} 个菌株`,
      to: '/records',
    },
  ]
})

type DistributionKey = 'serotypes' | 'mlst' | 'amr' | 'virulence'

interface DistributionRow extends CountItem {
  displayName: string
}

interface DistributionGroup {
  key: DistributionKey
  title: string
  label: string
  rows: DistributionRow[]
  total: number
}

const DISTRIBUTION_LIMIT = 10
const HIDDEN_DISTRIBUTION_NAMES = new Set(['', 'n/a', 'na', 'unknown', '未知'])

// 物种优先：全库混合的 ST/血清型/耐药没有生物学意义，必须按物种分层。
const speciesList = computed(() => stats.value?.strains.by_species ?? [])
const selectedSpecies = ref('')

watch(
  speciesList,
  (list) => {
    if (!list.some((entry) => entry.name === selectedSpecies.value)) {
      selectedSpecies.value = list[0]?.name ?? ''
    }
  },
  { immediate: true },
)

const distributionGroups = computed<DistributionGroup[]>(() => {
  const current = speciesList.value.find(
    (entry) => entry.name === selectedSpecies.value,
  )
  const groups: Array<{
    key: DistributionKey
    title: string
    label: string
    rows: CountItem[]
  }> = [
    { key: 'mlst', title: 'MLST ST 分布', rows: current?.mlst ?? [], label: 'ST' },
    { key: 'serotypes', title: '血清型分布', rows: current?.serotypes ?? [], label: '血清型' },
    { key: 'amr', title: '耐药基因 Top 10', rows: current?.amr_top ?? [], label: '基因' },
    { key: 'virulence', title: '毒力基因 Top 10', rows: current?.virulence_top ?? [], label: '基因' },
  ]

  return groups.map((group) => {
    const meaningful = group.rows.filter((row) => {
      const name = row.name.trim()
      return row.count > 0 && !HIDDEN_DISTRIBUTION_NAMES.has(name.toLowerCase())
    })
    return {
      ...group,
      rows: meaningful.slice(0, DISTRIBUTION_LIMIT).map((row) => ({
        ...row,
        displayName: row.name.trim(),
      })),
      total: meaningful.length,
    }
  })
})

const statusOption = computed(() => ({
  backgroundColor: 'transparent',
  tooltip: {
    trigger: 'item',
    backgroundColor: chartPalette.value.tooltipBg,
    borderColor: chartPalette.value.tooltipBorder,
    textStyle: { color: chartPalette.value.text, fontSize: 12 },
  },
  legend: {
    bottom: 0,
    left: 'center',
    textStyle: { color: chartPalette.value.muted, fontSize: 11 },
    itemWidth: 8,
    itemHeight: 8,
    itemGap: 14,
  },
  graphic: statusItems.value.some((item) => item.value > 0)
    ? [
        {
          type: 'text',
          left: 'center',
          top: '33%',
          style: {
            text: String(total.value),
            fill: chartPalette.value.text,
            fontSize: 22,
            fontWeight: 600,
          },
        },
        {
          type: 'text',
          left: 'center',
          top: '47%',
          style: { text: '任务', fill: chartPalette.value.muted, fontSize: 11 },
        },
      ]
    : {
        type: 'text',
        left: 'center',
        top: 'middle',
        style: { text: '还没有任务', fill: chartPalette.value.muted, fontSize: 12 },
      },
  series: [
    {
      type: 'pie',
      radius: ['58%', '78%'],
      center: ['50%', '43%'],
      avoidLabelOverlap: true,
      itemStyle: {
        borderColor: chartPalette.value.pieBorder,
        borderWidth: 3,
        borderRadius: 8,
      },
      label: { show: false },
      data: statusItems.value
        .filter((item) => item.value > 0)
        .map((item) => ({ name: item.label, value: item.value, itemStyle: { color: item.color } })),
    },
  ],
}))

const trendOption = computed(() => ({
  backgroundColor: 'transparent',
  grid: { left: 4, right: 8, top: 18, bottom: 22, containLabel: true },
  tooltip: {
    trigger: 'axis',
    backgroundColor: chartPalette.value.tooltipBg,
    borderColor: chartPalette.value.tooltipBorder,
    textStyle: { color: chartPalette.value.text, fontSize: 12 },
  },
  xAxis: {
    type: 'category',
    data: trend.value.map((d) => d.label),
    axisLine: { lineStyle: { color: chartPalette.value.axis } },
    axisTick: { show: false },
    axisLabel: { color: chartPalette.value.muted, fontSize: 10 },
  },
  yAxis: {
    type: 'value',
    minInterval: 1,
    splitLine: { lineStyle: { color: chartPalette.value.split } },
    axisLabel: { color: chartPalette.value.muted, fontSize: 10 },
  },
  series: [
    {
      type: 'bar',
      data: trend.value.map((d) => d.value),
      barWidth: '44%',
      itemStyle: {
        color: {
          type: 'linear',
          x: 0,
          y: 0,
          x2: 0,
          y2: 1,
          colorStops: [
            { offset: 0, color: chartPalette.value.barTop },
            { offset: 1, color: chartPalette.value.bar },
          ],
        },
        borderRadius: [6, 6, 0, 0],
      },
    },
  ],
}))

let unmounted = false
let renderSeq = 0

async function renderCharts() {
  const seq = ++renderSeq
  await nextTick()
  if (unmounted || seq !== renderSeq) return
  if (statusEl.value) {
    if (statusChart && statusChart.getDom() === statusEl.value) {
      statusChart.setOption(statusOption.value)
    } else {
      if (statusChart) {
        statusChart.dispose()
        statusChart = undefined
      }
      const mounted = await mountChart(statusEl.value, statusOption.value)
      if (unmounted || seq !== renderSeq) {
        if (mounted !== statusChart) mounted.dispose()
        return
      }
      statusChart = mounted
    }
  } else if (statusChart) {
    statusChart.dispose()
    statusChart = undefined
  }
  if (trendEl.value) {
    if (trendChart && trendChart.getDom() === trendEl.value) {
      trendChart.setOption(trendOption.value)
    } else {
      if (trendChart) {
        trendChart.dispose()
        trendChart = undefined
      }
      const mounted = await mountChart(trendEl.value, trendOption.value)
      if (unmounted || seq !== renderSeq) {
        if (mounted !== trendChart) mounted.dispose()
        return
      }
      trendChart = mounted
    }
  } else if (trendChart) {
    trendChart.dispose()
    trendChart = undefined
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    // 任务与数据库统计独立加载：统计接口不可用时，任务区仍然可用。
    const canReadManagerData = isManager.value
    const [taskRes, overviewRes, statsRes] = await Promise.allSettled([
      api.listTasks(200),
      canReadManagerData ? api.overview() : Promise.resolve(null),
      canReadManagerData ? api.stats() : Promise.resolve(null),
    ])
    const failures: string[] = []
    if (taskRes.status === 'fulfilled') {
      tasks.value = taskRes.value
      tasksError.value = ''
    } else {
      tasksError.value =
        taskRes.reason instanceof Error ? taskRes.reason.message : '任务列表加载失败'
      failures.push('任务列表加载失败')
    }
    if (overviewRes.status === 'fulfilled') {
      if (overviewRes.value) overview.value = overviewRes.value
    } else if (!(overviewRes.reason instanceof ApiError && overviewRes.reason.status === 403)) {
      failures.push('系统概览不可用')
    }
    if (statsRes.status === 'fulfilled') {
      if (statsRes.value) stats.value = statsRes.value
    } else if (!(statsRes.reason instanceof ApiError && statsRes.reason.status === 403)) {
      failures.push('数据库统计不可用（如服务刚升级，请重启 bacmap web）')
    }
    if (failures.length) error.value = failures.join('；')
    loading.value = false
    await renderCharts()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载失败'
  } finally {
    loading.value = false
  }
}

function resize() {
  statusChart?.resize()
  trendChart?.resize()
}

function maxCount(rows: CountItem[]): number {
  return Math.max(1, ...rows.map((row) => row.count))
}

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

onMounted(() => {
  void load()
  window.addEventListener('resize', resize)
})

onBeforeUnmount(() => {
  unmounted = true
  renderSeq += 1
  window.removeEventListener('resize', resize)
  statusChart?.dispose()
  statusChart = undefined
  trendChart?.dispose()
  trendChart = undefined
})

watch([statusItems, trend, colors], () => {
  void renderCharts()
})

publishPageContext(() => ({
  route: route.fullPath,
  entity_type: 'dashboard',
  entity_id: '',
  title: '仪表盘',
  summary: {
    strains_total: stats.value?.strains.total ?? 0,
    species_count: speciesList.value.length,
    tasks_total: total.value,
    tasks_running: stateCount('running'),
    tasks_awaiting_approval: awaitingCount.value,
    tasks_failed: stateCount('failed'),
  },
  data_class: 'D1',
}))
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <span class="pagehead__icon"><Icon name="dashboard" :size="25" /></span>
        <h1 class="pagehead__title">仪表盘</h1>
        <p class="pagehead__sub">
          本地病原菌分析任务、菌株库、表型/型别与证据链总览。数据不出本机。
        </p>
      </div>
      <div class="pagehead__actions">
        <RouterLink to="/tasks" class="btn btn--ghost">
          <Icon name="tasks" />
          全部任务
        </RouterLink>
      </div>
    </div>

    <section class="dash-hero" aria-labelledby="dash-hero-title">
      <div class="dash-hero__copy">
        <p class="dash-hero__eyebrow">
          <span class="dash-hero__eyebrow-dot" aria-hidden="true"></span>
          BACMAP · LOCAL GENOMIC OBSERVATORY
        </p>
        <h2 id="dash-hero-title" class="dash-hero__title">
          每一个碱基，<br /><em>皆有迹可循。</em>
        </h2>
        <p class="dash-hero__lede">
          本地病原基因组分析工作站。从测序数据、确定性管线到不可变证据链，全程留在本机。
        </p>
        <div class="dash-hero__meta">
          <span class="dash-hero__chip"><Icon name="shield-check" :size="13" /> D1–D4 · 数据边界</span>
          <span class="dash-hero__chip"><Icon name="server" :size="13" /> LOCAL-FIRST</span>
          <span class="dash-hero__chip"><Icon name="lock" :size="13" /> 零云端依赖</span>
        </div>
        <div class="dash-hero__actions">
          <RouterLink to="/tasks?new=1" class="btn btn--primary">
            <Icon name="plus" />
            提交分析任务
          </RouterLink>
          <RouterLink to="/samples" class="btn btn--ghost">
            浏览测序数据
            <Icon name="arrow-right" />
          </RouterLink>
        </div>
      </div>
      <div class="dash-hero__visual" aria-hidden="true">
        <svg class="dash-hero__svg" viewBox="0 0 440 440" focusable="false">
          <circle class="orbit-core" cx="220" cy="220" r="184" />
          <circle class="orbit-tick" cx="220" cy="220" r="206" />
          <g class="dash-hero__orbit dash-hero__orbit--slow">
            <circle
              class="orbit-accent"
              cx="220"
              cy="220"
              r="176"
              stroke-dasharray="250 90 18 92"
              transform="rotate(-24 220 220)"
            />
            <circle class="orbit-dot" cx="220" cy="44" r="4" />
            <circle class="orbit-dot-aqua" cx="396" cy="220" r="2.6" />
          </g>
          <g class="dash-hero__orbit dash-hero__orbit--rev">
            <circle
              class="orbit-aqua"
              cx="220"
              cy="220"
              r="132"
              stroke-dasharray="48 16 8 16"
              transform="rotate(18 220 220)"
            />
            <circle class="orbit-dot-aqua" cx="220" cy="88" r="3" />
            <circle class="orbit-dot" cx="352" cy="220" r="2.4" />
          </g>
          <circle class="orbit-base" cx="220" cy="220" r="96" />
          <path
            class="orbit-pulse"
            d="M 8 220 H 114 L 130 198 L 146 248 L 162 170 L 178 278 L 194 220 H 432"
          />
        </svg>
        <div class="dash-hero__dial">
          <span class="dash-hero__dial-eyebrow">TASK TRAJECTORY</span>
          <strong class="dash-hero__dial-value">{{ loading ? '—' : total }}</strong>
          <span class="dash-hero__dial-unit">总任务</span>
        </div>
        <div class="dash-hero__telemetry">
          <div>
            <span><Icon name="dna" :size="10" /> STRAINS</span>
            <strong>{{ loading ? '—' : (stats?.strains.total ?? 0) }}</strong>
          </div>
          <div>
            <span><Icon name="server" :size="10" /> OBJECTS</span>
            <strong>{{ loading ? '—' : (stats?.gom.genome_objects ?? 0) }}</strong>
          </div>
          <div>
            <span><Icon name="clock" :size="10" /> PENDING</span>
            <strong class="is-await">{{ loading ? '—' : awaitingCount }}</strong>
          </div>
        </div>
        <span class="dash-hero__coords">A · C · G · T / LOCAL ONLY</span>
      </div>
    </section>

    <section class="gray-hero" aria-hidden="true">
      <div class="gray-hero__left">
        <div class="gray-hero__logo">BACMAP / LOCAL GENOMIC EVIDENCE</div>
        <h2>LOCAL<br />GENOMIC<br />EVIDENCE</h2>
        <div class="gray-hero__meta">
          {{ total }} TASKS / {{ stats?.strains.total ?? 0 }} STRAINS<br />
          D1—D4 / LOCAL-FIRST / CLOUD OFF BY DEFAULT
        </div>
      </div>
      <div class="gray-hero__map">
        <span v-for="i in 12" :key="i" class="gray-hero__node" />
      </div>
    </section>

    <div v-if="!loading && awaitingCount > 0" class="pending-banner" role="status">
      <Icon name="clock" />
      <div class="pending-banner__text">
        <strong class="pending-banner__title">{{ awaitingCount }} 个任务等待审批</strong>
        <span class="pending-banner__hint">curate 发布、mine 产物签字等门需要人工确认后才会继续。</span>
        <div v-if="shownPending.length" class="pending-banner__list">
          <RouterLink
            v-for="task in shownPending"
            :key="task.task_id"
            :to="`/tasks/${task.task_id}`"
            class="pending-item"
          >
            <div>
              <span class="text-xs" style="color: var(--text-1)">
                {{ taskTypeLabel(task.task_type) }} · {{ fmtRelative(task.created_at) }}
              </span>
              <span class="muted mono text-xs" style="margin-left: 8px">
                {{ shortId(task.task_id, 12) }}
              </span>
            </div>
            <Icon name="chevron-right" />
          </RouterLink>
        </div>
      </div>
      <RouterLink
        v-if="awaitingCount === 1 && shownPending.length === 1"
        :to="`/tasks/${shownPending[0].task_id}`"
        class="btn btn--ghost btn--sm"
      >
        去审批
        <Icon name="arrow-right" />
      </RouterLink>
      <RouterLink
        v-else
        to="/tasks?state=awaiting_approval"
        class="btn btn--ghost btn--sm"
      >
        查看全部 {{ awaitingCount }} 个
        <Icon name="arrow-right" />
      </RouterLink>
    </div>

    <div v-if="route.query.denied" class="card card--pad" role="alert" style="margin-bottom: 16px">
      当前账号角色无权访问刚才的页面，已返回仪表盘。
      <button class="btn btn--ghost btn--sm" type="button" @click="clearDenied"><Icon name="check" :size="14" />知道了</button>
    </div>
    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <template v-if="loading">
      <div class="kpi-grid kpi-grid--tasks">
        <div v-for="i in 6" :key="i" class="kpi">
          <div class="skeleton" style="width: 70px" />
          <div class="skeleton" style="width: 52px; height: 30px; margin-top: 10px" />
        </div>
      </div>
      <div class="card card--pad"><div class="skeleton" style="height: 220px" /></div>
    </template>

    <template v-else>
      <section v-if="isManager" class="section">
        <div class="section__head">
          <h2 class="section__title"><Icon name="database" /> 数据库概览</h2>
          <span class="section__hint">GOM · 菌株索引 · 研究 · 知识库</span>
        </div>
        <div class="kpi-grid kpi-grid--db">
          <RouterLink v-for="item in dbKpis" :key="item.label" :to="item.to" class="kpi kpi--link">
            <div class="kpi__label"><Icon :name="item.icon" /> {{ item.label }}</div>
            <div class="kpi__value">{{ item.value }}</div>
            <div class="kpi__foot">
              {{ item.foot }}
              <Icon name="arrow-right" class="kpi__go" />
            </div>
          </RouterLink>
        </div>
      </section>

      <section class="section">
        <div class="section__head">
          <h2 class="section__title"><Icon name="tasks" /> 任务</h2>
          <span class="section__hint">{{ statsAvailable ? '全部任务' : '最近 200 条' }}</span>
        </div>
        <div class="kpi-grid kpi-grid--tasks">
          <RouterLink v-for="item in taskKpis" :key="item.key" :to="item.to" class="kpi kpi--link" :class="item.tone">
            <div class="kpi__label"><Icon :name="item.icon" /> {{ item.label }}</div>
            <div class="kpi__value">{{ item.value }}</div>
            <div class="kpi__foot">
              {{ item.foot }}
              <Icon name="arrow-right" class="kpi__go" />
            </div>
          </RouterLink>
        </div>
      </section>

      <div class="dash-row">
        <section class="card dash-row__panel">
          <div class="card__head">
            <h2 class="card__title"><Icon name="chart" /> 最近 7 天任务</h2>
          </div>
          <div v-if="tasksError && !tasks.length" class="card__body">
            <EmptyState
              title="任务列表加载失败"
              :hint="tasksError"
              icon="alert-triangle"
            >
              <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
            </EmptyState>
          </div>
          <div v-else-if="tasks.length && !trendEmpty" class="card__body card__body--fill">
            <div ref="trendEl" class="chart chart--sm" role="img" aria-label="最近 7 天任务数量柱状图" />
          </div>
          <EmptyState
            v-else-if="trendEmpty"
            title="最近 7 天没有新任务"
            hint="新提交的任务会按天出现在这里。"
            icon="chart"
          />
          <EmptyState v-else title="还没有任务" hint="提交分析任务后，这里显示最近 7 天的任务趋势。" icon="chart" />
        </section>

        <section class="card dash-row__panel">
          <div class="card__head">
            <h2 class="card__title"><Icon name="tasks" /> 任务状态分布</h2>
            <RouterLink to="/tasks" class="btn btn--ghost btn--sm"><Icon name="tasks" :size="14" />任务页</RouterLink>
          </div>
          <div v-if="tasksError && !tasks.length && !stats" class="card__body">
            <EmptyState
              title="任务状态不可用"
              :hint="tasksError"
              icon="alert-triangle"
            >
              <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
            </EmptyState>
          </div>
          <div v-else-if="total" class="card__body card__body--fill">
            <div ref="statusEl" class="chart chart--fill" role="img" aria-label="任务状态分布环形图" />
          </div>
          <EmptyState v-else title="还没有任务" hint="提交第一个任务后，这里显示各状态占比。" icon="tasks" />
        </section>

        <section class="card dash-row__panel dash-row__recent">
          <div class="card__head">
            <h2 class="card__title"><Icon name="clock" /> 最近任务</h2>
            <div class="card__actions">
              <div v-if="recentTotal" class="pager">
                <button
                  type="button"
                  class="pager__btn"
                  :disabled="recentPage <= 1"
                  aria-label="上一页"
                  @click="recentPrev"
                >
                  <Icon name="chevron-left" />
                </button>
                <span class="pager__state mono">{{ recentPage }} / {{ recentPageCount }}</span>
                <button
                  type="button"
                  class="pager__btn"
                  :disabled="recentPage >= recentPageCount"
                  aria-label="下一页"
                  @click="recentNext"
                >
                  <Icon name="chevron-right" />
                </button>
              </div>
              <RouterLink to="/tasks" class="btn btn--ghost btn--sm"><Icon name="arrow-right" :size="14" />全部</RouterLink>
            </div>
          </div>
          <div v-if="tasksError && !tasks.length" class="card__body">
            <EmptyState
              title="任务列表加载失败"
              :hint="tasksError"
              icon="alert-triangle"
            >
              <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
            </EmptyState>
          </div>
          <div v-else-if="recentPaged.length" class="table-wrap table-wrap--fill">
            <table class="table table--compact">
              <thead>
                <tr>
                  <th scope="col">任务 ID</th>
                  <th scope="col">类型</th>
                  <th scope="col">状态</th>
                  <th scope="col">提交人</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="task in recentPaged"
                  :key="task.task_id"
                  class="row-click"
                  tabindex="0"
                  @click="goRow($event, `/tasks/${task.task_id}`)"
                  @keydown.enter="goRow($event, `/tasks/${task.task_id}`)"
                >
                  <td data-label="任务 ID">
                    <RouterLink class="link-cell" :to="`/tasks/${task.task_id}`">
                      {{ shortId(task.task_id) }}
                    </RouterLink>
                    <div class="muted mono table__sub">{{ fmtTime(task.created_at) }}</div>
                  </td>
                  <td data-label="类型">
                    <span class="task-type-chip task-type-chip--compact nowrap">
                      <span class="task-type-chip__icon"><Icon :name="taskTypeIcon(task.task_type)" :size="12" /></span>
                      {{ taskTypeLabel(task.task_type) }}
                    </span>
                  </td>
                  <td data-label="状态" data-card="badge"><StatusBadge :state="task.state" /></td>
                  <td data-label="提交人"><span class="cell-trunc" :title="task.submitted_by">{{ submitterShort(task.submitted_by) }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState
            v-else
            title="还没有任务"
            hint="从任务页提交第一个分析任务；运行状态会实时出现在这里。"
            icon="tasks"
          >
            <RouterLink to="/tasks?new=1" class="btn btn--primary btn--sm"><Icon name="plus" :size="14" />提交任务</RouterLink>
          </EmptyState>
        </section>
      </div>

      <section v-if="isManager" class="section">
        <div class="section__head">
          <h2 id="species-panel-title" class="section__title"><Icon name="dna" /> 物种与型别分布</h2>
          <span class="section__hint">按已入库菌株分层；已登记未分析的样本不进入型别统计</span>
        </div>
        <section v-if="speciesList.length" class="species-panel" aria-labelledby="species-panel-title">
          <div class="species-tabs" role="tablist" aria-label="按物种查看型别分布">
            <button
              v-for="entry in speciesList"
              :key="entry.name"
              type="button"
              class="species-tab"
              :class="{ 'is-active': entry.name === selectedSpecies }"
              role="tab"
              :aria-selected="entry.name === selectedSpecies"
              @click="selectedSpecies = entry.name"
            >
              <span><SpeciesName :value="entry.name" /></span>
              <span class="species-tab__count mono">{{ entry.count }}</span>
            </button>
          </div>
          <div class="species-metrics" role="tabpanel">
            <section v-for="group in distributionGroups" :key="group.key" class="species-metric">
              <div class="species-metric__head">
                <h3 class="species-metric__title">{{ group.title }}</h3>
                <span class="species-metric__hint">
                  <template v-if="group.total > group.rows.length">
                    Top {{ group.rows.length }} · 共 {{ group.total }} 类
                  </template>
                  <template v-else>{{ group.total }} 类</template>
                </span>
              </div>
              <div
                v-if="group.rows.length"
                class="distribution"
                :class="`distribution--${group.key}`"
              >
                <div v-for="row in group.rows" :key="`${group.key}-${row.name}`" class="distribution__row">
                  <span class="distribution__name" :title="row.displayName">{{ row.displayName }}</span>
                  <span class="distribution__track">
                    <span class="distribution__bar" :style="{ width: `${(row.count / maxCount(group.rows)) * 100}%` }" />
                  </span>
                  <span class="distribution__count mono">{{ row.count }}</span>
                </div>
              </div>
              <EmptyState v-else title="该物种还没有数据" hint="完成该物种的分析后，型别与耐药统计会出现在这里。" icon="chart" />
            </section>
          </div>
        </section>
        <section v-else class="card">
          <EmptyState
            v-if="!stats"
            title="数据库统计不可用"
            :hint="error || '统计接口没有返回数据；请重启 bacmap web 后刷新。'"
            icon="chart"
          />
          <EmptyState
            v-else
            title="还没有菌株统计"
            hint="完成一次分析并写入 GOM 后，物种及其 MLST、血清型与 AMR 分布会出现在这里。"
            icon="chart"
          />
        </section>
      </section>

      <section v-if="isManager" class="card card--pad">
        <div class="card__head" style="padding: 0; border: 0; margin-bottom: 12px">
          <h2 class="card__title"><Icon name="monitor" /> 系统状态</h2>
          <RouterLink to="/overview" class="btn btn--ghost btn--sm"><Icon name="monitor" :size="14" />概览</RouterLink>
        </div>
        <dl v-if="overview" class="meta-grid">
          <div class="meta-item"><dt>沙箱</dt><dd>{{ overview.sandbox }}</dd></div>
          <div class="meta-item"><dt>数据上限</dt><dd>{{ overview.cloud_max_data_class }}</dd></div>
          <div class="meta-item"><dt>LLM 端点</dt><dd>{{ overview.endpoints.length }} 个</dd></div>
          <div class="meta-item"><dt>bacmap</dt><dd class="mono">{{ overview.versions.bacmap ?? '—' }}</dd></div>
        </dl>
      </section>
    </template>
  </div>
</template>

<style scoped>
.species-panel {
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-card);
  background:
    linear-gradient(180deg, rgba(255, 255, 255, 0.015) 0%, transparent 28%),
    var(--surface);
  box-shadow: var(--card-shadow, none);
}

.species-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border-subtle);
  background: transparent;
}

.species-tab {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border: 1px solid transparent;
  border-radius: 10px;
  background: transparent;
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-xs);
  cursor: pointer;
  transition:
    background-color var(--t-micro, 0.15s) ease,
    border-color var(--t-micro, 0.15s) ease,
    color var(--t-micro, 0.15s) ease;
}

.species-tab:hover {
  background: var(--surface-hover);
  color: var(--text-1);
}

.species-tab.is-active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--text-1);
  box-shadow: none;
}

.species-tab__count {
  padding: 1px 6px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--surface-soft);
  color: var(--text-3);
  font-size: 10.5px;
}

.species-tab.is-active .species-tab__count {
  border-color: var(--accent-line);
  color: var(--text-1);
}

.species-metrics {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.species-metric {
  min-width: 0;
  padding: 20px 22px;
  border-right: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
}

.species-metric:nth-child(2n) {
  border-right: 0;
}

.species-metric:nth-last-child(-n + 2) {
  border-bottom: 0;
}

.species-metric__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.species-metric__title {
  color: var(--text-1);
  font-size: var(--fs-sm);
  font-weight: 620;
}

.species-metric__hint {
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 10px;
  letter-spacing: 0.02em;
}

@media (max-width: 900px) {
  .species-metrics {
    grid-template-columns: 1fr;
  }

  .species-metric,
  .species-metric:nth-child(2n) {
    border-right: 0;
  }

  .species-metric:nth-last-child(2) {
    border-bottom: 1px solid var(--border-subtle);
  }
}

.section {
  margin-bottom: 24px;
}

.section__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}

.section__title {
  color: var(--text-1);
  font-size: 18px;
  font-weight: 640;
  letter-spacing: 0;
}

.section__hint {
  color: var(--text-3);
  font-size: 11.5px;
}

.kpi-grid--tasks {
  grid-template-columns: repeat(6, minmax(0, 1fr));
}

.kpi-grid--db {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

.pending-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-bottom: 22px;
  padding: 14px 18px;
  border: 1px solid var(--st-await-line);
  border-radius: var(--r-card);
  background: var(--st-await-bg);
}

.pending-banner > .icon {
  flex: none;
  width: 18px;
  height: 18px;
  color: var(--st-await-dot);
}

.pending-banner__text {
  display: grid;
  flex: 1;
  gap: 2px;
  min-width: 220px;
}

.pending-banner__title {
  color: var(--st-await-text);
  font-size: var(--fs-sm);
  font-weight: 600;
}

.pending-banner__hint {
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.pending-banner .btn {
  flex: none;
}

.pending-banner__list {
  display: grid;
  gap: 6px;
  margin-top: 8px;
}

.pending-banner__list .pending-item {
  padding: 7px 10px;
}

.pending-note {
  margin: 0;
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.6;
}

/* v1.10.19 一行三栏：7 天趋势 / 状态环图 / 最近任务（分页，等高） */
.dash-row {
  display: grid;
  grid-template-columns: minmax(0, 5fr) minmax(0, 4fr) minmax(0, 7fr);
  gap: 16px;
  align-items: stretch;
  margin-bottom: 24px;
}

.dash-row__panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.card__body--fill {
  display: flex;
  flex: 1 1 auto;
  min-height: 190px;
}

.card__body--fill .chart {
  flex: 1 1 auto;
  height: auto;
  min-height: 190px;
}

.chart--fill {
  flex: 1 1 auto;
  height: auto;
  min-height: 190px;
}

.table-wrap--fill {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  justify-content: flex-start;
  overflow: hidden;
}

.card__actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.pager {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.pager__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border: 1px solid var(--border);
  border-radius: 6px;
  background: var(--surface);
  color: var(--text-2);
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s;
}

.pager__btn:hover:not(:disabled) {
  color: var(--link);
  border-color: var(--link);
}

.pager__btn:disabled {
  opacity: 0.35;
  cursor: default;
}

.pager__state {
  min-width: 46px;
  text-align: center;
  font-size: var(--fs-2xs);
  color: var(--text-3);
}

.table--compact th {
  padding: 7px 12px;
}

.table--compact td {
  padding: 7px 12px;
  font-size: var(--fs-xs);
}

.table__sub {
  font-size: var(--fs-2xs);
}

/* 数据库概览卡片：可点击导航 */
.kpi--link {
  text-decoration: none;
  transition: border-color 0.15s, transform 0.15s;
}

.kpi--link:hover {
  border-color: var(--link);
}

.kpi--link .kpi__foot {
  display: flex;
  align-items: center;
  gap: 4px;
}

.kpi__go {
  flex: none;
  width: 13px;
  height: 13px;
  opacity: 0;
  transform: translateX(-3px);
  transition: opacity 0.15s, transform 0.15s;
}

.kpi--link:hover .kpi__go {
  opacity: 1;
  transform: none;
  color: var(--link);
}

.distribution-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
  align-items: start;
}

@media (min-width: 1100px) {
  .distribution-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.distribution {
  --dist-from: var(--accent);
  --dist-to: var(--link);
  display: grid;
  gap: 10px;
}

.distribution--mlst {
  --dist-from: var(--glow-aqua, #5eead4);
  --dist-to: var(--chart-1, #c6f36a);
}

.distribution--serotypes {
  --dist-from: #ded5ff;
  --dist-to: var(--chart-5, #b8a7ff);
}

.distribution--amr {
  --dist-from: #ffe7ae;
  --dist-to: var(--chart-3, #ffc66d);
}

.distribution--virulence {
  --dist-from: #ffc0b3;
  --dist-to: var(--chart-4, #ff8a73);
}

.distribution__row {
  display: grid;
  grid-template-columns: minmax(110px, 180px) minmax(0, 1fr) 48px;
  align-items: center;
  gap: 10px;
  font-size: var(--fs-xs);
}

.distribution__name {
  overflow: hidden;
  color: var(--text-2);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.distribution__track {
  height: 6px;
  overflow: hidden;
  border-radius: 999px;
  background: var(--surface-track);
}

.distribution__bar {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, var(--dist-from), var(--dist-to));
  box-shadow: 0 0 12px -6px var(--dist-to);
}

.distribution__count {
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: 11px;
  text-align: right;
}

.pending-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-soft);
  transition: border-color 140ms ease-out, background-color 140ms ease-out;
}

.pending-item:hover {
  border-color: var(--st-await-line);
  background: var(--st-await-bg);
}

.pending-item .icon {
  color: var(--text-4);
}

@media (max-width: 1180px) {
  .kpi-grid--tasks {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .kpi-grid--db {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .dash-row {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .dash-row__recent {
    grid-column: 1 / -1;
  }
}

@media (max-width: 760px) {
  .dash-row {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 640px) {
  .kpi-grid--tasks,
  .kpi-grid--db {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .distribution__row {
    grid-template-columns: minmax(90px, 130px) minmax(0, 1fr) 36px;
  }
}
</style>
