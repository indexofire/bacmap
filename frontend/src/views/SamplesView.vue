<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import ColumnMenu from '../components/ColumnMenu.vue'
import SpeciesName from '../components/SpeciesName.vue'
import Pager from '../components/Pager.vue'
import { api } from '../api'
import type { SampleRow, SpeciesSummary } from '../types'
import { displaySpecies } from '../lib/format'
import { firstQuery, intQuery, queryRecordFromRoute, sameStringRecord } from '../lib/query'
import { safeGetStorage, safeSetStorage } from '../lib/storage'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useTableSort } from '../composables/useTableSort'
import { publishPageContext } from '../composables/usePageContext'

const route = useRoute()
const router = useRouter()
const rows = ref<SampleRow[]>([])
const filtersOpen = ref(false)
const speciesOptions = ref<SpeciesSummary[]>([])
const loading = ref(true)
const error = ref('')
const requestGuard = useLatestRequest()
const query = ref(firstQuery(route.query.q))
const species = ref(firstQuery(route.query.species))
const qcStatus = ref(firstQuery(route.query.qc_status))
const serotype = ref(firstQuery(route.query.serotype))
const st = ref(firstQuery(route.query.mlst_st))
const gene = ref(firstQuery(route.query.amr_gene))
const offset = ref(intQuery(route.query.offset, 0, 0))
const limit = ref(normalizeLimit(intQuery(route.query.limit, 50, 1)))
const total = ref(0)
// 结果集只有一个物种时不再逐行重复物种名（数据全量在浏览器内，可安全判定）
const activeFilterCount = computed(
  () => [species.value, qcStatus.value, st.value, serotype.value, gene.value].filter((v) => v.trim()).length,
)

const singleSpecies = computed(() => {
  const set = new Set(rows.value.map((r) => String(r.verdict ?? '')).filter(Boolean))
  return set.size === 1 ? [...set][0] : ''
})
const indexed = ref(true)
let timer: ReturnType<typeof setTimeout> | undefined

type SortKey =
  | 'sample_id'
  | 'qc_status'
  | 'species'
  | 'genome_size'
  | 'contigs'
  | 'gc_pct'
  | 'st'
  | 'serovar'
  | 'n_card'
  | 'n_vfdb'
  | 'n_plasmid'
  | 'analysis_date'
