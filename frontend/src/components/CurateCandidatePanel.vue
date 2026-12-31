<script setup lang="ts">
/**
 * curate 候选清单面板（v1.10.101）：漏斗 KPI → 发布门结论 → 纳入 / 排除 / 代表运行。
 *
 * 同一组件服务两处：
 * - 任务抽屉的「预览」步骤（interactive）：排除项可内联补录缺失元数据并触发重新预览；
 *   代表运行有多个候选时可行内切换（emit update:scope）；
 * - 任务详情页（只读）：审批签名前看的就是这份冻结候选。
 * 元数据补录走既有的 /wetlab/isolates/{id}/metadata（record 任务，replace=false 合并），
 * 不新增写路径。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import Icon from './Icon.vue'
import { api } from '../api'
import { waitForTask } from '../lib/tasks'
import { METADATA_FIELD_LABELS, metadataFieldKind, validateMetadataValue } from '../lib/metadata'
import { useAuth } from '../composables/useAuth'
import { useToast } from '../composables/useToast'
import type {
  CurateCandidateView,
  CurateExcludedRow,
  CurateMissingField,
  WetlabWriteResult,
} from '../types'

const props = withDefaults(
  defineProps<{
    view: CurateCandidateView
    interactive?: boolean
    loading?: boolean
  }>(),
  { interactive: false, loading: false },
)
const emit = defineEmits<{
  'update:scope': [scope: Record<string, unknown>]
  refresh: []
}>()

const { hasPermission } = useAuth()
const toast = useToast()
const canEditMetadata = computed(() => hasPermission('record.write'))

type Tab = 'included' | 'excluded' | 'runs'
const tab = ref<Tab>(props.view.n_strains ? 'included' : 'excluded')
const reasonFilter = ref<'all' | 'metadata' | 'other'>('all')
const showAllExcluded = ref(false)
const EXCLUDED_PAGE = 40

const verdictTone = computed(() => {
  const verdict = props.view.gate.verdict
  if (verdict === 'pass' || verdict === 'approve') return 'succeeded'
  if (verdict === 'reject') return 'failed'
  return 'awaiting_approval'
})
const verdictLabel = computed(() => {
  switch (props.view.gate.verdict) {
    case 'pass':
    case 'approve':
      return '发布门通过'
    case 'reject':
      return '发布门拒绝'
    case 'needs_human_review':
      return '需人工复核'
    default:
      return props.view.gate.verdict || '未评估'
  }
})

const REASON_LABELS: Record<string, string> = {
  analysis_ok: '物种未判定或不受支持',
  qc_ok: 'QC 不合格',
  metadata_ok: '元数据不完整',
  malformed_summary: '结果摘要损坏',
  gom_object_missing: '结果未绑定运行记录',
  run_id_missing: '结果未绑定运行记录',
  missing_run_or_gom: '结果未绑定运行记录',
  result_binding_missing: '结果未绑定运行记录',
  representative_dataset_missing: '指定的代表数据集不存在或未通过检查',
  representative_isolate_missing: '指定的菌株实体不存在',
}
const REASON_TONE: Record<string, string> = {
  analysis_ok: 'failed',
  qc_ok: 'failed',
  metadata_ok: 'awaiting_approval',
  representative_dataset_missing: 'failed',
  representative_isolate_missing: 'failed',
}

function reasonParts(row: CurateExcludedRow): string[] {
  return row.reason.split(',').filter(Boolean)
}
function reasonLabel(reason: string): string {
  return REASON_LABELS[reason] ?? reason
}
function reasonTone(reason: string): string {
  return REASON_TONE[reason] ?? 'superseded'
}

const excludedRows = computed(() => {
  const rows = props.view.excluded
  if (reasonFilter.value === 'all') return rows
  return rows.filter((row) =>
    reasonFilter.value === 'metadata'
      ? reasonParts(row).includes('metadata_ok')
      : !reasonParts(row).includes('metadata_ok'),
  )
})
const visibleExcluded = computed(() =>
  showAllExcluded.value ? excludedRows.value : excludedRows.value.slice(0, EXCLUDED_PAGE),
)
const metadataExcludedCount = computed(
  () => props.view.excluded.filter((row) => reasonParts(row).includes('metadata_ok')).length,
)
const runnableIsolates = computed(() =>
  Object.entries(props.view.representative_runs).filter(([, run]) => run.alternatives.length > 0),
)

/* ---------- 内联补录元数据 ---------- */
const editing = ref<string | null>(null)
const draft = ref<Partial<Record<CurateMissingField, string>>>({})
const saving = ref(false)
const editError = ref('')
let unmounted = false

