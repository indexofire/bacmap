<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import CopyButton from '../components/CopyButton.vue'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import { ApiError, api } from '../api'
import type { DagArtifactRow, DagNodeRow, DagView } from '../types'
import { fmtBytes, fmtTime, jsonText, shortId } from '../lib/format'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useToast } from '../composables/useToast'
import { publishPageContext } from '../composables/usePageContext'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'

const route = useRoute()
const toast = useToast()
const breadcrumbs = useBreadcrumbs()
const { hasPermission } = useAuth()
const requestGuard = useLatestRequest()
const artifactGuard = useLatestRequest()
const id = String(route.params.id)

const view = ref<DagView | null>(null)
const loading = ref(true)
const error = ref('')
const busy = ref('')
const actionError = ref('')
const pendingConfirm = ref<'' | 'reject' | 'cancel'>('')
const approver = ref('')
const signature = ref('')
const preview = ref<{ row: DagArtifactRow; type: string; value: unknown } | null>(null)
const displayMode = ref<'canvas' | 'timeline'>('canvas')
const selectedNodeId = ref<string | null>(null)
const canvasZoom = ref(1)

let timer: number | undefined
let followUpTimer: number | undefined
let unmounted = false

const run = computed(() => view.value?.run ?? null)
const nodes = computed(() => view.value?.nodes ?? [])
const artifacts = computed(() => view.value?.artifacts ?? [])
const cacheHits = computed(() => nodes.value.filter((row) => row.cache_hit === 1).length)
const canResume = computed(() => run.value?.state === 'paused' && hasPermission('task.control'))
const canApprove = computed(
  () => run.value?.state === 'awaiting_approval' && hasPermission('task.approve'),
)
const canCancel = computed(
  () =>
    !!run.value &&
    hasPermission('task.control') &&
    ['pending', 'running', 'paused', 'awaiting_approval'].includes(run.value.state),
)

const activeNode = computed<DagNodeRow | null>(() => {
  if (!nodes.value.length) return null
  if (selectedNodeId.value) {
    const found = nodes.value.find((n) => n.node_id === selectedNodeId.value)
    if (found) return found
  }
  return (
    nodes.value.find((n) => n.state === 'failed' || n.state === 'paused' || n.state === 'running') ??
    nodes.value[0] ??
    null
  )
})

// 制图纸 DAG 节点布局（左→右确定性流向 + 1.5px 贝塞尔连接线）
const NODE_W = 240
const NODE_H = 128
const NODE_GAP_X = 64
const CANVAS_PAD_X = 32
const CANVAS_PAD_Y = 36

const layoutNodes = computed(() =>
  nodes.value.map((row, idx) => ({
    row,
    index: idx,
    x: CANVAS_PAD_X + idx * (NODE_W + NODE_GAP_X),
    y: CANVAS_PAD_Y + (idx % 2 === 1 ? 18 : 0),
  })),
)

const canvasBounds = computed(() => {
  const count = Math.max(layoutNodes.value.length, 1)
  return {
    width: CANVAS_PAD_X * 2 + count * NODE_W + Math.max(0, count - 1) * NODE_GAP_X,
    height: CANVAS_PAD_Y * 2 + NODE_H + 24,
  }
})

