<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import Icon from '../components/Icon.vue'
import AssemblyQcPanel from '../components/AssemblyQcPanel.vue'
import LongId from '../components/LongId.vue'
import TaskProgressSteps from '../components/TaskProgressSteps.vue'
import { api } from '../api'
import { useTaskEvents } from '../composables/useTaskEvents'
import { useTheme } from '../composables/useTheme'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import type { AssemblyContigStats, GvixbLink, RunRow, SampleDetail } from '../types'
import SpeciesName from '../components/SpeciesName.vue'
import { appUrl, fmtTime, jsonText, shortId } from '../lib/format'
import { findRun } from '../lib/runs'

const MAX_GENE_CHIPS = 24

const route = useRoute()
const id = String(route.params.id)
const breadcrumbs = useBreadcrumbs()
const { hasPermission } = useAuth()
const taskEvents = useTaskEvents()
const canReadRuns = computed(() => hasPermission('data.read_all'))
const sampleGuard = useLatestRequest()
const runsGuard = useLatestRequest()
const data = ref<SampleDetail | null>(null)
const latestRun = ref<RunRow | null>(null)
const runsLoaded = ref(false)
const runsError = ref('')
const loading = ref(true)
const error = ref('')
const expandedGeneGroups = ref<Record<string, boolean>>({})

// 步级实时推送：运行中的分析还没有运行记录链接，经事件反查该样本所属任务；
// 面板只在确有条目时出现（无历史/未运行时不占位）。
const progressTaskId = computed(() => taskEvents.subjectIndex[id] ?? '')
const progressSteps = computed(() =>
  progressTaskId.value
    ? taskEvents.stepsFor(progressTaskId.value).filter((e) => e.subject === id)
    : [],
)
const progressRunning = computed(() => {
  const state = progressTaskId.value ? taskEvents.states[progressTaskId.value] : ''
  return !!state && !['succeeded', 'failed', 'cancelled'].includes(state)
})

const { resolved: resolvedTheme } = useTheme()
const activeTab = ref<'summary' | 'report'>('summary')
const reportUrl = computed(
  () =>
    appUrl(`/samples/${encodeURIComponent(id)}/report?theme=${resolvedTheme.value}`),
)
const embeddedReportUrl = computed(() => `${reportUrl.value}&embed=1`)
const reportDownload = computed(
  () => appUrl(`/samples/${encodeURIComponent(id)}/report?download=1`),
)

