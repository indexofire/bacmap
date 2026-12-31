<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import LongId from '../components/LongId.vue'
import RunPicker from '../components/RunPicker.vue'
import { api } from '../api'
import type {
  ResearchClaim,
  ResearchCohort,
  ResearchHotspot,
  ResearchPlan,
  ResearchSession,
  ResearchStudy,
} from '../types'
import { fmtTime, shortId } from '../lib/format'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useToast } from '../composables/useToast'

const toast = useToast()
const router = useRouter()
const { hasPermission } = useAuth()
const canWrite = computed(() => hasPermission('research.write'))
const loadGuard = useLatestRequest()
let unmounted = false
const tabs = [
  { key: 'hotspots', label: '研究热点', icon: 'flame' },
  { key: 'sessions', label: '会话', icon: 'chart' },
  { key: 'studies', label: '项目', icon: 'flask-conical' },
  { key: 'cohorts', label: '队列', icon: 'layers' },
  { key: 'plans', label: '计划', icon: 'plans' },
  { key: 'claims', label: '断言', icon: 'shield-check' },
] as const
type ResearchTabKey = (typeof tabs)[number]['key']
const LIST_LIMIT = 200
const SECTION_LABELS: Record<ResearchTabKey, string> = {
  hotspots: '研究热点',
  sessions: '会话',
  studies: '项目',
  cohorts: '队列',
  plans: '计划',
  claims: '断言',
}
const active = ref<ResearchTabKey>('sessions')
const filtersOpen = ref(false)
const createPanel = ref<'project' | 'session' | null>(null)

const hotspots = ref<ResearchHotspot[]>([])
const sessions = ref<ResearchSession[]>([])
const studies = ref<ResearchStudy[]>([])
const cohorts = ref<ResearchCohort[]>([])
const plans = ref<ResearchPlan[]>([])
const claims = ref<ResearchClaim[]>([])
const loading = ref(true)
const refreshing = ref(false)
const loadedOnce = ref(false)
const busy = ref(false)
const error = ref('')
const sectionErrors = ref<Partial<Record<ResearchTabKey, string>>>({})
const serverTotals = ref<Partial<Record<ResearchTabKey, number>>>({})

const form = ref({
  run_id: '',
  gene: '',
  test_name: '',
  profile: 'research',
  study_id: '',
  note: '',
})
const studyForm = ref({
  question: '',
  pathogen_scope: '',
  data_class: 2,
})
const studyBusy = ref(false)
const sessionMode = ref<'legacy' | 'generic'>('legacy')
const genericForm = ref({
  cohort_id: '',
  study_id: '',
  profile: 'research',
  note: '',
  multiple_testing: true,
  exposures: [{ kind: 'gene', name: '', value: '' }],
  outcomes: [{ test_name: '' }],
})

function addExposure() {
  genericForm.value.exposures.push({ kind: 'gene', name: '', value: '' })
}

function removeExposure(index: number) {
  if (genericForm.value.exposures.length <= 1) return
  genericForm.value.exposures.splice(index, 1)
}

function syncStudyFromCohort() {
  const cohort = cohorts.value.find((row) => row.cohort_id === genericForm.value.cohort_id)
  if (cohort?.study_id) genericForm.value.study_id = cohort.study_id
}

function addOutcome() {
  genericForm.value.outcomes.push({ test_name: '' })
}

function removeOutcome(index: number) {
  if (genericForm.value.outcomes.length <= 1) return
  genericForm.value.outcomes.splice(index, 1)
}

function openCreate(panel: 'project' | 'session') {
  if (!canWrite.value) return
  createPanel.value = panel
}

const counts = computed<Record<ResearchTabKey, number>>(() => ({
  hotspots: hotspots.value.length,
  sessions: sessions.value.length,
  studies: studies.value.length,
  cohorts: cohorts.value.length,
  plans: plans.value.length,
  claims: claims.value.length,
}))

