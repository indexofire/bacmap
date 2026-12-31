<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import SpeciesName from '../components/SpeciesName.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import { api } from '../api'
import type { IsolateRow, Page, SampleRow, SpecimenRow } from '../types'
import { firstQuery, intQuery, queryRecordFromRoute, sameStringRecord } from '../lib/query'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const router = useRouter()
const resultsGuard = useLatestRequest()
const identityGuard = useLatestRequest()

function normalizeLimit(value: number): number {
  return Number.isFinite(value) && value > 0 ? Math.min(500, Math.floor(value)) : 25
}

const query = ref(firstQuery(route.query.q))
const serotype = ref(firstQuery(route.query.serotype))
const mlst = ref(firstQuery(route.query.mlst_st))
const gene = ref(firstQuery(route.query.amr_gene))
const results = ref<SampleRow[]>([])
const specimens = ref<SpecimenRow[]>([])
const isolates = ref<IsolateRow[]>([])
const offset = ref(intQuery(route.query.offset, 0, 0))
const limit = ref(normalizeLimit(intQuery(route.query.limit, 25, 1)))
const totalResults = ref(0)
const specimenOffset = ref(intQuery(route.query.specimen_offset, 0, 0))
const specimenLimit = ref(normalizeLimit(intQuery(route.query.specimen_limit, 25, 1)))
const specimenTotal = ref(0)
const isolateOffset = ref(intQuery(route.query.isolate_offset, 0, 0))
const isolateLimit = ref(normalizeLimit(intQuery(route.query.isolate_limit, 25, 1)))
const isolateTotal = ref(0)
const loading = ref(false)
const searched = ref(false)
const error = ref('')
let searchToken = 0

const total = computed(
  () => totalResults.value + specimenTotal.value + isolateTotal.value,
)

interface ResultsParams {
  q: string
  serotype: string
  mlst_st: string
  amr_gene: string
  offset: number
  limit: number
}

interface IdentityParams {
  q: string
  specimen_offset: number
  specimen_limit: number
  isolate_offset: number
  isolate_limit: number
}

function hasFilters(): boolean {
  return Boolean(
    query.value.trim() || serotype.value.trim() || mlst.value.trim() || gene.value.trim(),
  )
}

function resultsParams(): ResultsParams {
  return {
    q: query.value.trim(),
    serotype: serotype.value.trim(),
    mlst_st: mlst.value.trim(),
    amr_gene: gene.value.trim(),
    offset: offset.value,
    limit: limit.value,
  }
}

function identityParams(): IdentityParams {
  return {
    q: query.value.trim(),
    specimen_offset: specimenOffset.value,
    specimen_limit: specimenLimit.value,
    isolate_offset: isolateOffset.value,
    isolate_limit: isolateLimit.value,
  }
}

function buildQueryFromState(): Record<string, string> {
  const next: Record<string, string> = {}
  if (query.value.trim()) next.q = query.value.trim()
  if (serotype.value.trim()) next.serotype = serotype.value.trim()
  if (mlst.value.trim()) next.mlst_st = mlst.value.trim()
  if (gene.value.trim()) next.amr_gene = gene.value.trim()
  if (offset.value > 0) next.offset = String(offset.value)
  if (limit.value !== 25) next.limit = String(limit.value)
  if (specimenOffset.value > 0) next.specimen_offset = String(specimenOffset.value)
  if (specimenLimit.value !== 25) next.specimen_limit = String(specimenLimit.value)
  if (isolateOffset.value > 0) next.isolate_offset = String(isolateOffset.value)
  if (isolateLimit.value !== 25) next.isolate_limit = String(isolateLimit.value)
  return next
}

function stateFromRoute() {
  return {
    query: firstQuery(route.query.q),
    serotype: firstQuery(route.query.serotype),
    mlst: firstQuery(route.query.mlst_st),
    gene: firstQuery(route.query.amr_gene),
    offset: intQuery(route.query.offset, 0, 0),
    limit: normalizeLimit(intQuery(route.query.limit, 25, 1)),
    specimenOffset: intQuery(route.query.specimen_offset, 0, 0),
    specimenLimit: normalizeLimit(intQuery(route.query.specimen_limit, 25, 1)),
    isolateOffset: intQuery(route.query.isolate_offset, 0, 0),
    isolateLimit: normalizeLimit(intQuery(route.query.isolate_limit, 25, 1)),
  }
}

