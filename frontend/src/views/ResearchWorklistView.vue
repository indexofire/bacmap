<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { api } from '../api'
import type { ResearchWorklist } from '../types'
import { fmtTime, shortId, taskTypeIcon, taskTypeLabel } from '../lib/format'

const data = ref<ResearchWorklist | null>(null)
const loading = ref(true)
const error = ref('')

const totals = computed(() => data.value?.totals ?? null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = await api.researchWorklist()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载待办失败'
  } finally {
    loading.value = false
  }
}

onMounted(() => void load())
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="crumbs">
          <RouterLink to="/research" class="muted">研究</RouterLink>
          <Icon name="chevron-right" :size="12" />
          <span>待办中心</span>
        </div>
        <span class="pagehead__icon"><Icon name="clipboard-list" :size="25" /></span>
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

    <section v-if="totals" class="worklist-kpis">
      <div class="worklist-kpi">
        <span class="worklist-kpi__label"><span class="worklist-kpi__icon"><Icon name="shield-check" :size="15" /></span>待审核 Claim</span>
        <strong>{{ totals.claims }}</strong>
      </div>
      <div class="worklist-kpi">
        <span class="worklist-kpi__label"><span class="worklist-kpi__icon"><Icon name="plans" :size="15" /></span>计划草案</span>
        <strong>{{ totals.plans }}</strong>
      </div>
      <div class="worklist-kpi">
        <span class="worklist-kpi__label"><span class="worklist-kpi__icon"><Icon name="flame" :size="15" /></span>热点未读</span>
        <strong>{{ totals.hotspots }}</strong>
      </div>
      <div class="worklist-kpi">
        <span class="worklist-kpi__label"><span class="worklist-kpi__icon"><Icon name="upload" :size="15" /></span>导入提案</span>
        <strong>{{ totals.imports }}</strong>
      </div>
      <div class="worklist-kpi">
        <span class="worklist-kpi__label"><span class="worklist-kpi__icon"><Icon name="tasks" :size="15" /></span>任务审批</span>
        <strong>{{ totals.task_approvals }}</strong>
      </div>
    </section>

    <div v-if="loading" class="card"><div class="card__body"><div class="skeleton" style="height: 240px" /></div></div>

    <template v-else-if="data">
      <div v-if="data.totals.total === 0" class="card">
        <EmptyState title="没有待办" hint="新的 Claim、计划草案、热点命中或导入提案会出现在这里。" icon="inbox" />
      </div>

      <section v-if="data.claims.length" class="card" style="margin-bottom: 16px">
        <div class="card__head"><h2 class="card__title"><Icon name="shield-check" /> 待审核 Claim</h2><span class="card__hint">{{ data.claims.length }} 个</span></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>Claim</th><th>Study</th><th>表述</th><th>等级</th><th>状态</th><th>创建时间</th></tr></thead>
            <tbody>
              <tr v-for="claim in data.claims" :key="claim.claim_id">
                <td><RouterLink class="link-cell mono" :to="`/research/claims/${encodeURIComponent(claim.claim_id)}`">{{ shortId(claim.claim_id) }}</RouterLink></td>
                <td><RouterLink class="link-cell mono" :to="`/research/studies/${encodeURIComponent(claim.study_id)}`">{{ shortId(claim.study_id) }}</RouterLink></td>
                <td class="research-wrap">{{ claim.wording }}</td>
                <td><code>{{ claim.evidence_level }}</code></td>
                <td><code>{{ claim.status }}</code></td>
                <td class="mono muted">{{ fmtTime(claim.created_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="data.plans.length" class="card" style="margin-bottom: 16px">
        <div class="card__head"><h2 class="card__title"><Icon name="plans" /> 计划草案</h2><span class="card__hint">{{ data.plans.length }} 个</span></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>计划</th><th>Study</th><th>状态</th><th>创建时间</th><th>操作</th></tr></thead>
            <tbody>
              <tr v-for="plan in data.plans" :key="plan.plan_id">
                <td class="mono">{{ shortId(plan.plan_id) }}</td>
                <td><RouterLink class="link-cell mono" :to="`/research/studies/${encodeURIComponent(plan.study_id)}`">{{ shortId(plan.study_id) }}</RouterLink></td>
                <td><code>{{ plan.status }}</code></td>
                <td class="mono muted">{{ fmtTime(plan.created_at as string) }}</td>
                <td><RouterLink class="btn btn--ghost btn--sm" :to="`/research/studies/${encodeURIComponent(plan.study_id)}`"><Icon name="arrow-right" :size="14" />去 Study 复核</RouterLink></td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="data.hotspots.length" class="card" style="margin-bottom: 16px">
        <div class="card__head"><h2 class="card__title"><Icon name="flame" /> 热点未读</h2><span class="card__hint">{{ data.hotspots.length }} 个</span></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>热点</th><th>问题</th><th>未读</th><th>更新时间</th></tr></thead>
            <tbody>
              <tr v-for="hotspot in data.hotspots" :key="hotspot.hotspot_id">
                <td><RouterLink class="link-cell" :to="`/research/hotspots/${encodeURIComponent(hotspot.hotspot_id)}`"><strong>{{ hotspot.title }}</strong></RouterLink></td>
                <td class="research-wrap">{{ hotspot.question || '—' }}</td>
                <td><span class="nav-link__count nav-link__count--alert">{{ hotspot.unread_count }}</span></td>
                <td class="mono muted">{{ fmtTime(hotspot.updated_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="data.imports.length" class="card" style="margin-bottom: 16px">
        <div class="card__head"><h2 class="card__title"><Icon name="upload" /> 导入提案</h2><span class="card__hint">{{ data.imports.length }} 个</span></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>文件</th><th>类型</th><th>提交人</th><th>状态</th><th>时间</th></tr></thead>
            <tbody>
              <tr v-for="job in data.imports" :key="job.job_id">
                <td><RouterLink class="link-cell" to="/imports">{{ job.filename }}</RouterLink></td>
                <td><code>{{ job.kind || 'import' }}</code></td>
                <td>{{ job.created_by }}</td>
                <td><code>{{ job.status }}</code></td>
                <td class="mono muted">{{ fmtTime(job.created_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="data.task_approvals.length" class="card">
        <div class="card__head"><h2 class="card__title"><Icon name="shield-check" /> 任务审批</h2><span class="card__hint">{{ data.task_approvals.length }} 个</span></div>
        <div class="table-wrap">
          <table class="table">
            <thead><tr><th>任务</th><th>类型</th><th>提交人</th><th>状态</th><th>创建时间</th></tr></thead>
            <tbody>
              <tr v-for="task in data.task_approvals" :key="task.task_id">
                <td><RouterLink class="link-cell mono" :to="`/tasks/${encodeURIComponent(task.task_id)}`">{{ shortId(task.task_id) }}</RouterLink></td>
                <td>
                  <span class="task-type-chip task-type-chip--compact">
                    <span class="task-type-chip__icon"><Icon :name="taskTypeIcon(task.task_type)" :size="12" /></span>
                    {{ taskTypeLabel(task.task_type) }}
                  </span>
                </td>
                <td>{{ task.submitted_by }}</td>
                <td><StatusBadge :state="task.state" /></td>
                <td class="mono muted">{{ fmtTime(task.created_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.worklist-kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 10px;
  margin-bottom: var(--sp-4);
}
.worklist-kpi {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 14px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-card);
  background: var(--surface);
  color: var(--text-2);
  box-shadow: var(--card-shadow, none);
}
.worklist-kpi__label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: var(--fs-xs);
}
.worklist-kpi__icon {
  display: inline-grid;
  width: 28px;
  height: 28px;
  flex: none;
  border-radius: 9px;
  background: var(--accent-soft);
  color: var(--accent);
  place-items: center;
}
.worklist-kpi:nth-child(2) .worklist-kpi__icon {
  background: var(--st-running-bg);
  color: var(--st-running-dot);
}
.worklist-kpi:nth-child(3) .worklist-kpi__icon {
  background: var(--st-await-bg);
  color: var(--st-await-dot);
}
.worklist-kpi:nth-child(4) .worklist-kpi__icon {
  background: var(--st-ok-bg);
  color: var(--st-ok-dot);
}
.worklist-kpi:nth-child(5) .worklist-kpi__icon {
  background: var(--st-fail-bg);
  color: var(--st-fail-dot);
}
.worklist-kpi strong {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: var(--fs-lg);
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.03em;
}
.research-wrap {
  max-width: 46ch;
  overflow-wrap: anywhere;
  white-space: normal;
}
</style>
