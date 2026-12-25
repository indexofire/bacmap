<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import { api } from '../api'
import type {
  ResearchClaim,
  ResearchCohort,
  ResearchExperiment,
  ResearchPlan,
  ResearchReadiness,
  ResearchStudy,
  RunRow,
} from '../types'
import { fmtTime, jsonText, shortId } from '../lib/format'
import { useToast } from '../composables/useToast'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useLatestRequest } from '../composables/useLatestRequest'
import { EVIDENCE_LEVEL_OPTIONS } from '../lib/research'
import { RUN_PAGE_LIMIT, scanRuns } from '../lib/runs'

const route = useRoute()
const router = useRouter()
const toast = useToast()
const id = String(route.params.id)
const breadcrumbs = useBreadcrumbs()
const studyGuard = useLatestRequest()
const study = ref<ResearchStudy | null>(null)
const cohorts = ref<ResearchCohort[]>([])
const plans = ref<ResearchPlan[]>([])
const claims = ref<ResearchClaim[]>([])
const experiments = ref<ResearchExperiment[]>([])
const readiness = ref<ResearchReadiness | null>(null)
const runs = ref<RunRow[]>([])
const runCache = ref<Record<string, RunRow>>({})
const runsTotal = ref(0)
const runsLoaded = ref(0)
const runsHasMore = ref(false)
const runsLoading = ref(false)
const runsError = ref('')
const runsProgress = ref('')
const runsTruncated = ref(false)
const STUDY_LIST_LIMIT = 200
const RUN_SEARCH_MATCH_LIMIT = 50
let runSearchTimer: ReturnType<typeof setTimeout> | undefined
let runRequestSeq = 0
const loading = ref(true)
const busy = ref('')
const error = ref('')
const sectionErrors = ref<Record<string, string>>({})
const notice = ref('')
const cohortForm = ref({ name: '', run_ids: [] as string[] })
const runQuery = ref('')
const planForm = ref({ cohort_id: '', spec: '{\n  "exposures": ["blaKPC-33"],\n  "outcomes": ["meropenem"]\n}' })
const planEditing = ref('')
const planDraft = ref('')
const experimentForm = ref({
  plan_id: '',
  status: 'success' as 'success' | 'failed' | 'negative' | 'deviated',
  run_ids: '',
  outcome: '{}',
  deviation: '',
})
const claimForm = ref({
  claim_type: 'association',
  evidence_level: 'E2',
  wording: '',
  evidence: '{}',
})
const reviewDecisions = ref<Record<string, string>>({})
const filteredRuns = computed(() => runs.value)

function rememberRuns(items: RunRow[]) {
  if (!items.length) return
  const next = { ...runCache.value }
  for (const item of items) next[item.run_id] = item
  runCache.value = next
}

async function loadRunsInitial() {
  const seq = ++runRequestSeq
  runsLoading.value = true
  runsError.value = ''
  runsProgress.value = ''
  runsTruncated.value = false
  try {
    const page = await api.runsPage(0, RUN_PAGE_LIMIT, 'started_at', 'desc')
    if (seq !== runRequestSeq) return
    rememberRuns(page.items)
    runs.value = page.items.filter((run) => run.usable !== false)
    runsTotal.value = page.total
    runsLoaded.value = page.items.length
    runsHasMore.value = page.items.length > 0 && runsLoaded.value < page.total
  } catch (err) {
    if (seq !== runRequestSeq) return
    runsError.value = err instanceof Error ? err.message : '加载运行记录失败'
  } finally {
    if (seq === runRequestSeq) runsLoading.value = false
  }
}

async function loadMoreRuns() {
  if (runsLoading.value || runQuery.value.trim() || !runsHasMore.value) return
  const seq = ++runRequestSeq
  runsLoading.value = true
  runsError.value = ''
  try {
    const page = await api.runsPage(runsLoaded.value, RUN_PAGE_LIMIT, 'started_at', 'desc')
    if (seq !== runRequestSeq) return
    rememberRuns(page.items)
    const known = new Set(runs.value.map((run) => run.run_id))
    const more = page.items
      .filter((run) => run.usable !== false)
      .filter((run) => !known.has(run.run_id))
    runs.value = [...runs.value, ...more]
    runsTotal.value = page.total
    runsLoaded.value += page.items.length
    runsHasMore.value = page.items.length > 0 && runsLoaded.value < page.total
  } catch (err) {
    if (seq !== runRequestSeq) return
    runsError.value = err instanceof Error ? err.message : '加载更多运行记录失败'
  } finally {
    if (seq === runRequestSeq) runsLoading.value = false
  }
}

