<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import type { ECharts } from 'echarts/core'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import SpeciesName from '../components/SpeciesName.vue'
import { ApiError, api } from '../api'
import type { CountItem, DatabaseStats, Overview, TaskEvent, TaskRow } from '../types'
import {
  fmtRelative,
  fmtTime,
  shortId,
  submitterShort,
  taskTypeIcon,
  taskTypeLabel,
} from '../lib/format'
import { formatWireEvent } from '../lib/events'
import { mountChart } from '../lib/echarts'
import { useThemeColors } from '../lib/themeColors'
import { useAuth } from '../composables/useAuth'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import { useLatestRequest } from '../composables/useLatestRequest'
import { publishPageContext } from '../composables/usePageContext'

const colors = useThemeColors()
const route = useRoute()
const router = useRouter()
const { openTaskDrawer } = useTaskDrawer()
const { isManager, hasPermission } = useAuth()
const loadGuard = useLatestRequest()

function clearDenied() {
  const next = { ...route.query }
  delete next.denied
  void router.replace({ query: next })
}

const tasks = ref<TaskRow[]>([])
const overview = ref<Overview | null>(null)
const stats = ref<DatabaseStats | null>(null)
const wireEvents = ref<TaskEvent[]>([])
const nodeVersion = ref('')
const loading = ref(true)
const error = ref('')
const tasksError = ref('')

const statusEl = ref<HTMLElement>()
const trendEl = ref<HTMLElement>()
let statusChart: ECharts | undefined
let trendChart: ECharts | undefined

const canSubmitTask = computed(() => hasPermission('task.submit'))

const dateline = computed(() => {
  const now = new Date()
  const weekdays = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六']
  const date = `${now.getFullYear()}年${now.getMonth() + 1}月${now.getDate()}日 · ${weekdays[now.getDay()]}`
  const ver = overview.value?.versions.bacmap || nodeVersion.value
  return ver ? `${date} · 本地节点 v${ver}` : `${date} · 本地节点`
})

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
const runningCount = computed(() => stateCount('running'))
const awaitingCount = computed(() => stateCount('awaiting_approval'))
const failedCount = computed(() => stateCount('failed'))
const pending = computed(() => tasks.value.filter((t) => t.state === 'awaiting_approval'))
const shownPending = computed(() => pending.value.slice(0, 4))

const ledeText = computed(() => {
  const s = stats.value
  if (s) {
    return `库内已归档 ${s.strains.total} 株已分析菌株（${s.gom.genome_objects} 个不可变基因组对象），累计 ${total.value} 项任务记录。数据与分析全程留在本地工作站。`
  }
  return '本地病原基因组分析、人工签批与不可变证据链总览。所有测序数据、比对结果与报告均留在本机。'
})

