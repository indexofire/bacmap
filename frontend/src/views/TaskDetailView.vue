<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import CopyButton from '../components/CopyButton.vue'
import CurateCandidatePanel from '../components/CurateCandidatePanel.vue'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import TaskProgressSteps from '../components/TaskProgressSteps.vue'
import { api } from '../api'
import type { CurateCandidateView, RunRow, TaskEvent, TaskRow } from '../types'
import { fmtDuration, fmtTime, jsonText, runDuration, shortId, stepLabel, submitterShort, taskTypeIcon, taskTypeLabel } from '../lib/format'
import { failureReason } from '../lib/tasks'
import { usePolling } from '../composables/usePolling'
import { useTaskEvents } from '../composables/useTaskEvents'
import { useEventFeed } from '../composables/useEventFeed'
import { findRun } from '../lib/runs'
import { useToast } from '../composables/useToast'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const toast = useToast()
const taskEvents = useTaskEvents()
const breadcrumbs = useBreadcrumbs()
const { hasPermission } = useAuth()
const id = String(route.params.id)

const task = ref<TaskRow | null>(null)
const {
  visibleEvents,
  total: eventTotal,
  hasMoreOlder,
  loadOlder,
  reset: resetEvents,
  refresh: refreshEvents,
} = useEventFeed({ taskId: id, displayLimit: 200 })
const eventError = ref('')
const run = ref<RunRow | null>(null)
// v1.10.101：curate 任务的冻结候选（审批页展示）；非 curate 或尚未写入时为 null。
const baselineCandidate = ref<CurateCandidateView | null>(null)
const loading = ref(true)
const error = ref('')

const approver = ref('')
const decision = ref<'' | 'approve' | 'reject'>('')
const signature = ref('')
const comment = ref('')
const submitting = ref(false)
const actionError = ref('')
const pendingConfirm = ref<'' | 'approval-reject' | 'task-cancel'>('')

const canApprove = computed(() => hasPermission('task.approve'))
const canControl = computed(() => hasPermission('task.control'))
const canReadRuns = computed(() => hasPermission('data.read_all'))
const terminal = ['succeeded', 'failed', 'cancelled']
const sampleGates = computed(() => parseSampleGates(task.value?.message))
const singleGate = computed(
  () => sampleGates.value.length > 0 && sampleGates.value.every((r) => r.gate === sampleGates.value[0].gate),
)

const active = computed(() => !!task.value && !terminal.includes(task.value.state))

const failReason = computed(() =>
  task.value?.state === 'failed' ? failureReason(task.value.message) : '',
)
const failEmpty = computed(
  () => task.value?.state === 'failed' && !failReason.value,
)
const failMissing = computed(() => {
  const text = (task.value?.message ?? '').trim()
  return !text || text === '{}' || text === '[]'
})

// 门结论（JSON）失败时由下方结构化门区块说明原因，不再显示失败原因卡片。
const showFailCallout = computed(
  () =>
    task.value?.state === 'failed' &&
    !(failEmpty.value && (gateContext.value || sampleGates.value.length)),
)

function durationText(row: TaskRow): string {
  if (!terminal.includes(row.state)) return fmtDuration(row.elapsed_seconds)
  return runDuration(row.created_at, row.updated_at)
}

const stateLabels: Record<string, string> = {
  pending: '排队中',
  running: '运行中',
  paused: '已暂停',
  awaiting_approval: '待审批',
  succeeded: '已完成',
  failed: '已失败',
  cancelled: '已取消',
}

const verdictLabels: Record<string, string> = {
  pass: '通过',
  reject: '拒绝',
  needs_human_review: '待定',
  approve: '通过',
  approved: '通过',
}

const gateLabels: Record<string, string> = {
  analysis_claims: '分析结论门',
  baseline_release: '基线发布门',
  mining: '挖掘门',
  citation: '引用门',
}

interface GateContext {
  raw: string
  gate: string
  verdict: string
  problems: string[]
  nArtifacts: number | null
  evaluatedAt: string
}

interface PlanRef {
  id: string
  version: number
}

