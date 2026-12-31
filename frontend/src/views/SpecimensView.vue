<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import SpecimenDrawer from '../components/SpecimenDrawer.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { useAuth } from '../composables/useAuth'
import type { IsolateRow, SpecimenRow } from '../types'
import { firstQuery, intQuery, queryRecordFromRoute, sameStringRecord } from '../lib/query'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const router = useRouter()

type SortKey =
  | 'specimen_id'
  | 'species'
  | 'sample_type'
  | 'n_isolates'
  | 'n_results'
  | 'last_analysis'
  | 'origin'
  | 'note'
const SORT_KEYS: SortKey[] = [
  'specimen_id',
  'species',
  'sample_type',
  'n_isolates',
  'n_results',
  'last_analysis',
  'origin',
  'note',
]
function parseSortKey(value: unknown): SortKey | null {
  const raw = firstQuery(value)
  return (SORT_KEYS as string[]).includes(raw) ? (raw as SortKey) : null
}
function parseOrder(value: unknown): 'asc' | 'desc' | null {
  const raw = firstQuery(value)
  return raw === 'asc' || raw === 'desc' ? raw : null
}
function normalizeLimit(value: number): number {
  return Number.isFinite(value) && value > 0 ? Math.min(500, Math.floor(value)) : 50
}
const { sort, order, changeSort: applySort } = useTableSort<SortKey>(
  'bacmap-specimens-sort',
  'specimen_id',
)
const routeSort = parseSortKey(route.query.sort)
if (routeSort) sort.value = routeSort
const routeOrder = parseOrder(route.query.order)
if (routeOrder) order.value = routeOrder
else if (routeSort) order.value = 'asc'
const rows = ref<SpecimenRow[]>([])
const isolates = ref<IsolateRow[]>([])
const isolatesLoading = ref(false)
const isolatesError = ref('')
const requestGuard = useLatestRequest()
const isolatesGuard = useLatestRequest()
const loading = ref(true)
const error = ref('')
const query = ref(firstQuery(route.query.q))
const offset = ref(intQuery(route.query.offset, 0, 0))
const limit = ref(normalizeLimit(intQuery(route.query.limit, 50, 1)))
const total = ref(0)
const drawerOpen = ref(false)
let timer: ReturnType<typeof setTimeout> | undefined
let applyingRoute = false

const { auth, hasPermission } = useAuth()
const canWrite = computed(() => hasPermission('record.write'))
const canPropose = computed(
  () =>
    auth.value?.mode === 'accounts' &&
    auth.value.role === 'user' &&
    hasPermission('import.submit'),
)
const canEdit = computed(() => canWrite.value || canPropose.value)

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

interface SpecimensQueryState {
  query: string
  offset: number
  limit: number
  sort: SortKey
  order: 'asc' | 'desc'
}

function buildQueryFromState(): Record<string, string> {
  const next: Record<string, string> = { sort: sort.value, order: order.value }
  if (query.value.trim()) next.q = query.value.trim()
  if (offset.value > 0) next.offset = String(offset.value)
  if (limit.value !== 50) next.limit = String(limit.value)
  return next
}

function stateFromRoute(): SpecimensQueryState {
  return {
    query: firstQuery(route.query.q),
    offset: intQuery(route.query.offset, 0, 0),
    limit: normalizeLimit(intQuery(route.query.limit, 50, 1)),
    sort: parseSortKey(route.query.sort) ?? 'specimen_id',
    order: parseOrder(route.query.order) ?? 'asc',
  }
}

const ROUTE_KEYS = ['q', 'offset', 'limit', 'sort', 'order'] as const

function writeRoute() {
  const next = buildQueryFromState()
  const current = queryRecordFromRoute(route.query, ROUTE_KEYS)
  if (sameStringRecord(next, current)) return
  void router.replace({ query: next })
}

