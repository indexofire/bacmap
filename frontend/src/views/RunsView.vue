<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import type { RunRow } from '../types'
import { fmtTime, runDuration, shortId } from '../lib/format'

const router = useRouter()
const requestGuard = useLatestRequest()
let unmounted = false
const runs = ref<RunRow[]>([])
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const notice = ref('')
const purging = ref('')
const confirmRun = ref<RunRow | null>(null)
const offset = ref(0)
const limit = ref(50)
type SortKey = 'run_id' | 'workflow' | 'task_id' | 'started_at' | 'finished_at'
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-runs-sort',
  'started_at',
  'desc',
)
const total = ref(0)
const { hasPermission } = useAuth()
const isAdmin = computed(() => hasPermission('data.delete'))

function strainText(ids: string[] | undefined): string {
  const text = (ids ?? []).join(', ')
  if (!text) return '—'
  return text.length > 40 ? `${text.slice(0, 40)}…` : text
}

function strainTitle(ids: string[] | undefined): string | undefined {
  const text = (ids ?? []).join(', ')
  return text.length > 40 ? text : undefined
}

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(path)
}

async function load(initial = false) {
  const token = requestGuard.next()
  if (initial) loading.value = true
  else refreshing.value = true
  error.value = ''
  try {
    const page = await api.runsPage(offset.value, limit.value, sort.value, order.value)
    if (unmounted || !requestGuard.isCurrent(token)) return
    runs.value = page.items
    total.value = page.total
  } catch (err) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载运行记录失败'
  } finally {
    if (!unmounted && requestGuard.isCurrent(token)) {
      loading.value = false
      refreshing.value = false
    }
  }
}

function purgeRun(run: RunRow) {
  if (purging.value || !isAdmin.value) return
  confirmRun.value = run
}

async function confirmPurgeRun() {
  const run = confirmRun.value
  if (!run || purging.value || !isAdmin.value || unmounted) return
  confirmRun.value = null
  purging.value = run.run_id
  error.value = ''
  notice.value = ''
  try {
    const result = await api.purgeRun(run.run_id)
    if (unmounted) return
    const bytes = Number.isFinite(result.bytes) ? result.bytes : 0
    const mb = (bytes / 1024 / 1024).toFixed(1)
    notice.value = result.purged
      ? `已清理 ${result.files} 个文件（${mb} MiB）；运行记录保留。`
      : result.already_purged
        ? '该运行的产物此前已清理。'
        : '未找到可清理的产物目录。'
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '清理运行产物失败'
  } finally {
    if (!unmounted) purging.value = ''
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

onMounted(() => void load(true))
onBeforeUnmount(() => {
  unmounted = true
  requestGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="history" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">运行记录</h1>
        <p class="pagehead__sub">
          每次分析的工具版本、参考库、配置、输入指纹与随机种子，用于复现与比对。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="refreshing" @click="load()">
          <span v-if="refreshing" class="spinner" />
          <Icon v-else name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="notice" class="card card--pad info-callout" style="margin-bottom: 16px">{{ notice }}</div>

    <section class="card">
      <div class="card__head">
        <h2 class="card__title"><Icon name="history" /> 最近运行</h2>
        <span class="card__hint">{{ runs.length }} 条</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 200px" /></div>

      <div v-else-if="runs.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <SortableTh label="运行 ID" field="run_id" :active="sort" :order="order" hint="运行编号" @sort="changeSort('run_id')" />
              <SortableTh label="工作流" field="workflow" :active="sort" :order="order" hint="工作流名称与提交" @sort="changeSort('workflow')" />
              <th scope="col">样本</th>
              <SortableTh label="任务" field="task_id" :active="sort" :order="order" hint="提交该运行的任务" @sort="changeSort('task_id')" />
              <SortableTh label="开始时间" field="started_at" :active="sort" :order="order" @sort="changeSort('started_at')" />
              <SortableTh label="耗时" field="finished_at" :active="sort" :order="order" hint="按结束时间排序（未结束的排最后）" @sort="changeSort('finished_at')" />
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="run in runs"
              :key="run.run_id"
              class="row-click"
              tabindex="0"
              @click="goRow($event, `/runs/${encodeURIComponent(run.run_id)}`)"
              @keydown.enter="goRow($event, `/runs/${encodeURIComponent(run.run_id)}`)"
            >
              <td data-label="运行 ID">
                <RouterLink class="link-cell" :to="`/runs/${encodeURIComponent(run.run_id)}`">
                  {{ shortId(run.run_id) }}
                </RouterLink>
              </td>
              <td data-label="工作流"><code>{{ run.workflow || '—' }}</code></td>
              <td data-label="样本">
                <span class="mono" :title="strainTitle(run.strain_ids)">{{ strainText(run.strain_ids) }}</span>
              </td>
              <td data-label="任务">
                <RouterLink v-if="run.task_id" class="link-cell" :to="`/tasks/${encodeURIComponent(run.task_id)}`">
                  {{ shortId(run.task_id) }}
                </RouterLink>
                <span v-else class="muted">—</span>
              </td>
              <td data-label="开始时间">
                <span class="mono muted">{{ fmtTime(run.started_at) }}</span>
              </td>
              <td data-label="耗时">
                <span class="mono muted">{{ runDuration(run.started_at, run.finished_at) }}</span>
              </td>
              <td data-label="操作">
                <button
                  v-if="isAdmin"
                  class="icon-btn icon-btn--danger"
                  type="button"
                  :disabled="purging === run.run_id"
                  title="清理产物：删除物理产物，保留运行记录与 GOM"
                  aria-label="清理产物"
                  @click="purgeRun(run)"
                >
                  <span v-if="purging === run.run_id" class="spinner" />
                  <Icon v-else name="trash" />
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-else
        title="还没有运行记录"
        hint="分析任务成功结束后，证据链记录会出现在这里。"
        icon="runs"
      />
      <Pager
        :offset="offset"
        :limit="limit"
        :total="total"
        :disabled="loading || refreshing"
        @update:offset="changePage"
        @update:limit="changeLimit"
      />
    </section>

    <ConfirmDialog
      :open="!!confirmRun"
      :title="`清理运行 ${confirmRun?.run_id.slice(0, 16) || ''} 的物理产物？`"
      message="运行记录、run_manifest 哈希与 GOM 分析对象保留；若它仍是某些样本的最新结果，服务端会拒绝。"
      confirm-label="清理产物"
      danger
      :busy="!!purging"
      @confirm="confirmPurgeRun"
      @cancel="confirmRun = null"
    />
  </div>
</template>
