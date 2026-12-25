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

const matchesGuard = useLatestRequest()
const miningGuard = useLatestRequest()
let unmounted = false

onBeforeUnmount(() => {
  unmounted = true
  matchesGuard.invalidate()
  miningGuard.invalidate()
})

async function loadMatches() {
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
  loading.value = true
  error.value = ''
  try {
    detail.value = await api.getResearchHotspot(hotspotId)
  } catch (err) {
    detail.value = null
    error.value = err instanceof Error ? err.message : '加载研究热点失败'
    loading.value = false
    // 详情 404/失败时不请求依赖详情存在的接口，避免继续渲染空热点页。
    return
  }
  loading.value = false
  await Promise.allSettled([loadMatches(), loadMining(), loadReports()])
}

async function previewQuery() {
  busy.value = true
  error.value = ''
  try {
    preview.value = await api.previewResearchQuery(parseDsl())
  } catch (err) {
    error.value = err instanceof Error ? err.message : '预览失败'
  } finally {
    busy.value = false
  }
}

async function translate() {
  if (!queryerForm.value.question.trim()) return
  busy.value = true
  error.value = ''
  warnings.value = []
  explanation.value = ''
  try {
    const result = await api.translateResearchQuery(queryerForm.value.question.trim())
    queryerForm.value.dslText = JSON.stringify(result.dsl, null, 2)
    explanation.value = result.explanation
    warnings.value = result.warnings
    preview.value = await api.previewResearchQuery(result.dsl)
  } catch (err) {
    error.value = err instanceof Error ? err.message : 'AI 解析失败，请改用结构化编辑器'
  } finally {
    busy.value = false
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
        toast.ok(
          result.plan
            ? `已创建 Study、Cohort 与计划草案（${result.members} 个成员）`
            : `已创建 Study 与 Cohort（${result.members} 个成员）`,
        )
        await router.push(`/research/studies/${result.study.study_id}`)
      } finally {
        busy.value = false
      }
    },
    false,
  )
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
  try {
    reports.value = await api.listResearchHotspotReports(hotspotId, 5)
  } catch {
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
        <div class="crumbs">
          <RouterLink to="/research/hotspots" class="muted">研究热点</RouterLink>
          <Icon name="chevron-right" :size="12" />
          <span>{{ hotspot?.title || '热点' }}</span>
        </div>
        <span class="pagehead__icon"><Icon name="flame" :size="25" /></span>
        <h1 class="pagehead__title">{{ hotspot?.title || '研究热点' }}</h1>
        <p class="pagehead__sub">{{ hotspot?.question || '围绕该问题持续匹配新分析数据。' }}</p>
        <p v-if="hotspot" class="muted">
          <LongId :value="hotspot.hotspot_id" :head="12" :tail="4" :copy="false" />
          · {{ hotspot.queryer_count }} 个查询器 · {{ hotspot.match_count }} 条命中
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

    <div v-if="loading" class="card"><div class="card__body"><div class="skeleton" style="height: 240px" /></div></div>

    <template v-else-if="detail && hotspot">
      <section class="card" style="margin-bottom: 16px">
        <div class="card__body">
          <h2 class="card__title"><Icon name="search" /> 查询器</h2>
          <p class="muted">
            每个查询器是一组受控条件。新分析完成后只对本次涉及的菌株重新求值；命中按
            “查询器版本 + 菌株 + run”去重。
          </p>
          <div v-if="queryers.length" class="table-wrap">
            <table class="table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>条件</th>
                  <th>版本</th>
                  <th>命中</th>
                  <th>最近运行</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="queryer in queryers" :key="queryer.queryer_id">
                  <td data-label="名称"><strong>{{ queryer.name || '未命名' }}</strong></td>
                  <td data-label="条件" class="research-wrap"><code>{{ dslSummary(queryer) || '—' }}</code></td>
                  <td data-label="版本"><span class="mono">v{{ queryer.dsl_version }}</span></td>
                  <td data-label="命中"><span class="mono">{{ queryer.match_count }}</span></td>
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

          <div v-if="canManage" class="divider" />

          <template v-if="canManage">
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
                class="input"
                rows="3"
                placeholder="例如：找最近两年广东的肺炎克雷伯菌，携带 NDM 或 KPC，且对美罗培南耐药。"
              />
              <button class="btn btn--ghost" type="button" :disabled="busy || !queryerForm.question.trim()" @click="translate">
                <Icon name="zap" /> AI 解析为查询条件
              </button>
              <p v-if="explanation" class="muted">{{ explanation }}</p>
              <p v-for="warning in warnings" :key="warning" class="form-warning">{{ warning }}</p>
            </div>
            <div class="field field--wide">
              <label class="field__label" for="queryer-dsl">查询 DSL（受控字段与操作符）</label>
              <textarea id="queryer-dsl" v-model="queryerForm.dslText" class="input mono" rows="8" spellcheck="false" />
              <p class="muted">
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

          </template>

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

      <section class="card" style="margin-bottom: 16px">
        <div class="card__body">
          <div class="section-head">
            <div>
              <h2 class="card__title"><Icon name="chart" /> 挖掘概览</h2>
              <p class="muted">
                命中集 vs 背景集的描述性富集：基因、物种、ST、地区、来源与时间趋势。
                q 值只用于排序，不构成因果或 Claim。
              </p>
            </div>
            <div class="filters">
              <select v-model="miningBackground" class="input" @change="loadMining">
                <option value="all">背景：全库</option>
                <option value="same_species">背景：同物种</option>
              </select>
              <button class="btn btn--ghost btn--sm" type="button" :disabled="miningBusy" @click="loadMining">
                <Icon name="refresh-cw" /> 刷新
              </button>
            </div>
          </div>

          <div v-if="miningError" class="form-error">{{ miningError }}</div>
          <div v-else-if="miningBusy && !mining" class="skeleton" style="height: 120px" />
          <template v-else-if="mining">
            <div class="mining-kpis">
              <div><span class="muted">命中</span><strong>{{ mining.n_matches }}</strong></div>
              <div><span class="muted">菌株</span><strong>{{ mining.n_unique_strains }}</strong></div>
              <div><span class="muted">背景</span><strong>{{ mining.n_background }}</strong></div>
              <div><span class="muted">缺失索引</span><strong>{{ mining.missing_subjects }}</strong></div>
            </div>

            <div v-if="mining.genes.enrichment.length" class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>基因</th>
                    <th>命中</th>
                    <th>背景</th>
                    <th>OR (95% CI)</th>
                    <th>q</th>
                    <th>Lift</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in mining.genes.enrichment" :key="row.gene">
                    <td data-label="基因"><code>{{ row.gene }}</code></td>
                    <td data-label="命中">{{ row.in_matches }}/{{ row.match_total }} ({{ row.match_pct }}%)</td>
                    <td data-label="背景">{{ row.in_background }}/{{ row.background_total }} ({{ row.background_pct }}%)</td>
                    <td data-label="OR">
                      <span class="mono">{{ row.odds_ratio ?? '—' }}</span>
                      <span v-if="row.ci_low !== null && row.ci_high !== null" class="muted">
                        ({{ row.ci_low }}–{{ row.ci_high }})
                      </span>
                    </td>
                    <td data-label="q">
                      <span class="mono">{{ row.q_value !== null ? row.q_value.toExponential(2) : '—' }}</span>
                    </td>
                    <td data-label="Lift"><span class="mono">{{ row.lift ?? '—' }}</span></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted">暂无可检验的基因富集（命中数不足或背景为空）。</p>

            <div class="distribution-grid">
              <div v-for="group in miningGroups" :key="group.label">
                <h3 class="card__subtitle">{{ group.label }}</h3>
                <div v-for="row in group.rows.slice(0, 10)" :key="row.name" class="distribution-row">
                  <span class="distribution-row__name" :title="row.name">{{ row.name }}</span>
                  <span class="distribution-row__bar"><span :style="{ width: `${row.pct}%` }" /></span>
                  <span class="mono">{{ row.count }}</span>
                </div>
                <p v-if="!group.rows.length" class="muted">暂无数据</p>
              </div>
            </div>

            <div v-if="mining.gene_pairs.length">
              <h3 class="card__subtitle">共现基因对</h3>
              <p class="pair-list">
                <span v-for="pair in mining.gene_pairs" :key="pair.genes.join('+')" class="pair-chip">
                  {{ pair.genes.join(' + ') }} · {{ pair.count }}
                </span>
              </p>
            </div>

            <p v-for="warning in mining.warnings" :key="warning" class="form-warning">{{ warning }}</p>
            <p class="muted">{{ mining.guard }}</p>

            <div v-if="reports.length" class="report-history">
              <h3 class="card__subtitle">报告历史</h3>
              <ul>
                <li v-for="report in reports" :key="report.report_id">
                  <a
                    :href="api.researchHotspotReportUrl(hotspotId, report.report_id)"
                    target="_blank"
                    rel="noopener"
                  >
                    {{ report.report_id }}
                  </a>
                  <span class="muted">
                    {{ fmtTime(report.created_at) }} · {{ report.background }} · {{ report.sha256.slice(0, 12) }}
                  </span>
                </li>
              </ul>
            </div>
          </template>
        </div>
      </section>

      <section v-if="claimOpen" class="card" style="margin-bottom: 16px">
        <div class="card__body">
          <h2 class="card__title"><Icon name="plus" /> 创建 Claim 草案</h2>
          <p class="muted">
            引用最新热点报告（SHA256）作为证据，Claim 进入 Study 的待审核队列；不会自动成立。
          </p>
          <div v-if="claimError" class="form-error" style="margin-bottom: 12px">{{ claimError }}</div>
          <div class="form-grid">
            <div class="field">
              <label class="field__label" for="claim-study">Study</label>
              <select id="claim-study" v-model="claimForm.study_id" class="input">
                <option value="">请选择 Study</option>
                <option v-for="study in studies" :key="study.study_id" :value="study.study_id">
                  {{ study.study_id }} · {{ study.question }}
                </option>
              </select>
            </div>
            <div class="field">
              <label class="field__label" for="claim-type">Claim 类型</label>
              <select id="claim-type" v-model="claimForm.claim_type" class="input">
                <option value="observation">observation</option>
                <option value="association">association</option>
                <option value="transmission">transmission</option>
                <option value="causal">causal</option>
                <option value="mechanism">mechanism</option>
              </select>
            </div>
            <div class="field">
              <label class="field__label" for="claim-level">证据等级</label>
              <select id="claim-level" v-model="claimForm.evidence_level" class="input">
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
              <textarea id="claim-wording" v-model="claimForm.wording" class="input" rows="3" />
            </div>
          </div>
          <p v-if="reports.length" class="muted">
            引用报告：{{ reports[0].report_id }} · {{ reports[0].sha256.slice(0, 12) }}
          </p>
          <p v-else class="muted">尚未生成报告；保存时会自动生成。</p>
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

      <section class="card">
        <div class="card__body">
          <div class="section-head">
            <div>
              <h2 class="card__title"><Icon name="activity" /> 命中数据</h2>
              <p class="muted">
                共 {{ matchTotal }} 条{{ matchQueryer || unseenOnly ? '（当前筛选）' : '' }}；未读优先展示。
              </p>
            </div>
            <div class="filters">
              <select v-model="matchQueryer" class="input">
                <option value="">全部查询器</option>
                <option v-for="queryer in queryers" :key="queryer.queryer_id" :value="queryer.queryer_id">
                  {{ queryer.name || queryer.queryer_id }}
                </option>
              </select>
              <label class="checkline">
                <input v-model="unseenOnly" type="checkbox" />
                只看未读
              </label>
            </div>
          </div>

          <div v-if="matchesError" class="form-error" style="margin-bottom: 12px">{{ matchesError }}</div>
          <div v-if="matchesLoading && !matches.length" class="skeleton" style="height: 120px" />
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
                    <div v-if="match.run_id" class="muted mono" :title="match.run_id">{{ shortId(match.run_id, 16) }}</div>
                  </td>
                  <td data-label="查询器">{{ match.queryer_name || match.queryer_id }}</td>
                  <td data-label="摘要" class="research-wrap">
                    <span v-if="summaryOf(match).species">{{ summaryOf(match).species }}</span>
                    <span v-if="summaryOf(match).mlst_st" class="muted"> · {{ summaryOf(match).mlst_st }}</span>
                    <div v-if="Array.isArray(summaryOf(match).amr_genes)" class="muted">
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
        </div>
        <Pager
          :offset="matchOffset"
          :limit="matchLimit"
          :total="matchTotal"
          :disabled="matchesLoading"
          @update:offset="changeMatchPage"
          @update:limit="changeMatchLimit"
        />
      </section>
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
.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
}
.field--wide {
  grid-column: 1 / -1;
}
.section-head {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.row-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.preview {
  margin-top: 14px;
  padding: 12px 14px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-card);
  background: var(--surface-inset);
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
  margin: 0 0 8px;
  font-size: var(--fs-sm);
  font-weight: 600;
}
.mining-kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 10px;
  margin: 12px 0;
}
.mining-kpis > div {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-inset);
}
.mining-kpis strong {
  font-family: var(--font-mono);
}
.report-history {
  margin-top: 14px;
  border-top: 1px solid var(--border-subtle);
  padding-top: 12px;
}
.report-history ul {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 4px;
}
.report-history li {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--fs-xs);
}
.pair-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.pair-chip {
  padding: 2px 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  color: var(--text-3);
  font-size: var(--fs-xs);
}
.distribution-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 18px;
  margin-top: 12px;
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
  background: var(--surface-inset);
  overflow: hidden;
}
.distribution-row__bar > span {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--accent);
}
</style>