async function load() {
  const params = {
    offset: offset.value,
    limit: limit.value,
    query: query.value.trim(),
    sort: sort.value,
    order: order.value,
  }
  const token = requestGuard.next()
  loading.value = true
  error.value = ''
  try {
    const page = await api.specimensPage(
      params.offset,
      params.limit,
      params.query,
      params.sort,
      params.order,
    )
    if (!requestGuard.isCurrent(token)) return
    rows.value = page.items
    total.value = page.total
    if (params.offset >= page.total && page.total > 0) {
      offset.value = Math.max(0, Math.floor((page.total - 1) / params.limit) * params.limit)
      writeRoute()
      await load()
      return
    }
  } catch (err) {
    if (!requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载样本失败'
  } finally {
    if (requestGuard.isCurrent(token)) loading.value = false
  }
}

async function loadIsolates() {
  const token = isolatesGuard.next()
  isolatesLoading.value = true
  isolatesError.value = ''
  try {
    const items = await api.listIsolates(2000)
    if (!isolatesGuard.isCurrent(token)) return
    isolates.value = items
  } catch (err) {
    if (!isolatesGuard.isCurrent(token)) return
    isolatesError.value = err instanceof Error ? err.message : '加载菌株选择列表失败'
  } finally {
    if (isolatesGuard.isCurrent(token)) isolatesLoading.value = false
  }
}

function reloadAll() {
  void load()
  void loadIsolates()
}

function stateMatchesRoute(): boolean {
  const current = stateFromRoute()
  return (
    current.query === query.value &&
    current.offset === offset.value &&
    current.limit === limit.value &&
    current.sort === sort.value &&
    current.order === order.value
  )
}

function clearSearchTimer() {
  if (timer) {
    clearTimeout(timer)
    timer = undefined
  }
}

function applyRoute() {
  clearSearchTimer()
  const current = stateFromRoute()
  applyingRoute = true
  query.value = current.query
  offset.value = current.offset
  limit.value = current.limit
  sort.value = current.sort
  order.value = current.order
  applyingRoute = false
}

watch(
  query,
  () => {
    if (applyingRoute) return
    if (timer) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = undefined
      offset.value = 0
      writeRoute()
      void load()
    }, 250)
  },
  { flush: 'sync' },
)

watch(
  () => route.query,
  () => {
    if (stateMatchesRoute()) return
    applyRoute()
    void load()
  },
)

function changePage(value: number) {
  clearSearchTimer()
  offset.value = value
  writeRoute()
  void load()
}

function changeLimit(value: number) {
  clearSearchTimer()
  limit.value = normalizeLimit(value)
  offset.value = 0
  writeRoute()
  void load()
}

function changeSort(key: SortKey) {
  clearSearchTimer()
  applySort(key)
  offset.value = 0
  writeRoute()
  void load()
}

function formatDate(value?: string): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value.slice(0, 10) : date.toLocaleDateString('zh-CN')
}

// 本页全空的文本列自动隐藏（会话级）：类型/最近分析/备注。
const forcedShow = ref(false)

const emptyColumnLabels = computed(() => {
  if (!rows.value.length) return [] as string[]
  const checks: Array<{ label: string; empty: boolean }> = [
    { label: '类型', empty: rows.value.every((row) => !row.sample_type) },
    { label: '最近分析', empty: rows.value.every((row) => !row.last_analysis) },
    { label: '备注', empty: rows.value.every((row) => !row.note) },
  ]
  return checks.filter((c) => c.empty).map((c) => c.label)
})

const hiddenKeys = computed(() => {
  if (forcedShow.value || !rows.value.length) return new Set<string>()
  const out = new Set<string>()
  if (rows.value.every((row) => !row.sample_type)) out.add('sample_type')
  if (rows.value.every((row) => !row.last_analysis)) out.add('last')
  if (rows.value.every((row) => !row.note)) out.add('note')
  return out
})

function showCol(key: string): boolean {
  return !hiddenKeys.value.has(key)
}