function kpiValue(key: ResearchTabKey): string {
  const total = serverTotals.value[key]
  if (typeof total === 'number') return String(total)
  const loaded = counts.value[key]
  return loaded >= LIST_LIMIT ? `${loaded}+` : String(loaded)
}

function kpiTitle(key: ResearchTabKey): string {
  if (typeof serverTotals.value[key] === 'number') return '来自服务端全库统计'
  return counts.value[key] >= LIST_LIMIT
    ? `列表接口最多返回最近 ${LIST_LIMIT} 条，实际总数可能更大`
    : '当前已加载列表计数'
}

const activeError = computed(() => sectionErrors.value[active.value] || '')
const activeCapped = computed(() => counts.value[active.value] >= LIST_LIMIT)

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

function failureText(reason: unknown): string {
  return reason instanceof Error ? reason.message : '加载失败'
}

async function load() {
  const token = loadGuard.next()
  if (!loadedOnce.value) loading.value = true
  else refreshing.value = true
  try {
    const results = await Promise.allSettled([
      api.listResearchHotspots(LIST_LIMIT),
      api.listResearchSessions(LIST_LIMIT),
      api.listResearchStudies(LIST_LIMIT),
      api.listResearchCohorts(undefined, LIST_LIMIT),
      api.listResearchPlans(undefined, LIST_LIMIT),
      api.listResearchClaims(undefined, LIST_LIMIT),
      api.stats(),
    ])
    if (unmounted || !loadGuard.isCurrent(token)) return
    const errors: Partial<Record<ResearchTabKey, string>> = {}
    const [hs, se, st, co, pl, cl, statsRes] = results
    if (hs.status === 'fulfilled') hotspots.value = hs.value
    else errors.hotspots = failureText(hs.reason)
    if (se.status === 'fulfilled') sessions.value = se.value
    else errors.sessions = failureText(se.reason)
    if (st.status === 'fulfilled') studies.value = st.value
    else errors.studies = failureText(st.reason)
    if (co.status === 'fulfilled') cohorts.value = co.value
    else errors.cohorts = failureText(co.reason)
    if (pl.status === 'fulfilled') plans.value = pl.value
    else errors.plans = failureText(pl.reason)
    if (cl.status === 'fulfilled') claims.value = cl.value
    else errors.claims = failureText(cl.reason)
    if (statsRes.status === 'fulfilled') {
      const research = statsRes.value?.research
      if (research && typeof research === 'object') {
        serverTotals.value = {
          sessions: research.sessions,
          studies: research.studies,
          cohorts: research.cohorts,
          claims: research.claims,
        }
      }
    }
    sectionErrors.value = errors
    const errorEntries = Object.entries(errors) as Array<[ResearchTabKey, string]>
    error.value = errorEntries.length
      ? `部分研究数据加载失败：${errorEntries
          .map(([key, detail]) => `${SECTION_LABELS[key]}（${detail}）`)
          .join('；')}`
      : ''
    loadedOnce.value = true
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) {
      loading.value = false
      refreshing.value = false
    }
  }
}

async function createStudy() {
  if (studyBusy.value || !canWrite.value) return
  studyBusy.value = true
  error.value = ''
  try {
    const study = await api.createResearchStudy({
      question: studyForm.value.question.trim(),
      pathogen_scope: studyForm.value.pathogen_scope.trim(),
      data_class: Number(studyForm.value.data_class),
    })
    if (unmounted) return
    toast.ok(`研究项目已创建：${study.study_id}`)
    studyForm.value = { question: '', pathogen_scope: '', data_class: 2 }
    await router.push(`/research/studies/${encodeURIComponent(study.study_id)}`)
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '创建研究项目失败'
  } finally {
    if (!unmounted) studyBusy.value = false
  }
}

