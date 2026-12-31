<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import StatusBadge from '../components/StatusBadge.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import MetadataFieldsEditor from '../components/MetadataFieldsEditor.vue'
import { api } from '../api'
import type { TaskRow } from '../types'
import { fmtTime, shortId } from '../lib/format'
import { validateMetadataValue } from '../lib/metadata'
import { useAuth } from '../composables/useAuth'
import { useToast } from '../composables/useToast'
import { useTableSort } from '../composables/useTableSort'
import { useLatestRequest } from '../composables/useLatestRequest'

const toast = useToast()
const router = useRouter()
const { hasPermission } = useAuth()
const canWrite = computed(() => hasPermission('record.write'))
const requestGuard = useLatestRequest()
let unmounted = false
const tabs = [
  { key: 'metadata', label: '元数据' },
  { key: 'lab', label: '化验结果' },
  { key: 'knowledge-import', label: '知识导入' },
  { key: 'knowledge-approve', label: '知识审核' },
] as const

const active = ref<(typeof tabs)[number]['key']>('metadata')
type SortKey = 'task_id' | 'state' | 'created_at' | 'updated_at'
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-records-sort',
  'created_at',
  'desc',
)

const tasks = ref<TaskRow[]>([])
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const offset = ref(0)
const limit = ref(25)
const total = ref(0)

const metadata = ref({ strain_id: '', sample_id: '' })
const metadataFields = ref<Record<string, string>>({})
const metadataEditor = ref<InstanceType<typeof MetadataFieldsEditor>>()
const lab = ref({ strain_id: '', category: '', test_name: '', result: '', unit: '' })
const knowledge = ref({ title: '', identifier: '', content: '' })
const approve = ref({ entry_id: '' })

// ---- 字段白名单（/api/v1/records/schema）与就地校验 ----
const schema = ref<{ metadata: string[]; lab_result: string[] }>({ metadata: [], lab_result: [] })

function goRow(event: Event, path: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button,input,textarea')) return
  void router.push(path)
}

async function loadSchema() {
  try {
    const data = await api.recordSchema()
    if (!unmounted) schema.value = data
  } catch {
    // 旧服务端没有 schema 接口：退化为只做 key=value 形状校验
  }
}

