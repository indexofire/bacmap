<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import SpeciesName from '../components/SpeciesName.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SpecimenDrawer from '../components/SpecimenDrawer.vue'
import { api } from '../api'
import type { AuthStatus, IsolateRow, SpecimenRow } from '../types'

const router = useRouter()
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
      api.specimensPage(offset.value, limit.value, query.value.trim()),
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

// 本页全空的文本列自动隐藏（会话级）：物种/最近分析/备注。
const forcedShow = ref(false)

const emptyColumnLabels = computed(() => {
  if (!rows.value.length) return [] as string[]
  const checks: Array<{ label: string; empty: boolean }> = [
    { label: '物种', empty: rows.value.every((row) => !row.species) },
    { label: '最近分析', empty: rows.value.every((row) => !row.last_analysis) },
    { label: '备注', empty: rows.value.every((row) => !row.note) },
  ]
  return checks.filter((c) => c.empty).map((c) => c.label)
})

const hiddenKeys = computed(() => {
  if (forcedShow.value || !rows.value.length) return new Set<string>()
  const out = new Set<string>()
  if (rows.value.every((row) => !row.species)) out.add('species')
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
          送检样本（specimen）；一份样本可分离出多个菌株，分析结果按菌株/测序数据归属。
        </p>
      </div>
      <div class="pagehead__actions">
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
              <th scope="col">样本</th>
              <th v-if="showCol('species')" scope="col">物种</th>
              <th scope="col">菌株数</th>
              <th scope="col">结果数</th>
              <th v-if="showCol('last')" scope="col">最近分析</th>
              <th scope="col">来源</th>
              <th v-if="showCol('note')" scope="col">备注</th>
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
              <td v-if="showCol('species')" data-label="物种"><SpeciesName :value="row.species" /></td>
              <td data-label="菌株数"><span class="mono">{{ row.n_isolates ?? 0 }}</span></td>
              <td data-label="结果数"><span class="mono">{{ row.n_results ?? 0 }}</span></td>
              <td v-if="showCol('last')" data-label="最近分析">{{ formatDate(row.last_analysis) }}</td>
              <td data-label="来源">{{ row.origin || '—' }}</td>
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
