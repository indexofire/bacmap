<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import EmptyState from '../components/EmptyState.vue'
import KeyValueEditor from '../components/KeyValueEditor.vue'
import LabResultEditor from '../components/LabResultEditor.vue'
import { api } from '../api'
import { waitForTask } from '../lib/tasks'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import type {
  LabResultRow,
  LibraryRow,
  SpecimenDetail,
  WetlabWriteResult,
} from '../types'

const route = useRoute()
const router = useRouter()
const breadcrumbs = useBreadcrumbs()
const id = String(route.params.id)

const data = ref<SpecimenDetail | null>(null)
const loading = ref(true)
const error = ref('')
const deleting = ref(false)
const editingMeta = ref(false)
const metadataDraft = ref<Record<string, unknown>>({})
const savingMeta = ref(false)
const labOpen = ref(false)
const labEditing = ref<LabResultRow | null>(null)
const libraryEditing = ref('')
const libraryDraft = ref<Record<string, unknown>>({})
const savingLibrary = ref(false)
const assignIsolates = ref('')
const assignDatasets = ref('')
const assigning = ref(false)
const notice = ref('')
const pendingTaskId = ref('')
const loadGuard = useLatestRequest()
let unmounted = false
onBeforeUnmount(() => {
  unmounted = true
  loadGuard.invalidate()
})
const confirmState = ref<{ title: string; message: string; confirmLabel: string; run: () => Promise<void> } | null>(null)
const confirmBusy = ref(false)
function askConfirm(title: string, message: string, confirmLabel: string, run: () => Promise<void>) {
  confirmState.value = { title, message, confirmLabel, run }
}
function cancelConfirm() {
  if (confirmBusy.value) return
  confirmState.value = null
}
async function runConfirm() {
  const state = confirmState.value
  if (!state || confirmBusy.value) return
  confirmBusy.value = true
  try {
    await state.run()
    confirmState.value = null
  } catch (err) {
    error.value = err instanceof Error ? err.message : '操作失败'
    confirmState.value = null
  } finally {
    confirmBusy.value = false
  }
}

const { auth, hasPermission } = useAuth()
const canWrite = computed(() => hasPermission('record.write'))
const canPropose = computed(
  () =>
    auth.value?.mode === 'accounts' &&
    auth.value.role === 'user' &&
    hasPermission('import.submit'),
)
const isAdmin = computed(() => hasPermission('data.delete'))
const canEdit = computed(() => canWrite.value || canPropose.value)

const specimen = computed(() => data.value?.specimen ?? null)
const isolates = computed(() => data.value?.isolates ?? [])
const hasIsolates = computed(() => isolates.value.length > 0)
const sampleType = computed(() => {
  const meta = data.value?.metadata
  if (!meta || typeof meta !== 'object') return ''
  const record = meta as Record<string, unknown>
  return String(record.sample_type ?? record['样本类型'] ?? '')
})

function libraryMeta(lib: LibraryRow): string {
  const meta = lib.metadata
  if (!meta || typeof meta !== 'object') return '—'
  const entries = Object.entries(meta as Record<string, unknown>)
  return entries.length ? entries.map(([key, value]) => `${key}=${String(value)}`).join('；') : '—'
}

async function load() {
  if (unmounted) return
  const token = loadGuard.next()
  loading.value = true
  error.value = ''
  try {
    if (pendingTaskId.value) {
      try {
        const t = await api.getTask(pendingTaskId.value)
        if (unmounted || !loadGuard.isCurrent(token)) return
        if (['succeeded', 'failed', 'cancelled'].includes(t.state)) {
          pendingTaskId.value = ''
        }
      } catch {
        if (unmounted || !loadGuard.isCurrent(token)) return
        pendingTaskId.value = ''
      }
    }
    const detail = await api.getSpecimen(id)
    if (unmounted || !loadGuard.isCurrent(token)) return
    data.value = detail
  } catch (err) {
    if (!unmounted && loadGuard.isCurrent(token)) {
      error.value = err instanceof Error ? err.message : '加载样本详情失败'
    }
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) loading.value = false
  }
}