const eventLabels: Record<string, string> = {
  'task.submitted': '任务已提交',
  'task.step': '步骤变更',
  'task.state': '状态变更',
  'task.approval': '审批签名',
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function parseGateMessage(message: string | null | undefined): GateContext | null {
  const raw = message?.trim()
  if (!raw) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return null
  }
  if (!isRecord(parsed)) return null
  let candidate: Record<string, unknown> | null = null
  if (typeof parsed.gate === 'string') {
    candidate = parsed
  } else if (isRecord(parsed.gates)) {
    for (const value of Object.values(parsed.gates)) {
      if (isRecord(value) && typeof value.gate === 'string') {
        candidate = value
        break
      }
    }
  }
  if (!candidate) return null
  const details = isRecord(candidate.details) ? candidate.details : {}
  const rawProblems = details.problems
  const problems = Array.isArray(rawProblems)
    ? rawProblems.map((problem) => (typeof problem === 'string' ? problem : jsonText(problem)))
    : []
  const nArtifacts = typeof details.n_artifacts === 'number' ? details.n_artifacts : null
  return {
    raw,
    gate: String(candidate.gate),
    verdict: typeof candidate.verdict === 'string' ? candidate.verdict : '',
    problems,
    nArtifacts,
    evaluatedAt: typeof candidate.evaluated_at === 'string' ? candidate.evaluated_at : '',
  }
}

interface SampleGate {
  sample: string
  gate: string
  verdict: string
  passed: number | null
  total: number | null
  evaluatedAt: string
}

/**
 * analyze 任务的 message 是「样本 → 门结论」的映射（每株一条 analysis_claims 记录）。
 * 旧实现只认单个 gate 对象，于是这种最常见的形态整段落进 <pre> 原始 JSON——用户在
 * 失败排查时不得不读十几行转义 JSON。这里解析成逐样本一张小表。
 */
function parseSampleGates(message: string | null | undefined): SampleGate[] {
  const raw = message?.trim()
  if (!raw || !raw.startsWith('{')) return []
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return []
  }
  if (!isRecord(parsed)) return []
  if (typeof parsed.gate === 'string') return []
  const out: SampleGate[] = []
  for (const [sample, value] of Object.entries(parsed)) {
    if (!isRecord(value) || typeof value.gate !== 'string') return []
    const details = isRecord(value.details) ? value.details : {}
    const verifiable = typeof details.verifiable_count === 'number' ? details.verifiable_count : null
    const contradicted =
      typeof details.contradicted_count === 'number' ? details.contradicted_count : null
    out.push({
      sample,
      gate: value.gate,
      verdict: typeof value.verdict === 'string' ? value.verdict : '',
      passed: verifiable !== null && contradicted !== null ? verifiable - contradicted : null,
      total: verifiable,
      evaluatedAt: typeof value.evaluated_at === 'string' ? value.evaluated_at : '',
    })
  }
  return out
}

function sampleGateSummary(rows: SampleGate[]): string {
  if (!rows.length) return ''
  const failed = rows.filter((r) => r.verdict !== 'pass' && r.verdict !== 'approve').length
  const gate = gateLabels[rows[0].gate] ?? rows[0].gate
  if (!failed) return `${gate}：${rows.length} 个样本全部通过`
  return `${gate}：${rows.length} 个样本中 ${failed} 个未通过`
}

function gateLabel(gate: string): string {
  return gateLabels[gate] ?? (gate || '—')
}

function verdictLabel(verdict: string): string {
  return verdictLabels[verdict] ?? (verdict || '—')
}

function stateLabel(state: string): string {
  return stateLabels[state] ?? state
}

function verdictTone(verdict: string): string {
  if (verdict === 'pass' || verdict === 'approve') return 'succeeded'
  if (verdict === 'reject') return 'failed'
  return 'awaiting_approval'
}

function verdictIcon(verdict: string): string {
  if (verdict === 'pass' || verdict === 'approve') return 'check-circle'
  if (verdict === 'reject') return 'x-circle'
  return 'alert-circle'
}

function describeGate(context: GateContext): string {
  const problems = context.problems.length ? `（${context.problems.join('、')}）` : ''
  return `${gateLabel(context.gate)}：${verdictLabel(context.verdict)}${problems}`
}

function humanDetail(value: string): string {
  if (!value || value === '{}' || value === '[]') return '—'
  const gate = parseGateMessage(value)
  if (gate) return describeGate(gate)
  return stateLabels[value] ?? verdictLabels[value] ?? value
}

