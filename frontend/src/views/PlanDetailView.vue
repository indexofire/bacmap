<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import CopyButton from '../components/CopyButton.vue'
import Icon from '../components/Icon.vue'
import PlanBadge from '../components/PlanBadge.vue'
import { api } from '../api'
import type { PlanRecord } from '../types'
import { fmtTime, jsonText, shortId } from '../lib/format'
import { planIntent } from '../lib/plans'
import { useToast } from '../composables/useToast'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useAuth } from '../composables/useAuth'
import { useEventFeed } from '../composables/useEventFeed'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const toast = useToast()
const breadcrumbs = useBreadcrumbs()
const { auth, hasPermission } = useAuth()
const requestGuard = useLatestRequest()
const id = String(route.params.id)
const version = computed(() => {
  const raw = Array.isArray(route.query.version) ? route.query.version[0] : route.query.version
  if (!raw) return undefined
  const num = Number(raw)
  return Number.isInteger(num) && num > 0 ? num : undefined
})

const plan = ref<PlanRecord | null>(null)
const {
  visibleEvents,
  total: eventTotal,
  hasMoreOlder,
  loadOlder,
  reset: resetEvents,
  refresh: refreshEvents,
} = useEventFeed({ planId: id, displayLimit: 200 })
const eventError = ref('')
const loading = ref(true)
const error = ref('')
const actionError = ref('')
const submitting = ref(false)

const confirmer = ref('')
const rejectReason = ref('')
const reviewed = ref(false)
const rejectOpen = ref(false)
const rejectField = ref<HTMLInputElement>()
let unmounted = false
let rejectFocusRaf: number | null = null

function clearRejectFocusRaf() {
  if (rejectFocusRaf !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(rejectFocusRaf)
  }
  rejectFocusRaf = null
}

function resetReviewState() {
  clearRejectFocusRaf()
  reviewed.value = false
  rejectOpen.value = false
  rejectReason.value = ''
  actionError.value = ''
}

const hashPrefix = computed(() => plan.value?.plan_hash.slice(0, 12) ?? '')
const canConfirm = computed(() => hasPermission('plan.confirm'))

/** 标题用人话意图：`重分析 · 24 个样本`（与计划列表同一套说法）。 */
const intent = computed(() => (plan.value ? planIntent(plan.value) : ''))

type ParamKind = 'text' | 'mono' | 'code' | 'samples' | 'run' | 'list' | 'nested'

interface ParamRow {
  key: string
  label: string
  kind: ParamKind
  text: string
  list: string[]
  value: unknown
}

interface TaskCard {
  index: number
  type: string
  raw: string
  rows: ParamRow[]
}

const paramLabels: Record<string, string> = {
  task_type: '类型',
  samples: '样本',
  fasta_dir: 'FASTA 目录',
  fastq_dir: 'FASTQ 目录',
  species: '物种',
  pipeline: '分析流程模板',
  skip_steps: '省略步骤',
  tool_params: '工具参数覆盖',
  input_assumptions: '输入前提与调参说明',
  species_mode: '物种鉴定模式',
  species_escalation: '物种鉴定自动升档',
  species_mode_max: '升档上限',
  species_db: '指定 gside 数据库',
  taxonomy_validation: 'CheckM2 + GTDB-Tk 验证',
  annotation: '基因组注释',
  resource_profile: '主机资源档位',
  analysis: '分析',
  analysis_type: '分析类型',
  method: '方法',
  run_id: '运行 ID',
  sandbox_image: '沙箱镜像',
  image: '统计镜像',
  input_data_class: '输入数据级别',
  panel_databases: '筛查数据库',
  input_paths: '输入路径',
  input_files: '输入文件',
  objective: '目标',
  script: '脚本',
  draft: '成稿',
  known_citations: '已知引用',
  scope: '范围',
  gene: '基因',
  test_name: '检验',
  profile: '配置档',
  note: '备注',
  data_path: '数据路径',
  outcome: '结局',
  treatment: '处理',
  predictors: '预测变量',
  confounders: '混杂因素',
  group: '分组',
  time: '时间变量',
  event: '事件变量',
  alpha: '显著性水平',
}

