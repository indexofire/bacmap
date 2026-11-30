<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PlanBadge from '../components/PlanBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import { api } from '../api'
import type { PlanRecord, PlanTask } from '../types'
import { fmtRelative, fmtTime, shortId } from '../lib/format'

const router = useRouter()
const plans = ref<PlanRecord[]>([])
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const filter = ref<'all' | 'pending' | 'done'>('all')

const TASK_LABELS: Record<string, string> = {
  analyze: '分析',
  reanalyze: '重分析',
  curate: '本地库构建',
  mine: '挖掘',
  write: '写作',
  research: '研究',
}

function taskSamples(task: PlanTask): number {
  const value = task.samples
  return Array.isArray(value) ? value.length : 0
}

/** 一行说清「这个计划要做什么」——此前列表只有 plan_id/hash，24 行完全不可区分。 */
function intent(plan: PlanRecord): string {
  return plan.tasks
    .map((task) => {
      const label = TASK_LABELS[task.task_type] ?? task.task_type
      const n = taskSamples(task)
      return n ? `${label} · ${n} 个样本` : label
    })
    .join(' + ')
}

function totalSamples(plan: PlanRecord): number {
  return plan.tasks.reduce((sum, task) => sum + taskSamples(task), 0)
}

const counts = computed(() => ({
  all: plans.value.length,
  pending: plans.value.filter((p) => p.state === 'awaiting_confirmation').length,
}))

const filtered = computed(() => {
  const sorted = plans.value.slice().sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
  if (filter.value === 'pending') return sorted.filter((p) => p.state === 'awaiting_confirmation')
  if (filter.value === 'done') return sorted.filter((p) => p.state !== 'awaiting_confirmation')
  return sorted
})

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

function planPath(plan: PlanRecord): string {
  return `/plans/${plan.plan_id}?version=${plan.version}`
}

async function load(initial = false) {
  if (initial) loading.value = true
  else refreshing.value = true
  error.value = ''
  try {
    plans.value = await api.listPlans(100)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载计划失败'
  } finally {
    loading.value = false
    refreshing.value = false
  }
}

onMounted(() => void load(true))
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <h1 class="pagehead__title">计划</h1>
        <p class="pagehead__sub">外部智能体创建计划，人在这里审阅版本、参数与哈希后确认提交。</p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="refreshing" @click="load()">
          <span v-if="refreshing" class="spinner" />
          <Icon v-else name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="card">
      <div class="filters">
        <button
          type="button"
          class="chip"
          :class="{ 'is-active': filter === 'all' }"
          @click="filter = 'all'"
        >
          全部 <span class="chip__count">{{ counts.all }}</span>
        </button>
        <button
          type="button"
          class="chip"
          :class="{ 'is-active': filter === 'pending' }"
          @click="filter = 'pending'"
        >
          待确认 <span class="chip__count">{{ counts.pending }}</span>
        </button>
        <button
          type="button"
          class="chip"
          :class="{ 'is-active': filter === 'done' }"
          @click="filter = 'done'"
        >
          已处理
        </button>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 200px" /></div>

      <ul v-else-if="filtered.length" class="planlist">
        <li
          v-for="plan in filtered"
          :key="`${plan.plan_id}-${plan.version}`"
          class="planlist__row"
          :class="{ 'planlist__row--pending': plan.state === 'awaiting_confirmation' }"
          tabindex="0"
          @click="goRow($event, planPath(plan))"
          @keydown.enter="goRow($event, planPath(plan))"
        >
          <div class="planlist__main">
            <div class="planlist__top">
              <span class="planlist__intent">{{ intent(plan) }}</span>
              <PlanBadge :state="plan.state" />
              <span class="planlist__version mono">v{{ plan.version }}</span>
            </div>
            <div
              class="planlist__meta"
              :title="`计划 ${plan.plan_id}\n哈希 ${plan.plan_hash}\n创建者 ${plan.created_by}`"
            >
              <span>{{ fmtTime(plan.created_at) }}</span>
              <span class="muted">{{ fmtRelative(plan.created_at) }}</span>
              <span v-if="totalSamples(plan)" class="muted">
                {{ totalSamples(plan) }} 个样本引用
              </span>
              <span class="mono muted">{{ shortId(plan.plan_id, 10) }}</span>
            </div>
            <p v-if="plan.rationale" class="planlist__why">{{ plan.rationale }}</p>
          </div>
          <RouterLink class="btn btn--ghost btn--sm planlist__action" :to="planPath(plan)">
            {{ plan.state === 'awaiting_confirmation' ? '审查并确认' : '查看' }}
          </RouterLink>
        </li>
      </ul>

      <EmptyState
        v-else-if="!plans.length"
        title="还没有计划"
        hint="外部智能体通过 MCP 创建计划后，会在这里等待人工确认。下一步：让 Harness 提交计划。"
        icon="plans"
      />
      <EmptyState v-else title="没有符合条件的计划" hint="调整筛选条件或换个关键词。" icon="plans" />
    </section>
  </div>
</template>

<style scoped>
.planlist {
  list-style: none;
  margin: 0;
  padding: 0;
}
.planlist__row {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border-bottom: 1px solid var(--border-subtle);
  cursor: pointer;
  transition: background-color var(--t-micro) ease-out;
}
.planlist__row:hover,
.planlist__row:focus-visible {
  background: var(--surface-hover);
}
.planlist__row:last-child {
  border-bottom: 0;
}
.planlist__row--pending {
  box-shadow: inset 2px 0 0 var(--st-await-dot);
}
.planlist__main {
  flex: 1;
  min-width: 0;
}
.planlist__top {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
}
.planlist__intent {
  font-size: var(--fs-body);
  font-weight: 600;
  color: var(--text-1);
}
.planlist__version {
  font-size: var(--fs-caption);
  color: var(--text-3);
}
.planlist__meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-top: 3px;
  font-size: var(--fs-caption);
  color: var(--text-3);
}
@media (max-width: 640px) {
  .planlist__row {
    flex-direction: column;
    align-items: stretch;
    gap: 10px;
    padding: var(--sp-3) var(--sp-4);
  }
  .planlist__meta {
    flex-wrap: nowrap;
    overflow: hidden;
    white-space: nowrap;
    text-overflow: ellipsis;
  }
  .planlist__meta > span:nth-child(n + 4) {
    display: none;
  }
  .planlist__action {
    align-self: flex-end;
  }
}
.planlist__why {
  margin: 6px 0 0;
  font-size: var(--fs-caption);
  color: var(--text-2);
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.planlist__action {
  flex-shrink: 0;
}
</style>
