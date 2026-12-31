<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import Icon from './Icon.vue'
import PlanBadge from './PlanBadge.vue'
import { shortId } from '../lib/format'
import { useAuth } from '../composables/useAuth'
import { useChat } from '../composables/useChat'
import type { ChatPageContext, ChatPlanCard } from '../types'

const props = withDefaults(
  defineProps<{ card: ChatPlanCard; pageContext?: ChatPageContext | null }>(),
  { pageContext: null },
)
const { hasPermission } = useAuth()
const chat = useChat()
const rejecting = ref(false)
const rejectReason = ref('')
const busy = ref(false)

const canConfirm = computed(
  () =>
    hasPermission('plan.confirm') &&
    props.card.can_confirm !== false &&
    props.card.state === 'awaiting_confirmation',
)
const isInterrupted = computed(() => props.card.interrupted === true)

interface TaskRow {
  type: string
  summary: string[]
  skipSteps: string[]
  toolOverrides: string[]
  assumptions: string[]
  detailKind: 'script' | 'draft' | ''
  detail: string
}

const STEP_LABELS: Record<string, string> = {
  qc: 'fastp 质控',
  taxonomy_validate: 'CheckM2+GTDB-Tk',
  checkm2_qc: 'CheckM2 质控门',
  snv_ska: 'SKA2 SNV',
  mlst: 'MLST',
  amr: 'AMRFinderPlus',
  gspec_typing: 'gspec 分型',
  panel_screens: '筛查面板',
  dec_shigella: 'DEC 致病型',
  cgmlst: 'cgMLST',
  snp: 'SNP 进化树',
  recombination: '同源重组',
  annotation: '基因组注释',
}

function formatToolOverrides(raw: unknown): string[] {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return []
  const out: string[] = []
  for (const [tool, sec] of Object.entries(raw as Record<string, unknown>)) {
    if (!sec || typeof sec !== 'object' || Array.isArray(sec)) continue
    const pairs: string[] = []
    for (const [k, v] of Object.entries(sec as Record<string, unknown>)) {
      if (v === null || v === undefined) continue
      if (tool === 'flye' && k === 'min_overlap' && v === 0) {
        pairs.push('min_overlap=auto')
      } else if (tool === 'flye' && k === 'genome_size' && v === '') {
        pairs.push('genome_size=auto')
      } else {
        pairs.push(`${k}=${String(v)}`)
      }
    }
    if (pairs.length) out.push(`${tool}: ${pairs.join(', ')}`)
  }
  return out
}

function taskRow(task: Record<string, unknown>): TaskRow {
  const type = String(task.task_type ?? '?')
  const summary: string[] = []
  const samples = task.samples
  if (Array.isArray(samples) && samples.length) {
    summary.push(`样本 ${samples.map((s) => String(s)).join(', ')}`)
  }
  for (const key of ['fasta_dir', 'fastq_dir', 'data_path'] as const) {
    if (typeof task[key] === 'string' && task[key]) summary.push(String(task[key]))
  }
  if (typeof task.pipeline === 'string' && task.pipeline) {
    summary.push(`流程 ${task.pipeline}`)
  }
  if (task.annotation === false) {
    summary.push('关闭注释')
  }
  if (task.scope && typeof task.scope === 'object') {
    const keys = Object.keys(task.scope as Record<string, unknown>)
    if (keys.length) summary.push(`scope: ${keys.join(', ')}`)
  }
  if (typeof task.objective === 'string' && task.objective) {
    summary.push(task.objective.slice(0, 80))
  }
  if (task.analysis === 'gaxis') {
    summary.push(
      task.gaxis_action === 'reproduce'
        ? `gaxis 复现 ${String(task.manifest_id ?? '')}`
        : `gaxis 导入 ${String(task.source ?? '')}`,
    )
  }
  const skipSteps = Array.isArray(task.skip_steps)
    ? task.skip_steps
        .map((s) => String(s))
        .filter(Boolean)
        .map((s) => (STEP_LABELS[s] ? `${STEP_LABELS[s]} (${s})` : s))
    : []
  const toolOverrides = formatToolOverrides(task.tool_params)
  const assumptions = Array.isArray(task.input_assumptions)
    ? task.input_assumptions.map((s) => String(s).trim()).filter(Boolean)
    : []
  let detailKind: TaskRow['detailKind'] = ''
  let detail = ''
  if (typeof task.script === 'string' && task.script) {
    detailKind = 'script'
    detail = task.script
  } else if (typeof task.draft === 'string' && task.draft) {
    detailKind = 'draft'
    detail = task.draft
  }
  return { type, summary, skipSteps, toolOverrides, assumptions, detailKind, detail }
}

