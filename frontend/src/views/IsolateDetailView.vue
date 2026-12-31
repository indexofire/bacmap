<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useBreadcrumbs, type Crumb } from '../composables/useBreadcrumbs'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import KeyValueEditor from '../components/KeyValueEditor.vue'
import LabResultEditor from '../components/LabResultEditor.vue'
import { api } from '../api'
import { waitForTask } from '../lib/tasks'
import { displaySpecies } from '../lib/format'
import { METADATA_FIELDS, metadataLabel } from '../lib/metadata'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import type {
  IsolateDetail,
  LabResultRow,
  LibraryRow,
  WetlabWriteResult,
} from '../types'

const route = useRoute()
const router = useRouter()
const breadcrumbs = useBreadcrumbs()
const id = String(route.params.id)

const data = ref<IsolateDetail | null>(null)
const species = computed(() => String(data.value?.isolate?.species ?? ''))
const backTo = computed(() =>
  species.value ? `/isolates/species/${encodeURIComponent(species.value)}` : '/isolates',
)
const backLabel = computed(() => (species.value ? '返回物种' : '返回菌株'))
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

const isolate = computed(() => data.value?.isolate ?? null)
const specimen = computed(() => data.value?.specimen ?? null)
const libraries = computed(() => data.value?.libraries ?? [])

function libraryMeta(lib: LibraryRow): string {
  const meta = lib.metadata
  if (!meta || typeof meta !== 'object') return '—'
  const entries = Object.entries(meta as Record<string, unknown>)
  return entries.length ? entries.map(([key, value]) => `${key}=${String(value)}`).join('；') : '—'
}

function labExtra(lab: LabResultRow): string {
  const extra = lab.extra
  if (!extra || typeof extra !== 'object') return '—'
  const entries = Object.entries(extra as Record<string, unknown>)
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
    const detail = await api.getIsolate(id)
    if (unmounted || !loadGuard.isCurrent(token)) return
    data.value = detail
    const crumbs: Crumb[] = [{ label: '菌株', to: '/isolates' }]
    if (species.value) {
      crumbs.push({
        label: displaySpecies(species.value),
        to: `/isolates/species/${encodeURIComponent(species.value)}`,
      })
    }
    crumbs.push({ label: id })
    breadcrumbs.set(crumbs)
  } catch (err) {
    if (!unmounted && loadGuard.isCurrent(token)) {
      error.value = err instanceof Error ? err.message : '加载菌株详情失败'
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
      const sampleId = String(metadataDraft.value.sample_id ?? '')
      const ok = await afterTask(
        await api.saveIsolateMetadata(id, metadataDraft.value, sampleId, true),
      )
      if (!ok) return
      notice.value = '菌株湿实验元数据已保存'
    } else {
      const data = { ...metadataDraft.value }
      const sampleId = String(data.sample_id ?? '')
      await api.proposeWetlab({
        kind: 'metadata',
        strain_id: id,
        sample_id: sampleId,
        fields: Object.fromEntries(
          Object.entries(data).filter(
            ([key]) => METADATA_FIELDS.has(key) && key !== 'sample_id',
          ),
        ),
        extra: Object.fromEntries(
          Object.entries(data).filter(
            ([key]) =>
              !METADATA_FIELDS.has(key) &&
              !['sample_id', 'strain_id', 'extra', 'created_at', 'updated_at'].includes(key),
          ),
        ),
        replace: true,
      })
      notice.value = '已提交菌株元数据修改提案，等待审核'
    }
    editingMeta.value = false
  } catch (err) {
    error.value = err instanceof Error ? err.message : '保存菌株元数据失败'
  } finally {
    savingMeta.value = false
  }
}

function deleteMetadata() {
  if (savingMeta.value || pendingTaskId.value) return
  askConfirm(
    '删除菌株湿实验元数据？',
    '删除该菌株的全部湿实验元数据？菌株实体与测序数据不会删除。',
    '删除全部',
    performDeleteMetadata,
  )
}

