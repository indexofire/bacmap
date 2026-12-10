<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import SpeciesName from '../components/SpeciesName.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { displaySpecies } from '../lib/format'
import { requireSucceeded, waitForTask } from '../lib/tasks'
import type { AuthStatus, IsolateRow } from '../types'

const router = useRouter()
const route = useRoute()
const breadcrumbs = useBreadcrumbs()
const species = computed(() => String(route.params.species ?? ''))
type SortKey =
  | 'isolate_id'
  | 'specimen_id'
  | 'species'
  | 'st'
  | 'serotype'
  | 'n_libraries'
  | 'n_results'
  | 'last_analysis'
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-isolates-sort',
  'isolate_id',
)
const rows = ref<IsolateRow[]>([])
const loading = ref(true)
const error = ref('')
const query = ref('')
const offset = ref(0)
const limit = ref(50)
const total = ref(0)
const auth = ref<AuthStatus | null>(null)
const newIsolate = ref({
  isolate_id: '',
  specimen_id: '',
  lineage_id: '',
  passage: '',
})
const creating = ref(false)
const createMessage = ref('')
const createOpen = ref(false)

async function toggleCreate() {
  createOpen.value = !createOpen.value
  if (createOpen.value) {
    await nextTick()
    document.getElementById('new-isolate-id')?.focus()
  }
}
let timer: ReturnType<typeof setTimeout> | undefined

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const page = await api.isolatesPage(
      offset.value,
      limit.value,
      query.value.trim(),
      sort.value,
      order.value,
      species.value,
    )
    rows.value = page.items
    total.value = page.total
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载菌株失败'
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

// 同一路由切换物种时组件复用：重置分页并刷新。
watch(species, () => {
  offset.value = 0
  query.value = ''
  setCrumbs()
  void load()
})

function setCrumbs() {
  breadcrumbs.set([
    { label: '菌株', to: '/isolates' },
    { label: species.value ? displaySpecies(species.value) : '全部菌株' },
  ])
}

function changePage(value: number) {
  offset.value = value
  void load()
}

function changeLimit(value: number) {
  limit.value = value
  offset.value = 0
  void load()
}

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

async function createIsolate() {
  const isolateId = newIsolate.value.isolate_id.trim()
  if (!isolateId) return
  creating.value = true
  createMessage.value = ''
  error.value = ''
  try {
    const passage = newIsolate.value.passage.trim()
    const payload = {
      isolate_id: isolateId,
      specimen_id: newIsolate.value.specimen_id.trim(),
      lineage_id: newIsolate.value.lineage_id.trim() || null,
      passage: passage ? Number(passage) : null,
    }
    if (canWrite.value) {
      const result = await api.createIsolate(payload)
      requireSucceeded(await waitForTask(result.task_id))
      createMessage.value = `菌株 ${isolateId} 已创建`
    } else if (canPropose.value) {
      await api.proposeWetlab({ kind: 'isolate_create', ...payload })
      createMessage.value = `已提交新建菌株提案：${isolateId}，等待审核`
    } else {
      throw new Error('当前角色无提交权限')
    }
    newIsolate.value = { isolate_id: '', specimen_id: '', lineage_id: '', passage: '' }
    createOpen.value = false
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '创建菌株失败'
  } finally {
    creating.value = false
  }
}

function joinOrDash(values?: string[]): string {
  return values?.length ? values.join(' / ') : '—'
}

// 本页全空的文本列自动隐藏（会话级，不入 localStorage）：物种/ST/血清型/最近分析。
const forcedShow = ref(false)

const emptyColumnLabels = computed(() => {
  if (!rows.value.length) return [] as string[]
  const checks: Array<{ key: string; label: string; empty: boolean }> = [
    { key: 'species', label: '物种', empty: rows.value.every((row) => !row.species) },
    { key: 'st', label: 'ST', empty: rows.value.every((row) => !row.sts?.length) },
    { key: 'serotype', label: '血清型', empty: rows.value.every((row) => !row.serotypes?.length) },
    { key: 'last', label: '最近分析', empty: rows.value.every((row) => !row.last_analysis) },
  ]
  return checks.filter((c) => c.empty).map((c) => c.label)
})

const hiddenKeys = computed(() => {
  if (forcedShow.value) return new Set<string>()
  const out = new Set<string>()
  if (!rows.value.length) return out
  if (species.value || rows.value.every((row) => !row.species)) out.add('species')
  if (rows.value.every((row) => !row.sts?.length)) out.add('st')
  if (rows.value.every((row) => !row.serotypes?.length)) out.add('serotype')
  if (rows.value.every((row) => !row.last_analysis)) out.add('last')
  return out
})

function showCol(key: string): boolean {
  return !hiddenKeys.value.has(key)
}

function formatDate(value?: string): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value.slice(0, 10) : date.toLocaleDateString('zh-CN')
}