function eventTone(type: string, payload: Record<string, unknown> | null | undefined): string {
  if (type === 'task.approval') return 'await'
  if (type === 'task.state') {
    const state = String(payload?.state ?? payload?.to ?? '')
    if (state === 'succeeded') return 'ok'
    if (state === 'failed' || state === 'cancelled') return 'fail'
    if (state === 'awaiting_approval') return 'await'
    if (state === 'running') return 'run'
  }
  return ''
}

function eventDetail(event: TaskEvent): string {
  const payload = event.payload
  if (!payload || Object.keys(payload).length === 0) return '—'
  const state = typeof payload.state === 'string' ? payload.state : ''
  if (state) {
    const message = typeof payload.message === 'string' ? payload.message.trim() : ''
    if (state === 'failed') {
      const reason = failureReason(message)
      if (reason) return `${stateLabel(state)} · ${reason}`
    }
    const gate = parseGateMessage(message)
    const rows = parseSampleGates(message)
    const suffix = gate
      ? describeGate(gate)
      : rows.length
        ? sampleGateSummary(rows)
        : message
          ? humanDetail(message)
          : ''
    return suffix ? `${stateLabel(state)} · ${suffix}` : stateLabel(state)
  }
  const step = typeof payload.step === 'string' ? payload.step.trim() : ''
  if (step) return `步骤：${step}`
  const decision = typeof payload.decision === 'string' ? payload.decision : ''
  if (decision) return `决定：${verdictLabel(decision)}`
  const detail = typeof payload.detail === 'string' ? payload.detail.trim() : ''
  if (detail) return humanDetail(detail)
  const message = typeof payload.message === 'string' ? payload.message.trim() : ''
  if (message) return humanDetail(message)
  const taskType = typeof payload.task_type === 'string' ? payload.task_type : ''
  if (taskType) return `类型：${taskType}`
  return jsonText(payload)
}

const gateContext = computed(() => parseGateMessage(task.value?.message))
const messageText = computed(() => {
  const message = task.value?.message?.trim() ?? ''
  if (!message || message === '{}' || message === '[]' || message === 'null') return ''
  return message
})
const planRef = computed<PlanRef | null>(() => {
  const match = task.value?.submitted_by.match(/plan\s+([0-9a-f]{16})@v(\d+)/i)
  return match ? { id: match[1], version: Number(match[2]) } : null
})
// 概要卡提交人：via plan 提交时只显示操作者，计划另起一行链接。
const submitterActor = computed(() => {
  const raw = task.value?.submitted_by ?? ''
  if (!planRef.value) return submitterShort(raw)
  const actor = raw.split(/\s+via\s+plan/i)[0].trim()
  return submitterShort(actor || raw)
})

const loadGuard = useLatestRequest()
let baselineCandidateTaskId = ''
let unmounted = false

async function loadRun(taskId: string, token: number) {
  if (!canReadRuns.value) {
    run.value = null
    return
  }
  try {
    // 运行记录接口没有 task_id 过滤：逐页扫描至匹配（最新优先）而不是只看最近 100 条。
    const found = await findRun(
      (row) => row.task_id === taskId,
      () => unmounted || !loadGuard.isCurrent(token),
    )
    if (unmounted || !loadGuard.isCurrent(token)) return
    run.value = found
  } catch {
    if (unmounted || !loadGuard.isCurrent(token)) return
    run.value = null
  }
}

async function loadBaselineCandidate(taskData: TaskRow, token: number) {
  // 候选在 curate 工作流结束（awaiting_approval / succeeded / failed）后才落库；运行中不请求。
  if (
    taskData.task_type !== 'curate' ||
    taskData.state === 'running' ||
    taskData.state === 'pending'
  ) {
    baselineCandidate.value = null
    baselineCandidateTaskId = ''
    return
  }
  if (baselineCandidate.value && baselineCandidateTaskId === taskData.task_id) {
    return
  }
  try {
    const cand = await api.taskBaselineCandidate(taskData.task_id)
    if (unmounted || !loadGuard.isCurrent(token)) return
    baselineCandidate.value = cand
    baselineCandidateTaskId = taskData.task_id
  } catch {
    // 候选尚未写入（任务刚结束但候选落库失败）或无权访问：不干扰详情页其余部分。
    if (unmounted || !loadGuard.isCurrent(token)) return
    baselineCandidate.value = null
    baselineCandidateTaskId = ''
  }
}