const paramOrder = [
  'task_type',
  'samples',
  'fasta_dir',
  'fastq_dir',
  'species',
  'pipeline',
  'skip_steps',
  'tool_params',
  'input_assumptions',
  'species_mode',
  'species_escalation',
  'species_mode_max',
  'species_db',
  'taxonomy_validation',
  'annotation',
  'resource_profile',
  'analysis',
  'analysis_type',
  'method',
  'run_id',
  'sandbox_image',
  'image',
  'input_data_class',
  'panel_databases',
  'input_paths',
  'input_files',
  'objective',
  'script',
  'draft',
  'known_citations',
  'scope',
  'gene',
  'test_name',
  'profile',
  'note',
  'data_path',
  'outcome',
  'treatment',
  'predictors',
  'confounders',
  'group',
  'time',
  'event',
  'alpha',
]

function asText(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  return jsonText(value)
}

function asList(value: unknown): string[] {
  if (Array.isArray(value)) return value.map((item) => asText(item))
  if (typeof value === 'string' && value.trim()) return [value.trim()]
  return []
}

function buildRow(key: string, value: unknown): ParamRow {
  const label = paramLabels[key] ?? key
  if (key === 'samples') {
    return { key, label, kind: 'samples', text: '', list: asList(value), value }
  }
  if (key === 'run_id') {
    return { key, label, kind: 'run', text: asText(value), list: [], value }
  }
  if (
    key === 'input_paths' ||
    key === 'input_files' ||
    key === 'known_citations' ||
    key === 'panel_databases' ||
    key === 'skip_steps' ||
    key === 'input_assumptions'
  ) {
    return { key, label, kind: 'list', text: '', list: asList(value), value }
  }
  if (key === 'script' || key === 'draft') {
    return { key, label, kind: 'code', text: asText(value), list: [], value }
  }
  if (value !== null && typeof value === 'object') {
    return { key, label, kind: 'nested', text: '', list: [], value }
  }
  const mono =
    key === 'task_type' ||
    key === 'sandbox_image' ||
    key === 'image' ||
    key === 'input_data_class' ||
    key.endsWith('_dir') ||
    key.endsWith('_path')
  return { key, label, kind: mono ? 'mono' : 'text', text: asText(value), list: [], value }
}

const _HIDE_WHEN_EMPTY = new Set(['skip_steps', 'tool_params', 'input_assumptions'])

function isEmptyOptional(key: string, value: unknown): boolean {
  if (!_HIDE_WHEN_EMPTY.has(key)) return false
  if (value === null || value === undefined) return true
  if (Array.isArray(value)) return value.length === 0
  if (typeof value === 'object') return Object.keys(value as Record<string, unknown>).length === 0
  return false
}

const taskCards = computed<TaskCard[]>(() => {
  const tasks = plan.value?.tasks ?? []
  return tasks.map((task, index) => {
    const keys = Object.keys(task).filter((key) => !isEmptyOptional(key, task[key]))
    const ordered = [
      ...paramOrder.filter((key) => keys.includes(key)),
      ...keys.filter((key) => !paramOrder.includes(key)),
    ]
    return {
      index,
      type: task.task_type,
      raw: jsonText(task),
      rows: ordered.map((key) => buildRow(key, task[key])),
    }
  })
})

async function load() {
  if (unmounted) return
  const token = requestGuard.next()
  loading.value = true
  error.value = ''
  try {
    const [planResult, eventResult] = await Promise.allSettled([
      api.getPlan(id, version.value),
      refreshEvents(),
    ])
    if (unmounted || !requestGuard.isCurrent(token)) return
    if (planResult.status === 'rejected') throw planResult.reason
    plan.value = planResult.value
    if (eventResult.status === 'fulfilled') {
      eventError.value = ''
    } else {
      eventError.value =
        eventResult.reason instanceof Error ? eventResult.reason.message : '加载计划事件失败'
    }
  } catch (err) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载计划失败'
  } finally {
    if (!unmounted && requestGuard.isCurrent(token)) loading.value = false
  }
}

watch(version, () => {
  resetReviewState()
  void load()
})