// “最近任务”分页：每页 8 条，与右侧工作站快讯等高对齐。
const RECENT_PAGE_SIZE = 8
const recentPage = ref(1)
const recentTotal = computed(() => tasks.value.length)
const recentPageCount = computed(() =>
  Math.max(1, Math.ceil(recentTotal.value / RECENT_PAGE_SIZE)),
)
const recentPaged = computed(() => {
  const start = (recentPage.value - 1) * RECENT_PAGE_SIZE
  return tasks.value.slice(start, start + RECENT_PAGE_SIZE)
})
const recentRangeText = computed(() => {
  if (!recentTotal.value) return ''
  const start = (recentPage.value - 1) * RECENT_PAGE_SIZE + 1
  const end = Math.min(recentPage.value * RECENT_PAGE_SIZE, recentTotal.value)
  return `显示第 ${start}–${end} 项 · 共 ${recentTotal.value} 项`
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

const statusItems = computed(() => [
  { key: 'running', label: '运行中', value: stateCount('running'), color: colors.value.running },
  { key: 'paused', label: '已暂停', value: stateCount('paused'), color: colors.value.pending },
  { key: 'awaiting_approval', label: '待审批', value: stateCount('awaiting_approval'), color: colors.value.await },
  { key: 'succeeded', label: '已完成', value: stateCount('succeeded'), color: colors.value.ok },
  { key: 'failed', label: '已失败', value: stateCount('failed'), color: colors.value.fail },
  { key: 'cancelled', label: '已取消', value: stateCount('cancelled'), color: colors.value.cancel },
  { key: 'pending', label: '排队中', value: stateCount('pending'), color: colors.value.pending },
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

const taskKpis = computed(() => [
  {
    key: 'total',
    label: '总任务',
    value: total.value,
    foot: statsAvailable.value ? '全部任务记录' : '最近 200 条',
    icon: 'tasks',
    tone: '',
    to: { path: '/tasks' },
  },
  {
    key: 'running',
    label: '运行中',
    value: runningCount.value,
    foot: '正在执行管线',
    icon: 'runs',
    tone: 'kpi--running',
    to: { path: '/tasks', query: { state: 'running' } },
  },
  {
    key: 'awaiting',
    label: '待审批',
    value: awaitingCount.value,
    foot: '等待人工签批',
    icon: 'clock',
    tone: awaitingCount.value > 0 ? 'kpi--await kpi--alert' : 'kpi--await',
    to: { path: '/tasks', query: { state: 'awaiting_approval' } },
  },
  {
    key: 'succeeded',
    label: '已完成',
    value: stateCount('succeeded'),
    foot: '成功结束任务',
    icon: 'check-circle',
    tone: 'kpi--ok',
    to: { path: '/tasks', query: { state: 'succeeded' } },
  },
  {
    key: 'failed',
    label: '已失败',
    value: failedCount.value,
    foot: '需要查阅日志',
    icon: 'alert-triangle',
    tone: failedCount.value > 0 ? 'kpi--fail kpi--alert' : 'kpi--fail',
    to: { path: '/tasks', query: { state: 'failed' } },
  },
  {
    key: 'cancelled',
    label: '已取消',
    value: stateCount('cancelled'),
    foot: '人工取消任务',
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
      foot: `${s ? s.gom.isolates : '—'} 分离物 · 不可变`,
      to: '/gom',
    },
    {
      label: '样本报告',
      value: s ? s.results.sample_reports : '—',
      icon: 'file-text',
      foot: '已完成分析报告',
      to: '/samples',
    },
    {
      label: '研究与计划',
      value: s ? s.research.sessions : '—',
      icon: 'flask-conical',
      foot: `研究 ${s ? s.research.studies : '—'} · 计划 ${s ? s.tasks.plans : '—'} · 断言 ${s ? s.research.claims : '—'}`,
      to: '/research',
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
    backgroundColor: colors.value.tooltipBg,
    borderColor: colors.value.tooltipBorder,
    textStyle: {
      color: colors.value.textStrong,
      fontFamily: colors.value.fontSans,
      fontSize: 12,
    },
  },
  legend: {
    bottom: 0,
    left: 'center',
    textStyle: {
      color: colors.value.muted,
      fontFamily: colors.value.fontSans,
      fontSize: 12,
    },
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
            fill: colors.value.textStrong,
            fontFamily: colors.value.fontDisplay,
            fontSize: 28,
            fontWeight: 500,
          },
        },
        {
          type: 'text',
          left: 'center',
          top: '50%',
          style: {
            text: '总任务',
            fill: colors.value.muted,
            fontFamily: colors.value.fontSans,
            fontSize: 11,
          },
        },
      ]
    : {
        type: 'text',
        left: 'center',
        top: 'middle',
        style: {
          text: '暂无任务',
          fill: colors.value.muted,
          fontFamily: colors.value.fontDisplay,
          fontSize: 13,
        },
      },
  series: [
    {
      type: 'pie',
      radius: ['58%', '76%'],
      center: ['50%', '43%'],
      avoidLabelOverlap: true,
      itemStyle: {
        borderColor: colors.value.panel,
        borderWidth: 2,
        borderRadius: 4,
      },
      label: { show: false },
      data: statusItems.value
        .filter((item) => item.value > 0)
        .map((item) => ({
          name: item.label,
          value: item.value,
          itemStyle: { color: item.color },
        })),
    },
  ],
}))

const trendOption = computed(() => ({
  backgroundColor: 'transparent',
  grid: { left: 6, right: 10, top: 18, bottom: 24, containLabel: true },
  tooltip: {
    trigger: 'axis',
    backgroundColor: colors.value.tooltipBg,
    borderColor: colors.value.tooltipBorder,
    textStyle: {
      color: colors.value.textStrong,
      fontFamily: colors.value.fontSans,
      fontSize: 12,
    },
  },
  xAxis: {
    type: 'category',
    data: trend.value.map((d) => d.label),
    axisLine: { lineStyle: { color: colors.value.axis } },
    axisTick: { show: false },
    splitLine: { show: false },
    axisLabel: {
      color: colors.value.muted,
      fontFamily: colors.value.fontSans,
      fontSize: 12,
    },
  },
  yAxis: {
    type: 'value',
    minInterval: 1,
    axisLine: { show: false },
    axisTick: { show: false },
    splitLine: { lineStyle: { color: colors.value.split } },
    axisLabel: {
      color: colors.value.muted,
      fontFamily: colors.value.fontSans,
      fontSize: 12,
    },
  },
  series: [
    {
      type: 'bar',
      data: trend.value.map((d) => d.value),
      barWidth: '42%',
      itemStyle: {
        color: colors.value.chart1,
        borderRadius: [4, 4, 0, 0],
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

const formattedWire = computed(() =>
  wireEvents.value.map((ev) => ({
    seq: ev.seq,
    occurredAt: ev.occurred_at,
    entry: formatWireEvent(ev),
  })),
)

const WIRE_LIMIT = 10
const WIRE_TAIL_WINDOW = 200

async function loadLatestWireEvents(): Promise<TaskEvent[]> {
  const meta = await api.listEvents({ limit: 1 })
  const maxSeq = Number(meta.max_seq ?? 0)
  if (!Number.isFinite(maxSeq) || maxSeq <= 0) return []
  let after = Math.max(0, maxSeq - WIRE_TAIL_WINDOW)
  let body = await api.listEvents({ after, limit: 250 })
  if (body.events.length < WIRE_LIMIT && after > 0) {
    after = Math.max(0, after - 500)
    body = await api.listEvents({ after, limit: 500 })
  }
  return body.events.slice(-WIRE_LIMIT).reverse()
}

async function load() {
  const token = loadGuard.next()
  loading.value = true
  error.value = ''
  try {
    const canReadManagerData = isManager.value
    const [taskRes, overviewRes, statsRes, eventsRes, capRes] = await Promise.allSettled([
      api.listTasks(200),
      canReadManagerData ? api.overview() : Promise.resolve(null),
      canReadManagerData ? api.stats() : Promise.resolve(null),
      canReadManagerData ? loadLatestWireEvents() : Promise.resolve<TaskEvent[] | null>(null),
      api.capabilities(),
    ])
    if (unmounted || !loadGuard.isCurrent(token)) return
    const failures: string[] = []
    if (taskRes.status === 'fulfilled') {
      tasks.value = taskRes.value
      tasksError.value = ''
    } else {
      tasksError.value =
        taskRes.reason instanceof Error ? taskRes.reason.message : '任务列表加载失败'
      failures.push('任务列表加载失败')
    }
    if (overviewRes.status === 'fulfilled' && overviewRes.value) {
      overview.value = overviewRes.value
    } else if (
      overviewRes.status === 'rejected' &&
      !(overviewRes.reason instanceof ApiError && overviewRes.reason.status === 403)
    ) {
      failures.push('系统概览不可用')
    }
    if (statsRes.status === 'fulfilled' && statsRes.value) {
      stats.value = statsRes.value
    } else if (
      statsRes.status === 'rejected' &&
      !(statsRes.reason instanceof ApiError && statsRes.reason.status === 403)
    ) {
      failures.push('数据库统计不可用（如服务刚升级，请重启 bacmap web）')
    }
    if (eventsRes.status === 'fulfilled' && eventsRes.value) {
      wireEvents.value = eventsRes.value
    }
    if (capRes.status === 'fulfilled' && capRes.value) {
      nodeVersion.value = capRes.value.bacmap_version
    }
    if (failures.length) error.value = failures.join('；')
    loading.value = false
    await renderCharts()
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载失败'
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) loading.value = false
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
  loadGuard.invalidate()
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
    tasks_running: runningCount.value,
    tasks_awaiting_approval: awaitingCount.value,
    tasks_failed: failedCount.value,
  },
  data_class: 'D1',
}))
</script>

<template>
  <div class="frontpage">
    <!-- Front Page Masthead -->
    <header class="frontpage__masthead">
      <div class="frontpage__lead">
        <div class="overline overline--accent frontpage__dateline">
          <span class="pagehead__icon" aria-hidden="true"><Icon name="dashboard" :size="14" /></span>
          <span>仪表盘 · {{ dateline }}</span>
        </div>
        <h1 class="frontpage__headline">
          让每个碱基，<span class="frontpage__headline-accent">皆有迹可循</span>
        </h1>
        <p class="frontpage__lede">{{ ledeText }}</p>
      </div>
      <div class="frontpage__actions">
        <button
          v-if="canSubmitTask"
          class="btn btn--primary"
          type="button"
          @click="openTaskDrawer()"
        >
          <Icon name="plus" :size="15" />
          新建分析任务
        </button>
        <RouterLink to="/samples" class="btn btn--ghost">
          浏览测序数据
          <Icon name="arrow-right" :size="14" />
        </RouterLink>
        <RouterLink to="/tasks" class="btn btn--ghost">
          全部任务
        </RouterLink>
      </div>
    </header>

    <div v-if="route.query.denied" class="card card--pad info-callout" role="alert" style="margin-bottom: 20px">
      <div class="inline-actions" style="justify-content: space-between">
        <span>当前账号角色无权访问刚才的页面，已返回仪表盘。</span>
        <button class="btn btn--ghost btn--sm" type="button" @click="clearDenied">
          <Icon name="check" :size="14" />
          知道了
        </button>
      </div>
    </div>
    <div v-if="error" class="form-error" style="margin-bottom: 20px">{{ error }}</div>

    <!-- Loading skeleton -->
    <template v-if="loading">
      <div class="kpi-grid kpi-grid--tasks">
        <div v-for="i in 6" :key="i" class="kpi">
          <div class="skeleton" style="width: 64px" />
          <div class="skeleton" style="width: 56px; height: 34px; margin-top: 12px" />
        </div>
      </div>
      <div class="card card--pad"><div class="skeleton" style="height: 220px" /></div>
    </template>

    <template v-else>
      <!-- KPI Data Ribbon: Task telemetry -->
      <section class="section" aria-label="任务实时指标">
        <div class="kpi-grid kpi-grid--tasks">
          <RouterLink
            v-for="item in taskKpis"
            :key="item.key"
            :to="item.to"
            class="kpi kpi--link"
            :class="item.tone"
          >
            <div class="kpi__label"><Icon :name="item.icon" /> {{ item.label }}</div>
            <div class="kpi__value">{{ item.value }}</div>
            <div class="kpi__foot">
              {{ item.foot }}
              <Icon name="arrow-right" :size="13" class="kpi__go" />
            </div>
          </RouterLink>
        </div>
      </section>

      <!-- Asymmetric 8/4 Front Page Grid: Lead (approvals + recent tasks) & Live Wire -->
      <div class="dash-grid section">
        <div class="dash-lead">
          <section v-if="awaitingCount > 0" class="card approval-notice" role="status">
            <div class="card__head">
              <h2 class="card__title">
                <Icon name="clock" />
                待人工签批（{{ awaitingCount }}）
              </h2>
              <RouterLink
                :to="awaitingCount === 1 && shownPending.length === 1 ? `/tasks/${shownPending[0].task_id}` : '/tasks?state=awaiting_approval'"
                class="link-btn text-xs"
              >
                {{ awaitingCount === 1 ? '立即签批 →' : '查看全部 →' }}
              </RouterLink>
            </div>
            <div class="approval-notice__list">
              <RouterLink
                v-for="task in shownPending"
                :key="task.task_id"
                :to="`/tasks/${task.task_id}`"
                class="approval-notice__item"
              >
                <span class="task-type-chip task-type-chip--compact">
                  <span class="task-type-chip__icon">
                    <Icon :name="taskTypeIcon(task.task_type)" :size="12" />
                  </span>
                  {{ taskTypeLabel(task.task_type) }}
                </span>
                <span class="mono muted text-xs">{{ shortId(task.task_id, 12) }}</span>
                <span class="muted text-xs approval-notice__time">{{ fmtRelative(task.created_at) }}</span>
                <Icon name="arrow-right" :size="14" class="approval-notice__arrow" />
              </RouterLink>
            </div>
          </section>

          <section class="card recent-card">
            <div class="card__head">
              <div>
                <div class="overline">RECENT TASKS</div>
                <h2 class="card__title">最近任务</h2>
              </div>
              <div class="card__actions">
                <div v-if="recentTotal > RECENT_PAGE_SIZE" class="mini-pager">
                  <button
                    type="button"
                    class="icon-btn mini-pager__btn"
                    :disabled="recentPage <= 1"
                    aria-label="上一页"
                    @click="recentPrev"
                  >
                    <Icon name="arrow-left" :size="13" />
                  </button>
                  <span class="mini-pager__state mono">{{ recentPage }} / {{ recentPageCount }}</span>
                  <button
                    type="button"
                    class="icon-btn mini-pager__btn"
                    :disabled="recentPage >= recentPageCount"
                    aria-label="下一页"
                    @click="recentNext"
                  >
                    <Icon name="arrow-right" :size="13" />
                  </button>
                </div>
                <RouterLink to="/tasks" class="link-btn text-xs">全部任务 →</RouterLink>
              </div>
            </div>

            <div v-if="tasksError && !tasks.length" class="card__body recent-card__body">
              <EmptyState title="任务列表加载失败" :hint="tasksError" icon="alert-triangle">
                <button class="btn btn--ghost btn--sm" type="button" @click="load">
                  <Icon name="refresh-cw" :size="14" />
                  重试
                </button>
              </EmptyState>
            </div>
            <template v-else-if="recentPaged.length">
              <div
                class="table-wrap recent-card__table"
                :class="{ 'is-partial': recentPaged.length < RECENT_PAGE_SIZE }"
              >
                <table class="table table--compact">
                  <thead>
                    <tr>
                      <th scope="col">任务 ID</th>
                      <th scope="col">类型</th>
                      <th scope="col">状态</th>
                      <th scope="col">提交人</th>
                      <th scope="col" class="num">时间</th>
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
                      <td data-label="任务 ID" data-card="title">
                        <RouterLink class="link-cell" :to="`/tasks/${task.task_id}`">
                          {{ shortId(task.task_id) }}
                        </RouterLink>
                      </td>
                      <td data-label="类型">
                        <span class="task-type-chip task-type-chip--compact nowrap">
                          <span class="task-type-chip__icon">
                            <Icon :name="taskTypeIcon(task.task_type)" :size="12" />
                          </span>
                          {{ taskTypeLabel(task.task_type) }}
                        </span>
                      </td>
                      <td data-label="状态" data-card="badge"><StatusBadge :state="task.state" /></td>
                      <td data-label="提交人">
                        <span class="cell-trunc" :title="task.submitted_by">
                          {{ submitterShort(task.submitted_by) }}
                        </span>
                      </td>
                      <td data-label="时间" class="num muted nowrap">{{ fmtTime(task.created_at) }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div class="recent-card__foot">
                <span class="mono muted text-xs">{{ recentRangeText }}</span>
                <span class="muted text-xs">按提交时间倒序</span>
              </div>
            </template>
            <div v-else class="recent-card__body">
              <EmptyState
                title="尚未记录任何任务"
                hint="点击右上角「新建任务」提交首次分析；状态、门控与证据链将实时呈现在头版。"
                icon="tasks"
              >
                <button v-if="canSubmitTask" class="btn btn--primary btn--sm" type="button" @click="openTaskDrawer()">
                  <Icon name="plus" :size="14" />
                  新建分析任务
                </button>
              </EmptyState>
            </div>
          </section>
        </div>

        <!-- 4-column Briefs / Live Wire -->
        <aside class="card wire-card" aria-label="系统快讯">
          <div class="card__head">
            <div>
              <div class="overline overline--accent">LIVE WIRE</div>
              <h2 class="card__title">工作站快讯</h2>
            </div>
            <span class="card__hint">{{ wireEvents.length }} 条</span>
          </div>
          <div class="wire-card__stage">
            <div v-if="formattedWire.length" class="timeline wire-card__body">
              <div
                v-for="row in formattedWire"
                :key="row.seq"
                class="timeline__item wire-item"
                :class="row.entry.toneClass"
              >
                <span class="timeline__dot" aria-hidden="true" />
                <div class="wire-item__content">
                  <div class="timeline__top">
                    <span class="wire-item__head">
                      <span class="wire-item__label">{{ row.entry.label }}</span>
                      <span
                        v-if="row.entry.badge"
                        class="wire-pill"
                        :class="row.entry.badgeTone && `wire-pill--${row.entry.badgeTone}`"
                      >
                        {{ row.entry.badge }}
                      </span>
                    </span>
                    <span class="timeline__time">{{ fmtRelative(row.occurredAt) }}</span>
                  </div>
                  <p class="timeline__body wire-item__summary" :title="row.entry.fullText">
                    <RouterLink v-if="row.entry.to" :to="row.entry.to" class="wire-item__link">
                      {{ row.entry.summary }}
                    </RouterLink>
                    <template v-else>{{ row.entry.summary }}</template>
                  </p>
                  <div v-if="row.entry.meta.length" class="wire-item__meta">
                    <span v-for="tag in row.entry.meta" :key="tag" class="wire-item__chip mono">
                      {{ tag }}
                    </span>
                  </div>
                </div>
              </div>
            </div>
            <div v-else class="wire-card__empty">
              <p class="wire-card__empty-title">暂无近期事件</p>
              <p class="muted text-xs">
                任务状态迁移、门控审阅与 SNV 预警将按时间顺序在此滚动呈现。
              </p>
            </div>
          </div>
        </aside>
      </div>

      <!-- Numbered Editorial Figures -->
      <section class="section" aria-label="统计图版">
        <div class="section__head">
          <h2 class="section__title">任务统计图版</h2>
          <span class="section__hint">{{ statsAvailable ? '全量统计' : '最近 200 条任务' }}</span>
        </div>
        <div class="dash-figures">
          <section class="card card--pad">
            <figure class="figure">
              <div v-if="tasksError && !tasks.length">
                <EmptyState title="任务列表加载失败" :hint="tasksError" icon="alert-triangle" />
              </div>
              <div
                v-else-if="tasks.length && !trendEmpty"
                ref="trendEl"
                class="chart"
                role="img"
                aria-label="最近 7 天任务数量柱状图"
              />
              <EmptyState
                v-else-if="trendEmpty"
                title="最近 7 天没有新任务"
                hint="新提交的任务会按日统计并呈现在此图版。"
              />
              <EmptyState
                v-else
                title="暂无趋势数据"
                hint="提交分析任务后，最近 7 天提交量分布将在此绘制。"
              />
              <figcaption>最近 7 天本地提交任务量日度分布</figcaption>
            </figure>
          </section>

          <section class="card card--pad">
            <figure class="figure">
              <div v-if="tasksError && !tasks.length && !stats">
                <EmptyState title="任务状态不可用" :hint="tasksError" icon="alert-triangle" />
              </div>
              <div
                v-else-if="total"
                ref="statusEl"
                class="chart"
                role="img"
                aria-label="任务状态分布环形图"
              />
              <EmptyState
                v-else
                title="暂无状态构成"
                hint="提交首个任务后，各生命周期状态占比将在此绘制。"
              />
              <figcaption>工作站全周期任务状态构成</figcaption>
            </figure>
          </section>
        </div>
      </section>

      <!-- Manager Archive Overview Ribbon -->
      <section v-if="isManager" class="section" aria-label="数据库档案概览">
        <div class="section__head">
          <h2 class="section__title">本地档案库</h2>
          <span class="section__hint">GOM · 菌株索引 · 研究 · 证据链</span>
        </div>
        <div class="kpi-grid kpi-grid--db">
          <RouterLink v-for="item in dbKpis" :key="item.label" :to="item.to" class="kpi kpi--link">
            <div class="kpi__label"><Icon :name="item.icon" /> {{ item.label }}</div>
            <div class="kpi__value">{{ item.value }}</div>
            <div class="kpi__foot">
              {{ item.foot }}
              <Icon name="arrow-right" :size="13" class="kpi__go" />
            </div>
          </RouterLink>
        </div>
      </section>

      <!-- Species & Genotype Distribution Plate -->
      <section v-if="isManager" class="section">
        <div class="section__head">
          <h2 id="species-panel-title" class="section__title">物种与型别分布</h2>
          <span class="section__hint">按已入库菌株分层统计</span>
        </div>
        <figure v-if="speciesList.length" class="figure">
          <section class="species-panel" aria-labelledby="species-panel-title">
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
                  <span class="species-metric__hint mono">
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
                      <span
                        class="distribution__bar"
                        :style="{ width: `${(row.count / maxCount(group.rows)) * 100}%` }"
                      />
                    </span>
                    <span class="distribution__count mono">{{ row.count }}</span>
                  </div>
                </div>
                <EmptyState
                  v-else
                  title="该物种暂无统计"
                  hint="完成该物种的分析并写入索引后，型别与基因频次将自动汇总。"
                />
              </section>
            </div>
          </section>
          <figcaption>已入库菌株按物种分层的 MLST、血清型、耐药与毒力基因 Top 10 分布</figcaption>
        </figure>
        <section v-else class="card">
          <EmptyState
            v-if="!stats"
            title="数据库统计不可用"
            :hint="error || '统计接口没有返回数据；请重启 bacmap web 后刷新。'"
          />
          <EmptyState
            v-else
            title="还没有菌株统计"
            hint="完成一次分析并写入 GOM 后，物种及其 MLST、血清型与 AMR 分布会出现在这里。"
          />
        </section>
      </section>

      <!-- System Colophon Strip -->
      <section v-if="isManager" class="card card--pad colophon-card">
        <div class="colophon-card__head">
          <div>
            <div class="overline">SYSTEM COLOPHON</div>
            <h2 class="card__title">本机运行环境</h2>
          </div>
          <RouterLink to="/overview" class="btn btn--ghost btn--sm">
            系统概览
            <Icon name="arrow-right" :size="13" />
          </RouterLink>
        </div>
        <dl v-if="overview" class="meta-grid colophon-card__grid">
          <div class="meta-item"><dt>容器沙箱</dt><dd class="mono">{{ overview.sandbox }}</dd></div>
          <div class="meta-item"><dt>外发数据上限</dt><dd class="mono">{{ overview.cloud_max_data_class }}</dd></div>
          <div class="meta-item"><dt>LLM 端点</dt><dd class="mono">{{ overview.endpoints.length }} 个</dd></div>
          <div class="meta-item"><dt>bacmap 版本</dt><dd class="mono">{{ overview.versions.bacmap ?? '—' }}</dd></div>
        </dl>
      </section>
    </template>
  </div>
</template>

<style scoped>
/* ---------- Front Page Masthead ---------- */
.frontpage__masthead {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 28px;
  padding-bottom: 28px;
  margin-bottom: 28px;
  border-bottom: 1px solid var(--border);
  animation: page-in 220ms var(--ease-out) both;
}

.frontpage__lead {
  min-width: 0;
  max-width: 740px;
}

.frontpage__dateline {
  display: flex;
  margin-bottom: 22px;
}

.frontpage__headline {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: clamp(32px, 4.2vw, 52px);
  font-weight: 480;
  font-variation-settings: "opsz" 64;
  letter-spacing: -0.02em;
  line-height: 1.16;
  text-wrap: balance;
}

.frontpage__headline-accent {
  color: var(--accent);
  font-style: normal;
  font-weight: 460;
}

.frontpage__lede {
  margin-top: 16px;
  color: var(--text-3);
  font-size: 15px;
  line-height: 1.68;
  max-width: 62ch;
}

.frontpage__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

/* ---------- KPI grids ---------- */
.kpi-grid--tasks {
  grid-template-columns: repeat(6, minmax(0, 1fr));
}

.kpi-grid--db {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

/* ---------- Pending approval notice ---------- */
.approval-notice {
  border-left: 3px solid var(--accent);
}

.approval-notice__list {
  display: grid;
}

.approval-notice__item {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 11px 22px;
  border-bottom: 1px solid var(--border-subtle);
  color: var(--text-1);
  transition: background-color var(--t-micro) var(--ease-out);
}

.approval-notice__item:last-child {
  border-bottom: 0;
}

.approval-notice__item:hover {
  background: var(--surface-hover);
}

.approval-notice__time {
  margin-left: auto;
}

.approval-notice__arrow {
  color: var(--text-4);
}

.approval-notice__item:hover .approval-notice__arrow {
  color: var(--accent);
}

/* ---------- Mini pager ---------- */
.card__actions {
  display: flex;
  align-items: center;
  gap: 12px;
}

.mini-pager {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.mini-pager__btn {
  width: 26px;
  height: 26px;
}

.mini-pager__state {
  min-width: 44px;
  text-align: center;
  font-size: 11.5px;
  color: var(--text-3);
}

/* ---------- Lead column & Recent tasks ---------- */
.dash-lead {
  display: flex;
  flex-direction: column;
  gap: 20px;
  min-width: 0;
}

.recent-card {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-height: 420px;
  overflow: hidden;
}

.recent-card__table {
  flex: 1 1 auto;
}

.recent-card__table.is-partial .table tbody tr:last-child td {
  border-bottom: 1px solid var(--border-subtle);
}

.recent-card__body {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  justify-content: center;
}

.recent-card__foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: auto;
  padding: 11px 22px;
  border-top: 1px solid var(--border-subtle);
  border-radius: 0 0 calc(var(--r-card) - 1px) calc(var(--r-card) - 1px);
  background: var(--panel);
}

/* ---------- Live Wire ---------- */
.wire-card {
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
}

.wire-card__stage {
  position: relative;
  flex: 1 1 auto;
  min-height: 0;
}

.wire-card__body {
  position: absolute;
  inset: 0;
  overflow-y: auto;
  scrollbar-width: thin;
  scrollbar-color: transparent transparent;
}

.wire-card__body:hover {
  scrollbar-color: var(--border-strong) transparent;
}

.wire-card__body::-webkit-scrollbar {
  width: 6px;
}

.wire-card__body::-webkit-scrollbar-track {
  background: transparent;
}

.wire-card__body::-webkit-scrollbar-thumb {
  border-radius: 999px;
  background: transparent;
}

.wire-card__body:hover::-webkit-scrollbar-thumb {
  background: var(--border-strong);
}

.wire-item__content {
  min-width: 0;
}

.wire-item__head {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.wire-item__label {
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 600;
}

.wire-pill {
  display: inline-flex;
  align-items: center;
  height: 18px;
  padding: 0 6px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-3);
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1;
  white-space: nowrap;
}

.wire-pill--ok {
  border-color: var(--st-ok-line);
  background: var(--st-ok-bg);
  color: var(--st-ok-text);
}

.wire-pill--fail {
  border-color: var(--st-fail-line);
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
}

.wire-pill--await {
  border-color: var(--st-await-line);
  background: var(--st-await-bg);
  color: var(--st-await-text);
}

.wire-pill--run {
  border-color: var(--st-running-line);
  background: var(--st-running-bg);
  color: var(--st-running-text);
}

.wire-item__summary {
  display: -webkit-box;
  margin-top: 4px;
  overflow: hidden;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  color: var(--text-2);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.wire-item__link {
  color: var(--text-2);
  transition: color var(--t-micro) var(--ease-out);
}

.wire-item__link:hover {
  color: var(--accent);
}

.wire-item__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 5px;
}

.wire-item__chip {
  padding: 1px 5px;
  border: 1px solid var(--border-subtle);
  border-radius: 4px;
  background: var(--surface-faint);
  color: var(--text-4);
  font-size: 10.5px;
  line-height: 1.4;
}

.wire-card__empty {
  display: flex;
  flex-direction: column;
  justify-content: center;
  height: 100%;
  padding: 28px 22px;
  text-align: center;
}

.wire-card__empty-title {
  margin-bottom: 6px;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 16px;
  font-style: italic;
}

/* ---------- Numbered figures ---------- */
.dash-figures {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 20px;
}

/* ---------- Species distribution plate ---------- */
.species-panel {
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--surface);
}

.species-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--border);
  background: var(--panel);
}

.species-tab {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 7px 12px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface);
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-xs);
  font-weight: 550;
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.species-tab:hover {
  border-color: var(--border-strong);
  color: var(--text-1);
}

.species-tab.is-active {
  border-color: var(--ink);
  background: var(--ink);
  color: var(--on-ink);
}

.species-tab__count {
  font-size: 11px;
  opacity: 0.78;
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
  margin-bottom: 14px;
}

.species-metric__title {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 520;
}

.species-metric__hint {
  color: var(--text-4);
  font-size: 11px;
}

.distribution {
  --bar-color: var(--chart-1);
  display: grid;
  gap: 9px;
}

.distribution--mlst {
  --bar-color: var(--chart-1);
}
.distribution--serotypes {
  --bar-color: var(--chart-5);
}
.distribution--amr {
  --bar-color: var(--chart-2);
}
.distribution--virulence {
  --bar-color: var(--chart-3);
}

.distribution__row {
  display: grid;
  grid-template-columns: minmax(100px, 168px) minmax(0, 1fr) 44px;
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
  border-radius: 3px;
  background: var(--surface-track);
}

.distribution__bar {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--bar-color);
}

.distribution__count {
  color: var(--text-3);
  font-size: 11.5px;
  text-align: right;
}

/* ---------- Colophon card ---------- */
.colophon-card__head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 16px;
  padding-bottom: 14px;
  margin-bottom: 16px;
  border-bottom: 1px solid var(--border-subtle);
}

.colophon-card__grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

@media (max-width: 1180px) {
  .kpi-grid--tasks {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .kpi-grid--db {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .colophon-card__grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 1100px) {
  .recent-card {
    min-height: 0;
  }
  .wire-card__stage {
    position: static;
  }
  .wire-card__body {
    position: static;
    max-height: 420px;
  }
  .wire-card__empty {
    height: auto;
  }
}

@media (max-width: 900px) {
  .frontpage__masthead {
    flex-direction: column;
    align-items: flex-start;
  }
  .dash-figures,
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

@media (max-width: 640px) {
  .kpi-grid--tasks,
  .kpi-grid--db,
  .colophon-card__grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .distribution__row {
    grid-template-columns: minmax(86px, 130px) minmax(0, 1fr) 36px;
  }
}
</style>
