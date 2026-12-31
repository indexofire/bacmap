<script setup lang="ts">
/** 运行记录选择器：服务端分页浏览最近记录，并按关键词翻页扫描全部 run。 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { fmtTime, shortId } from '../lib/format'
import { RUN_PAGE_LIMIT, scanRuns } from '../lib/runs'
import type { RunRow } from '../types'

const props = defineProps<{ modelValue: string; excludeRunId?: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()

const SEARCH_MATCH_LIMIT = 50
const query = ref('')
const open = ref(false)
const includeIncomplete = ref(false)
const runs = ref<RunRow[]>([])
const runCache = ref<Record<string, RunRow>>({})
const fetchedSelected = ref<RunRow | null>(null)
const total = ref(0)
const loadedCount = ref(0)
const loading = ref(false)
const error = ref('')
const hadMore = ref(false)
const searchTruncated = ref(false)
const scanProgress = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let requestSeq = 0
let selectedFetchSeq = 0
let unmounted = false

const isSearching = computed(() => query.value.trim().length > 0)

const visibleRuns = computed<RunRow[]>(() => normalizeRuns(runs.value))

const selected = computed<RunRow | null>(() => {
  if (!props.modelValue) return null
  const cached =
    runs.value.find((run) => run.run_id === props.modelValue) ??
    runCache.value[props.modelValue]
  if (cached) return cached
  return fetchedSelected.value?.run_id === props.modelValue ? fetchedSelected.value : null
})

function normalizeRuns(items: RunRow[]): RunRow[] {
  return items.filter((run) => run.run_id !== props.excludeRunId)
}

function remember(items: RunRow[]) {
  if (!items.length) return
  const next = { ...runCache.value }
  for (const item of items) next[item.run_id] = item
  runCache.value = next
}

async function fetchSelected(id: string, seq: number) {
  if (!id || runCache.value[id] || runs.value.some((run) => run.run_id === id)) return
  try {
    const run = await api.getRun(id)
    if (unmounted) return
    remember([run])
    if (seq === selectedFetchSeq && props.modelValue === id) {
      fetchedSelected.value = run
    }
  } catch {
    // 已选 run 不在当前列表时仍允许清除选择。
  }
}

watch(
  () => props.modelValue,
  (id) => {
    selectedFetchSeq += 1
    if (fetchedSelected.value && fetchedSelected.value.run_id !== id) {
      fetchedSelected.value = null
    }
    if (id) void fetchSelected(id, selectedFetchSeq)
    else fetchedSelected.value = null
  },
  { immediate: true },
)

function cancelActiveRequest() {
  if (timer) {
    clearTimeout(timer)
    timer = undefined
  }
  requestSeq += 1
  loading.value = false
  scanProgress.value = ''
}

async function loadInitial() {
  const seq = ++requestSeq
  loading.value = true
  error.value = ''
  searchTruncated.value = false
  scanProgress.value = ''
  try {
    const page = await api.runsPage(0, RUN_PAGE_LIMIT, 'started_at', 'desc')
    if (unmounted || seq !== requestSeq) return
    remember(page.items)
    const candidates = includeIncomplete.value
      ? page.items
      : page.items.filter((run) => run.usable !== false)
    runs.value = candidates
    total.value = page.total
    loadedCount.value = page.items.length
    hadMore.value = page.items.length > 0 && page.items.length < page.total
  } catch (err) {
    if (unmounted || seq !== requestSeq) return
    error.value = err instanceof Error ? err.message : '加载运行记录失败'
  } finally {
    if (!unmounted && seq === requestSeq) loading.value = false
  }
}

async function loadMore() {
  if (loading.value || isSearching.value || !hadMore.value) return
  const seq = ++requestSeq
  loading.value = true
  error.value = ''
  try {
    const page = await api.runsPage(loadedCount.value, RUN_PAGE_LIMIT, 'started_at', 'desc')
    if (unmounted || seq !== requestSeq) return
    remember(page.items)
    const candidates = includeIncomplete.value
      ? page.items
      : page.items.filter((run) => run.usable !== false)
    const known = new Set(runs.value.map((run) => run.run_id))
    runs.value = [...runs.value, ...candidates.filter((run) => !known.has(run.run_id))]
    total.value = page.total
    loadedCount.value += page.items.length
    hadMore.value = page.items.length > 0 && loadedCount.value < page.total
  } catch (err) {
    if (unmounted || seq !== requestSeq) return
    error.value = err instanceof Error ? err.message : '加载更多运行记录失败'
  } finally {
    if (!unmounted && seq === requestSeq) loading.value = false
  }
}

async function searchAll() {
  const q = query.value.trim()
  if (!q) {
    await loadInitial()
    return
  }
  const seq = ++requestSeq
  loading.value = true
  error.value = ''
  hadMore.value = false
  searchTruncated.value = false
  scanProgress.value = '正在搜索全部运行记录…'
  try {
    const result = await scanRuns({
      query: q,
      includeIncomplete: includeIncomplete.value,
      maxMatches: SEARCH_MATCH_LIMIT,
      isCancelled: () => unmounted || !open.value || seq !== requestSeq,
      onPage: (loaded, all) => {
        if (!unmounted && seq === requestSeq) {
          scanProgress.value = `正在搜索全部运行记录… ${loaded}/${all}`
        }
      },
    })
    if (unmounted || seq !== requestSeq) return
    remember(result.items)
    runs.value = result.items
    total.value = result.total
    loadedCount.value = result.scanned
    searchTruncated.value = result.truncated
    scanProgress.value = ''
  } catch (err) {
    if (unmounted || seq !== requestSeq) return
    error.value = err instanceof Error ? err.message : '搜索运行记录失败'
    scanProgress.value = ''
  } finally {
    if (!unmounted && seq === requestSeq) loading.value = false
  }
}

function scheduleReload() {
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    timer = undefined
    if (unmounted || !open.value) return
    if (isSearching.value) void searchAll()
    else void loadInitial()
  }, 250)
}

watch([query, includeIncomplete], () => {
  if (!open.value) return
  scheduleReload()
})

watch(open, (value) => {
  if (value) scheduleReload()
  else cancelActiveRequest()
})

function label(run: RunRow): string {
  const count = run.strain_ids?.length ?? 0
  const date = run.started_at ? fmtTime(run.started_at) : '时间未知'
  return `${date} · ${count} 株`
}

function samplePreview(run: RunRow): string {
  const ids = run.strain_ids ?? []
  const head = ids.slice(0, 4).join(', ')
  return ids.length > 4 ? `${head}…` : head || '无样本'
}

function pick(runId: string): void {
  cancelActiveRequest()
  emit('update:modelValue', runId)
  open.value = false
  query.value = ''
}

function clear(): void {
  emit('update:modelValue', '')
  open.value = true
}

onBeforeUnmount(() => {
  unmounted = true
  selectedFetchSeq += 1
  cancelActiveRequest()
})
</script>

<template>
  <div class="run-picker">
    <p v-if="selected && selected.usable === false" class="run-picker__warning">
      该 run 所属任务未成功或未完成；结果可能不完整，建议只用于排查/重分析。
    </p>
    <div v-if="selected" class="run-picker__selected">
      <button type="button" class="run-picker__current" @click="open = !open">
        <span class="run-picker__date">{{ label(selected) }}</span>
        <span class="run-picker__samples">{{ samplePreview(selected) }}</span>
        <span
          v-if="selected.task_state && selected.task_state !== 'succeeded'"
          class="run-picker__state is-warn"
        >{{ selected.task_state }}</span>
        <code class="run-picker__id" :title="selected.run_id">
          {{ shortId(selected.run_id, 18) }}
        </code>
        <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
      </button>
      <button type="button" class="run-picker__clear" title="清除选择" @click="clear">
        <Icon name="x" :size="13" />
      </button>
    </div>
    <div v-else-if="modelValue" class="run-picker__selected">
      <button type="button" class="run-picker__current" @click="open = !open">
        <span class="run-picker__samples mono">已选择运行 {{ shortId(modelValue, 18) }}</span>
        <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
      </button>
      <button type="button" class="run-picker__clear" title="清除选择" @click="clear">
        <Icon name="x" :size="13" />
      </button>
    </div>
    <button v-else type="button" class="run-picker__empty" @click="open = !open">
      <Icon name="search" :size="14" />
      选择运行记录（可按样本编号搜索）
      <Icon :name="open ? 'chevron-up' : 'chevron-down'" :size="14" />
    </button>

    <div v-if="open" class="run-picker__panel">
      <label class="search-mini run-picker__search">
        <Icon name="search" :size="14" />
        <input
          v-model="query"
          type="search"
          placeholder="搜索 run ID、样本编号或日期（扫描全部 run）"
          autofocus
        />
      </label>
      <label class="run-picker__toggle">
        <input v-model="includeIncomplete" type="checkbox" />
        显示失败/未完成 run（仅供排查或重分析）
      </label>
      <p v-if="loading || scanProgress" class="card__hint run-picker__status" role="status">
        <span v-if="loading" class="spinner" />
        {{ scanProgress || (isSearching ? '正在搜索…' : '加载中…') }}
      </p>
      <p v-if="error" class="form-error run-picker__error" role="alert">
        {{ error }}
        <button
          class="btn btn--ghost btn--sm"
          type="button"
          @click="isSearching ? searchAll() : loadInitial()"
        ><Icon name="refresh-cw" :size="14" />重试</button>
      </p>
      <div class="run-picker__list">
        <button
          v-for="run in visibleRuns"
          :key="run.run_id"
          type="button"
          class="run-picker__row"
          :class="{ 'is-selected': run.run_id === modelValue }"
          @click="pick(run.run_id)"
        >
          <span class="run-picker__row-main">
            <strong>{{ label(run) }}</strong>
            <span class="run-picker__samples">{{ samplePreview(run) }}</span>
          </span>
          <span class="run-picker__row-meta">
            <code>{{ shortId(run.run_id, 18) }}</code>
            <span v-if="run.task_state && run.task_state !== 'succeeded'" class="run-picker__state is-warn">
              {{ run.task_state }}
            </span>
            <span v-else-if="run.task_id" class="muted">task {{ shortId(run.task_id, 10) }}</span>
          </span>
        </button>
        <p v-if="!loading && !error && !visibleRuns.length" class="card__hint run-picker__empty-msg">
          {{
            isSearching
              ? '全部运行记录中没有匹配项；换个样本编号或日期试试。'
              : '还没有可用的运行记录。'
          }}
        </p>
        <div v-if="!isSearching && hadMore" class="card__hint run-picker__foot">
          已显示最近 {{ loadedCount }} / 共 {{ total }} 条
          <button class="link-btn" type="button" :disabled="loading" @click="loadMore"><Icon name="chevron-down" :size="14" />加载更多</button>
        </div>
        <p v-else-if="!isSearching && loadedCount < total" class="card__hint run-picker__foot">
          当前显示最近 {{ loadedCount }} / 共 {{ total }} 条；输入关键词可搜索全部运行记录。
        </p>
        <p v-if="isSearching && searchTruncated" class="card__hint run-picker__foot">
          匹配超过 {{ SEARCH_MATCH_LIMIT }} 条，仅显示前 {{ SEARCH_MATCH_LIMIT }} 条；请细化关键词。
        </p>
        <p v-else-if="isSearching && !searchTruncated && visibleRuns.length" class="card__hint run-picker__foot">
          已扫描全部 {{ total }} 条运行记录。
        </p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.run-picker {
  display: grid;
  gap: 8px;
}

.run-picker__selected {
  display: flex;
  align-items: stretch;
  gap: 6px;
}

.run-picker__current,
.run-picker__empty {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  min-width: 0;
  min-height: 38px;
  padding: 7px 11px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  color: var(--text-2);
  font-size: var(--fs-sm);
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.run-picker__current:hover,
.run-picker__empty:hover {
  border-color: var(--control-border-hover);
  background: var(--surface-hover);
  color: var(--text-1);
}

.run-picker__current:focus-visible,
.run-picker__empty:focus-visible,
.run-picker__clear:focus-visible {
  border-color: var(--accent);
  outline: none;
  box-shadow: 0 0 0 3px var(--focus-ring);
}

.run-picker__empty {
  color: var(--text-3);
}

.run-picker__empty .icon:last-child {
  margin-left: auto;
}

.run-picker__date {
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 550;
  font-variant-numeric: tabular-nums lining-nums;
  white-space: nowrap;
}

.run-picker__samples {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-variant-numeric: tabular-nums lining-nums;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.run-picker__id {
  padding: 1px 6px;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--surface-faint);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-variant-numeric: tabular-nums lining-nums;
}

.run-picker__clear {
  display: inline-grid;
  place-items: center;
  width: 34px;
  flex: none;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  color: var(--text-3);
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.run-picker__clear:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}

.run-picker__warning {
  margin: 0;
  padding: 8px 10px;
  border: 1px solid var(--st-fail-line);
  border-left: 3px solid var(--st-fail-dot);
  border-radius: var(--r-ctl);
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.run-picker__state {
  padding: 1px 6px;
  border: 1px solid transparent;
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-weight: 500;
}

.run-picker__state.is-warn {
  border-color: var(--st-fail-line);
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
}

.run-picker__panel {
  overflow: hidden;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-card);
  background: var(--surface-raised);
  box-shadow: var(--shadow-pop);
}

.run-picker__search {
  display: block;
  width: calc(100% - 16px);
  margin: 8px 8px 6px;
}

.run-picker__toggle {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 2px 10px 8px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
  cursor: pointer;
}

.run-picker__toggle input {
  margin: 0;
  accent-color: var(--accent);
  cursor: pointer;
}

.run-picker__status {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 10px 8px;
}

.run-picker__error {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 0 10px 8px;
}

.run-picker__list {
  max-height: 280px;
  overflow: auto;
  border-top: 1px solid var(--border-subtle);
  background: var(--panel);
}

.run-picker__row {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 9px 12px;
  border: 0;
  border-bottom: 1px solid var(--border-subtle);
  background: transparent;
  color: var(--text-2);
  text-align: left;
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.run-picker__row:last-child {
  border-bottom: 0;
}

.run-picker__row:hover {
  background: var(--surface-hover);
  color: var(--text-1);
}

.run-picker__row.is-selected {
  background: var(--accent-soft);
  color: var(--text-1);
}

.run-picker__row.is-selected::before {
  position: absolute;
  top: 6px;
  bottom: 6px;
  left: 0;
  width: 2px;
  border-radius: 2px;
  background: var(--accent);
  content: "";
}

.run-picker__row-main {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.run-picker__row-main strong {
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 600;
  font-variant-numeric: tabular-nums lining-nums;
}

.run-picker__row-meta {
  display: grid;
  gap: 2px;
  justify-items: end;
  font-family: var(--font-mono);
  font-variant-numeric: tabular-nums lining-nums;
  white-space: nowrap;
}

.run-picker__row-meta code {
  padding: 1px 6px;
  font-size: var(--fs-2xs);
}

.run-picker__row-meta span {
  font-size: var(--fs-2xs);
}

.run-picker__empty-msg {
  padding: 14px 12px;
}

.run-picker__foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-top: 1px solid var(--border-subtle);
  background: var(--surface);
}
</style>
