<script setup lang="ts">
/** 可排序表头：`<th>` + 排序按钮（箭头/无障碍状态与 SamplesView 一致）。 */
import { computed } from 'vue'

const props = defineProps<{
  label: string
  field: string
  /** 当前排序字段（与 field 相同则高亮）。 */
  active?: string
  order?: 'asc' | 'desc'
  /** 列含义提示（作为 title 的一部分）。 */
  hint?: string
}>()

const emit = defineEmits<{ (event: 'sort', field: string): void }>()

const isActive = computed(() => props.active === props.field)
const ariaSort = computed<'ascending' | 'descending' | 'none'>(() => {
  if (!isActive.value) return 'none'
  return props.order === 'desc' ? 'descending' : 'ascending'
})
const arrow = computed(() => {
  if (!isActive.value) return '↕'
  return props.order === 'desc' ? '↓' : '↑'
})
const title = computed(() =>
  props.hint ? `${props.label}：${props.hint}（点击排序）` : `点击按${props.label}排序`,
)
</script>

<template>
  <th scope="col" :aria-sort="ariaSort">
    <button
      type="button"
      class="th-sort"
      :class="{ 'is-active': isActive }"
      :title="title"
      @click="emit('sort', field)"
    >
      {{ label }} <span class="th-sort__arrow" aria-hidden="true">{{ arrow }}</span>
    </button>
  </th>
</template>

<style scoped>
.th-sort {
  border-radius: 3px;
  transition: color var(--t-micro) var(--ease-out);
}

.th-sort__arrow {
  transition:
    opacity var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.th-sort:hover .th-sort__arrow,
.th-sort:focus-visible .th-sort__arrow {
  opacity: 0.85;
}
</style>
