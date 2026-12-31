<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import CopyButton from '../components/CopyButton.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import { publishPageContext } from '../composables/usePageContext'
import { sortRows } from '../lib/sortRows'
import { firstQuery, intQuery, queryRecordFromRoute, sameStringRecord } from '../lib/query'
import type { TaskRow, TaskState } from '../types'
import { appUrl, fmtDuration, fmtTime, shortId, stepLabel, submitterShort, taskTypeIcon, taskTypeLabel } from '../lib/format'
import { failureReason } from '../lib/tasks'

const route = useRoute()
const router = useRouter()
const requestGuard = useLatestRequest()
const sheetTemplateUrl = appUrl('/api/v1/sample-sheet/template.xlsx')

const STATE_VALUES: Array<'all' | TaskState> = [
  'all',
  'running',
  'awaiting_approval',
  'succeeded',
  'failed',
  'cancelled',
]
function stateFromQuery(value: unknown): 'all' | TaskState {
  const raw = firstQuery(value)
  return (STATE_VALUES as string[]).includes(raw) ? (raw as 'all' | TaskState) : 'all'
}
const RANGE_VALUES = ['all', '24h', '7d', '30d'] as const
type RangeKey = (typeof RANGE_VALUES)[number]
function rangeFromQuery(value: unknown): RangeKey {
  const raw = firstQuery(value)
  return (RANGE_VALUES as readonly string[]).includes(raw) ? (raw as RangeKey) : 'all'
}
function normalizeLimit(value: number): number {
  return Number.isFinite(value) && value > 0 ? Math.min(500, Math.floor(value)) : 25
}

type SortKey =
  | 'task_id'
  | 'task_type'
  | 'state'
  | 'current_step'
  | 'submitted_by'
  | 'created_at'
  | 'updated_at'
const SORT_KEYS: SortKey[] = [
  'task_id',
  'task_type',
  'state',
  'current_step',
  'submitted_by',
  'created_at',
  'updated_at',
]
function parseSortKey(value: unknown): SortKey | null {
  const raw = firstQuery(value)
  return (SORT_KEYS as string[]).includes(raw) ? (raw as SortKey) : null
}
function parseOrder(value: unknown): 'asc' | 'desc' | null {
  const raw = firstQuery(value)
  return raw === 'asc' || raw === 'desc' ? raw : null
}

const { openTaskDrawer } = useTaskDrawer()
const stateFilter = ref<'all' | TaskState>(stateFromQuery(route.query.state))
const typeFilter = ref(firstQuery(route.query.type) || 'all')
const query = ref(firstQuery(route.query.q))
const range = ref<RangeKey>(rangeFromQuery(route.query.range))
const filtersOpen = ref(false)
const activeFilterCount = computed(
  () =>
    (stateFilter.value !== 'all' ? 1 : 0) +
    (range.value !== 'all' ? 1 : 0) +
    (typeFilter.value !== 'all' ? 1 : 0),
)
const rangeChips: Array<{ value: RangeKey; label: string }> = [
  { value: 'all', label: '全部时间' },
  { value: '24h', label: '24 小时' },
  { value: '7d', label: '7 天' },
  { value: '30d', label: '30 天' },
]
const RANGE_MS: Record<'24h' | '7d' | '30d', number> = {
  '24h': 24 * 3600_000,
  '7d': 7 * 24 * 3600_000,
  '30d': 30 * 24 * 3600_000,
}
const { sort, order, changeSort: applySort } = useTableSort<SortKey>(
  'bacmap-tasks-sort',
  'created_at',
  'desc',
)
const routeSort = parseSortKey(route.query.sort)
if (routeSort) sort.value = routeSort
const routeOrder = parseOrder(route.query.order)
if (routeOrder) order.value = routeOrder
else if (routeSort) order.value = 'asc'
const offset = ref(intQuery(route.query.offset, 0, 0))
const limit = ref(normalizeLimit(intQuery(route.query.limit, 25, 1)))

const serverTasks = ref<TaskRow[]>([])
const serverTotal = ref(0)
const allTasks = ref<TaskRow[]>([])
const allTasksLoaded = ref(false)
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const scanProgress = ref('')
let applyingRoute = false
let queryTimer: ReturnType<typeof setTimeout> | undefined

/** 未结束（运行/排队/待审批）：显示进度与已运行时长。 */
function isActive(task: TaskRow): boolean {
  return ['running', 'pending', 'awaiting_approval'].includes(String(task.state))
}

