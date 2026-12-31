<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Icon from './Icon.vue'
import StatusBadge from './StatusBadge.vue'
import SpeciesName from './SpeciesName.vue'
import { api } from '../api'
import { displaySpecies, shortId, taskTypeLabel } from '../lib/format'
import { safeGetStorage, safeSetStorage } from '../lib/storage'
import type { TaskRow } from '../types'

interface PaletteItem {
  key: string
  group: string
  label: string
  sub: string
  to: string
  icon: string
  state?: string
  species?: string
}

const props = defineProps<{ open: boolean; navItems: Array<{ to: string; label: string; icon: string }> }>()
const emit = defineEmits<{ close: [] }>()
const router = useRouter()

const query = ref('')
const loading = ref(false)
const active = ref(0)
const input = ref<HTMLInputElement>()
const listEl = ref<HTMLElement>()
const listId = 'palette-listbox'

const samples = ref<PaletteItem[]>([])
const specimens = ref<PaletteItem[]>([])
const isolates = ref<PaletteItem[]>([])
const taskRows = ref<TaskRow[]>([])
const recentVersion = ref(0)
let seq = 0
let openSeq = 0
let unmounted = false
let debounceTimer: ReturnType<typeof setTimeout> | undefined

interface RecentEntry {
  label: string
  sub: string
  to: string
}

function readRecent(): RecentEntry[] {
  try {
    const raw = safeGetStorage('bacmap-palette-recent')
    const list = raw ? (JSON.parse(raw) as RecentEntry[]) : []
    return Array.isArray(list) ? list.filter((item) => item && typeof item.to === 'string') : []
  } catch {
    return []
  }
}

function recordRecent(item: PaletteItem) {
  const list = readRecent().filter((entry) => entry.to !== item.to)
  list.unshift({ label: item.label, sub: item.sub, to: item.to })
  safeSetStorage('bacmap-palette-recent', JSON.stringify(list.slice(0, 6)))
  recentVersion.value += 1
}

const pageItems = computed<PaletteItem[]>(() => {
  const q = query.value.trim().toLowerCase()
  return props.navItems
    .filter((item) => !q || item.label.toLowerCase().includes(q))
    .slice(0, 5)
    .map((item) => ({
      key: `page:${item.to}`,
      group: '页面',
      label: item.label,
      sub: item.to,
      to: item.to,
      icon: item.icon,
    }))
})

const recentItems = computed<PaletteItem[]>(() => {
  void recentVersion.value
  if (query.value.trim()) return []
  return readRecent()
    .slice(0, 6)
    .map((entry) => ({
      key: `recent:${entry.to}`,
      group: '最近访问',
      label: entry.label,
      sub: entry.sub,
      to: entry.to,
      icon: 'clock',
    }))
})

const taskItems = computed<PaletteItem[]>(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return []
  return taskRows.value
    .filter((task) => {
      const byId = q.length >= 4 && task.task_id.toLowerCase().startsWith(q)
      const bySubmitter = (task.submitted_by ?? '').toLowerCase().includes(q)
      return byId || bySubmitter
    })
    .slice(0, 5)
    .map((task) => ({
      key: `task:${task.task_id}`,
      group: '任务',
      label: `${taskTypeLabel(task.task_type)} · ${shortId(task.task_id)}`,
      sub: task.submitted_by ?? '',
      to: `/tasks/${encodeURIComponent(task.task_id)}`,
      icon: 'tasks',
      state: task.state,
    }))
})

const searchItem = computed<PaletteItem[]>(() => {
  const q = query.value.trim()
  if (!q) return []
  return [
    {
      key: 'search:fallback',
      group: '检索',
      label: `在检索页中搜索「${q}」`,
      sub: '/search',
      to: `/search?q=${encodeURIComponent(q)}`,
      icon: 'search',
    },
  ]
})

const groupsList = computed(() => {
  const groups: Array<{ name: string; items: PaletteItem[] }> = []
  const push = (name: string, items: PaletteItem[]) => {
    if (items.length) groups.push({ name, items })
  }
  push('最近访问', recentItems.value)
  push('页面', pageItems.value)
  push('测序数据', samples.value)
  push('样本', specimens.value)
  push('菌株', isolates.value)
  push('任务', taskItems.value)
  push('检索', searchItem.value)
  return groups
})

const flat = computed(() => groupsList.value.flatMap((group) => group.items))

function itemIndex(key: string): number {
  return flat.value.findIndex((item) => item.key === key)
}