onMounted(async () => {
  setCrumbs()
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
        <div v-if="species" class="inline-actions" style="margin-bottom: 8px">
          <RouterLink to="/isolates" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            全部物种
          </RouterLink>
        </div>
        <h1 class="pagehead__title inline-actions">
          <SpeciesName v-if="species" :value="species" />
          <span v-else>菌株</span>
        </h1>
        <p class="pagehead__sub">
          {{
            species
              ? '该物种下的菌株；点击编号查看详情。'
              : '菌株（isolate）实体、所属样本与结果摘要；点击编号查看详情。'
          }}
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="canEdit"
          class="btn btn--primary"
          type="button"
          :aria-expanded="createOpen"
          @click="toggleCreate"
        >
          <Icon name="plus" />
          新建菌株
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section v-if="canEdit && createOpen" class="card card--pad" style="margin-bottom: 16px">
      <div class="card__head">
        <h2 class="card__title">新建菌株</h2>
        <span class="card__hint">可先创建空菌株，再关联测序数据或补充湿实验信息</span>
      </div>
      <form class="form" @submit.prevent="createIsolate">
        <div class="meta-grid">
          <div class="field">
            <label class="field__label" for="new-isolate-id">菌株 ID</label>
            <input
              id="new-isolate-id"
              v-model="newIsolate.isolate_id"
              class="input input--mono"
              placeholder="ISO-002"
              required
            />
          </div>
          <div class="field">
            <label class="field__label" for="new-isolate-specimen">所属样本（可选）</label>
            <input
              id="new-isolate-specimen"
              v-model="newIsolate.specimen_id"
              class="input input--mono"
              placeholder="A03-SN-001"
            />
          </div>
          <div class="field">
            <label class="field__label" for="new-isolate-lineage">谱系（可选）</label>
            <input id="new-isolate-lineage" v-model="newIsolate.lineage_id" class="input" />
          </div>
          <div class="field">
            <label class="field__label" for="new-isolate-passage">传代（可选）</label>
            <input
              id="new-isolate-passage"
              v-model="newIsolate.passage"
              class="input"
              inputmode="numeric"
            />
          </div>
        </div>
        <div class="form__actions">
          <button class="btn btn--primary" type="submit" :disabled="creating || !newIsolate.isolate_id.trim()">
            <span v-if="creating" class="spinner" />
            <Icon v-else name="plus" />
            {{ canWrite ? '创建菌株' : '提交新建提案' }}
          </button>
          <span v-if="createMessage" class="card__hint">{{ createMessage }}</span>
        </div>
      </form>
    </section>

    <section class="card">
      <div class="filters">
        <label class="search-mini">
          <Icon name="search" />
          <input v-model="query" type="search" placeholder="搜索菌株 / 样本 / 谱系…" />
        </label>
        <span class="filter-spacer" />
        <span class="card__hint">{{ total }} 株</span>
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
              <SortableTh label="菌株" field="isolate_id" :active="sort" :order="order" hint="菌株编号" @sort="changeSort('isolate_id')" />
              <SortableTh label="样本" field="specimen_id" :active="sort" :order="order" hint="所属样本编号" @sort="changeSort('specimen_id')" />
              <SortableTh v-if="showCol('species')" label="物种" field="species" :active="sort" :order="order" hint="结果索引中的物种" @sort="changeSort('species')" />
              <SortableTh v-if="showCol('st')" label="ST" field="st" :active="sort" :order="order" hint="MLST 序列型" @sort="changeSort('st')" />
              <SortableTh v-if="showCol('serotype')" label="血清型" field="serotype" :active="sort" :order="order" hint="血清型判定" @sort="changeSort('serotype')" />
              <SortableTh label="测序数据" field="n_libraries" :active="sort" :order="order" hint="关联的测序数据条数" @sort="changeSort('n_libraries')" />
              <SortableTh label="结果数" field="n_results" :active="sort" :order="order" hint="结果索引中的分析结果数" @sort="changeSort('n_results')" />
              <SortableTh v-if="showCol('last')" label="最近分析" field="last_analysis" :active="sort" :order="order" hint="最近一次分析完成时间" @sort="changeSort('last_analysis')" />
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in rows"
              :key="row.isolate_id"
              class="row-click"
              tabindex="0"
              @click="goRow($event, `/isolates/${row.isolate_id}`)"
              @keydown.enter="goRow($event, `/isolates/${row.isolate_id}`)"
            >
              <td data-label="菌株">
                <RouterLink class="link-cell" :to="`/isolates/${row.isolate_id}`">
                  <code>{{ row.isolate_id }}</code>
                </RouterLink>
              </td>
              <td data-label="样本">
                <RouterLink
                  v-if="row.specimen_id"
                  class="link-cell"
                  :to="`/specimens/${row.specimen_id}`"
                >
                  {{ row.specimen_id }}
                </RouterLink>
                <span v-else class="muted">未关联</span>
              </td>
              <td v-if="showCol('species')" data-label="物种"><SpeciesName :value="row.species" /></td>
              <td v-if="showCol('st')" data-label="ST"><span class="mono">{{ joinOrDash(row.sts) }}</span></td>
              <td v-if="showCol('serotype')" data-label="血清型">{{ joinOrDash(row.serotypes) }}</td>
              <td data-label="测序数据"><span class="mono">{{ row.n_libraries ?? 0 }}</span></td>
              <td data-label="结果数"><span class="mono">{{ row.n_results ?? 0 }}</span></td>
              <td v-if="showCol('last')" data-label="最近分析">{{ formatDate(row.last_analysis) }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-else-if="!query"
        :title="species ? '该物种下还没有菌株' : '还没有菌株'"
        hint="登记分析数据或导入样本关联后，菌株会出现在这里。"
      />
      <EmptyState v-else title="没有匹配的菌株" hint="调整关键词或筛选条件。" />
      <Pager
        :offset="offset"
        :limit="limit"
        :total="total"
        :disabled="loading"
        @update:offset="changePage"
        @update:limit="changeLimit"
      />
    </section>
  </div>
</template>