const stateChips: Array<{ value: 'all' | TaskState; label: string }> = [
  { value: 'all', label: '全部' },
  { value: 'running', label: '运行中' },
  { value: 'awaiting_approval', label: '待审批' },
  { value: 'succeeded', label: '已完成' },
  { value: 'failed', label: '失败' },
  { value: 'cancelled', label: '已取消' },
]

/**
 * 后端 `/tasks` 支持 offset/limit/total、task_type 与 sort/order；仅状态/关键词/时间范围
 * 过滤需要扫描全部任务页并在本地过滤，避免只筛最近一页。
 */
const needsFullScan = computed(
  () =>
    stateFilter.value !== 'all' ||
    query.value.trim() !== '' ||
    range.value !== 'all',
)

const orderedAll = computed(() => {
  const q = query.value.trim().toLowerCase()
  const since =
    range.value === 'all' ? 0 : Date.now() - RANGE_MS[range.value as '24h' | '7d' | '30d']
  const filtered = allTasks.value.filter((task) => {
    if (stateFilter.value !== 'all' && task.state !== stateFilter.value) return false
    if (typeFilter.value !== 'all' && task.task_type !== typeFilter.value) return false
    if (since) {
      const created = Date.parse(task.created_at)
      if (!Number.isNaN(created) && created < since) return false
    }
    if (!q) return true
    return (
      task.task_id.toLowerCase().includes(q) ||
      task.submitted_by.toLowerCase().includes(q) ||
      task.task_type.toLowerCase().includes(q) ||
      (task.current_step ?? '').toLowerCase().includes(q) ||
      (task.message ?? '').toLowerCase().includes(q)
    )
  })
  return sortRows(filtered, sort.value, order.value, 'task_id')
})

const viewLoading = computed(
  () => loading.value || (needsFullScan.value && !allTasksLoaded.value && !error.value),
)
const filteredCount = computed(() =>
  needsFullScan.value ? orderedAll.value.length : serverTotal.value,
)
const pageRows = computed(() =>
  needsFullScan.value
    ? orderedAll.value.slice(offset.value, offset.value + limit.value)
    : serverTasks.value,
)
const isEmptyDataset = computed(() => {
  if (needsFullScan.value) return allTasksLoaded.value && allTasks.value.length === 0
  return typeFilter.value === 'all' && serverTotal.value === 0
})
const countHint = computed(() => {
  if (scanProgress.value) return scanProgress.value
  if (needsFullScan.value) {
    return `筛选 ${filteredCount.value} / 全部 ${allTasks.value.length} 条`
  }
  return `${serverTotal.value} 条`
})
const types = computed(() => {
  const source = needsFullScan.value ? allTasks.value : serverTasks.value
  const set = new Set(source.map((task) => task.task_type))
  if (typeFilter.value !== 'all') set.add(typeFilter.value)
  return Array.from(set).sort()
})

interface TasksQueryState {
  state: 'all' | TaskState
  type: string
  query: string
  range: RangeKey
  offset: number
  limit: number
  sort: SortKey
  order: 'asc' | 'desc'
}

function buildQueryFromState(): Record<string, string> {
  const next: Record<string, string> = { sort: sort.value, order: order.value }
  if (stateFilter.value !== 'all') next.state = stateFilter.value
  if (typeFilter.value !== 'all') next.type = typeFilter.value
  if (query.value.trim()) next.q = query.value.trim()
  if (range.value !== 'all') next.range = range.value
  if (offset.value > 0) next.offset = String(offset.value)
  if (limit.value !== 25) next.limit = String(limit.value)
  return next
}

function stateFromRoute(): TasksQueryState {
  return {
    state: stateFromQuery(route.query.state),
    type: firstQuery(route.query.type) || 'all',
    query: firstQuery(route.query.q),
    range: rangeFromQuery(route.query.range),
    offset: intQuery(route.query.offset, 0, 0),
    limit: normalizeLimit(intQuery(route.query.limit, 25, 1)),
    sort: parseSortKey(route.query.sort) ?? 'created_at',
    order: parseOrder(route.query.order) ?? 'desc',
  }
}

function stateMatchesRoute(): boolean {
  const current = stateFromRoute()
  return (
    current.state === stateFilter.value &&
    current.type === typeFilter.value &&
    current.query === query.value &&
    current.range === range.value &&
    current.offset === offset.value &&
    current.limit === limit.value &&
    current.sort === sort.value &&
    current.order === order.value
  )
}

function clearQueryTimer() {
  if (queryTimer) {
    clearTimeout(queryTimer)
    queryTimer = undefined
  }
}

