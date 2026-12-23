<script setup lang="ts">
/**
 * 表格列显示控制（v1.10.68）。
 *
 * 用途：宽表（样本 11 列、菌株 9 列）在 1280/笔记本上原文会挤压；
 * 这里让用户勾选需要的列，选择按 `storageKey` 记忆在浏览器。
 */
import { onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from './Icon.vue'
import { safeRemoveStorage, safeSetStorage } from '../lib/storage'

const props = defineProps<{
  columns: Array<{ key: string; label: string }>
  modelValue: string[]
  storageKey: string
}>()
const emit = defineEmits<{ 'update:modelValue': [string[]] }>()

const open = ref(false)
const root = ref<HTMLElement | null>(null)

const isOn = (key: string) => props.modelValue.includes(key)

function toggle(key: string) {
  const next = isOn(key)
    ? props.modelValue.filter((k) => k !== key)
    : [...props.modelValue, key]
  // 至少保留一列，避免把表清空
  if (!next.length) return
  emit('update:modelValue', next)
  safeSetStorage(props.storageKey, next.join(','))
}

function reset() {
  const all = props.columns.map((c) => c.key)
  emit('update:modelValue', all)
  safeRemoveStorage(props.storageKey)
}

function onDocClick(event: MouseEvent) {
  if (!open.value) return
  if (root.value && !root.value.contains(event.target as Node)) open.value = false
}
function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape') open.value = false
}

onMounted(() => {
  document.addEventListener('click', onDocClick)
  document.addEventListener('keydown', onKey)
})
onBeforeUnmount(() => {
  document.removeEventListener('click', onDocClick)
  document.removeEventListener('keydown', onKey)
})
</script>

<template>
  <div ref="root" class="colmenu">
    <button
      class="btn btn--ghost btn--sm"
      type="button"
      :aria-expanded="open"
      aria-haspopup="true"
      title="显示/隐藏列"
      @click="open = !open"
    >
      <Icon name="sliders" :size="13" />
      列
      <span class="chip__count">{{ modelValue.length }}/{{ columns.length }}</span>
    </button>
    <div v-if="open" class="colmenu__pop" role="group" aria-label="显示列">
      <label v-for="col in columns" :key="col.key" class="colmenu__item">
        <input type="checkbox" :checked="isOn(col.key)" @change="toggle(col.key)" />
        <span>{{ col.label }}</span>
      </label>
      <button class="colmenu__reset" type="button" @click="reset">恢复默认</button>
    </div>
  </div>
</template>

<style scoped>
.colmenu {
  position: relative;
}
.colmenu__pop {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  display: grid;
  gap: 2px;
  min-width: 180px;
  max-height: 320px;
  overflow-y: auto;
  padding: 8px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--panel);
  box-shadow: var(--shadow-pop);
}
.colmenu__item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 6px;
  border-radius: var(--r-sm);
  color: var(--text-2);
  font-size: var(--fs-xs);
  cursor: pointer;
}
.colmenu__item:hover {
  background: var(--surface-hover);
}
.colmenu__item input {
  accent-color: var(--accent);
}
.colmenu__reset {
  margin-top: 6px;
  padding: 6px;
  border: 0;
  border-top: 1px solid var(--border-subtle);
  background: none;
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-xs);
  cursor: pointer;
}
.colmenu__reset:hover {
  color: var(--text-1);
}
</style>
