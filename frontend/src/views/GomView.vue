<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { useLatestRequest } from '../composables/useLatestRequest'
import type { GomObject } from '../types'
import { fmtTime } from '../lib/format'
import { objectTypeMeta, payloadKeyMeta } from '../lib/gomPayload'

const router = useRouter()
const requestGuard = useLatestRequest()
let unmounted = false
type SortKey =
  | 'object_id'
  | 'object_type'
  | 'version'
  | 'strain_id'
  | 'created_at'
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-gom-sort',
  'created_at',
  'desc',
)

const objects = ref<GomObject[]>([])
const allTypes = ref<string[]>([])
const type = ref('')
const loading = ref(true)
const error = ref('')
const offset = ref(0)
const limit = ref(50)
const total = ref(0)

// 长 ID 只显示首尾，完整值放在 title（悬停可见）与详情页的复制按钮里。
function idHead(value: string): string {
  return value.length > 20 ? value.slice(0, 10) : value
}
function idTail(value: string): string {
  return value.length > 20 ? value.slice(-6) : ''
}
const MAX_KEYS = 4
function visibleKeys(keys: string[] | undefined): string[] {
  return (keys ?? []).slice(0, MAX_KEYS)
}
function hiddenKeys(keys: string[] | undefined): string[] {
  return (keys ?? []).slice(MAX_KEYS)
}
function keysTitle(keys: string[] | undefined): string {
  return (keys ?? []).map((key) => `${key} · ${payloadKeyMeta(key).label}`).join('\n')
}

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

async function load() {
  const token = requestGuard.next()
  loading.value = true
  error.value = ''
  try {
    const page = await api.gomPage(
      type.value.trim(),
      offset.value,
      limit.value,
      sort.value,
      order.value,
    )
    if (unmounted || !requestGuard.isCurrent(token)) return
    objects.value = page.items
    total.value = page.total
    if (!type.value.trim()) {
      allTypes.value = Array.from(
        new Set([...allTypes.value, ...page.items.map((o) => o.object_type)]),
      ).sort()
    }
  } catch (err) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载 GOM 对象失败'
  } finally {
    if (!unmounted && requestGuard.isCurrent(token)) loading.value = false
  }
}

function changePage(value: number) {
  offset.value = value
  void load()
}

function changeLimit(value: number) {
  limit.value = value
  offset.value = 0
  void load()
}

watch([sort, order], () => {
  offset.value = 0
  void load()
})

onMounted(() => void load())
onBeforeUnmount(() => {
  unmounted = true
  requestGuard.invalidate()
})
watch(type, () => {
  offset.value = 0
  void load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="server" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">GOM 对象</h1>
        <p class="pagehead__sub">基因组对象是不可变事实（ADR-13）；这里展示最新版本的只读视图。</p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="card">
      <div class="filters filters--toolbar">
        <select v-model="type" class="select gom-type-select" aria-label="对象类型筛选">
          <option value="">全部类型</option>
          <option v-for="item in allTypes" :key="item" :value="item">{{ item }}</option>
        </select>
        <span class="filters__spacer" />
        <span class="card__hint">{{ objects.length }} 条</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 200px" /></div>

      <div v-else-if="objects.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <SortableTh label="对象 ID" field="object_id" :active="sort" :order="order" hint="GOM 对象编号（悬停显示完整值）" @sort="changeSort('object_id')" />
              <SortableTh label="类型" field="object_type" :active="sort" :order="order" @sort="changeSort('object_type')" />
              <SortableTh label="版本" field="version" :active="sort" :order="order" @sort="changeSort('version')" />
              <SortableTh label="测序数据" field="strain_id" :active="sort" :order="order" hint="对象关联的测序数据" @sort="changeSort('strain_id')" />
              <th scope="col">载荷键</th>
              <SortableTh label="时间" field="created_at" :active="sort" :order="order" @sort="changeSort('created_at')" />
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="obj in objects"
              :key="`${obj.object_id}-${obj.version}`"
              class="row-click"
              tabindex="0"
              @click="goRow($event, `/gom/${encodeURIComponent(obj.object_id)}?version=${obj.version}`)"
              @keydown.enter="goRow($event, `/gom/${encodeURIComponent(obj.object_id)}?version=${obj.version}`)"
            >
              <td data-label="对象 ID">
                <RouterLink
                  class="gom-id"
                  :to="`/gom/${encodeURIComponent(obj.object_id)}?version=${obj.version}`"
                  :title="obj.object_id"
                >
                  {{ idHead(obj.object_id) }}<template v-if="idTail(obj.object_id)"><span class="gom-id__gap">…</span>{{ idTail(obj.object_id) }}</template>
                </RouterLink>
              </td>
              <td data-label="类型">
                <span class="gom-type" :title="obj.object_type">
                  <Icon :name="objectTypeMeta(obj.object_type).icon" :size="12" />
                  {{ objectTypeMeta(obj.object_type).label }}
                </span>
              </td>
              <td data-label="版本"><span class="mono">v{{ obj.version }}</span></td>
              <td data-label="测序数据">{{ obj.strain_id || '—' }}</td>
              <td data-label="载荷键">
                <span
                  v-if="(obj.payload_keys ?? []).length"
                  class="key-chips"
                  :title="keysTitle(obj.payload_keys)"
                >
                  <span
                    v-for="key in visibleKeys(obj.payload_keys)"
                    :key="key"
                    class="key-chip"
                    :title="`${key} · ${payloadKeyMeta(key).label}`"
                  >
                    <Icon :name="payloadKeyMeta(key).icon" :size="11" />
                    {{ payloadKeyMeta(key).label }}
                  </span>
                  <span v-if="hiddenKeys(obj.payload_keys).length" class="key-chip key-chip--more">
                    +{{ hiddenKeys(obj.payload_keys).length }}
                  </span>
                </span>
                <span v-else class="muted">—</span>
              </td>
              <td data-label="时间"><span class="mono muted">{{ fmtTime(obj.created_at) }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-else
        title="还没有 GOM 对象"
        hint="完成一次分析后，样本与分析对象会出现在这里；可在任务详情查看具体产物。"
        icon="records"
      />
      <Pager
        :offset="offset"
        :limit="limit"
        :total="total"
        :disabled="loading"
        @update:offset="changePage"
        @update:limit="changeLimit"
      />
    </section>
  </div>
</template>

<style scoped>
.gom-type-select {
  width: 196px;
  min-height: 32px;
  height: 32px;
  padding: 0 30px 0 10px;
  font-size: var(--fs-xs);
}

.gom-id {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-inset);
  color: var(--text-1);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  white-space: nowrap;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.gom-id:hover {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--accent);
}

.gom-id__gap {
  padding: 0 2px;
  color: var(--text-4);
}

.gom-type {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-2);
  font-size: var(--fs-2xs);
  font-weight: 550;
  white-space: nowrap;
}

.key-chips {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
  align-items: center;
}

.key-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 7px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  background: var(--surface-faint);
  color: var(--text-3);
  font-size: var(--fs-2xs);
  white-space: nowrap;
}

.key-chip--more {
  border-style: dashed;
  background: transparent;
  color: var(--text-4);
  font-family: var(--font-mono);
}
</style>