function stateMatchesRoute(): boolean {
  const current = stateFromRoute()
  return (
    current.query === query.value &&
    current.serotype === serotype.value &&
    current.mlst === mlst.value &&
    current.gene === gene.value &&
    current.offset === offset.value &&
    current.limit === limit.value &&
    current.specimenOffset === specimenOffset.value &&
    current.specimenLimit === specimenLimit.value &&
    current.isolateOffset === isolateOffset.value &&
    current.isolateLimit === isolateLimit.value
  )
}

function applyRoute() {
  const current = stateFromRoute()
  query.value = current.query
  serotype.value = current.serotype
  mlst.value = current.mlst
  gene.value = current.gene
  offset.value = current.offset
  limit.value = current.limit
  specimenOffset.value = current.specimenOffset
  specimenLimit.value = current.specimenLimit
  isolateOffset.value = current.isolateOffset
  isolateLimit.value = current.isolateLimit
}

const ROUTE_KEYS = [
  'q',
  'serotype',
  'mlst_st',
  'amr_gene',
  'offset',
  'limit',
  'specimen_offset',
  'specimen_limit',
  'isolate_offset',
  'isolate_limit',
] as const

function writeRoute() {
  const next = buildQueryFromState()
  const current = queryRecordFromRoute(route.query, ROUTE_KEYS)
  if (sameStringRecord(next, current)) return
  void router.replace({ query: next })
}

