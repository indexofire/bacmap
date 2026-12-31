<script setup lang="ts">
import { computed, nextTick, ref, toRaw, watch } from 'vue'
import Icon from './Icon.vue'
import { metadataFieldKind, metadataLabel, validateMetadataValue } from '../lib/metadata'

interface Row {
  key: string
  value: string
}

const FORBIDDEN_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

const props = withDefaults(
  defineProps<{ allowed: string[]; disabled?: boolean }>(),
  { disabled: false },
)
const fields = defineModel<Record<string, string>>({ required: true })

function rowsFromFields(source: Record<string, string> | null | undefined): Row[] {
  const entries = Object.entries(source ?? {}).filter(
    ([key]) => key.trim() !== '' && !FORBIDDEN_KEYS.has(key.trim()),
  )
  if (!entries.length) return [{ key: '', value: '' }]
  return entries.map(([key, value]) => ({
    key: key.trim(),
    value: value == null ? '' : String(value),
  }))
}

const root = ref<HTMLElement | null>(null)
// 行序编辑状态；提交前由父组件读取 fields（v-model 同步于每次行变更）。
const rows = ref<Row[]>(rowsFromFields(fields.value))
const listId = `md-gender-${Math.random().toString(36).slice(2, 8)}`
let lastEmitted: Record<string, string> | null = null

watch(fields, (val) => {
  if (val && toRaw(val) === lastEmitted) return
  lastEmitted = null
  rows.value = rowsFromFields(val)
})

const selectable = computed(() =>
  props.allowed.filter((key) => key !== 'sample_id'),
)

function usedKeys(exceptIndex: number): Set<string> {
  return new Set(rows.value.filter((_, i) => i !== exceptIndex).map((row) => row.key).filter(Boolean))
}

function optionsFor(index: number): string[] {
  const used = usedKeys(index)
  if (!selectable.value.length) return []
  return selectable.value.filter((key) => !used.has(key))
}

const unusedChips = computed(() => {
  const used = new Set(rows.value.map((row) => row.key).filter(Boolean))
  return selectable.value.filter((key) => !used.has(key))
})

function rowError(row: Row): string {
  if (!row.key) return ''
  return validateMetadataValue(row.key, row.value)
}

const errors = computed(() => rows.value.map((row) => rowError(row)))

function sync() {
  const out: Record<string, string> = {}
  for (const row of rows.value) {
    const key = row.key.trim()
    if (!key || FORBIDDEN_KEYS.has(key)) continue
    out[key] = row.value == null ? '' : String(row.value).trim()
  }
  lastEmitted = out
  fields.value = out
}

function update() {
  sync()
}

async function addRow(key = '') {
  rows.value.push({ key, value: '' })
  sync()
  await nextTick()
  const inputs = root.value?.querySelectorAll<HTMLElement>('.md-editor__value')
  inputs?.[inputs.length - 1]?.focus()
}

function removeRow(index: number) {
  rows.value.splice(index, 1)
  if (!rows.value.length) rows.value.push({ key: '', value: '' })
  sync()
}

function reset() {
  rows.value = [{ key: '', value: '' }]
  sync()
}

defineExpose({ reset, errors, rows })
</script>

<template>
  <div ref="root" class="md-editor">
    <div class="md-editor__list">
      <div v-for="(row, index) in rows" :key="index" class="md-editor__row-wrap">
        <div class="md-editor__row">
          <select
            v-if="selectable.length"
            v-model="row.key"
            class="select md-editor__key"
            aria-label="字段"
            :title="row.key"
            :disabled="disabled"
            @change="update"
          >
            <option value="" disabled>选择字段</option>
            <option v-for="key in optionsFor(index)" :key="key" :value="key" :title="key">
              {{ metadataLabel(key) }}
            </option>
            <option v-if="row.key && !optionsFor(index).includes(row.key)" :value="row.key" :title="row.key">
              {{ metadataLabel(row.key) }}
            </option>
          </select>
          <input
            v-else
            v-model="row.key"
            class="input input--mono md-editor__key"
            placeholder="字段名"
            :disabled="disabled"
            autocomplete="off"
            @input="update"
          />
          <input
            v-if="row.key && metadataFieldKind(row.key) === 'date'"
            v-model="row.value"
            type="date"
            class="input input--mono md-editor__value"
            :disabled="disabled"
            @input="update"
          />
          <input
            v-else-if="row.key && metadataFieldKind(row.key) === 'age'"
            v-model="row.value"
            type="number"
            min="0"
            max="150"
            step="1"
            class="input input--mono md-editor__value"
            placeholder="0–150"
            :disabled="disabled"
            @input="update"
          />
          <input
            v-else-if="row.key && metadataFieldKind(row.key) === 'gender'"
            v-model="row.value"
            type="text"
            class="input md-editor__value"
            :list="listId"
            placeholder="男 / 女 / 未知"
            :disabled="disabled"
            autocomplete="off"
            @input="update"
          />
          <input
            v-else
            v-model="row.value"
            type="text"
            class="input md-editor__value"
            placeholder="值"
            :disabled="disabled"
            autocomplete="off"
            @input="update"
          />
          <button
            class="icon-btn icon-btn--danger md-editor__remove"
            type="button"
            aria-label="删除字段"
            title="删除字段"
            :disabled="disabled"
            @click="removeRow(index)"
          >
            <Icon name="x" :size="14" />
          </button>
        </div>
        <p v-if="errors[index]" class="form-error md-editor__error" role="alert">{{ errors[index] }}</p>
      </div>
    </div>

    <div class="md-editor__add">
      <button class="btn btn--ghost btn--sm" type="button" :disabled="disabled" @click="addRow()">
        <Icon name="plus" :size="13" />
        添加字段
      </button>
    </div>
    <div v-if="selectable.length" class="field-chips md-editor__chips">
      <button
        v-for="key in unusedChips"
        :key="key"
        type="button"
        class="chip"
        :title="key"
        :disabled="disabled"
        @click="addRow(key)"
      >
        {{ metadataLabel(key) }}
      </button>
    </div>
    <datalist :id="listId">
      <option value="男" />
      <option value="女" />
      <option value="未知" />
    </datalist>
  </div>
</template>

<style scoped>
.md-editor {
  display: grid;
  gap: 8px;
}

.md-editor__list {
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--panel);
}

.md-editor__row-wrap {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border-subtle);
}

.md-editor__row-wrap:last-child {
  border-bottom: 0;
}

.md-editor__row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.md-editor__key {
  flex: 0 0 184px;
  min-width: 160px;
  min-height: 34px;
  padding-top: 6px;
  padding-bottom: 6px;
}

.md-editor__value {
  flex: 1 1 auto;
  min-width: 120px;
  min-height: 34px;
  padding-top: 6px;
  padding-bottom: 6px;
}

.md-editor__remove {
  width: 32px;
  height: 32px;
  border-color: var(--border);
  background: var(--surface);
}

.md-editor__error {
  margin: 0;
}

.md-editor__add {
  display: flex;
}

.md-editor__chips {
  margin-top: 2px;
}

@media (max-width: 640px) {
  .md-editor__row {
    flex-wrap: wrap;
  }

  .md-editor__key {
    flex: 1 1 100%;
    min-width: 0;
  }

  .md-editor__value {
    flex: 1 1 0;
    min-width: 0;
  }
}
</style>