async function load() {
  const token = requestGuard.next()
  loading.value = true
  error.value = ''
  try {
    const page = await api.recordPage(offset.value, limit.value, sort.value, order.value)
    if (unmounted || !requestGuard.isCurrent(token)) return
    tasks.value = page.items
    total.value = page.total
  } catch (err) {
    if (unmounted || !requestGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载记录任务失败'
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

function metadataProblem(): string {
  if (!metadata.value.strain_id.trim()) return '请填写菌株 ID'
  const entries = Object.entries(metadataFields.value)
  if (!entries.length) return '请至少填写一个字段'
  for (const [key, value] of entries) {
    if (schema.value.metadata.length && !schema.value.metadata.includes(key)) {
      return `不支持的元数据字段：${key}`
    }
    const problem = validateMetadataValue(key, value)
    if (problem) return problem
  }
  return ''
}

function formProblem(): string {
  if (active.value === 'metadata') return metadataProblem()
  if (active.value === 'lab') {
    if (!lab.value.strain_id.trim()) return '请填写菌株 ID'
    if (!lab.value.category.trim()) return '请填写化验类别'
    if (!lab.value.test_name.trim()) return '请填写检验项目'
    if (!lab.value.result.trim()) return '请填写化验结果'
    return ''
  }
  if (active.value === 'knowledge-import') {
    if (!knowledge.value.title.trim()) return '请填写知识标题'
    if (!knowledge.value.identifier.trim()) return '请填写来源标识'
    if (!knowledge.value.content.trim()) return '请填写正文'
    return ''
  }
  const entryId = approve.value.entry_id.trim()
  if (!/^[1-9]\d*$/.test(entryId)) return '知识条目 ID 必须是正整数'
  return ''
}

async function submit() {
  if (busy.value || !canWrite.value || unmounted) return
  const problem = formProblem()
  if (problem) {
    error.value = problem
    return
  }
  busy.value = true
  error.value = ''
  try {
    let task: TaskRow
    if (active.value === 'metadata') {
      task = await api.createRecord('metadata', {
        strain_id: metadata.value.strain_id,
        sample_id: metadata.value.sample_id,
        fields: { ...metadataFields.value },
      })
      if (unmounted) return
      metadata.value = { strain_id: '', sample_id: '' }
      metadataFields.value = {}
      metadataEditor.value?.reset()
    } else if (active.value === 'lab') {
      task = await api.createRecord('lab', { ...lab.value })
      if (unmounted) return
      lab.value = { strain_id: '', category: '', test_name: '', result: '', unit: '' }
    } else if (active.value === 'knowledge-import') {
      task = await api.createRecord('knowledge-import', { ...knowledge.value })
      if (unmounted) return
      knowledge.value = { title: '', identifier: '', content: '' }
    } else {
      task = await api.createRecord('knowledge-approve', {
        entry_id: approve.value.entry_id.trim(),
      })
      if (unmounted) return
      approve.value = { entry_id: '' }
    }
    toast.ok(`记录任务已提交：${task.task_id.slice(0, 12)}…`)
    offset.value = 0
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '提交记录失败'
  } finally {
    if (!unmounted) busy.value = false
  }
}

watch([sort, order], () => {
  offset.value = 0
  void load()
})

onMounted(() => {
  void loadSchema()
  void load()
})

onBeforeUnmount(() => {
  unmounted = true
  requestGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="database" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">数据记录</h1>
        <p class="pagehead__sub">
          元数据、化验结果与知识库写入都经 record 任务与证据链，不直接改库。
        </p>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <div class="detail-grid">
      <section class="card">
        <div class="filters filters--toolbar">
          <div class="filters__scroll" role="tablist" aria-label="记录类型">
            <button
              v-for="tab in tabs"
              :key="tab.key"
              type="button"
              role="tab"
              :aria-selected="active === tab.key"
              class="chip"
              :class="{ 'is-active': active === tab.key }"
              @click="active = tab.key"
            >
              {{ tab.label }}
            </button>
          </div>
        </div>

        <form class="card__body form" novalidate @submit.prevent="submit">
          <template v-if="active === 'metadata'">
            <div class="field">
              <label class="field__label" for="md-strain">菌株 / 样本 ID</label>
              <input id="md-strain" v-model="metadata.strain_id" class="input" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="md-sample">
                样本 ID
                <span class="field__optional">可选，默认同菌株</span>
              </label>
              <input id="md-sample" v-model="metadata.sample_id" class="input" autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label">字段</label>
              <MetadataFieldsEditor
                ref="metadataEditor"
                v-model="metadataFields"
                :allowed="schema.metadata"
                :disabled="busy || !canWrite"
              />
              <p class="field__hint">
                点下方字段名快速添加；日期、年龄、电话有格式校验。
              </p>
            </div>
          </template>

          <template v-else-if="active === 'lab'">
            <div class="field">
              <label class="field__label" for="lab-strain">菌株 ID</label>
              <input id="lab-strain" v-model="lab.strain_id" class="input" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="lab-cat">类别</label>
              <input id="lab-cat" v-model="lab.category" class="input" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="lab-test">检验项目</label>
              <input id="lab-test" v-model="lab.test_name" class="input" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="lab-result">结果</label>
              <input id="lab-result" v-model="lab.result" class="input" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="lab-unit">
                单位
                <span class="field__optional">可选</span>
              </label>
              <input id="lab-unit" v-model="lab.unit" class="input" autocomplete="off" />
            </div>
          </template>

          <template v-else-if="active === 'knowledge-import'">
            <div class="field">
              <label class="field__label" for="kb-title">标题</label>
              <input id="kb-title" v-model="knowledge.title" class="input" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="kb-ident">来源标识</label>
              <input id="kb-ident" v-model="knowledge.identifier" class="input input--mono" required autocomplete="off" />
            </div>
            <div class="field">
              <label class="field__label" for="kb-content">正文</label>
              <textarea id="kb-content" v-model="knowledge.content" class="textarea" rows="6" required />
            </div>
          </template>

          <template v-else>
            <div class="field">
              <label class="field__label" for="kb-entry">知识条目 ID</label>
              <input
                id="kb-entry"
                v-model="approve.entry_id"
                class="input input--mono"
                inputmode="numeric"
                required
                autocomplete="off"
              />
              <p class="field__hint">审核通过后条目才进入知识库。</p>
            </div>
          </template>

          <div class="form__actions">
            <button class="btn btn--primary" type="submit" :disabled="busy || !canWrite">
              <span v-if="busy" class="spinner" />
              <Icon v-else name="plus" />
              提交记录任务
            </button>
          </div>
          <p v-if="!canWrite" class="field__hint">当前账号无 record.write 权限（只读模式）。</p>
        </form>
      </section>

      <section class="card">
        <div class="card__head">
          <h2 class="card__title"><Icon name="history" /> 最近记录任务</h2>
          <span class="card__hint">{{ total }} 条</span>
        </div>
        <div v-if="loading" class="card__body"><div class="skeleton" style="height: 160px" /></div>
        <div v-else-if="tasks.length" class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <SortableTh label="任务" field="task_id" :active="sort" :order="order" hint="记录任务编号" @sort="changeSort('task_id')" />
                <SortableTh label="状态" field="state" :active="sort" :order="order" @sort="changeSort('state')" />
                <SortableTh label="创建时间" field="created_at" :active="sort" :order="order" @sort="changeSort('created_at')" />
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="task in tasks"
                :key="task.task_id"
                class="row-click"
                tabindex="0"
                @click="goRow($event, `/tasks/${task.task_id}`)"
                @keydown.enter="goRow($event, `/tasks/${task.task_id}`)"
              >
                <td data-label="任务">
                  <RouterLink class="link-cell" :to="`/tasks/${task.task_id}`">
                    {{ shortId(task.task_id) }}
                  </RouterLink>
                </td>
                <td data-label="状态" data-card="badge"><StatusBadge :state="task.state" /></td>
                <td data-label="创建时间">
                  <span class="mono muted">{{ fmtTime(task.created_at) }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="card__body pending-empty">
          <Icon name="inbox" :size="18" />
          <div>
            <strong>还没有记录任务</strong>
            <p class="muted" style="margin: 2px 0 0">
              提交一条元数据或化验结果，任务会经过同一套证据链。
            </p>
          </div>
        </div>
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
  </div>
</template>
