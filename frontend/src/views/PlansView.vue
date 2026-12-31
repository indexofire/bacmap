<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import PlanBadge from '../components/PlanBadge.vue'
import EmptyState from '../components/EmptyState.vue'
import { api } from '../api'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useTableSort } from '../composables/useTableSort'
import { sortRows } from '../lib/sortRows'
import type { PlanRecord, PlanTask } from '../types'
import { fmtRelative, fmtTime, shortId } from '../lib/format'
import { planIntent } from '../lib/plans'

const router = useRouter()
const requestGuard = useLatestRequest()
let unmounted = false
const LIST_LIMIT = 200
const plans = ref<PlanRecord[]>([])
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const filter = ref<'all' | 'pending' | 'done'>('all')


function taskSamples(task: PlanTask): number {
  const value = task.samples
  return Array.isArray(value) ? value.length : 0
}

function totalSamples(plan: PlanRecord): number {
  return plan.tasks.reduce((sum, task) => sum + taskSamples(task), 0)
}

const counts = computed(() => ({
  all: plans.value.length,
  pending: plans.value.filter((p) => p.state === 'awaiting_confirmation').length,
}))

type PlanSortKey = 'created_at' | 'updated_at' | 'state' | 'intent'
const PLAN_SORTS: { key: PlanSortKey; label: string }[] = [
  { key: 'created_at', label: '创建时间' },
  { key: 'updated_at', label: '更新时间' },
  { key: 'state', label: '状态' },
  { key: 'intent', label: '意图' },
]
const { sort: planSort, order: planOrder, changeSort: applyPlanSort } = useTableSort<PlanSortKey>(
  'bacmap-plans-sort',
  'created_at',
  'desc',
)
if (!PLAN_SORTS.some((option) => option.key === planSort.value)) {
  planSort.value = 'created_at'
}

function onPlanSortSelect(event: Event) {
  const next = (event.target as HTMLSelectElement).value as PlanSortKey
  if (!PLAN_SORTS.some((option) => option.key === next)) return
  if (next !== planSort.value) applyPlanSort(next)
}

function togglePlanOrder() {
  applyPlanSort(planSort.value)
}

const filtered = computed(() => {
  const rows =
    filter.value === 'pending'
      ? plans.value.filter((p) => p.state === 'awaiting_confirmation')
      : filter.value === 'done'
        ? plans.value.filter((p) => p.state !== 'awaiting_confirmation')
        : plans.value
  const sortable = rows.map((plan) => ({ ...plan, intent: planIntent(plan) }))
  return sortRows(sortable, planSort.value, planOrder.value, 'plan_id')
})

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

function planPath(plan: PlanRecord): string {
  return `/plans/${encodeURIComponent(plan.plan_id)}?version=${plan.version}`
}

async function load(initial = false) {
  const token = requestGuard.next()
  if (initial) loading.value = true
  else refreshing.value = true
  error.value = ''
  try {
    const items = await api.listPlans(LIST_LIMIT)
    if (unmounted || !requestGuard.isCurrent(token)) return
    plans.value = items
  } catch (err) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载计划失败'
  } finally {
    if (!unmounted && requestGuard.isCurrent(token)) {
      loading.value = false
      refreshing.value = false
    }
  }
}

onMounted(() => void load(true))
onBeforeUnmount(() => {
  unmounted = true
  requestGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="plans" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title">计划</h1>
        <p class="pagehead__sub">外部智能体创建计划，人在这里审阅版本、参数与哈希后确认提交。</p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading || refreshing" @click="load()">
          <span v-if="refreshing" class="spinner" />
          <Icon v-else name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="card">
      <div class="filters filters--toolbar plans-toolbar">
        <div class="filters__scroll">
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
        <span class="filters__spacer" />
        <label class="filters__sort plans-sort">
          排序
          <select :value="planSort" class="select plans-sort__select" @change="onPlanSortSelect">
            <option v-for="option in PLAN_SORTS" :key="option.key" :value="option.key">
              {{ option.label }}
            </option>
          </select>
          <button
            type="button"
            class="btn btn--ghost btn--sm"
            :title="planOrder === 'desc' ? '当前降序，点击切换升序' : '当前升序，点击切换降序'"
            @click="togglePlanOrder"
          >
            <Icon :name="planOrder === 'desc' ? 'arrow-down' : 'arrow-up'" />
            {{ planOrder === 'desc' ? '降序' : '升序' }}
          </button>
        </label>
        <span class="card__hint filters__count">{{ filtered.length }} 条</span>
      </div>

      <p v-if="!loading && plans.length >= LIST_LIMIT" class="card__hint plans-limit-note">
        仅显示最近 {{ LIST_LIMIT }} 条计划（服务端计划列表上限，更早版本可通过计划链接或待办入口访问）。
      </p>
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
              <span class="planlist__intent">{{ planIntent(plan) }}</span>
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
            <Icon :name="plan.state === 'awaiting_confirmation' ? 'shield-check' : 'eye'" />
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
.plans-toolbar {
  border-radius: var(--r-card) var(--r-card) 0 0;
}

.plans-sort {
  flex: none;
  white-space: nowrap;
}

.plans-sort__select {
  width: auto;
  min-width: 108px;
  min-height: 30px;
  height: 30px;
  padding: 0 28px 0 10px;
}

.plans-limit-note {
  margin: 0;
  padding: 10px 20px 0;
}

.planlist {
  list-style: none;
  margin: 0;
  padding: 0;
}

.planlist__row {
  display: flex;
  align-items: center;
  gap: var(--sp-4);
  padding: 15px 20px;
  border-bottom: 1px solid var(--border-subtle);
  cursor: pointer;
  transition: background-color var(--t-micro) var(--ease-out);
}

.planlist__row:hover,
.planlist__row:focus-visible {
  background: var(--surface-hover);
}

.planlist__row:last-child {
  border-bottom: 0;
}

.planlist__row--pending {
  box-shadow: inset 3px 0 0 var(--st-await-dot);
}

.planlist__main {
  flex: 1;
  min-width: 0;
}

.planlist__top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-2);
}

.planlist__intent {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 520;
  letter-spacing: -0.01em;
}

.planlist__version {
  font-size: var(--fs-xs);
  color: var(--text-3);
}

.planlist__meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-3);
  margin-top: 4px;
  font-size: var(--fs-xs);
  color: var(--text-3);
}

@media (max-width: 640px) {
  .plans-sort {
    flex-wrap: wrap;
  }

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
  font-size: var(--fs-sm);
  line-height: 1.55;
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