async function searchRunsAll() {
  const q = runQuery.value.trim()
  if (!q) {
    await loadRunsInitial()
    return
  }
  const seq = ++runRequestSeq
  runsLoading.value = true
  runsError.value = ''
  runsProgress.value = '正在搜索全部运行记录…'
  runsTruncated.value = false
  try {
    const result = await scanRuns({
      query: q,
      includeIncomplete: false,
      maxMatches: RUN_SEARCH_MATCH_LIMIT,
      isCancelled: () => seq !== runRequestSeq,
      onPage: (loaded, total) => {
        if (seq === runRequestSeq) runsProgress.value = `正在搜索全部运行记录… ${loaded}/${total}`
      },
    })
    if (seq !== runRequestSeq) return
    rememberRuns(result.items)
    runs.value = result.items
    runsTotal.value = result.total
    runsLoaded.value = result.scanned
    runsHasMore.value = false
    runsTruncated.value = result.truncated
    runsProgress.value = ''
  } catch (err) {
    if (seq !== runRequestSeq) return
    runsError.value = err instanceof Error ? err.message : '搜索运行记录失败'
    runsProgress.value = ''
  } finally {
    if (seq === runRequestSeq) runsLoading.value = false
  }
}

watch(runQuery, () => {
  if (runSearchTimer) clearTimeout(runSearchTimer)
  runSearchTimer = setTimeout(() => {
    runSearchTimer = undefined
    if (runQuery.value.trim()) void searchRunsAll()
    else void loadRunsInitial()
  }, 250)
})

onBeforeUnmount(() => {
  if (runSearchTimer) clearTimeout(runSearchTimer)
  runRequestSeq += 1
  studyGuard.invalidate()
})

async function load() {
  const token = studyGuard.next()
  loading.value = true
  error.value = ''
  const results = await Promise.allSettled([
    api.getResearchStudy(id),
    api.listResearchCohorts(id, STUDY_LIST_LIMIT),
    api.listResearchPlans(id, STUDY_LIST_LIMIT),
    api.listResearchClaims(id, STUDY_LIST_LIMIT),
    api.listResearchExperiments(id, STUDY_LIST_LIMIT),
    api.researchReadiness(id),
    runQuery.value.trim() ? searchRunsAll() : loadRunsInitial(),
  ])
  if (!studyGuard.isCurrent(token)) return
  const errors: Record<string, string> = {}
  const [studyRes, cohortsRes, plansRes, claimsRes, expRes, readinessRes] = results
  if (studyRes.status === 'fulfilled') study.value = studyRes.value
  else errors.study = studyRes.reason instanceof Error ? studyRes.reason.message : '加载 Study 失败'
  if (cohortsRes.status === 'fulfilled') cohorts.value = cohortsRes.value
  else errors.cohorts = '队列加载失败'
  if (plansRes.status === 'fulfilled') plans.value = plansRes.value
  else errors.plans = '分析计划加载失败'
  if (claimsRes.status === 'fulfilled') claims.value = claimsRes.value
  else errors.claims = '断言加载失败'
  if (expRes.status === 'fulfilled') experiments.value = expRes.value
  else errors.experiments = 'Experiment 加载失败'
  if (readinessRes.status === 'fulfilled') readiness.value = readinessRes.value
  else readiness.value = null
  sectionErrors.value = errors
  const entries = Object.entries(errors)
  error.value = entries.length
    ? `部分 Study 数据加载失败：${entries.map(([key, detail]) => `${key}（${detail}）`).join('；')}`
    : ''
  loading.value = false
}

function parseObject(text: string, label: string): Record<string, unknown> {
  try {
    const value = JSON.parse(text || '{}')
    if (!value || typeof value !== 'object' || Array.isArray(value)) {
      throw new Error(`${label} 必须是 JSON 对象`)
    }
    return value as Record<string, unknown>
  } catch (err) {
    throw new Error(`${label} 不是合法 JSON：${err instanceof Error ? err.message : err}`)
  }
}

