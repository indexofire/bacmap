<script setup lang="ts">
/**
 * 可搜索下拉（ARIA 1.2 combobox 模式），供任务抽屉的 curate 范围选择物种。
 *
 * - 首项固定为「全部」（value = ''）；其余选项由调用方给出（本机已分析的物种 + 计数）。
 * - 关闭时输入框显示已选项的标签；打开后清空查询词，可输入过滤，↑/↓ 移动、Enter 选中、
 *   Esc 关闭（并阻止冒泡，免得把外层抽屉一起关掉）。
 * - modelValue 不在 options 里时视为「自定义」（调用方手写了 JSON），显示原值。
 * 不引入第三方组件库：与 CommandPalette 同一套手绘交互。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { COMBOBOX_CUSTOM, type ComboboxOption } from '../lib/combobox'

const props = withDefaults(
  defineProps<{
    options: ComboboxOption[]
    allLabel?: string
    customLabel?: string
    loading?: boolean
    id?: string
    disabled?: boolean
    square?: boolean
    placeholder?: string
  }>(),
  {
    allLabel: '全部',
    customLabel: '自定义…',
    loading: false,
    id: undefined,
    disabled: false,
    square: false,
    placeholder: '',
  },
)
const model = defineModel<string>({ required: true })
const emit = defineEmits<{ change: [value: string] }>()

const inputId = props.id ?? `combobox-${Math.random().toString(36).slice(2, 8)}`
const listId = `${inputId}-listbox`
const root = ref<HTMLElement>()
const inputEl = ref<HTMLInputElement>()
const listEl = ref<HTMLElement>()
const open = ref(false)
const query = ref('')
const active = ref(0)

const items = computed<ComboboxOption[]>(() => [{ value: '', label: props.allLabel }, ...props.options])
const isCustom = computed(() => model.value !== '' && !props.options.some((o) => o.value === model.value))
const selectedLabel = computed(() => {
  const hit = items.value.find((item) => item.value === model.value)
  if (hit) return hit.label
  if (model.value === COMBOBOX_CUSTOM) return props.customLabel
  return model.value
})
const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return items.value
  return items.value.filter(
    (item) => item.label.toLowerCase().includes(q) || (item.sub ?? '').toLowerCase().includes(q),
  )
})
const display = computed(() => (open.value ? query.value : selectedLabel.value))
const activeItem = computed(() => filtered.value[active.value])
const activeId = computed(() =>
  open.value && activeItem.value ? `${listId}-${activeItem.value.value || 'all'}` : undefined,
)

function scrollActive() {
  listEl.value?.querySelector('.combobox__option--active')?.scrollIntoView({ block: 'nearest' })
}

function show() {
  if (open.value || props.disabled) return
  open.value = true
  query.value = ''
  active.value = Math.max(0, items.value.findIndex((item) => item.value === model.value))
  void nextTick(() => {
    inputEl.value?.focus()
    scrollActive()
  })
}

function hide(restoreFocus = false) {
  if (!open.value) return
  open.value = false
  query.value = ''
  if (restoreFocus) inputEl.value?.focus()
}

function choose(value: string) {
  model.value = value
  emit('change', value)
  hide(true)
}

function move(delta: number) {
  const count = filtered.value.length
  if (!count) return
  active.value = (active.value + delta + count) % count
  void nextTick(scrollActive)
}

function onInput(event: Event) {
  query.value = (event.target as HTMLInputElement).value
  if (!open.value) open.value = true
}

function onKey(event: KeyboardEvent) {
  if (!open.value) {
    if (['ArrowDown', 'ArrowUp', 'Enter', ' '].includes(event.key)) {
      event.preventDefault()
      show()
    }
    return
  }
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    move(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    move(-1)
  } else if (event.key === 'Enter') {
    event.preventDefault()
    const item = filtered.value[active.value]
    if (item) choose(item.value)
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    hide(true)
  } else if (event.key === 'Tab') {
    hide()
  }
}

watch(query, () => {
  active.value = 0
})

function onDocPointerDown(event: MouseEvent) {
  if (!root.value?.contains(event.target as Node)) hide()
}

onMounted(() => document.addEventListener('mousedown', onDocPointerDown))
onBeforeUnmount(() => document.removeEventListener('mousedown', onDocPointerDown))

defineExpose({ focus: () => inputEl.value?.focus() })
</script>

<template>
  <div ref="root" class="combobox" :class="{ 'combobox--open': open, 'combobox--square': square }">
    <Icon name="search" :size="14" class="combobox__icon" />
    <input
      :id="inputId"
      ref="inputEl"
      class="combobox__input"
      :class="{ 'is-custom': isCustom && !open }"
      type="text"
      role="combobox"
      :value="display"
      :placeholder="placeholder || allLabel"
      :aria-expanded="open"
      :aria-controls="listId"
      :aria-autocomplete="'list'"
      :aria-activedescendant="activeId"
      autocomplete="off"
      spellcheck="false"
      :disabled="disabled"
      @focus="show"
      @click="show"
      @input="onInput"
      @keydown="onKey"
    />
    <button
      type="button"
      class="combobox__toggle"
      :aria-label="open ? '收起选项' : '展开选项'"
      :aria-expanded="open"
      :disabled="disabled"
      tabindex="-1"
      @click="open ? hide(true) : show()"
    >
      <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
    </button>
    <div v-if="open" :id="listId" ref="listEl" class="combobox__list" role="listbox" :aria-label="allLabel">
      <div v-if="loading" class="combobox__empty muted"><span class="spinner" /> 读取中</div>
      <div v-else-if="!filtered.length" class="combobox__empty muted">没有匹配的物种</div>
      <div
        v-for="item in filtered"
        :id="`${listId}-${item.value || 'all'}`"
        :key="item.value || 'all'"
        class="combobox__option"
        :class="{ 'combobox__option--active': filtered[active]?.value === item.value }"
        role="option"
        :aria-selected="filtered[active]?.value === item.value"
        @mouseenter="active = filtered.findIndex((f) => f.value === item.value)"
        @mousedown.prevent="choose(item.value)"
      >
        <span class="combobox__option-label">{{ item.label }}</span>
        <span v-if="item.sub" class="combobox__option-sub">{{ item.sub }}</span>
        <Icon v-if="item.value === model" name="check" :size="13" class="combobox__check" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.combobox {
  position: relative;
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 36px;
  padding: 0 6px 0 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-inset);
  transition:
    border-color var(--t-micro) ease-out,
    box-shadow var(--t-micro) ease-out,
    background-color var(--t-micro) ease-out;
}

.combobox--square {
  border-radius: 0;
}

.combobox:hover {
  border-color: var(--control-border-hover);
}

.combobox--open,
.combobox:focus-within {
  border-color: var(--link);
  background: var(--surface-soft);
  box-shadow: 0 0 0 3px rgba(94, 106, 210, 0.28);
}

.combobox__icon {
  flex: none;
  color: var(--text-4);
}

.combobox__input {
  flex: 1;
  min-width: 0;
  height: 34px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--text-1);
  font: inherit;
  font-size: var(--fs-sm);
  outline: none;
}

.combobox__input.is-custom {
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-mono);
}

.combobox__toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--text-4);
  cursor: pointer;
}

.combobox__toggle:hover {
  color: var(--text-1);
}

.combobox__list {
  position: absolute;
  z-index: 30;
  top: calc(100% + 4px);
  right: 0;
  left: 0;
  max-height: 280px;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-card);
  background: var(--panel);
  box-shadow: var(--shadow-pop);
}

.combobox--square .combobox__list {
  border-radius: 0;
}

.combobox__option {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 8px;
  min-height: 32px;
  padding: 4px 8px;
  border-radius: var(--r-ctl);
  color: var(--text-2);
  cursor: pointer;
}

.combobox__option--active {
  background: var(--surface-hover);
  color: var(--text-1);
}

.combobox__option-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.combobox__option-sub {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.combobox__check {
  color: var(--accent);
}

.combobox__empty {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px;
  font-size: var(--fs-xs);
}
</style>