async function performDeleteMetadata() {
  savingMeta.value = true
  error.value = ''
  try {
    if (canWrite.value) {
      if (!(await afterTask(await api.deleteIsolateMetadata(id)))) return
      notice.value = '菌株湿实验元数据已删除'
    } else {
      await api.proposeWetlab({ kind: 'metadata_delete', strain_id: id })
      notice.value = '已提交菌株元数据删除提案，等待审核'
    }
    editingMeta.value = false
  } catch (err) {
    error.value = err instanceof Error ? err.message : '删除菌株元数据失败'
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

function remove() {
  askConfirm(
    '删除菌株？',
    `删除菌株 ${id}？只有无测序数据/元数据/化验/GOM/运行记录的空菌株可以删除。`,
    '删除菌株',
    async () => {
      deleting.value = true
      error.value = ''
      try {
        await api.deleteIsolate(id)
        if (unmounted) return
        await router.push(backTo.value)
      } catch (err) {
        if (!unmounted) error.value = err instanceof Error ? err.message : '删除菌株失败'
      } finally {
        if (!unmounted) deleting.value = false
      }
    },
  )
}

onMounted(async () => {
  await load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="masthead-back">
          <RouterLink :to="backTo" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            {{ backLabel }}
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="circle-dot" :size="14" /></span>
          证据链
        </div>
        <h1 class="pagehead__title">{{ id }}</h1>
        <div class="masthead-meta">
          <LongId :value="id" :head="16" :tail="8" label="菌株 ID" />
          <span v-if="isolate" class="badge" :class="libraries.length ? 'badge--confirmed' : 'badge--pending'">
            <span class="badge__dot" />
            {{ libraries.length }} 份测序
          </span>
          <span v-if="species" class="masthead-meta__species">{{ displaySpecies(species) }}</span>
        </div>
        <p class="pagehead__sub">菌株实体、所属样本与其测序数据。</p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="isolate && isAdmin"
          class="btn btn--danger"
          type="button"
          :disabled="deleting"
          title="仅空菌株可删除"
          @click="remove"
        >
          <span v-if="deleting" class="spinner" />
          <Icon v-else name="trash" />
          删除菌株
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

    <template v-else-if="isolate">
      <div class="article-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="activity" /> 测序数据</h2>
              <span class="card__hint">{{ libraries.length }} 份</span>
            </div>
            <div v-if="libraries.length" class="card__body">
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr><th scope="col">测序数据</th><th scope="col">平台</th><th scope="col">元数据</th><th scope="col">操作</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="lib in libraries" :key="lib.library_id">
                      <td data-label="测序数据"><code>{{ lib.library_id }}</code></td>
                      <td data-label="平台">{{ lib.platform || '—' }}</td>
                      <td data-label="元数据" class="muted">{{ libraryMeta(lib) }}</td>
                      <td data-label="操作">
                        <div class="inline-actions">
                          <RouterLink class="btn btn--ghost btn--sm" :to="`/samples/${lib.library_id}`"><Icon name="chart" :size="14" />
                            查看结果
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
            <div v-else class="card__body"><p class="muted">该菌株还没有登记测序数据。</p></div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="check-circle" /> 化验结果</h2>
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
                      <th scope="col">方法</th>
                      <th scope="col">判读</th>
                      <th scope="col">标准</th>
                      <th scope="col">实验室</th>
                      <th scope="col">日期</th>
                      <th scope="col">其他</th>
                      <th scope="col">备注</th>
                      <th v-if="canEdit" scope="col">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="lab in data.lab_results" :key="lab.id">
                      <td data-label="类别">{{ lab.category }}</td>
                      <td data-label="项目">{{ lab.test_name }}</td>
                      <td data-label="结果" class="mono">{{ lab.result }}</td>
                      <td data-label="单位">{{ lab.unit || '—' }}</td>
                      <td data-label="方法">{{ lab.method || '—' }}</td>
                      <td data-label="判读">{{ lab.interpretation || '—' }}</td>
                      <td data-label="标准">{{ lab.standard || '—' }}</td>
                      <td data-label="实验室">{{ lab.lab || '—' }}</td>
                      <td data-label="日期">{{ lab.tested_date || '—' }}</td>
                      <td data-label="其他" class="muted">{{ labExtra(lab) }}</td>
                      <td data-label="备注" class="muted">{{ lab.notes || '—' }}</td>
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
              <p class="muted">尚未录入该菌株的化验/药敏结果。</p>
              <p class="card__hint">
                可在此页新增，或使用同一导入命令的 <code>lab</code>/<code>化验</code> 工作表。
              </p>
            </div>
            <div v-if="labOpen && canEdit" class="card__body editor-pane">
              <LabResultEditor
                :key="labEditing?.id ?? 'new'"
                subject-type="isolate"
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
              <h2 class="card__title"><Icon name="clipboard-list" /> 湿实验元数据</h2>
              <div class="inline-actions">
                <span class="card__hint">菌株级背景信息</span>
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
                <p class="card__hint">保存会全量替换该菌株的湿实验字段；删除字段即清空。</p>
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
            <div v-else-if="data?.metadata" class="card__body">
              <dl class="statuslist">
                <div
                  v-for="(value, key) in data.metadata"
                  :key="key"
                  class="statuslist__row"
                >
                  <dt>{{ metadataLabel(String(key)) }}</dt>
                  <dd class="mono">{{ typeof value === 'object' ? JSON.stringify(value) : value }}</dd>
                </div>
              </dl>
            </div>
            <div v-else class="card__body">
              <p class="muted">尚未录入该菌株的湿实验元数据。</p>
              <p class="card__hint">
                可在此页直接编辑，或从 XLSX/CSV/TSV 批量导入：
                <code>bacmap record import &lt;文件&gt;</code>。
              </p>
            </div>
          </section>
        </div>

        <aside class="article-aside" aria-label="菌株元数据与关联">
          <section class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="circle-dot" /> 菌株信息</h2></div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row"><dt>菌株</dt><dd class="mono">{{ isolate.isolate_id }}</dd></div>
                <div v-if="species" class="statuslist__row">
                  <dt>物种</dt>
                  <dd class="species-italic">{{ displaySpecies(species) }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>样本</dt>
                  <dd>
                    <RouterLink v-if="specimen" class="link-cell" :to="`/specimens/${specimen.specimen_id}`">
                      {{ specimen.specimen_id }}
                    </RouterLink>
                    <span v-else class="muted">未关联</span>
                  </dd>
                </div>
                <div class="statuslist__row"><dt>谱系</dt><dd>{{ isolate.lineage_id || '—' }}</dd></div>
                <div class="statuslist__row"><dt>传代</dt><dd class="mono">{{ isolate.passage ?? '—' }}</dd></div>
              </dl>
            </div>
          </section>

          <section v-if="specimen || species || libraries.length" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="link" /> 证据链索引</h2>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div v-if="specimen" class="statuslist__row">
                  <dt>所属样本</dt>
                  <dd>
                    <RouterLink class="link-cell" :to="`/specimens/${specimen.specimen_id}`">
                      {{ specimen.specimen_id }}
                    </RouterLink>
                  </dd>
                </div>
                <div v-if="species" class="statuslist__row">
                  <dt>同物种列表</dt>
                  <dd>
                    <RouterLink class="link-cell" :to="backTo">
                      {{ displaySpecies(species) }}
                    </RouterLink>
                  </dd>
                </div>
                <div v-if="libraries.length" class="statuslist__row">
                  <dt>分析结果</dt>
                  <dd class="aside-links">
                    <RouterLink
                      v-for="lib in libraries"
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

.masthead-meta__species {
  color: var(--text-2);
  font-family: var(--font-display);
  font-size: var(--fs-md);
  font-style: italic;
}

.species-italic {
  font-family: var(--font-display);
  font-style: italic;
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
