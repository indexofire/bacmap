<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import type { GomObject } from '../types'
import { fmtTime, shortId } from '../lib/format'

const router = useRouter()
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

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

async function load() {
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
    objects.value = page.items
    total.value = page.total
    if (!type.value.trim()) {
      allTypes.value = Array.from(
        new Set([...allTypes.value, ...page.items.map((o) => o.object_type)]),
      ).sort()
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载 GOM 对象失败'
  } finally {
    loading.value = false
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
watch(type, () => {
  offset.value = 0
  void load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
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
      <div class="filters">
        <select v-model="type" class="select text-xs" style="width: 180px; height: 30px; padding: 0 30px 0 10px">
          <option value="">全部类型</option>
          <option v-for="item in allTypes" :key="item" :value="item">{{ item }}</option>
        </select>
        <span class="filter-spacer" />
        <span class="card__hint">{{ objects.length }} 条</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 200px" /></div>

      <div v-else-if="objects.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <SortableTh label="object_id" field="object_id" :active="sort" :order="order" hint="GOM 对象编号" @sort="changeSort('object_id')" />
              <SortableTh label="类型" field="object_type" :active="sort" :order="order" @sort="changeSort('object_type')" />
              <SortableTh label="版本" field="version" :active="sort" :order="order" @sort="changeSort('version')" />
              <SortableTh label="菌株" field="strain_id" :active="sort" :order="order" hint="对象关联的菌株" @sort="changeSort('strain_id')" />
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
              @click="goRow($event, `/gom/${obj.object_id}?version=${obj.version}`)"
              @keydown.enter="goRow($event, `/gom/${obj.object_id}?version=${obj.version}`)"
            >
              <td data-label="object_id">
                <RouterLink class="link-cell" :to="`/gom/${obj.object_id}?version=${obj.version}`">
                  {{ shortId(obj.object_id, 18) }}
                </RouterLink>
              </td>
              <td data-label="类型"><code>{{ obj.object_type }}</code></td>
              <td data-label="版本"><span class="mono">v{{ obj.version }}</span></td>
              <td data-label="菌株">{{ obj.strain_id || '—' }}</td>
              <td data-label="载荷键">
                <span class="mono muted text-2xs">{{ (obj.payload_keys ?? []).join(', ') }}</span>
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
