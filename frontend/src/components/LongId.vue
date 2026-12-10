<script setup lang="ts">
/** 长标识（run/task/对象 ID）：中部省略显示，悬停看全值，可选复制按钮。 */
import { computed } from 'vue'
import CopyButton from './CopyButton.vue'

const props = withDefaults(
  defineProps<{ value: string; head?: number; tail?: number; copy?: boolean; label?: string }>(),
  { head: 10, tail: 6, copy: true, label: 'ID' },
)

const truncated = computed(() => props.value.length > props.head + props.tail + 1)
const shown = computed(() =>
  truncated.value
    ? `${props.value.slice(0, props.head)}…${props.value.slice(-props.tail)}`
    : props.value,
)
</script>

<template>
  <span class="long-id">
    <code class="long-id__code" :title="value">{{ shown }}</code>
    <CopyButton v-if="copy" :value="value" :label="label" />
  </span>
</template>

<style scoped>
.long-id {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.long-id__code {
  overflow: hidden;
  padding: 2px 9px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-soft);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  letter-spacing: 0.02em;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
