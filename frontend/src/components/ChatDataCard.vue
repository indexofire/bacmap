<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import Icon from './Icon.vue'
import CurateCandidatePanel from './CurateCandidatePanel.vue'
import { entityRoutePath, serializeCsv } from '../lib/agui'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import type { ChatDataCard, ChatDataCardEntityItem, CurateCandidateView } from '../types'

type CellValue = string | number | boolean | null

const props = defineProps<{ card: ChatDataCard }>()
const router = useRouter()
const { openTaskDrawer } = useTaskDrawer()

/* ---------- Table state ---------- */
const filterText = ref('')
const sortCol = ref<number | null>(null)
const sortDir = ref<'asc' | 'desc'>('asc')

const columns = computed<string[]>(() => props.card.columns ?? [])
const rawRows = computed<CellValue[][]>(() => props.card.rows ?? [])

const filteredRows = computed<CellValue[][]>(() => {
  const q = filterText.value.trim().toLowerCase()
  const base = q
    ? rawRows.value.filter((row) =>
        row.some((cell) => cell !== null && String(cell).toLowerCase().includes(q)),
      )
    : rawRows.value
  const col = sortCol.value
  if (col === null) return base
  const factor = sortDir.value === 'asc' ? 1 : -1
  return [...base].sort((a, b) => {
    const va = a[col] ?? null
    const vb = b[col] ?? null
    const emptyA = va === null || va === ''
    const emptyB = vb === null || vb === ''
    if (emptyA && emptyB) return 0
    if (emptyA) return 1
    if (emptyB) return -1
    if (typeof va === 'number' && typeof vb === 'number' && Number.isFinite(va) && Number.isFinite(vb)) {
      return (va - vb) * factor
    }
    return String(va).localeCompare(String(vb), undefined, { numeric: true }) * factor
  })
})

function toggleSort(index: number) {
  if (sortCol.value === index) {
    sortDir.value = sortDir.value === 'asc' ? 'desc' : 'asc'
  } else {
    sortCol.value = index
    sortDir.value = 'asc'
  }
}

function sortIndicator(index: number): string {
  if (sortCol.value !== index) return '↕'
  return sortDir.value === 'asc' ? '↑' : '↓'
}

function cellText(val: CellValue | undefined): string {
  if (val === null || val === undefined || val === '') return '—'
  if (typeof val === 'boolean') return val ? '是' : '否'
  return String(val)
}

