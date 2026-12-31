<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { api } from '../api'
import { useLatestRequest } from '../composables/useLatestRequest'
import type { ResearchWorklist } from '../types'
import { fmtTime, shortId, taskTypeIcon, taskTypeLabel } from '../lib/format'

const loadGuard = useLatestRequest()
let unmounted = false
const data = ref<ResearchWorklist | null>(null)
const loading = ref(true)
const error = ref('')

type WorklistFilter = 'all' | 'claims' | 'plans' | 'hotspots' | 'imports' | 'task_approvals'
const sectionFilter = ref<WorklistFilter>('all')
const filtersOpen = ref(false)

const totals = computed(() => data.value?.totals ?? null)

const kpiItems = computed(() => {
  const t = totals.value
  if (!t) return []
  return [
    {
      key: 'claims' as const,
      label: '待审核 Claim',
      value: t.claims,
      icon: 'shield-check',
      tone: t.claims > 0 ? 'kpi--await kpi--alert' : 'kpi--await',
    },
    {
      key: 'plans' as const,
      label: '计划草案',
      value: t.plans,
      icon: 'plans',
      tone: 'kpi--running',
    },
    {
      key: 'hotspots' as const,
      label: '热点未读',
      value: t.hotspots,
      icon: 'flame',
      tone: t.hotspots > 0 ? 'kpi--await kpi--alert' : 'kpi--await',
    },
    {
      key: 'imports' as const,
      label: '导入提案',
      value: t.imports,
      icon: 'upload',
      tone: 'kpi--ok',
    },
    {
      key: 'task_approvals' as const,
      label: '任务审批',
      value: t.task_approvals,
      icon: 'tasks',
      tone: t.task_approvals > 0 ? 'kpi--fail kpi--alert' : 'kpi--fail',
    },
  ]
})

function toggleSection(key: WorklistFilter) {
  sectionFilter.value = sectionFilter.value === key ? 'all' : key
}

function showSection(key: Exclude<WorklistFilter, 'all'>): boolean {
  return sectionFilter.value === 'all' || sectionFilter.value === key
}

const activeSectionEmpty = computed(() => {
  const current = data.value
  const filter = sectionFilter.value
  if (!current || filter === 'all') return false
  return current[filter].length === 0
})