onBeforeUnmount(() => {
  unmounted = true
})

function excludedRowKey(row: CurateExcludedRow): string {
  return `${row.isolate_id}:${row.strain_id}`
}

watch(
  () => props.view,
  () => {
    if (!saving.value) {
      editing.value = null
      editError.value = ''
      draft.value = {}
    }
  },
)

function startEdit(row: CurateExcludedRow) {
  editing.value = excludedRowKey(row)
  editError.value = ''
  draft.value = {}
}

function cancelEdit() {
  if (saving.value) return
  editing.value = null
  editError.value = ''
}

function fieldKind(field: CurateMissingField): string {
  return metadataFieldKind(field) === 'date' ? 'date' : 'text'
}

async function saveEdit(row: CurateExcludedRow) {
  if (saving.value || !canEditMetadata.value) return
  const fields: Record<string, string> = {}
  for (const field of row.missing ?? []) {
    const value = String(draft.value[field] ?? '').trim()
    const problem = validateMetadataValue(field, value)
    if (problem) {
      editError.value = `${METADATA_FIELD_LABELS[field] ?? field}：${problem}`
      return
    }
    fields[field] = value
  }
  saving.value = true
  editError.value = ''
  try {
    const result: WetlabWriteResult = await api.saveIsolateMetadata(
      row.isolate_id,
      fields,
      '',
      false,
    )
    if (unmounted) return
    const waited = await waitForTask(result.task_id, {
      shouldCancel: () => unmounted,
    })
    if (unmounted) return
    if (waited.outcome !== 'succeeded') {
      editError.value = waited.reason || '元数据任务未成功'
      return
    }
    editing.value = null
    toast.ok(`${row.isolate_id} 元数据已保存，正在重新预览`)
    emit('refresh')
  } catch (err) {
    if (unmounted) return
    editError.value = err instanceof Error ? err.message : '保存元数据失败'
  } finally {
    if (!unmounted) saving.value = false
  }
}

/* ---------- 代表运行切换 ---------- */
function switchRepresentative(isolate: string, dataset: string) {
  if (!props.interactive || props.loading) return
  const current = props.view.representative_runs[isolate]?.dataset_id
  if (dataset === current) return
  const scope: Record<string, unknown> = { ...props.view.scope }
  const representative = {
    ...((scope.representative_dataset as Record<string, string> | undefined) ?? {}),
    [isolate]: dataset,
  }
  scope.representative_dataset = representative
  emit('update:scope', scope)
}
</script>