async function createSession() {
  if (busy.value || !canWrite.value) return
  busy.value = true
  error.value = ''
  try {
    let view
    if (sessionMode.value === 'legacy') {
      view = await api.createResearchSession({
        run_id: form.value.run_id,
        gene: form.value.gene,
        test_name: form.value.test_name,
        profile: form.value.profile,
        study_id: form.value.study_id || '',
        note: form.value.note,
      })
      if (unmounted) return
      form.value = {
        run_id: '',
        gene: '',
        test_name: '',
        profile: 'research',
        study_id: '',
        note: '',
      }
    } else {
      if (!genericForm.value.cohort_id) {
        throw new Error('请选择 Cohort（可跨多个 run）')
      }
      const exposures = genericForm.value.exposures
        .filter((row) => row.name.trim() || row.value.trim())
        .map((row) => ({
          kind: row.kind,
          name: row.name.trim(),
          value: row.value.trim(),
        }))
      const outcomes = genericForm.value.outcomes
        .filter((row) => row.test_name.trim())
        .map((row) => ({ test_name: row.test_name.trim() }))
      const spec = {
        analysis_type: 'association',
        cohort_id: genericForm.value.cohort_id,
        exposures,
        outcomes,
        multiple_testing: genericForm.value.multiple_testing ? 'bh' : 'none',
      }
      view = await api.createResearchSession({
        analysis_type: 'association',
        spec,
        cohort_id: genericForm.value.cohort_id,
        study_id: genericForm.value.study_id,
        profile: genericForm.value.profile,
        note: genericForm.value.note,
      })
      if (unmounted) return
      genericForm.value = {
        cohort_id: '',
        study_id: '',
        profile: 'research',
        note: '',
        multiple_testing: true,
        exposures: [{ kind: 'gene', name: '', value: '' }],
        outcomes: [{ test_name: '' }],
      }
    }
    toast.ok(`研究会话已创建：${view.session.session_id}`)
    await router.push(`/research/sessions/${encodeURIComponent(view.session.session_id)}`)
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '创建会话失败'
  } finally {
    if (!unmounted) busy.value = false
  }
}
onMounted(() => void load())
onBeforeUnmount(() => {
  unmounted = true
  loadGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <span class="pagehead__overline"><Icon name="flask-conical" :size="14" /> 工作台</span>
        <h1 class="pagehead__title">研究</h1>
        <p class="pagehead__sub">
          AMR 关联会话、研究、队列、计划与断言，全部可追溯到证据链；不做因果或机制推断。
        </p>
        <p class="research-flow">
          <span>研究项目</span><Icon name="chevron-right" :size="12" />
          <span>队列</span><Icon name="chevron-right" :size="12" />
          <span>分析计划</span><Icon name="chevron-right" :size="12" />
          <span>研究会话</span><Icon name="chevron-right" :size="12" />
          <span>断言</span>
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading || refreshing" @click="load">
          <span v-if="refreshing" class="spinner" />
          <Icon v-else name="refresh-cw" />
          刷新
        </button>
        <RouterLink class="btn btn--ghost" to="/research/worklist">
          <Icon name="inbox" />
          待办
        </RouterLink>
        <RouterLink class="btn btn--ghost" to="/research/hotspots">
          <Icon name="flame" />
          研究热点
        </RouterLink>
        <RouterLink class="btn btn--ghost" to="/research/references">
          <Icon name="book-open" />
          文献库
        </RouterLink>
        <button v-if="canWrite" class="btn btn--ghost" type="button" @click="openCreate('session')">
          <Icon name="plus" />
          新建会话
        </button>
        <button v-if="canWrite" class="btn btn--primary" type="button" @click="openCreate('project')">
          <Icon name="plus" />
          新建项目
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="kpi-grid research-kpi-ribbon" aria-label="研究模块统计">
      <button
        v-for="tab in tabs"
        :key="tab.key"
        type="button"
        class="kpi kpi--link research-kpi-tab"
        :class="{ 'is-active': active === tab.key }"
        :aria-pressed="active === tab.key"
        @click="active = tab.key"
      >
        <span class="kpi__label">
          <Icon :name="tab.icon" :size="14" />
          {{ tab.label }}
        </span>
        <strong class="kpi__value" :title="kpiTitle(tab.key)">{{ kpiValue(tab.key) }}</strong>
      </button>
    </section>
    <p class="card__hint research-kpi-note">
      会话/项目/队列/断言计数优先取自服务端全库统计；热点/计划列表接口不返回总数，超过
      {{ LIST_LIMIT }} 条时以 N+ 显示且仅加载最近 {{ LIST_LIMIT }} 条。
    </p>

    <section class="card">
      <div class="filters filters--toolbar">
        <button
          class="btn btn--ghost btn--sm filters__toggle"
          type="button"
          :aria-expanded="filtersOpen"
          @click="filtersOpen = !filtersOpen"
        >
          <Icon name="sliders" :size="13" />
          {{ SECTION_LABELS[active] }}
        </button>
        <div class="filters__group filters__scroll" :class="{ 'is-open': filtersOpen }">
          <button
            v-for="tab in tabs"
            :key="tab.key"
            type="button"
            class="chip"
            :class="{ 'is-active': active === tab.key }"
            @click="active = tab.key; filtersOpen = false"
          >
            <Icon :name="tab.icon" :size="13" />
            {{ tab.label }}
            <span class="chip__count">{{ kpiValue(tab.key) }}</span>
          </button>
        </div>
        <span class="filter-spacer" />
        <span class="card__hint filters__count">
          {{ SECTION_LABELS[active] }} · 已加载 {{ counts[active] }} 条
        </span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>

      <template v-else>
        <div v-if="activeError" class="form-error" style="margin: 12px 16px" role="alert">
          {{ SECTION_LABELS[active] }}加载失败：{{ activeError }}
          <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
        </div>
        <p v-if="activeCapped" class="card__hint" style="padding: 10px 18px 0; margin: 0">
          仅显示最近 {{ LIST_LIMIT }} 条（服务端接口上限，更早记录请通过搜索或 ID 入口访问）。
        </p>
        <div v-if="active === 'hotspots'">
          <div v-if="hotspots.length" class="table-wrap">
            <table class="table">
              <thead><tr><th>热点</th><th>研究问题</th><th class="num">查询器</th><th class="num">命中</th><th class="num">未读</th><th>更新时间</th></tr></thead>
              <tbody>
                <tr
                  v-for="h in hotspots"
                  :key="h.hotspot_id"
                  class="row-click"
                  tabindex="0"
                  @click="goRow($event, `/research/hotspots/${h.hotspot_id}`)"
                  @keydown.enter="goRow($event, `/research/hotspots/${h.hotspot_id}`)"
                >
                  <td data-label="热点">
                    <RouterLink class="link-cell" :to="`/research/hotspots/${h.hotspot_id}`">
                      <strong>{{ h.title }}</strong>
                    </RouterLink>
                  </td>
                  <td data-label="研究问题" class="research-wrap">{{ h.question || '—' }}</td>
                  <td data-label="查询器" class="num">{{ h.queryer_count }}</td>
                  <td data-label="命中" class="num">{{ h.match_count }}</td>
                  <td data-label="未读" class="num">
                    <span v-if="h.unread_count" class="nav-link__count nav-link__count--alert">{{ h.unread_count }}</span>
                    <span v-else class="muted">—</span>
                  </td>
                  <td data-label="更新时间"><span class="mono muted">{{ fmtTime(h.updated_at) }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState
            v-else
            title="还没有研究热点"
            hint="研究热点由一个持续关注的问题和 1–N 个查询器组成；新分析完成后会自动重新匹配。"
            icon="flask-conical"
          />
        </div>

        <div v-else-if="active === 'sessions'">
          <div v-if="sessions.length" class="table-wrap">
            <table class="table">
              <thead><tr><th>会话 ID</th><th>运行记录</th><th>暴露 × 结局</th><th>分析类型</th><th>治理 Profile</th><th>状态</th><th>创建时间</th></tr></thead>
              <tbody>
                <tr
                  v-for="s in sessions"
                  :key="s.session_id"
                  class="row-click"
                  tabindex="0"
                  @click="goRow($event, `/research/sessions/${s.session_id}`)"
                  @keydown.enter="goRow($event, `/research/sessions/${s.session_id}`)"
                >
                  <td data-label="会话 ID">
                    <RouterLink class="link-cell" :to="`/research/sessions/${s.session_id}`">
                      <LongId :value="s.session_id" :head="9" :tail="4" :copy="false" />
                    </RouterLink>
                  </td>
                  <td data-label="运行记录">
                    <span class="mono muted" :title="s.run_id">{{ shortId(s.run_id, 16) }}</span>
                  </td>
                  <td data-label="暴露 × 结局" class="research-wrap">{{ s.gene }} × {{ s.test_name }}</td>
                  <td data-label="分析类型"><code>{{ s.analysis_type || 'association' }}</code></td>
                  <td data-label="治理 Profile"><code>{{ s.profile }}</code></td>
                  <td data-label="状态"><code>{{ s.status }}</code><span v-if="s.label" class="muted"> · {{ s.label }}</span></td>
                  <td data-label="创建时间"><span class="mono muted">{{ fmtTime(s.created_at) }}</span></td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else title="还没有研究会话" hint="先点右上角「新建项目」创建研究项目，再新建会话生成分析草案。" icon="chart" />
        </div>

        <div v-else-if="active === 'studies'">
          <div v-if="studies.length" class="table-wrap">
            <table class="table">
              <thead><tr><th>研究项目</th><th>研究问题</th><th>状态</th><th class="num">数据级别</th></tr></thead>
              <tbody>
                <tr
                  v-for="s in studies"
                  :key="s.study_id"
                  class="row-click"
                  tabindex="0"
                  @click="goRow($event, `/research/studies/${s.study_id}`)"
                  @keydown.enter="goRow($event, `/research/studies/${s.study_id}`)"
                >
                  <td data-label="研究项目">
                    <RouterLink class="link-cell" :to="`/research/studies/${s.study_id}`">
                      <LongId :value="s.study_id" :head="10" :tail="4" :copy="false" />
                    </RouterLink>
                  </td>
                  <td data-label="研究问题" class="research-wrap">{{ s.question }}</td>
                  <td data-label="状态"><code>{{ s.status }}</code></td>
                  <td data-label="数据级别" class="num">D{{ s.data_class }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else title="还没有 Study" hint="点右上角「新建项目」创建第一个 Study。" icon="plans" />
        </div>

        <div v-else-if="active === 'cohorts'">
          <div v-if="cohorts.length" class="table-wrap">
            <table class="table">
              <thead><tr><th>队列 ID</th><th>研究项目</th><th>状态</th><th class="num">成员数</th></tr></thead>
              <tbody>
                <tr v-for="c in cohorts" :key="c.cohort_id">
                  <td data-label="队列 ID"><LongId :value="c.cohort_id" :head="9" :tail="4" :copy="false" /></td>
                  <td data-label="研究项目"><LongId :value="c.study_id" :head="10" :tail="4" :copy="false" /></td>
                  <td data-label="状态"><code>{{ c.status }}</code></td>
                  <td data-label="成员数" class="num">{{ c.n_members ?? c.members?.length ?? '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else title="还没有 Cohort" hint="在 Study 页面创建并冻结队列。" icon="records" />
        </div>

        <div v-else-if="active === 'plans'">
          <div v-if="plans.length" class="table-wrap">
            <table class="table">
              <thead><tr><th>计划 ID</th><th>研究项目</th><th>状态</th></tr></thead>
              <tbody>
                <tr v-for="p in plans" :key="p.plan_id">
                  <td data-label="计划 ID"><LongId :value="p.plan_id" :head="9" :tail="4" :copy="false" /></td>
                  <td data-label="研究项目"><LongId :value="p.study_id" :head="10" :tail="4" :copy="false" /></td>
                  <td data-label="状态"><code>{{ p.status }}</code></td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else title="还没有 AnalysisPlan" hint="在 Study 页面创建并冻结分析计划。" icon="plans" />
        </div>

        <div v-else>
          <div v-if="claims.length" class="table-wrap">
            <table class="table">
              <thead><tr><th>断言 ID</th><th>类型</th><th>证据等级</th><th>状态</th><th>表述</th></tr></thead>
              <tbody>
                <tr v-for="c in claims" :key="c.claim_id">
                  <td data-label="断言 ID"><LongId :value="c.claim_id" :head="9" :tail="4" :copy="false" /></td>
                  <td data-label="类型">{{ c.claim_type }}</td>
                  <td data-label="证据等级"><code>{{ c.evidence_level }}</code></td>
                  <td data-label="状态"><code>{{ c.status }}</code></td>
                  <td data-label="表述" class="research-wrap">{{ c.wording }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState v-else title="还没有 Claim" hint="Claim 需要 Study 与证据链支持。" icon="check-circle" />
        </div>
      </template>
    </section>

    <section class="card card--pad research-tools">
      <div>
        <h2 class="card__title"><Icon name="sliders" /> 研究工具</h2>
        <p class="card__hint" style="margin-top: 4px">系统发育规划与多变量 logistic 回归仍在迁移中。</p>
      </div>
      <div class="inline-actions">
        <RouterLink class="btn btn--ghost btn--sm" to="/research/phylo"><Icon name="plans" /> 系统发育</RouterLink>
        <RouterLink class="btn btn--ghost btn--sm" to="/research/stats"><Icon name="chart" /> Logistic</RouterLink>
      </div>
    </section>

    <Teleport to="body">
      <template v-if="createPanel && canWrite">
        <div class="overlay" @click="createPanel = null" />
        <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="research-drawer-title">
          <div class="drawer__head">
            <div>
              <h2 id="research-drawer-title" class="drawer__title">
                {{ createPanel === 'project' ? '新建研究项目' : '新建研究会话' }}
              </h2>
              <p class="card__hint" style="margin-top: 2px">
                {{ createPanel === 'project'
                  ? '先定义研究问题与数据边界；创建后进入项目页管理队列、计划与断言。'
                  : '从已有 run 生成分析草案；通用模式读取 Cohort，可跨多个 run。' }}
              </p>
            </div>
            <button class="icon-btn" type="button" aria-label="关闭" @click="createPanel = null">
              <Icon name="x" />
            </button>
          </div>
          <div class="drawer__body">
            <div v-if="error" class="form-error" style="margin-bottom: 12px">{{ error }}</div>
            <div v-if="createPanel === 'project'">
              <section class="card card--pad">
                <form class="form" @submit.prevent="createStudy">
                  <div class="field">
                    <label class="field__label" for="study-question">研究问题</label>
                    <textarea
                      id="study-question"
                      v-model="studyForm.question"
                      class="textarea"
                      rows="3"
                      required
                      placeholder="例如：blaKPC 是否与肺炎克雷伯菌 meropenem 耐药相关？"
                    />
                  </div>
                  <div class="field">
                    <label class="field__label" for="study-pathogen">
                      病原范围 <span class="field__optional">可选</span>
                    </label>
                    <input
                      id="study-pathogen"
                      v-model="studyForm.pathogen_scope"
                      class="input"
                      placeholder="例如 KPN / Klebsiella pneumoniae"
                    />
                  </div>
                  <div class="field">
                    <label class="field__label" for="study-dclass">数据级别</label>
                    <select id="study-dclass" v-model.number="studyForm.data_class" class="select">
                      <option :value="0">D0 · 公开知识</option>
                      <option :value="1">D1 · 聚合统计</option>
                      <option :value="2">D2 · 单株结果（默认）</option>
                      <option :value="3">D3 · 本地敏感数据</option>
                      <option :value="4">D4 · 个人信息</option>
                    </select>
                  </div>
                  <div class="form__actions">
                    <button class="btn btn--primary" type="submit" :disabled="studyBusy">
                      <span v-if="studyBusy" class="spinner" />
                      <Icon v-else name="plus" />
                      创建研究项目
                    </button>
                  </div>
                </form>
              </section>
            </div>
            <div v-else>
              <section class="card card--pad">
                <div class="session-mode">
                  <button
                    type="button"
                    class="chip"
                    :class="{ 'is-active': sessionMode === 'legacy' }"
                    @click="sessionMode = 'legacy'"
                  >
                    快速单基因
                  </button>
                  <button
                    type="button"
                    class="chip"
                    :class="{ 'is-active': sessionMode === 'generic' }"
                    @click="sessionMode = 'generic'"
                  >
                    通用关联
                  </button>
                </div>

                <form v-if="sessionMode === 'legacy'" class="form" @submit.prevent="createSession">
                  <div class="field">
                    <label class="field__label" for="r-run">运行记录</label>
                    <RunPicker v-model="form.run_id" />
                  </div>
                  <div class="field">
                    <label class="field__label" for="r-gene">基因</label>
                    <input id="r-gene" v-model="form.gene" class="input" required placeholder="例如 blaKPC-33" />
                  </div>
                  <div class="field">
                    <label class="field__label" for="r-test">表型检测</label>
                    <input id="r-test" v-model="form.test_name" class="input" required placeholder="例如 meropenem" />
                  </div>
                  <div class="field">
                    <label class="field__label" for="r-profile">治理 Profile</label>
                    <select id="r-profile" v-model="form.profile" class="select">
                      <option value="open-test">open-test</option>
                      <option value="research">research</option>
                      <option value="publication">publication</option>
                    </select>
                  </div>
                  <div class="field">
                    <label class="field__label" for="r-study">关联 Study <span class="field__optional">可选</span></label>
                    <select id="r-study" v-model="form.study_id" class="select">
                      <option value="">不关联</option>
                      <option v-for="s in studies" :key="s.study_id" :value="s.study_id">{{ s.study_id }} · {{ s.question }}</option>
                    </select>
                  </div>
                  <div class="field">
                    <label class="field__label" for="r-note">研究说明 <span class="field__optional">可选</span></label>
                    <textarea id="r-note" v-model="form.note" class="textarea" rows="3" />
                  </div>
                  <div class="form__actions">
                    <button class="btn btn--primary" type="submit" :disabled="busy">
                      <span v-if="busy" class="spinner" />
                      <Icon v-else name="plus" />
                      生成草案
                    </button>
                  </div>
                </form>

                <form v-else class="form" @submit.prevent="createSession">
                  <div class="field">
                    <label class="field__label" for="g-cohort">数据范围（Cohort，可跨 run）</label>
                    <select
                      id="g-cohort"
                      v-model="genericForm.cohort_id"
                      class="select"
                      required
                      @change="syncStudyFromCohort"
                    >
                      <option value="">请选择 Cohort</option>
                      <option v-for="c in cohorts" :key="c.cohort_id" :value="c.cohort_id">
                        {{ shortId(c.cohort_id) }} · {{ c.name || '未命名队列' }} · {{ c.status }} · {{ c.n_members ?? c.members?.length ?? 0 }} 成员
                      </option>
                    </select>
                    <p v-if="!cohorts.length" class="field__hint">
                      还没有 Cohort；请先在 Study 项目页创建并冻结队列。
                    </p>
                  </div>

                  <div class="field">
                    <label class="field__label">暴露变量</label>
                    <div v-for="(row, index) in genericForm.exposures" :key="`e-${index}`" class="generic-row">
                      <select v-model="row.kind" class="select generic-row__kind">
                        <option value="gene">基因</option>
                        <option value="plasmid">质粒</option>
                        <option value="serotype">血清型</option>
                        <option value="mlst_st">MLST ST</option>
                        <option value="species">物种</option>
                        <option value="metadata">元数据</option>
                      </select>
                      <input
                        v-model="row.name"
                        class="input"
                        :placeholder="row.kind === 'metadata' ? '字段名，如 sample_source' : row.kind === 'gene' ? '基因名，如 blaKPC-33' : '变量名（可选）'"
                      />
                      <input
                        v-if="!['gene', 'plasmid'].includes(row.kind)"
                        v-model="row.value"
                        class="input"
                        placeholder="取值，如 clinical / O3:K6"
                      />
                      <button class="icon-btn" type="button" title="删除暴露" @click="removeExposure(index)">
                        <Icon name="x" :size="13" />
                      </button>
                    </div>
                    <button class="btn btn--ghost btn--sm" type="button" @click="addExposure">
                      <Icon name="plus" /> 添加暴露变量
                    </button>
                  </div>

                  <div class="field">
                    <label class="field__label">结局表型</label>
                    <div v-for="(row, index) in genericForm.outcomes" :key="`o-${index}`" class="generic-row">
                      <input
                        v-model="row.test_name"
                        class="input"
                        placeholder="药敏检测名，如 meropenem"
                      />
                      <button class="icon-btn" type="button" title="删除表型" @click="removeOutcome(index)">
                        <Icon name="x" :size="13" />
                      </button>
                    </div>
                    <button class="btn btn--ghost btn--sm" type="button" @click="addOutcome">
                      <Icon name="plus" /> 添加表型
                    </button>
                  </div>

                  <label class="field field--inline">
                    <input v-model="genericForm.multiple_testing" type="checkbox" />
                    <span>多重比较校正（Benjamini–Hochberg q 值）</span>
                  </label>

                  <div class="field">
                    <label class="field__label" for="g-profile">治理 Profile</label>
                    <select id="g-profile" v-model="genericForm.profile" class="select">
                      <option value="open-test">open-test</option>
                      <option value="research">research</option>
                      <option value="publication">publication</option>
                    </select>
                  </div>
                  <div class="field">
                    <label class="field__label" for="g-study">关联 Study <span class="field__optional">可选</span></label>
                    <select id="g-study" v-model="genericForm.study_id" class="select">
                      <option value="">不关联</option>
                      <option v-for="s in studies" :key="s.study_id" :value="s.study_id">{{ s.study_id }} · {{ s.question }}</option>
                    </select>
                  </div>
                  <div class="field">
                    <label class="field__label" for="g-note">研究说明 <span class="field__optional">可选</span></label>
                    <textarea id="g-note" v-model="genericForm.note" class="textarea" rows="3" />
                  </div>
                  <div class="form__actions">
                    <button class="btn btn--primary" type="submit" :disabled="busy">
                      <span v-if="busy" class="spinner" />
                      <Icon v-else name="plus" />
                      生成通用草案
                    </button>
                  </div>
                </form>
              </section>
            </div>
          </div>
        </aside>
      </template>
    </Teleport>
  </div>
</template>

<style scoped>
.research-flow {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 10px;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  letter-spacing: 0.04em;
}

.research-wrap {
  max-width: 46ch;
  overflow-wrap: anywhere;
  white-space: normal;
}

.research-kpi-ribbon {
  grid-template-columns: repeat(6, minmax(0, 1fr));
  margin-bottom: var(--sp-3);
}

.research-kpi-tab {
  width: 100%;
  text-align: left;
  font: inherit;
}

.research-kpi-tab.is-active {
  background: var(--surface);
  box-shadow: inset 0 -2px 0 var(--accent);
}

.research-kpi-tab.is-active .kpi__label,
.research-kpi-tab.is-active .kpi__label .icon {
  color: var(--accent);
}

.research-kpi-note {
  margin: 0 0 var(--sp-5);
}

.research-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: var(--sp-5);
}

.drawer__body .card {
  padding: 0;
  border: 0;
  background: transparent;
}

.drawer__body .card__body,
.drawer__body .card__head {
  padding-left: 0;
  padding-right: 0;
}

.session-mode {
  display: flex;
  gap: 6px;
  margin-bottom: 12px;
}

.generic-row {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
}

.generic-row__kind {
  max-width: 110px;
}

.field--inline {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-direction: row;
  color: var(--text-2);
  font-size: var(--fs-sm);
}

.field--inline input {
  accent-color: var(--accent);
}

@media (max-width: 1100px) {
  .research-kpi-ribbon {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .research-kpi-ribbon {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