const digest = computed(() => data.value?.digest)
const genomeQcStatus = computed(() => {
  const s = digest.value?.qc_status
  if (s === 'green' || s === 'yellow' || s === 'red' || s === 'unchecked') return s
  return null
})
const genomeQcLabel = computed(() => {
  if (genomeQcStatus.value === 'green') return 'CheckM2 通过'
  if (genomeQcStatus.value === 'yellow') return 'CheckM2 风险'
  if (genomeQcStatus.value === 'red') return 'CheckM2 未通过'
  return ''
})
const genomeQcReasons = computed(() => digest.value?.qc_reasons ?? [])
const hasCheckm2Metrics = computed(
  () =>
    digest.value?.checkm2_completeness != null ||
    digest.value?.checkm2_contamination != null ||
    genomeQcStatus.value === 'red' ||
    genomeQcStatus.value === 'yellow' ||
    genomeQcStatus.value === 'green',
)
const speciesConflictLevel = computed(() => digest.value?.species_conflict_level ?? 'none')
const speciesTierResults = computed(() => digest.value?.species_tier_results ?? [])
const speciesAttempts = computed(() => digest.value?.species_attempts ?? [])
const speciesDbs = computed(() => digest.value?.species_dbs ?? [])
const showSpeciesEvidence = computed(
  () =>
    speciesTierResults.value.length >= 2 ||
    speciesConflictLevel.value !== 'none' ||
    speciesAttempts.value.length >= 2 ||
    speciesDbs.value.length > 0,
)
// v1.10.24：有 summary 即可进报告页——最终 HTML 缺失时路由按需重渲染，
// 只有 prelim summary 时路由按需生成 prelim 报告（此前按钮依赖 HTML 已存在，
// 被中断批次的样本（ECO/SAL 群）永远看不到按钮）。
const hasAnyReport = computed(() =>
  Boolean(
    digest.value?.has_report ||
    digest.value?.has_prelim_report ||
    digest.value?.prelim ||
    Object.keys(data.value?.steps ?? {}).length > 0,
  ),
)
const gvixbLinks = computed<GvixbLink[]>(() => {
  const items = data.value?.gvixb
  return Array.isArray(items) ? items : []
})
const annotation = computed(() => {
  const steps = data.value?.steps ?? {}
  const ann = steps.annotation
  return ann && typeof ann === 'object' ? (ann as Record<string, unknown>) : null
})
const quast = computed(() => {
  const value = data.value?.steps?.assembly_quast
  return typeof value === 'string' ? value : ''
})
const contigStats = computed<AssemblyContigStats | null>(() => {
  const value = data.value?.steps?.assembly_contig_stats
  return value && typeof value === 'object' ? (value as AssemblyContigStats) : null
})
const topGenes = computed(() => {
  const list = annotation.value?.top_genes
  return Array.isArray(list) ? list : []
})
const annotationRate = computed(() => {
  const raw = Number(annotation.value?.annotation_rate ?? 0)
  return (raw <= 1 ? raw * 100 : raw).toFixed(1)
})
const speciesText = computed(() => {
  const verdict = digest.value?.verdict
  return isNotApplicable(verdict) ? '' : String(verdict).replace(/_/g, ' ')
})
const stText = computed(() => {
  const value = digest.value?.st
  return isNotApplicable(value) ? '' : String(value)
})
const serovarText = computed(() => {
  const value = digest.value?.serovar
  return isNotApplicable(value) ? '' : String(value)
})
const serogroupText = computed(() => {
  const serotype = data.value?.steps?.serotype
  if (!serotype || typeof serotype !== 'object') return ''
  const value = (serotype as Record<string, unknown>).serogroup
  return isNotApplicable(value) ? '' : String(value)
})
const pathotypeText = computed(() => {
  const value = digest.value?.pathotype
  return isNotApplicable(value) ? '' : String(value)
})
const ipaHText = computed(() => {
  const value = digest.value?.ipaH
  return isNotApplicable(value) ? '' : String(value)
})
const decText = computed(() => {
  const parts: string[] = []
  if (pathotypeText.value) parts.push(pathotypeText.value)
  if (ipaHText.value) parts.push(`ipaH：${ipaHText.value}`)
  return parts.join(' · ')
})
const TYPING_LABELS: Record<string, string> = {
  sen_sero: '沙门菌血清型',
  shi_sero: '志贺菌血清型',
  eco_dec: 'DEC 致病型',
  ecoh: '大肠 O/H 血清型',
  vpa_ok: '副溶血弧菌 O/K 血清型',
  vpa_vf: '副溶血弧菌毒力',
  vpa_pai: '副溶血弧菌毒力岛',
  vch_oagc: '霍乱弧菌 O 抗原',
  vch_vf: '霍乱弧菌毒力',
  cje_penner: '弯曲菌 Penner 血清型',
  cam_vf: '弯曲菌毒力',
  lmo_sero: '李斯特菌血清群',
  kpn_ok: '肺炎克雷伯菌 O/K 位点',
  kox_ok: '产酸克雷伯菌 O/K 位点',
  aba_ok: '鲍曼不动杆菌 O/K 位点',
  kpsc_k: '肺炎克雷伯菌 K 位点',
  kpsc_o: '肺炎克雷伯菌 O 位点',
  kosc_k: '产酸克雷伯菌 K 位点',
  kosc_o: '产酸克雷伯菌 O 位点',
  ab_k: '鲍曼不动杆菌 K 位点',
  ab_o: '鲍曼不动杆菌 O 位点',
  pau_sero: '铜绿假单胞菌 O 血清群',
  spn_sero: '肺炎链球菌荚膜血清型',
  nme_sero: '脑膜炎奈瑟菌血清群',
  sag_sero: '无乳链球菌荚膜血清型',
  spy_emm: 'A 群链球菌 emm 分型',
  str_lancefield: '链球菌 Lancefield 血清群',
  sau_spa: '金黄色葡萄球菌 spa 分型',
  sau_ent: '金黄色葡萄球菌肠毒素',
  lpn_sero: '嗜肺军团菌血清群',
  lpn_vf: '嗜肺军团菌毒力',
  cdi_vf: '艰难梭菌毒素',
}

interface TypingPanelRow {
  name: string
  label: string
  status: string
  phenotype: string
  genes: string[]
  loci: number
}

