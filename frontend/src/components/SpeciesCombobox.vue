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
import { isBinomial } from '../lib/format'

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
const selectedIsBinomial = computed(
  () => !open.value && !isCustom.value && model.value !== '' && isBinomial(selectedLabel.value),
)
const activeItem = computed(() => filtered.value[active.value])
function optionId(index: number): string {
  return `${listId}-opt-${index}`
}
const activeId = computed(() =>
  open.value && activeItem.value ? optionId(active.value) : undefined,
)

let openSeq = 0
let unmounted = false
let suppressFocusOpen = false

function scrollActive() {
  listEl.value?.querySelector('.combobox__option--active')?.scrollIntoView({ block: 'nearest' })
}

function show() {
  if (open.value || props.disabled) return
  const seq = ++openSeq
  open.value = true
  query.value = ''
  active.value = Math.max(0, items.value.findIndex((item) => item.value === model.value))
  void nextTick(() => {
    if (unmounted || !open.value || seq !== openSeq) return
    inputEl.value?.focus()
    scrollActive()
  })
}

function onFocus() {
  if (suppressFocusOpen) {
    suppressFocusOpen = false
    return
  }
  show()
}

function hide(restoreFocus = false) {
  if (!open.value) return
  openSeq += 1
  open.value = false
  query.value = ''
  if (restoreFocus && inputEl.value) {
    suppressFocusOpen = true
    try {
      inputEl.value.focus()
    } finally {
      suppressFocusOpen = false
    }
  }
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
  if (props.disabled) return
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

watch(filtered, (list) => {
  if (!list.length) active.value = 0
  else if (active.value >= list.length) active.value = list.length - 1
})

watch(
  () => props.disabled,
  (disabled) => {
    if (disabled) hide(false)
  },
)

function onDocPointerDown(event: MouseEvent) {
  if (!root.value?.contains(event.target as Node)) hide()
}

onMounted(() => document.addEventListener('mousedown', onDocPointerDown))
onBeforeUnmount(() => {
  unmounted = true
  openSeq += 1
  document.removeEventListener('mousedown', onDocPointerDown)
})

defineExpose({ focus: () => inputEl.value?.focus() })
</script>

<template>
  <div
    ref="root"
    class="combobox"
    :class="{
      'combobox--open': open,
      'combobox--square': square,
      'combobox--disabled': disabled,
    }"
  >
    <Icon name="search" :size="14" class="combobox__icon" />
    <input
      :id="inputId"
      ref="inputEl"
      class="combobox__input"
      :class="{ 'is-custom': isCustom && !open, 'is-binomial': selectedIsBinomial }"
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
      @focus="onFocus"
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
      @mousedown.prevent
      @click="open ? hide(true) : show()"
    >
      <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
    </button>
    <div v-if="open" :id="listId" ref="listEl" class="combobox__list" role="listbox" :aria-label="allLabel">
      <div v-if="loading" class="combobox__empty muted"><span class="spinner" /> 读取中</div>
      <div v-else-if="!filtered.length" class="combobox__empty muted">没有匹配的物种</div>
      <div
        v-for="(item, idx) in filtered"
        :id="optionId(idx)"
        :key="item.value || 'all'"
        class="combobox__option"
        :class="{
          'combobox__option--active': idx === active,
          'combobox__option--selected': item.value === model,
        }"
        role="option"
        :aria-selected="idx === active"
        @mouseenter="active = idx"
        @mousedown.prevent="choose(item.value)"
      >
        <span
          class="combobox__option-label"
          :class="{ 'is-binomial': item.value !== '' && isBinomial(item.label) }"
        >{{ item.label }}</span>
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
  min-height: 38px;
  padding: 0 6px 0 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  transition:
    border-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}

.combobox--square {
  border-radius: 0;
}

.combobox--disabled {
  opacity: 0.55;
  cursor: not-allowed;
}

.combobox:hover:not(.combobox--disabled) {
  border-color: var(--control-border-hover);
}

.combobox--open,
.combobox:focus-within {
  border-color: var(--accent);
  background: var(--surface);
  box-shadow: 0 0 0 3px var(--focus-ring);
}

.combobox__icon {
  flex: none;
  color: var(--text-4);
}

.combobox__input {
  flex: 1;
  min-width: 0;
  height: 36px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--text-1);
  font: inherit;
  font-size: var(--fs-sm);
  outline: none;
}

.combobox__input::placeholder {
  color: var(--text-4);
}

.combobox__input.is-custom {
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-mono);
}

.combobox__input.is-binomial,
.combobox__option-label.is-binomial {
  font-family: var(--font-display);
  font-style: italic;
  letter-spacing: 0.005em;
}

.combobox__toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 0;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-4);
  cursor: pointer;
  transition:
    color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}

.combobox__toggle:hover:not(:disabled) {
  background: var(--surface-hover);
  color: var(--text-1);
}

.combobox__list {
  position: absolute;
  z-index: 40;
  top: calc(100% + 4px);
  right: 0;
  left: 0;
  max-height: 280px;
  overflow-y: auto;
  padding: 4px;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-card);
  background: var(--surface-raised);
  box-shadow: var(--shadow-pop);
  animation: combobox-in 140ms var(--ease-out);
}

@keyframes combobox-in {
  from {
    opacity: 0;
    transform: translateY(-4px);
  }
}

.combobox--square .combobox__list {
  border-radius: 0;
}

.combobox__option {
  position: relative;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 8px;
  min-height: 32px;
  padding: 5px 8px 5px 11px;
  border-radius: var(--r-sm);
  color: var(--text-2);
  font-size: var(--fs-sm);
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.combobox--square .combobox__option {
  border-radius: 0;
}

.combobox__option--active {
  background: var(--surface-hover);
  color: var(--text-1);
}

.combobox__option--active::before {
  position: absolute;
  top: 6px;
  bottom: 6px;
  left: 2px;
  width: 2px;
  border-radius: 2px;
  background: var(--accent);
  content: "";
}

.combobox__option--selected {
  color: var(--text-1);
  font-weight: 550;
}

.combobox__option-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.combobox__option-sub {
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-variant-numeric: tabular-nums lining-nums;
  white-space: nowrap;
}

.combobox__check {
  color: var(--accent);
}

.combobox__empty {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  color: var(--text-3);
  font-size: var(--fs-xs);
}
</style>