async function confirmPlan() {
  const current = plan.value
  if (!current || submitting.value) return
  if (!canConfirm.value) {
    actionError.value = '当前账号无权确认计划'
    return
  }
  // 走查（v1.10.63）：原先要求手抄哈希前 12 位，旁边还有「填入当前」一键——
  // 纯仪式性摩擦，既不提升安全又制造挫败感。改为显式勾选「我已核对」+
  // 服务端仍校验 plan_hash（客户端始终发送当前版本哈希）。
  if (!reviewed.value) {
    actionError.value = '请先勾选「我已核对参数与哈希」'
    return
  }
  submitting.value = true
  actionError.value = ''
  try {
    const updated = await api.confirmPlan(current.plan_id, {
      version: current.version,
      plan_hash: current.plan_hash,
      confirmer: confirmer.value.trim() || 'web',
    })
    if (unmounted) return
    plan.value = updated
    toast.ok('计划已确认并提交')
    await load()
  } catch (err) {
    if (unmounted) return
    actionError.value = err instanceof Error ? err.message : '确认失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}

function openReject() {
  if (submitting.value) return
  if (!canConfirm.value) {
    actionError.value = '当前账号无权拒绝计划'
    return
  }
  actionError.value = ''
  rejectOpen.value = true
  clearRejectFocusRaf()
  if (typeof requestAnimationFrame === 'function') {
    rejectFocusRaf = requestAnimationFrame(() => {
      rejectFocusRaf = null
      if (!unmounted) rejectField.value?.focus()
    })
  }
}

async function rejectPlan() {
  const current = plan.value
  if (!current || submitting.value) return
  if (!canConfirm.value) {
    actionError.value = '当前账号无权拒绝计划'
    return
  }
  if (!rejectReason.value.trim()) {
    actionError.value = '拒绝理由不能为空'
    return
  }
  submitting.value = true
  actionError.value = ''
  try {
    const updated = await api.rejectPlan(current.plan_id, {
      version: current.version,
      reason: rejectReason.value.trim(),
    })
    if (unmounted) return
    plan.value = updated
    rejectOpen.value = false
    toast.ok('计划已拒绝')
    await load()
  } catch (err) {
    if (unmounted) return
    actionError.value = err instanceof Error ? err.message : '拒绝失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}

onBeforeUnmount(() => {
  unmounted = true
  clearRejectFocusRaf()
  requestGuard.invalidate()
  resetEvents()
})

onMounted(async () => {
  breadcrumbs.set([
    { label: '计划', to: '/plans' },
    { label: shortId(id, 18) },
  ])
  confirmer.value = auth.value?.username || auth.value?.operator || ''
  await load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="detail-back-row">
          <RouterLink to="/plans" class="detail-back">
            <Icon name="arrow-left" :size="13" />
            返回计划
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="plans" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title inline-actions" style="gap: 12px">
          {{ plan ? intent : '计划详情' }}
          <PlanBadge v-if="plan" :state="plan.state" />
          <span v-if="plan" class="mono pagehead__version">v{{ plan.version }}</span>
        </h1>
        <p class="pagehead__sub inline-actions" style="gap: 8px">
          <span class="mono" :title="plan?.plan_id ?? ''">
            {{ plan ? shortId(plan.plan_id, 22) : '' }}
          </span>
          <CopyButton v-if="plan" :value="plan.plan_id" label="计划 ID" />
          <span v-if="plan" class="muted">· {{ plan.created_by }}</span>
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <template v-if="loading">
      <div class="card card--pad"><div class="skeleton" style="height: 220px" /></div>
    </template>

    <template v-else-if="plan">
      <div class="article-grid detail-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="file-text" /> 计划概要</h2>
              <span class="card__hint">
                v{{ plan.version }} · hash {{ plan.plan_hash.slice(0, 16) }}…
              </span>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row">
                  <dt>完整哈希</dt>
                  <dd>
                    <span class="inline-actions" style="gap: 6px">
                      <span class="mono">{{ plan.plan_hash }}</span>
                      <CopyButton :value="plan.plan_hash" label="计划哈希" />
                    </span>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>创建时间</dt>
                  <dd class="mono">{{ fmtTime(plan.created_at) }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>理由</dt>
                  <dd>{{ plan.rationale || '—' }}</dd>
                </div>
                <div v-if="plan.confirmed_by" class="statuslist__row">
                  <dt>确认人</dt>
                  <dd>{{ plan.confirmed_by }} · {{ fmtTime(plan.confirmed_at) }}</dd>
                </div>
                <div v-if="plan.message" class="statuslist__row">
                  <dt>消息</dt>
                  <dd>{{ plan.message }}</dd>
                </div>
              </dl>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="plans" /> 任务参数</h2>
              <span class="card__hint">{{ plan.tasks.length }} 个任务</span>
            </div>
            <div class="card__body stack">
              <div
                v-for="card in taskCards"
                :key="card.index"
                class="plan-task-item"
              >
                <div class="plan-task-item__head">
                  <span class="plan-task-item__index mono">#{{ card.index + 1 }}</span>
                  <span class="card__hint">任务 {{ card.index + 1 }}</span>
                  <code>{{ card.type }}</code>
                </div>
                <dl class="statuslist">
                  <div v-for="row in card.rows" :key="row.key" class="statuslist__row">
                    <dt>{{ row.label }}</dt>
                    <dd>
                      <template v-if="row.kind === 'samples'">
                        <span v-if="row.list.length === 0">—</span>
                        <span v-else class="inline-actions" style="gap: 8px">
                          <RouterLink
                            v-for="(sample, index) in row.list"
                            :key="index"
                            :to="`/samples/${sample}`"
                            class="link-cell"
                          >
                            {{ sample }}
                          </RouterLink>
                        </span>
                      </template>
                      <template v-else-if="row.kind === 'run'">
                        <RouterLink v-if="row.text" :to="`/runs/${row.text}`" class="link-cell">
                          {{ row.text }}
                        </RouterLink>
                        <span v-else>—</span>
                      </template>
                      <template v-else-if="row.kind === 'list'">
                        <span v-if="row.list.length === 0">—</span>
                        <ul v-else style="margin: 0; padding-left: 18px">
                          <li v-for="(item, index) in row.list" :key="index">
                            <code>{{ item }}</code>
                          </li>
                        </ul>
                      </template>
                      <pre
                        v-else-if="row.kind === 'nested'"
                        class="code-block"
                        style="max-height: 220px"
                      >{{ jsonText(row.value) }}</pre>
                      <pre
                        v-else-if="row.kind === 'code'"
                        class="code-block"
                        style="max-height: 220px"
                      >{{ row.text || '—' }}</pre>
                      <span v-else-if="row.kind === 'mono'" class="mono">{{ row.text || '—' }}</span>
                      <span v-else>{{ row.text || '—' }}</span>
                    </dd>
                  </div>
                </dl>
                <details style="margin-top: 12px">
                  <summary class="card__hint" style="cursor: pointer">原始参数（JSON）</summary>
                  <pre class="code-block" style="margin-top: 8px; max-height: 260px">{{ card.raw }}</pre>
                </details>
              </div>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="folder" /> 输入目录指纹</h2>
            </div>
            <div class="card__body">
              <div v-if="Object.keys(plan.inputs).length" class="stack">
                <div v-for="(fp, path) in plan.inputs" :key="path" class="kv">
                  <span class="kv__k">{{ path }}</span>
                  <span class="kv__v mono">{{ fp }}</span>
                </div>
              </div>
              <p v-else class="muted">无目录输入（仅已登记样本）。</p>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="clock" /> 计划事件</h2>
              <span class="card__hint">{{ eventTotal }} 条</span>
            </div>
            <p v-if="eventError" class="form-error" style="margin: 0 16px 12px">{{ eventError }}</p>
            <p v-if="hasMoreOlder" class="card__hint" style="margin: 0 16px 8px">
              仅显示最近 {{ visibleEvents.length }} 条（共 {{ eventTotal }} 条，按最新排序）
              <button class="link-btn" type="button" @click="loadOlder"><Icon name="history" :size="14" />加载更早</button>
            </p>
            <div v-if="visibleEvents.length" class="timeline">
              <div v-for="event in visibleEvents" :key="event.seq" class="timeline__item">
                <span class="timeline__dot" aria-hidden="true" />
                <div>
                  <div class="timeline__top">
                    <span class="timeline__type">{{ event.type }}</span>
                    <span class="muted text-xs">{{ event.actor }}</span>
                    <span class="timeline__time">{{ fmtTime(event.occurred_at) }}</span>
                  </div>
                  <div class="timeline__body">{{ event.payload ? jsonText(event.payload) : '—' }}</div>
                </div>
              </div>
            </div>
            <div v-else class="empty" style="padding: 32px">
              <p class="empty__hint">还没有事件。</p>
            </div>
          </section>
        </div>

        <aside class="article-aside">
          <section class="card card--pad">
            <h2 class="card__title plan-aside-title"><Icon name="layers" /> 版本信息</h2>
            <dl class="meta-grid">
              <div class="meta-item">
                <dt>计划 ID</dt>
                <dd class="mono">{{ plan.plan_id }}</dd>
              </div>
              <div class="meta-item">
                <dt>版本</dt>
                <dd class="mono">v{{ plan.version }}</dd>
              </div>
              <div class="meta-item">
                <dt>创建者</dt>
                <dd>{{ plan.created_by }}</dd>
              </div>
              <div class="meta-item">
                <dt>状态</dt>
                <dd><PlanBadge :state="plan.state" /></dd>
              </div>
            </dl>
            <div v-if="plan.task_ids.length" class="divider" style="margin: 16px 0" />
            <div v-if="plan.task_ids.length" class="stack">
              <div class="kv__k">已提交任务</div>
              <RouterLink
                v-for="tid in plan.task_ids"
                :key="tid"
                :to="`/tasks/${tid}`"
                class="link-cell text-xs"
              >
                {{ tid }}
              </RouterLink>
            </div>
          </section>

          <section
            v-if="plan.state === 'awaiting_confirmation'"
            class="card card--pad aside-card--await"
          >
            <h2 class="card__title"><Icon name="plans" /> {{ canConfirm ? '确认计划' : '等待确认' }}</h2>
            <template v-if="canConfirm">
              <p class="card__hint" style="margin: 4px 0 14px">
                确认事实由服务端记录，外部 Harness 不能代替。确认后该版本立即进入任务队列。
              </p>

              <dl class="statuslist" style="margin-bottom: 14px">
                <div class="statuslist__row">
                  <dt>计划版本</dt>
                  <dd class="mono">v{{ plan.version }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>计划哈希</dt>
                  <dd class="inline-actions" style="gap: 6px">
                    <code class="mono" :title="plan.plan_hash">{{ hashPrefix }}…</code>
                    <CopyButton :value="plan.plan_hash" label="完整哈希" />
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>确认人</dt>
                  <dd>{{ confirmer || '（当前登录身份）' }}</dd>
                </div>
              </dl>

              <form class="form" @submit.prevent="confirmPlan">
                <label class="checkline">
                  <input v-model="reviewed" type="checkbox" />
                  <span>我已核对上方参数与计划哈希，确认按此版本执行</span>
                </label>
                <div v-if="actionError" class="form-error" role="alert">{{ actionError }}</div>
                <div class="form__actions">
                  <button class="btn btn--primary" type="submit" :disabled="submitting || !reviewed">
                    <span v-if="submitting" class="spinner" />
                    <Icon v-else name="check" />
                    确认并提交
                  </button>
                  <button class="btn btn--ghost" type="button" :disabled="submitting" @click="openReject">
                    <Icon name="ban" />
                    拒绝…
                  </button>
                </div>
              </form>
            </template>
            <p v-else class="card__hint" style="margin: 4px 0 0">
              当前账号无权确认或拒绝该计划（需要 plan.confirm 权限）；请等待分析员、研究员或管理员处理。
            </p>
          </section>
        </aside>
      </div>
    </template>

    <Teleport to="body">
      <template v-if="rejectOpen">
        <div class="overlay" @click="!submitting && (rejectOpen = false)" />
        <div class="modal" role="dialog" aria-modal="true" aria-labelledby="reject-title">
          <h2 id="reject-title" class="modal__title">拒绝计划 v{{ plan?.version }}</h2>
          <p class="card__hint" style="margin: 4px 0 14px">
            拒绝后该版本不会执行；请写明理由，它会随事件记录留档。
          </p>
          <form class="form" @submit.prevent="rejectPlan">
            <div class="field">
              <label class="field__label" for="reason">拒绝理由</label>
              <input
                id="reason"
                ref="rejectField"
                v-model="rejectReason"
                class="input"
                required
                autocomplete="off"
              />
            </div>
            <div v-if="actionError" class="form-error" role="alert">{{ actionError }}</div>
            <div class="form__actions">
              <button class="btn btn--ghost" type="button" :disabled="submitting" @click="rejectOpen = false"><Icon name="x" />
                取消
              </button>
              <button class="btn btn--danger" type="submit" :disabled="submitting || !rejectReason.trim()">
                <span v-if="submitting" class="spinner" />
                <Icon v-else name="ban" />
                确认拒绝
              </button>
            </div>
          </form>
        </div>
      </template>
    </Teleport>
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

.plan-task-item {
  padding: 16px 18px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--panel);
}

.plan-task-item__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border-subtle);
}

.plan-task-item__index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 24px;
  height: 20px;
  padding: 0 6px;
  border: 1px solid var(--accent-line);
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: var(--fs-2xs);
  font-weight: 600;
}

.plan-aside-title {
  margin-bottom: 14px;
}

.aside-card--await {
  border-top: 2px solid var(--st-await-dot);
}
</style>