async function searchRemote() {
  const q = query.value.trim()
  const mine = ++seq
  if (q.length < 2 || unmounted || !props.open) {
    samples.value = []
    specimens.value = []
    isolates.value = []
    loading.value = false
    return
  }
  loading.value = true
  const stale = () => unmounted || !props.open || mine !== seq
  const [pageRes, identityRes] = await Promise.allSettled([
    api.searchPage({ q, limit: 5 }),
    api.searchIdentityPage({ q, specimen_limit: 5, isolate_limit: 5 }),
  ])
  if (stale()) return
  if (pageRes.status === 'fulfilled') {
    samples.value = pageRes.value.items.map((row) => ({
      key: `sample:${row.sample_id}`,
      group: '测序数据',
      label: row.sample_id,
      sub: row.st && row.st !== 'N/A' ? row.st : '',
      to: `/samples/${encodeURIComponent(row.sample_id)}`,
      icon: 'activity',
      species: row.verdict,
    }))
  } else {
    samples.value = []
  }
  if (identityRes.status === 'fulfilled') {
    specimens.value = identityRes.value.specimens.map((row) => ({
      key: `specimen:${row.specimen_id}`,
      group: '样本',
      label: row.specimen_id,
      sub: displaySpecies(row.species ?? '', ''),
      to: `/specimens/${encodeURIComponent(row.specimen_id)}`,
      icon: 'test-tube',
    }))
    isolates.value = identityRes.value.isolates.map((row) => ({
      key: `isolate:${row.isolate_id}`,
      group: '菌株',
      label: row.isolate_id,
      sub: displaySpecies(row.species ?? '', ''),
      to: `/isolates/${encodeURIComponent(row.isolate_id)}`,
      icon: 'circle-dot',
    }))
  } else {
    specimens.value = []
    isolates.value = []
  }
  loading.value = false
}

async function loadTasks(myOpenSeq: number) {
  try {
    const rows = await api.listTasks(200)
    if (unmounted || !props.open || myOpenSeq !== openSeq) return
    taskRows.value = rows
  } catch {
    if (unmounted || !props.open || myOpenSeq !== openSeq) return
    taskRows.value = []
  }
}

watch(query, () => {
  active.value = 0
  if (debounceTimer) {
    clearTimeout(debounceTimer)
    debounceTimer = undefined
  }
  if (!props.open) return
  debounceTimer = setTimeout(() => {
    debounceTimer = undefined
    void searchRemote()
  }, 200)
})

watch(
  () => props.open,
  async (open) => {
    const myOpenSeq = ++openSeq
    if (!open) {
      if (debounceTimer) {
        clearTimeout(debounceTimer)
        debounceTimer = undefined
      }
      seq += 1
      loading.value = false
      return
    }
    query.value = ''
    active.value = 0
    samples.value = []
    specimens.value = []
    isolates.value = []
    recentVersion.value += 1
    // 任务列表并发拉取，不阻塞打开后的输入框立即聚焦。
    void loadTasks(myOpenSeq)
    await nextTick()
    if (unmounted || !props.open || myOpenSeq !== openSeq) return
    input.value?.focus()
  },
)

onBeforeUnmount(() => {
  unmounted = true
  seq += 1
  openSeq += 1
  if (debounceTimer) {
    clearTimeout(debounceTimer)
    debounceTimer = undefined
  }
})

watch(active, async () => {
  await nextTick()
  listEl.value
    ?.querySelector('.palette__item--active')
    ?.scrollIntoView({ block: 'nearest' })
})

function move(delta: number) {
  const count = flat.value.length
  if (!count) return
  active.value = (active.value + delta + count) % count
}

function setActive(key: string) {
  const index = itemIndex(key)
  if (index >= 0) active.value = index
}

function pick(item?: PaletteItem) {
  const target = item ?? flat.value[active.value] ?? flat.value[0]
  if (!target) return
  recordRecent(target)
  emit('close')
  void router.push(target.to)
}

function onInputKey(event: KeyboardEvent) {
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    move(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    move(-1)
  } else if (event.key === 'Enter') {
    event.preventDefault()
    pick()
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    emit('close')
  }
}

/** 高亮子串：label 拆成 [前, 命中, 后]。 */
function parts(label: string): { pre: string; hit: string; post: string } {
  const q = query.value.trim().toLowerCase()
  if (!q) return { pre: label, hit: '', post: '' }
  const at = label.toLowerCase().indexOf(q)
  if (at < 0) return { pre: label, hit: '', post: '' }
  return {
    pre: label.slice(0, at),
    hit: label.slice(at, at + q.length),
    post: label.slice(at + q.length),
  }
}