async function afterTask(result: WetlabWriteResult): Promise<boolean> {
  const waited = await waitForTask(result.task_id, { shouldCancel: () => unmounted })
  if (unmounted) return false
  if (waited.outcome === 'succeeded') {
    pendingTaskId.value = ''
    await load()
    return true
  }
  if (waited.outcome === 'pending') {
    pendingTaskId.value = waited.taskId
    notice.value = waited.reason
    return false
  }
  throw new Error(waited.reason)
}

function startMetadataEdit() {
  metadataDraft.value = { ...(data.value?.metadata ?? {}) }
  editingMeta.value = true
  notice.value = ''
}

async function saveMetadata() {
  savingMeta.value = true
  error.value = ''
  try {
    if (canWrite.value) {
      if (!(await afterTask(await api.saveSpecimenMetadata(id, metadataDraft.value, true)))) {
        return
      }
      notice.value = '样本湿实验信息已保存'
    } else {
      await api.proposeWetlab({
        kind: 'specimen_metadata',
        specimen_id: id,
        data: metadataDraft.value,
        replace: true,
      })
      notice.value = '已提交样本信息修改提案，等待审核'
    }
    editingMeta.value = false
  } catch (err) {
    error.value = err instanceof Error ? err.message : '保存样本元数据失败'
  } finally {
    savingMeta.value = false
  }
}

function deleteMetadata() {
  if (savingMeta.value || pendingTaskId.value) return
  askConfirm(
    '删除样本湿实验元数据？',
    '删除该样本的全部湿实验元数据？样本实体、菌株与测序数据不会删除。',
    '删除全部',
    performDeleteMetadata,
  )
}

async function performDeleteMetadata() {
  savingMeta.value = true
  error.value = ''
  try {
    if (canWrite.value) {
      if (!(await afterTask(await api.deleteSpecimenMetadata(id)))) return
      notice.value = '样本湿实验信息已删除'
    } else {
      await api.proposeWetlab({
        kind: 'specimen_metadata_delete',
        specimen_id: id,
      })
      notice.value = '已提交删除提案，等待审核'
    }
    editingMeta.value = false
  } catch (err) {
    error.value = err instanceof Error ? err.message : '删除样本元数据失败'
  } finally {
    savingMeta.value = false
  }
}

function openNewLab() {
  labEditing.value = null
  labOpen.value = true
}

function editLab(lab: LabResultRow) {
  labEditing.value = lab
  labOpen.value = true
}

async function labSaved() {
  labOpen.value = false
  labEditing.value = null
  notice.value = canWrite.value
    ? '化验结果已保存'
    : '已提交化验结果修改提案，等待审核'
  await load()
}

function removeLab(lab: LabResultRow) {
  askConfirm(
    '删除化验结果？',
    `删除化验结果 ${lab.category} / ${lab.test_name}？`,
    '删除',
    () => performRemoveLab(lab),
  )
}

