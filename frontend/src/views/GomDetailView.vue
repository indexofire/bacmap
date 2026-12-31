<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import { api } from '../api'
import type { GomObject, GvixbLink } from '../types'
import { appUrl, fmtTime, jsonText, shortId } from '../lib/format'
import { objectTypeMeta, payloadKeyMeta } from '../lib/gomPayload'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const id = String(route.params.id)
const breadcrumbs = useBreadcrumbs()
const requestGuard = useLatestRequest()
let unmounted = false
const version = computed(() => {
  const raw = Array.isArray(route.query.version) ? route.query.version[0] : route.query.version
  if (!raw) return undefined
  const num = Number(raw)
  return Number.isInteger(num) && num > 0 ? num : undefined
})
const object = ref<GomObject | null>(null)
const loading = ref(true)
const error = ref('')

const payload = computed<Record<string, unknown>>(() => {
  const value = object.value?.payload
  return isRecord(value) ? value : {}
})
const payloadKeys = computed<string[]>(() => {
  const keys = object.value?.payload_keys
  if (Array.isArray(keys) && keys.length) {
    const valid = keys.filter((key): key is string => typeof key === 'string')
    if (valid.length) return valid
  }
  return Object.keys(payload.value)
})
const strainId = computed(() => str(object.value?.strain_id))
const pipelineVersion = computed(() => str(object.value?.pipeline_version))
const runId = computed(() => str(payload.value.run_id))
const taskId = computed(() => str(payload.value.task_id))
const gvixbViews = computed<GvixbLink[]>(() => {
  const items = object.value?.gvixb_views
  return Array.isArray(items)
    ? items.filter(
        (item): item is GvixbLink =>
          !!item && typeof item === 'object' && typeof item.url === 'string' && typeof item.label === 'string',
      )
    : []
})

const objectTypeLabel = computed(() => {
  const value = object.value?.object_type ?? ''
  return value ? `${objectTypeMeta(value).label}对象` : 'GOM 对象'
})
function valueBadge(key: string): string {
  const value = payload.value[key]
  if (Array.isArray(value)) return `数组 ${value.length}`
  if (isRecord(value)) return `对象 ${Object.keys(value).length}`
  if (typeof value === 'string') return value.length > 24 ? `文本 ${value.length}` : '文本'
  if (typeof value === 'number') return '数字'
  if (typeof value === 'boolean') return '布尔'
  return value == null ? '空' : typeof value
}

// ---- 核心结论 ----
const speciesRaw = computed(() => str(payload.value.species_verdict))
const speciesText = computed(() => speciesRaw.value.replace(/_/g, ' '))
const serotype = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.serotype) ? payload.value.serotype : {},
)
const serotypeValue = computed(() => str(serotype.value.value))
const serotypeMethod = computed(() => str(serotype.value.method))
const mlst = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.mlst) ? payload.value.mlst : {},
)
const mlstText = computed(() => {
  const st = str(mlst.value.st)
  if (st && st !== 'N/A') return `ST ${st.replace(/^ST/i, '')}`
  return str(mlst.value.status) || ''
})
const mlstScheme = computed(() => str(mlst.value.scheme))

// ---- 基因命中 ----
interface GeneSource {
  key: string
  label: string
  tone: string
  count: number
  genes: string[]
}
const AMR_SOURCES = [
  { key: 'abricate_card', label: 'CARD', tone: 'amber' },
  { key: 'abricate_vfdb', label: 'VFDB', tone: 'rose' },
  { key: 'amrfinderplus', label: 'AMRFinderPlus', tone: 'blue' },
] as const
const amr = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.amr) ? payload.value.amr : {},
)
const plasmid = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.plasmid) ? payload.value.plasmid : {},
)
const plasmidCount = computed(() => arr(plasmid.value.plasmidfinder).length)
const amrSources = computed<GeneSource[]>(() =>
  AMR_SOURCES.map((source) => {
    const items = arr(amr.value[source.key])
    return {
      key: source.key,
      label: source.label,
      tone: source.tone,
      count: items.length,
      genes: uniqueGenes(items),
    }
  }),
)
const amrTotal = computed(
  () => amrSources.value.reduce((total, source) => total + source.count, 0) + plasmidCount.value,
)
const maxCount = computed(() =>
  Math.max(1, ...amrSources.value.map((source) => source.count), plasmidCount.value),
)
function barWidth(count: number): string {
  if (!count) return '0%'
  return `${Math.max(8, Math.round((count / maxCount.value) * 100))}%`
}
const topGenes = computed<string[]>(() => {
  const counts = new Map<string, number>()
  for (const source of amrSources.value) {
    for (const gene of source.genes) counts.set(gene, (counts.get(gene) ?? 0) + 1)
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, 18)
    .map(([gene]) => gene)
})