const typingPanels = computed<TypingPanelRow[]>(() => {
  const typing = data.value?.steps?.gspec_typing
  if (!typing || typeof typing !== 'object') return []
  const databases = (typing as Record<string, unknown>).databases
  if (!databases || typeof databases !== 'object') return []
  const rows: TypingPanelRow[] = []
  for (const [name, raw] of Object.entries(databases as Record<string, unknown>)) {
    if (!raw || typeof raw !== 'object') continue
    const entry = raw as Record<string, unknown>
    const schemes = entry.schemes && typeof entry.schemes === 'object'
      ? Object.values(entry.schemes as Record<string, unknown>).map(String).filter(Boolean)
      : []
    const genes = Array.isArray(entry.genes) ? entry.genes.map(String).filter(Boolean) : []
    const rawLoci = Array.isArray(entry.loci) ? entry.loci : []
    const lociNames: string[] = []
    for (const item of rawLoci) {
      if (!item || typeof item !== 'object') continue
      const rec = item as Record<string, unknown>
      const token = String(rec.type ?? '').trim() || String(rec.locus ?? '').trim()
      if (token && !lociNames.includes(token)) lociNames.push(token)
    }
    const lociSummary = lociNames.length
      ? `${lociNames.slice(0, 6).join(', ')}${lociNames.length > 6 ? '…' : ''}`
      : ''
    const fallbackGene = name === 'sau_spa' ? genes[0] : ''
    const phenotype = String(entry.phenotype || schemes[0] || lociSummary || fallbackGene || '')
    rows.push({
      name,
      label: TYPING_LABELS[name] ?? name,
      status: String(entry.status ?? ''),
      phenotype,
      genes,
      loci: Number(entry.loci_count ?? rawLoci.length),
    })
  }
  return rows.sort((a, b) => a.label.localeCompare(b.label, 'zh-CN'))
})

const geneGroups = computed(() => {
  const row = digest.value
  if (!row) return []
  return [
    { key: 'card', label: '耐药基因 · CARD', genes: row.card_genes },
    { key: 'vfdb', label: '毒力基因 · VFDB', genes: row.vfdb_genes },
    { key: 'victors', label: '毒力基因 · Victors', genes: row.victors_genes ?? [] },
    { key: 'plasmid', label: '质粒 · PlasmidFinder', genes: row.plasmids },
  ]
})
const activeGeneGroups = computed(() => geneGroups.value.filter((group) => group.genes.length > 0))
const latestRunStartedAt = computed(() => {
  const value = latestRun.value?.started_at
  return typeof value === 'string' ? value : ''
})

function isNotApplicable(value: unknown): boolean {
  if (value === null || value === undefined) return true
  const text = String(value).trim()
  return text === '' || /^(n\/?a|none|null|-|unknown)$/i.test(text)
}

function runStrainIds(run: RunRow): string[] {
  const ids = run.strain_ids
  return Array.isArray(ids) ? ids.filter((value): value is string => typeof value === 'string') : []
}

function visibleGenes(key: string, genes: string[]): string[] {
  return expandedGeneGroups.value[key] ? genes : genes.slice(0, MAX_GENE_CHIPS)
}

function toggleGeneGroup(key: string) {
  expandedGeneGroups.value = {
    ...expandedGeneGroups.value,
    [key]: !expandedGeneGroups.value[key],
  }
}

async function loadLatestRun() {
  if (!canReadRuns.value) {
    latestRun.value = null
    runsLoaded.value = false
    runsError.value = ''
    return
  }
  const token = runsGuard.next()
  runsLoaded.value = false
  runsError.value = ''
  try {
    // 运行记录没有 strain 过滤参数：逐页扫描（按开始时间最新优先）直到命中。
    const found = await findRun(
      (run) => runStrainIds(run).includes(id),
      () => !runsGuard.isCurrent(token),
    )
    if (!runsGuard.isCurrent(token)) return
    latestRun.value = found
  } catch (err) {
    if (!runsGuard.isCurrent(token)) return
    latestRun.value = null
    runsError.value = err instanceof Error ? err.message : '加载关联运行记录失败'
  } finally {
    if (runsGuard.isCurrent(token)) runsLoaded.value = true
  }
}