async function performRemoveLab(lab: LabResultRow) {
  error.value = ''
  try {
    if (canWrite.value) {
      if (!(await afterTask(await api.deleteLabResult(lab.id)))) return
      notice.value = '化验结果已删除'
    } else {
      await api.proposeWetlab({ kind: 'lab_result_delete', result_id: lab.id })
      notice.value = '已提交化验结果删除提案，等待审核'
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : '删除化验结果失败'
  }
}

function editLibrary(lib: LibraryRow) {
  libraryEditing.value = lib.library_id
  libraryDraft.value = { ...(lib.metadata ?? {}) }
  notice.value = ''
}

async function saveLibrary() {
  savingLibrary.value = true
  error.value = ''
  try {
    if (canWrite.value) {
      const ok = await afterTask(
        await api.saveLibraryMetadata(libraryEditing.value, libraryDraft.value, true),
      )
      if (!ok) return
      notice.value = '测序数据元数据已保存'
    } else {
      await api.proposeWetlab({
        kind: 'library_metadata',
        library_id: libraryEditing.value,
        data: libraryDraft.value,
        replace: true,
      })
      notice.value = '已提交测序元数据修改提案，等待审核'
    }
    libraryEditing.value = ''
  } catch (err) {
    error.value = err instanceof Error ? err.message : '保存测序数据元数据失败'
  } finally {
    savingLibrary.value = false
  }
}

function deleteLibrary(lib: LibraryRow) {
  askConfirm(
    '删除测序数据元数据？',
    `删除测序数据 ${lib.library_id} 的附加元数据？（不影响测序文件与结果）`,
    '删除',
    () => performDeleteLibrary(lib),
  )
}

async function performDeleteLibrary(lib: LibraryRow) {
  error.value = ''
  try {
    if (canWrite.value) {
      if (!(await afterTask(await api.deleteLibraryMetadata(lib.library_id)))) return
      notice.value = '测序数据元数据已删除'
    } else {
      await api.proposeWetlab({
        kind: 'library_metadata_delete',
        library_id: lib.library_id,
      })
      notice.value = '已提交测序元数据删除提案，等待审核'
    }
    if (libraryEditing.value === lib.library_id) libraryEditing.value = ''
  } catch (err) {
    error.value = err instanceof Error ? err.message : '删除测序数据元数据失败'
  }
}

function splitIds(raw: string): string[] {
  return raw.split(/[\s,，]+/).map((item) => item.trim()).filter(Boolean)
}

async function assign() {
  const isolates = splitIds(assignIsolates.value)
  const datasets = splitIds(assignDatasets.value)
  if (!isolates.length && !datasets.length) return
  assigning.value = true
  error.value = ''
  notice.value = ''
  try {
    const result = await api.assignSpecimenTask(id, isolates, datasets)
    if (!(await afterTask(result))) return
    notice.value = '关联记录任务已完成'
    assignIsolates.value = ''
    assignDatasets.value = ''
  } catch (err) {
    error.value = err instanceof Error ? err.message : '关联失败'
  } finally {
    assigning.value = false
  }
}

function remove(force: boolean) {
  const message = force
    ? `将解除该样本下 ${isolates.value.length} 个菌株的关联（不删除菌株、测序数据或分析结果），然后删除样本。确定继续？`
    : `删除样本 ${id}？此操作不可撤销。`
  askConfirm('删除样本？', message, force ? '解除关联并删除' : '删除样本', async () => {
    deleting.value = true
    error.value = ''
    try {
      await api.deleteSpecimen(id, force)
      if (unmounted) return
      await router.push('/specimens')
    } catch (err) {
      if (!unmounted) error.value = err instanceof Error ? err.message : '删除样本失败'
    } finally {
      if (!unmounted) deleting.value = false
    }
  })
}

onMounted(async () => {
  breadcrumbs.set([
    { label: '样本', to: '/specimens' },
    { label: id },
  ])
  await load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="masthead-back">
          <RouterLink to="/specimens" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回样本
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="test-tube" :size="14" /></span>
          证据链
        </div>
        <h1 class="pagehead__title">{{ id }}</h1>
        <div class="masthead-meta">
          <LongId :value="id" :head="16" :tail="8" label="样本编号" />
          <span v-if="specimen" class="badge" :class="hasIsolates ? 'badge--confirmed' : 'badge--pending'">
            <span class="badge__dot" />
            {{ isolates.length }} 株菌株
          </span>
          <span v-if="sampleType" class="masthead-meta__note">{{ sampleType }}</span>
        </div>
        <p class="pagehead__sub">样本下图菌株及其测序数据；结果仍按测序数据/运行隔离。</p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="specimen && !loading && isAdmin"
          class="btn btn--danger"
          type="button"
          :disabled="deleting"
          :title="
            hasIsolates
              ? '先解除菌株关联（不删菌株/数据）再删除样本'
              : '删除这个空样本'
          "
          @click="remove(hasIsolates)"
        >
          <span v-if="deleting" class="spinner" />
          <Icon v-else name="trash" />
          {{ hasIsolates ? '解除关联并删除' : '删除样本' }}
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="notice" class="card card--pad info-callout notice-banner" role="status">
      <span>{{ notice }}</span>
      <RouterLink v-if="pendingTaskId" class="link-cell" :to="`/tasks/${pendingTaskId}`">
        查看任务
      </RouterLink>
    </div>
    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 220px" /></div>

    <template v-else-if="specimen">
      <div class="article-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="circle-dot" /> 菌株</h2>
              <span class="card__hint">{{ isolates.length }} 株</span>
            </div>
            <div v-if="isolates.length" class="card__body">
              <div v-for="isolate in isolates" :key="isolate.isolate_id" class="isolate-block">
                <div class="detail-head isolate-block__head">
                  <RouterLink class="link-cell" :to="`/isolates/${isolate.isolate_id}`">
                    <code class="detail-id">{{ isolate.isolate_id }}</code>
                  </RouterLink>
                  <span v-if="isolate.lineage_id" class="card__hint">
                    谱系 {{ isolate.lineage_id }}<template v-if="isolate.passage != null"> · 第 {{ isolate.passage }} 代</template>
                  </span>
                </div>
                <div v-if="isolate.libraries?.length" class="table-wrap">
                  <table class="table">
                    <thead>
                      <tr><th scope="col">测序数据</th><th scope="col">平台</th><th scope="col">操作</th></tr>
                    </thead>
                    <tbody>
                      <tr v-for="lib in isolate.libraries" :key="lib.library_id">
                        <td data-label="测序数据"><code>{{ lib.library_id }}</code></td>
                        <td data-label="平台">{{ lib.platform || '—' }}</td>
                        <td data-label="操作">
                          <RouterLink class="btn btn--ghost btn--sm" :to="`/samples/${lib.library_id}`"><Icon name="chart" :size="14" />
                            查看结果
                          </RouterLink>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <p v-else class="muted">该菌株还没有登记测序数据。</p>
              </div>
            </div>
            <EmptyState v-else title="该样本还没有关联菌株" hint="样本级测序（mNGS/tNGS）将在后续版本接入。" />
          </section>

          <section v-if="data?.libraries?.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="activity" /> 样本级测序数据</h2>
              <span class="card__hint">{{ data.libraries.length }} 份（mNGS/tNGS）</span>
            </div>
            <div class="card__body">
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr><th scope="col">测序数据</th><th scope="col">平台</th><th scope="col">元数据</th><th scope="col">操作</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="lib in data.libraries" :key="lib.library_id">
                      <td data-label="测序数据"><code>{{ lib.library_id }}</code></td>
                      <td data-label="平台">{{ lib.platform || '—' }}</td>
                      <td data-label="元数据" class="muted">{{ libraryMeta(lib) }}</td>
                      <td data-label="操作">
                        <div class="inline-actions">
                          <RouterLink class="btn btn--ghost btn--sm" :to="`/samples/${lib.library_id}`"><Icon name="eye" :size="14" />
                            查看
                          </RouterLink>
                          <button
                            v-if="canEdit"
                            class="btn btn--ghost btn--sm"
                            type="button"
                            @click="editLibrary(lib)"
                          ><Icon name="edit" :size="13" />
                            编辑元数据
                          </button>
                          <button
                            v-if="canEdit"
                            class="btn btn--danger btn--sm"
                            type="button"
                            @click="deleteLibrary(lib)"
                          ><Icon name="trash" :size="13" />
                            删除元数据
                          </button>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <form
                v-if="canEdit && libraryEditing"
                class="form subform"
                @submit.prevent="saveLibrary"
              >
                <div class="subform__head">
                  <h3 class="card__title"><Icon name="edit" /> 编辑 {{ libraryEditing }} 的测序元数据</h3>
                  <button class="btn btn--ghost btn--sm" type="button" @click="libraryEditing = ''"><Icon name="x" :size="13" />
                    关闭
                  </button>
                </div>
                <KeyValueEditor :key="libraryEditing" v-model="libraryDraft" :disabled="savingLibrary" />
                <div class="form__actions">
                  <button class="btn btn--primary" type="submit" :disabled="savingLibrary || !!pendingTaskId">
                    <span v-if="savingLibrary" class="spinner" />
                    <Icon v-else name="check" />
                    保存测序元数据
                  </button>
                </div>
              </form>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="check-circle" /> 样本级化验结果</h2>
              <div class="inline-actions">
                <span class="card__hint">{{ data?.lab_results?.length ?? 0 }} 条</span>
                <button
                  v-if="canEdit && !labOpen"
                  class="btn btn--ghost btn--sm"
                  type="button"
                  @click="openNewLab"
                >
                  <Icon name="plus" />
                  新增
                </button>
              </div>
            </div>
            <div v-if="data?.lab_results?.length" class="card__body">
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr>
                      <th scope="col">类别</th>
                      <th scope="col">项目</th>
                      <th scope="col">结果</th>
                      <th scope="col">单位</th>
                      <th scope="col">判读</th>
                      <th scope="col">日期</th>
                      <th v-if="canEdit" scope="col">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="lab in data.lab_results" :key="lab.id">
                      <td data-label="类别">{{ lab.category }}</td>
                      <td data-label="项目">{{ lab.test_name }}</td>
                      <td data-label="结果" class="mono">{{ lab.result }}</td>
                      <td data-label="单位">{{ lab.unit || '—' }}</td>
                      <td data-label="判读">{{ lab.interpretation || '—' }}</td>
                      <td data-label="日期">{{ lab.tested_date || '—' }}</td>
                      <td v-if="canEdit" data-label="操作">
                        <div class="inline-actions">
                          <button class="btn btn--ghost btn--sm" type="button" @click="editLab(lab)"><Icon name="edit" :size="13" />
                            编辑
                          </button>
                          <button class="btn btn--danger btn--sm" type="button" @click="removeLab(lab)"><Icon name="trash" :size="13" />
                            删除
                          </button>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div v-else class="card__body">
              <p class="muted">尚未录入样本级化验结果（如 mNGS 耐药基因）。</p>
            </div>
            <div v-if="labOpen && canEdit" class="card__body editor-pane">
              <LabResultEditor
                :key="labEditing?.id ?? 'new'"
                subject-type="specimen"
                :subject-id="id"
                :initial="labEditing"
                :proposal="!canWrite"
                @saved="labSaved"
                @cancel="labOpen = false; labEditing = null"
              />
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="clipboard-list" /> 样本湿实验信息</h2>
              <div class="inline-actions">
                <span class="card__hint">患者/采样/来源</span>
                <button
                  v-if="canEdit && !editingMeta"
                  class="btn btn--ghost btn--sm"
                  type="button"
                  @click="startMetadataEdit"
                >
                  <Icon name="plus" />
                  编辑
                </button>
              </div>
            </div>
            <div v-if="editingMeta && canEdit" class="card__body">
              <form class="form" @submit.prevent="saveMetadata">
                <KeyValueEditor v-model="metadataDraft" :disabled="savingMeta" />
                <p class="card__hint">保存会全量替换该样本的湿实验字段；删除字段即清空。</p>
                <div class="form__actions">
                  <button class="btn btn--primary" type="submit" :disabled="savingMeta || !!pendingTaskId">
                    <span v-if="savingMeta" class="spinner" />
                    <Icon v-else name="check" />
                    保存
                  </button>
                  <button
                    class="btn btn--ghost"
                    type="button"
                    :disabled="savingMeta"
                    @click="editingMeta = false"
                  ><Icon name="x" />
                    取消
                  </button>
                  <button
                    class="btn btn--danger"
                    type="button"
                    :disabled="savingMeta"
                    @click="deleteMetadata"
                  ><Icon name="trash" />
                    删除全部
                  </button>
                </div>
              </form>
            </div>
            <div v-else-if="data?.metadata && Object.keys(data.metadata).length" class="card__body">
              <dl class="statuslist">
                <div v-for="(value, key) in data.metadata" :key="key" class="statuslist__row">
                  <dt>{{ key }}</dt>
                  <dd class="mono">{{ typeof value === 'object' ? JSON.stringify(value) : value }}</dd>
                </div>
              </dl>
            </div>
            <div v-else class="card__body">
              <p class="muted">尚未录入该样本的湿实验信息。</p>
              <p class="card__hint">
                可在此页直接编辑，或从 XLSX/CSV/TSV 批量导入：
                <code>bacmap record import &lt;文件&gt;</code>。
              </p>
            </div>
          </section>
        </div>

        <aside class="article-aside" aria-label="样本元数据与关联">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="test-tube" /> 样本信息</h2>
              <span class="card__hint">不可变编号</span>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row"><dt>样本编号</dt><dd class="mono">{{ specimen.specimen_id }}</dd></div>
                <div class="statuslist__row"><dt>样本来源</dt><dd>{{ specimen.origin || '—' }}</dd></div>
                <div class="statuslist__row"><dt>类型</dt><dd>{{ sampleType || '—' }}</dd></div>
                <div class="statuslist__row"><dt>菌株数</dt><dd class="mono">{{ isolates.length }}</dd></div>
                <div v-if="specimen.note" class="statuslist__row"><dt>备注</dt><dd class="muted">{{ specimen.note }}</dd></div>
              </dl>
            </div>
          </section>

          <section v-if="canWrite" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="activity" /> 关联菌株 / 测序数据</h2>
              <span class="card__hint">关联到样本 {{ id }}</span>
            </div>
            <form class="card__body form" @submit.prevent="assign">
              <div class="field">
                <label class="field__label">菌株 ID</label>
                <input v-model="assignIsolates" class="input" placeholder="ISO-1, ISO-2" />
              </div>
              <div class="field">
                <label class="field__label">测序数据 ID</label>
                <input v-model="assignDatasets" class="input" placeholder="LIB-1, LIB-2" />
              </div>
              <p class="card__hint">多个 ID 用空格或逗号分隔；已关联到其他样本的数据不会被静默改写。</p>
              <div class="form__actions">
                <button
                  class="btn btn--primary"
                  type="submit"
                  :disabled="assigning || !!pendingTaskId || (!assignIsolates.trim() && !assignDatasets.trim())"
                >
                  <span v-if="assigning" class="spinner" />
                  <Icon v-else name="plus" />
                  关联
                </button>
              </div>
            </form>
          </section>

          <section v-if="isolates.length || data?.libraries?.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="link" /> 证据链索引</h2>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div v-if="isolates.length" class="statuslist__row">
                  <dt>关联菌株</dt>
                  <dd class="aside-links">
                    <RouterLink
                      v-for="iso in isolates"
                      :key="iso.isolate_id"
                      class="link-cell"
                      :to="`/isolates/${iso.isolate_id}`"
                    >
                      {{ iso.isolate_id }}
                    </RouterLink>
                  </dd>
                </div>
                <div v-if="data?.libraries?.length" class="statuslist__row">
                  <dt>样本级测序</dt>
                  <dd class="aside-links">
                    <RouterLink
                      v-for="lib in data.libraries"
                      :key="lib.library_id"
                      class="link-cell"
                      :to="`/samples/${lib.library_id}`"
                    >
                      {{ lib.library_id }}
                    </RouterLink>
                  </dd>
                </div>
              </dl>
            </div>
          </section>
        </aside>
      </div>
    </template>

    <ConfirmDialog
      :open="!!confirmState"
      :title="confirmState?.title || ''"
      :message="confirmState?.message || ''"
      :confirm-label="confirmState?.confirmLabel || '确定'"
      danger
      :busy="confirmBusy"
      @confirm="runConfirm"
      @cancel="cancelConfirm"
    />
  </div>
</template>

<style scoped>
.masthead-back {
  margin-bottom: 12px;
}

.masthead-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  margin-top: 10px;
}

.masthead-meta__note {
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.notice-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 18px;
  color: var(--text-1);
  font-size: var(--fs-sm);
}

.isolate-block {
  display: grid;
  gap: 12px;
}

.isolate-block + .isolate-block {
  margin-top: 18px;
  padding-top: 18px;
  border-top: 1px solid var(--border-subtle);
}

.isolate-block__head {
  margin-bottom: 0;
}

.subform {
  margin-top: 18px;
  padding-top: 16px;
  border-top: 1px solid var(--border-subtle);
}

.subform__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.editor-pane {
  padding-top: 0;
}

.aside-links {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 10px;
}
</style>