function applyRoute() {
  clearQueryTimer()
  const current = stateFromRoute()
  applyingRoute = true
  stateFilter.value = current.state
  typeFilter.value = current.type
  query.value = current.query
  range.value = current.range
  offset.value = current.offset
  limit.value = current.limit
  sort.value = current.sort
  order.value = current.order
  applyingRoute = false
}

const ROUTE_KEYS = ['state', 'type', 'q', 'range', 'offset', 'limit', 'sort', 'order'] as const

function writeRoute() {
  const next = buildQueryFromState()
  const current = queryRecordFromRoute(route.query, ROUTE_KEYS)
  if (sameStringRecord(next, current)) return
  void router.replace({ query: next })
}

function changePage(value: number) {
  clearQueryTimer()
  offset.value = value
  writeRoute()
  void load()
}

function changeLimit(value: number) {
  clearQueryTimer()
  limit.value = normalizeLimit(value)
  offset.value = 0
  writeRoute()
  void load()
}

function changeSort(key: SortKey) {
  clearQueryTimer()
  applySort(key)
  offset.value = 0
  writeRoute()
  void load()
}

async function fetchAllTaskPages(token: number): Promise<TaskRow[]> {
  const out: TaskRow[] = []
  let nextOffset = 0
  for (let pageIndex = 0; pageIndex < 10000; pageIndex += 1) {
    const page = await api.taskPage(nextOffset, 500, '', 'created_at', 'desc')
    if (!requestGuard.isCurrent(token)) return []
    out.push(...page.items)
    nextOffset += page.items.length
    scanProgress.value = `正在读取全部任务… ${Math.min(nextOffset, page.total)}/${page.total}`
    if (page.items.length === 0 || nextOffset >= page.total) break
  }
  return out
}

function clampFullScanOffset() {
  if (!needsFullScan.value) return false
  const count = orderedAll.value.length
  if (count > 0 && offset.value >= count) {
    offset.value = Math.max(0, Math.floor((count - 1) / limit.value) * limit.value)
    return true
  }
  if (count === 0 && offset.value !== 0) {
    offset.value = 0
    return true
  }
  return false
}

