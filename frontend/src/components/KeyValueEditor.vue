<script setup lang="ts">
import { ref, toRaw, watch } from 'vue'
import Icon from './Icon.vue'

interface Row {
  id: number
  key: string
  originalKey: string
  value: string
  original: unknown
}

const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

const props = defineProps<{
  modelValue: Record<string, unknown>
  disabled?: boolean
}>()
const emit = defineEmits<{ 'update:modelValue': [Record<string, unknown>] }>()

let nextId = 1
let lastEmitted: Record<string, unknown> | null = null

function fromRecord(value: Record<string, unknown>): Row[] {
  return Object.entries(value ?? {})
    .filter(([key]) => !FORBIDDEN_KEYS.has(key))
    .map(([key, item]) => ({
      id: nextId++,
      key,
      originalKey: key,
      value:
        item === null || item === undefined
          ? ''
          : typeof item === 'object'
            ? JSON.stringify(item)
            : String(item),
      original: item,
    }))
}

const rows = ref<Row[]>(fromRecord(props.modelValue ?? {}))

watch(
  () => props.modelValue,
  (next) => {
    if (next && toRaw(next) === lastEmitted) return
    lastEmitted = null
    rows.value = fromRecord(next ?? {})
  },
)

function coerce(row: Row): unknown {
  if (row.key.trim() !== row.originalKey) return row.value
  if (typeof row.original === 'number') {
    const parsed = Number(row.value)
    return row.value.trim() !== '' && Number.isFinite(parsed) ? parsed : row.value
  }
  if (typeof row.original === 'boolean') {
    const normalized = row.value.trim().toLowerCase()
    if (normalized === 'true') return true
    if (normalized === 'false') return false
    return row.value
  }
  if (row.original !== null && typeof row.original === 'object') {
    try {
      return JSON.parse(row.value)
    } catch {
      return row.value
    }
  }
  return row.value
}

function emitValue() {
  const out: Record<string, unknown> = {}
  for (const row of rows.value) {
    const key = row.key.trim()
    if (!key || FORBIDDEN_KEYS.has(key)) continue
    out[key] = coerce(row)
  }
  lastEmitted = out
  emit('update:modelValue', out)
}

function addRow() {
  rows.value.push({ id: nextId++, key: '', originalKey: '', value: '', original: undefined })
}

function removeRow(index: number) {
  rows.value.splice(index, 1)
  emitValue()
}
</script>

<template>
  <div class="kv-editor">
    <div v-if="rows.length" class="kv-editor__list">
      <div v-for="(row, index) in rows" :key="row.id" class="kv-editor__row">
        <input
          v-model="row.key"
          class="input input--mono kv-editor__key"
          placeholder="字段名"
          :disabled="disabled"
          @input="emitValue"
        />
        <input
          v-model="row.value"
          class="input kv-editor__val"
          :class="{
            'input--mono':
              row.key.trim() === row.originalKey &&
              row.original !== null &&
              typeof row.original === 'object',
          }"
          placeholder="值"
          :disabled="disabled"
          @input="emitValue"
        />
        <button
          class="icon-btn icon-btn--danger kv-editor__remove"
          type="button"
          :disabled="disabled"
          aria-label="删除该字段"
          title="删除该字段"
          @click="removeRow(index)"
        >
          <Icon name="trash" :size="14" />
        </button>
      </div>
    </div>
    <div class="kv-editor__foot">
      <button class="btn btn--ghost btn--sm" type="button" :disabled="disabled" @click="addRow">
        <Icon name="plus" :size="13" />
        添加字段
      </button>
    </div>
  </div>
</template>

<style scoped>
.kv-editor {
  display: grid;
  gap: 8px;
}

.kv-editor__list {
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--panel);
}

.kv-editor__row {
  display: grid;
  grid-template-columns: minmax(140px, 1fr) minmax(180px, 2fr) auto;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-subtle);
}

.kv-editor__row:last-child {
  border-bottom: 0;
}

.kv-editor__key,
.kv-editor__val {
  min-width: 0;
  min-height: 34px;
  padding: 6px 10px;
}

.kv-editor__remove {
  width: 32px;
  height: 32px;
  border-color: var(--border);
  background: var(--surface);
}

.kv-editor__foot {
  display: flex;
}

@media (max-width: 640px) {
  .kv-editor__row {
    grid-template-columns: minmax(0, 1fr) auto;
  }

  .kv-editor__key {
    grid-column: 1 / -1;
  }
}
</style>