async function act(name: string, fn: () => Promise<void>) {
  if (busy.value) return
  busy.value = name
  error.value = ''
  notice.value = ''
  try {
    await fn()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '操作失败'
  } finally {
    busy.value = ''
  }
}

async function createCohort() {
  await act('cohort-create', async () => {
    const members = cohortForm.value.run_ids.flatMap((runId) => {
      const run = runCache.value[runId]
      if (!run) return []
      return run.strain_ids.map((strain) => ({
        isolate_id: strain,
        dataset_id: strain,
        run_id: run.run_id,
      }))
    })
    if (!members.length) throw new Error('请至少选择一个 run / 成员')
    await api.createResearchCohort({
      study_id: id,
      name: cohortForm.value.name,
      members,
      rules: {},
    })
    cohortForm.value = { name: '', run_ids: [] }
    notice.value = 'Cohort 已创建'
    await load()
  })
}

async function freezeCohort(cohortId: string) {
  await act(`cohort-freeze-${cohortId}`, async () => {
    await api.freezeResearchCohort(cohortId)
    notice.value = 'Cohort 已冻结'
    await load()
  })
}

async function createPlan() {
  await act('plan-create', async () => {
    if (!planForm.value.cohort_id) throw new Error('请选择已冻结的 Cohort')
    await api.createResearchPlan({
      study_id: id,
      cohort_id: planForm.value.cohort_id,
      spec: parseObject(planForm.value.spec, '分析规格'),
    })
    notice.value = '分析计划已创建'
    await load()
  })
}

function claimEvidenceData(claim: ResearchClaim): Record<string, unknown> {
  return (claim.evidence ?? {}) as Record<string, unknown>
}

function claimReportUrl(claim: ResearchClaim): string {
  const evidence = claimEvidenceData(claim)
  const reportId = typeof evidence.report_id === 'string' ? evidence.report_id : ''
  const hotspotId = typeof evidence.hotspot_id === 'string' ? evidence.hotspot_id : ''
  return reportId && hotspotId
    ? api.researchHotspotReportUrl(hotspotId, reportId)
    : ''
}

function claimSessionId(claim: ResearchClaim): string {
  const value = claimEvidenceData(claim).session_id
  return typeof value === 'string' ? value : ''
}

function claimRunId(claim: ResearchClaim): string {
  const value = claimEvidenceData(claim).run_id
  return typeof value === 'string' ? value : ''
}

function planSpecSummary(plan: ResearchPlan): string {
  const spec = plan.spec ?? {}
  const exposures = Array.isArray(spec.exposures) ? spec.exposures.length : 0
  const outcomes = Array.isArray(spec.outcomes) ? spec.outcomes.length : 0
  return `${exposures} 暴露 × ${outcomes} 结局`
}

function startEditPlan(plan: ResearchPlan) {
  planEditing.value = plan.plan_id
  planDraft.value = JSON.stringify(plan.spec ?? {}, null, 2)
}

async function savePlan() {
  await act('plan-update', async () => {
    await api.updateResearchPlan(planEditing.value, {
      spec: parseObject(planDraft.value, '分析规格'),
    })
    notice.value = '计划草案已更新'
    planEditing.value = ''
    await load()
  })
}

async function freezePlan(planId: string) {
  await act(`plan-freeze-${planId}`, async () => {
    await api.freezeResearchPlan(planId)
    notice.value = '分析计划已冻结'
    await load()
  })
}

async function runPlan(planId: string) {
  await act(`plan-run-${planId}`, async () => {
    const view = await api.runResearchPlan(planId)
    toast.ok(`已生成会话 ${view.session.session_id}`)
    await router.push(`/research/sessions/${view.session.session_id}`)
  })
}

async function createExperiment() {
  await act('experiment-create', async () => {
    if (!experimentForm.value.plan_id) throw new Error('请选择已冻结的分析计划')
    await api.createResearchExperiment({
      plan_id: experimentForm.value.plan_id,
      status: experimentForm.value.status,
      run_ids: experimentForm.value.run_ids
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean),
      outcome: parseObject(experimentForm.value.outcome, 'outcome'),
      deviation: experimentForm.value.deviation,
    })
    experimentForm.value = {
      plan_id: '',
      status: 'success',
      run_ids: '',
      outcome: '{}',
      deviation: '',
    }
    notice.value = 'Experiment 已记录'
    await load()
  })
}