async function load(silent = false) {
  if (unmounted) return
  const token = loadGuard.next()
  if (!silent) loading.value = true
  try {
    const [taskResult, eventResult] = await Promise.allSettled([
      api.getTask(id),
      refreshEvents(),
    ])
    if (unmounted || !loadGuard.isCurrent(token)) return
    if (taskResult.status === 'rejected') throw taskResult.reason
    const taskData = taskResult.value
    task.value = taskData
    if (eventResult.status === 'fulfilled') {
      // 步级结果事件喂入共享 store：轮询间隙到达的步骤即时点亮渐进面板。
      taskEvents.ingest(eventResult.value)
      eventError.value = ''
    } else {
      eventError.value =
        eventResult.reason instanceof Error ? eventResult.reason.message : '加载事件失败'
    }
    if (terminal.includes(taskData.state)) {
      await loadRun(taskData.task_id, token)
    } else {
      run.value = null
    }
    if (unmounted || !loadGuard.isCurrent(token)) return
    await loadBaselineCandidate(taskData, token)
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = ''
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载任务失败'
  } finally {
    if (!silent && !unmounted && loadGuard.isCurrent(token)) loading.value = false
  }
}

onBeforeUnmount(() => {
  unmounted = true
  loadGuard.invalidate()
  resetEvents()
})

usePolling(() => load(true), 2000, () => active.value)

function validateApproval(): string {
  if (!task.value) return '任务尚未加载'
  if (!canApprove.value) return '当前账号无权审批该任务'
  if (!approver.value.trim() || !signature.value.trim()) return '审批人和签名不能为空'
  if (!decision.value) return '请选择审批决定'
  return ''
}