<template>
  <div class="ccp" :class="{ 'is-loading': loading }">
    <div class="ccp__head">
      <h3 class="ccp__title">
        <Icon name="database" :size="15" />
        候选清单
      </h3>
      <span class="badge" :class="`badge--${verdictTone}`" :title="view.gate.gate">
        {{ verdictLabel }}
      </span>
      <span v-if="interactive && view.computed_in_ms !== null" class="muted ccp__meta">
        预览耗时 {{ (view.computed_in_ms / 1000).toFixed(1) }}s
      </span>
      <span v-else-if="view.gate.manifest_sha256" class="mono muted ccp__meta" title="候选清单哈希（审批绑定的即此版本）">
        {{ view.gate.manifest_sha256.slice(0, 12) }}…
      </span>
    </div>

    <div class="kpi-grid ccp__kpis">
      <div class="kpi">
        <div class="kpi__label"><Icon name="layers" :size="14" /> 已扫描数据集</div>
        <div class="kpi__value">{{ view.n_scanned }}</div>
      </div>
      <div class="kpi kpi--ok">
        <div class="kpi__label"><Icon name="check" :size="14" /> 纳入</div>
        <div class="kpi__value">{{ view.n_strains }}</div>
        <div class="kpi__foot">每个菌株实体一个代表</div>
      </div>
      <div class="kpi" :class="{ 'kpi--alert kpi--await': view.n_excluded && !view.n_strains }">
        <div class="kpi__label"><Icon name="x-circle" :size="14" /> 排除</div>
        <div class="kpi__value">{{ view.n_excluded }}</div>
        <div class="kpi__foot">
          <template v-if="metadataExcludedCount">元数据 {{ metadataExcludedCount }}</template>
          <template v-else>未通过纳入检查</template>
        </div>
      </div>
      <div class="kpi">
        <div class="kpi__label"><Icon name="history" :size="14" /> 被取代</div>
        <div class="kpi__value">{{ view.n_superseded }}</div>
        <div class="kpi__foot">同实体下的旧结果</div>
      </div>
    </div>

    <div v-if="view.gate.problems.length" class="ccp__problems" role="status">
      <Icon name="alert-triangle" :size="14" />
      <span class="ccp__problems-label">门检查项</span>
      <span v-for="problem in view.gate.problems.slice(0, 12)" :key="problem" class="chip ccp__problem mono">{{ problem }}</span>
      <span v-if="view.gate.problems.length > 12" class="muted">+{{ view.gate.problems.length - 12 }}</span>
    </div>

    <p v-if="interactive && !view.n_strains && !loading" class="ccp__empty" role="alert">
      <Icon name="info" :size="14" />
      没有可纳入的菌株，提交后发布门会以 empty_candidate 拒绝。先为排除项补齐分离日期 / 地区 / 来源，再重新预览。
    </p>

    <div class="segmented ccp__tabs" role="tablist" aria-label="候选清单视图">
      <button
        type="button"
        role="tab"
        class="segmented__item"
        :class="{ 'is-active': tab === 'included' }"
        :aria-selected="tab === 'included'"
        @click="tab = 'included'"
      >
        纳入 {{ view.n_strains }}
      </button>
      <button
        type="button"
        role="tab"
        class="segmented__item"
        :class="{ 'is-active': tab === 'excluded' }"
        :aria-selected="tab === 'excluded'"
        @click="tab = 'excluded'"
      >
        排除 {{ view.n_excluded }}
      </button>
      <button
        type="button"
        role="tab"
        class="segmented__item"
        :class="{ 'is-active': tab === 'runs' }"
        :aria-selected="tab === 'runs'"
        :title="interactive ? '每个菌株实体用哪次结果；有多个候选时可切换' : '每个菌株实体绑定的代表运行'"
        @click="tab = 'runs'"
      >
        代表运行 {{ Object.keys(view.representative_runs).length }}
        <span v-if="runnableIsolates.length" class="ccp__tab-dot" :title="`${runnableIsolates.length} 个实体有多个候选`">
          {{ runnableIsolates.length }}
        </span>
      </button>
    </div>

    <!-- 纳入 -->
    <div v-if="tab === 'included'" class="table-wrap ccp__table" role="tabpanel">
      <table class="table">
        <thead>
          <tr>
            <th>菌株实体</th>
            <th>数据集</th>
            <th>物种</th>
            <th>血清型</th>
            <th>ST</th>
            <th>分离日期</th>
            <th>地区</th>
            <th>来源</th>
            <th>运行</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in view.strains" :key="row.strain_id">
            <td>
              <RouterLink class="link-cell mono" :to="`/isolates/${encodeURIComponent(row.isolate_id)}`">{{ row.isolate_id }}</RouterLink>
            </td>
            <td class="mono">{{ row.strain_id }}</td>
            <td>{{ row.species ?? '—' }}</td>
            <td>{{ row.serotype ?? '—' }}</td>
            <td class="num">{{ row.mlst_st ?? '—' }}</td>
            <td class="mono">{{ row.isolation_date ?? '—' }}</td>
            <td>{{ [row.province, row.city].filter(Boolean).join(' / ') || '—' }}</td>
            <td>{{ row.sample_source ?? '—' }}</td>
            <td>
              <RouterLink v-if="row.run_id" class="link-cell mono" :to="`/runs/${encodeURIComponent(row.run_id)}`">{{ row.run_id.slice(0, 10) }}…</RouterLink>
              <span v-else class="muted" title="历史结果未绑定运行记录">legacy</span>
            </td>
          </tr>
          <tr v-if="!view.strains.length">
            <td colspan="9" class="muted">没有纳入的菌株</td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- 排除 -->
    <div v-else-if="tab === 'excluded'" class="ccp__excluded" role="tabpanel">
      <div class="ccp__filter">
        <button type="button" class="chip" :class="{ 'is-active': reasonFilter === 'all' }" :aria-pressed="reasonFilter === 'all'" @click="reasonFilter = 'all'">全部</button>
        <button type="button" class="chip" :class="{ 'is-active': reasonFilter === 'metadata' }" :aria-pressed="reasonFilter === 'metadata'" @click="reasonFilter = 'metadata'">元数据 {{ metadataExcludedCount }}</button>
        <button type="button" class="chip" :class="{ 'is-active': reasonFilter === 'other' }" :aria-pressed="reasonFilter === 'other'" @click="reasonFilter = 'other'">其他 {{ view.n_excluded - metadataExcludedCount }}</button>
      </div>
      <ul class="ccp__list">
        <li v-for="row in visibleExcluded" :key="excludedRowKey(row)" class="ccp__row">
          <div class="ccp__row-main">
            <RouterLink class="link-cell mono ccp__id" :to="`/isolates/${encodeURIComponent(row.isolate_id)}`" :title="`菌株实体 ${row.isolate_id}`">{{ row.isolate_id }}</RouterLink>
            <span class="mono muted ccp__ds" :title="`数据集 ${row.strain_id}`">{{ row.strain_id }}</span>
            <span class="ccp__reasons">
              <span v-for="reason in reasonParts(row)" :key="reason" class="badge" :class="`badge--${reasonTone(reason)}`" :title="reason">{{ reasonLabel(reason) }}</span>
            </span>
          </div>
          <div class="ccp__row-actions">
            <template v-if="interactive && reasonParts(row).includes('metadata_ok') && row.missing?.length">
              <button type="button" class="btn btn--ghost btn--sm" :disabled="saving" :title="`补录：${row.missing.map((f) => METADATA_FIELD_LABELS[f] ?? f).join('、')}`" @click="startEdit(row)">
                <Icon name="edit" :size="13" />
                补元数据
              </button>
            </template>
            <RouterLink v-else class="btn btn--ghost btn--sm" :to="`/isolates/${encodeURIComponent(row.isolate_id)}`" title="打开菌株实体详情">
              <Icon name="external-link" :size="13" />
              详情
            </RouterLink>
          </div>
          <form v-if="editing === excludedRowKey(row)" class="ccp__edit" @submit.prevent="saveEdit(row)">
            <label v-for="field in row.missing ?? []" :key="field" class="field ccp__field">
              <span class="field__label">{{ METADATA_FIELD_LABELS[field] ?? field }}<template v-if="field === 'province'">（或城市）</template></span>
              <input
                v-model="draft[field]"
                class="input"
                :type="fieldKind(field)"
                :placeholder="field === 'sample_source' ? '如 food / clinical / environment' : ''"
                :disabled="saving"
                required
              />
            </label>
            <div class="ccp__edit-actions">
              <button type="button" class="btn btn--ghost btn--sm" :disabled="saving" @click="cancelEdit">取消</button>
              <button type="submit" class="btn btn--primary btn--sm" :disabled="saving || !canEditMetadata" :title="canEditMetadata ? '保存后自动重新预览' : '需要 record.write 权限'">
                <span v-if="saving" class="spinner" />
                <Icon v-else name="save" :size="13" />
                保存并刷新
              </button>
            </div>
            <p v-if="!canEditMetadata" class="ccp__edit-hint muted">当前账号无 record.write 权限，请到菌株详情页提交修改提案。</p>
            <p v-if="editError" class="form-error" role="alert">{{ editError }}</p>
          </form>
        </li>
        <li v-if="!visibleExcluded.length" class="muted ccp__none">没有符合条件的排除项</li>
      </ul>
      <button v-if="excludedRows.length > visibleExcluded.length" type="button" class="btn btn--ghost btn--sm ccp__more" @click="showAllExcluded = true">
        显示全部 {{ excludedRows.length }} 项
      </button>
    </div>

    <!-- 代表运行 -->
    <div v-else class="table-wrap ccp__table" role="tabpanel">
      <table class="table">
        <thead>
          <tr>
            <th>菌株实体</th>
            <th>代表数据集</th>
            <th>选择方式</th>
            <th>运行</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="(run, isolate) in view.representative_runs" :key="isolate">
            <td><RouterLink class="link-cell mono" :to="`/isolates/${encodeURIComponent(isolate)}`">{{ isolate }}</RouterLink></td>
            <td>
              <select
                v-if="interactive && run.alternatives.length"
                class="select mono"
                :value="run.dataset_id"
                :disabled="loading"
                :title="`同实体下 ${run.alternatives.length} 个通过检查的其他结果`"
                @change="switchRepresentative(isolate, ($event.target as HTMLSelectElement).value)"
              >
                <option :value="run.dataset_id">{{ run.dataset_id }}（当前）</option>
                <option v-for="alt in run.alternatives" :key="alt" :value="alt">{{ alt }}</option>
              </select>
              <span v-else class="mono">{{ run.dataset_id }}</span>
            </td>
            <td class="muted">{{ run.reason === 'explicit' ? '手动指定' : run.reason === 'latest' ? '最新运行' : run.reason || '—' }}</td>
            <td>
              <RouterLink v-if="run.run_id" class="link-cell mono" :to="`/runs/${encodeURIComponent(run.run_id)}`">{{ run.run_id.slice(0, 10) }}…</RouterLink>
              <span v-else class="muted">legacy</span>
            </td>
          </tr>
          <tr v-if="!Object.keys(view.representative_runs).length">
            <td colspan="4" class="muted">没有代表运行</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.ccp {
  display: grid;
  gap: 14px;
  transition: opacity var(--t-micro) var(--ease-out);
}