async function load() {
  const token = loadGuard.next()
  loading.value = true
  error.value = ''
  try {
    const result = await api.researchWorklist()
    if (unmounted || !loadGuard.isCurrent(token)) return
    data.value = result
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载待办失败'
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) loading.value = false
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
        <div class="detail-back-row">
          <RouterLink to="/research" class="detail-back">
            <Icon name="arrow-left" :size="13" />
            返回研究
          </RouterLink>
        </div>
        <span class="pagehead__overline"><Icon name="clipboard-list" :size="14" /> 工作台</span>
        <h1 class="pagehead__title">待办中心</h1>
        <p class="pagehead__sub">
          汇总待审核 Claim、计划草案、热点未读、导入提案与任务审批；只显示当前账号有权限查看的项目。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" /> 刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section v-if="totals" class="kpi-grid worklist-kpi-ribbon" aria-label="待办分类统计">
      <button
        v-for="item in kpiItems"
        :key="item.key"
        type="button"
        class="kpi kpi--link worklist-kpi-btn"
        :class="[item.tone, { 'is-active': sectionFilter === item.key }]"
        :aria-pressed="sectionFilter === item.key"
        @click="toggleSection(item.key)"
      >
        <span class="kpi__label">
          <Icon :name="item.icon" :size="14" />
          {{ item.label }}
        </span>
        <strong class="kpi__value">{{ item.value }}</strong>
      </button>
    </section>

    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 240px" /></div>

    <template v-else-if="data">
      <div v-if="data.totals.total === 0" class="card">
        <EmptyState title="没有待办" hint="新的 Claim、计划草案、热点命中或导入提案会出现在这里。" icon="inbox" />
      </div>

      <template v-else>
        <section class="card worklist-toolbar">
          <div class="filters filters--toolbar">
            <button
              class="btn btn--ghost btn--sm filters__toggle"
              type="button"
              :aria-expanded="filtersOpen"
              @click="filtersOpen = !filtersOpen"
            >
              <Icon name="sliders" :size="13" />
              分类筛选
              <span v-if="sectionFilter !== 'all'" class="chip__count">1</span>
            </button>
            <div class="filters__group filters__scroll" :class="{ 'is-open': filtersOpen }">
              <button
                type="button"
                class="chip"
                :class="{ 'is-active': sectionFilter === 'all' }"
                @click="sectionFilter = 'all'; filtersOpen = false"
              >
                全部待办
                <span class="chip__count">{{ data.totals.total }}</span>
              </button>
              <button
                v-for="item in kpiItems"
                :key="item.key"
                type="button"
                class="chip"
                :class="{ 'is-active': sectionFilter === item.key }"
                @click="sectionFilter = item.key; filtersOpen = false"
              >
                <Icon :name="item.icon" :size="13" />
                {{ item.label }}
                <span class="chip__count">{{ item.value }}</span>
              </button>
            </div>
            <span class="filter-spacer" />
            <span class="card__hint filters__count">共 {{ data.totals.total }} 项待处理</span>
          </div>
        </section>

        <div v-if="activeSectionEmpty" class="card">
          <EmptyState
            title="该分类暂无待办"
            hint="点击「全部待办」或其他分类查看其余待处理事项。"
            icon="inbox"
          />
        </div>

        <div v-else class="stack">
          <section v-if="showSection('claims') && data.claims.length" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="shield-check" /> 待审核 Claim</h2><span class="card__hint">{{ data.claims.length }} 个</span></div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>Claim</th><th>Study</th><th>表述</th><th>等级</th><th>状态</th><th>创建时间</th></tr></thead>
                <tbody>
                  <tr v-for="claim in data.claims" :key="claim.claim_id">
                    <td data-label="Claim"><RouterLink class="link-cell mono" :to="`/research/claims/${encodeURIComponent(claim.claim_id)}`">{{ shortId(claim.claim_id) }}</RouterLink></td>
                    <td data-label="Study"><RouterLink class="link-cell mono" :to="`/research/studies/${encodeURIComponent(claim.study_id)}`">{{ shortId(claim.study_id) }}</RouterLink></td>
                    <td data-label="表述" class="research-wrap">{{ claim.wording }}</td>
                    <td data-label="等级"><code>{{ claim.evidence_level }}</code></td>
                    <td data-label="状态"><code>{{ claim.status }}</code></td>
                    <td data-label="创建时间" class="mono muted">{{ fmtTime(claim.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section v-if="showSection('plans') && data.plans.length" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="plans" /> 计划草案</h2><span class="card__hint">{{ data.plans.length }} 个</span></div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>计划</th><th>Study</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead>
                <tbody>
                  <tr v-for="plan in data.plans" :key="plan.plan_id">
                    <td data-label="计划" class="mono">{{ shortId(plan.plan_id) }}</td>
                    <td data-label="Study"><RouterLink class="link-cell mono" :to="`/research/studies/${encodeURIComponent(plan.study_id)}`">{{ shortId(plan.study_id) }}</RouterLink></td>
                    <td data-label="状态"><code>{{ plan.status }}</code></td>
                    <td data-label="创建时间" class="mono muted">{{ fmtTime(plan.created_at as string) }}</td>
                    <td data-label="操作"><RouterLink class="btn btn--ghost btn--sm" :to="`/research/studies/${encodeURIComponent(plan.study_id)}`"><Icon name="arrow-right" :size="14" />去 Study 复核</RouterLink></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section v-if="showSection('hotspots') && data.hotspots.length" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="flame" /> 热点未读</h2><span class="card__hint">{{ data.hotspots.length }} 个</span></div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>热点</th><th>问题</th><th class="num">未读</th><th>更新时间</th></tr></thead>
                <tbody>
                  <tr v-for="hotspot in data.hotspots" :key="hotspot.hotspot_id">
                    <td data-label="热点"><RouterLink class="link-cell" :to="`/research/hotspots/${encodeURIComponent(hotspot.hotspot_id)}`"><strong>{{ hotspot.title }}</strong></RouterLink></td>
                    <td data-label="问题" class="research-wrap">{{ hotspot.question || '—' }}</td>
                    <td data-label="未读" class="num"><span class="nav-link__count nav-link__count--alert">{{ hotspot.unread_count }}</span></td>
                    <td data-label="更新时间" class="mono muted">{{ fmtTime(hotspot.updated_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section v-if="showSection('imports') && data.imports.length" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="upload" /> 导入提案</h2><span class="card__hint">{{ data.imports.length }} 个</span></div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>文件</th><th>类型</th><th>提交人</th><th>状态</th><th>时间</th></tr></thead>
                <tbody>
                  <tr v-for="job in data.imports" :key="job.job_id">
                    <td data-label="文件"><RouterLink class="link-cell" to="/imports">{{ job.filename }}</RouterLink></td>
                    <td data-label="类型"><code>{{ job.kind || 'import' }}</code></td>
                    <td data-label="提交人">{{ job.created_by }}</td>
                    <td data-label="状态"><code>{{ job.status }}</code></td>
                    <td data-label="时间" class="mono muted">{{ fmtTime(job.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section v-if="showSection('task_approvals') && data.task_approvals.length" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="shield-check" /> 任务审批</h2><span class="card__hint">{{ data.task_approvals.length }} 个</span></div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>任务</th><th>类型</th><th>提交人</th><th>状态</th><th>创建时间</th></tr></thead>
                <tbody>
                  <tr v-for="task in data.task_approvals" :key="task.task_id">
                    <td data-label="任务"><RouterLink class="link-cell mono" :to="`/tasks/${encodeURIComponent(task.task_id)}`">{{ shortId(task.task_id) }}</RouterLink></td>
                    <td data-label="类型">
                      <span class="task-type-chip task-type-chip--compact">
                        <span class="task-type-chip__icon"><Icon :name="taskTypeIcon(task.task_type)" :size="12" /></span>
                        {{ taskTypeLabel(task.task_type) }}
                      </span>
                    </td>
                    <td data-label="提交人">{{ task.submitted_by }}</td>
                    <td data-label="状态"><StatusBadge :state="task.state" /></td>
                    <td data-label="创建时间" class="mono muted">{{ fmtTime(task.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>
        </div>
      </template>
    </template>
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

.worklist-kpi-ribbon {
  grid-template-columns: repeat(5, minmax(0, 1fr));
}

.worklist-kpi-btn {
  width: 100%;
  text-align: left;
  font: inherit;
}

.worklist-kpi-btn.is-active {
  background: var(--surface);
  box-shadow: inset 0 -2px 0 var(--accent);
}

.worklist-toolbar {
  margin-bottom: var(--sp-5);
  overflow: hidden;
}

.worklist-toolbar .filters {
  border-bottom: 0;
}

.research-wrap {
  max-width: 46ch;
  overflow-wrap: anywhere;
  white-space: normal;
}

@media (max-width: 1100px) {
  .worklist-kpi-ribbon {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .worklist-kpi-ribbon {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
