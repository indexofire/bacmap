<script setup lang="ts">
import { computed } from 'vue'
import { STEP_ORDER, useTaskEvents, type StepEntry } from '../composables/useTaskEvents'

/**
 * 管线步级渐进结果面板：按样本分组渲染已完成步骤及其关键结果。
 * 数据源是 useTaskEvents 共享 store（SSE 实时流 + 页面轮询回填），
 * 因此任务运行中逐个点亮，不需要等整条 pipeline 结束。
 */
const props = defineProps<{ taskId: string; subject?: string }>()

const taskEvents = useTaskEvents()

const entries = computed(() => {
  const all = taskEvents.stepsFor(props.taskId)
  if (!props.subject) return all
  return all.filter((entry) => entry.subject === props.subject)
})

const grouped = computed(() => {
  const groups = new Map<string, StepEntry[]>()
  for (const entry of entries.value) {
    const key = entry.subject || '—'
    const list = groups.get(key) ?? []
    list.push(entry)
    groups.set(key, list)
  }
  return [...groups.entries()]
})

const multiSubject = computed(() => grouped.value.length > 1)

function label(step: string): string {
  return STEP_ORDER.find(([key]) => key === step)?.[1] ?? step
}

/** 从结果摘要提取最关键的一两行展示文本。 */
function headline(entry: StepEntry): string {
  const r = entry.result
  const parts: string[] = []
  if (typeof r.species === 'string' && r.species) parts.push(r.species)
  if (typeof r.serotype === 'string' && r.serotype) parts.push(r.serotype)
  if (r.st !== undefined && r.st !== '') parts.push(`ST-${r.st}`)
  if (typeof r.hits === 'number') parts.push(`${r.hits} 命中`)
  if (typeof r.contigs === 'number') {
    const contigBits = [`${r.contigs} contigs`]
    if (typeof r.n50 === 'number') contigBits.push(`N50 ${formatLen(r.n50)}`)
    if (typeof r.gc_pct === 'number') contigBits.push(`GC ${r.gc_pct}%`)
    parts.push(contigBits.join(' · '))
  }
  if (typeof r.amr_count === 'number') parts.push(`AMR ${r.amr_count}`)
  if (typeof r.n_samples === 'number') parts.push(`${r.n_samples} 样本`)
  if (typeof r.method === 'string' && entry.step === 'species') parts.push(`(${r.method})`)
  return parts.join('；')
}

function formatLen(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)} Mb`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)} kb`
  return `${n} bp`
}
</script>

<template>
  <div v-if="entries.length" class="step-progress">
    <div v-for="[subject, steps] in grouped" :key="subject" class="step-group">
      <div v-if="multiSubject" class="step-subject">{{ subject }}</div>
      <ol class="step-list">
        <li
          v-for="(entry, index) in steps"
          :key="`${entry.subject}:${entry.step}`"
          class="step-row"
          :class="{ 'step-row--active': index === steps.length - 1 }"
        >
          <span class="step-rail" aria-hidden="true">
            <span class="step-dot" />
          </span>
          <span class="step-label">{{ label(entry.step) }}</span>
          <span v-if="headline(entry)" class="step-result">{{ headline(entry) }}</span>
        </li>
      </ol>
    </div>
  </div>
</template>

<style scoped>
.step-progress {
  margin: 4px 0 2px;
  padding: 10px 14px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--panel);
  font-size: var(--fs-xs);
  line-height: 1.55;
}

.step-group + .step-group {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
}

.step-subject {
  margin-bottom: 6px;
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.06em;
}

.step-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.step-row {
  position: relative;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 0;
  border-bottom: 1px solid var(--border-subtle);
}

.step-row:last-child {
  border-bottom: 0;
}

.step-rail {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  align-self: stretch;
  width: 14px;
  flex: none;
}

.step-row:not(:last-child) .step-rail::after {
  position: absolute;
  top: 50%;
  left: 50%;
  width: 1px;
  height: calc(100% + 10px);
  transform: translateX(-50%);
  background: var(--border-strong);
  content: '';
}

.step-dot {
  position: relative;
  z-index: 1;
  width: 8px;
  height: 8px;
  border: 2px solid var(--panel);
  border-radius: 50%;
  background: var(--st-ok-dot);
}

.step-row--active .step-dot {
  width: 9px;
  height: 9px;
  border-color: var(--panel);
  background: var(--accent);
}

.step-label {
  flex: none;
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
  white-space: nowrap;
}

.step-row--active .step-label {
  color: var(--text-1);
}

.step-result {
  min-width: 0;
  color: var(--text-2);
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums lining-nums;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.step-row--active .step-result {
  color: var(--text-1);
}
</style>