async function fetchResults(params: ResultsParams): Promise<void> {
  const token = resultsGuard.next()
  try {
    const page: Page<SampleRow> = await api.searchPage(params)
    if (!resultsGuard.isCurrent(token)) return
    results.value = page.items
    totalResults.value = page.total
    if (params.offset >= page.total && page.total > 0) {
      offset.value = Math.max(0, Math.floor((page.total - 1) / params.limit) * params.limit)
      writeRoute()
      await fetchResults({ ...params, offset: offset.value })
      return
    }
  } catch (err) {
    if (!resultsGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '检索失败'
  }
}

async function fetchIdentity(params: IdentityParams): Promise<void> {
  const token = identityGuard.next()
  try {
    const page = await api.searchIdentityPage(params)
    if (!identityGuard.isCurrent(token)) return
    specimens.value = page.specimens
    isolates.value = page.isolates
    specimenTotal.value = page.specimen_total
    isolateTotal.value = page.isolate_total
  } catch (err) {
    if (!identityGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '检索失败'
  }
}

async function loadCurrent(showLoading = false): Promise<void> {
  if (!hasFilters()) {
    resultsGuard.invalidate()
    identityGuard.invalidate()
    results.value = []
    specimens.value = []
    isolates.value = []
    totalResults.value = 0
    specimenTotal.value = 0
    isolateTotal.value = 0
    searched.value = false
    loading.value = false
    error.value = ''
    return
  }
  const token = ++searchToken
  searched.value = true
  error.value = ''
  if (showLoading) loading.value = true
  await Promise.allSettled([
    fetchResults(resultsParams()),
    fetchIdentity(identityParams()),
  ])
  if (token === searchToken) loading.value = false
}

async function runSearch() {
  offset.value = 0
  specimenOffset.value = 0
  isolateOffset.value = 0
  loading.value = true
  searched.value = true
  error.value = ''
  writeRoute()
  await loadCurrent(true)
}

function changeSpecimenPage(value: number) {
  error.value = ''
  specimenOffset.value = value
  writeRoute()
  void fetchIdentity(identityParams())
}

function changeSpecimenLimit(value: number) {
  error.value = ''
  specimenLimit.value = normalizeLimit(value)
  specimenOffset.value = 0
  writeRoute()
  void fetchIdentity(identityParams())
}

function changeIsolatePage(value: number) {
  error.value = ''
  isolateOffset.value = value
  writeRoute()
  void fetchIdentity(identityParams())
}

function changeIsolateLimit(value: number) {
  error.value = ''
  isolateLimit.value = normalizeLimit(value)
  isolateOffset.value = 0
  writeRoute()
  void fetchIdentity(identityParams())
}

function changePage(value: number) {
  error.value = ''
  offset.value = value
  writeRoute()
  void fetchResults(resultsParams())
}

function changeLimit(value: number) {
  error.value = ''
  limit.value = normalizeLimit(value)
  offset.value = 0
  writeRoute()
  void fetchResults(resultsParams())
}

watch(
  () => route.query,
  () => {
    if (stateMatchesRoute()) return
    applyRoute()
    if (!hasFilters()) {
      void loadCurrent(false)
    } else {
      void loadCurrent(true)
    }
  },
)

onMounted(() => {
  if (hasFilters()) void loadCurrent(true)
})

onBeforeUnmount(() => {
  resultsGuard.invalidate()
  identityGuard.invalidate()
  searchToken += 1
})

function displayOrDash(value: string): string {
  return !value || value === 'N/A' ? '—' : value
}

function reset() {
  resultsGuard.invalidate()
  identityGuard.invalidate()
  searchToken += 1
  query.value = ''
  serotype.value = ''
  mlst.value = ''
  gene.value = ''
  results.value = []
  specimens.value = []
  isolates.value = []
  offset.value = 0
  limit.value = 25
  totalResults.value = 0
  specimenOffset.value = 0
  specimenLimit.value = 25
  specimenTotal.value = 0
  isolateOffset.value = 0
  isolateLimit.value = 25
  isolateTotal.value = 0
  searched.value = false
  loading.value = false
  error.value = ''
  writeRoute()
}
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="search" :size="14" /></span>系统</div>
        <h1 class="pagehead__title">检索</h1>
        <p class="pagehead__sub">
          统一检索样本（背景信息）、菌株（湿实验元数据）与测序数据（分析结果）。
        </p>
      </div>
    </div>

    <section class="card card--pad" style="margin-bottom: 20px">
      <form class="form" @submit.prevent="runSearch">
        <div class="field">
          <label class="field__label" for="q">关键词</label>
          <input
            id="q"
            v-model="query"
            class="input"
            placeholder="样本编号、菌株、谱系、物种、血清型、ST、基因…"
          />
        </div>
        <div class="search-fields">
          <div class="field">
            <label class="field__label" for="serotype">血清型</label>
            <input id="serotype" v-model="serotype" class="input" placeholder="例如 Enteritidis" />
          </div>
          <div class="field">
            <label class="field__label" for="mlst">MLST ST</label>
            <input id="mlst" v-model="mlst" class="input input--mono" placeholder="例如 11" />
          </div>
          <div class="field">
            <label class="field__label" for="gene">AMR / 毒力基因</label>
            <input id="gene" v-model="gene" class="input input--mono" placeholder="例如 blaCTX-M-15" />
          </div>
        </div>
        <div class="form__actions">
          <button
            v-if="searched"
            class="btn btn--ghost"
            type="button"
            :disabled="loading"
            @click="reset"
          ><Icon name="x" />
            清空条件
          </button>
          <button class="btn btn--primary" type="submit" :disabled="loading">
            <span v-if="loading" class="spinner" />
            <Icon v-else name="search" />
            检索
          </button>
        </div>
      </form>
    </section>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <div v-if="loading" class="card card--pad">
      <div class="skeleton" style="height: 160px" />
    </div>

    <template v-else-if="searched">
      <section v-if="specimens.length" class="card" style="margin-bottom: 20px">
        <div class="card__head">
          <h2 class="card__title"><Icon name="test-tube" /> 样本</h2>
          <span class="card__hint">{{ specimenTotal }} 份</span>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th scope="col">样本</th>
                <th scope="col" class="num">菌株数</th>
                <th scope="col">来源</th>
                <th scope="col"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in specimens" :key="row.specimen_id">
                <td data-label="样本"><code>{{ row.specimen_id }}</code></td>
                <td data-label="菌株数" class="num">{{ row.n_isolates ?? 0 }}</td>
                <td data-label="来源">{{ row.origin || '—' }}</td>
                <td data-label="">
                  <RouterLink class="btn btn--ghost btn--sm" :to="`/specimens/${row.specimen_id}`">
                    <Icon name="eye" />
                    样本页
                  </RouterLink>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <Pager
          :offset="specimenOffset"
          :limit="specimenLimit"
          :total="specimenTotal"
          :disabled="loading"
          @update:offset="changeSpecimenPage"
          @update:limit="changeSpecimenLimit"
        />
      </section>

      <section v-if="isolates.length" class="card" style="margin-bottom: 20px">
        <div class="card__head">
          <h2 class="card__title"><Icon name="circle-dot" /> 菌株</h2>
          <span class="card__hint">{{ isolateTotal }} 株</span>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th scope="col">菌株</th>
                <th scope="col">样本</th>
                <th scope="col">谱系</th>
                <th scope="col" class="num">测序数据</th>
                <th scope="col"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in isolates" :key="row.isolate_id">
                <td data-label="菌株"><code>{{ row.isolate_id }}</code></td>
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
                <td data-label="谱系">{{ row.lineage_id || '—' }}</td>
                <td data-label="测序数据" class="num">{{ row.n_libraries ?? 0 }}</td>
                <td data-label="">
                  <RouterLink class="btn btn--ghost btn--sm" :to="`/isolates/${row.isolate_id}`">
                    <Icon name="eye" />
                    菌株页
                  </RouterLink>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <Pager
          :offset="isolateOffset"
          :limit="isolateLimit"
          :total="isolateTotal"
          :disabled="loading"
          @update:offset="changeIsolatePage"
          @update:limit="changeIsolateLimit"
        />
      </section>

      <section v-if="results.length" class="card">
        <div class="card__head">
          <h2 class="card__title"><Icon name="activity" /> 测序数据（分析结果）</h2>
          <span class="card__hint">{{ totalResults }} 份</span>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th scope="col">测序数据</th>
                <th scope="col">物种</th>
                <th scope="col">ST</th>
                <th scope="col">血清型</th>
                <th scope="col" class="num">CARD</th>
                <th scope="col" class="num">VFDB</th>
                <th scope="col"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in results" :key="row.sample_id">
                <td data-label="测序数据"><span class="link-cell">{{ row.sample_id }}</span></td>
                <td data-label="物种"><SpeciesName :value="row.verdict" /></td>
                <td data-label="ST" class="mono">{{ displayOrDash(row.st) }}</td>
                <td data-label="血清型">{{ displayOrDash(row.serovar) }}</td>
                <td data-label="CARD" class="num">{{ row.n_card }}</td>
                <td data-label="VFDB" class="num">{{ row.n_vfdb }}</td>
                <td data-label="">
                  <RouterLink class="btn btn--ghost btn--sm" :to="`/samples/${row.sample_id}`">
                    <Icon name="eye" />
                    结果页
                  </RouterLink>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <Pager
          :offset="offset"
          :limit="limit"
          :total="totalResults"
          :disabled="loading"
          @update:offset="changePage"
          @update:limit="changeLimit"
        />
      </section>

      <EmptyState
        v-if="total === 0"
        title="没有匹配结果"
        hint="调整关键词或结构化过滤条件；样本、菌株与测序数据会一起检索。"
        icon="search"
      />
    </template>

    <EmptyState
      v-else
      title="开始检索"
      hint="输入关键词或使用血清型、ST、基因过滤；样本、菌株与测序数据会一起检索。"
      icon="search"
    />
  </div>
</template>

<style scoped>
.search-fields {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--sp-4) var(--sp-5);
  align-items: start;
  margin: 4px 0 8px;
}

.search-fields .field {
  min-width: 0;
  margin: 0;
}

.search-fields :deep(.input) {
  width: 100%;
  box-sizing: border-box;
}

@media (max-width: 720px) {
  .search-fields {
    grid-template-columns: 1fr;
  }
}
</style>