const layoutEdges = computed(() => {
  const items = layoutNodes.value
  const result: Array<{
    id: string
    d: string
    stroke: string
    width: number
    active: boolean
  }> = []
  for (let i = 0; i < items.length - 1; i++) {
    const a = items[i]
    const b = items[i + 1]
    const x1 = a.x + NODE_W
    const y1 = a.y + NODE_H / 2
    const x2 = b.x
    const y2 = b.y + NODE_H / 2
    const dx = Math.max(36, Math.abs(x2 - x1) * 0.5)
    const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`
    const sel = activeNode.value?.node_id
    const active = sel === a.row.node_id || sel === b.row.node_id
    result.push({
      id: `${a.row.node_id}->${b.row.node_id}`,
      d,
      stroke: active ? 'var(--accent)' : edgeStateStroke(nodeState(a.row)),
      width: active ? 2 : 1.5,
      active,
    })
  }
  return result
})

function nodeState(row: DagNodeRow): string {
  return row.state || 'pending'
}

function stateStripeColor(state: string): string {
  switch (state) {
    case 'succeeded':
    case 'confirmed':
      return 'var(--st-ok-dot)'
    case 'failed':
    case 'rejected':
      return 'var(--st-fail-dot)'
    case 'running':
      return 'var(--st-running-dot)'
    case 'paused':
    case 'awaiting_approval':
      return 'var(--st-await-dot)'
    case 'cancelled':
      return 'var(--st-cancel-dot)'
    default:
      return 'var(--st-pending-dot)'
  }
}

function edgeStateStroke(state: string): string {
  switch (state) {
    case 'succeeded':
      return 'var(--st-ok-dot)'
    case 'failed':
      return 'var(--st-fail-dot)'
    case 'running':
      return 'var(--st-running-dot)'
    default:
      return 'var(--text-3)'
  }
}

function parseOutputs(row: DagNodeRow): Record<string, string> {
  try {
    const parsed = JSON.parse(row.outputs_json || '{}')
    return typeof parsed === 'object' && parsed !== null ? (parsed as Record<string, string>) : {}
  } catch {
    return {}
  }
}

function artifactById(artifactId: string): DagArtifactRow | undefined {
  return artifacts.value.find((row) => row.artifact_id === artifactId)
}

function nodeArtifacts(row: DagNodeRow): DagArtifactRow[] {
  const outputs = parseOutputs(row)
  return Object.values(outputs)
    .map((artifactId) => artifactById(artifactId))
    .filter((item): item is DagArtifactRow => !!item)
}

function duration(row: DagNodeRow): string {
  if (!row.started_at || !row.finished_at) return ''
  const start = Date.parse(row.started_at)
  const end = Date.parse(row.finished_at)
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return ''
  const seconds = Math.round((end - start) / 1000)
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`
}

function transportError(exc: unknown): string {
  if (exc instanceof ApiError) return exc.message
  return exc instanceof Error ? exc.message : String(exc)
}

async function load(silent = false) {
  if (unmounted) return
  const token = requestGuard.next()
  if (!silent) loading.value = true
  try {
    const next = await api.researchDag(id)
    if (unmounted || !requestGuard.isCurrent(token)) return
    view.value = next
    error.value = ''
  } catch (exc) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    error.value = transportError(exc)
  } finally {
    if (!unmounted && requestGuard.isCurrent(token)) {
      loading.value = false
      schedule()
    }
  }
}

function schedule() {
  if (timer) window.clearTimeout(timer)
  timer = undefined
  if (unmounted) return
  const state = run.value?.state ?? ''
  if (state === 'running' || state === 'pending') {
    timer = window.setTimeout(() => {
      if (!unmounted) void load(true)
    }, 3000)
  }
}

function requestAction(action: 'reject' | 'cancel') {
  actionError.value = ''
  if (action === 'reject' && !signature.value.trim()) {
    actionError.value = '签名为必填项，请填写后再拒绝。'
    return
  }
  if (busy.value) return
  pendingConfirm.value = action
}

async function act(action: 'resume' | 'cancel' | 'approve' | 'reject') {
  if (busy.value || unmounted) return
  if ((action === 'resume' || action === 'cancel') && !hasPermission('task.control')) {
    actionError.value = '当前账号无权控制该任务。'
    return
  }
  if ((action === 'approve' || action === 'reject') && !hasPermission('task.approve')) {
    actionError.value = '当前账号无权审批该任务。'
    return
  }
  if ((action === 'approve' || action === 'reject') && !signature.value.trim()) {
    actionError.value = '签名为必填项，请填写后再提交审核。'
    return
  }
  actionError.value = ''
  busy.value = action
  try {
    if (action === 'resume') {
      await api.resumeTask(id)
      if (unmounted) return
      toast.info('已请求恢复')
    } else if (action === 'cancel') {
      await api.cancelTask(id)
      if (unmounted) return
      toast.info('已请求取消')
    } else {
      await api.approveTask(id, {
        approver: approver.value.trim() || 'web',
        decision: action,
        signature: signature.value.trim(),
      })
      if (unmounted) return
      toast.ok(action === 'approve' ? '已批准代码' : '已拒绝')
    }
    await load()
    if (unmounted) return
    if (action === 'resume' || action === 'approve') {
      // 工作流重启有一小段延迟：补一次静默刷新，避免页面停在旧状态
      if (followUpTimer) window.clearTimeout(followUpTimer)
      followUpTimer = window.setTimeout(() => {
        followUpTimer = undefined
        if (!unmounted) void load(true)
      }, 1500)
    }
  } catch (exc) {
    if (unmounted) return
    actionError.value = transportError(exc)
    toast.err(actionError.value)
  } finally {
    if (!unmounted) {
      busy.value = ''
      pendingConfirm.value = ''
    }
  }
}

async function openArtifact(row: DagArtifactRow) {
  if (unmounted) return
  const token = artifactGuard.next()
  try {
    const payload = await api.researchDagArtifact(id, row.artifact_id)
    if (unmounted || !artifactGuard.isCurrent(token)) return
    preview.value = {
      row,
      type: String(payload.type ?? row.type),
      value: payload.value,
    }
  } catch (exc) {
    if (unmounted || !artifactGuard.isCurrent(token)) return
    toast.err(transportError(exc))
  }
}

function closePreview() {
  artifactGuard.invalidate()
  preview.value = null
}

const previewMarkdown = computed(() => {
  const value = preview.value?.value
  if (value && typeof value === 'object' && 'markdown' in value) {
    return String((value as Record<string, unknown>).markdown ?? '')
  }
  return ''
})

const previewSvg = computed(() => {
  const value = preview.value?.value
  if (value && typeof value === 'object' && 'data' in value) {
    const svg = String((value as Record<string, unknown>).data ?? '')
    if (svg.trimStart().startsWith('<svg')) {
      return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`
    }
  }
  return ''
})

const previewJson = computed(() => {
  if (!preview.value) return ''
  return jsonText(preview.value.value)
})

publishPageContext(() => {
  const failedNodes = nodes.value.filter((n) => n.state === 'failed').map((n) => n.node_id)
  const pausedNodes = nodes.value.filter((n) => n.state === 'paused').map((n) => n.node_id)
  const focusNodes = [...failedNodes, ...pausedNodes]
  return {
    route: route.fullPath,
    entity_type: 'dag',
    entity_id: id,
    title: '研究 DAG',
    selected_ids: focusNodes.length ? focusNodes : undefined,
    summary: {
      task_id: id,
      state: run.value?.state ?? '',
      node_count: nodes.value.length,
      cache_hits: cacheHits.value,
      failed_nodes: failedNodes,
      paused_nodes: pausedNodes,
    },
    data_class: run.value ? `D${run.value.data_class}` : 'D2',
  }
})

onMounted(() => {
  unmounted = false
  breadcrumbs.set([
    { label: '研究', to: '/research' },
    { label: '研究 DAG' },
    { label: shortId(id, 18) },
  ])
  void load()
})
onBeforeUnmount(() => {
  unmounted = true
  requestGuard.invalidate()
  artifactGuard.invalidate()
  if (timer) window.clearTimeout(timer)
  if (followUpTimer) window.clearTimeout(followUpTimer)
  timer = undefined
  followUpTimer = undefined
})
</script>

<template>
  <div>
    <header class="pagehead">
      <div>
        <div class="inline-actions dag-back-row">
          <RouterLink :to="`/tasks/${id}`" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回任务
          </RouterLink>
          <RouterLink :to="`/plans`" class="btn btn--ghost btn--sm">
            <Icon name="plans" />
            计划
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="git-branch" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title">研究 DAG</h1>
        <div class="dag-meta-line">
          <span class="mono dag-id" :title="id">{{ shortId(id, 20) }}</span>
          <CopyButton :value="id" label="任务 ID" />
          <StatusBadge v-if="run" :state="run.state" />
        </div>
        <p class="pagehead__sub">
          研究 DAG 时间线：节点状态、缓存命中、产物与检查点。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load()">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="canResume"
          class="btn btn--primary"
          type="button"
          :disabled="!!busy"
          @click="act('resume')"
        >
          <Icon name="play" />
          恢复
        </button>
        <button
          v-if="canCancel"
          class="btn btn--ghost"
          type="button"
          :disabled="!!busy"
          @click="requestAction('cancel')"
        >
          <Icon name="x" />
          取消
        </button>
      </div>
    </header>

    <div v-if="error" class="form-error dag-alert" role="alert">{{ error }}</div>

    <div v-if="loading" class="card card--pad">
      <div class="skeleton" style="height: 180px" />
    </div>

    <template v-else-if="run">
      <section v-if="canApprove" class="card dag-approve-card">
        <div class="card__head">
          <h2 class="card__title"><Icon name="shield-check" /> 代码审核</h2>
          <span class="badge badge--awaiting_approval">
            <span class="badge__dot" aria-hidden="true" />
            待审批
          </span>
        </div>
        <div class="card__body stack">
          <p class="muted text-sm">
            本计划包含自写脚本或镜像构建节点。批准后工作流会从暂停处继续。
          </p>
          <div class="inline-actions" style="flex-wrap: wrap">
            <input v-model="approver" class="input" placeholder="审核人（可选）" style="max-width: 180px" />
            <input
              v-model="signature"
              class="input"
              type="password"
              autocomplete="off"
              placeholder="签名（必填）"
              aria-label="审核签名（必填）"
              required
              style="max-width: 240px"
            />
            <button class="btn btn--primary" type="button" :disabled="!!busy" @click="act('approve')">
              <Icon name="check" />
              批准
            </button>
            <button
              class="btn btn--danger"
              type="button"
              :disabled="!!busy"
              @click="requestAction('reject')"
            >
              <Icon name="ban" />
              拒绝
            </button>
          </div>
          <p v-if="actionError" class="form-error" role="alert">{{ actionError }}</p>
        </div>
      </section>

      <section class="kpi-grid" aria-label="DAG 运行概览">
        <div class="kpi">
          <div class="kpi__label"><Icon name="git-branch" /> 节点</div>
          <div class="kpi__value">{{ nodes.length }}</div>
          <div class="kpi__foot">缓存命中 {{ cacheHits }}</div>
        </div>
        <div class="kpi">
          <div class="kpi__label"><Icon name="layers" /> 产物</div>
          <div class="kpi__value">{{ artifacts.length }}</div>
          <div class="kpi__foot">内容寻址产物</div>
        </div>
        <div class="kpi">
          <div class="kpi__label"><Icon name="shield" /> 数据级别</div>
          <div class="kpi__value">D{{ run.data_class }}</div>
          <div class="kpi__foot" :title="run.dag_hash">DAG 哈希 {{ shortId(run.dag_hash, 12) }}</div>
        </div>
        <div class="kpi">
          <div class="kpi__label"><Icon name="clock" /> 更新时间</div>
          <div class="kpi__value kpi__value--time">{{ fmtTime(run.updated_at) }}</div>
          <div class="kpi__foot">创建 {{ fmtTime(run.created_at) }}</div>
        </div>
      </section>

      <section class="card dag-section">
        <div class="card__head">
          <h2 class="card__title"><Icon name="git-branch" /> 节点时间线</h2>
          <div class="inline-actions">
            <span class="card__hint">按执行顺序</span>
            <div class="segmented" role="tablist" aria-label="节点视图切换">
              <button
                type="button"
                role="tab"
                class="segmented__item"
                :class="{ 'is-active': displayMode === 'canvas' }"
                :aria-selected="displayMode === 'canvas'"
                @click="displayMode = 'canvas'"
              >
                图谱画布
              </button>
              <button
                type="button"
                role="tab"
                class="segmented__item"
                :class="{ 'is-active': displayMode === 'timeline' }"
                :aria-selected="displayMode === 'timeline'"
                @click="displayMode = 'timeline'"
              >
                时间线
              </button>
            </div>
          </div>
        </div>

        <template v-if="nodes.length && displayMode === 'canvas'">
          <div class="dag-canvas-wrap">
            <div class="dag-canvas-hud">
              <span class="dag-canvas-hud__hint">点击任意节点卡片查看详细错误与产出产物</span>
              <div class="dag-zoom">
                <button
                  type="button"
                  aria-label="缩小"
                  @click="canvasZoom = Math.max(0.6, Number((canvasZoom - 0.1).toFixed(2)))"
                >
                  −
                </button>
                <span class="mono">{{ Math.round(canvasZoom * 100) }}%</span>
                <button
                  type="button"
                  aria-label="放大"
                  @click="canvasZoom = Math.min(1.3, Number((canvasZoom + 0.1).toFixed(2)))"
                >
                  +
                </button>
              </div>
            </div>

            <div class="dag-canvas canvas-paper">
              <div
                class="dag-world"
                :style="{
                  width: `${Math.round(canvasBounds.width * canvasZoom)}px`,
                  height: `${Math.round(canvasBounds.height * canvasZoom)}px`,
                }"
              >
                <div
                  class="dag-stage"
                  :style="{
                    width: `${canvasBounds.width}px`,
                    height: `${canvasBounds.height}px`,
                    transform: `scale(${canvasZoom})`,
                  }"
                >
                  <svg
                    class="dag-svg"
                    :width="canvasBounds.width"
                    :height="canvasBounds.height"
                    aria-hidden="true"
                  >
                    <path
                      v-for="edge in layoutEdges"
                      :key="edge.id"
                      :d="edge.d"
                      fill="none"
                      :stroke="edge.stroke"
                      :stroke-width="edge.width"
                      class="dag-edge"
                      :class="{ 'dag-edge--active': edge.active }"
                    />
                  </svg>

                  <button
                    v-for="item in layoutNodes"
                    :key="item.row.node_id"
                    type="button"
                    class="dag-node"
                    :class="{ 'dag-node--selected': activeNode?.node_id === item.row.node_id }"
                    :style="{
                      left: `${item.x}px`,
                      top: `${item.y}px`,
                      width: `${NODE_W}px`,
                      minHeight: `${NODE_H}px`,
                      borderTopColor: stateStripeColor(nodeState(item.row)),
                    }"
                    @click="selectedNodeId = item.row.node_id"
                  >
                    <div class="dag-node__head">
                      <span class="dag-node__step mono">
                        {{ String(item.index + 1).padStart(2, '0') }}
                      </span>
                      <span class="dag-node__id mono" :title="item.row.node_id">
                        {{ item.row.node_id }}
                      </span>
                      <span
                        class="dag-node__dot"
                        :style="{ background: stateStripeColor(nodeState(item.row)) }"
                        aria-hidden="true"
                      />
                    </div>
                    <div class="dag-node__body">
                      <span class="dag-node__op mono">{{ item.row.op }}</span>
                      <div class="dag-node__foot">
                        <StatusBadge :state="nodeState(item.row)" />
                        <span v-if="item.row.cache_hit === 1" class="dag-node__cache mono">CACHE</span>
                        <span v-else-if="duration(item.row)" class="dag-node__dur mono">
                          {{ duration(item.row) }}
                        </span>
                      </div>
                    </div>
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div v-if="activeNode" class="dag-inspector">
            <div class="dag-inspector__top">
              <div class="inline-actions" style="gap: 8px; flex-wrap: wrap">
                <span class="overline overline--accent">节点检查</span>
                <span class="mono dag-inspector__id">{{ activeNode.node_id }}</span>
                <span class="dag-inspector__op mono">{{ activeNode.op }}</span>
                <StatusBadge :state="nodeState(activeNode)" />
                <span v-if="activeNode.cache_hit === 1" class="badge badge--succeeded">缓存命中</span>
                <span v-if="duration(activeNode)" class="mono muted text-xs">{{ duration(activeNode) }}</span>
              </div>
              <span v-if="activeNode.started_at" class="mono muted text-2xs">
                {{ fmtTime(activeNode.started_at) }}
                <template v-if="activeNode.finished_at"> → {{ fmtTime(activeNode.finished_at) }}</template>
              </span>
            </div>

            <div v-if="activeNode.error" class="timeline__error">{{ activeNode.error }}</div>

            <div v-if="nodeArtifacts(activeNode).length" class="dag-inspector__artifacts">
              <span class="overline">输出产物</span>
              <div class="inline-actions">
                <button
                  v-for="artifact in nodeArtifacts(activeNode)"
                  :key="artifact.artifact_id"
                  class="chip"
                  type="button"
                  @click="openArtifact(artifact)"
                >
                  {{ artifact.type }} · {{ shortId(artifact.sha256, 8) }}
                </button>
              </div>
            </div>
          </div>
        </template>

        <div v-else class="card__body">
          <ol v-if="nodes.length" class="dag-timeline">
            <li v-for="node in nodes" :key="node.node_id" class="dag-timeline__item">
              <span class="dag-timeline__dot" :class="`dag-timeline__dot--${nodeState(node)}`" />
              <div class="dag-timeline__body">
                <div class="inline-actions" style="gap: 8px; flex-wrap: wrap">
                  <span class="mono dag-timeline__id">{{ node.node_id }}</span>
                  <span class="muted mono text-xs">{{ node.op }}</span>
                  <StatusBadge :state="nodeState(node)" />
                  <span v-if="node.cache_hit === 1" class="badge badge--succeeded">缓存命中</span>
                  <span v-if="duration(node)" class="muted mono text-xs">{{ duration(node) }}</span>
                </div>
                <div v-if="node.error" class="timeline__error">{{ node.error }}</div>
                <div v-if="nodeArtifacts(node).length" class="inline-actions" style="margin-top: 8px">
                  <button
                    v-for="artifact in nodeArtifacts(node)"
                    :key="artifact.artifact_id"
                    class="chip"
                    type="button"
                    @click="openArtifact(artifact)"
                  >
                    {{ artifact.type }} · {{ shortId(artifact.sha256, 8) }}
                  </button>
                </div>
              </div>
            </li>
          </ol>
          <p v-else class="muted text-sm">尚未开始执行。</p>
        </div>
      </section>

      <section class="card">
        <div class="card__head">
          <h2 class="card__title"><Icon name="layers" /> 产物</h2>
          <span class="card__hint">内容寻址 · 点击查看</span>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th scope="col">类型</th>
                <th scope="col">产物 ID</th>
                <th scope="col">产出节点</th>
                <th scope="col" class="num">大小</th>
                <th scope="col">时间</th>
                <th scope="col" style="width: 96px" />
              </tr>
            </thead>
            <tbody>
              <tr v-for="artifact in artifacts" :key="artifact.artifact_id">
                <td data-label="类型">{{ artifact.type }}</td>
                <td data-label="产物 ID" class="mono" :title="artifact.artifact_id">
                  {{ shortId(artifact.sha256, 12) }}
                </td>
                <td data-label="产出节点" class="mono">{{ artifact.producer_node || '—' }}</td>
                <td data-label="大小" class="num">{{ fmtBytes(artifact.size_bytes) }}</td>
                <td data-label="时间" class="mono nowrap">{{ fmtTime(artifact.created_at) }}</td>
                <td data-label="操作">
                  <button class="btn btn--ghost btn--sm" type="button" @click="openArtifact(artifact)">
                    <Icon name="eye" :size="13" />
                    查看
                  </button>
                </td>
              </tr>
              <tr v-if="!artifacts.length">
                <td colspan="6" class="muted" style="padding: 20px">还没有产物</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>

    <div v-if="preview" class="dag-preview" role="dialog" aria-modal="true" @click.self="closePreview">
      <div class="card dag-preview__dialog">
        <div class="card__head">
          <h2 class="card__title">
            <Icon name="git-branch" />
            {{ preview.type }} · <span class="mono">{{ shortId(preview.row.sha256, 12) }}</span>
          </h2>
          <button class="btn btn--ghost btn--sm" type="button" @click="closePreview">
            <Icon name="x" :size="13" />
            关闭
          </button>
        </div>
        <div class="card__body">
          <pre v-if="preview.type === 'Text'" class="code-block dag-preview__text">{{ previewMarkdown }}</pre>
          <img
            v-else-if="preview.type === 'Figure' && previewSvg"
            :src="previewSvg"
            alt="figure"
            class="dag-preview__figure"
          />
          <pre v-else class="code-block dag-preview__text">{{ previewJson }}</pre>
        </div>
      </div>
    </div>

    <ConfirmDialog
      :open="pendingConfirm === 'reject'"
      title="确认拒绝代码审核？"
      message="拒绝会终止该工作流，已生成的产物不会继续发布。"
      confirm-label="确认拒绝"
      danger
      :busy="!!busy"
      @confirm="act('reject')"
      @cancel="pendingConfirm = ''"
    />
    <ConfirmDialog
      :open="pendingConfirm === 'cancel'"
      title="确认取消该运行？"
      message="取消后任务会停止且不能恢复。"
      confirm-label="确认取消"
      danger
      :busy="!!busy"
      @confirm="act('cancel')"
      @cancel="pendingConfirm = ''"
    />
  </div>
</template>

<style scoped>
.dag-back-row {
  margin-bottom: var(--sp-3);
}

.dag-meta-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
}

.dag-id {
  color: var(--text-2);
  font-size: var(--fs-sm);
}

.dag-alert {
  margin-bottom: var(--sp-4);
}

.dag-approve-card {
  margin-bottom: var(--sp-5);
  border-left: 3px solid var(--st-await-dot);
}

.dag-section {
  margin-bottom: var(--sp-5);
}

.kpi__value--time {
  font-size: clamp(18px, 1.8vw, var(--fs-lg));
  line-height: 1.3;
}

/* Drafting-paper execution canvas */
.dag-canvas-wrap {
  position: relative;
}

.dag-canvas-hud {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 9px 16px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--panel);
  font-size: var(--fs-2xs);
  color: var(--text-3);
}

.dag-zoom {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 6px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  color: var(--text-2);
}

.dag-zoom button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border: 0;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-2);
  cursor: pointer;
}

.dag-zoom button:hover {
  background: var(--surface-hover);
  color: var(--text-1);
}

.dag-canvas {
  overflow: auto;
  min-height: 224px;
}

.dag-world {
  position: relative;
}

.dag-stage {
  position: relative;
  transform-origin: 0 0;
}

.dag-svg {
  position: absolute;
  inset: 0;
  overflow: visible;
  pointer-events: none;
}

.dag-edge {
  transition: stroke var(--t-micro) var(--ease-out), stroke-width var(--t-micro) var(--ease-out);
}

.dag-node {
  position: absolute;
  display: flex;
  flex-direction: column;
  padding: 0;
  border: 1px solid var(--border-strong);
  border-top: 3px solid var(--st-pending-dot);
  border-radius: var(--r-card);
  background: var(--surface-raised);
  color: var(--text-1);
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out),
    transform var(--t-micro) var(--ease-out);
}

.dag-node:hover {
  border-color: var(--control-border-hover);
  transform: translateY(-1px);
}

.dag-node--selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--focus-ring);
}

.dag-node__head {
  display: flex;
  align-items: center;
  gap: 7px;
  width: 100%;
  padding: 9px 11px;
  border-bottom: 1px solid var(--border-subtle);
  border-radius: calc(var(--r-card) - 2px) calc(var(--r-card) - 2px) 0 0;
  background: var(--panel);
}

.dag-node--selected .dag-node__head {
  background: var(--accent-soft);
}

.dag-node__step {
  color: var(--text-4);
  font-size: 10.5px;
  font-weight: 600;
}

.dag-node__id {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dag-node__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
}

.dag-node__body {
  display: flex;
  flex: 1;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 10px 11px 11px;
}

.dag-node__op {
  overflow: hidden;
  color: var(--text-3);
  font-size: 10.5px;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.dag-node__foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.dag-node__cache {
  padding: 1px 6px;
  border: 1px solid var(--st-ok-line);
  border-radius: 999px;
  background: var(--st-ok-bg);
  color: var(--st-ok-text);
  font-size: 10px;
  font-weight: 600;
}

.dag-node__dur {
  color: var(--text-4);
  font-size: 11px;
}

.dag-inspector {
  display: grid;
  gap: 10px;
  padding: 14px 20px;
  border-top: 1px solid var(--border-subtle);
  background: var(--panel);
}

.dag-inspector__top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.dag-inspector__id {
  color: var(--text-1);
  font-size: var(--fs-sm);
  font-weight: 600;
}

.dag-inspector__op {
  padding: 1px 7px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface);
  color: var(--text-3);
  font-size: var(--fs-2xs);
  text-transform: uppercase;
}

.dag-inspector__artifacts {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

/* Sequential timeline mode */
.dag-timeline {
  list-style: none;
  margin: 0;
  padding: 0;
}

.dag-timeline__item {
  position: relative;
  display: flex;
  gap: 12px;
  padding: 11px 0 0 4px;
}

.dag-timeline__item:not(:last-child)::before {
  content: '';
  position: absolute;
  top: 21px;
  bottom: -21px;
  left: 8px;
  width: 1px;
  background: var(--border);
}

.dag-timeline__dot {
  position: relative;
  z-index: 1;
  width: 9px;
  height: 9px;
  margin-top: 6px;
  border-radius: 50%;
  flex: none;
  background: var(--st-pending-dot);
}

.dag-timeline__dot--succeeded {
  background: var(--st-ok-dot);
}

.dag-timeline__dot--failed {
  background: var(--st-fail-dot);
}

.dag-timeline__dot--running {
  background: var(--st-running-dot);
  box-shadow: 0 0 0 3px var(--st-running-bg);
}

.dag-timeline__dot--paused,
.dag-timeline__dot--awaiting_approval {
  background: var(--st-await-dot);
}

.dag-timeline__body {
  min-width: 0;
  flex: 1;
  padding-bottom: 11px;
  border-bottom: 1px solid var(--border-subtle);
}

.dag-timeline__item:last-child .dag-timeline__body {
  padding-bottom: 4px;
  border-bottom: 0;
}

.dag-timeline__id {
  color: var(--text-1);
  font-weight: 600;
}

.timeline__error {
  margin-top: 6px;
  padding: 9px 12px;
  border: 1px solid var(--st-fail-line);
  border-left: 3px solid var(--st-fail-dot);
  border-radius: var(--r-ctl);
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  white-space: pre-wrap;
}

/* Artifact preview modal */
.dag-preview {
  position: fixed;
  inset: 0;
  z-index: 70;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--scrim);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
}

.dag-preview__dialog {
  width: min(920px, 100%);
  max-height: 82vh;
  overflow: auto;
  box-shadow: var(--shadow-pop);
}

.dag-preview__text {
  max-height: 60vh;
}

.dag-preview__figure {
  display: block;
  max-width: 100%;
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-raised);
}
</style>
