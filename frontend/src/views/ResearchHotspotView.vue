<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import Pager from '../components/Pager.vue'
import { api } from '../api'
import type {
  ResearchClaim,
  ResearchHotspotDetail,
  ResearchHotspotMatch,
  ResearchHotspotMining,
  ResearchHotspotReport,
  ResearchQueryPreview,
  ResearchQueryer,
  ResearchStudy,
} from '../types'
import { fmtTime, shortId } from '../lib/format'
import { EVIDENCE_LEVEL_OPTIONS } from '../lib/research'
import { useToast } from '../composables/useToast'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const router = useRouter()
const toast = useToast()
const hotspotId = String(route.params.id)
const { hasPermission } = useAuth()
const canManage = computed(() => hasPermission('research.hotspot_manage'))
const canMine = computed(() => hasPermission('research.mine'))
const detail = ref<ResearchHotspotDetail | null>(null)
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const matchQueryer = ref('')
const unseenOnly = ref(false)
const matchFiltersOpen = ref(false)
const matches = ref<ResearchHotspotMatch[]>([])
const matchTotal = ref(0)
const matchOffset = ref(0)
const matchLimit = ref(50)
const matchesLoading = ref(false)
const matchesError = ref('')
const confirmState = ref<{
  title: string
  message: string
  confirmLabel: string
  danger: boolean
  run: () => Promise<void>
} | null>(null)
const confirmBusy = ref(false)
const confirmError = ref('')

function askConfirm(
  title: string,
  message: string,
  confirmLabel: string,
  run: () => Promise<void>,
  danger = true,
) {
  confirmError.value = ''
  confirmState.value = { title, message, confirmLabel, danger, run }
}

function cancelConfirm() {
  if (confirmBusy.value) return
  confirmState.value = null
  confirmError.value = ''
}

async function runConfirm() {
  const state = confirmState.value
  if (!state || confirmBusy.value) return
  confirmBusy.value = true
  confirmError.value = ''
  try {
    await state.run()
    confirmState.value = null
  } catch (err) {
    confirmError.value = err instanceof Error ? err.message : '操作失败'
  } finally {
    confirmBusy.value = false
  }
}

const queryerForm = ref({
  name: '',
  mode: 'structured' as 'structured' | 'natural',
  dslText:
    '{\n  "all": [\n    {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}\n  ]\n}',
  question: '',
})
const preview = ref<ResearchQueryPreview | null>(null)
const explanation = ref('')
const warnings = ref<string[]>([])

const hotspot = computed(() => detail.value?.hotspot ?? null)
const queryers = computed(() => detail.value?.queryers ?? [])

async function fetchMatches(offset: number) {
  return api.listResearchHotspotMatches(hotspotId, {
    queryer_id: matchQueryer.value || undefined,
    unseen_only: unseenOnly.value,
    limit: matchLimit.value,
    offset,
  })
}

const detailGuard = useLatestRequest()
const matchesGuard = useLatestRequest()
const miningGuard = useLatestRequest()
const reportsGuard = useLatestRequest()
const previewGuard = useLatestRequest()
let unmounted = false

onBeforeUnmount(() => {
  unmounted = true
  detailGuard.invalidate()
  matchesGuard.invalidate()
  miningGuard.invalidate()
  reportsGuard.invalidate()
  previewGuard.invalidate()
})

async function loadMatches() {
  if (unmounted) return
  const token = matchesGuard.next()
  matchesLoading.value = true
  matchesError.value = ''
  try {
    let page = await fetchMatches(matchOffset.value)
    if (unmounted || !matchesGuard.isCurrent(token)) return
    if (page.total > 0 && matchOffset.value >= page.total) {
      matchOffset.value =
        Math.max(0, Math.floor((page.total - 1) / matchLimit.value) * matchLimit.value)
      page = await fetchMatches(matchOffset.value)
      if (unmounted || !matchesGuard.isCurrent(token)) return
    } else if (page.total === 0 && matchOffset.value !== 0) {
      matchOffset.value = 0
    }
    matches.value = page.items
    matchTotal.value = page.total
  } catch (err) {
    if (unmounted || !matchesGuard.isCurrent(token)) return
    matches.value = []
    matchTotal.value = 0
    matchesError.value = err instanceof Error ? err.message : '加载命中失败'
  } finally {
    if (!unmounted && matchesGuard.isCurrent(token)) matchesLoading.value = false
  }
}

function changeMatchPage(value: number) {
  matchOffset.value = value
  void loadMatches()
}

function changeMatchLimit(value: number) {
  matchLimit.value = value
  matchOffset.value = 0
  void loadMatches()
}

watch([matchQueryer, unseenOnly], () => {
  matchOffset.value = 0
  void loadMatches()
})

function parseDsl(): Record<string, unknown> {
  let parsed: unknown
  try {
    parsed = JSON.parse(queryerForm.value.dslText)
  } catch {
    throw new Error('查询 DSL 不是合法 JSON')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('查询 DSL 必须是 JSON 对象')
  }
  return parsed as Record<string, unknown>
}