const empty = computed(() => !flat.value.length)
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="emit('close')" />
      <div
        class="palette"
        role="dialog"
        aria-modal="true"
        aria-label="搜索或跳转"
      >
        <div class="palette__head">
          <Icon name="search" :size="15" />
          <input
            ref="input"
            v-model="query"
            type="text"
            class="palette__input"
            placeholder="搜索或跳转…"
            role="combobox"
            :aria-controls="listId"
            aria-expanded="true"
            :aria-activedescendant="flat[active] ? `palette-item-${flat[active].key}` : undefined"
            autocomplete="off"
            @keydown="onInputKey"
          />
          <span v-if="loading" class="spinner" />
          <kbd class="palette__kbd">Esc</kbd>
        </div>
        <div v-if="empty" class="palette__empty muted">
          {{ loading ? '正在搜索…' : '没有匹配结果' }}
        </div>
        <div v-else :id="listId" ref="listEl" class="palette__list" role="listbox">
          <div v-for="group in groupsList" :key="group.name" class="palette__group">
            <div class="palette__group-label">{{ group.name }}</div>
            <div
              v-for="item in group.items"
              :key="item.key"
              :id="`palette-item-${item.key}`"
              class="palette__item"
              :class="{ 'palette__item--active': flat[active]?.key === item.key }"
              role="option"
              :aria-selected="flat[active]?.key === item.key"
              @mouseenter="setActive(item.key)"
              @click="pick(item)"
            >
              <Icon :name="item.icon" :size="14" />
              <span class="palette__item-main">
                <span class="palette__item-label">
                  <template v-if="parts(item.label).hit">
                    {{ parts(item.label).pre }}<mark>{{ parts(item.label).hit }}</mark>{{ parts(item.label).post }}
                  </template>
                  <template v-else>{{ item.label }}</template>
                </span>
                <span v-if="item.species" class="palette__item-sub">
                  <SpeciesName :value="item.species" fallback="" /><template v-if="item.sub"> · {{ item.sub }}</template>
                </span>
                <span v-else-if="item.sub" class="palette__item-sub">{{ item.sub }}</span>
              </span>
              <StatusBadge v-if="item.state" :state="item.state" />
            </div>
          </div>
        </div>
      </div>
    </template>
  </Teleport>
</template>

<style scoped>
.palette {
  position: fixed;
  top: 11vh;
  left: 50%;
  z-index: 71;
  width: min(640px, 92vw);
  transform: translateX(-50%);
  border: 1px solid var(--border-strong);
  border-radius: var(--r-lg);
  background: var(--panel);
  box-shadow: var(--shadow-pop);
  overflow: hidden;
  animation: palette-in var(--t-panel) var(--ease-out);
}
@keyframes palette-in {
  from {
    transform: translate(-50%, -8px);
    opacity: 0;
  }
}
.palette__head {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-3);
}
.palette__head > .icon {
  color: var(--accent);
}
.palette__input {
  flex: 1;
  border: none;
  background: transparent;
  color: var(--text-1);
  font-family: var(--font-sans);
  font-size: 18px;
  font-weight: 450;
  outline: none;
}
.palette__input::placeholder {
  color: var(--text-4);
}
.palette__kbd {
  padding: 2px 7px;
  border: 1px solid var(--border);
  border-radius: 5px;
  background: var(--surface-inset);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: 11px;
}
.palette__list {
  max-height: min(440px, 60vh);
  overflow-y: auto;
  padding: 8px 10px 12px;
}
.palette__group + .palette__group {
  margin-top: 6px;
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
}
.palette__group-label {
  padding: 6px 10px 4px;
  color: var(--text-3);
  font-family: var(--font-display);
  font-size: 13px;
  font-style: italic;
  font-weight: 500;
}
.palette__item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border: 1px solid transparent;
  border-radius: var(--r-ctl);
  color: var(--text-2);
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}
.palette__item--active {
  background: var(--surface-hover);
  color: var(--text-1);
}
.palette__item--active::before {
  position: absolute;
  top: 7px;
  bottom: 7px;
  left: 0;
  width: 2px;
  border-radius: 2px;
  background: var(--accent);
  content: "";
}
.palette__item--active > .icon {
  color: var(--accent);
}
.palette__item-main {
  display: flex;
  flex: 1;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
}
.palette__item-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}
.palette__item-label mark {
  padding: 0 2px;
  border-radius: 3px;
  background: var(--accent-soft);
  color: var(--accent);
}
.palette__item-sub {
  overflow: hidden;
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 11px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.palette__empty {
  padding: 28px;
  text-align: center;
  font-family: var(--font-display);
  font-style: italic;
  font-size: 15px;
}
@media (max-width: 640px) {
  .palette {
    top: 0;
    width: 100vw;
    border-radius: 0 0 var(--r-card) var(--r-card);
  }
  .palette__list {
    max-height: 70vh;
  }
}
</style>
