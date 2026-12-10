<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import SpecimenDrawer from '../components/SpecimenDrawer.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import type { AuthStatus, IsolateRow, SpecimenRow } from '../types'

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
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-specimens-sort',
  'specimen_id',
)
const rows = ref<SpecimenRow[]>([])
const isolates = ref<IsolateRow[]>([])
const loading = ref(true)
const error = ref('')
const query = ref('')
const offset = ref(0)
const limit = ref(50)
const total = ref(0)
const drawerOpen = ref(false)
const auth = ref<AuthStatus | null>(null)
let timer: ReturnType<typeof setTimeout> | undefined

const canWrite = computed(() => {
  const value = auth.value
  if (!value || !value.enabled) return true
  if (value.mode === 'accounts' || value.mode === 'personal') {
    return value.role === 'admin' || value.role === 'analyst'
  }
  return true
})
const canPropose = computed(
  () => auth.value?.mode === 'accounts' && auth.value.role === 'user',
)
const canEdit = computed(() => canWrite.value || canPropose.value)

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const [specimens, isolatesRows] = await Promise.all([
      api.specimensPage(
        offset.value,
        limit.value,
        query.value.trim(),
        sort.value,
        order.value,
      ),
      api.listIsolates(2000),
    ])
    rows.value = specimens.items
    total.value = specimens.total
    isolates.value = isolatesRows
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载样本失败'
  } finally {
    loading.value = false
  }
}

watch([sort, order], () => {
  offset.value = 0
  void load()
})

watch(query, () => {
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    offset.value = 0
    void load()
  }, 250)
})

function changePage(value: number) {
  offset.value = value
  void load()
}

function changeLimit(value: number) {
  limit.value = value
  offset.value = 0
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

onMounted(async () => {
  try {
    auth.value = await api.authStatus()
  } catch {
    // 旧服务端没有 auth/status 时按可信部署处理。
  }
  await load()
})
onBeforeUnmount(() => {
  if (timer) clearTimeout(timer)
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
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
      <div class="filters">
        <label class="search-mini">
          <Icon name="search" />
          <input v-model="query" type="search" placeholder="搜索样本编号 / 来源 / 备注…" />
        </label>
        <span class="filter-spacer" />
        <span class="card__hint">{{ total }} 份</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>

      <div v-else-if="rows.length" class="table-wrap">
        <p
          v-if="emptyColumnLabels.length && !forcedShow"
          class="card__hint"
          style="padding: 8px 12px 0; margin: 0"
        >
          本页 {{ emptyColumnLabels.length }} 列全部为空，已自动隐藏：{{ emptyColumnLabels.join('、') }}
          ·
          <button class="link-btn" type="button" @click="forcedShow = true">显示</button>
        </p>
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
                label="菌株数"
                field="n_isolates"
                :active="sort"
                :order="order"
                hint="该样本下的菌株数"
                @sort="changeSort('n_isolates')"
              />
              <SortableTh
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
              <td data-label="菌株数"><span class="mono">{{ row.n_isolates ?? 0 }}</span></td>
              <td data-label="结果数"><span class="mono">{{ row.n_results ?? 0 }}</span></td>
              <td v-if="showCol('last')" data-label="最近分析">{{ formatDate(row.last_analysis) }}</td>
              <td data-label="样本来源">{{ row.origin || '—' }}</td>
              <td v-if="showCol('note')" data-label="备注" class="muted">{{ row.note || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>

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
      @done="load()"
    />
  </div>
</template>