function dslSummary(queryer: ResearchQueryer): string {
  const all = Array.isArray(queryer.dsl.all) ? queryer.dsl.all : []
  return all
    .map((item) => {
      const row = item as { field?: string; op?: string; value?: unknown }
      return `${row.field ?? '?'} ${row.op ?? '?'} ${JSON.stringify(row.value ?? null)}`
    })
    .join(' · ')
}

async function load() {
  if (unmounted) return
  const token = detailGuard.next()
  loading.value = true
  error.value = ''
  try {
    const loaded = await api.getResearchHotspot(hotspotId)
    if (unmounted || !detailGuard.isCurrent(token)) return
    detail.value = loaded
  } catch (err) {
    if (unmounted || !detailGuard.isCurrent(token)) return
    detail.value = null
    error.value = err instanceof Error ? err.message : '加载研究热点失败'
    loading.value = false
    // 详情 404/失败时不请求依赖详情存在的接口，避免继续渲染空热点页。
    return
  }
  loading.value = false
  if (unmounted || !detailGuard.isCurrent(token)) return
  await Promise.allSettled([loadMatches(), loadMining(), loadReports()])
}

async function previewQuery() {
  if (unmounted) return
  const token = previewGuard.next()
  busy.value = true
  error.value = ''
  try {
    const res = await api.previewResearchQuery(parseDsl())
    if (unmounted || !previewGuard.isCurrent(token)) return
    preview.value = res
  } catch (err) {
    if (unmounted || !previewGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '预览失败'
  } finally {
    if (!unmounted && previewGuard.isCurrent(token)) busy.value = false
  }
}

async function translate() {
  if (unmounted || !queryerForm.value.question.trim()) return
  const token = previewGuard.next()
  busy.value = true
  error.value = ''
  warnings.value = []
  explanation.value = ''
  try {
    const result = await api.translateResearchQuery(queryerForm.value.question.trim())
    if (unmounted || !previewGuard.isCurrent(token)) return
    queryerForm.value.dslText = JSON.stringify(result.dsl, null, 2)
    explanation.value = result.explanation
    warnings.value = result.warnings
    const nextPreview = await api.previewResearchQuery(result.dsl)
    if (unmounted || !previewGuard.isCurrent(token)) return
    preview.value = nextPreview
  } catch (err) {
    if (unmounted || !previewGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : 'AI 解析失败，请改用结构化编辑器'
  } finally {
    if (!unmounted && previewGuard.isCurrent(token)) busy.value = false
  }
}

async function createQueryer() {
  busy.value = true
  error.value = ''
  try {
    await api.createResearchQueryer(hotspotId, {
      name: queryerForm.value.name.trim(),
      dsl: parseDsl(),
    })
    toast.ok('查询器已创建，并完成历史数据回填')
    queryerForm.value = { ...queryerForm.value, name: '', question: '' }
    preview.value = null
    explanation.value = ''
    warnings.value = []
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '创建查询器失败'
  } finally {
    busy.value = false
  }
}

async function scanQueryer(queryer: ResearchQueryer) {
  busy.value = true
  error.value = ''
  try {
    const result = await api.scanResearchQueryer(queryer.queryer_id)
    toast.ok(`已扫描 ${result.scanned} 条，新增命中 ${result.new_matches} 条`)
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '扫描失败'
  } finally {
    busy.value = false
  }
}

async function toggleQueryer(queryer: ResearchQueryer) {
  busy.value = true
  try {
    await api.updateResearchQueryer(queryer.queryer_id, { active: !queryer.active })
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '更新查询器失败'
  } finally {
    busy.value = false
  }
}

function deleteQueryer(queryer: ResearchQueryer) {
  if (!canManage.value) return
  askConfirm(
    '删除查询器？',
    `删除查询器「${queryer.name || queryer.queryer_id}」及其命中记录？该操作不可撤销。`,
    '删除查询器',
    async () => {
      busy.value = true
      try {
        await api.deleteResearchQueryer(queryer.queryer_id)
        await load()
      } finally {
        busy.value = false
      }
    },
  )
}

async function scanHotspot() {
  busy.value = true
  error.value = ''
  try {
    const result = await api.scanResearchHotspot(hotspotId)
    toast.ok(`重新扫描完成，新增命中 ${result.new_matches} 条`)
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '扫描热点失败'
  } finally {
    busy.value = false
  }
}

async function markSeen() {
  busy.value = true
  try {
    const result = await api.markResearchHotspotSeen(hotspotId)
    toast.ok(`已标记 ${result.updated} 条为已读`)
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '标记已读失败'
  } finally {
    busy.value = false
  }
}

function dismiss(match: ResearchHotspotMatch) {
  if (!canManage.value) return
  askConfirm(
    '忽略该命中？',
    `忽略命中 ${match.subject_id} 后，该条匹配会从默认列表隐藏（全局生效）。`,
    '忽略命中',
    async () => {
      busy.value = true
      try {
        await api.dismissResearchMatch(match.match_id)
        await load()
      } finally {
        busy.value = false
      }
    },
  )
}

function promote() {
  if (!canMine.value) return
  askConfirm(
    '提升为 Study + Cohort？',
    '会把当前命中集创建为新的 Study 与 Cohort（如适用还会生成计划草案）。',
    '提升为 Study',
    async () => {
      busy.value = true
      try {
        const result = await api.promoteResearchHotspot(hotspotId, {})
        if (unmounted) return
        toast.ok(
          result.plan
            ? `已创建 Study、Cohort 与计划草案（${result.members} 个成员）`
            : `已创建 Study 与 Cohort（${result.members} 个成员）`,
        )
        await router.push(`/research/studies/${encodeURIComponent(result.study.study_id)}`)
      } finally {
        if (!unmounted) busy.value = false
      }
    },
    false,
  )
}

function fmtExp(value: number | null | undefined, fallback = '—'): string {
  return typeof value === 'number' && Number.isFinite(value) ? value.toExponential(2) : fallback
}

function summaryOf(match: ResearchHotspotMatch): Record<string, unknown> {
  return (match.evidence?.summary as Record<string, unknown>) ?? {}
}

const mining = ref<ResearchHotspotMining | null>(null)
const miningBusy = ref(false)
const miningError = ref('')
const miningBackground = ref<'all' | 'same_species'>('all')
const reports = ref<ResearchHotspotReport[]>([])
const reportUrl = ref('')
const reportBusy = ref(false)
const reportError = ref('')
const claimOpen = ref(false)
const claimBusy = ref(false)
const claimError = ref('')
const studies = ref<ResearchStudy[]>([])
const claimForm = ref({
  study_id: '',
  claim_type: 'observation',
  evidence_level: 'E0',
  wording: '',
  report_id: '',
})

async function loadMining() {
  if (unmounted) return
  const token = miningGuard.next()
  miningBusy.value = true
  miningError.value = ''
  try {
    const res = await api.researchHotspotMining(hotspotId, {
      background: miningBackground.value,
    })
    if (unmounted || !miningGuard.isCurrent(token)) return
    mining.value = res
  } catch (err) {
    if (unmounted || !miningGuard.isCurrent(token)) return
    miningError.value = err instanceof Error ? err.message : '加载挖掘概览失败'
  } finally {
    if (!unmounted && miningGuard.isCurrent(token)) miningBusy.value = false
  }
}

async function loadReports() {
  if (unmounted) return
  const token = reportsGuard.next()
  try {
    const items = await api.listResearchHotspotReports(hotspotId, 5)
    if (unmounted || !reportsGuard.isCurrent(token)) return
    reports.value = items
  } catch {
    if (unmounted || !reportsGuard.isCurrent(token)) return
    reports.value = []
  }
}

async function openClaim() {
  claimOpen.value = true
  claimError.value = ''
  if (!studies.value.length) {
    try {
      studies.value = await api.listResearchStudies(100)
    } catch {
      studies.value = []
    }
  }
  const promotionStudy = detail.value?.promotion?.study_id || ''
  claimForm.value.study_id = promotionStudy || studies.value[0]?.study_id || ''
  const topGene =
    mining.value?.genes.enrichment[0]?.gene ||
    mining.value?.genes.distribution[0]?.name ||
    '耐药基因'
  const n =
    mining.value?.n_unique_strains ??
    detail.value?.hotspot.match_count ??
    matchTotal.value
  claimForm.value.wording =
    `${hotspot.value?.title || '研究热点'}：在 ${n} 株命中菌株中观察到 ${topGene} 富集，需进一步验证。`
  claimForm.value.report_id = reports.value[0]?.report_id || ''
}

async function createClaim() {
  if (!claimForm.value.study_id) {
    claimError.value = '请选择 Study'
    return
  }
  if (!claimForm.value.wording.trim()) {
    claimError.value = '请填写 Claim 表述'
    return
  }
  claimBusy.value = true
  claimError.value = ''
  try {
    let reportId = claimForm.value.report_id || reports.value[0]?.report_id || ''
    if (!reportId) {
      const report = await api.generateResearchHotspotReport(hotspotId, {
        background: miningBackground.value,
      })
      reportId = report.report_id
      reports.value = await api.listResearchHotspotReports(hotspotId, 5)
    }
    const claim: ResearchClaim = await api.createResearchHotspotClaim(hotspotId, {
      study_id: claimForm.value.study_id,
      claim_type: claimForm.value.claim_type,
      wording: claimForm.value.wording.trim(),
      evidence_level: claimForm.value.evidence_level,
      report_id: reportId,
    })
    toast.ok(`Claim 草案已创建：${claim.claim_id}`)
    claimOpen.value = false
    await load()
  } catch (err) {
    claimError.value = err instanceof Error ? err.message : '创建 Claim 草案失败'
  } finally {
    claimBusy.value = false
  }
}

async function generateReport() {
  reportBusy.value = true
  reportError.value = ''
  try {
    const report = await api.generateResearchHotspotReport(hotspotId, {
      background: miningBackground.value,
    })
    reportUrl.value = api.researchHotspotReportUrl(hotspotId, report.report_id)
    toast.ok(`报告已生成：${report.report_id}`)
    await loadReports()
  } catch (err) {
    reportError.value = err instanceof Error ? err.message : '生成报告失败'
  } finally {
    reportBusy.value = false
  }
}

const miningGroups = computed(() => {
  const value = mining.value
  if (!value) return []
  return [
    { label: '耐药基因', rows: value.genes.distribution },
    { label: '物种', rows: value.species },
    { label: 'MLST ST', rows: value.mlst_st },
    { label: '省份', rows: value.province },
    { label: '样本来源', rows: value.sample_source },
    { label: '时间（月）', rows: value.temporal },
  ]
})

onMounted(() => void load())
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="detail-back-row">
          <RouterLink to="/research/hotspots" class="detail-back">
            <Icon name="arrow-left" :size="13" />
            返回研究热点
          </RouterLink>
        </div>
        <span class="pagehead__overline"><Icon name="flame" :size="14" /> 工作台</span>
        <h1 class="pagehead__title">{{ hotspot?.title || '研究热点' }}</h1>
        <p class="pagehead__sub">{{ hotspot?.question || '围绕该问题持续匹配新分析数据。' }}</p>
        <p v-if="hotspot" class="masthead-meta">
          <LongId :value="hotspot.hotspot_id" :head="12" :tail="4" :copy="false" />
          <span class="muted">· {{ hotspot.queryer_count }} 个查询器 · {{ hotspot.match_count }} 条命中</span>
          <span v-if="hotspot.unread_count" class="nav-link__count nav-link__count--alert">{{ hotspot.unread_count }}</span>
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" /> 刷新
        </button>
        <button v-if="detail" class="btn btn--ghost" type="button" :disabled="busy" @click="markSeen">
          <Icon name="check" /> 全部已读
        </button>
        <button
          v-if="detail && canMine"
          class="btn btn--ghost"
          type="button"
          :disabled="busy"
          @click="scanHotspot"
        >
          <Icon name="search" /> 重新扫描
        </button>
        <button
          v-if="detail && canMine"
          class="btn btn--ghost"
          type="button"
          @click="openClaim"
        >
          <Icon name="file-text" /> 创建 Claim 草案
        </button>
        <button
          v-if="detail && canMine"
          class="btn btn--ghost"
          type="button"
          :disabled="reportBusy"
          @click="generateReport"
        >
          <span v-if="reportBusy" class="spinner" />
          <Icon v-else name="file-text" />
          生成报告
        </button>
        <a
          v-if="reportUrl"
          class="btn btn--ghost"
          :href="reportUrl"
          target="_blank"
          rel="noopener"
        >
          <Icon name="download" /> 下载报告
        </a>
        <button
          v-if="detail && canMine"
          class="btn btn--primary"
          type="button"
          :disabled="busy || !(hotspot?.match_count ?? matchTotal)"
          @click="promote"
        >
          <Icon name="flask-conical" /> 提升为 Study
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="reportError" class="form-error" style="margin-bottom: 16px">{{ reportError }}</div>

    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 240px" /></div>

    <template v-else-if="detail && hotspot">
      <section v-if="claimOpen" class="card claim-draft-card" style="margin-bottom: 20px">
        <div class="card__head">
          <h2 class="card__title"><Icon name="plus" /> 创建 Claim 草案</h2>
          <span class="card__hint">待审核队列</span>
        </div>
        <div class="card__body form">
          <p class="muted">
            引用最新热点报告（SHA256）作为证据，Claim 进入 Study 的待审核队列；不会自动成立。
          </p>
          <div v-if="claimError" class="form-error">{{ claimError }}</div>
          <div class="form-grid">
            <div class="field">
              <label class="field__label" for="claim-study">Study</label>
              <select id="claim-study" v-model="claimForm.study_id" class="select">
                <option value="">请选择 Study</option>
                <option v-for="study in studies" :key="study.study_id" :value="study.study_id">
                  {{ study.study_id }} · {{ study.question }}
                </option>
              </select>
            </div>
            <div class="field">
              <label class="field__label" for="claim-type">Claim 类型</label>
              <select id="claim-type" v-model="claimForm.claim_type" class="select">
                <option value="observation">observation</option>
                <option value="association">association</option>
                <option value="transmission">transmission</option>
                <option value="causal">causal</option>
                <option value="mechanism">mechanism</option>
              </select>
            </div>
            <div class="field">
              <label class="field__label" for="claim-level">证据等级</label>
              <select id="claim-level" v-model="claimForm.evidence_level" class="select">
                <option
                  v-for="option in EVIDENCE_LEVEL_OPTIONS"
                  :key="option.value"
                  :value="option.value"
                >
                  {{ option.label }}
                </option>
              </select>
            </div>
            <div class="field field--wide">
              <label class="field__label" for="claim-wording">表述</label>
              <textarea id="claim-wording" v-model="claimForm.wording" class="textarea" rows="3" />
            </div>
          </div>
          <p v-if="reports.length" class="card__hint">
            引用报告：{{ reports[0].report_id }} · {{ reports[0].sha256.slice(0, 12) }}
          </p>
          <p v-else class="card__hint">尚未生成报告；保存时会自动生成。</p>
          <div class="form__actions">
            <button class="btn btn--ghost" type="button" @click="claimOpen = false"><Icon name="x" :size="14" />取消</button>
            <button class="btn btn--primary" type="button" :disabled="claimBusy" @click="createClaim">
              <span v-if="claimBusy" class="spinner" />
              <Icon v-else name="check" />
              创建 Claim 草案
            </button>
          </div>
        </div>
      </section>

      <div class="article-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <div>
                <h2 class="card__title"><Icon name="chart" /> 挖掘概览</h2>
                <p class="card__hint" style="margin-top: 2px">
                  命中集 vs 背景集的描述性富集；q 值只用于排序，不构成因果或 Claim。
                </p>
              </div>
              <div class="inline-actions">
                <select v-model="miningBackground" class="select select--sm" aria-label="背景模式" @change="loadMining">
                  <option value="all">背景：全库</option>
                  <option value="same_species">背景：同物种</option>
                </select>
                <button class="btn btn--ghost btn--sm" type="button" :disabled="miningBusy" @click="loadMining">
                  <Icon name="refresh-cw" /> 刷新
                </button>
              </div>
            </div>

            <div v-if="miningError" class="card__body"><div class="form-error">{{ miningError }}</div></div>
            <div v-else-if="miningBusy && !mining" class="card__body"><div class="skeleton" style="height: 120px" /></div>
            <template v-else-if="mining">
              <div class="kpi-grid mining-kpi-ribbon">
                <div class="kpi mining-kpi">
                  <span class="kpi__label">命中</span>
                  <strong class="kpi__value">{{ mining.n_matches }}</strong>
                </div>
                <div class="kpi mining-kpi">
                  <span class="kpi__label">菌株</span>
                  <strong class="kpi__value">{{ mining.n_unique_strains }}</strong>
                </div>
                <div class="kpi mining-kpi">
                  <span class="kpi__label">背景</span>
                  <strong class="kpi__value">{{ mining.n_background }}</strong>
                </div>
                <div class="kpi mining-kpi">
                  <span class="kpi__label">缺失索引</span>
                  <strong class="kpi__value">{{ mining.missing_subjects }}</strong>
                </div>
              </div>

              <div v-if="mining.genes.enrichment.length" class="table-wrap">
                <table class="table">
                  <thead>
                    <tr>
                      <th>基因</th>
                      <th class="num">命中</th>
                      <th class="num">背景</th>
                      <th class="num">OR (95% CI)</th>
                      <th class="num">q</th>
                      <th class="num">Lift</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in mining.genes.enrichment" :key="row.gene">
                      <td data-label="基因"><code>{{ row.gene }}</code></td>
                      <td data-label="命中" class="num">{{ row.in_matches }}/{{ row.match_total }} ({{ row.match_pct }}%)</td>
                      <td data-label="背景" class="num">{{ row.in_background }}/{{ row.background_total }} ({{ row.background_pct }}%)</td>
                      <td data-label="OR" class="num">
                        <span>{{ row.odds_ratio ?? '—' }}</span>
                        <span v-if="row.ci_low !== null && row.ci_high !== null" class="muted">
                          ({{ row.ci_low }}–{{ row.ci_high }})
                        </span>
                      </td>
                      <td data-label="q" class="num">
                        {{ fmtExp(row.q_value) }}
                      </td>
                      <td data-label="Lift" class="num">{{ row.lift ?? '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p v-else class="muted section-empty">暂无可检验的基因富集（命中数不足或背景为空）。</p>

              <div class="card__body">
                <div class="distribution-grid">
                  <div v-for="group in miningGroups" :key="group.label">
                    <h3 class="card__subtitle">{{ group.label }}</h3>
                    <div v-for="row in group.rows.slice(0, 10)" :key="row.name" class="distribution-row">
                      <span class="distribution-row__name" :title="row.name">{{ row.name }}</span>
                      <span class="distribution-row__bar"><span :style="{ width: `${row.pct}%` }" /></span>
                      <span class="mono">{{ row.count }}</span>
                    </div>
                    <p v-if="!group.rows.length" class="muted text-xs">暂无数据</p>
                  </div>
                </div>

                <div v-if="mining.gene_pairs.length" class="mining-subblock">
                  <h3 class="card__subtitle">共现基因对</h3>
                  <p class="pair-list">
                    <span v-for="pair in mining.gene_pairs" :key="pair.genes.join('+')" class="pair-chip">
                      {{ pair.genes.join(' + ') }} · {{ pair.count }}
                    </span>
                  </p>
                </div>

                <p v-for="warning in mining.warnings" :key="warning" class="form-warning">{{ warning }}</p>
                <p class="card__hint" style="margin-top: 12px">{{ mining.guard }}</p>
              </div>
            </template>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="activity" /> 命中数据</h2>
              <span class="card__hint">
                共 {{ matchTotal }} 条{{ matchQueryer || unseenOnly ? '（当前筛选）' : '' }} · 未读优先
              </span>
            </div>
            <div class="filters filters--toolbar">
              <button
                class="btn btn--ghost btn--sm filters__toggle"
                type="button"
                :aria-expanded="matchFiltersOpen"
                @click="matchFiltersOpen = !matchFiltersOpen"
              >
                <Icon name="sliders" :size="13" />
                筛选
                <span v-if="matchQueryer || unseenOnly" class="chip__count">{{ (matchQueryer ? 1 : 0) + (unseenOnly ? 1 : 0) }}</span>
              </button>
              <div class="filters__group" :class="{ 'is-open': matchFiltersOpen }">
                <select v-model="matchQueryer" class="select select--sm" aria-label="按查询器筛选">
                  <option value="">全部查询器</option>
                  <option v-for="queryer in queryers" :key="queryer.queryer_id" :value="queryer.queryer_id">
                    {{ queryer.name || queryer.queryer_id }}
                  </option>
                </select>
                <label class="match-unseen-toggle">
                  <input v-model="unseenOnly" type="checkbox" />
                  <span>只看未读</span>
                </label>
              </div>
              <span class="filter-spacer" />
              <span class="card__hint filters__count">{{ matchTotal }} 条命中</span>
            </div>

            <div v-if="matchesError" class="form-error" style="margin: 12px 18px">{{ matchesError }}</div>
            <div v-if="matchesLoading && !matches.length" class="card__body"><div class="skeleton" style="height: 120px" /></div>
            <div v-else-if="matches.length" class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>菌株</th>
                    <th>查询器</th>
                    <th>摘要</th>
                    <th>命中时间</th>
                    <th>状态</th>
                    <th v-if="canManage">操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="match in matches" :key="match.match_id">
                    <td data-label="菌株">
                      <RouterLink class="link-cell" :to="`/samples/${encodeURIComponent(match.subject_id)}`">
                        <code>{{ match.subject_id }}</code>
                      </RouterLink>
                      <div v-if="match.run_id" class="muted mono text-2xs" :title="match.run_id">{{ shortId(match.run_id, 16) }}</div>
                    </td>
                    <td data-label="查询器">{{ match.queryer_name || match.queryer_id }}</td>
                    <td data-label="摘要" class="research-wrap">
                      <span v-if="summaryOf(match).species">{{ summaryOf(match).species }}</span>
                      <span v-if="summaryOf(match).mlst_st" class="muted"> · {{ summaryOf(match).mlst_st }}</span>
                      <div v-if="Array.isArray(summaryOf(match).amr_genes)" class="muted text-xs">
                        {{ (summaryOf(match).amr_genes as string[]).join(', ') }}
                      </div>
                    </td>
                    <td data-label="命中时间"><span class="mono muted">{{ fmtTime(match.matched_at) }}</span></td>
                    <td data-label="状态">
                      <span v-if="match.seen_at" class="muted">已读</span>
                      <span v-else class="nav-link__count nav-link__count--alert">新</span>
                    </td>
                    <td v-if="canManage" data-label="操作">
                      <button class="btn btn--ghost btn--sm" type="button" :disabled="busy" @click="dismiss(match)"><Icon name="x-circle" :size="14" />
                        忽略
                      </button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <EmptyState
              v-else
              :title="matchQueryer || unseenOnly ? '没有符合筛选条件的命中' : '还没有命中'"
              hint="新分析完成后会自动匹配；也可以点「重新扫描」立即评估。"
              icon="database"
            />
            <Pager
              :offset="matchOffset"
              :limit="matchLimit"
              :total="matchTotal"
              :disabled="matchesLoading"
              @update:offset="changeMatchPage"
              @update:limit="changeMatchLimit"
            />
          </section>

          <section class="card">
            <div class="card__head">
              <div>
                <h2 class="card__title"><Icon name="search" /> 查询器</h2>
                <p class="card__hint" style="margin-top: 2px">
                  每个查询器是一组受控条件；命中按“查询器版本 + 菌株 + run”去重。
                </p>
              </div>
              <span class="card__hint">{{ queryers.length }} 个</span>
            </div>
            <div v-if="queryers.length" class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>名称</th>
                    <th>条件</th>
                    <th class="num">版本</th>
                    <th class="num">命中</th>
                    <th>最近运行</th>
                    <th>状态</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="queryer in queryers" :key="queryer.queryer_id">
                    <td data-label="名称"><strong>{{ queryer.name || '未命名' }}</strong></td>
                    <td data-label="条件" class="research-wrap"><code>{{ dslSummary(queryer) || '—' }}</code></td>
                    <td data-label="版本" class="num">v{{ queryer.dsl_version }}</td>
                    <td data-label="命中" class="num">{{ queryer.match_count }}</td>
                    <td data-label="最近运行"><span class="mono muted">{{ fmtTime(queryer.last_run_at) }}</span></td>
                    <td data-label="状态">
                      <span :class="queryer.active ? 'mono' : 'muted'">{{ queryer.active ? '启用' : '停用' }}</span>
                    </td>
                    <td data-label="操作">
                      <div class="row-actions">
                        <button
                          v-if="canMine"
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="busy"
                          @click="scanQueryer(queryer)"
                        ><Icon name="refresh-cw" :size="14" />
                          扫描
                        </button>
                        <button
                          v-if="canManage"
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="busy"
                          @click="toggleQueryer(queryer)"
                        >
                          <Icon :name="queryer.active ? 'ban' : 'play'" :size="14" />
                          {{ queryer.active ? '停用' : '启用' }}
                        </button>
                        <button
                          v-if="canManage"
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="busy"
                          @click="deleteQueryer(queryer)"
                        ><Icon name="trash" :size="14" />
                          删除
                        </button>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <EmptyState v-else title="还没有查询器" hint="在下方用结构化条件或自然语言创建第一个查询器。" icon="search" />

            <div v-if="canManage" class="card__body form section-form">
              <h3 class="card__subtitle">新建查询器</h3>
              <div class="form-grid">
                <div class="field">
                  <label class="field__label" for="queryer-name">名称</label>
                  <input id="queryer-name" v-model="queryerForm.name" class="input" placeholder="例如：NDM + 广东 + 美罗培南耐药" />
                </div>
                <div class="field">
                  <label class="field__label">创建方式</label>
                  <div class="segmented">
                    <button
                      type="button"
                      class="segmented__item"
                      :class="{ 'is-active': queryerForm.mode === 'structured' }"
                      @click="queryerForm.mode = 'structured'"
                    >
                      结构化
                    </button>
                    <button
                      type="button"
                      class="segmented__item"
                      :class="{ 'is-active': queryerForm.mode === 'natural' }"
                      @click="queryerForm.mode = 'natural'"
                    >
                      自然语言
                    </button>
                  </div>
                </div>
                <div v-if="queryerForm.mode === 'natural'" class="field field--wide">
                  <label class="field__label" for="queryer-question">研究问题</label>
                  <textarea
                    id="queryer-question"
                    v-model="queryerForm.question"
                    class="textarea"
                    rows="3"
                    placeholder="例如：找最近两年广东的肺炎克雷伯菌，携带 NDM 或 KPC，且对美罗培南耐药。"
                  />
                  <div style="margin-top: 8px">
                    <button class="btn btn--ghost btn--sm" type="button" :disabled="busy || !queryerForm.question.trim()" @click="translate">
                      <Icon name="zap" /> AI 解析为查询条件
                    </button>
                  </div>
                  <p v-if="explanation" class="field__hint">{{ explanation }}</p>
                  <p v-for="warning in warnings" :key="warning" class="form-warning">{{ warning }}</p>
                </div>
                <div class="field field--wide">
                  <label class="field__label" for="queryer-dsl">查询 DSL（受控字段与操作符）</label>
                  <textarea id="queryer-dsl" v-model="queryerForm.dslText" class="textarea textarea--mono" rows="8" spellcheck="false" />
                  <p class="field__hint">
                    示例：<code>{"all":[{"field":"amr_gene","op":"contains_any","value":["blaNDM"]}]}</code>。
                    AI 只生成此 DSL，实际筛选由本地确定性求值器执行。
                  </p>
                </div>
              </div>
              <div class="form__actions">
                <button class="btn btn--ghost" type="button" :disabled="busy" @click="previewQuery">
                  <Icon name="search" /> 预览命中
                </button>
                <button class="btn btn--primary" type="button" :disabled="busy" @click="createQueryer">
                  <span v-if="busy" class="spinner" />
                  <Icon v-else name="plus" />
                  保存并回填
                </button>
              </div>

              <div v-if="preview" class="preview">
                <p>
                  预计命中 <strong>{{ preview.count }}</strong> 条（扫描 {{ preview.scanned }} 条）
                  <span v-if="preview.truncated" class="muted">· 已截断</span>
                </p>
                <ul v-if="preview.items.length" class="preview__list">
                  <li v-for="(item, index) in preview.items" :key="index">
                    <code>{{ item.strain_id }}</code>
                    <span>{{ item.species }}</span>
                    <span v-if="item.mlst_st" class="muted">{{ item.mlst_st }}</span>
                    <span v-if="Array.isArray(item.amr_genes)" class="muted">
                      {{ (item.amr_genes as string[]).join(', ') }}
                    </span>
                  </li>
                </ul>
                <p v-else class="muted">没有命中；可放宽条件后重试。</p>
              </div>
            </div>
          </section>
        </div>

        <aside class="article-aside">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="flame" /> 热点档案</h2>
              <span v-if="hotspot.unread_count" class="nav-link__count nav-link__count--alert">
                {{ hotspot.unread_count }} 未读
              </span>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row">
                  <dt>热点 ID</dt>
                  <dd><LongId :value="hotspot.hotspot_id" :head="10" :tail="4" /></dd>
                </div>
                <div class="statuslist__row">
                  <dt>查询器</dt>
                  <dd class="mono">{{ hotspot.queryer_count }} 个</dd>
                </div>
                <div class="statuslist__row">
                  <dt>累计命中</dt>
                  <dd class="mono">{{ hotspot.match_count }} 条</dd>
                </div>
                <div class="statuslist__row">
                  <dt>更新时间</dt>
                  <dd class="mono">{{ fmtTime(hotspot.updated_at) }}</dd>
                </div>
                <div v-if="hotspot.tags?.length" class="statuslist__row">
                  <dt>标签</dt>
                  <dd>
                    <span v-for="tag in hotspot.tags" :key="tag" class="tag">{{ tag }}</span>
                  </dd>
                </div>
                <div v-if="detail.promotion?.study_id" class="statuslist__row">
                  <dt>已提升 Study</dt>
                  <dd>
                    <RouterLink
                      class="link-cell"
                      :to="`/research/studies/${encodeURIComponent(detail.promotion?.study_id ?? '')}`"
                    >
                      {{ shortId(detail.promotion?.study_id ?? '', 16) }}
                    </RouterLink>
                  </dd>
                </div>
              </dl>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="history" /> 报告历史</h2>
              <span class="card__hint">{{ reports.length }} 份</span>
            </div>
            <div v-if="reports.length" class="card__body">
              <ul class="report-list">
                <li v-for="report in reports" :key="report.report_id" class="report-list__item">
                  <a
                    class="link-cell"
                    :href="api.researchHotspotReportUrl(hotspotId, report.report_id)"
                    target="_blank"
                    rel="noopener"
                  >
                    {{ report.report_id }}
                  </a>
                  <span class="card__hint">
                    {{ fmtTime(report.created_at) }} · {{ report.background }} · {{ report.sha256.slice(0, 12) }}
                  </span>
                </li>
              </ul>
            </div>
            <p v-else class="muted section-empty">尚未生成热点报告；可点顶部「生成报告」。</p>
          </section>

          <section v-if="queryers.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="search" /> 查询器速览</h2>
              <span class="card__hint">{{ queryers.length }} 个</span>
            </div>
            <div class="card__body">
              <ul class="queryer-brief-list">
                <li v-for="q in queryers" :key="q.queryer_id" class="queryer-brief">
                  <div class="queryer-brief__top">
                    <strong>{{ q.name || '未命名' }}</strong>
                    <span class="mono text-xs">{{ q.match_count }} 条</span>
                  </div>
                  <div class="card__hint">
                    v{{ q.dsl_version }} · {{ q.active ? '启用' : '停用' }}
                  </div>
                </li>
              </ul>
            </div>
          </section>
        </aside>
      </div>
    </template>
    <div v-else class="card card--pad">
      <EmptyState
        title="无法加载研究热点"
        :hint="error || '热点不存在或无权访问。'"
        icon="alert-circle"
      >
        <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
      </EmptyState>
    </div>

    <ConfirmDialog
      :open="!!confirmState"
      :title="confirmState?.title || ''"
      :message="confirmState?.message || ''"
      :confirm-label="confirmState?.confirmLabel || '确定'"
      :danger="confirmState?.danger ?? true"
      :busy="confirmBusy"
      :detail="confirmError"
      @confirm="runConfirm"
      @cancel="cancelConfirm"
    />
  </div>
</template>

<style scoped>
.detail-back-row {
  margin-bottom: 10px;
}

.detail-back {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--text-3);
  font-size: var(--fs-xs);
  font-weight: 550;
  transition: color var(--t-micro) var(--ease-out);
}

.detail-back:hover {
  color: var(--accent);
}

.masthead-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  font-size: var(--fs-xs);
}

.claim-draft-card {
  border-top: 2px solid var(--accent);
}

.section-empty {
  padding: 18px 22px;
  font-size: var(--fs-sm);
}

.section-form {
  border-top: 1px solid var(--border-subtle);
  background: var(--panel);
}

.select--sm {
  width: auto;
  min-height: 30px;
  height: 30px;
  padding: 0 28px 0 10px;
  font-size: var(--fs-xs);
}

.match-unseen-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 30px;
  padding: 0 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  color: var(--text-2);
  font-size: var(--fs-xs);
  cursor: pointer;
}

.match-unseen-toggle input {
  accent-color: var(--accent);
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
}

.field--wide {
  grid-column: 1 / -1;
}

.research-wrap {
  max-width: 44ch;
  overflow-wrap: anywhere;
  white-space: normal;
}

.row-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.preview {
  margin-top: 10px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
}

.preview__list {
  margin: 8px 0 0;
  padding-left: 18px;
  display: grid;
  gap: 4px;
}

.preview__list li {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--fs-xs);
}