const SORT_KEYS: SortKey[] = [
  'sample_id',
  'qc_status',
  'species',
  'genome_size',
  'contigs',
  'gc_pct',
  'st',
  'serovar',
  'n_card',
  'n_vfdb',
  'n_plasmid',
  'analysis_date',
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
const { sort, order, changeSort: applySort, ariaSort, sortArrow } = useTableSort<SortKey>(
  'bacmap-samples-sort',
  'sample_id',
  'asc',
)
if (!SORT_KEYS.includes(sort.value)) sort.value = 'sample_id'
const initialSortFromRoute = parseSortKey(route.query.sort)
if (initialSortFromRoute) sort.value = initialSortFromRoute
const initialOrderFromRoute = parseOrder(route.query.order)
if (initialOrderFromRoute) order.value = initialOrderFromRoute
else if (initialSortFromRoute) order.value = 'asc'

const columns: { key: SortKey; label: string; hint?: string; num?: boolean }[] = [
  { key: 'sample_id', label: '测序数据', hint: '一条测序数据（library）及其所属菌株' },
  {
    key: 'qc_status',
    label: '质控',
    hint: 'CheckM2 红/黄/绿三档质控：绿=通过，黄=风险警告，红=未通过且已阻断后续分析',
  },
  { key: 'species', label: '物种', hint: 'gside 物种鉴定结论' },
  { key: 'genome_size', label: '基因组大小', hint: '组装总长（bp）', num: true },
  { key: 'contigs', label: 'Contigs', hint: '组装 contig 数量，越少越完整', num: true },
  { key: 'gc_pct', label: 'GC 含量', hint: '组装 GC 百分比', num: true },
  { key: 'st', label: 'MLST', hint: 'MLST 序列型（ST）；同一物种方案内可比' },
  { key: 'serovar', label: '血清型', hint: 'gside/gspec 血清型判定结果' },
  { key: 'n_card', label: '耐药', hint: '所选耐药面板（CARD/ARG-ANNOT/NCBI/…）命中数', num: true },
  { key: 'n_vfdb', label: '毒力', hint: 'VFDB 毒力基因命中数', num: true },
  { key: 'n_plasmid', label: '质粒', hint: 'PlasmidFinder 复制子命中数', num: true },
  { key: 'analysis_date', label: '分析时间', hint: '最近一次分析完成时间' },
]

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

const COLUMN_STORAGE = 'bacmap-samples-columns'

function columnValue(row: SampleRow, key: SortKey): unknown {
  switch (key) {
    case 'species':
      return row.verdict
    default:
      return row[key]
  }
}

/** 全列都为 0/空时视为「无信息列」，默认折叠（用户可手动打开）。 */
function zeroColumnKeys(): Set<string> {
  const rowsNow = rows.value
  if (!rowsNow.length) return new Set()
  const out = new Set<string>()
  for (const col of columns) {
    if (['sample_id', 'species', 'analysis_date'].includes(col.key)) continue
    const hasValue = rowsNow.some((row) => {
      const v = columnValue(row, col.key)
      if (v == null || v === '' || v === 'N/A') return false
      if (typeof v === 'number') return v !== 0
      return true
    })
    if (!hasValue) out.add(col.key)
  }
  return out
}

// 列显示：用户手动勾选过（localStorage 有记录）就以勾选为准；
// 否则自动隐藏本页全空的列（可用「显示」一键展开并转为手动）。
const allKeys = columns.map((c) => c.key)
const visibleKeys = ref<string[]>(
  (() => {
    const raw = safeGetStorage(COLUMN_STORAGE)
    return raw ? raw.split(',').filter(Boolean) : allKeys
  })(),
)
const explicitKeys = ref(safeGetStorage(COLUMN_STORAGE) !== null)

async function onColumnsUpdate(keys: string[]) {
  visibleKeys.value = keys
  // ColumnMenu 在 emit 之后才写/删 localStorage；下一拍再判断是否已转为手动。
  await nextTick()
  explicitKeys.value = safeGetStorage(COLUMN_STORAGE) !== null
}

const autoHiddenKeys = computed(() => {
  if (explicitKeys.value) return [] as string[]
  return allKeys.filter((key) => zeroColumnKeys().has(key))
})

const autoHiddenLabels = computed(() =>
  autoHiddenKeys.value.map((key) => columns.find((c) => c.key === key)?.label ?? key),
)

const assemblyHidden = computed(() =>
  ['genome_size', 'contigs', 'gc_pct'].every((key) => autoHiddenKeys.value.includes(key)),
)

function showAllColumns() {
  visibleKeys.value = [...allKeys]
  safeSetStorage(COLUMN_STORAGE, allKeys.join(','))
  explicitKeys.value = true
}

const visibleColumns = computed(() =>
  columns.filter((c) => {
    if (!visibleKeys.value.includes(c.key)) return false
    if (!explicitKeys.value && zeroColumnKeys().has(c.key)) return false
    if (c.key === 'species' && singleSpecies.value && !species.value) return false
    return true
  }),
)

/** 表体单元格与表头保持同步：列被隐藏时对应 <td> 一并移除。 */
function showCol(key: string): boolean {
  return visibleColumns.value.some((c) => c.key === key)
}

interface SamplesQueryState {
  query: string
  species: string
  qcStatus: string
  serotype: string
  st: string
  gene: string
  offset: number
  limit: number
  sort: SortKey
  order: 'asc' | 'desc'
}

function buildQueryFromState(): Record<string, string> {
  const next: Record<string, string> = {
    sort: sort.value,
    order: order.value,
  }
  if (query.value.trim()) next.q = query.value.trim()
  if (species.value) next.species = species.value
  if (qcStatus.value) next.qc_status = qcStatus.value
  if (serotype.value.trim()) next.serotype = serotype.value.trim()
  if (st.value.trim()) next.mlst_st = st.value.trim()
  if (gene.value.trim()) next.amr_gene = gene.value.trim()
  if (offset.value > 0) next.offset = String(offset.value)
  if (limit.value !== 50) next.limit = String(limit.value)
  return next
}

function stateFromRoute(): SamplesQueryState {
  const routeSort = parseSortKey(route.query.sort)
  return {
    query: firstQuery(route.query.q),
    species: firstQuery(route.query.species),
    qcStatus: firstQuery(route.query.qc_status),
    serotype: firstQuery(route.query.serotype),
    st: firstQuery(route.query.mlst_st),
    gene: firstQuery(route.query.amr_gene),
    offset: intQuery(route.query.offset, 0, 0),
    limit: normalizeLimit(intQuery(route.query.limit, 50, 1)),
    sort: routeSort ?? sort.value,
    order: parseOrder(route.query.order) ?? (routeSort ? 'asc' : order.value),
  }
}

const ROUTE_KEYS = [
  'q',
  'species',
  'qc_status',
  'serotype',
  'mlst_st',
  'amr_gene',
  'offset',
  'limit',
  'sort',
  'order',
] as const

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
    sort: sort.value,
    order: order.value,
    q: query.value.trim(),
    species: species.value,
    qc_status: qcStatus.value,
    serotype: serotype.value.trim(),
    mlst_st: st.value.trim(),
    amr_gene: gene.value.trim(),
  }
  const token = requestGuard.next()
  loading.value = true
  error.value = ''
  try {
    const page = await api.samplesPage(params)
    if (!requestGuard.isCurrent(token)) return
    rows.value = page.items
    total.value = page.total
    indexed.value = page.indexed !== false
    if (params.offset >= page.total && page.total > 0) {
      const clamped = Math.max(0, Math.floor((page.total - 1) / params.limit) * params.limit)
      offset.value = clamped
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

let applyingRoute = false

function stateMatchesRoute(): boolean {
  const current = stateFromRoute()
  return (
    current.query === query.value &&
    current.species === species.value &&
    current.qcStatus === qcStatus.value &&
    current.serotype === serotype.value &&
    current.st === st.value &&
    current.gene === gene.value &&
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
  species.value = current.species
  qcStatus.value = current.qcStatus
  serotype.value = current.serotype
  st.value = current.st
  gene.value = current.gene
  offset.value = current.offset
  limit.value = current.limit
  sort.value = current.sort
  order.value = current.order
  applyingRoute = false
}

function scheduleLoad() {
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    timer = undefined
    offset.value = 0
    writeRoute()
    void load()
  }, 250)
}

watch(
  [query, species, qcStatus, serotype, st, gene],
  () => {
    if (applyingRoute) return
    scheduleLoad()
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

async function loadSpecies() {
  try {
    const data = await api.speciesSummary()
    speciesOptions.value = data.items
  } catch {
    // 物种下拉是辅助；失败不影响列表。
  }
}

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

publishPageContext(() => {
  const filters: Record<string, unknown> = {}
  if (species.value) filters.species = species.value
  if (query.value.trim()) filters.q = query.value.trim()
  if (st.value.trim()) filters.mlst_st = st.value.trim()
  if (serotype.value.trim()) filters.serotype = serotype.value.trim()
  if (gene.value.trim()) filters.amr_gene = gene.value.trim()
  return {
    route: route.fullPath,
    entity_type: 'samples',
    entity_id: species.value || '',
    title: '测序数据',
    filters: Object.keys(filters).length ? filters : undefined,
    summary: {
      total: total.value,
      showing: rows.value.length,
      ...(singleSpecies.value ? { single_species: singleSpecies.value } : {}),
    },
    data_class: 'D2',
  }
})

function resetFilters() {
  if (timer) clearTimeout(timer)
  timer = undefined
  applyingRoute = true
  query.value = ''
  species.value = ''
  qcStatus.value = ''
  serotype.value = ''
  st.value = ''
  gene.value = ''
  offset.value = 0
  applyingRoute = false
  writeRoute()
  void load()
}

function qcLabel(status?: string | null): string {
  if (status === 'green') return '通过'
  if (status === 'yellow') return '风险'
  if (status === 'red') return '未通过'
  return '未检'
}

function qcTitle(row: SampleRow): string {
  const parts: string[] = []
  if (row.checkm2_completeness != null) {
    parts.push(`完整度 ${row.checkm2_completeness.toFixed(1)}%`)
  }
  if (row.checkm2_contamination != null) {
    parts.push(`污染度 ${row.checkm2_contamination.toFixed(1)}%`)
  }
  if (row.qc_reasons?.length) parts.push(row.qc_reasons.join('；'))
  if (row.qc_status === 'red') parts.push('已阻止纳入后续分析')
  return parts.join(' · ') || 'CheckM2 未检测'
}

function formatBases(value: number | null): string {
  if (value == null || !Number.isFinite(value)) return '—'
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(2)} Mb`
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)} kb`
  return `${value} bp`
}

function formatGc(value: number | null): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value.toFixed(1)}%`
}

function formatDate(value?: string): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value.slice(0, 10) : date.toLocaleDateString('zh-CN')
}

onMounted(() => {
  void loadSpecies()
  writeRoute()
  void load()
})
onBeforeUnmount(() => {
  requestGuard.invalidate()
  if (timer) clearTimeout(timer)
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="activity" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">测序数据（基因组）</h1>
        <p class="pagehead__sub">
          已完成分析的测序数据；按物种、型别、耐药基因检索，点击编号查看结果与报告。
          <span v-if="singleSpecies && !species" class="pagehead__inline-note">
            · 当前结果集全部为 <SpeciesName :value="singleSpecies" />
          </span>
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="!loading && !indexed" class="card card--pad info-callout" style="margin-bottom: 16px">
      <p class="card__hint">
        结果索引尚未回填，当前为兼容扫描模式。请在本机执行
        <code>bacmap results reindex</code> 以启用 SQL 分页与检索。
      </p>
    </div>

    <section class="card">
      <div class="filters filters--toolbar filters--wide">
        <label class="search-mini">
          <Icon name="search" />
          <input
            v-model="query"
            type="search"
            placeholder="搜索编号 / 物种 / ST / 血清型 / 基因…"
          />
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
          <select v-model="species" class="select input toolbar-select" aria-label="物种筛选">
            <option value="">全部物种</option>
            <option v-for="item in speciesOptions" :key="item.species" :value="item.species">
              {{ displaySpecies(item.species) }}（{{ item.n_samples }}）
            </option>
          </select>
          <select v-model="qcStatus" class="select input toolbar-select toolbar-select--qc" aria-label="质控状态筛选">
            <option value="">全部质控</option>
            <option value="green">通过（绿）</option>
            <option value="yellow">存在风险（黄）</option>
            <option value="red">未通过（红）</option>
            <option value="unchecked">未检测</option>
          </select>
          <input v-model="st" class="input toolbar-input toolbar-input--sm" placeholder="ST" />
          <input v-model="serotype" class="input toolbar-input toolbar-input--md" placeholder="血清型" />
          <input v-model="gene" class="input toolbar-input toolbar-input--lg" placeholder="耐药基因" />
          <button
            v-if="activeFilterCount > 0 || query.trim()"
            class="btn btn--ghost btn--sm"
            type="button"
            @click="resetFilters"
          >
            <Icon name="x" :size="13" />
            清除
          </button>
        </div>
        <span class="filters__spacer" />
        <ColumnMenu
          :columns="columns"
          :model-value="visibleColumns.map((c) => c.key)"
          :storage-key="COLUMN_STORAGE"
          @update:model-value="onColumnsUpdate"
        />
        <span class="card__hint">{{ total }} 条</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>

      <template v-else-if="rows.length">
        <div v-if="autoHiddenKeys.length" class="table-notice">
          <p class="card__hint">
            本页 {{ autoHiddenKeys.length }} 列全部为空，已自动隐藏：{{ autoHiddenLabels.join('、') }}
            ·
            <button class="link-btn" type="button" @click="showAllColumns"><Icon name="eye" :size="14" />显示</button>
          </p>
          <p v-if="assemblyHidden" class="card__hint">
            组装指标尚未回填，可在本机执行
            <code>bacmap results reindex --backfill-metadata</code>
          </p>
        </div>
        <div class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th
                v-for="col in visibleColumns"
                :key="col.key"
                scope="col"
                :class="{ num: col.num }"
                :aria-sort="ariaSort(col.key)"
              >
                <button
                  type="button"
                  class="th-sort"
                  :class="{ 'is-active': sort === col.key }"
                  :title="col.hint ? `${col.label}：${col.hint}（点击排序）` : `点击按${col.label}排序`"
                  @click="changeSort(col.key)"
                >
                  {{ col.label }} <span class="th-sort__arrow">{{ sortArrow(col.key) }}</span>
                </button>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in rows"
              :key="row.sample_id"
              class="row-click"
              :class="{ 'row-qc-red': row.qc_status === 'red' }"
              tabindex="0"
              @click="goRow($event, `/samples/${row.sample_id}`)"
              @keydown.enter="goRow($event, `/samples/${row.sample_id}`)"
            >
              <td v-if="showCol('sample_id')" data-label="测序数据">
                <RouterLink class="link-cell" :to="`/samples/${row.sample_id}`">
                  {{ row.sample_id }}
                </RouterLink>
                <span v-if="row.prelim" class="muted"> · 初步</span>
              </td>
              <td v-if="showCol('qc_status')" data-label="质控">
                <span
                  v-if="row.qc_status && row.qc_status !== 'unchecked'"
                  class="badge"
                  :class="`badge--qc-${row.qc_status}`"
                  :title="qcTitle(row)"
                >
                  <span class="badge__dot" />
                  {{ qcLabel(row.qc_status) }}
                </span>
                <span v-else class="muted" :title="qcTitle(row)">—</span>
              </td>
              <td v-if="showCol('species')" data-label="物种">
                <SpeciesName :value="row.verdict" />
              </td>
              <td v-if="showCol('genome_size')" data-label="基因组大小" class="num">
                <span :title="row.genome_size ? `${row.genome_size} bp` : ''">
                  {{ formatBases(row.genome_size) }}
                </span>
              </td>
              <td v-if="showCol('contigs')" data-label="Contigs" class="num">
                {{ row.contigs ?? '—' }}
              </td>
              <td v-if="showCol('gc_pct')" data-label="GC 含量" class="num">{{ formatGc(row.gc_pct) }}</td>
              <td v-if="showCol('st')" data-label="MLST">
                <RouterLink
                  v-if="row.st"
                  class="mono link-cell"
                  :to="`/search?mlst_st=${encodeURIComponent(String(row.st))}`"
                  :title="`查看所有 ST${row.st} 的测序数据`"
                >
                  {{ row.st }}
                </RouterLink>
                <span v-else class="muted">—</span>
              </td>
              <td v-if="showCol('serovar')" data-label="血清型">
                <RouterLink
                  v-if="row.serovar"
                  class="link-cell"
                  :to="`/search?serotype=${encodeURIComponent(String(row.serovar))}`"
                  :title="`查看所有 ${row.serovar} 的测序数据`"
                >
                  {{ row.serovar }}
                </RouterLink>
                <span v-else class="muted">—</span>
              </td>
              <td v-if="showCol('n_card')" data-label="耐药" class="num">{{ row.n_amr || row.n_card }}</td>
              <td v-if="showCol('n_vfdb')" data-label="毒力" class="num">{{ row.n_vfdb }}</td>
              <td v-if="showCol('n_plasmid')" data-label="质粒" class="num">{{ row.n_plasmid }}</td>
              <td v-if="showCol('analysis_date')" data-label="分析时间" class="mono muted">{{ formatDate(row.analysis_date) }}</td>
            </tr>
          </tbody>
        </table>
        </div>
      </template>

      <EmptyState
        v-else-if="total === 0"
        title="没有匹配的测序数据"
        hint="调整筛选条件；若结果索引未回填，在本机执行 bacmap results reindex。"
        icon="search"
      />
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

<style scoped>
.toolbar-select {
  max-width: 210px;
  min-height: 32px;
  height: 32px;
  padding: 0 28px 0 10px;
  font-size: var(--fs-xs);
}

.toolbar-input {
  min-height: 32px;
  height: 32px;
  padding: 0 10px;
  font-size: var(--fs-xs);
}

.toolbar-input--sm {
  max-width: 112px;
}

.toolbar-input--md {
  max-width: 144px;
}

.toolbar-input--lg {
  max-width: 164px;
}

.table-notice {
  display: grid;
  gap: 4px;
  padding: 10px 18px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--surface-soft);
}

.table-notice .card__hint {
  margin: 0;
}

@media (max-width: 640px) {
  .filters--toolbar :deep(.colmenu) {
    order: 2;
  }

  .toolbar-select,
  .toolbar-input--sm,
  .toolbar-input--md,
  .toolbar-input--lg {
    max-width: none;
  }
}
</style>