// ---- 汇总步骤 ----
const STEP_LABELS: Record<string, string> = {
  qc: '质控',
  assembly: '组装',
  assembly_quast: '组装 QC',
  assembly_contig_stats: 'contig 统计',
  species: '物种鉴定',
  mlst: 'MLST',
  serotype: '血清型',
  gspec_typing: 'gspec 分型',
  amr: '耐药/毒力',
  plasmid: '质粒',
  dec: 'DEC 分型',
}
interface StepRow {
  key: string
  label: string
  text: string
  tone: string
}
const summary = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.summary) ? payload.value.summary : {},
)
const steps = computed<Record<string, unknown>>(() =>
  isRecord(summary.value.steps) ? summary.value.steps : {},
)
function stepDigest(key: string, value: unknown): { text: string; tone: string } {
  if (key === 'assembly_contig_stats' && isRecord(value)) {
    const count = Number(value.count)
    const total = Number(value.total_length)
    const n50 = Number(value.n50)
    const countText = Number.isFinite(count) ? `${count} contigs` : '— contigs'
    const totalText = Number.isFinite(total) ? `${(total / 1e6).toFixed(1)} Mb` : '— Mb'
    const n50Text = Number.isFinite(n50) ? `N50 ${n50}` : 'N50 —'
    return { text: `${countText} · ${totalText} · ${n50Text}`, tone: 'ok' }
  }
  if ((key === 'species' || key === 'serotype' || key === 'mlst') && isRecord(value)) {
    const text = str(value.species) || str(value.value) || str(value.st)
    const status = str(value.status)
    const useful = text && text !== 'N/A'
    return { text: useful ? text.replace(/_/g, ' ') : status || '无结果', tone: useful ? 'ok' : 'na' }
  }
  if (key === 'amr' && isRecord(value)) {
    const n = Object.values(value).reduce<number>((total, item) => total + arr(item).length, 0)
    return { text: `${n} 个基因命中`, tone: n ? 'ok' : 'na' }
  }
  if (key === 'plasmid' && isRecord(value)) {
    const n = arr(value.plasmidfinder).length
    return { text: n ? `${n} 个质粒命中` : '无命中', tone: n ? 'ok' : 'na' }
  }
  if (key === 'dec' && isRecord(value)) {
    const status = str(value.status)
    return {
      text: status === 'not_applicable' ? str(value.reason) || '不适用' : str(value.primary_serotype) || status || '已分型',
      tone: status === 'not_applicable' ? 'na' : 'ok',
    }
  }
  if (key === 'gspec_typing' && isRecord(value)) {
    const status = str(value.status)
    const dbs = isRecord(value.databases) ? Object.keys(value.databases).length : 0
    return { text: `${status || '分型结果'}${dbs ? ` · ${dbs} 个库` : ''}`, tone: status === 'empty' ? 'na' : 'ok' }
  }
  if (key === 'qc' && isRecord(value)) {
    const after = isRecord(value.after_filtering) ? value.after_filtering : {}
    const reads = Number(after.total_reads ?? after.reads ?? 0)
    return { text: reads ? `${reads} reads` : '读段过滤信息', tone: 'info' }
  }
  if (key === 'assembly' && typeof value === 'string') return { text: '组装统计（原始表）', tone: 'info' }
  if (key === 'assembly_quast' && typeof value === 'string') return { text: 'QUAST 指标（原始表）', tone: 'info' }
  if (Array.isArray(value)) return { text: `${value.length} 项`, tone: 'info' }
  if (isRecord(value)) return { text: `${Object.keys(value).length} 个字段`, tone: 'info' }
  if (typeof value === 'string') {
    return { text: value.length > 80 ? `${value.slice(0, 80)}…` : value || '—', tone: 'info' }
  }
  return { text: value == null ? '—' : String(value), tone: 'info' }
}
const stepRows = computed<StepRow[]>(() =>
  Object.entries(steps.value).map(([key, value]) => ({
    key,
    label: STEP_LABELS[key] ?? key,
    ...stepDigest(key, value),
  })),
)