.form-warning {
  margin-top: 6px;
  color: var(--st-await-text);
  font-size: var(--fs-xs);
}

.card__subtitle {
  margin: 0 0 10px;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: var(--fs-md);
  font-weight: 520;
}

.mining-kpi-ribbon {
  grid-template-columns: repeat(4, minmax(0, 1fr));
  margin-bottom: 0;
  border-top: 0;
}

.mining-kpi {
  padding: 14px 18px;
  background: var(--panel);
}

.mining-kpi .kpi__value {
  margin-top: 6px;
  font-size: var(--fs-2xl);
}

.mining-subblock {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
}

.pair-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.pair-chip {
  padding: 2px 9px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-inset);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
}

.distribution-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 18px;
}

.distribution-row {
  display: grid;
  grid-template-columns: minmax(80px, 1fr) 2fr auto;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
  font-size: var(--fs-xs);
}

.distribution-row__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.distribution-row__bar {
  height: 6px;
  border-radius: 999px;
  background: var(--surface-track);
  overflow: hidden;
}

.distribution-row__bar > span {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--accent);
}

.tag {
  display: inline-block;
  margin: 0 4px 4px 0;
  padding: 1px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-inset);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
}

.report-list,
.queryer-brief-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 0;
}

.report-list__item,
.queryer-brief {
  display: grid;
  gap: 2px;
  padding: 9px 0;
  border-bottom: 1px solid var(--border-subtle);
}

.report-list__item:first-child,
.queryer-brief:first-child {
  padding-top: 0;
}

.report-list__item:last-child,
.queryer-brief:last-child {
  padding-bottom: 0;
  border-bottom: 0;
}

.queryer-brief__top {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  color: var(--text-1);
  font-size: var(--fs-sm);
}

@media (max-width: 640px) {
  .mining-kpi-ribbon {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
