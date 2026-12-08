<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import TaskDrawer from '../components/TaskDrawer.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import CopyButton from '../components/CopyButton.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { sortRows } from '../lib/sortRows'
import type { TaskRow, TaskState } from '../types'
import { fmtDuration, fmtTime, shortId, stepLabel, submitterShort, taskTypeLabel } from '../lib/format'
import { failureReason } from '../lib/tasks'

const route = useRoute()
const router = useRouter()

const tasks = ref<TaskRow[]>([])
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const drawerOpen = ref(false)
const STATE_VALUES: Array<'all' | TaskState> = [
  'all',
  'running',
  'awaiting_approval',
  'succeeded',
  'failed',
  'cancelled',
]
function stateFromQuery(value: unknown): 'all' | TaskState {
  const raw = String(value ?? '')
  return (STATE_VALUES as string[]).includes(raw) ? (raw as 'all' | TaskState) : 'all'
}
const stateFilter = ref<'all' | TaskState>(stateFromQuery(route.query.state))
const typeFilter = ref('all')
const query = ref('')
const range = ref<'all' | '24h' | '7d' | '30d'>('all')
const filtersOpen = ref(false)
const activeFilterCount = computed(
  () =>
    (stateFilter.value !== 'all' ? 1 : 0) +
    (range.value !== 'all' ? 1 : 0) +
    (typeFilter.value !== 'all' ? 1 : 0),
)
const rangeChips: Array<{ value: 'all' | '24h' | '7d' | '30d'; label: string }> = [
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
const offset = ref(0)
const limit = ref(25)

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

const types = computed(() => Array.from(new Set(tasks.value.map((t) => t.task_type))).sort())

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  const since =
    range.value === 'all' ? 0 : Date.now() - RANGE_MS[range.value as '24h' | '7d' | '30d']
  return tasks.value.filter((task) => {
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
})

type SortKey =
  | 'task_id'
  | 'task_type'
  | 'state'
  | 'current_step'
  | 'submitted_by'
  | 'created_at'
  | 'updated_at'
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-tasks-sort',
  'created_at',
  'desc',
)

const ordered = computed(() =>
  sortRows(
    filtered.value as unknown as Record<string, unknown>[],
    sort.value,
    order.value,
    'task_id',
  ) as unknown as TaskRow[],
)

const paged = computed(() => ordered.value.slice(offset.value, offset.value + limit.value))

watch([stateFilter, typeFilter, query, range], () => {
  offset.value = 0
})

watch([sort, order], () => {
  offset.value = 0
})

// 仪表盘 KPI 卡片跳转带 ?state=…；地址栏变化时同步筛选（可前进/后退）。
watch(
  () => route.query.state,
  (value) => {
    stateFilter.value = stateFromQuery(value)
  },
)

function changePage(value: number) {
  offset.value = value
}

function changeLimit(value: number) {
  limit.value = value
  offset.value = 0
}

async function load(initial = false) {
  if (initial) loading.value = true
  else refreshing.value = true
  error.value = ''
  try {
    tasks.value = await api.listTasks(200)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载任务失败'
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

function openDrawer() {
  drawerOpen.value = true
  if (route.query.new) {
    const rest = { ...route.query }
    delete rest.new
    router.replace({ query: rest })
  }
}

function onCreated(id: string) {
  drawerOpen.value = false
  router.push(`/tasks/${id}`)
}

watch(
  () => route.query.new,
  (value) => {
    if (value) openDrawer()
  },
)

onMounted(() => {
  void load(true)
  if (route.query.new) openDrawer()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <h1 class="pagehead__title">任务</h1>
        <p class="pagehead__sub">提交分析任务、跟踪运行状态，并在审批门完成签名。</p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="refreshing" @click="load()">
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
      <div class="filters">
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
        <div class="filters__group" :class="{ 'is-open': filtersOpen }">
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
            class="select text-xs"
            aria-label="类型筛选"
            style="width: 150px; height: 28px; padding: 0 28px 0 9px"
          >
            <option value="all">全部类型</option>
            <option v-for="type in types" :key="type" :value="type">{{ type }}</option>
          </select>
        </div>
        <span class="filter-spacer" />
        <span class="card__hint">{{ filtered.length }} / {{ tasks.length }} 条</span>
      </div>

      <div v-if="loading" class="card__body">
        <div class="skeleton" style="height: 220px" />
      </div>

      <div v-else-if="filtered.length" class="table-wrap">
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
              v-for="task in paged"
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
              <td data-label="类型" data-card="title" class="nowrap">{{ taskTypeLabel(task.task_type) }}</td>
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
        v-else-if="tasks.length === 0"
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
        :total="filtered.length"
        :disabled="loading"
        @update:offset="changePage"
        @update:limit="changeLimit"
      />
    </section>

    <TaskDrawer :open="drawerOpen" @close="drawerOpen = false" @created="onCreated" />
  </div>
</template>
