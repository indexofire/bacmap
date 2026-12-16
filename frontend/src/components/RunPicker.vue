<script setup lang="ts">
/** 运行记录选择器：按 run ID、样本 ID 或日期搜索，避免让用户背 32 位 ID。 */
import { computed, ref } from 'vue'
import Icon from './Icon.vue'
import { fmtTime, shortId } from '../lib/format'
import type { RunRow } from '../types'

const props = defineProps<{ modelValue: string; runs: RunRow[] }>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()

const query = ref('')
const open = ref(false)
const includeIncomplete = ref(false)

const selected = computed(() => props.runs.find((run) => run.run_id === props.modelValue))

const candidates = computed(() =>
  includeIncomplete.value ? props.runs : props.runs.filter((run) => run.usable !== false),
)

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  const rows = q
    ? candidates.value.filter((run) => {
        const haystack = [
          run.run_id,
          run.task_id ?? '',
          run.workflow ?? '',
          run.task_state ?? '',
          run.started_at ?? '',
          ...(run.strain_ids ?? []),
        ]
          .join(' ')
          .toLowerCase()
        return haystack.includes(q)
      })
    : candidates.value
  return rows.slice(0, 50)
})

function label(run: RunRow): string {
  const count = run.strain_ids?.length ?? 0
  const date = run.started_at ? fmtTime(run.started_at) : '时间未知'
  return `${date} · ${count} 株`
}

function samplePreview(run: RunRow): string {
  const ids = run.strain_ids ?? []
  const head = ids.slice(0, 4).join(', ')
  return ids.length > 4 ? `${head}…` : head || '无样本'
}

function pick(runId: string): void {
  emit('update:modelValue', runId)
  open.value = false
  query.value = ''
}

function clear(): void {
  emit('update:modelValue', '')
  open.value = true
}
</script>

<template>
  <div class="run-picker">
    <p v-if="selected && selected.usable === false" class="run-picker__warning">
      该 run 所属任务未成功或未完成；结果可能不完整，建议只用于排查/重分析。
    </p>
    <div v-if="selected" class="run-picker__selected">
      <button type="button" class="run-picker__current" @click="open = !open">
        <span class="run-picker__date">{{ label(selected) }}</span>
        <span class="run-picker__samples">{{ samplePreview(selected) }}</span>
        <span
          v-if="selected.task_state && selected.task_state !== 'succeeded'"
          class="run-picker__state is-warn"
        >{{ selected.task_state }}</span>
        <code class="run-picker__id" :title="selected.run_id">
          {{ shortId(selected.run_id, 18) }}
        </code>
        <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
      </button>
      <button type="button" class="run-picker__clear" title="清除选择" @click="clear">
        <Icon name="x" :size="13" />
      </button>
    </div>
    <button v-else type="button" class="run-picker__empty" @click="open = !open">
      <Icon name="search" :size="14" />
      选择运行记录（可按样本编号搜索）
      <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
    </button>

    <div v-if="open" class="run-picker__panel">
      <label class="search-mini run-picker__search">
        <Icon name="search" :size="14" />
        <input
          v-model="query"
          type="search"
          placeholder="搜索 run ID、样本编号或日期…"
          autofocus
        />
      </label>
      <label class="run-picker__toggle">
        <input v-model="includeIncomplete" type="checkbox" />
        显示失败/未完成 run（仅供排查或重分析）
      </label>
      <div class="run-picker__list">
        <button
          v-for="run in filtered"
          :key="run.run_id"
          type="button"
          class="run-picker__row"
          :class="{ 'is-selected': run.run_id === modelValue }"
          @click="pick(run.run_id)"
        >
          <span class="run-picker__row-main">
            <strong>{{ label(run) }}</strong>
            <span class="run-picker__samples">{{ samplePreview(run) }}</span>
          </span>
          <span class="run-picker__row-meta">
            <code>{{ shortId(run.run_id, 18) }}</code>
            <span v-if="run.task_state && run.task_state !== 'succeeded'" class="run-picker__state is-warn">
              {{ run.task_state }}
            </span>
            <span v-else-if="run.task_id" class="muted">task {{ shortId(run.task_id, 10) }}</span>
          </span>
        </button>
        <p v-if="!filtered.length" class="card__hint" style="padding: 12px">
          没有匹配的运行记录；换个样本编号或日期试试。
        </p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.run-picker {
  display: grid;
  gap: 8px;
}
.run-picker__selected {
  display: flex;
  align-items: stretch;
  gap: 6px;
}
.run-picker__current,
.run-picker__empty {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-width: 0;
  padding: 8px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-control);
  background: var(--surface);
  color: var(--text-2);
  text-align: left;
  cursor: pointer;
}
.run-picker__current:hover,
.run-picker__empty:hover {
  border-color: var(--accent-line);
}
.run-picker__empty {
  color: var(--text-3);
}
.run-picker__date {
  color: var(--text-1);
  font-size: var(--fs-xs);
  white-space: nowrap;
}
.run-picker__samples {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}
.run-picker__id {
  color: var(--text-4);
  font-size: var(--fs-2xs);
}
.run-picker__clear {
  display: inline-grid;
  place-items: center;
  width: 32px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-control);
  background: var(--surface);
  color: var(--text-4);
  cursor: pointer;
}
.run-picker__clear:hover {
  color: var(--text-1);
}
.run-picker__warning {
  margin: 0;
  color: var(--st-fail, #a33);
  font-size: var(--fs-2xs);
}
.run-picker__state {
  padding: 0 5px;
  border-radius: 999px;
  font-size: var(--fs-2xs);
}
.run-picker__state.is-warn {
  background: var(--st-fail-bg, #fff4f4);
  color: var(--st-fail, #a33);
}
.run-picker__toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 10px 8px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
}
.run-picker__panel {
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-control);
  background: var(--surface);
}
.run-picker__search {
  margin: 8px;
  width: calc(100% - 16px);
}
.run-picker__list {
  max-height: 280px;
  overflow: auto;
  border-top: 1px solid var(--border-subtle);
}
.run-picker__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 8px 10px;
  border: 0;
  border-bottom: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-2);
  text-align: left;
  cursor: pointer;
}
.run-picker__row:last-child {
  border-bottom: 0;
}
.run-picker__row:hover,
.run-picker__row.is-selected {
  background: var(--surface-hover);
}
.run-picker__row-main {
  display: grid;
  gap: 2px;
  min-width: 0;
}
.run-picker__row-main strong {
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 600;
}
.run-picker__row-meta {
  display: grid;
  gap: 2px;
  justify-items: end;
  white-space: nowrap;
}
.run-picker__row-meta code {
  font-size: var(--fs-2xs);
}
.run-picker__row-meta span {
  font-size: var(--fs-2xs);
}
</style>