async function submitApproval() {
  const choice = decision.value
  if (!task.value || !choice || submitting.value || !canApprove.value) return
  submitting.value = true
  actionError.value = ''
  try {
    const updated = await api.approveTask(id, {
      approver: approver.value.trim(),
      decision: choice,
      signature: signature.value,
      comment: comment.value.trim() || undefined,
    })
    if (unmounted) return
    task.value = updated
    toast.ok(choice === 'approve' ? '审批通过，任务继续执行' : '已拒绝该任务')
    pendingConfirm.value = ''
    await load(true)
  } catch (err) {
    if (unmounted) return
    pendingConfirm.value = ''
    actionError.value = err instanceof Error ? err.message : '审批失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}

function approve() {
  const problem = validateApproval()
  if (problem) {
    actionError.value = problem
    return
  }
  if (decision.value === 'reject') {
    actionError.value = ''
    pendingConfirm.value = 'approval-reject'
    return
  }
  void submitApproval()
}

function cancelTask() {
  if (!task.value || submitting.value) return
  if (!canControl.value) {
    actionError.value = '当前账号无权控制该任务'
    return
  }
  pendingConfirm.value = 'task-cancel'
}

async function confirmCancelTask() {
  if (!task.value || submitting.value) return
  if (!canControl.value) {
    pendingConfirm.value = ''
    actionError.value = '当前账号无权控制该任务'
    return
  }
  submitting.value = true
  actionError.value = ''
  try {
    const updated = await api.cancelTask(id)
    if (unmounted) return
    task.value = updated
    toast.ok('任务已取消')
    pendingConfirm.value = ''
    await load(true)
  } catch (err) {
    if (unmounted) return
    pendingConfirm.value = ''
    actionError.value = err instanceof Error ? err.message : '取消失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}

async function pauseTask() {
  if (!task.value || submitting.value) return
  if (!canControl.value) {
    actionError.value = '当前账号无权控制该任务'
    return
  }
  submitting.value = true
  actionError.value = ''
  try {
    const updated = await api.pauseTask(id)
    if (unmounted) return
    task.value = updated
    toast.ok('任务已暂停')
    await load(true)
  } catch (err) {
    if (unmounted) return
    actionError.value = err instanceof Error ? err.message : '暂停失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}

async function resumeTask() {
  if (!task.value || submitting.value) return
  if (!canControl.value) {
    actionError.value = '当前账号无权控制该任务'
    return
  }
  submitting.value = true
  actionError.value = ''
  try {
    const updated = await api.resumeTask(id)
    if (unmounted) return
    task.value = updated
    toast.ok('任务已恢复')
    await load(true)
  } catch (err) {
    if (unmounted) return
    actionError.value = err instanceof Error ? err.message : '恢复失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}

onMounted(() => {
  breadcrumbs.set([
    { label: '任务', to: '/tasks' },
    { label: shortId(id, 18) },
  ])
  void load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="detail-back-row">
          <RouterLink to="/tasks" class="detail-back">
            <Icon name="arrow-left" :size="13" />
            返回任务
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="tasks" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title inline-actions" style="gap: 12px">
          {{ task ? `${taskTypeLabel(task.task_type)}任务` : '任务详情' }}
          <StatusBadge v-if="task" :state="task.state" />
        </h1>
        <p class="pagehead__sub inline-actions" style="gap: 8px">
          <span class="mono" :title="task?.task_id ?? ''">
            {{ task ? shortId(task.task_id, 26) : '' }}
          </span>
          <CopyButton v-if="task" :value="task.task_id" label="任务 ID" />
          <span v-if="task" class="muted">· 提交人 {{ submitterShort(task.submitted_by) }}</span>
        </p>
      </div>
      <div class="pagehead__actions">
        <RouterLink
          v-if="task?.task_type === 'research'"
          :to="`/research/dag/${task.task_id}`"
          class="btn btn--ghost"
        >
          <Icon name="activity" />
          DAG 时间线
        </RouterLink>
        <RouterLink
          v-if="planRef"
          :to="`/plans/${planRef.id}?version=${planRef.version}`"
          class="btn btn--ghost"
        >
          <Icon name="plans" />
          查看计划
        </RouterLink>
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load()">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <template v-if="loading">
      <div class="card card--pad"><div class="skeleton" style="height: 220px" /></div>
    </template>

    <template v-else-if="task">
      <div class="article-grid detail-grid">
        <div class="stack">
          <section
            v-if="showFailCallout"
            class="card card--pad fail-callout"
          >
            <h2 class="card__title"><Icon name="alert-triangle" /> 失败原因</h2>
            <p v-if="failEmpty && failMissing" style="margin: 6px 0 0">
              该任务没有记录失败原因，请查看事件时间线或运行日志。
            </p>
            <template v-else>
              <p style="margin: 6px 0 0">{{ failReason }}</p>
              <details v-if="(task.message ?? '').trim()" style="margin-top: 10px">
                <summary class="card__hint" style="cursor: pointer">完整错误输出</summary>
                <div class="inline-actions" style="margin-top: 8px; justify-content: flex-end">
                  <CopyButton :value="task.message ?? ''" label="错误输出" />
                </div>
                <pre class="code-block" style="margin-top: 4px; max-height: 280px; overflow-y: auto">{{ task.message }}</pre>
              </details>
            </template>
          </section>

          <section class="card">
            <div class="card__head">
              <div>
                <div class="detail-head" style="margin: 0">
                  <h2 class="card__title" style="margin: 0"><Icon name="terminal" /> 执行详情</h2>
                </div>
                <p v-if="gateContext || sampleGates.length" class="card__hint" style="margin-top: 4px">
                  {{ sampleGates.length ? sampleGateSummary(sampleGates) : '下方为最近一次门结论' }}
                </p>
              </div>
              <span v-if="active" class="badge badge--running">
                <Icon name="refresh-cw" :size="12" class="badge__icon" />
                每 2 秒刷新
              </span>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div v-if="task.current_step" class="statuslist__row">
                  <dt>{{ active ? '当前步骤' : '结束阶段' }}</dt>
                  <dd>
                    {{ stepLabel(task.current_step) }}
                    <span class="muted mono text-xs">{{ task.current_step }}</span>
                  </dd>
                </div>
                <div v-if="active" class="statuslist__row">
                  <dt>进度</dt>
                  <dd>
                    <div class="progress">
                      <div
                        class="progress__bar"
                        :class="{ 'progress__bar--estimated': task.estimated }"
                        :style="{ width: `${task.progress_pct ?? 0}%` }"
                        role="progressbar"
                        aria-label="任务进度"
                        :aria-valuenow="task.progress_pct ?? 0"
                        aria-valuemin="0"
                        aria-valuemax="100"
                      />
                    </div>
                    <span class="mono text-xs">
                      {{ task.progress_pct ?? 0 }}%
                      <span v-if="task.estimated" class="muted">（按历史耗时估算）</span>
                    </span>
                  </dd>
                </div>
                <div v-if="active" class="statuslist__row">
                  <dt>已运行</dt>
                  <dd class="mono">
                    {{ fmtDuration(task.elapsed_seconds) }}
                    <span v-if="task.eta_seconds != null" class="muted">
                      · 预计剩余 {{ fmtDuration(task.eta_seconds) }}<span v-if="task.estimated">*</span>
                    </span>
                    <span v-else class="muted">· 还没有历史耗时，无法估算</span>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>创建时间</dt>
                  <dd class="mono">{{ fmtTime(task.created_at) }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>更新时间</dt>
                  <dd class="mono">{{ fmtTime(task.updated_at) }}</dd>
                </div>
              </dl>

              <template v-if="!showFailCallout">
              <div class="divider" style="margin: 16px 0" />

              <div class="inline-actions" style="justify-content: space-between; margin-bottom: 6px">
                <h3 class="card__title text-sm">
                  <Icon name="tasks" /> {{ gateContext ? '审批上下文' : '消息' }}
                </h3>
                <span
                  v-if="gateContext"
                  class="badge"
                  :class="`badge--${verdictTone(gateContext.verdict)}`"
                >
                  <Icon :name="verdictIcon(gateContext.verdict)" :size="12" class="badge__icon" />
                  {{ verdictLabel(gateContext.verdict) }}
                </span>
              </div>

              <dl v-if="gateContext" class="statuslist">
                <div class="statuslist__row">
                  <dt>门</dt>
                  <dd>
                    {{ gateLabel(gateContext.gate) }}
                    <code>{{ gateContext.gate }}</code>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>判定</dt>
                  <dd>
                    {{ verdictLabel(gateContext.verdict) }}
                    <span class="muted">（{{ gateContext.verdict || '—' }}）</span>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>问题</dt>
                  <dd>
                    <ul v-if="gateContext.problems.length" style="margin: 0; padding-left: 18px">
                      <li v-for="(problem, index) in gateContext.problems" :key="index">
                        <code>{{ problem }}</code>
                      </li>
                    </ul>
                    <span v-else>—</span>
                  </dd>
                </div>
                <div v-if="gateContext.nArtifacts !== null" class="statuslist__row">
                  <dt>产物数量</dt>
                  <dd class="mono">{{ gateContext.nArtifacts }}</dd>
                </div>
                <div v-if="gateContext.evaluatedAt" class="statuslist__row">
                  <dt>评估时间</dt>
                  <dd class="mono">{{ fmtTime(gateContext.evaluatedAt) }}</dd>
                </div>
              </dl>
              <details v-if="gateContext" style="margin-top: 10px">
                <summary class="card__hint" style="cursor: pointer">原始消息（JSON）</summary>
                <pre class="code-block" style="margin-top: 8px; max-height: 180px">{{ gateContext.raw }}</pre>
              </details>
              <div v-else-if="sampleGates.length">
                <div class="inline-actions" style="justify-content: space-between; margin-bottom: 6px">
                  <h3 class="card__title text-sm">
                    <Icon name="test-tube" /> 逐样本门结论
                    <span v-if="singleGate" class="muted">· {{ gateLabel(sampleGates[0].gate) }}</span>
                  </h3>
                  <span class="card__hint">{{ sampleGates.length }} 个样本</span>
                </div>
                <div class="table-wrap" style="max-height: 260px; overflow-y: auto" tabindex="0">
                  <table class="table table--compact">
                    <thead>
                      <tr>
                        <th scope="col">样本</th>
                        <th v-if="!singleGate" scope="col">门</th>
                        <th scope="col">结论</th>
                        <th scope="col">校验项</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr v-for="row in sampleGates" :key="row.sample">
                        <td class="mono nowrap">{{ row.sample }}</td>
                        <td v-if="!singleGate" class="nowrap">{{ gateLabel(row.gate) }}</td>
                        <td class="nowrap">
                          <span class="badge" :class="`badge--${verdictTone(row.verdict)}`">
                            <Icon :name="verdictIcon(row.verdict)" :size="12" class="badge__icon" />
                            {{ verdictLabel(row.verdict) }}
                          </span>
                        </td>
                        <td class="mono nowrap">
                          {{ row.total ? `${row.passed ?? 0} / ${row.total}` : '—' }}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <details style="margin-top: 10px">
                  <summary class="card__hint" style="cursor: pointer">原始消息（JSON）</summary>
                  <pre class="code-block" style="margin-top: 8px; max-height: 180px">{{ messageText }}</pre>
                </details>
              </div>
              <details v-else-if="messageText">
                <summary class="card__hint" style="cursor: pointer">原始消息（不是结构化的门结论）</summary>
                <pre class="code-block" style="margin-top: 8px; max-height: 180px">{{ messageText }}</pre>
              </details>
              <p v-else class="muted">—</p>
              </template>
            </div>
          </section>

          <section v-if="baselineCandidate" class="card card--pad" data-testid="curate-candidate">
            <p class="card__hint" style="margin: 0 0 12px">
              本次发布绑定的候选清单（哈希 <span class="mono">{{ baselineCandidate.gate.manifest_sha256?.slice(0, 12) }}…</span>）；签名前请核对纳入与排除项。候选已冻结，补元数据不会改变本次发布内容。
            </p>
            <CurateCandidatePanel :view="baselineCandidate" />
          </section>

          <section v-if="taskEvents.stepsFor(id).length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="activity" /> 分析步骤进度</h2>
              <span class="card__hint">实时</span>
            </div>
            <div class="card__body">
              <TaskProgressSteps :task-id="id" />
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="clock" /> 事件时间线</h2>
              <span class="card__hint">{{ eventTotal }} 条</span>
            </div>
            <p v-if="eventError" class="form-error" style="margin: 0 16px 12px">{{ eventError }}</p>
            <p v-if="hasMoreOlder" class="card__hint" style="margin: 0 16px 8px">
              仅显示最近 {{ visibleEvents.length }} 条（共 {{ eventTotal }} 条，按最新排序）
              <button class="link-btn" type="button" @click="loadOlder"><Icon name="history" :size="14" />加载更早</button>
            </p>
            <div v-if="visibleEvents.length" class="timeline">
              <div
                v-for="event in visibleEvents"
                :key="event.seq"
                class="timeline__item"
                :class="eventTone(event.type, event.payload) && `timeline__item--${eventTone(event.type, event.payload)}`"
              >
                <span class="timeline__dot" aria-hidden="true" />
                <div>
                  <div class="timeline__top">
                    <span class="timeline__type">{{ eventLabels[event.type] ?? event.type }}</span>
                    <span v-if="event.actor" class="muted text-xs">{{ event.actor }}</span>
                    <span class="timeline__time">{{ fmtTime(event.occurred_at) }}</span>
                  </div>
                  <div class="timeline__body">{{ eventDetail(event) }}</div>
                </div>
              </div>
            </div>
            <div v-else class="empty" style="padding: 32px">
              <p class="empty__hint">还没有事件记录。</p>
            </div>
          </section>
        </div>

        <aside class="article-aside">
          <section class="card card--pad">
            <h2 class="card__title"><Icon name="file-text" /> 概要</h2>
            <dl class="statuslist task-aside-list">
              <div class="statuslist__row">
                <dt>状态</dt>
                <dd><StatusBadge :state="task.state" /></dd>
              </div>
              <div class="statuslist__row">
                <dt>类型</dt>
                <dd>
                  <span class="task-type-chip task-type-chip--compact">
                    <span class="task-type-chip__icon"><Icon :name="taskTypeIcon(task.task_type)" :size="12" /></span>
                    {{ taskTypeLabel(task.task_type) }}
                  </span>
                </dd>
              </div>
              <div class="statuslist__row">
                <dt>耗时</dt>
                <dd class="mono">{{ durationText(task) }}</dd>
              </div>
              <div class="statuslist__row">
                <dt>提交人</dt>
                <dd :title="task.submitted_by">{{ submitterActor }}</dd>
              </div>
              <div v-if="planRef" class="statuslist__row">
                <dt>计划</dt>
                <dd>
                  <RouterLink class="link-cell" :to="`/plans/${planRef.id}?version=${planRef.version}`">
                    {{ shortId(planRef.id, 12) }} · v{{ planRef.version }}
                  </RouterLink>
                </dd>
              </div>
              <div v-if="run" class="statuslist__row">
                <dt>运行记录</dt>
                <dd>
                  <RouterLink class="link-cell" :to="`/runs/${run.run_id}`">
                    {{ shortId(run.run_id, 16) }}
                  </RouterLink>
                </dd>
              </div>
            </dl>
          </section>

          <section v-if="task.state === 'awaiting_approval'" class="card card--pad aside-card--await">
            <h2 class="card__title"><Icon name="tasks" /> {{ canApprove ? '审批签名' : '等待审批' }}</h2>
            <template v-if="canApprove">
              <p class="card__hint" style="margin: 4px 0 16px">
                该任务已到达审批门；签名提交后才会继续发布或终止。<template v-if="baselineCandidate">请先核对左侧「候选清单」。</template>
              </p>
              <form class="form" @submit.prevent="approve">
                <div class="field">
                  <label class="field__label" for="approver">审批人</label>
                  <input id="approver" v-model="approver" class="input" required autocomplete="off" />
                </div>
                <div class="field">
                  <label class="field__label" for="decision">决定</label>
                  <select id="decision" v-model="decision" class="select" required>
                    <option value="" disabled>请选择决定</option>
                    <option value="approve">通过并发布</option>
                    <option value="reject">拒绝</option>
                  </select>
                </div>
                <div class="field">
                  <label class="field__label" for="signature">
                    签名
                    <span class="field__optional">口令 / 凭证</span>
                  </label>
                  <input
                    id="signature"
                    v-model="signature"
                    class="input"
                    type="password"
                    required
                    autocomplete="off"
                  />
                </div>
                <div class="field">
                  <label class="field__label" for="comment">
                    备注
                    <span class="field__optional">可选</span>
                  </label>
                  <input id="comment" v-model="comment" class="input" autocomplete="off" />
                </div>
                <div v-if="actionError" class="form-error" role="alert">{{ actionError }}</div>
                <div class="form__actions">
                  <button class="btn btn--primary" type="submit" :disabled="submitting">
                    <span v-if="submitting" class="spinner" />
                    <Icon v-else name="check" />
                    提交审批
                  </button>
                </div>
              </form>
            </template>
            <p v-else class="card__hint" style="margin: 4px 0 0">
              当前账号无权审批该任务（需要 task.approve 权限）；请等待分析员、研究员或管理员处理。
            </p>
          </section>

          <section v-else-if="active && canControl" class="card card--pad">
            <h2 class="card__title"><Icon name="sliders" /> 运行操作</h2>
            <p class="card__hint" style="margin: 4px 0 16px">
              {{ task.state === 'paused' ? '任务已暂停，可恢复续跑或取消。' : '任务仍在执行，可暂停或取消。' }}
            </p>
            <div v-if="actionError" class="form-error" style="margin-bottom: 12px">{{ actionError }}</div>
            <div class="inline-actions">
              <button
                v-if="task.state === 'paused'"
                class="btn btn--primary"
                type="button"
                :disabled="submitting"
                @click="resumeTask"
              >
                <Icon name="runs" />
                恢复任务
              </button>
              <button
                v-else
                class="btn btn--ghost"
                type="button"
                :disabled="submitting"
                @click="pauseTask"
              >
                <Icon name="ban" />
                暂停任务
              </button>
              <button class="btn btn--danger" type="button" :disabled="submitting" @click="cancelTask">
                <Icon name="ban" />
                取消任务
              </button>
            </div>
          </section>

        </aside>
      </div>
    </template>

    <ConfirmDialog
      :open="pendingConfirm === 'approval-reject'"
      title="确认拒绝该审批？"
      message="拒绝会终止该任务，结果不会发布。"
      confirm-label="确认拒绝"
      danger
      :busy="submitting"
      @confirm="submitApproval"
      @cancel="pendingConfirm = ''"
    />
    <ConfirmDialog
      :open="pendingConfirm === 'task-cancel'"
      title="确认取消任务？"
      message="取消后任务会停止，且不能恢复。"
      confirm-label="确认取消"
      danger
      :busy="submitting"
      @confirm="confirmCancelTask"
      @cancel="pendingConfirm = ''"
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

.task-aside-list {
  margin-top: 10px;
}

.aside-card--await {
  border-top: 2px solid var(--st-await-dot);
}
</style>
