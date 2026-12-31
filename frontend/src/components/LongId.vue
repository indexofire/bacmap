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
    <CopyButton v-if="copy" class="long-id__copy" :value="value" :label="label" />
  </span>
</template>

<style scoped>
.long-id {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  max-width: 100%;
  vertical-align: middle;
}

.long-id__code {
  overflow: hidden;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--surface-faint);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums lining-nums;
  letter-spacing: 0.015em;
  line-height: 1.45;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.long-id:hover .long-id__code,
.long-id:focus-within .long-id__code {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}

@media (hover: hover) {
  .long-id__copy {
    opacity: 0.68;
    transition:
      opacity var(--t-micro) var(--ease-out),
      background-color var(--t-micro) var(--ease-out),
      border-color var(--t-micro) var(--ease-out),
      color var(--t-micro) var(--ease-out);
  }

  .long-id:hover .long-id__copy,
  .long-id:focus-within .long-id__copy,
  .long-id__copy.copy-btn--copied {
    opacity: 1;
  }
}
</style>