.ccp.is-loading {
  opacity: 0.55;
  pointer-events: none;
}

.ccp__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

.ccp__title {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  margin: 0 auto 0 0;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 520;
  letter-spacing: -0.01em;
}

.ccp__title svg {
  color: var(--accent);
}

.ccp__meta {
  font-size: var(--fs-2xs);
}

.ccp__kpis {
  /* 按容器宽度自适应：抽屉 4 列，详情页窄栏或手机折成 2 列；FOLIO 细线分隔数据带 */
  grid-template-columns: repeat(auto-fit, minmax(118px, 1fr));
  gap: 1px;
  margin: 0;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--border);
  overflow: hidden;
}

.ccp__kpis .kpi {
  padding: 12px 14px;
  border-radius: 0;
  background: var(--panel);
  box-shadow: none;
}

.ccp__kpis .kpi__value {
  margin-top: 6px;
  font-size: var(--fs-xl);
}

.ccp__kpis .kpi__foot {
  margin-top: 5px;
  font-size: var(--fs-2xs);
}

.ccp__problems {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 9px 12px;
  border: 1px solid var(--st-fail-line);
  border-left: 3px solid var(--st-fail-dot);
  border-radius: var(--r-sm);
  background: var(--st-fail-bg);
  font-size: var(--fs-xs);
}