async function load(initial = false, force = false) {
  if (needsFullScan.value && allTasksLoaded.value && !force) {
    error.value = ''
    scanProgress.value = ''
    if (clampFullScanOffset()) writeRoute()
    loading.value = false
    refreshing.value = false
    return
  }
  const token = requestGuard.next()
  if (initial || (needsFullScan.value && !allTasksLoaded.value)) loading.value = true
  else refreshing.value = true
  error.value = ''
  try {
    if (needsFullScan.value) {
      if (!allTasksLoaded.value || force) {
        const rows = await fetchAllTaskPages(token)
        if (!requestGuard.isCurrent(token)) return
        allTasks.value = rows
        allTasksLoaded.value = true
      }
      if (clampFullScanOffset()) writeRoute()
    } else {
      if (force) allTasksLoaded.value = false
      const params = {
        offset: offset.value,
        limit: limit.value,
        taskType: typeFilter.value === 'all' ? '' : typeFilter.value,
        sort: sort.value,
        order: order.value,
      }
      const page = await api.taskPage(
        params.offset,
        params.limit,
        params.taskType,
        params.sort,
        params.order,
      )
      if (!requestGuard.isCurrent(token)) return
      serverTasks.value = page.items
      serverTotal.value = page.total
      if (params.offset >= page.total && page.total > 0) {
        offset.value = Math.max(0, Math.floor((page.total - 1) / params.limit) * params.limit)
        writeRoute()
        await load(false, force)
        return
      }
    }
  } catch (err) {
    if (!requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载任务失败'
  } finally {
    if (requestGuard.isCurrent(token)) {
      loading.value = false
      refreshing.value = false
      scanProgress.value = ''
    }
  }
}

function scheduleQueryLoad() {
  if (queryTimer) clearTimeout(queryTimer)
  queryTimer = setTimeout(() => {
    queryTimer = undefined
    offset.value = 0
    writeRoute()
    void load()
  }, 250)
}

watch(
  query,
  () => {
    if (applyingRoute) return
    scheduleQueryLoad()
  },
  { flush: 'sync' },
)

watch(
  [stateFilter, typeFilter, range],
  () => {
    if (applyingRoute) return
    clearQueryTimer()
    offset.value = 0
    writeRoute()
    void load()
  },
  { flush: 'sync' },
)

watch(
  () => route.query,
  () => {
    if (stateMatchesRoute()) return
    applyRoute()
    void load(true)
  },
)

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

function openDrawer() {
  openTaskDrawer({ onCreated: (id) => router.push(`/tasks/${id}`) })
  if (route.query.new) {
    const rest = { ...route.query }
    delete rest.new
    router.replace({ query: rest })
  }
}

watch(
  () => route.query.new,
  (value) => {
    if (value) openDrawer()
  },
)

publishPageContext(() => {
  const source = needsFullScan.value ? orderedAll.value : serverTasks.value
  const runningCount = source.filter((task) => task.state === 'running').length
  const awaitingCount = source.filter((task) => task.state === 'awaiting_approval').length
  const filters: Record<string, unknown> = {}
  if (stateFilter.value !== 'all') filters.state = stateFilter.value
  if (typeFilter.value !== 'all') filters.type = typeFilter.value
  if (range.value !== 'all') filters.range = range.value
  if (query.value.trim()) filters.q = query.value.trim()
  return {
    route: route.fullPath,
    entity_type: 'tasks',
    entity_id: '',
    title: '任务',
    filters: Object.keys(filters).length ? filters : undefined,
    summary: {
      total: filteredCount.value,
      running: runningCount,
      awaiting_approval: awaitingCount,
    },
    data_class: 'D1',
  }
})

onMounted(() => {
  writeRoute()
  void load(true, true)
  if (route.query.new) openDrawer()
})

onBeforeUnmount(() => {
  requestGuard.invalidate()
  if (queryTimer) {
    clearTimeout(queryTimer)
    queryTimer = undefined
  }
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="tasks" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title">任务</h1>
        <p class="pagehead__sub">提交分析任务、跟踪运行状态，并在审批门完成签名。</p>
      </div>
      <div class="pagehead__actions">
        <a
          class="btn btn--ghost"
          :href="sheetTemplateUrl"
          download="bacmap_samples_template.xlsx"
          title="下载测序数据 XLSX 登记表模板"
        >
          <Icon name="download" />
          XLSX 模板
        </a>
        <button class="btn btn--ghost" type="button" :disabled="refreshing" @click="load(false, true)">
          <span v-if="refreshing" class="spinner" />
          <Icon v-else name="refresh-cw" />
          刷新
        </button>
        <button class="btn btn--primary" type="button" @click="openDrawer">
          <Icon name="plus" />
          提交任务
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="card">
      <div class="filters filters--toolbar tasks-toolbar">
        <label class="search-mini">
          <Icon name="search" />
          <input v-model="query" type="search" placeholder="搜索 ID / 提交人 / 步骤…" />
        </label>
        <button
          class="btn btn--ghost btn--sm filters__toggle"
          type="button"
          :aria-expanded="filtersOpen"
          @click="filtersOpen = !filtersOpen"
        >
          <Icon name="sliders" :size="13" />
          筛选
          <span v-if="activeFilterCount" class="chip__count">{{ activeFilterCount }}</span>
        </button>
        <div class="filters__group filters__scroll" :class="{ 'is-open': filtersOpen }">
          <button
            v-for="chip in stateChips"
            :key="chip.value"
            type="button"
            class="chip"
            :class="{ 'is-active': stateFilter === chip.value }"
            @click="stateFilter = chip.value"
          >
            {{ chip.label }}
          </button>
          <span class="filter-divider" aria-hidden="true" />
          <button
            v-for="chip in rangeChips"
            :key="chip.value"
            type="button"
            class="chip chip--quiet"
            :class="{ 'is-active': range === chip.value }"
            @click="range = chip.value"
          >
            {{ chip.label }}
          </button>
          <select
            v-model="typeFilter"
            class="select text-xs tasks-type-select"
            aria-label="类型筛选"
          >
            <option value="all">全部类型</option>
            <option v-for="type in types" :key="type" :value="type">{{ type }}</option>
          </select>
        </div>
        <span class="filter-spacer" />
        <span class="card__hint filters__count">{{ countHint }}</span>
      </div>

      <div v-if="viewLoading" class="card__body">
        <div class="skeleton" style="height: 220px" />
      </div>

      <div v-else-if="pageRows.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <SortableTh label="任务 ID" field="task_id" :active="sort" :order="order" @sort="changeSort('task_id')" />
              <SortableTh label="类型" field="task_type" :active="sort" :order="order" @sort="changeSort('task_type')" />
              <SortableTh label="状态" field="state" :active="sort" :order="order" @sort="changeSort('state')" />
              <SortableTh label="当前步骤" field="current_step" :active="sort" :order="order" @sort="changeSort('current_step')" />
              <SortableTh label="提交人" field="submitted_by" :active="sort" :order="order" @sort="changeSort('submitted_by')" />
              <SortableTh label="创建时间" field="created_at" :active="sort" :order="order" @sort="changeSort('created_at')" />
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="task in pageRows"
              :key="task.task_id"
              class="row-click"
              tabindex="0"
              @click="goRow($event, `/tasks/${task.task_id}`)"
              @keydown.enter="goRow($event, `/tasks/${task.task_id}`)"
            >
              <td data-label="任务 ID">
                <span class="inline-actions" style="gap: 2px">
                  <RouterLink class="link-cell" :to="`/tasks/${task.task_id}`">
                    {{ shortId(task.task_id) }}
                  </RouterLink>
                  <span class="row-reveal">
                    <CopyButton :value="task.task_id" label="任务 ID" />
                  </span>
                </span>
              </td>
              <td data-label="类型" data-card="title" class="nowrap">
                <span class="task-type-chip">
                  <span class="task-type-chip__icon"><Icon :name="taskTypeIcon(task.task_type)" :size="13" /></span>
                  {{ taskTypeLabel(task.task_type) }}
                </span>
              </td>
              <td data-label="状态" data-card="badge">
                <span class="inline-actions" style="gap: 6px">
                  <StatusBadge :state="task.state" />
                  <span
                    v-if="isActive(task)"
                    class="mono muted text-2xs"
                    :title="task.estimated ? '按同类型历史耗时估算' : '按步骤下限估算'"
                  >
                    {{ task.progress_pct ?? 0 }}%
                  </span>
                </span>
                <div
                  v-if="task.state === 'failed' && failureReason(task.message)"
                  class="table__sub task-fail-reason sm-only"
                  :title="(task.message ?? '').slice(0, 500)"
                >
                  {{ failureReason(task.message) }}
                </div>
              </td>
              <td data-label="当前步骤" class="nowrap col-sm-hide">
                <span v-if="task.current_step" :title="task.current_step">
                  {{ stepLabel(task.current_step) }}
                </span>
                <span v-else class="muted">—</span>
                <div
                  v-if="task.state === 'failed' && failureReason(task.message)"
                  class="table__sub task-fail-reason"
                  :title="(task.message ?? '').slice(0, 500)"
                >
                  {{ failureReason(task.message) }}
                </div>
              </td>
              <td data-label="提交人" class="col-sm-hide">
                <span class="cell-trunc" :title="task.submitted_by">
                  {{ submitterShort(task.submitted_by) }}
                </span>
              </td>
              <td data-label="创建时间" class="nowrap">
                <span class="mono muted">{{ fmtTime(task.created_at) }}</span>
                <div v-if="isActive(task)" class="muted text-2xs">
                  已运行 {{ fmtDuration(task.elapsed_seconds) }}
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-else-if="isEmptyDataset"
        title="还没有任务"
        hint="提交第一个分析任务；任务会经过运行、审批门与证据归档。下一步：点右上「提交任务」。"
        icon="tasks"
      >
        <button class="btn btn--primary btn--sm" type="button" @click="openDrawer">
          <Icon name="plus" />
          提交任务
        </button>
      </EmptyState>

      <EmptyState
        v-else
        title="没有匹配的任务"
        hint="调整状态、时间、类型或关键词筛选。"
        icon="search"
      />
      <Pager
        :offset="offset"
        :limit="limit"
        :total="filteredCount"
        :disabled="loading"
        @update:offset="changePage"
        @update:limit="changeLimit"
      />
    </section>

  </div>
</template>

<style scoped>
.tasks-toolbar {
  border-radius: var(--r-card) var(--r-card) 0 0;
}

.tasks-toolbar .filters__group {
  flex-wrap: nowrap;
}

.tasks-toolbar .filter-divider {
  flex: none;
}

.tasks-type-select {
  flex: none;
  width: 140px;
  min-height: 30px;
  height: 30px;
  padding: 0 28px 0 10px;
}

@media (max-width: 900px) {
  .tasks-toolbar .filters__group {
    flex-wrap: wrap;
    overflow-x: visible;
  }
}

@media (max-width: 640px) {
  .tasks-toolbar .filters__group {
    display: none;
  }

  .tasks-toolbar .filters__group.is-open {
    display: flex;
  }
}
</style>