async function load() {
  const token = sampleGuard.next()
  loading.value = true
  error.value = ''
  if (canReadRuns.value) void loadLatestRun()
  try {
    const sample = await api.getSample(id)
    if (!sampleGuard.isCurrent(token)) return
    data.value = sample
    if (route.query.tab === 'report' && hasAnyReport.value) {
      // 旧深链（?tab=report）继续可用：直接切到内嵌报告页签。
      activeTab.value = 'report'
    }
  } catch (err) {
    if (!sampleGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载样本详情失败'
  } finally {
    if (sampleGuard.isCurrent(token)) loading.value = false
  }
}

function openReport() {
  if (!hasAnyReport.value) return
  activeTab.value = 'report'
}

onMounted(() => {
  breadcrumbs.set([
    { label: '测序数据', to: '/samples' },
    { label: id },
  ])
  void load()
  void taskEvents.ensureStream()
  void taskEvents.backfillSample(id)
})

onBeforeUnmount(() => {
  sampleGuard.invalidate()
  runsGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="masthead-back">
          <RouterLink to="/samples" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回测序数据
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="activity" :size="14" /></span>
          证据链
        </div>
        <h1 class="pagehead__title">{{ id }}</h1>
        <div class="masthead-meta">
          <LongId :value="id" :head="16" :tail="8" label="样本 ID" />
          <span v-if="progressRunning" class="badge badge--running">
            <span class="badge__dot" />
            分析进行中
          </span>
          <span v-else-if="digest?.has_report" class="badge badge--succeeded">
            <span class="badge__dot" />
            报告就绪
          </span>
          <span v-else-if="digest?.prelim || digest?.has_prelim_report" class="badge badge--awaiting_approval">
            <span class="badge__dot" />
            初版摘要
          </span>
          <span
            v-if="genomeQcStatus && genomeQcStatus !== 'unchecked'"
            class="badge"
            :class="`badge--qc-${genomeQcStatus}`"
            :title="genomeQcReasons.join('；') || genomeQcLabel"
          >
            <span class="badge__dot" />
            {{ genomeQcLabel }}
          </span>
          <span
            v-if="speciesConflictLevel === 'hard_conflict'"
            class="badge badge--qc-red"
            :title="digest?.species_conflict_summary || '多档位物种鉴定存在跨种硬冲突'"
          >
            <span class="badge__dot" />
            多法物种冲突
          </span>
          <span
            v-else-if="speciesConflictLevel === 'complex'"
            class="badge badge--qc-yellow"
            :title="digest?.species_conflict_summary || digest?.species_ambiguity_reason || '近缘复合群歧义'"
          >
            <span class="badge__dot" />
            近缘复合群歧义
          </span>
          <span v-if="speciesText" class="masthead-meta__species">
            <SpeciesName :value="speciesText" />
          </span>
        </div>
        <p class="pagehead__sub">分析结果详情、耐药/毒力基因、注释摘要与完整 HTML 报告。</p>
      </div>
      <div class="pagehead__actions">
        <button v-if="hasAnyReport" class="btn btn--primary" type="button" @click="openReport">
          <Icon name="file-text" />
          查看报告
        </button>
        <a v-if="digest?.has_report" class="btn btn--ghost" :href="reportDownload">
          <Icon name="arrow-right" />
          下载报告
        </a>
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <div
      v-if="genomeQcStatus === 'red'"
      class="qc-banner qc-banner--red"
      role="alert"
    >
      <Icon name="alert-triangle" :size="18" />
      <div class="qc-banner__body">
        <div class="qc-banner__title">
          CheckM2 质控未通过（红色）—— 该基因组已禁止纳入后续分型、耐药、溯源、注释、基线与研究队列分析
        </div>
        <div class="qc-banner__meta mono">
          <template v-if="digest?.checkm2_completeness != null">
            完整度 {{ digest.checkm2_completeness.toFixed(2) }}%
          </template>
          <template v-if="digest?.checkm2_contamination != null">
            · 污染度 {{ digest.checkm2_contamination.toFixed(2) }}%
          </template>
        </div>
        <ul v-if="genomeQcReasons.length" class="qc-banner__list">
          <li v-for="(reason, idx) in genomeQcReasons" :key="idx">{{ reason }}</li>
        </ul>
      </div>
    </div>
    <div
      v-else-if="genomeQcStatus === 'yellow'"
      class="qc-banner qc-banner--yellow"
      role="status"
    >
      <Icon name="alert-triangle" :size="18" />
      <div class="qc-banner__body">
        <div class="qc-banner__title">
          CheckM2 质控提示存在风险（黄色）—— 完整度偏低或存在潜在少量外源污染，建议人工复核
        </div>
        <div class="qc-banner__meta mono">
          <template v-if="digest?.checkm2_completeness != null">
            完整度 {{ digest.checkm2_completeness.toFixed(2) }}%
          </template>
          <template v-if="digest?.checkm2_contamination != null">
            · 污染度 {{ digest.checkm2_contamination.toFixed(2) }}%
          </template>
        </div>
        <ul v-if="genomeQcReasons.length" class="qc-banner__list">
          <li v-for="(reason, idx) in genomeQcReasons" :key="idx">{{ reason }}</li>
        </ul>
      </div>
    </div>

    <div
      v-if="speciesConflictLevel === 'hard_conflict'"
      class="qc-banner qc-banner--red"
      role="alert"
    >
      <Icon name="alert-triangle" :size="18" />
      <div class="qc-banner__body">
        <div class="qc-banner__title">
          多档位物种鉴定存在跨种硬冲突 —— 已自动阻断 SKA2 SNV 溯源比对与基线发布，请人工复核
        </div>
        <div v-if="digest?.species_conflict_summary" class="qc-banner__meta">
          {{ digest.species_conflict_summary }}
        </div>
      </div>
    </div>
    <div
      v-else-if="speciesConflictLevel === 'complex'"
      class="qc-banner qc-banner--yellow"
      role="status"
    >
      <Icon name="info" :size="18" />
      <div class="qc-banner__body">
        <div class="qc-banner__title">
          近缘复合群歧义提示 —— 已按复合群放行供下游分型（如 ipaH / 血清型）进一步确证
        </div>
        <div v-if="digest?.species_conflict_summary || digest?.species_ambiguity_reason" class="qc-banner__meta">
          {{ digest?.species_conflict_summary || digest?.species_ambiguity_reason }}
        </div>
      </div>
    </div>

    <section v-if="progressSteps.length && progressTaskId" class="card" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title">
          <Icon name="activity" /> {{ progressRunning ? '分析进行中' : '分析步骤' }}
        </h2>
        <RouterLink class="card__hint link-cell" :to="`/tasks/${encodeURIComponent(progressTaskId)}`">
          任务 {{ shortId(progressTaskId, 10) }}
        </RouterLink>
      </div>
      <div class="card__body">
        <TaskProgressSteps :task-id="progressTaskId" :subject="id" />
      </div>
    </section>

    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 220px" /></div>

    <template v-else-if="digest">
      <div class="viewtabs" role="tablist" aria-label="样本视图">
        <button
          type="button"
          class="viewtabs__tab"
          role="tab"
          :aria-selected="activeTab === 'summary'"
          :class="{ 'is-active': activeTab === 'summary' }"
          @click="activeTab = 'summary'"
        >
          结果详情
        </button>
        <button
          type="button"
          class="viewtabs__tab"
          role="tab"
          :aria-selected="activeTab === 'report'"
          :class="{ 'is-active': activeTab === 'report' }"
          :disabled="!hasAnyReport"
          @click="activeTab = 'report'"
        >
          完整报告
        </button>
        <span class="filter-spacer" />
        <template v-if="activeTab === 'report'">
          <a class="btn btn--ghost btn--sm" :href="reportUrl" target="_blank" rel="noopener">
            <Icon name="arrow-right" />
            新标签打开
          </a>
          <a v-if="digest?.has_report" class="btn btn--ghost btn--sm" :href="reportDownload">
            下载 HTML
          </a>
        </template>
      </div>

      <section v-if="activeTab === 'report'" class="card report-embed">
        <iframe
          :src="embeddedReportUrl"
          class="report-embed__frame"
          title="分析报告"
          referrerpolicy="no-referrer"
          loading="eager"
        />
      </section>

      <div v-show="activeTab === 'summary'" class="article-grid">
        <div class="stack">
          <div class="kpi-grid sample-kpis" aria-label="关键指标">
            <div class="kpi sample-kpi">
              <div class="kpi__label">MLST ST</div>
              <div class="kpi__value sample-kpi__value">{{ stText || '未分型' }}</div>
              <div class="kpi__foot">{{ serovarText || serogroupText || '多位点分型' }}</div>
            </div>
            <div class="kpi sample-kpi">
              <div class="kpi__label">耐药基因</div>
              <div class="kpi__value sample-kpi__value">{{ digest.n_card }}</div>
              <div class="kpi__foot">CARD<template v-if="digest.n_amr && digest.n_amr !== digest.n_card"> · 全部 {{ digest.n_amr }}</template></div>
            </div>
            <div class="kpi sample-kpi">
              <div class="kpi__label">毒力基因</div>
              <div class="kpi__value sample-kpi__value">{{ digest.n_virulence ?? digest.n_vfdb }}</div>
              <div class="kpi__foot">VFDB + Victors</div>
            </div>
            <div class="kpi sample-kpi">
              <div class="kpi__label">质粒</div>
              <div class="kpi__value sample-kpi__value">{{ digest.n_plasmid }}</div>
              <div class="kpi__foot">PlasmidFinder</div>
            </div>
          </div>

          <section v-if="showSpeciesEvidence" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="shield" /> 物种鉴定多档位依据（gside）</h2>
              <span v-if="digest.species_agreement" class="card__hint mono">
                一致度 {{ digest.species_agreement }}
              </span>
            </div>
            <div class="card__body">
              <div class="species-ev-meta">
                <span v-if="digest.species_mode" class="species-ev-pill">
                  模式 <code class="mono">{{ digest.species_mode }}</code>
                </span>
                <span v-if="digest.species_basis?.length" class="species-ev-pill">
                  仲裁采用 <code class="mono">{{ digest.species_basis.join('+') }}</code>
                </span>
                <span v-if="digest.species_scope" class="species-ev-pill">
                  范围 <code class="mono">{{ digest.species_scope }}</code>
                </span>
                <span v-if="digest.species_escalated" class="species-ev-pill">
                  已触发自动升档
                </span>
                <span v-if="speciesDbs.length" class="species-ev-pill">
                  指定库 <code class="mono">{{ speciesDbs.join(', ') }}</code>
                </span>
              </div>

              <div v-if="speciesTierResults.length" class="table-wrap" style="margin-top: 12px">
                <table class="table">
                  <thead>
                    <tr>
                      <th scope="col">档位</th>
                      <th scope="col">状态</th>
                      <th scope="col">物种判定</th>
                      <th scope="col">置信度</th>
                      <th scope="col">数据库</th>
                      <th scope="col">关键指标 / 诊断</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in speciesTierResults" :key="row.tier">
                      <td data-label="档位" class="mono">{{ row.tier }}</td>
                      <td data-label="状态">
                        <span
                          class="badge"
                          :class="
                            row.status === 'ok'
                              ? 'badge--succeeded'
                              : row.status === 'error'
                                ? 'badge--failed'
                                : 'badge--paused'
                          "
                        >
                          {{ row.status === 'ok' ? '已识别' : row.status === 'error' ? '错误' : '未定种' }}
                        </span>
                      </td>
                      <td data-label="物种判定">
                        <SpeciesName v-if="row.species" :value="row.species.replace(/_/g, ' ')" />
                        <span v-else class="muted">Unknown</span>
                      </td>
                      <td data-label="置信度" class="mono">{{ row.confidence || '—' }}</td>
                      <td data-label="数据库" class="mono">{{ row.database || '—' }}</td>
                      <td data-label="关键指标 / 诊断" class="muted">{{ row.error || row.metric || '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div v-if="speciesAttempts.length >= 2" class="species-ev-attempts">
                <div class="kv__k" style="margin-bottom: 6px">自动升档轨迹</div>
                <div class="inline-actions">
                  <span
                    v-for="(att, idx) in speciesAttempts"
                    :key="`${att.mode}-${idx}`"
                    class="species-ev-pill mono"
                  >
                    {{ idx + 1 }}. {{ att.mode || '—' }} → {{ att.species || (att.error ? '失败' : 'Unknown') }}
                  </span>
                </div>
              </div>
            </div>
          </section>

          <section v-if="typingPanels.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="dna" /> 分型与毒素</h2>
              <span class="card__hint">{{ typingPanels.length }} 个面板</span>
            </div>
            <div class="card__body">
              <dl class="statuslist typing-list">
                <div v-for="row in typingPanels" :key="row.name" class="statuslist__row">
                  <dt>{{ row.label }} <span class="mono muted">{{ row.name }}</span></dt>
                  <dd>
                    <span v-if="row.phenotype">{{ row.phenotype }}</span>
                    <span v-else-if="row.loci">检出 {{ row.loci }} 个位点</span>
                    <span v-else-if="row.genes.length" class="mono">
                      {{ row.genes.slice(0, 8).join(', ') }}{{ row.genes.length > 8 ? '…' : '' }}
                    </span>
                    <span v-else class="muted">{{ row.status || '无结果' }}</span>
                  </dd>
                </div>
              </dl>
            </div>
          </section>

          <section v-if="activeGeneGroups.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="dna" /> 检出基因</h2>
              <span class="card__hint">{{ activeGeneGroups.length }} 组</span>
            </div>
            <div class="card__body">
              <div v-for="group in activeGeneGroups" :key="group.key" class="gene-group">
                <div class="gene-group__head">
                  <span class="kv__k">{{ group.label }}（{{ group.genes.length }}）</span>
                  <button
                    v-if="group.genes.length > MAX_GENE_CHIPS"
                    class="btn btn--ghost btn--sm"
                    type="button"
                    @click="toggleGeneGroup(group.key)"
                  >
                    {{ expandedGeneGroups[group.key] ? '收起' : `显示全部 (${group.genes.length})` }}
                  </button>
                </div>
                <div class="inline-actions gene-chips">
                  <code v-for="gene in visibleGenes(group.key, group.genes)" :key="`${group.key}-${gene}`">{{ gene }}</code>
                </div>
              </div>
            </div>
          </section>

          <section v-if="annotation" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="dna" /> 基因组注释</h2>
              <span class="card__hint">{{ annotation.status ?? '—' }}</span>
            </div>
            <div class="card__body">
              <dl class="meta-grid">
                <div class="meta-item"><dt>CDS 总数</dt><dd class="mono">{{ annotation.total_CDS ?? '—' }}</dd></div>
                <div class="meta-item"><dt>已注释 CDS</dt><dd class="mono">{{ annotation.annotated_CDS ?? '—' }}</dd></div>
                <div class="meta-item">
                  <dt>注释率</dt>
                  <dd class="mono">{{ annotationRate }}%</dd>
                </div>
                <div class="meta-item">
                  <dt>eggNOG 已注释</dt>
                  <dd class="mono">{{ (annotation.eggnog as Record<string, unknown>)?.annotated ?? '—' }}</dd>
                </div>
              </dl>
              <div v-if="topGenes.length" class="top-genes">
                <div class="kv__k" style="margin-bottom: 8px">重点基因</div>
                <div class="table-wrap">
                  <table class="table">
                    <thead><tr><th scope="col">基因</th><th scope="col">产物</th><th scope="col">来源</th></tr></thead>
                    <tbody>
                      <tr v-for="gene in topGenes" :key="String((gene as Record<string, unknown>).gene)">
                        <td data-label="基因"><code>{{ (gene as Record<string, unknown>).gene }}</code></td>
                        <td data-label="产物">{{ (gene as Record<string, unknown>).product }}</td>
                        <td data-label="来源" class="muted">{{ (gene as Record<string, unknown>).source }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          </section>

          <AssemblyQcPanel :stats="contigStats" :quast-text="quast" />

          <details class="card dev-details">
            <summary class="dev-details__summary">
              <span class="dev-details__label">
                <Icon name="chevron-right" class="dev-details__chevron" :size="14" />
                开发者数据（原始 summary JSON）
              </span>
              <span class="card__hint">默认折叠</span>
            </summary>
            <div class="card__body">
              <pre class="code-block">{{ jsonText(data?.summary) }}</pre>
            </div>
          </details>
        </div>

        <aside class="article-aside" aria-label="样本概要与溯源">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="file-text" /> 结果概要</h2>
            </div>
            <div class="card__body">
              <dl class="statuslist summary-list">
                <div class="statuslist__row">
                  <dt>物种判定</dt>
                  <dd>
                    <SpeciesName v-if="speciesText" :value="speciesText" />
                    <span v-else class="muted">不适用</span>
                  </dd>
                </div>
                <div class="statuslist__row"><dt>MLST ST</dt><dd class="mono">{{ stText || '未分型' }}</dd></div>
                <div v-if="serovarText" class="statuslist__row"><dt>血清型</dt><dd>{{ serovarText }}</dd></div>
                <div v-if="serogroupText" class="statuslist__row"><dt>血清群</dt><dd>{{ serogroupText }}</dd></div>
                <div v-if="decText" class="statuslist__row"><dt>DEC 判定</dt><dd>{{ decText }}</dd></div>
                <div class="statuslist__row"><dt>耐药基因（CARD）</dt><dd class="mono">{{ digest.n_card }}</dd></div>
                <div v-if="digest.n_amr && digest.n_amr !== digest.n_card" class="statuslist__row">
                  <dt>耐药基因（全部面板）</dt><dd class="mono">{{ digest.n_amr }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>毒力基因（VFDB + Victors）</dt>
                  <dd class="mono">{{ digest.n_virulence ?? digest.n_vfdb }}</dd>
                </div>
                <div class="statuslist__row"><dt>质粒（PlasmidFinder）</dt><dd class="mono">{{ digest.n_plasmid }}</dd></div>
              </dl>
            </div>
          </section>

          <section v-if="hasCheckm2Metrics" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="shield" /> CheckM2 基因组质控</h2>
              <span
                v-if="genomeQcStatus && genomeQcStatus !== 'unchecked'"
                class="badge"
                :class="`badge--qc-${genomeQcStatus}`"
              >
                <span class="badge__dot" />
                {{ genomeQcStatus === 'green' ? '通过' : genomeQcStatus === 'yellow' ? '风险' : '未通过' }}
              </span>
            </div>
            <div class="card__body">
              <dl class="statuslist summary-list">
                <div class="statuslist__row">
                  <dt>完整度</dt>
                  <dd class="mono">
                    {{ digest?.checkm2_completeness != null ? `${digest.checkm2_completeness.toFixed(2)}%` : '—' }}
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>污染度</dt>
                  <dd class="mono">
                    {{ digest?.checkm2_contamination != null ? `${digest.checkm2_contamination.toFixed(2)}%` : '—' }}
                  </dd>
                </div>
                <div v-if="digest?.qc_blocked" class="statuslist__row">
                  <dt>下游策略</dt>
                  <dd>已阻断后续分析</dd>
                </div>
              </dl>
            </div>
          </section>

          <section v-if="runsLoaded || runsError || latestRun?.task_id || gvixbLinks.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="link" /> 溯源与可视化</h2>
            </div>
            <div class="card__body">
              <dl class="statuslist summary-list">
                <div v-if="runsLoaded || runsError" class="statuslist__row">
                  <dt>最近运行</dt>
                  <dd v-if="runsError" class="form-error" role="alert">
                    加载失败：{{ runsError }}
                    <button class="btn btn--ghost btn--sm" type="button" @click="loadLatestRun"><Icon name="refresh-cw" :size="14" />重试</button>
                  </dd>
                  <dd v-else-if="latestRun">
                    <RouterLink
                      class="link-cell"
                      :to="`/runs/${encodeURIComponent(latestRun.run_id)}`"
                      :title="latestRun.run_id"
                    >
                      {{ shortId(latestRun.run_id, 18) }}
                    </RouterLink>
                    <span v-if="latestRunStartedAt" class="muted"> · {{ fmtTime(latestRunStartedAt) }}</span>
                  </dd>
                  <dd v-else class="muted">未找到关联运行记录</dd>
                </div>
                <div v-if="latestRun?.task_id" class="statuslist__row">
                  <dt>关联任务</dt>
                  <dd>
                    <RouterLink
                      class="link-cell"
                      :to="`/tasks/${encodeURIComponent(latestRun.task_id)}`"
                      :title="latestRun.task_id"
                    >
                      {{ shortId(latestRun.task_id, 18) }}
                    </RouterLink>
                  </dd>
                </div>
                <div v-if="gvixbLinks.length" class="statuslist__row">
                  <dt>3D 可视化</dt>
                  <dd class="aside-links">
                    <a
                      v-for="view in gvixbLinks"
                      :key="view.id"
                      class="link-cell"
                      :href="appUrl(view.url)"
                    >
                      {{ view.label.replace('使用 gvixb ', '') }}
                    </a>
                  </dd>
                </div>
              </dl>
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

.masthead-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  margin-top: 10px;
}

.masthead-meta__species {
  color: var(--text-2);
  font-family: var(--font-display);
  font-size: var(--fs-md);
  font-style: italic;
}

.viewtabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 16px;
  margin-bottom: var(--sp-5);
  border-bottom: 1px solid var(--border);
}

.viewtabs__tab {
  padding: 10px 2px;
  border: 0;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  background: none;
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-sm);
  font-weight: 560;
  cursor: pointer;
  transition:
    color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out);
}

.viewtabs__tab:hover:not(:disabled),
.viewtabs__tab.is-active {
  color: var(--text-1);
}

.viewtabs__tab.is-active {
  border-bottom-color: var(--accent);
}

.viewtabs__tab:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.report-embed {
  padding: 0;
  overflow: hidden;
}

.report-embed__frame {
  display: block;
  width: 100%;
  height: calc(100vh - 220px);
  min-height: 640px;
  border: 0;
  background: transparent;
}

.sample-kpis {
  margin-bottom: 0;
}

.sample-kpi {
  padding: 14px 16px;
}

.sample-kpi__value {
  font-size: clamp(22px, 2.2vw, 30px);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.summary-list :deep(.statuslist__row) {
  grid-template-columns: 124px minmax(0, 1fr);
}

.typing-list :deep(.statuslist__row) {
  grid-template-columns: 196px minmax(0, 1fr);
}

.aside-links {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
}

.gene-group + .gene-group {
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px solid var(--border-subtle);
}

.gene-group__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}

.gene-chips code {
  padding: 2px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--surface-faint);
  color: var(--text-1);
  font-size: var(--fs-xs);
}

.top-genes {
  margin-top: 18px;
  padding-top: 16px;
  border-top: 1px solid var(--border-subtle);
}

.species-ev-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.species-ev-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border: 1px solid var(--border-subtle);
  background: var(--surface-faint);
  color: var(--text-2);
  font-size: var(--fs-xs);
}

.species-ev-attempts {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--border-subtle);
}

.dev-details {
  margin-top: 0;
}

.dev-details__summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 16px var(--sp-5);
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 520;
  cursor: pointer;
  list-style: none;
}

.dev-details__summary::-webkit-details-marker {
  display: none;
}

.dev-details__label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.dev-details__chevron {
  color: var(--text-3);
  transition: transform var(--t-micro) var(--ease-out);
}

.dev-details[open] .dev-details__summary {
  border-bottom: 1px solid var(--border-subtle);
}

.dev-details[open] .dev-details__chevron {
  transform: rotate(90deg);
}

@media (max-width: 720px) {
  .summary-list :deep(.statuslist__row),
  .typing-list :deep(.statuslist__row) {
    grid-template-columns: 112px minmax(0, 1fr);
  }
}
</style>