.ccp__problems svg {
  color: var(--st-fail-dot);
}

.ccp__problems-label {
  color: var(--st-fail-text);
  font-weight: 600;
}

.ccp__problem {
  height: 22px;
  font-size: var(--fs-2xs);
}

.ccp__empty {
  display: flex;
  gap: 8px;
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--st-await-line);
  border-left: 3px solid var(--st-await-dot);
  border-radius: var(--r-sm);
  background: var(--st-await-bg);
  color: var(--text-2);
  font-size: var(--fs-xs);
  line-height: 1.55;
}

.ccp__empty svg {
  flex: none;
  margin-top: 2px;
  color: var(--st-await-dot);
}

.ccp__tabs {
  justify-self: start;
}

.ccp__tab-dot {
  display: inline-block;
  min-width: 16px;
  margin-left: 4px;
  padding: 0 5px;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-weight: 600;
  line-height: 16px;
  text-align: center;
}

.segmented__item.is-active .ccp__tab-dot {
  background: var(--accent);
  color: var(--on-accent);
}

.ccp__table {
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
}

.ccp__table .table {
  min-width: 640px;
  font-size: var(--fs-xs);
}

.ccp__excluded {
  display: grid;
  gap: 10px;
}

.ccp__filter {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.ccp__list {
  display: grid;
  gap: 0;
  margin: 0;
  padding: 0;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  list-style: none;
  overflow: hidden;
}

.ccp__row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 6px 10px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border-subtle);
  transition: background-color var(--t-micro) var(--ease-out);
}

.ccp__row:last-child {
  border-bottom: 0;
}

.ccp__row:hover {
  background: var(--surface-hover);
}

.ccp__row-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  min-width: 0;
}

.ccp__id {
  color: var(--link);
  font-size: var(--fs-xs);
}

.ccp__ds {
  font-size: var(--fs-2xs);
}

.ccp__reasons {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-left: auto;
}

.ccp__row-actions {
  display: flex;
  justify-content: flex-end;
  white-space: nowrap;
}

.ccp__row:has(.ccp__edit) .ccp__row-actions {
  display: none;
}

.ccp__edit {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 8px;
  margin-top: 6px;
  padding: 10px 12px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--r-sm);
  background: var(--panel);
}

.ccp__field {
  display: grid;
  gap: 4px;
  margin: 0;
}

.ccp__edit-actions {
  display: flex;
  align-items: flex-end;
  justify-content: flex-end;
  gap: 6px;
  grid-column: 1 / -1;
}

.ccp__edit-hint,
.ccp__edit .form-error {
  grid-column: 1 / -1;
  margin: 0;
  font-size: var(--fs-xs);
}

.ccp__none {
  padding: 12px 14px;
  font-size: var(--fs-xs);
}

.ccp__more {
  justify-self: start;
}

@media (max-width: 640px) {
  .ccp__row {
    grid-template-columns: minmax(0, 1fr);
  }

  .ccp__row-actions {
    justify-content: flex-start;
  }
}
</style>
