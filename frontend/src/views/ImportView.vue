<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import Pager from '../components/Pager.vue'
import SortableTh from '../components/SortableTh.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import type { ImportJob, MappingAdvice } from '../types'
import { fmtBytes, shortId } from '../lib/format'

type SortKey =
  | 'filename'
  | 'status'
  | 'created_by'
  | 'created_at'
  | 'updated_at'
  | 'reviewed_at'
const { sort, order, changeSort } = useTableSort<SortKey>(
  'bacmap-imports-sort',
  'created_at',
  'desc',
)

const jobs = ref<ImportJob[]>([])
const listGuard = useLatestRequest()
const loading = ref(true)
const uploading = ref(false)
const error = ref('')
const message = ref('')
const file = ref<File | null>(null)
const fileInputRef = ref<HTMLInputElement | null>(null)
const dragOver = ref(false)
let unmounted = false

// 模板：带示例行的 CSV（UTF-8 BOM，Excel 直接可读）。用户按示例改编号即可。
function csvCell(value: string): string {
  return /[",\n\r]/.test(value) ? `"${value.replace(/"/g, '""')}"` : value
}
function csvHref(rows: string[][]): string {
  const text = `\ufeff${rows.map((row) => row.map(csvCell).join(',')).join('\r\n')}`
  return `data:text/csv;charset=utf-8,${encodeURIComponent(text)}`
}
const SPECIMEN_TEMPLATE = [
  ['样本编号', '样本类型', '样本来源', '患者姓名', '患者年龄', '患者性别', '采集日期', '备注'],
  ['A03-SN-001', '粪便', '病人', '张三', '45', '女', '2026-10-01', '示例行：改成真实样本编号'],
  ['A03-SN-002', '血清', '健康人', '李四', '30', '男', '2026-10-02', '示例行：不需要可删除'],
]
const ISOLATE_TEMPLATE = [
  ['菌株编号', '分离日期', '省份', '城市', '区县', '机构', '样本来源', '样本类型', '患者姓名', '患者年龄', '患者性别', '送检单位', '采集日期', '备注'],
  ['26VPA0001', '2026-10-12', '广东', '深圳', '南山区', '市CDC', '病人', '粪便', '王五', '50', '男', '深圳市疾控中心', '2026-10-10', '示例行：改成真实菌株编号'],
  ['26VPA0002', '2026-10-13', '广东', '广州', '天河区', '省CDC', '食品', '食品', '赵六', '', '', '广东省疾控中心', '2026-10-11', '示例行：不需要可删除'],
]
const specimenTemplateHref = csvHref(SPECIMEN_TEMPLATE)
const isolateTemplateHref = csvHref(ISOLATE_TEMPLATE)

const MAX_UPLOAD_BYTES = 20 * 1024 * 1024

function acceptFile(next: File | null | undefined) {
  if (!next) return
  if (next.size > MAX_UPLOAD_BYTES) {
    error.value = `文件过大（${fmtBytes(next.size)}），上限 20 MB`
    return
  }
  error.value = ''
  file.value = next
}

function onPick(event: Event) {
  acceptFile((event.target as HTMLInputElement).files?.[0])
}

function onDrop(event: DragEvent) {
  dragOver.value = false
  acceptFile(event.dataTransfer?.files?.[0])
}

function clearFile() {
  file.value = null
  if (fileInputRef.value) fileInputRef.value.value = ''
}
const specimenSheet = ref('')
const isolateSheet = ref('')
const librarySheet = ref('')
const labSheet = ref('')
const labSubject = ref('auto')
const filter = ref('')
const offset = ref(0)
const limit = ref(25)
const total = ref(0)
const { auth, fullAccess, hasPermission } = useAuth()
const canSubmit = computed(() => hasPermission('import.submit'))
const isReviewer = computed(() => hasPermission('import.review'))
const isAdmin = computed(() => hasPermission('user.manage'))
const currentActor = computed(() => auth.value?.username || (fullAccess.value ? 'web' : ''))
const preview = ref<{ job: ImportJob; rows: Array<Record<string, unknown>> } | null>(null)
const advice = ref<MappingAdvice | null>(null)
const advising = ref(false)
let previewRequestSeq = 0
let adviceRequestSeq = 0

type ImportActionKind = 'approve' | 'reject' | 'withdraw'
const pendingAction = ref<{
  kind: ImportActionKind
  job: ImportJob
  force?: boolean
} | null>(null)
const actionReason = ref('')
const actionError = ref('')
const jobBusy = ref<Record<string, string>>({})

const actionTitle = computed(() => {
  const action = pendingAction.value
  if (!action) return ''
  if (action.kind === 'approve') return '确认通过并写入？'
  if (action.kind === 'reject') return '确认拒绝该导入提案？'
  return '确认撤回该导入提案？'
})
const actionMessage = computed(() => {
  const action = pendingAction.value
  if (!action) return ''
  if (action.kind === 'approve') {
    return `审核通过 ${action.job.filename} 后，服务端会提交写入任务并把湿实验数据写入业务表。`
  }
  if (action.kind === 'reject') {
    return `拒绝 ${action.job.filename} 后该提案进入终态，不会写入数据。`
  }
  return `撤回 ${action.job.filename} 后提案不再等待审核。`
})
const actionConfirmLabel = computed(() => {
  const action = pendingAction.value
  if (!action) return '确定'
  return action.kind === 'approve' ? '通过并写入' : action.kind === 'reject' ? '确认拒绝' : '确认撤回'
})
const actionBusy = computed(
  () => !!pendingAction.value && Boolean(jobBusy.value[pendingAction.value.job.job_id]),
)

function canWithdraw(job: ImportJob): boolean {
  return (
    job.status === 'pending_review' &&
    canSubmit.value &&
    Boolean(currentActor.value) &&
    job.created_by === currentActor.value
  )
}

function requestAction(kind: ImportActionKind, job: ImportJob) {
  if (jobBusy.value[job.job_id]) return
  if ((kind === 'approve' || kind === 'reject') && !isReviewer.value) return
  if (kind === 'withdraw' && !canWithdraw(job)) return
  error.value = ''
  actionError.value = ''
  actionReason.value = ''
  if (kind === 'approve') {
    const self = Boolean(currentActor.value) && currentActor.value === job.created_by
    const force = self && isAdmin.value
    if (self && !force) {
      error.value = '提交人不能审核自己的导入；请由其他 analyst/admin 审核。'
      return
    }
    pendingAction.value = { kind, job, force }
    return
  }
  pendingAction.value = { kind, job }
}

function closeAction() {
  if (actionBusy.value) return
  pendingAction.value = null
  actionReason.value = ''
  actionError.value = ''
}

const statusLabel: Record<string, string> = {
  pending_review: '待审核',
  submitted: '已提交',
  rejected: '已拒绝',
  withdrawn: '已撤回',
  expired: '已过期',
}
const statusClass: Record<string, string> = {
  pending_review: 'badge--awaiting_approval',
  submitted: 'badge--succeeded',
  rejected: 'badge--failed',
  withdrawn: 'badge--cancelled',
  expired: 'badge--cancelled',
}

async function load() {
  const token = listGuard.next()
  loading.value = true
  error.value = ''
  try {
    const page = await api.listImports(
      offset.value,
      limit.value,
      filter.value,
      '',
      sort.value,
      order.value,
    )
    if (unmounted || !listGuard.isCurrent(token)) return
    jobs.value = page.items
    total.value = page.total
  } catch (err) {
    if (unmounted || !listGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载导入提案失败'
  } finally {
    if (!unmounted && listGuard.isCurrent(token)) loading.value = false
  }
}

async function upload() {
  if (!canSubmit.value || !file.value || uploading.value) return
  uploading.value = true
  error.value = ''
  message.value = ''
  try {
    const job = await api.uploadImport(file.value, {
      specimen_sheet: specimenSheet.value.trim(),
      isolate_sheet: isolateSheet.value.trim(),
      library_sheet: librarySheet.value.trim(),
      lab_sheet: labSheet.value.trim(),
      lab_subject: labSubject.value,
    })
    if (unmounted) return
    message.value = `已上传 ${job.filename}，等待审核（${job.job_id}）`
    clearFile()
    offset.value = 0
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '上传失败'
  } finally {
    if (!unmounted) uploading.value = false
  }
}

async function confirmAction() {
  const action = pendingAction.value
  if (!action) return
  const job = action.job
  if (jobBusy.value[job.job_id]) return
  if ((action.kind === 'approve' || action.kind === 'reject') && !isReviewer.value) return
  if (action.kind === 'withdraw' && !canWithdraw(job)) return
  actionError.value = ''
  jobBusy.value = { ...jobBusy.value, [job.job_id]: action.kind }
  try {
    if (action.kind === 'approve') {
      const updated = await api.approveImport(job.job_id, action.force === true)
      if (unmounted) return
      message.value = `已通过并提交任务 ${updated.task_id}`
    } else if (action.kind === 'reject') {
      await api.rejectImport(job.job_id, actionReason.value.trim())
      if (unmounted) return
      message.value = '已拒绝该导入'
    } else {
      await api.withdrawImport(job.job_id)
      if (unmounted) return
      message.value = '已撤回该导入'
    }
    pendingAction.value = null
    actionReason.value = ''
    if (preview.value?.job.job_id === job.job_id) closePreview()
    await load()
  } catch (err) {
    if (!unmounted) actionError.value = err instanceof Error ? err.message : '审核操作失败'
  } finally {
    if (!unmounted) {
      const next = { ...jobBusy.value }
      delete next[job.job_id]
      jobBusy.value = next
    }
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

async function openPreview(job: ImportJob) {
  const seq = ++previewRequestSeq
  adviceRequestSeq += 1
  advice.value = null
  preview.value = null
  advising.value = false
  error.value = ''
  try {
    const data = await api.previewImport(job.job_id, 20)
    if (unmounted || seq !== previewRequestSeq) return
    preview.value = { job, rows: data.rows }
  } catch (err) {
    if (unmounted || seq !== previewRequestSeq) return
    error.value = err instanceof Error ? err.message : '预览失败'
  }
}

async function requestAdvice() {
  if (!preview.value || advising.value) return
  const jobId = preview.value.job.job_id
  const seq = ++adviceRequestSeq
  advising.value = true
  error.value = ''
  try {
    const result = await api.adviseImport(jobId)
    if (unmounted || seq !== adviceRequestSeq || preview.value?.job.job_id !== jobId) return
    advice.value = result
  } catch (err) {
    if (unmounted || seq !== adviceRequestSeq || preview.value?.job.job_id !== jobId) return
    error.value = err instanceof Error ? err.message : 'AI 映射建议不可用'
  } finally {
    if (!unmounted && seq === adviceRequestSeq) advising.value = false
  }
}

function closePreview() {
  previewRequestSeq += 1
  adviceRequestSeq += 1
  preview.value = null
  advice.value = null
  advising.value = false
}

function summaryLine(job: ImportJob): string {
  const s = job.summary ?? {}
  if (job.kind === 'edit') {
    const targetType = job.target_type || s.target_type || ''
    const targetId = job.target_id || s.target_id || ''
    return `${s.operation ?? '修改'} · ${targetType} ${targetId}`.trim()
  }
  return [
    `菌株 ${s.isolate_rows ?? 0}`,
    `样本 ${s.specimen_rows ?? 0}`,
    `测序 ${s.library_rows ?? 0}`,
    `化验 ${s.lab_rows ?? 0}`,
  ].join(' · ')
}

function kindLabel(job: ImportJob): string {
  return job.kind === 'edit' ? '修改提案' : '文件导入'
}

watch([sort, order], () => {
  offset.value = 0
  void load()
})

onMounted(() => void load())
onBeforeUnmount(() => {
  unmounted = true
  listGuard.invalidate()
  previewRequestSeq += 1
  adviceRequestSeq += 1
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="upload" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">数据导入</h1>
        <p class="pagehead__sub">
          上传 XLSX/CSV/TSV 生成导入提案；用户只能看自己的提案，analyst/admin 审核后才会写入。
        </p>
      </div>
      <div class="pagehead__actions">
        <a class="btn btn--ghost" :href="specimenTemplateHref" download="specimen_import_template.csv">
          <Icon name="download" />
          样本模板
        </a>
        <a class="btn btn--ghost" :href="isolateTemplateHref" download="isolate_import_template.csv">
          <Icon name="download" />
          菌株模板
        </a>
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="message" class="form-success" style="margin-bottom: 16px" role="status">{{ message }}</div>

    <section v-if="canSubmit" class="card" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="upload" /> 上传文件</h2>
        <span class="card__hint">上传只生成 pending_review 提案，不写业务数据</span>
      </div>
      <form class="card__body form" @submit.prevent="upload">
        <div class="field">
          <label class="field__label" for="import-file">文件</label>
          <label
            class="dropzone"
            :class="{ 'dropzone--over': dragOver, 'dropzone--filled': !!file }"
            @dragover.prevent="dragOver = true"
            @dragleave.prevent="dragOver = false"
            @drop.prevent="onDrop"
          >
            <input
              id="import-file"
              ref="fileInputRef"
              class="dropzone__input"
              type="file"
              accept=".xlsx,.xlsm,.csv,.tsv,.txt"
              @change="onPick"
            />
            <template v-if="file">
              <Icon name="file-text" :size="20" />
              <span class="dropzone__main mono">{{ file.name }}</span>
              <span class="dropzone__meta">{{ fmtBytes(file.size) }}</span>
              <button class="btn btn--ghost btn--sm" type="button" @click.prevent="clearFile">
                <Icon name="x" :size="13" />
                换一个
              </button>
            </template>
            <template v-else>
              <Icon name="upload" :size="20" />
              <span class="dropzone__main">拖入文件，或点击选择</span>
              <span class="dropzone__meta">XLSX / XLSM / CSV / TSV / TXT · ≤ 20 MB</span>
            </template>
          </label>
          <p class="field__hint">不建议上传含宏的 xlsm；上传只生成待审核提案，不写业务表。</p>
        </div>
        <div class="meta-grid">
          <div class="field">
            <label class="field__label" for="sheet-specimen">样本 sheet（可选）</label>
            <input id="sheet-specimen" v-model="specimenSheet" class="input" placeholder="自动识别" />
          </div>
          <div class="field">
            <label class="field__label" for="sheet-isolate">菌株 sheet（可选）</label>
            <input id="sheet-isolate" v-model="isolateSheet" class="input" placeholder="自动识别" />
          </div>
          <div class="field">
            <label class="field__label" for="sheet-library">测序数据 sheet（可选）</label>
            <input id="sheet-library" v-model="librarySheet" class="input" placeholder="自动识别" />
          </div>
          <div class="field">
            <label class="field__label" for="sheet-lab">化验 sheet（可选）</label>
            <input id="sheet-lab" v-model="labSheet" class="input" placeholder="自动识别" />
          </div>
          <div class="field">
            <label class="field__label" for="lab-subject">化验结果归属</label>
            <select id="lab-subject" v-model="labSubject" class="select">
              <option value="auto">自动</option>
              <option value="isolate">菌株</option>
              <option value="specimen">样本</option>
            </select>
          </div>
        </div>
        <div class="form__actions">
          <button class="btn btn--primary" type="submit" :disabled="uploading || !file">
            <span v-if="uploading" class="spinner" />
            <Icon v-else name="plus" />
            上传并生成提案
          </button>
        </div>
      </form>
    </section>

    <section class="card">
      <div class="filters filters--toolbar">
        <span class="card__hint">状态</span>
        <select
          v-model="filter"
          class="select import-status-select"
          aria-label="状态筛选"
          @change="offset = 0; load()"
        >
          <option value="">全部</option>
          <option value="pending_review">待审核</option>
          <option value="submitted">已提交</option>
          <option value="rejected">已拒绝</option>
          <option value="withdrawn">已撤回</option>
          <option value="expired">已过期</option>
        </select>
        <span class="filters__spacer" />
        <span class="card__hint">{{ total }} 个提案</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>

      <div v-else-if="jobs.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <SortableTh label="类型 / 文件" field="filename" :active="sort" :order="order" hint="上传文件名" @sort="changeSort('filename')" />
              <SortableTh label="状态" field="status" :active="sort" :order="order" @sort="changeSort('status')" />
              <th scope="col">内容</th>
              <SortableTh label="提交人" field="created_by" :active="sort" :order="order" @sort="changeSort('created_by')" />
              <SortableTh label="审核人" field="reviewed_at" :active="sort" :order="order" hint="按审核时间排序" @sort="changeSort('reviewed_at')" />
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="job in jobs" :key="job.job_id">
              <td data-label="类型 / 文件" class="import-file-cell">
                <div class="inline-actions" style="gap: 6px">
                  <span class="badge import-kind-badge">{{ kindLabel(job) }}</span>
                  <span class="mono cell-trunc" :title="job.filename">{{ job.filename }}</span>
                </div>
                <div class="muted mono text-2xs" style="margin-top: 2px">
                  {{ shortId(job.job_id, 16) }}
                </div>
                <div v-if="job.errors?.length" class="form-error" style="margin-top: 6px">
                  {{ job.errors.slice(0, 2).join('；') }}
                </div>
              </td>
              <td data-label="状态" data-card="badge">
                <span class="badge" :class="statusClass[job.status] ?? ''">{{ statusLabel[job.status] ?? job.status }}</span>
                <div v-if="job.task_id" style="margin-top: 6px">
                  <RouterLink class="link-cell" :to="`/tasks/${encodeURIComponent(job.task_id)}`">
                    {{ job.task_id.slice(0, 10) }}
                  </RouterLink>
                </div>
              </td>
              <td data-label="内容">{{ summaryLine(job) }}</td>
              <td data-label="提交人">{{ job.created_by }}</td>
              <td data-label="审核人">{{ job.reviewed_by || '—' }}</td>
              <td data-label="操作">
                <div class="inline-actions" style="flex-wrap: wrap; gap: 8px">
                  <button class="btn btn--ghost btn--sm" type="button" @click="openPreview(job)"><Icon name="eye" :size="13" />
                    预览
                  </button>
                  <template v-if="job.status === 'pending_review' && isReviewer">
                    <button
                      class="btn btn--primary btn--sm"
                      type="button"
                      :disabled="!!jobBusy[job.job_id]"
                      @click="requestAction('approve', job)"
                    >
                      <span v-if="jobBusy[job.job_id] === 'approve'" class="spinner" />
                      <Icon v-else name="check" :size="13" />
                      通过并写入
                    </button>
                    <button
                      class="btn btn--danger btn--sm"
                      type="button"
                      :disabled="!!jobBusy[job.job_id]"
                      @click="requestAction('reject', job)"
                    >
                      <Icon name="ban" :size="13" />
                      拒绝
                    </button>
                  </template>
                  <button
                    v-if="canWithdraw(job)"
                    class="btn btn--ghost btn--sm"
                    type="button"
                    :disabled="!!jobBusy[job.job_id]"
                    @click="requestAction('withdraw', job)"
                  ><span v-if="jobBusy[job.job_id] === 'withdraw'" class="spinner" />
                    <Icon v-else name="undo" :size="13" />
                    撤回
                  </button>
                  <span v-if="job.review_note" class="muted">{{ job.review_note }}</span>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <EmptyState
        v-else
        title="还没有导入提案"
        hint="上传 XLSX/CSV/TSV 后，这里显示待审核内容。下一步：在审核页批准或拒绝。"
        icon="file-text"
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

    <section v-if="preview" class="card" style="margin-top: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="eye" /> 预览：{{ preview.job.filename }}</h2>
        <div class="inline-actions">
          <button
            v-if="preview.job.status === 'pending_review' && preview.job.kind !== 'edit'"
            class="btn btn--ghost btn--sm"
            type="button"
            :disabled="advising"
            @click="requestAdvice"
          >
            <span v-if="advising" class="spinner" />
            <Icon v-else name="plus" />
            AI 映射建议
          </button>
          <button class="btn btn--ghost btn--sm" type="button" @click="closePreview"><Icon name="x" :size="13" />关闭</button>
        </div>
      </div>
      <div class="card__body import-preview-body">
        <p class="card__hint">仅显示前 20 行；D4 数据只在本地控制台可见。</p>
        <div v-if="advice" class="card__hint">
          端点 {{ advice.endpoint }}（{{ advice.location }}）· 载荷 {{ advice.data_class }} ·
          {{ advice.included_values ? '含截断样例值' : '仅列名与聚合统计' }}
        </div>
        <div v-if="advice?.warnings?.length" class="form-error">
          <div v-for="warning in advice.warnings" :key="warning">{{ warning }}</div>
        </div>
        <div v-if="advice?.columns?.length" class="table-wrap import-advice-table">
          <table class="table">
            <thead>
              <tr>
                <th scope="col">层级</th>
                <th scope="col">原列</th>
                <th scope="col">建议</th>
                <th scope="col">置信度</th>
                <th scope="col">理由</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="column in advice.columns" :key="`${column.layer}:${column.source_column}`">
                <td data-label="层级">{{ column.layer }}</td>
                <td data-label="原列" class="mono">{{ column.source_column }}</td>
                <td data-label="建议">
                  {{ column.action === 'map' ? column.suggested_field : column.action }}
                </td>
                <td data-label="置信度" class="mono">{{ column.confidence }}</td>
                <td data-label="理由">{{ column.reason }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="advice?.notes" class="card__hint">{{ advice.notes }}</p>
        <p v-if="advice" class="card__hint">AI 只给建议；写入仍由审核通过后的 record 任务执行。</p>
        <pre class="code-block" style="max-height: 420px; overflow: auto">{{ JSON.stringify(preview.rows, null, 2) }}</pre>
      </div>
    </section>

    <ConfirmDialog
      :open="!!pendingAction"
      :title="actionTitle"
      :message="actionMessage"
      :confirm-label="actionConfirmLabel"
      :danger="pendingAction?.kind !== 'approve'"
      :busy="actionBusy"
      :detail="actionError"
      :show-reason="pendingAction?.kind === 'reject'"
      v-model:reason="actionReason"
      reason-label="拒绝原因"
      reason-placeholder="可选：填写拒绝原因，会随审核记录留档"
      @confirm="confirmAction"
      @cancel="closeAction"
    />
  </div>
</template>

<style scoped>
.import-status-select {
  width: 164px;
  min-height: 32px;
  height: 32px;
  padding: 0 30px 0 10px;
  font-size: var(--fs-xs);
}

.import-kind-badge {
  border-color: var(--border);
  background: var(--surface-inset);
  color: var(--text-2);
}

.import-preview-body {
  display: grid;
  gap: 12px;
}

.import-advice-table {
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
}
</style>