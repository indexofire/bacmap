<script setup lang="ts">
/**
 * 表格列显示控制（v1.10.68）。
 *
 * 用途：宽表（样本 11 列、菌株 9 列）在 1280/笔记本上原文会挤压；
 * 这里让用户勾选需要的列，选择按 `storageKey` 记忆在浏览器。
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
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
const triggerEl = ref<HTMLButtonElement | null>(null)

const knownKeys = computed(() => new Set(props.columns.map((c) => c.key)))
const validSelected = computed(() => {
  const seen = new Set<string>()
  return props.modelValue.filter((k) => {
    if (!knownKeys.value.has(k) || seen.has(k)) return false
    seen.add(k)
    return true
  })
})

const isOn = (key: string) => validSelected.value.includes(key)
const isLastSelected = (key: string) => isOn(key) && validSelected.value.length <= 1

function toggle(key: string, event?: Event) {
  if (!knownKeys.value.has(key)) return
  const current = validSelected.value
  const next = current.includes(key)
    ? current.filter((k) => k !== key)
    : [...current, key]
  // 至少保留一列，避免把表清空
  if (!next.length) {
    if (event?.target && 'checked' in event.target) {
      ;(event.target as HTMLInputElement).checked = true
    }
    return
  }
  safeSetStorage(props.storageKey, next.join(','))
  emit('update:modelValue', next)
}

function reset() {
  const all = props.columns.map((c) => c.key)
  safeRemoveStorage(props.storageKey)
  emit('update:modelValue', all)
}

function onDocClick(event: MouseEvent) {
  if (!open.value) return
  if (root.value && !root.value.contains(event.target as Node)) open.value = false
}
function onKey(event: KeyboardEvent) {
  if (!open.value || event.key !== 'Escape') return
  event.preventDefault()
  event.stopPropagation()
  open.value = false
  triggerEl.value?.focus()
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
      ref="triggerEl"
      class="btn btn--ghost btn--sm colmenu__trigger"
      :class="{ 'is-open': open }"
      type="button"
      :aria-expanded="open"
      aria-haspopup="true"
      title="显示/隐藏列"
      @click="open = !open"
    >
      <Icon name="sliders" :size="13" />
      列
      <span class="chip__count">{{ validSelected.length }}/{{ columns.length }}</span>
    </button>
    <div v-if="open" class="colmenu__pop" role="group" aria-label="显示列">
      <label v-for="col in columns" :key="col.key" class="colmenu__item">
        <input
          type="checkbox"
          :checked="isOn(col.key)"
          :disabled="isLastSelected(col.key)"
          @change="toggle(col.key, $event)"
        />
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

.colmenu__trigger.is-open {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}

.colmenu__pop {
  position: absolute;
  top: calc(100% + 6px);
  right: 0;
  z-index: 40;
  display: grid;
  gap: 2px;
  min-width: 184px;
  max-height: 320px;
  overflow-y: auto;
  padding: 6px;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-card);
  background: var(--surface-raised);
  box-shadow: var(--shadow-pop);
  animation: colmenu-in 140ms var(--ease-out);
}

@keyframes colmenu-in {
  from {
    opacity: 0;
    transform: translateY(-4px);
  }
}

.colmenu__item {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 30px;
  padding: 4px 8px;
  border-radius: var(--r-sm);
  color: var(--text-2);
  font-size: var(--fs-xs);
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.colmenu__item:hover {
  background: var(--surface-hover);
  color: var(--text-1);
}

.colmenu__item input {
  margin: 0;
  accent-color: var(--accent);
  cursor: pointer;
}

.colmenu__reset {
  margin-top: 4px;
  padding: 7px 8px 5px;
  border: 0;
  border-top: 1px solid var(--border-subtle);
  border-radius: 0 0 var(--r-sm) var(--r-sm);
  background: transparent;
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-xs);
  text-align: left;
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.colmenu__reset:hover,
.colmenu__reset:focus-visible {
  background: var(--surface-hover);
  color: var(--accent);
}
</style>
