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

let timer: number | undefined
let followUpTimer: number | undefined
let unmounted = false

const run = computed(() => view.value?.run ?? null)
const nodes = computed(() => view.value?.nodes ?? [])
const artifacts = computed(() => view.value?.artifacts ?? [])
const cacheHits = computed(() => nodes.value.filter((row) => row.cache_hit === 1).length)
const canResume = computed(() => run.value?.state === 'paused')
const canApprove = computed(
  () => run.value?.state === 'awaiting_approval' && hasPermission('task.approve'),
)
const canCancel = computed(
  () => !!run.value && ['pending', 'running', 'paused', 'awaiting_approval'].includes(run.value.state),
)

function nodeState(row: DagNodeRow): string {
  return row.state || 'pending'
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
  if (busy.value) return
  if ((action === 'approve' || action === 'reject') && !signature.value.trim()) {
    actionError.value = '签名为必填项，请填写后再提交审核。'
    return
  }
  actionError.value = ''
  busy.value = action
  try {
    if (action === 'resume') {
      await api.resumeTask(id)
      toast.info('已请求恢复')
    } else if (action === 'cancel') {
      await api.cancelTask(id)
      toast.info('已请求取消')
    } else {
      await api.approveTask(id, {
        approver: approver.value.trim() || 'web',
        decision: action,
        signature: signature.value.trim(),
      })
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
    actionError.value = transportError(exc)
    toast.err(actionError.value)
  } finally {
    busy.value = ''
    pendingConfirm.value = ''
  }
}

async function openArtifact(row: DagArtifactRow) {
  try {
    const payload = await api.researchDagArtifact(id, row.artifact_id)
    preview.value = {
      row,
      type: String(payload.type ?? row.type),
      value: payload.value,
    }
  } catch (exc) {
    toast.err(transportError(exc))
  }
}

function closePreview() {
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
  if (timer) window.clearTimeout(timer)
  if (followUpTimer) window.clearTimeout(followUpTimer)
  timer = undefined
  followUpTimer = undefined
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="inline-actions" style="margin-bottom: 8px">
          <RouterLink :to="`/tasks/${id}`" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回任务
          </RouterLink>
          <RouterLink :to="`/plans`" class="btn btn--ghost btn--sm">
            <Icon name="plans" />
            计划
          </RouterLink>
        </div>
        <span class="pagehead__icon"><Icon name="git-branch" :size="25" /></span>
        <h1 class="pagehead__title">
          <span class="inline-actions" style="gap: 10px">
            <span class="mono" :title="id">{{ shortId(id, 20) }}</span>
            <CopyButton :value="id" label="任务 ID" />
            <StatusBadge v-if="run" :state="run.state" />
          </span>
        </h1>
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
          class="btn"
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
        ><Icon name="x" />
          取消
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <div v-if="loading" class="card card--pad">
      <div class="skeleton" style="height: 180px" />
    </div>

    <template v-else-if="run">
      <div v-if="canApprove" class="card card--pad" style="margin-bottom: 16px">
        <div class="card__title" style="margin-bottom: 8px"><Icon name="shield-check" /> 代码审核</div>
        <p class="muted" style="margin-top: 0">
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
          <button class="btn" type="button" :disabled="!!busy" @click="act('approve')"><Icon name="check" />
            批准
          </button>
          <button
            class="btn btn--ghost"
            type="button"
            :disabled="!!busy"
            @click="requestAction('reject')"
          ><Icon name="ban" />
            拒绝
          </button>
        </div>
        <p v-if="actionError" class="form-error" role="alert" style="margin-top: 10px">{{ actionError }}</p>
      </div>

      <div class="card card--pad" style="margin-bottom: 16px">
        <div class="dag-summary">
          <div>
            <div class="muted">DAG 哈希</div>
            <div class="mono">{{ run.dag_hash }}</div>
          </div>
          <div>
            <div class="muted">数据级别</div>
            <div>D{{ run.data_class }}</div>
          </div>
          <div>
            <div class="muted">节点</div>
            <div>{{ nodes.length }}（缓存命中 {{ cacheHits }}）</div>
          </div>
          <div>
            <div class="muted">创建</div>
            <div>{{ fmtTime(run.created_at) }}</div>
          </div>
          <div>
            <div class="muted">更新</div>
            <div>{{ fmtTime(run.updated_at) }}</div>
          </div>
        </div>
      </div>

      <div class="card" style="margin-bottom: 16px">
        <div class="card__head">
          <div class="card__title"><Icon name="git-branch" /> 节点时间线</div>
          <div class="card__hint">按执行顺序</div>
        </div>
        <div class="card__body">
          <ol v-if="nodes.length" class="timeline">
            <li v-for="node in nodes" :key="node.node_id" class="timeline__item">
              <span class="timeline__dot" :class="`timeline__dot--${nodeState(node)}`" />
              <div class="timeline__body">
                <div class="inline-actions" style="gap: 8px; flex-wrap: wrap">
                  <span class="mono timeline__id">{{ node.node_id }}</span>
                  <span class="muted mono">{{ node.op }}</span>
                  <StatusBadge :state="nodeState(node)" />
                  <span v-if="node.cache_hit === 1" class="badge badge--succeeded">缓存命中</span>
                  <span v-if="duration(node)" class="muted">{{ duration(node) }}</span>
                </div>
                <div v-if="node.error" class="timeline__error">{{ node.error }}</div>
                <div v-if="nodeArtifacts(node).length" class="inline-actions" style="margin-top: 6px">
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
          <p v-else class="muted">尚未开始执行。</p>
        </div>
      </div>

      <div class="card">
        <div class="card__head">
          <div class="card__title"><Icon name="layers" /> 产物</div>
          <div class="card__hint">内容寻址 · 点击查看</div>
        </div>
        <div class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>类型</th>
                <th>产物 ID</th>
                <th>产出节点</th>
                <th class="num">大小</th>
                <th>时间</th>
                <th />
              </tr>
            </thead>
            <tbody>
              <tr v-for="artifact in artifacts" :key="artifact.artifact_id">
                <td>{{ artifact.type }}</td>
                <td class="mono" :title="artifact.artifact_id">
                  {{ shortId(artifact.sha256, 12) }}
                </td>
                <td class="mono">{{ artifact.producer_node || '—' }}</td>
                <td class="num">{{ fmtBytes(artifact.size_bytes) }}</td>
                <td>{{ fmtTime(artifact.created_at) }}</td>
                <td>
                  <button class="btn btn--ghost btn--sm" type="button" @click="openArtifact(artifact)"><Icon name="eye" :size="13" />
                    查看
                  </button>
                </td>
              </tr>
              <tr v-if="!artifacts.length">
                <td colspan="6" class="muted">还没有产物</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <div v-if="preview" class="dag-preview">
      <div class="card">
        <div class="card__head">
          <div class="card__title">
            <Icon name="git-branch" /> {{ preview.type }} · <span class="mono">{{ shortId(preview.row.sha256, 12) }}</span>
          </div>
          <button class="btn btn--ghost btn--sm" type="button" @click="closePreview"><Icon name="x" :size="13" />关闭</button>
        </div>
        <div class="card__body">
          <pre v-if="preview.type === 'Text'" class="dag-preview__text">{{ previewMarkdown }}</pre>
          <img
            v-else-if="preview.type === 'Figure' && previewSvg"
            :src="previewSvg"
            alt="figure"
            class="dag-preview__figure"
          />
          <pre v-else class="dag-preview__text">{{ previewJson }}</pre>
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
.dag-summary {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 16px;
}

.timeline {
  list-style: none;
  margin: 0;
  padding: 0;
}

.timeline__item {
  position: relative;
  display: flex;
  gap: 12px;
  padding: 10px 0 10px 4px;
}

.timeline__item:not(:last-child)::before {
  content: '';
  position: absolute;
  left: 8px;
  top: 26px;
  bottom: -2px;
  width: 1px;
  background: var(--border);
}

.timeline__dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  margin-top: 7px;
  flex: none;
  background: var(--st-pending-dot);
}

.timeline__dot--succeeded {
  background: var(--st-ok-dot);
}

.timeline__dot--failed {
  background: var(--st-fail-dot);
}

.timeline__dot--running {
  background: var(--st-running-dot);
  box-shadow: 0 0 0 3px var(--st-running-bg);
}

.muted {
  color: var(--text-3);
}

.timeline__body {
  min-width: 0;
  flex: 1;
}

.timeline__id {
  font-weight: 600;
}

.timeline__error {
  margin-top: 6px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  white-space: pre-wrap;
}

.chip {
  border: 1px solid var(--border);
  background: var(--surface-faint);
  color: var(--text-2);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: var(--fs-xs);
  cursor: pointer;
}

.chip:hover {
  border-color: var(--accent);
}

.dag-preview {
  position: fixed;
  inset: 0;
  z-index: 40;
  background: color-mix(in srgb, #000 55%, transparent);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
}

.dag-preview .card {
  width: min(920px, 100%);
  max-height: 82vh;
  overflow: auto;
}

.dag-preview__text {
  margin: 0;
  white-space: pre-wrap;
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  line-height: 1.6;
  max-height: 60vh;
  overflow: auto;
}

.dag-preview__figure {
  max-width: 100%;
  background: #fff;
  border-radius: 8px;
}
</style>