// ---- 版本 ----
const dbVersions = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.__gom_database_versions) ? payload.value.__gom_database_versions : {},
)
const toolVersions = computed<Record<string, unknown>>(() =>
  isRecord(payload.value.__gom_tool_versions) ? payload.value.__gom_tool_versions : {},
)
const hasVersions = computed(
  () => Object.keys(dbVersions.value).length > 0 || Object.keys(toolVersions.value).length > 0,
)
function versionRows(data: Record<string, unknown>): { key: string; value: string }[] {
  return Object.entries(data).map(([key, value]) => ({
    key,
    value: typeof value === 'string' ? value : JSON.stringify(value),
  }))
}

// ---- 通用 ----
function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}
function str(value: unknown): string {
  return typeof value === 'string' ? value : ''
}
function arr(value: unknown): unknown[] {
  return Array.isArray(value) ? value : []
}
function geneOf(item: unknown): string {
  if (!isRecord(item)) return ''
  for (const key of ['GENE', 'Element symbol', 'gene', 'GENE_NAME']) {
    const value = item[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return ''
}
function uniqueGenes(items: unknown[]): string[] {
  return Array.from(new Set(items.map(geneOf).filter(Boolean)))
}

async function load() {
  const token = requestGuard.next()
  loading.value = true
  error.value = ''
  object.value = null
  try {
    const result = await api.getGom(id, version.value)
    if (unmounted || !requestGuard.isCurrent(token)) return
    object.value = result
  } catch (err) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    object.value = null
    error.value = err instanceof Error ? err.message : '加载 GOM 对象失败'
  } finally {
    if (!unmounted && requestGuard.isCurrent(token)) loading.value = false
  }
}

watch(version, () => {
  void load()
})

onMounted(() => {
  breadcrumbs.set([
    { label: 'GOM', to: '/gom' },
    { label: shortId(id, 18) },
  ])
  void load()
})

onBeforeUnmount(() => {
  unmounted = true
  requestGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="masthead-back">
          <RouterLink to="/gom" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回 GOM
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="server" :size="14" /></span>
          证据链
        </div>
        <h1 class="pagehead__title">
          {{ objectTypeLabel }}
          <span v-if="strainId" class="pagehead__subject">{{ strainId }}</span>
        </h1>
        <div v-if="object" class="obj-id-row">
          <LongId :value="object.object_id" :head="14" :tail="6" label="对象 ID" />
          <span class="badge badge--confirmed">
            <span class="badge__dot" />
            不可变 · v{{ object.version }}
          </span>
          <span class="obj-meta mono">{{ fmtTime(object.created_at) }}</span>
        </div>
        <p class="pagehead__sub">
          不可变对象的最新版本或指定版本；载荷按键分组展示，原始 JSON 保留在下方。
        </p>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 220px" /></div>

    <template v-else-if="object">
      <div class="article-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="check-circle" /> 核心结论</h2>
              <span class="card__hint">从载荷中提取的物种、血清型与 MLST</span>
            </div>
            <div class="card__body">
              <div class="stat-row">
                <div class="stat">
                  <span class="stat__label">物种判定</span>
                  <span class="stat__value" :class="{ 'stat__value--italic': !!speciesText }">{{ speciesText || '—' }}</span>
                  <span class="stat__hint mono">species_verdict</span>
                </div>
                <div class="stat">
                  <span class="stat__label">血清型</span>
                  <span class="stat__value">{{ serotypeValue || '—' }}</span>
                  <span class="stat__hint">{{ serotypeMethod ? `方法 ${serotypeMethod}` : 'serotype.value' }}</span>
                </div>
                <div class="stat">
                  <span class="stat__label">MLST</span>
                  <span class="stat__value">{{ mlstText || '—' }}</span>
                  <span class="stat__hint mono">{{ mlstScheme || 'mlst.st' }}</span>
                </div>
              </div>
            </div>
          </section>

          <section v-if="amrTotal" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="dna" /> 基因命中</h2>
              <span class="card__hint">CARD / VFDB / AMRFinderPlus / 质粒</span>
            </div>
            <div class="card__body">
              <figure class="figure">
                <div class="gene-bars">
                  <div v-for="source in amrSources" :key="source.key" class="gene-bar">
                    <span class="gene-bar__label">{{ source.label }}</span>
                    <span class="gene-bar__track">
                      <i
                        class="gene-bar__fill"
                        :class="`gene-bar__fill--${source.tone}`"
                        :style="{ width: barWidth(source.count) }"
                      />
                    </span>
                    <span class="gene-bar__count mono">{{ source.count }}</span>
                  </div>
                  <div class="gene-bar">
                    <span class="gene-bar__label">质粒</span>
                    <span class="gene-bar__track">
                      <i
                        class="gene-bar__fill gene-bar__fill--violet"
                        :style="{ width: barWidth(plasmidCount) }"
                      />
                    </span>
                    <span class="gene-bar__count mono">{{ plasmidCount }}</span>
                  </div>
                </div>
                <div v-if="topGenes.length" class="gene-chips">
                  <span v-for="gene in topGenes" :key="gene" class="gene-chip">{{ gene }}</span>
                </div>
                <figcaption>条长为各来源命中数（相对最大值）；标签为去重后的基因名。</figcaption>
              </figure>
            </div>
          </section>

          <section v-if="stepRows.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="chart" /> 汇总步骤</h2>
              <span class="card__hint">summary.steps · {{ stepRows.length }} 步</span>
            </div>
            <div class="card__body">
              <ul class="steps">
                <li v-for="row in stepRows" :key="row.key" class="steps__row">
                  <span class="steps__dot" :class="`steps__dot--${row.tone}`" />
                  <span class="steps__label">{{ row.label }}</span>
                  <span class="steps__value" :title="row.text">{{ row.text }}</span>
                </li>
              </ul>
            </div>
          </section>

          <details v-if="hasVersions" class="card gom-details">
            <summary class="gom-details__summary">
              <span class="gom-details__label">
                <Icon name="chevron-right" class="gom-details__chevron" :size="14" />
                <span class="card__title"><Icon name="database" /> 数据库与工具版本</span>
              </span>
              <span class="card__hint">默认折叠</span>
            </summary>
            <div class="card__body versions">
              <div v-if="versionRows(dbVersions).length" class="versions__group">
                <span class="versions__title">参考数据库</span>
                <dl class="versions__grid">
                  <template v-for="row in versionRows(dbVersions)" :key="`db-${row.key}`">
                    <dt class="mono">{{ row.key }}</dt>
                    <dd class="mono">{{ row.value }}</dd>
                  </template>
                </dl>
              </div>
              <div v-if="versionRows(toolVersions).length" class="versions__group">
                <span class="versions__title">外部工具</span>
                <dl class="versions__grid">
                  <template v-for="row in versionRows(toolVersions)" :key="`tool-${row.key}`">
                    <dt class="mono">{{ row.key }}</dt>
                    <dd class="mono">{{ row.value }}</dd>
                  </template>
                </dl>
              </div>
            </div>
          </details>

          <details class="card gom-details">
            <summary class="gom-details__summary">
              <span class="gom-details__label">
                <Icon name="chevron-right" class="gom-details__chevron" :size="14" />
                <span class="card__title"><Icon name="terminal" /> 载荷 JSON</span>
              </span>
              <span class="card__hint">{{ payloadKeys.length }} 个键 · 默认折叠</span>
            </summary>
            <div class="card__body"><pre class="code-block">{{ jsonText(object.payload) }}</pre></div>
          </details>

          <details class="card gom-details">
            <summary class="gom-details__summary">
              <span class="gom-details__label">
                <Icon name="chevron-right" class="gom-details__chevron" :size="14" />
                <span class="card__title"><Icon name="file-text" /> 原始对象 JSON</span>
              </span>
              <span class="card__hint">默认折叠</span>
            </summary>
            <div class="card__body"><pre class="code-block">{{ jsonText(object) }}</pre></div>
          </details>
        </div>

        <aside class="article-aside" aria-label="对象来源与载荷索引">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="shield" /> 身份与来源</h2>
              <span class="card__hint">不可变 · v{{ object.version }}</span>
            </div>
            <div class="card__body">
              <dl class="statuslist gom-fields">
                <div class="statuslist__row">
                  <dt>类型</dt>
                  <dd><code>{{ object.object_type }}</code></dd>
                </div>
                <div class="statuslist__row">
                  <dt>测序数据</dt>
                  <dd>
                    <RouterLink v-if="strainId" class="link-cell" :to="`/samples/${encodeURIComponent(strainId)}`">
                      {{ strainId }}
                    </RouterLink>
                    <span v-else class="muted">—</span>
                  </dd>
                </div>
                <div v-if="runId" class="statuslist__row">
                  <dt>运行</dt>
                  <dd>
                    <RouterLink class="link-cell" :to="`/runs/${encodeURIComponent(runId)}`">{{ runId }}</RouterLink>
                  </dd>
                </div>
                <div v-if="taskId" class="statuslist__row">
                  <dt>关联任务</dt>
                  <dd>
                    <RouterLink class="link-cell" :to="`/tasks/${encodeURIComponent(taskId)}`">{{ taskId }}</RouterLink>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>分析版本</dt>
                  <dd class="mono">{{ pipelineVersion || '—' }}</dd>
                </div>
              </dl>
            </div>
          </section>

          <section v-if="gvixbViews.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> gvixb · 3D 可视化</h2>
              <span class="card__hint">指向对象载荷所在运行的实际产物</span>
            </div>
            <div class="card__body">
              <div class="inline-actions">
                <a v-for="view in gvixbViews" :key="view.id" class="btn btn--ghost btn--sm" :href="appUrl(view.url)">
                  {{ view.label }}
                </a>
              </div>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="terminal" /> 载荷键</h2>
              <span class="card__hint">{{ payloadKeys.length }} 个键</span>
            </div>
            <div class="card__body">
              <ul v-if="payloadKeys.length" class="keys">
                <li v-for="key in payloadKeys" :key="key" class="keys__row">
                  <span class="keys__dot" :class="`keys__dot--${payloadKeyMeta(key).category}`" />
                  <span class="keys__name mono">{{ key }}</span>
                  <span class="keys__label">{{ payloadKeyMeta(key).label }}</span>
                  <span class="keys__size mono">{{ valueBadge(key) }}</span>
                  <span class="keys__hint">{{ payloadKeyMeta(key).hint }}</span>
                </li>
              </ul>
              <span v-else class="muted">无载荷键</span>
            </div>
          </section>
        </aside>
      </div>
    </template>
  </div>
</template>

<style scoped>
.masthead-back {
  margin-bottom: 12px;
}

.pagehead__subject {
  margin-left: 10px;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-sm);
  font-weight: 500;
}

.obj-id-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  margin-top: 10px;
}

.obj-meta {
  color: var(--text-3);
  font-size: var(--fs-xs);
}

/* ---------- 核心结论（FOLIO 细线三栏） ---------- */
.stat-row {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 1px;
  background: var(--border-subtle);
  border-top: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
}

.stat {
  display: grid;
  gap: 5px;
  min-width: 0;
  padding: 14px 16px;
  background: var(--surface);
}

.stat__label {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.11em;
  text-transform: uppercase;
}

.stat__value {
  overflow: hidden;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 21px;
  font-weight: 500;
  font-variant-numeric: tabular-nums lining-nums;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.stat__value--italic {
  font-style: italic;
}

.stat__hint {
  overflow: hidden;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ---------- 基因命中（扁平期刊色板） ---------- */
.gene-bars {
  display: grid;
  gap: 10px;
}

.gene-bar {
  display: grid;
  grid-template-columns: 118px minmax(0, 1fr) 38px;
  align-items: center;
  gap: 10px;
}

.gene-bar__label {
  overflow: hidden;
  color: var(--text-2);
  font-size: var(--fs-xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.gene-bar__track {
  display: block;
  height: 7px;
  overflow: hidden;
  border-radius: 3px;
  background: var(--surface-track);
}

.gene-bar__fill {
  display: block;
  height: 100%;
  border-radius: inherit;
  transition: width var(--t-panel) var(--ease-out);
}

.gene-bar__fill--amber {
  background: var(--chart-3);
}

.gene-bar__fill--rose {
  background: var(--chart-2);
}

.gene-bar__fill--blue {
  background: var(--chart-1);
}

.gene-bar__fill--violet {
  background: var(--chart-6);
}

.gene-bar__count {
  color: var(--text-3);
  font-size: var(--fs-xs);
  text-align: right;
}

.gene-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}

.gene-chip {
  padding: 2px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--surface-faint);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
}

/* ---------- 汇总步骤 ---------- */
.steps {
  display: grid;
  gap: 0;
  margin: 0;
  padding: 0;
  list-style: none;
}

.steps__row {
  display: grid;
  grid-template-columns: 8px 96px minmax(0, 1fr);
  align-items: center;
  gap: 10px;
  min-height: 34px;
  border-bottom: 1px solid var(--border-subtle);
}

.steps__row:last-child {
  border-bottom: 0;
}

.steps__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text-4);
}

.steps__dot--ok {
  background: var(--st-ok-dot);
}

.steps__dot--na {
  background: var(--st-cancel-dot);
}

.steps__dot--info {
  background: var(--st-running-dot);
}

.steps__label {
  color: var(--text-2);
  font-size: var(--fs-xs);
}

.steps__value {
  overflow: hidden;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ---------- 载荷键 ---------- */
.keys {
  display: grid;
  gap: 0;
  margin: 0;
  padding: 0;
  list-style: none;
}

.keys__row {
  display: grid;
  grid-template-columns: 8px minmax(0, 1fr) auto;
  align-items: center;
  gap: 2px 8px;
  padding: 7px 0;
  border-bottom: 1px solid var(--border-subtle);
}

.keys__row:last-child {
  border-bottom: 0;
}

.keys__dot {
  grid-row: 1;
  grid-column: 1;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text-4);
}

.keys__dot--core {
  background: var(--accent);
}

.keys__dot--typing {
  background: var(--st-running-dot);
}

.keys__dot--genes {
  background: var(--st-fail-dot);
}

.keys__dot--summary {
  background: var(--st-ok-dot);
}

.keys__dot--meta {
  background: var(--st-cancel-dot);
}

.keys__name {
  grid-row: 1;
  grid-column: 2;
  overflow: hidden;
  color: var(--text-2);
  font-size: var(--fs-2xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.keys__label {
  grid-row: 2;
  grid-column: 2;
  color: var(--text-1);
  font-size: var(--fs-xs);
}

.keys__size {
  grid-row: 1;
  grid-column: 3;
  justify-self: end;
  color: var(--text-4);
  font-size: var(--fs-2xs);
}

.keys__hint {
  grid-row: 2;
  grid-column: 3;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  text-align: right;
}

/* ---------- 版本 ---------- */
.versions {
  display: grid;
  gap: var(--sp-4);
}

.versions__group {
  display: grid;
  gap: 6px;
}

.versions__title {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
}

.versions__grid {
  display: grid;
  grid-template-columns: minmax(110px, auto) minmax(0, 1fr);
  gap: 4px 14px;
  margin: 0;
  font-size: var(--fs-xs);
}

.versions__grid dt {
  overflow: hidden;
  color: var(--text-3);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.versions__grid dd {
  margin: 0;
  overflow: hidden;
  color: var(--text-2);
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ---------- 折叠卡片 ---------- */
.gom-fields :deep(.statuslist__row) {
  grid-template-columns: 100px minmax(0, 1fr);
}

.gom-details__summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 14px 22px;
  color: var(--text-2);
  font-size: var(--fs-sm);
  cursor: pointer;
  list-style: none;
}

.gom-details__summary::-webkit-details-marker {
  display: none;
}

.gom-details__label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.gom-details__chevron {
  color: var(--text-3);
  transition: transform var(--t-micro) var(--ease-out);
}

.gom-details[open] .gom-details__summary {
  border-bottom: 1px solid var(--border-subtle);
}

.gom-details[open] .gom-details__chevron {
  transform: rotate(90deg);
}

@media (max-width: 900px) {
  .stat-row {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 720px) {
  .gom-fields :deep(.statuslist__row) {
    grid-template-columns: 92px minmax(0, 1fr);
  }

  .gene-bar {
    grid-template-columns: 90px minmax(0, 1fr) 32px;
  }

  .steps__row {
    grid-template-columns: 8px 80px minmax(0, 1fr);
  }
}
</style>