async function createClaim() {
  await act('claim-create', async () => {
    await api.createResearchClaim({
      study_id: id,
      claim_type: claimForm.value.claim_type,
      wording: claimForm.value.wording,
      evidence_level: claimForm.value.evidence_level,
      evidence: parseObject(claimForm.value.evidence, 'evidence'),
    })
    claimForm.value = {
      claim_type: 'association',
      evidence_level: 'E2',
      wording: '',
      evidence: '{}',
    }
    notice.value = '断言已创建'
    await load()
  })
}

async function reviewClaim(claimId: string) {
  await act(`claim-review-${claimId}`, async () => {
    const decision = reviewDecisions.value[claimId] || 'support'
    await api.reviewResearchClaim(claimId, { decision: decision as 'support' | 'challenge' | 'reject' | 'approve' })
    notice.value = '断言审核已提交'
    await load()
  })
}

onMounted(() => {
  breadcrumbs.set([
    { label: '研究', to: '/research' },
    { label: shortId(id, 18) },
  ])
  void load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="inline-actions" style="margin-bottom: 8px">
          <RouterLink to="/research" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回研究
          </RouterLink>
        </div>
        <span class="pagehead__icon"><Icon name="flask-conical" :size="25" /></span>
        <h1 class="pagehead__title study-title">
          {{ study?.question || '研究项目' }}
        </h1>
        <p v-if="study" class="pagehead__sub inline-actions" style="gap: 8px">
          <LongId :value="study.study_id" :head="12" :tail="8" label="Study ID" />
          <span>· {{ study.status }} · D{{ study.data_class }}</span>
          <span v-if="study.pathogen_scope">· {{ study.pathogen_scope }}</span>
        </p>
      </div>
      <div class="pagehead__actions">
        <RouterLink class="btn btn--ghost" :to="`/research/studies/${id}/package`">
          <Icon name="file-text" />
          打包
        </RouterLink>
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px" role="alert">
      {{ error }}
      <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
    </div>
    <p
      v-if="!loading && [cohorts.length, plans.length, claims.length, experiments.length].some((n) => n >= STUDY_LIST_LIMIT)"
      class="card__hint"
      style="margin-bottom: 12px"
    >
      部分列表（队列/计划/断言/Experiment）仅显示最近 {{ STUDY_LIST_LIMIT }} 条（服务端上限）。
    </p>
    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 220px" /></div>

    <template v-else-if="study">
      <div class="detail-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="flask-conical" /> 研究概况</h2>
              <span class="card__hint">{{ study.status }} · D{{ study.data_class }}</span>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row"><dt>研究问题</dt><dd class="study-question">{{ study.question }}</dd></div>
                <div class="statuslist__row"><dt>病原范围</dt><dd>{{ study.pathogen_scope || '—' }}</dd></div>
                <div class="statuslist__row"><dt>数据级别</dt><dd class="mono">D{{ study.data_class }}</dd></div>
                <div class="statuslist__row"><dt>状态</dt><dd><code>{{ study.status }}</code></dd></div>
                <div v-if="study.created_at" class="statuslist__row"><dt>创建时间</dt><dd class="mono">{{ fmtTime(String(study.created_at)) }}</dd></div>
              </dl>
            </div>
          </section>

          <section v-if="readiness" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="check-circle" /> 发表就绪度</h2>
              <span class="card__hint" :class="readiness.ready ? 'ok' : 'warn'">{{ readiness.ready ? 'GATES PASSED' : 'BLOCKED' }}</span>
            </div>
            <div class="card__body">
              <div v-for="gate in readiness.gates ?? []" :key="String(gate.id)" class="gate-row">
                <div class="gate-row__head">
                  <span class="mono gate-row__id">{{ gate.id }}</span>
                  <span class="gate-row__label">{{ gate.title }}</span>
                  <span class="gate-row__state" :class="gate.ok ? 'ok' : 'warn'">
                    {{ gate.ok ? 'PASS' : 'BLOCKED' }}
                  </span>
                </div>
                <div
                  v-if="Array.isArray(gate.blockers) && gate.blockers.length"
                  class="gate-row__blockers"
                >
                  {{ gate.blockers.join('; ') }}
                </div>
              </div>
              <p v-if="readiness.debug_bypass" class="form-error" style="margin-top: 10px">
                Debug 模式：发表门已被绕过，结果仅用于开发验证。
              </p>
              <p class="card__hint" style="margin-top: 10px">{{ readiness.note }}</p>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> 队列</h2>
              <span class="card__hint">{{ cohorts.length }} 个</span>
            </div>
            <div v-if="cohorts.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>队列 ID</th><th>状态</th><th>成员数</th><th>操作</th></tr></thead>
                <tbody>
                  <tr v-for="c in cohorts" :key="c.cohort_id">
                    <td><LongId :value="c.cohort_id" :head="10" :tail="5" :copy="false" /></td>
                    <td><code>{{ c.status }}</code></td>
                    <td class="mono">{{ c.n_members ?? c.members?.length ?? '—' }}</td>
                    <td>
                      <button
                        v-if="c.status === 'draft'"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="busy === `cohort-freeze-${c.cohort_id}`"
                        @click="freezeCohort(c.cohort_id)"
                      ><Icon name="lock" :size="14" />冻结</button>
                      <span v-else class="muted card__hint">已冻结</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted" style="padding: 20px">还没有队列。</p>
            <form class="card__body form" @submit.prevent="createCohort">
              <div class="field">
                <label class="field__label" for="co-name">新建队列名称 <span class="field__optional">可选</span></label>
                <input id="co-name" v-model="cohortForm.name" class="input" placeholder="discovery" />
              </div>
              <div class="field">
                <label class="field__label" for="co-run-search">选择 run（可多选，成员可跨 run）</label>
                <label class="search-mini">
                  <Icon name="search" :size="14" />
                  <input
                    id="co-run-search"
                    v-model="runQuery"
                    type="search"
                    placeholder="按 run ID、样本编号或日期搜索…"
                  />
                </label>
                <div class="run-checklist">
                  <label v-for="run in filteredRuns" :key="run.run_id" class="run-checklist__row">
                    <input v-model="cohortForm.run_ids" type="checkbox" :value="run.run_id" />
                    <span class="run-checklist__main">
                      <strong>{{ run.started_at ? fmtTime(run.started_at) : '时间未知' }} · {{ run.strain_ids.length }} 株</strong>
                      <span class="run-checklist__samples">{{ run.strain_ids.slice(0, 4).join(', ') }}{{ run.strain_ids.length > 4 ? '…' : '' }}</span>
                    </span>
                    <code class="run-checklist__id">{{ shortId(run.run_id, 16) }}</code>
                  </label>
                  <p v-if="runsLoading || runsProgress" class="card__hint" style="padding: 10px" role="status">
                    <span v-if="runsLoading" class="spinner" />
                    {{ runsProgress || (runQuery.trim() ? '正在搜索…' : '加载运行记录…') }}
                  </p>
                  <p v-else-if="!filteredRuns.length" class="card__hint" style="padding: 10px">
                    {{
                      runQuery.trim()
                        ? '全部运行记录中没有匹配项；换个关键词试试。'
                        : '还没有可用的运行记录。'
                    }}
                  </p>
                </div>
                <p v-if="runsError" class="form-error" style="margin: 6px 0" role="alert">
                  {{ runsError }}
                  <button class="btn btn--ghost btn--sm" type="button" @click="runQuery.trim() ? searchRunsAll() : loadRunsInitial()"><Icon name="refresh-cw" :size="14" />
                    重试
                  </button>
                </p>
                <p v-if="!runQuery.trim() && runsHasMore" class="field__hint">
                  已读取最近 {{ runsLoaded }} / 共 {{ runsTotal }} 条（仅显示已完成 run）。
                  <button class="link-btn" type="button" :disabled="runsLoading" @click="loadMoreRuns"><Icon name="chevron-down" :size="14" />
                    加载更多
                  </button>
                  也可输入关键词搜索全部运行记录。
                </p>
                <p v-else-if="!runQuery.trim() && runsLoaded < runsTotal" class="field__hint">
                  当前显示最近 {{ runsLoaded }} / 共 {{ runsTotal }} 条（仅显示已完成 run）；输入关键词可搜索全部运行记录。
                </p>
                <p v-if="runQuery.trim() && runsTruncated" class="field__hint">
                  匹配超过 {{ RUN_SEARCH_MATCH_LIMIT }} 条，仅显示前 {{ RUN_SEARCH_MATCH_LIMIT }} 条；请细化关键词。
                </p>
                <p class="field__hint">仅列出已完成 run；选中 run 的全部 strain 会作为成员写入队列；已选 {{ cohortForm.run_ids.length }} 个 run。</p>
              </div>
              <div class="form__actions">
                <button class="btn btn--primary" type="submit" :disabled="busy === 'cohort-create'">
                  <span v-if="busy === 'cohort-create'" class="spinner" />
                  <Icon v-else name="plus" />
                  创建 Cohort
                </button>
              </div>
            </form>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="plans" /> 分析计划</h2>
              <span class="card__hint">{{ plans.length }} 个</span>
            </div>
            <div v-if="plans.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>计划 ID</th><th>状态</th><th>规格</th><th>操作</th></tr></thead>
                <tbody>
                  <tr v-for="p in plans" :key="p.plan_id">
                    <td>
                      <LongId :value="p.plan_id" :head="10" :tail="5" />
                    </td>
                    <td><code>{{ p.status }}</code></td>
                    <td><span class="muted">{{ planSpecSummary(p) }}</span></td>
                    <td class="inline-actions">
                      <button
                        v-if="p.status === 'draft'"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        @click="startEditPlan(p)"
                      ><Icon name="edit" :size="14" />编辑</button>
                      <button
                        v-if="p.status === 'draft'"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="busy === `plan-freeze-${p.plan_id}`"
                        @click="freezePlan(p.plan_id)"
                      ><Icon name="lock" :size="14" />冻结</button>
                      <button
                        v-else
                        class="btn btn--ghost btn--sm"
                        type="button"
                        :disabled="busy === `plan-run-${p.plan_id}`"
                        @click="runPlan(p.plan_id)"
                      ><Icon name="play" :size="14" />执行并生成会话</button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted" style="padding: 20px">还没有分析计划。</p>
            <div v-if="planEditing" class="card" style="margin: 12px 16px">
              <div class="card__body">
                <h3 class="card__title"><Icon name="plans" /> 编辑计划草案</h3>
                <p class="muted mono">{{ planEditing }}</p>
                <textarea
                  v-model="planDraft"
                  class="textarea textarea--mono"
                  rows="10"
                  spellcheck="false"
                />
                <div class="form__actions">
                  <button class="btn btn--ghost" type="button" @click="planEditing = ''"><Icon name="x" :size="14" />取消</button>
                  <button
                    class="btn btn--primary"
                    type="button"
                    :disabled="busy === 'plan-update'"
                    @click="savePlan"
                  >
                    <span v-if="busy === 'plan-update'" class="spinner" />
                    <Icon v-else name="check" />
                    保存草案
                  </button>
                </div>
              </div>
            </div>
            <form class="card__body form" @submit.prevent="createPlan">
              <div class="field">
                <label class="field__label" for="pl-cohort">冻结的 Cohort</label>
                <select id="pl-cohort" v-model="planForm.cohort_id" class="select" required>
                  <option value="">请选择</option>
                  <option v-for="c in cohorts.filter((row) => row.status === 'frozen')" :key="c.cohort_id" :value="c.cohort_id">
                    {{ c.cohort_id }} · {{ c.n_members ?? c.members?.length ?? 0 }} 成员
                  </option>
                </select>
              </div>
              <div class="field">
                <label class="field__label" for="pl-spec">分析规格（JSON）</label>
                <textarea id="pl-spec" v-model="planForm.spec" class="textarea textarea--mono" rows="7" spellcheck="false" />
                <p class="field__hint">
                  通用关联示例：<code>{"exposures":["blaKPC-33"],"outcomes":["meropenem"]}</code>；
                  旧单基因示例：<code>{"run_id":"...","gene":"...","test_name":"..."}</code>。
                </p>
              </div>
              <div class="form__actions">
                <button class="btn btn--primary" type="submit" :disabled="busy === 'plan-create'">
                  <span v-if="busy === 'plan-create'" class="spinner" />
                  <Icon v-else name="plus" />
                  创建 Plan
                </button>
              </div>
            </form>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="microscope" /> Experiment</h2>
              <span class="card__hint">{{ experiments.length }} 条</span>
            </div>
            <div v-if="experiments.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>Experiment</th><th>计划</th><th>状态</th><th>run</th><th>偏离</th></tr></thead>
                <tbody>
                  <tr v-for="e in experiments" :key="e.experiment_id">
                    <td class="mono">{{ shortId(e.experiment_id) }}</td>
                    <td class="mono">{{ shortId(e.plan_id) }}</td>
                    <td><code>{{ e.status }}</code></td>
                    <td class="mono">{{ e.run_ids.join(', ') || '—' }}</td>
                    <td>{{ e.deviation || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted" style="padding: 20px">还没有 Experiment。</p>
            <form class="card__body form" @submit.prevent="createExperiment">
              <div class="field">
                <label class="field__label" for="ex-plan">冻结计划</label>
                <select id="ex-plan" v-model="experimentForm.plan_id" class="select" required>
                  <option value="">请选择</option>
                  <option v-for="p in plans.filter((row) => row.status === 'frozen')" :key="p.plan_id" :value="p.plan_id">{{ p.plan_id }}</option>
                </select>
              </div>
              <div class="field">
                <label class="field__label" for="ex-status">状态</label>
                <select id="ex-status" v-model="experimentForm.status" class="select">
                  <option value="success">success</option>
                  <option value="failed">failed</option>
                  <option value="negative">negative</option>
                  <option value="deviated">deviated</option>
                </select>
              </div>
              <div class="field">
                <label class="field__label" for="ex-runs">run IDs <span class="field__optional">逗号分隔</span></label>
                <input id="ex-runs" v-model="experimentForm.run_ids" class="input" placeholder="run-1,run-2" />
              </div>
              <div class="field">
                <label class="field__label" for="ex-outcome">outcome（JSON）</label>
                <textarea id="ex-outcome" v-model="experimentForm.outcome" class="textarea textarea--mono" rows="3" spellcheck="false" />
              </div>
              <div class="field">
                <label class="field__label" for="ex-dev">偏离说明 <span class="field__optional">deviated 时填写</span></label>
                <input id="ex-dev" v-model="experimentForm.deviation" class="input" />
              </div>
              <div class="form__actions">
                <button class="btn btn--primary" type="submit" :disabled="busy === 'experiment-create'">
                  <span v-if="busy === 'experiment-create'" class="spinner" />
                  <Icon v-else name="plus" />
                  记录 Experiment
                </button>
              </div>
            </form>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="shield-check" /> 断言</h2>
              <span class="card__hint">{{ claims.length }} 个</span>
            </div>
            <div v-if="claims.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>断言 ID</th><th>类型</th><th>证据等级</th><th>状态</th><th>表述</th><th>证据</th><th>审核</th></tr></thead>
                <tbody>
                  <tr v-for="c in claims" :key="c.claim_id">
                    <td class="mono">
                      <RouterLink class="link-cell" :to="`/research/claims/${encodeURIComponent(c.claim_id)}`">
                        {{ shortId(c.claim_id) }}
                      </RouterLink>
                    </td>
                    <td>{{ c.claim_type }}</td>
                    <td>{{ c.evidence_level }}</td>
                    <td><code>{{ c.status }}</code></td>
                    <td class="research-question">{{ c.wording }}</td>
                    <td>
                      <a
                        v-if="claimReportUrl(c)"
                        :href="claimReportUrl(c)"
                        target="_blank"
                        rel="noopener"
                        class="link-cell"
                      >热点报告</a>
                      <RouterLink
                        v-else-if="claimSessionId(c)"
                        class="link-cell"
                        :to="`/research/sessions/${encodeURIComponent(claimSessionId(c))}`"
                      >研究会话</RouterLink>
                      <RouterLink
                        v-else-if="claimRunId(c)"
                        class="link-cell"
                        :to="`/runs/${encodeURIComponent(claimRunId(c))}`"
                      >运行记录</RouterLink>
                      <span v-else class="muted">—</span>
                    </td>
                    <td>
                      <div class="inline-actions">
                        <select v-model="reviewDecisions[c.claim_id]" class="select select--sm">
                          <option value="support">support</option>
                          <option value="challenge">challenge</option>
                          <option value="reject">reject</option>
                          <option value="approve">approve</option>
                        </select>
                        <button
                          class="btn btn--ghost btn--sm"
                          type="button"
                          :disabled="busy === `claim-review-${c.claim_id}`"
                          @click="reviewClaim(c.claim_id)"
                        ><Icon name="check" :size="14" />提交</button>
                      </div>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted" style="padding: 20px">还没有断言。</p>
            <form class="card__body form" @submit.prevent="createClaim">
              <div class="field">
                <label class="field__label" for="cl-type">类型</label>
                <select id="cl-type" v-model="claimForm.claim_type" class="select">
                  <option value="observation">observation</option>
                  <option value="association">association</option>
                  <option value="transmission">transmission</option>
                  <option value="causal">causal</option>
                  <option value="mechanism">mechanism</option>
                </select>
              </div>
              <div class="field">
                <label class="field__label" for="cl-level">证据等级</label>
                <select id="cl-level" v-model="claimForm.evidence_level" class="select">
                  <option
                    v-for="option in EVIDENCE_LEVEL_OPTIONS"
                    :key="option.value"
                    :value="option.value"
                  >
                    {{ option.label }}
                  </option>
                </select>
              </div>
              <div class="field">
                <label class="field__label" for="cl-wording">表述</label>
                <input id="cl-wording" v-model="claimForm.wording" class="input" required placeholder="blaKPC 与 meropenem 耐药相关" />
              </div>
              <div class="field">
                <label class="field__label" for="cl-evidence">evidence（JSON）</label>
                <textarea id="cl-evidence" v-model="claimForm.evidence" class="textarea textarea--mono" rows="3" spellcheck="false" />
              </div>
              <div class="form__actions">
                <button class="btn btn--primary" type="submit" :disabled="busy === 'claim-create'">
                  <span v-if="busy === 'claim-create'" class="spinner" />
                  <Icon v-else name="plus" />
                  创建断言
                </button>
              </div>
            </form>
          </section>
        </div>

        <div class="stack">
          <section class="card card--pad">
            <h2 class="card__title" style="margin-bottom: 12px"><Icon name="file-text" /> 原始研究</h2>
            <pre class="code-block">{{ jsonText(study) }}</pre>
          </section>
        </div>
      </div>
    </template>
  </div>
</template>


<style scoped>
.study-title {
  max-width: 78ch;
  overflow-wrap: anywhere;
}
.study-question {
  overflow-wrap: anywhere;
}
.gate-row {
  display: grid;
  gap: 6px;
  padding: 9px 0;
  border-bottom: 1px solid var(--border-subtle);
  font-size: var(--fs-sm);
}
.gate-row:last-of-type {
  border-bottom: 0;
}
.gate-row__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.gate-row__id {
  min-width: 34px;
  color: var(--text-3);
}
.gate-row__label {
  flex: 1 1 220px;
  color: var(--text-2);
}
.gate-row__state {
  font-weight: 600;
}
.run-checklist {
  max-height: 240px;
  overflow: auto;
  margin-top: 6px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-control);
  background: var(--surface);
}
.run-checklist__row {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 7px 10px;
  border-bottom: 1px solid var(--border-subtle);
  cursor: pointer;
}
.run-checklist__row:last-child {
  border-bottom: 0;
}
.run-checklist__row:hover {
  background: var(--surface-hover);
}
.run-checklist__main {
  display: grid;
  flex: 1;
  gap: 1px;
  min-width: 0;
}
.run-checklist__main strong {
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 600;
}
.run-checklist__samples {
  overflow: hidden;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}
.run-checklist__id {
  color: var(--text-4);
  font-size: var(--fs-2xs);
  white-space: nowrap;
}
.gate-row__blockers {
  color: var(--text-3);
  font-size: var(--fs-xs);
  overflow-wrap: anywhere;
}
.gate-row .ok {
  color: var(--st-ok, #227a4b);
}
.gate-row .warn {
  color: var(--st-fail, #a33);
}
</style>