onMounted(() => {
  writeRoute()
  void load()
  void loadIsolates()
})
onBeforeUnmount(() => {
  requestGuard.invalidate()
  isolatesGuard.invalidate()
  if (timer) clearTimeout(timer)
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="test-tube" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">样本</h1>
        <p class="pagehead__sub">
          送检样本（specimen）：样本来源与类型属于样本本身；一份样本可分离出多个菌株（也可暂时没有菌株），
          分析结果按菌株/测序数据归属。
        </p>
      </div>
      <div class="pagehead__actions">
        <RouterLink to="/imports" class="btn btn--ghost">
          <Icon name="arrow-up-right" />
          导入样本信息
        </RouterLink>
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button v-if="canEdit" class="btn btn--primary" type="button" @click="drawerOpen = true">
          <Icon name="plus" />
          新建 / 关联
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="card">
      <div class="filters filters--toolbar">
        <label class="search-mini">
          <Icon name="search" />
          <input v-model="query" type="search" placeholder="搜索样本编号 / 来源 / 备注…" />
        </label>
        <span class="filters__spacer" />
        <span class="card__hint">{{ total }} 份</span>
      </div>
      <p v-if="isolatesError" class="card__hint table-notice">
        菌株选择列表加载失败：{{ isolatesError }}
        <button class="link-btn" type="button" :disabled="isolatesLoading" @click="loadIsolates"><Icon name="refresh-cw" :size="14" />重试</button>
      </p>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>

      <template v-else-if="rows.length">
        <p v-if="emptyColumnLabels.length && !forcedShow" class="card__hint table-notice">
          本页 {{ emptyColumnLabels.length }} 列全部为空，已自动隐藏：{{ emptyColumnLabels.join('、') }}
          ·
          <button class="link-btn" type="button" @click="forcedShow = true"><Icon name="eye" :size="14" />显示</button>
        </p>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <SortableTh
                  label="样本"
                  field="specimen_id"
                  :active="sort"
                  :order="order"
                  hint="样本编号"
                  @sort="changeSort('specimen_id')"
                />
                <SortableTh
                  v-if="showCol('sample_type')"
                  label="类型"
                  field="sample_type"
                  :active="sort"
                  :order="order"
                  hint="样本类型（粪便、咽拭子、血清…），来自样本元数据"
                  @sort="changeSort('sample_type')"
                />
                <SortableTh
                  class="num"
                  label="菌株数"
                  field="n_isolates"
                  :active="sort"
                  :order="order"
                  hint="该样本下的菌株数"
                  @sort="changeSort('n_isolates')"
                />
                <SortableTh
                  class="num"
                  label="结果数"
                  field="n_results"
                  :active="sort"
                  :order="order"
                  hint="结果索引中的分析结果数"
                  @sort="changeSort('n_results')"
                />
                <SortableTh
                  v-if="showCol('last')"
                  label="最近分析"
                  field="last_analysis"
                  :active="sort"
                  :order="order"
                  hint="最近一次分析完成时间"
                  @sort="changeSort('last_analysis')"
                />
                <SortableTh
                  label="样本来源"
                  field="origin"
                  :active="sort"
                  :order="order"
                  @sort="changeSort('origin')"
                />
                <SortableTh
                  v-if="showCol('note')"
                  label="备注"
                  field="note"
                  :active="sort"
                  :order="order"
                  @sort="changeSort('note')"
                />
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in rows"
                :key="row.specimen_id"
                class="row-click"
                tabindex="0"
                @click="goRow($event, `/specimens/${row.specimen_id}`)"
                @keydown.enter="goRow($event, `/specimens/${row.specimen_id}`)"
              >
                <td data-label="样本">
                  <RouterLink class="link-cell" :to="`/specimens/${row.specimen_id}`">
                    {{ row.specimen_id }}
                  </RouterLink>
                </td>
                <td v-if="showCol('sample_type')" data-label="类型">{{ row.sample_type || '—' }}</td>
                <td data-label="菌株数" class="num">{{ row.n_isolates ?? 0 }}</td>
                <td data-label="结果数" class="num">{{ row.n_results ?? 0 }}</td>
                <td v-if="showCol('last')" data-label="最近分析" class="mono muted">{{ formatDate(row.last_analysis) }}</td>
                <td data-label="样本来源">{{ row.origin || '—' }}</td>
                <td v-if="showCol('note')" data-label="备注" class="muted">{{ row.note || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <EmptyState
        v-else-if="!query"
        title="还没有样本"
        hint="登记分析数据后，样本会自动出现在这里（旧数据迁移为影子样本）。"
      />
      <EmptyState v-else title="没有匹配的样本" hint="调整关键词或筛选条件。" />
      <Pager
        :offset="offset"
        :limit="limit"
        :total="total"
        :disabled="loading"
        @update:offset="changePage"
        @update:limit="changeLimit"
      />
    </section>

    <SpecimenDrawer
      :open="drawerOpen"
      :isolates="isolates"
      :can-write="canWrite"
      :can-propose="canPropose"
      @close="drawerOpen = false"
      @done="reloadAll()"
    />
  </div>
</template>

<style scoped>
.table-notice {
  margin: 0;
  padding: 10px 18px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--surface-soft);
}
</style>