const rows = computed(() => props.card.tasks.map(taskRow))

onMounted(() => {
  if (props.card.state === 'awaiting_confirmation') {
    void chat.refreshPlanCard(props.card)
  }
})

async function confirm() {
  if (busy.value) return
  busy.value = true
  try {
    await chat.confirmPlanCard(props.card)
  } finally {
    busy.value = false
  }
}

async function confirmAndResume() {
  if (busy.value || chat.streaming.value) return
  busy.value = true
  try {
    await chat.confirmAndResumePlanCard(props.card, props.pageContext)
  } finally {
    busy.value = false
  }
}

async function reject() {
  const reason = rejectReason.value.trim()
  if (!reason || busy.value) return
  busy.value = true
  try {
    await chat.rejectPlanCard(props.card, reason)
    rejecting.value = false
    rejectReason.value = ''
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="plan-card">
    <div class="plan-card__kicker">
      <span class="overline overline--accent">
        <Icon name="plans" :size="12" />
        分析计划
      </span>
      <div class="plan-card__badges">
        <PlanBadge :state="card.state" />
        <span
          v-if="isInterrupted && card.state === 'awaiting_confirmation'"
          class="badge badge--awaiting_approval"
          title="本轮对话因等待计划确认而暂停，确认后将自动继续"
        >
          待确认继续
        </span>
      </div>
    </div>

    <div class="plan-card__head">
      <span class="plan-card__title">
        计划 <span class="mono plan-card__id">{{ shortId(card.plan_id, 8) }}</span>
        <span class="mono muted plan-card__ver">v{{ card.version }}</span>
      </span>
      <span class="plan-card__hash mono" :title="card.plan_hash">{{ card.short_hash }}</span>
      <RouterLink class="plan-card__link" :to="`/plans/${card.plan_id}`" title="查看计划详情" aria-label="查看计划详情">
        <Icon name="external-link" :size="13" />
      </RouterLink>
    </div>

    <p v-if="card.rationale" class="plan-card__rationale">{{ card.rationale }}</p>

    <ul class="plan-card__tasks">
      <li v-for="(row, i) in rows" :key="i" class="plan-card__task">
        <span class="plan-card__task-type mono">{{ row.type }}</span>
        <span v-for="(s, j) in row.summary" :key="j" class="plan-card__task-param">{{ s }}</span>
        <div v-if="row.skipSteps.length || row.toolOverrides.length" class="plan-card__overrides">
          <span
            v-for="(step, k) in row.skipSteps"
            :key="'skip-' + k"
            class="plan-card__chip plan-card__chip--skip"
          >
            跳过：{{ step }}
          </span>
          <span
            v-for="(ov, k) in row.toolOverrides"
            :key="'ov-' + k"
            class="plan-card__chip plan-card__chip--tool mono"
          >
            {{ ov }}
          </span>
        </div>
        <ul v-if="row.assumptions.length" class="plan-card__assumptions">
          <li v-for="(note, k) in row.assumptions" :key="k">{{ note }}</li>
        </ul>
        <details v-if="row.detail" class="plan-card__detail">
          <summary>{{ row.detailKind === 'script' ? '审查脚本' : '审查草稿' }}（{{ row.detail.length }} 字符）</summary>
          <pre class="plan-card__pre">{{ row.detail }}</pre>
        </details>
      </li>
    </ul>

    <div v-if="card.task_ids?.length" class="plan-card__tasks-links">
      <RouterLink
        v-for="tid in card.task_ids"
        :key="tid"
        class="plan-card__task-link mono"
        :to="`/tasks/${tid}`"
      >
        {{ shortId(tid, 10) }}
      </RouterLink>
    </div>

    <div v-if="canConfirm" class="plan-card__actions">
      <button
        v-if="isInterrupted"
        class="btn btn--primary btn--sm"
        type="button"
        :disabled="busy || chat.streaming.value"
        @click="confirmAndResume"
      >
        <Icon name="play" :size="13" />
        确认并继续对话
      </button>
      <button
        class="btn btn--sm"
        :class="isInterrupted ? 'btn--ghost' : 'btn--primary'"
        type="button"
        :disabled="busy"
        @click="confirm"
      >
        <Icon name="check" :size="14" />
        {{ isInterrupted ? '仅确认提交' : '确认并提交' }}
      </button>
      <button
        v-if="!isInterrupted"
        class="btn btn--ghost btn--sm"
        type="button"
        :disabled="busy || chat.streaming.value"
        title="确认提交计划并自动继续当前对话"
        @click="confirmAndResume"
      >
        <Icon name="play" :size="13" />
        确认并继续对话
      </button>
      <button
        class="btn btn--ghost btn--sm"
        type="button"
        :disabled="busy"
        @click="rejecting = !rejecting"
      ><Icon name="ban" :size="13" />
        拒绝
      </button>
      <div v-if="rejecting" class="plan-card__reject">
        <input
          v-model="rejectReason"
          class="input plan-card__reject-input"
          type="text"
          placeholder="拒绝原因（必填）"
          @keydown.enter.prevent="reject"
        />
        <button
          class="btn btn--danger btn--sm"
          type="button"
          :disabled="busy || !rejectReason.trim()"
          @click="reject"
        ><Icon name="x-circle" :size="14" />
          确认拒绝
        </button>
      </div>
    </div>
    <p v-else-if="card.state === 'awaiting_confirmation'" class="plan-card__wait muted">
      等待分析员或管理员确认 ·
      <RouterLink :to="`/plans/${card.plan_id}`">在计划页查看</RouterLink>
    </p>
  </div>
</template>

<style scoped>
.plan-card {
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  background: var(--surface);
  border-radius: var(--r-card);
  padding: var(--sp-3) var(--sp-4);
  margin: var(--sp-2) 0;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.plan-card__kicker {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.plan-card__badges {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.plan-card__head {
  display: flex;
  align-items: baseline;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}
.plan-card__title {
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 520;
  letter-spacing: -0.01em;
  color: var(--text-1);
  margin-right: auto;
}
.plan-card__id {
  font-size: 14px;
  font-weight: 500;
}
.plan-card__ver {
  font-size: var(--fs-xs);
  margin-left: 4px;
}
.plan-card__hash {
  font-size: var(--fs-2xs);
  color: var(--text-3);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--panel);
  padding: 1px 6px;
}
.plan-card__link {
  color: var(--link);
  display: inline-flex;
  align-items: center;
  padding: 3px;
  border-radius: var(--r-sm);
  transition: background-color var(--t-micro) var(--ease-out);
}
.plan-card__link:hover {
  background: var(--surface-hover);
}
.plan-card__rationale {
  margin: 0;
  color: var(--text-2);
  font-size: var(--fs-sm);
  line-height: 1.6;
}
.plan-card__tasks {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--border-subtle);
}
.plan-card__task {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding: 7px 0;
  border-bottom: 1px solid var(--border-subtle);
  font-size: var(--fs-sm);
  color: var(--text-2);
}
.plan-card__task:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}
.plan-card__task-type {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  padding: 1px 7px;
  font-size: var(--fs-xs);
  color: var(--text-1);
}
.plan-card__task-param {
  color: var(--text-3);
  font-size: var(--fs-xs);
}
.plan-card__overrides {
  width: 100%;
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 2px;
}
.plan-card__chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: var(--r-sm);
  font-size: var(--fs-2xs);
  line-height: 1.5;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text-2);
}
.plan-card__chip--skip {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--accent);
}
.plan-card__chip--tool {
  color: var(--text-1);
}
.plan-card__assumptions {
  width: 100%;
  margin: 2px 0 0;
  padding: 0 0 0 16px;
  font-size: var(--fs-xs);
  color: var(--text-3);
  line-height: 1.5;
}
.plan-card__detail {
  width: 100%;
  margin-top: 2px;
}
.plan-card__detail summary {
  cursor: pointer;
  color: var(--link);
  font-size: var(--fs-xs);
}
.plan-card__pre {
  max-height: 220px;
  overflow: auto;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  padding: var(--sp-2) var(--sp-3);
  margin: 6px 0 0;
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-all;
}
.plan-card__tasks-links {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.plan-card__task-link {
  color: var(--link);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--panel);
  padding: 2px 8px;
  font-size: var(--fs-xs);
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}
.plan-card__task-link:hover {
  border-color: var(--accent-line);
  background: var(--surface-hover);
}
.plan-card__actions {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
  padding-top: var(--sp-2);
  border-top: 1px solid var(--border-subtle);
}
.plan-card__reject {
  display: flex;
  gap: var(--sp-2);
  flex: 1;
  min-width: 200px;
}
.plan-card__reject-input {
  flex: 1;
  min-height: 30px;
  padding: 4px 9px;
}
.plan-card__wait {
  margin: 0;
  padding-top: var(--sp-2);
  border-top: 1px solid var(--border-subtle);
  font-size: var(--fs-xs);
}
</style>
