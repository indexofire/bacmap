<script setup lang="ts">
/**
 * 样本录入抽屉：新建样本 / 关联数据两个入口从列表页首屏移出。
 *
 * 走查发现（v1.10.63）：两块表单占据列表页首屏、且输入框预填示例值
 * （`A03-SN-002` / `manual`），450 条样本列表被推到折叠线以下、还有误提交风险。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import Icon from './Icon.vue'
import { api } from '../api'
import { waitForTask } from '../lib/tasks'
import type { IsolateRow } from '../types'

const props = defineProps<{
  open: boolean
  isolates: IsolateRow[]
  canWrite: boolean
  canPropose: boolean
}>()
const emit = defineEmits<{ close: []; done: [] }>()

const tab = ref<'create' | 'assign'>('create')
const busy = ref(false)
const error = ref('')
const message = ref('')
const pendingTaskId = ref('')
const createdSpecimenId = ref('')
const firstField = ref<HTMLInputElement>()

const createForm = ref({ specimen_id: '', origin: '', note: '', sample_type: '' })
const assignForm = ref({ specimen_id: '', datasets: '' })
const isolateQuery = ref('')
const selected = ref<string[]>([])
let previousFocus: HTMLElement | null = null
let unmounted = false
let openEpoch = 0

function isStale(epoch: number): boolean {
  return unmounted || epoch !== openEpoch
}

const hasAssignTargets = computed(
  () =>
    selected.value.length > 0 ||
    assignForm.value.datasets.split(/[,\s]+/).some((value) => value.trim().length > 0),
)

const unassigned = computed(() =>
  props.isolates.filter((row) => !row.specimen_id),
)
const filteredIsolates = computed(() => {
  const q = isolateQuery.value.trim().toLowerCase()
  if (!q) return unassigned.value
  return unassigned.value.filter((row) => row.isolate_id.toLowerCase().includes(q))
})
const allFilteredSelected = computed(
  () =>
    filteredIsolates.value.length > 0 &&
    filteredIsolates.value.every((row) => selected.value.includes(row.isolate_id)),
)

function toggleAll() {
  const ids = filteredIsolates.value.map((row) => row.isolate_id)
  if (allFilteredSelected.value) {
    selected.value = selected.value.filter((id) => !ids.includes(id))
  } else {
    selected.value = Array.from(new Set([...selected.value, ...ids]))
  }
}

function reset() {
  tab.value = 'create'
  busy.value = false
  error.value = ''
  message.value = ''
  pendingTaskId.value = ''
  createdSpecimenId.value = ''
  createForm.value = { specimen_id: '', origin: '', note: '', sample_type: '' }
  assignForm.value = { specimen_id: '', datasets: '' }
  isolateQuery.value = ''
  selected.value = []
}

watch(
  () => props.open,
  async (open) => {
    openEpoch += 1
    const epoch = openEpoch
    if (open) {
      previousFocus =
        document.activeElement instanceof HTMLElement ? document.activeElement : null
      reset()
      await nextTick()
      if (!isStale(epoch) && props.open) firstField.value?.focus()
    } else {
      const target = previousFocus
      previousFocus = null
      target?.focus?.({ preventScroll: true })
    }
  },
)

function onKey(event: KeyboardEvent) {
  if (event.defaultPrevented || event.key !== 'Escape' || !props.open || busy.value) return
  event.stopPropagation()
  emit('close')
}
onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => {
  unmounted = true
  openEpoch += 1
  previousFocus = null
  window.removeEventListener('keydown', onKey)
})

async function create() {
  const specimenId = createForm.value.specimen_id.trim()
  if (!specimenId || busy.value || pendingTaskId.value || createdSpecimenId.value) return
  const epoch = openEpoch
  const sampleType = createForm.value.sample_type.trim()
  busy.value = true
  error.value = ''
  message.value = ''
  try {
    const payload = {
      specimen_id: specimenId,
      origin: createForm.value.origin.trim() || 'manual',
      note: createForm.value.note,
    }
    if (props.canWrite) {
      const result = await api.createSpecimen(payload)
      if (isStale(epoch)) return
      const created = await waitForTask(result.task_id, {
        shouldCancel: () => isStale(epoch),
      })
      if (isStale(epoch)) return
      if (created.outcome === 'pending') {
        pendingTaskId.value = created.taskId
        message.value = `样本 ${specimenId} 的创建任务尚未结束：${created.reason}`
        emit('done')
        return
      }
      if (created.outcome !== 'succeeded') throw new Error(created.reason)
      createdSpecimenId.value = specimenId
      // 类型是样本元数据（自由字段），创建后再写入，避免扩展 record 契约。
      if (sampleType) {
        try {
          const meta = await api.saveSpecimenMetadata(
            specimenId,
            { sample_type: sampleType },
            false,
          )
          if (isStale(epoch)) return
          const metaWait = await waitForTask(meta.task_id, {
            shouldCancel: () => isStale(epoch),
          })
          if (isStale(epoch)) return
          if (metaWait.outcome === 'pending') {
            pendingTaskId.value = metaWait.taskId
            message.value = `样本 ${specimenId} 已创建；样本类型写入任务尚未结束：${metaWait.reason}`
            emit('done')
            return
          }
          if (metaWait.outcome !== 'succeeded') throw new Error(metaWait.reason)
        } catch (metaErr) {
          if (isStale(epoch)) return
          const reason = metaErr instanceof Error ? metaErr.message : '未知错误'
          error.value =
            `样本 ${specimenId} 已创建，但样本类型写入失败：${reason}。` +
            '请在样本详情页补充类型，不要重复创建该样本。'
          emit('done')
          return
        }
      }
      message.value = `样本 ${specimenId} 已创建`
      createdSpecimenId.value = ''
    } else if (props.canPropose) {
      // 后端 SpecimenCreate 契约（extra=forbid）暂不接受 sample_type；
      // 界面在提案模式下隐藏该字段并提示审核后补充，避免静默丢弃。
      await api.proposeWetlab({
        kind: 'specimen_create',
        specimen_id: payload.specimen_id,
        origin: payload.origin,
        note: payload.note,
      })
      if (isStale(epoch)) return
      message.value = `已提交新建样本提案：${specimenId}，等待审核`
    } else {
      throw new Error('当前角色无提交权限')
    }
    createForm.value = { specimen_id: '', origin: '', note: '', sample_type: '' }
    emit('done')
  } catch (err) {
    if (isStale(epoch)) return
    error.value = err instanceof Error ? err.message : '创建样本失败'
  } finally {
    if (!isStale(epoch)) busy.value = false
  }
}

async function assign() {
  if (busy.value) return
  const specimenId = assignForm.value.specimen_id.trim()
  const datasets = assignForm.value.datasets
    .split(/[,\s]+/)
    .map((value) => value.trim())
    .filter(Boolean)
  if (!specimenId || (!selected.value.length && !datasets.length)) return
  const epoch = openEpoch
  busy.value = true
  error.value = ''
  message.value = ''
  try {
    if (props.canWrite) {
      const result = await api.assignSpecimen({
        specimen_id: specimenId,
        isolates: selected.value,
        datasets,
      })
      if (isStale(epoch)) return
      message.value =
        `已关联 ${result.updated} 行` +
        (result.missing.length ? `；未找到：${result.missing.join(', ')}` : '')
    } else if (props.canPropose) {
      await api.proposeWetlab({
        kind: 'specimen_assign',
        specimen_id: specimenId,
        isolates: selected.value,
        datasets,
      })
      if (isStale(epoch)) return
      message.value = '已提交关联提案，等待审核'
    } else {
      throw new Error('当前角色无提交权限')
    }
    selected.value = []
    assignForm.value = { specimen_id: '', datasets: '' }
    emit('done')
  } catch (err) {
    if (isStale(epoch)) return
    error.value = err instanceof Error ? err.message : '关联失败'
  } finally {
    if (!isStale(epoch)) busy.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="!busy && emit('close')" />
      <aside class="drawer specimen-drawer" role="dialog" aria-modal="true" aria-labelledby="specimen-drawer-title">
        <div class="drawer__head">
          <div>
            <div class="overline overline--accent specimen-drawer__overline">
              <Icon name="test-tube" :size="12" />
              样本登记
            </div>
            <h2 id="specimen-drawer-title" class="drawer__title">
              {{ tab === 'create' ? '新建样本' : '关联数据到样本' }}
            </h2>
            <p class="specimen-drawer__sub">
              {{
                tab === 'create'
                  ? '样本编号由实验室提供；创建后可在详情页补充湿实验信息。'
                  : '把未关联的菌株或测序数据挂到已有样本上。'
              }}
            </p>
          </div>
          <button class="icon-btn" type="button" aria-label="关闭" :disabled="busy" @click="emit('close')">
            <Icon name="x" />
          </button>
        </div>

        <div class="drawer__tabs specimen-drawer__tabs" role="tablist" aria-label="样本写入方式">
          <div class="segmented">
            <button
              type="button"
              role="tab"
              class="segmented__item"
              :class="{ 'is-active': tab === 'create' }"
              :aria-selected="tab === 'create'"
              :disabled="busy"
              @click="tab = 'create'"
            >
              新建样本
            </button>
            <button
              type="button"
              role="tab"
              class="segmented__item"
              :class="{ 'is-active': tab === 'assign' }"
              :aria-selected="tab === 'assign'"
              :disabled="busy"
              @click="tab = 'assign'"
            >
              关联数据
            </button>
          </div>
        </div>

        <div class="drawer__body form">
          <template v-if="tab === 'create'">
            <div class="field">
              <label class="field__label" for="new-specimen-id">样本编号</label>
              <input
                id="new-specimen-id"
                ref="firstField"
                v-model="createForm.specimen_id"
                class="input input--mono"
                placeholder="实验室样本编号，如 26VPA0001-S1"
                autocomplete="off"
                required
              />
            </div>
            <div class="field">
              <label class="field__label" for="new-specimen-origin">
                来源
                <span class="field__optional">可选，默认 manual</span>
              </label>
              <input
                id="new-specimen-origin"
                v-model="createForm.origin"
                class="input"
                placeholder="hospital / food / environment…"
                autocomplete="off"
              />
            </div>
            <div v-if="canWrite" class="field">
              <label class="field__label" for="new-specimen-type">
                类型
                <span class="field__optional">可选：粪便 / 咽拭子 / 血清…</span>
              </label>
              <input
                id="new-specimen-type"
                v-model="createForm.sample_type"
                class="input"
                placeholder="stool / throat swab / serum…"
                autocomplete="off"
              />
            </div>
            <p v-else class="field__hint">
              样本类型暂不在新建提案中提交（提案接口暂不支持该字段）；审核通过后可在样本详情页补充。
            </p>
            <div class="field">
              <label class="field__label" for="new-specimen-note">
                备注
                <span class="field__optional">可选</span>
              </label>
              <input id="new-specimen-note" v-model="createForm.note" class="input" autocomplete="off" />
            </div>
          </template>

          <template v-else>
            <div class="field">
              <label class="field__label" for="specimen-id">样本编号</label>
              <input
                id="specimen-id"
                ref="firstField"
                v-model="assignForm.specimen_id"
                class="input input--mono"
                placeholder="目标样本编号"
                autocomplete="off"
              />
            </div>
            <div class="field">
              <label class="field__label" for="specimen-datasets">
                测序数据
                <span class="field__optional">逗号分隔，可选</span>
              </label>
              <input
                id="specimen-datasets"
                v-model="assignForm.datasets"
                class="input input--mono"
                placeholder="26VPA0001, 26VPA0001__ont"
                autocomplete="off"
              />
            </div>
            <div class="field">
              <div class="field__row">
                <label class="field__label" for="isolate-filter">
                  未关联菌株
                  <span class="field__optional">{{ unassigned.length }} 个可选</span>
                </label>
                <span class="field__hint">已选 {{ selected.length }}</span>
              </div>
              <div class="inline-actions specimen-drawer__filter">
                <label class="search-mini specimen-drawer__search">
                  <Icon name="search" />
                  <input
                    id="isolate-filter"
                    v-model="isolateQuery"
                    type="search"
                    placeholder="搜索菌株编号…"
                  />
                </label>
                <button
                  class="btn btn--ghost btn--sm"
                  type="button"
                  :disabled="!filteredIsolates.length"
                  @click="toggleAll"
                >
                  <Icon :name="allFilteredSelected ? 'x-circle' : 'check-circle'" :size="14" />
                  {{ allFilteredSelected ? '取消全选' : '全选' }}
                </button>
              </div>
              <div v-if="filteredIsolates.length" class="chip-select specimen-drawer__chips">
                <label
                  v-for="row in filteredIsolates"
                  :key="row.isolate_id"
                  class="chip"
                  :class="{ 'is-active': selected.includes(row.isolate_id) }"
                >
                  <input v-model="selected" type="checkbox" :value="row.isolate_id" />
                  {{ row.isolate_id }}
                </label>
              </div>
              <p v-else class="card__hint">
                {{ unassigned.length ? '没有匹配的菌株。' : '没有待关联的菌株；可在“测序数据”栏手动指定。' }}
              </p>
            </div>
          </template>

          <div v-if="error" class="form-error specimen-drawer__status" role="alert">
            <span>{{ error }}</span>
            <RouterLink
              v-if="createdSpecimenId && !message"
              class="link-cell"
              :to="`/specimens/${encodeURIComponent(createdSpecimenId)}`"
            >
              打开样本详情
            </RouterLink>
          </div>
          <p v-if="message" class="form-success specimen-drawer__status" role="status">
            {{ message }}
            <RouterLink v-if="pendingTaskId" class="link-cell" :to="`/tasks/${pendingTaskId}`">
              查看任务
            </RouterLink>
            <RouterLink
              v-if="createdSpecimenId"
              class="link-cell"
              :to="`/specimens/${encodeURIComponent(createdSpecimenId)}`"
            >
              打开样本详情
            </RouterLink>
          </p>
        </div>

        <div class="drawer__foot">
          <button class="btn btn--ghost" type="button" :disabled="busy" @click="emit('close')">
            <Icon name="x" />
            关闭
          </button>
          <button
            v-if="tab === 'create'"
            class="btn btn--primary"
            type="button"
            :disabled="busy || !!pendingTaskId || !!createdSpecimenId || !createForm.specimen_id.trim()"
            @click="create"
          >
            <span v-if="busy" class="spinner" />
            <Icon v-else name="plus" />
            {{ canWrite ? '创建样本' : '提交新建提案' }}
          </button>
          <button
            v-else
            class="btn btn--primary"
            type="button"
            :disabled="busy || !assignForm.specimen_id.trim() || !hasAssignTargets"
            @click="assign"
          >
            <span v-if="busy" class="spinner" />
            <Icon v-else name="check" />
            {{ canWrite ? '关联' : '提交关联提案' }}
          </button>
        </div>
      </aside>
    </template>
  </Teleport>
</template>

<style scoped>
.specimen-drawer__overline {
  margin-bottom: 4px;
}

.specimen-drawer__sub {
  margin-top: 4px;
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.specimen-drawer__tabs {
  padding: 12px 22px;
  background: var(--surface-soft);
}

.specimen-drawer__filter {
  gap: 8px;
  margin-bottom: 8px;
}

.specimen-drawer__search {
  flex: 1;
}

.specimen-drawer__chips input[type='checkbox'] {
  margin: 0;
  accent-color: var(--accent);
}

.specimen-drawer__status {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 0;
}
</style>
