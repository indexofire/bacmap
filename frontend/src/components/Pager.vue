<script setup lang="ts">
import { computed } from 'vue'
import Icon from './Icon.vue'

const props = withDefaults(
  defineProps<{
    offset: number
    limit: number
    total: number
    pageSizes?: number[]
    disabled?: boolean
  }>(),
  { pageSizes: () => [25, 50, 100, 200], disabled: false },
)

const emit = defineEmits<{
  'update:offset': [value: number]
  'update:limit': [value: number]
}>()

const pages = computed(() => Math.max(1, Math.ceil(props.total / Math.max(1, props.limit))))
const page = computed(() => Math.min(pages.value, Math.floor(props.offset / Math.max(1, props.limit)) + 1))

function go(target: number) {
  if (props.disabled) return
  const next = Math.min(pages.value, Math.max(1, target))
  emit('update:offset', (next - 1) * props.limit)
}

function changeLimit(event: Event) {
  const value = Number((event.target as HTMLSelectElement).value)
  if (!Number.isFinite(value) || value <= 0) return
  emit('update:limit', value)
}
</script>

<template>
  <div v-if="total > 0" class="pager">
    <span class="pager__summary">
      第 <strong class="pager__folio">{{ page }}</strong>
      <span class="pager__slash">/</span>
      <span class="pager__folio">{{ pages }}</span> 页
      <span class="pager__sep" aria-hidden="true">·</span>
      共 <strong class="mono">{{ total }}</strong> 条
    </span>
    <div class="pager__controls">
      <button
        class="btn btn--ghost btn--sm"
        type="button"
        :disabled="disabled || page <= 1"
        title="第一页"
        @click="go(1)"
      >
        首页
      </button>
      <button
        class="btn btn--ghost btn--sm"
        type="button"
        :disabled="disabled || page <= 1"
        @click="go(page - 1)"
      >
        <Icon name="arrow-left" :size="13" />
        上一页
      </button>
      <button
        class="btn btn--ghost btn--sm"
        type="button"
        :disabled="disabled || page >= pages"
        @click="go(page + 1)"
      >
        下一页
        <Icon name="arrow-right" :size="13" />
      </button>
      <button
        class="btn btn--ghost btn--sm"
        type="button"
        :disabled="disabled || page >= pages"
        title="最后一页"
        @click="go(pages)"
      >
        末页
      </button>
      <select
        class="select pager__size"
        :value="limit"
        aria-label="每页条数"
        :disabled="disabled"
        @change="changeLimit"
      >
        <option v-for="size in pageSizes" :key="size" :value="size">{{ size }} 条/页</option>
      </select>
    </div>
  </div>
</template>

<style scoped>
.pager {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 18px;
  border-top: 1px solid var(--border);
  background: var(--panel);
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.pager__controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.pager__summary {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
  font-variant-numeric: tabular-nums;
}

.pager__folio {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 500;
}

.pager__slash {
  color: var(--text-4);
  font-family: var(--font-display);
  font-style: italic;
}

.pager__sep {
  margin: 0 4px;
  color: var(--text-4);
}

.pager__size {
  width: 106px;
  min-height: 30px;
  height: 30px;
  padding: 0 26px 0 9px;
  font-size: var(--fs-xs);
}

@media (max-width: 640px) {
  .pager {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