function downloadCsv() {
  const csv = serializeCsv(columns.value, filteredRows.value)
  const blob = new Blob(['\uFEFF' + csv], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  const safeName = (props.card.title || 'bacmap-table')
    .replace(/[^\w\u4e00-\u9fa5-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 60)
  link.href = url
  link.download = `${safeName || 'bacmap-table'}.csv`
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/* ---------- Entities ---------- */
const entityItems = computed<ChatDataCardEntityItem[]>(() => props.card.items ?? [])

function openEntity(item: ChatDataCardEntityItem) {
  const target = entityRoutePath(item.entity_type, item.entity_id)
  if (target) void router.push(target)
}

function entityRoute(item: ChatDataCardEntityItem): string | null {
  return entityRoutePath(item.entity_type, item.entity_id)
}

/* ---------- Curate Preview ---------- */
function isFullCurateCandidateView(value: unknown): value is CurateCandidateView {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false
  const rec = value as Record<string, unknown>
  if (
    typeof rec.n_scanned !== 'number' ||
    typeof rec.n_strains !== 'number' ||
    typeof rec.n_excluded !== 'number' ||
    typeof rec.n_superseded !== 'number'
  ) {
    return false
  }
  if (!rec.gate || typeof rec.gate !== 'object' || Array.isArray(rec.gate)) return false
  const gate = rec.gate as Record<string, unknown>
  if (typeof gate.verdict !== 'string' || !Array.isArray(gate.problems)) return false
  if (!Array.isArray(rec.strains) || !Array.isArray(rec.excluded) || !Array.isArray(rec.superseded)) {
    return false
  }
  if (!rec.representative_runs || typeof rec.representative_runs !== 'object') return false
  return true
}

const fullCandidate = computed<CurateCandidateView | null>(() =>
  isFullCurateCandidateView(props.card.candidate) ? props.card.candidate : null,
)

interface CurateSummary {
  n_scanned: number | null
  n_strains: number | null
  n_excluded: number | null
  n_superseded: number | null
  verdict: string
  problems: string[]
}

const curateSummary = computed<CurateSummary>(() => {
  const raw = props.card.candidate ?? {}
  const num = (key: string): number | null =>
    typeof raw[key] === 'number' && Number.isFinite(raw[key] as number) ? (raw[key] as number) : null
  const gateRaw =
    raw.gate && typeof raw.gate === 'object' && !Array.isArray(raw.gate)
      ? (raw.gate as Record<string, unknown>)
      : null
  const verdict =
    typeof gateRaw?.verdict === 'string'
      ? gateRaw.verdict
      : typeof raw.verdict === 'string'
        ? raw.verdict
        : ''
  const problems = Array.isArray(gateRaw?.problems)
    ? gateRaw.problems.map((p) => String(p))
    : Array.isArray(raw.problems)
      ? raw.problems.map((p) => String(p))
      : []
  return {
    n_scanned: num('n_scanned'),
    n_strains: num('n_strains'),
    n_excluded: num('n_excluded'),
    n_superseded: num('n_superseded'),
    verdict,
    problems,
  }
})

const verdictTone = computed(() => {
  const v = curateSummary.value.verdict
  if (v === 'pass' || v === 'approve') return 'succeeded'
  if (v === 'reject') return 'failed'
  return 'awaiting_approval'
})

const verdictLabel = computed(() => {
  switch (curateSummary.value.verdict) {
    case 'pass':
    case 'approve':
      return '发布门通过'
    case 'reject':
      return '发布门拒绝'
    case 'needs_human_review':
      return '需人工复核'
    default:
      return curateSummary.value.verdict || '待评估'
  }
})

const kickerLabel = computed(() => {
  if (props.card.kind === 'curate_preview') return '特征库预览'
  if (props.card.kind === 'entities') return '关联实体'
  return '数据表'
})

function openCurateDrawer() {
  const scope =
    props.card.scope ??
    (fullCandidate.value?.scope && typeof fullCandidate.value.scope === 'object'
      ? fullCandidate.value.scope
      : {})
  openTaskDrawer({ taskType: 'curate', scope })
}
</script>

<template>
  <div class="data-card">
    <div class="data-card__kicker">
      <span class="overline overline--accent">
        <Icon :name="card.kind === 'curate_preview' ? 'layers' : card.kind === 'entities' ? 'database' : 'grid'" :size="12" />
        {{ kickerLabel }}
      </span>
      <span v-if="card.kind === 'table'" class="data-card__count mono muted">
        {{ filteredRows.length }}<template v-if="filterText.trim()"> / {{ rawRows.length }}</template> 行
      </span>
      <span v-else-if="card.kind === 'curate_preview' && !fullCandidate" class="badge" :class="`badge--${verdictTone}`">
        {{ verdictLabel }}
      </span>
    </div>

    <div class="data-card__head">
      <span class="data-card__title">
        <span>{{ card.title || '数据结果' }}</span>
      </span>
      <template v-if="card.kind === 'table'">
        <div class="data-card__tools">
          <label class="data-card__filter">
            <Icon name="search" :size="12" />
            <input
              v-model="filterText"
              type="search"
              placeholder="筛选…"
              aria-label="筛选表格行"
            />
          </label>
          <button
            class="btn btn--ghost btn--sm"
            type="button"
            :disabled="!columns.length && !filteredRows.length"
            title="导出当前表格为 CSV"
            @click="downloadCsv"
          >
            <Icon name="download" :size="12" />
            CSV
          </button>
        </div>
      </template>
      <template v-else-if="card.kind === 'curate_preview'">
        <button class="btn btn--primary btn--sm" type="button" @click="openCurateDrawer">
          <Icon name="plus" :size="12" />
          在抽屉中构建 curate
        </button>
      </template>
    </div>

    <!-- Table kind -->
    <template v-if="card.kind === 'table'">
      <div class="data-card__table-wrap">
        <table class="data-card__table">
          <thead v-if="columns.length">
            <tr>
              <th
                v-for="(col, idx) in columns"
                :key="idx"
                scope="col"
                :aria-sort="sortCol === idx ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'"
              >
                <button
                  type="button"
                  class="data-card__th-btn"
                  :class="{ 'is-active': sortCol === idx }"
                  @click="toggleSort(idx)"
                >
                  <span>{{ col }}</span>
                  <span class="data-card__arrow">{{ sortIndicator(idx) }}</span>
                </button>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, ri) in filteredRows" :key="ri">
              <td v-for="(cell, ci) in row" :key="ci">{{ cellText(cell) }}</td>
            </tr>
            <tr v-if="!filteredRows.length">
              <td :colspan="Math.max(1, columns.length)" class="muted">没有匹配的数据行</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>

    <!-- Entities kind -->
    <template v-else-if="card.kind === 'entities'">
      <div v-if="entityItems.length" class="data-card__chips">
        <template v-for="(item, idx) in entityItems" :key="`${item.entity_type}:${item.entity_id}:${idx}`">
          <button
            v-if="entityRoute(item)"
            type="button"
            class="data-card__chip"
            :title="`${item.entity_type} · ${item.entity_id}`"
            @click="openEntity(item)"
          >
            <span class="data-card__chip-kind mono">{{ item.entity_type }}</span>
            <span class="data-card__chip-label mono">{{ item.label || item.entity_id }}</span>
            <span v-if="item.badge" class="data-card__chip-badge">{{ item.badge }}</span>
            <Icon name="arrow-up-right" :size="11" />
          </button>
          <span v-else class="data-card__chip data-card__chip--static">
            <span class="data-card__chip-kind mono">{{ item.entity_type }}</span>
            <span class="data-card__chip-label mono">{{ item.label || item.entity_id }}</span>
            <span v-if="item.badge" class="data-card__chip-badge">{{ item.badge }}</span>
          </span>
        </template>
      </div>
      <p v-else class="data-card__empty muted">暂无关联实体</p>
    </template>

    <!-- Curate preview kind -->
    <template v-else-if="card.kind === 'curate_preview'">
      <CurateCandidatePanel v-if="fullCandidate" :view="fullCandidate" />
      <div v-else class="data-card__curate">
        <div class="data-card__kpis">
          <div class="data-card__kpi">
            <span class="data-card__kpi-label">已扫描</span>
            <strong class="data-card__kpi-val mono">{{ curateSummary.n_scanned ?? '—' }}</strong>
          </div>
          <div class="data-card__kpi data-card__kpi--ok">
            <span class="data-card__kpi-label">纳入</span>
            <strong class="data-card__kpi-val mono">{{ curateSummary.n_strains ?? '—' }}</strong>
          </div>
          <div class="data-card__kpi">
            <span class="data-card__kpi-label">排除</span>
            <strong class="data-card__kpi-val mono">{{ curateSummary.n_excluded ?? '—' }}</strong>
          </div>
          <div class="data-card__kpi">
            <span class="data-card__kpi-label">被取代</span>
            <strong class="data-card__kpi-val mono">{{ curateSummary.n_superseded ?? '—' }}</strong>
          </div>
        </div>
        <div v-if="curateSummary.problems.length" class="data-card__problems">
          <span
            v-for="problem in curateSummary.problems.slice(0, 8)"
            :key="problem"
            class="chip mono"
          >
            {{ problem }}
          </span>
          <span v-if="curateSummary.problems.length > 8" class="muted">
            +{{ curateSummary.problems.length - 8 }}
          </span>
        </div>
      </div>
    </template>

    <p v-if="card.note" class="data-card__note muted">{{ card.note }}</p>
  </div>
</template>

<style scoped>
.data-card {
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  border-radius: var(--r-card);
  background: var(--surface);
  padding: var(--sp-3) var(--sp-4);
  margin: var(--sp-2) 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  max-width: 100%;
}
.data-card__kicker {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.data-card__head {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}
.data-card__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 520;
  letter-spacing: -0.01em;
  line-height: 1.25;
  color: var(--text-1);
  margin-right: auto;
}
.data-card__count {
  font-size: var(--fs-2xs);
}
.data-card__tools {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.data-card__filter {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 30px;
  padding: 0 8px;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--surface-inset);
  color: var(--text-3);
  transition:
    border-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out);
}
.data-card__filter:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--focus-ring);
}
.data-card__filter input {
  width: 112px;
  border: 0;
  background: transparent;
  color: var(--text-1);
  font-size: var(--fs-xs);
  outline: none;
}
.data-card__table-wrap {
  max-width: 100%;
  max-height: 320px;
  overflow: auto;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface);
}
.data-card__table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums lining-nums;
}
.data-card__table th,
.data-card__table td {
  padding: 7px 10px;
  border-bottom: 1px solid var(--border-subtle);
  text-align: left;
  white-space: nowrap;
}
.data-card__table td {
  color: var(--text-2);
}
.data-card__table tbody tr:last-child td {
  border-bottom: 0;
}
.data-card__table tbody tr:hover {
  background: var(--surface-hover);
}
.data-card__table thead th {
  position: sticky;
  top: 0;
  background: var(--panel);
  border-bottom: 1px solid var(--border);
  z-index: 1;
}
.data-card__th-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  padding: 0;
  background: transparent;
  color: var(--text-3);
  font-family: var(--font-sans);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  cursor: pointer;
}
.data-card__th-btn:hover,
.data-card__th-btn.is-active {
  color: var(--accent);
}
.data-card__arrow {
  font-size: 10px;
  opacity: 0.7;
}
.data-card__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.data-card__chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-1);
  font-size: var(--fs-xs);
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}
.data-card__chip:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
}
.data-card__chip--static {
  cursor: default;
}
.data-card__chip-kind {
  font-size: var(--fs-2xs);
  color: var(--text-3);
}
.data-card__chip-label {
  color: var(--link);
}
.data-card__chip-badge {
  padding: 0 6px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--text-2);
  font-size: var(--fs-2xs);
}
.data-card__curate {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.data-card__kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(84px, 1fr));
  gap: 1px;
  background: var(--border);
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
}
.data-card__kpi {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 8px 10px;
  background: var(--surface);
}
.data-card__kpi--ok .data-card__kpi-val {
  color: var(--st-ok-text);
}
.data-card__kpi-label {
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--text-3);
}
.data-card__kpi-val {
  font-size: var(--fs-md);
  font-weight: 600;
  color: var(--text-1);
}
.data-card__problems {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.data-card__note,
.data-card__empty {
  margin: 0;
  font-size: var(--fs-xs);
  line-height: 1.5;
}
</style>
