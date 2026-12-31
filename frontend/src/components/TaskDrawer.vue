<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import CurateCandidatePanel from './CurateCandidatePanel.vue'
import SpeciesCombobox from './SpeciesCombobox.vue'
import { COMBOBOX_CUSTOM, type ComboboxOption } from '../lib/combobox'
import type { TaskDrawerInitial } from '../composables/useTaskDrawer'
import { api } from '../api'
import { appUrl, displaySpecies, fmtBytes } from '../lib/format'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useToast } from '../composables/useToast'
import type {
  CurateCandidateView,
  GsideDatabaseOption,
  PanelOption,
  PipelineSummaryRow,
  SpeciesSummary,
  TaskRow,
} from '../types'

const props = defineProps<{
  open: boolean
  /** v1.10.102：打开方预填（任务页留空；特征库页预选 curate + pathogen）。 */
  initial?: TaskDrawerInitial
  /** 每次打开递增；用于在 open 已为 true 时也能重新应用 initial。 */
  initialSeq?: number
}>()
const emit = defineEmits<{ close: []; created: [id: string] }>()

type InputMode = 'ids' | 'sheet'
type CurateStep = 'scope' | 'preview'

const taskType = ref('analyze')
const inputMode = ref<InputMode>('ids')
const samples = ref('')
const scope = ref('')
const sheetFile = ref<File | null>(null)
const sheetInput = ref<HTMLInputElement>()
const sheetTemplateUrl = appUrl('/api/v1/sample-sheet/template.xlsx')
const MAX_SHEET_BYTES = 5 * 1024 * 1024
const busy = ref(false)
const error = ref('')
const panelGroups = ref<Record<string, { label: string; databases: string[] }>>({})
const panelOptions = ref<PanelOption[]>([])
const selectedPanels = ref<string[]>([])
const defaultPanels = ref<string[]>([])
// v1.10.104：analyze 可选物种鉴定模式/升级/验证；空串=沿用部署配置，不覆盖管理员默认。
const SPECIES_MODES = ['marker', 'ani', 'mash', 'sourmash', 'gtdbtk', 'all'] as const
const SINGLE_SPECIES_TIERS = ['marker', 'ani', 'mash', 'sourmash', 'gtdbtk'] as const
const SPECIES_MODE_PRESETS = [
  { value: 'marker', label: 'marker（单档靶基因）' },
  { value: 'marker+ani', label: 'marker+ani（靶基因 + ANI 复核）' },
  { value: 'marker+ani+sourmash', label: 'marker+ani+sourmash（三法仲裁）' },
  { value: 'ani', label: 'ani（单档 ANI）' },
  { value: 'mash', label: 'mash（单档 Mash）' },
  { value: 'sourmash', label: 'sourmash（单档 Sourmash）' },
  { value: 'gtdbtk', label: 'gtdbtk（单档 GTDB-Tk）' },
  { value: 'all', label: 'all（全部就绪档位仲裁）' },
] as const
const speciesMode = ref('')
const speciesEscalation = ref('')
const speciesModeMax = ref('')
const speciesDbs = ref<string[]>([])
const customSpeciesDb = ref('')
const gsideDatabases = ref<GsideDatabaseOption[]>([])
const taxonomyValidation = ref('')

const activeSpeciesTiers = computed<string[]>(() => {
  const raw = speciesMode.value.trim()
  if (!raw || raw === 'all') return []
  return raw
    .split('+')
    .map((item) => item.trim())
    .filter((item) => (SINGLE_SPECIES_TIERS as readonly string[]).includes(item))
})

function toggleSpeciesTier(tier: string) {
  const cur = new Set(activeSpeciesTiers.value)
  if (cur.has(tier)) {
    cur.delete(tier)
  } else {
    cur.add(tier)
  }
  const ordered = SINGLE_SPECIES_TIERS.filter((item) => cur.has(item))
  speciesMode.value = ordered.join('+')
}

function toggleSpeciesDb(selector: string) {
  speciesDbs.value = speciesDbs.value.includes(selector)
    ? speciesDbs.value.filter((item) => item !== selector)
    : [...speciesDbs.value, selector]
}

function parseSpeciesDbTokens(raw: string): string[] {
  return raw
    .split(/[,\r\n]+/)
    .map((item) => item.trim())
    .filter(Boolean)
}

function addCustomSpeciesDb() {
  const tokens = parseSpeciesDbTokens(customSpeciesDb.value)
  if (!tokens.length) return
  const next = [...speciesDbs.value]
  for (const token of tokens) {
    if (!next.includes(token)) next.push(token)
  }
  speciesDbs.value = next
  customSpeciesDb.value = ''
}

function removeSpeciesDb(selector: string) {
  speciesDbs.value = speciesDbs.value.filter((item) => item !== selector)
}
// v1.10.111：可定制 analyze 分析流程模板；空串=沿用管理员设定的默认流程。
const pipelines = ref<PipelineSummaryRow[]>([])
const defaultPipelineName = ref('full')
const selectedPipeline = ref('')
const panelsLoading = ref(false)
const panelsLoaded = ref(false)
const panelsError = ref(false)
const firstField = ref<HTMLTextAreaElement>()
const toast = useToast()
const panelsGuard = useLatestRequest()
const { role, hasPermission, fullAccess } = useAuth()
const canSubmit = computed(() => hasPermission('task.submit'))
// Server rejects curate (and other write task types) from Role.USER; only offer
// task types this principal may actually submit.
const canCurate = computed(
  () =>
    canSubmit.value &&
    (fullAccess.value || (role.value !== '' && role.value !== 'user')),
)

/* ---------- curate：范围 → 预览 → 提交（v1.10.101） ---------- */
const curateStep = ref<CurateStep>('scope')
const selectedPathogen = ref('')
const species = ref<SpeciesSummary[]>([])
const speciesLoading = ref(false)
const speciesLoaded = ref(false)
const preview = ref<CurateCandidateView | null>(null)
const previewing = ref(false)
const previewError = ref('')
let previewSeq = 0

// 物种下拉只列本机已分析过（进入结果索引）的物种；「Unknown」选了等于白选。
// 索引里是 gside 标签（Vibrio_parahaemolyticus），值与显示都用空格形——服务端的
// scope.pathogen 匹配对下划线/空格与大小写不敏感（baseline.pathogen_matches）。
const speciesOptions = computed<ComboboxOption[]>(() =>
  species.value
    .filter((item) => item.species && item.species !== 'Unknown')
    .map((item) => {
      const label = displaySpecies(item.species)
      return {
        value: label,
        label,
        sub: `${item.n_samples} 样本 · ${item.n_isolates} 实体`,
      }
    }),
)
const curateBlocked = computed(() => preview.value !== null && preview.value.n_strains === 0)
const inCuratePreview = computed(
  () => taskType.value === 'curate' && curateStep.value === 'preview' && preview.value !== null,
)

const pathogenCombobox = ref<InstanceType<typeof SpeciesCombobox>>()

/** 打开方预填：curate + scope（特征库页「构建新版本」）；无权限时退回 analyze。 */
function applyInitial() {
  const wanted = props.initial
  if (!wanted?.taskType || (wanted.taskType === 'curate' && !canCurate.value)) return
  taskType.value = wanted.taskType
  if (wanted.taskType === 'curate' && wanted.scope && Object.keys(wanted.scope).length) {
    scope.value = serializeScope(wanted.scope)
    syncPathogenFromScope(wanted.scope)
  }
}

function parseScopeObject(text: string): Record<string, unknown> | null {
  const raw = text.trim()
  if (!raw) return {}
  try {
    const parsed: unknown = JSON.parse(raw)
    return typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null
  } catch {
    return null
  }
}

function serializeScope(obj: Record<string, unknown>): string {
  return Object.keys(obj).length ? JSON.stringify(obj, null, 2) : ''
}

function syncPathogenFromScope(obj: Record<string, unknown> | null) {
  if (obj === null) {
    selectedPathogen.value = COMBOBOX_CUSTOM
    return
  }
  const pathogen = obj.pathogen
  if (typeof pathogen === 'string' && pathogen) selectedPathogen.value = pathogen
  else selectedPathogen.value = Object.keys(obj).length ? COMBOBOX_CUSTOM : ''
}

/** 下拉选物种 → 写回 scope JSON（保留 strains / representative_dataset 等其它键）。 */
function onPathogenChange(value: string) {
  if (value === COMBOBOX_CUSTOM) return
  const obj = parseScopeObject(scope.value)
  if (obj === null) {
    scope.value = value ? serializeScope({ pathogen: value }) : ''
  } else {
    const next = { ...obj }
    if (value) next.pathogen = value
    else delete next.pathogen
    scope.value = serializeScope(next)
  }
  invalidatePreview()
}

/** 手改 JSON → 反推下拉显示（能映射到选项就显示选项，否则显示「自定义」）。 */
function onScopeInput() {
  syncPathogenFromScope(parseScopeObject(scope.value))
  invalidatePreview()
}

function invalidatePreview() {
  preview.value = null
  previewError.value = ''
  previewSeq += 1
  previewing.value = false
  curateStep.value = 'scope'
}

async function runPreview() {
  const obj = parseScopeObject(scope.value)
  if (obj === null) {
    previewError.value = 'scope 不是合法的 JSON 对象'
    return
  }
  const seq = ++previewSeq
  previewing.value = true
  previewError.value = ''
  try {
    const view = await api.previewCurate(obj)
    if (seq !== previewSeq) return
    preview.value = view
    curateStep.value = 'preview'
  } catch (err) {
    if (seq !== previewSeq) return
    previewError.value = err instanceof Error ? err.message : '预览失败'
  } finally {
    if (seq === previewSeq) previewing.value = false
  }
}

/** 面板内切换代表运行 → 写回 scope 并停留在预览步骤重新计算。 */
function onPanelScope(next: Record<string, unknown>) {
  scope.value = serializeScope(next)
  syncPathogenFromScope(next)
  previewSeq += 1
  void runPreview()
}

let speciesSeq = 0

async function loadSpecies() {
  if (speciesLoaded.value || speciesLoading.value) return
  const seq = ++speciesSeq
  speciesLoading.value = true
  try {
    const data = await api.speciesSummary()
    if (seq !== speciesSeq || !props.open) return
    species.value = data.items
    speciesLoaded.value = true
  } catch {
    if (seq !== speciesSeq) return
    species.value = [] // 旧服务端/索引未建：下拉退化为「全部」+ 自定义 JSON（保留重试机会）
  } finally {
    if (seq === speciesSeq) speciesLoading.value = false
  }
}

watch(taskType, (value) => {
  if (value === 'curate') void loadSpecies()
})

const taskTypeOptions = computed(() => {
  const analyze = {
    value: 'analyze',
    label: '测序分析',
    code: 'analyze',
    icon: 'dna',
    hint: canCurate.value
      ? 'analyze：对测序数据运行固定分析管线；提交后立即进入运行队列。'
      : 'analyze：对测序数据运行固定分析管线；提交后立即进入运行队列。普通用户仅可提交 analyze，curate 需分析员/研究员/管理员。',
  }
  if (!canCurate.value) return [analyze]
  return [
    analyze,
    {
      value: 'curate',
      label: '基线构建',
      code: 'curate',
      icon: 'database',
      hint: 'curate：构建本地流行特征库；需人工审批后发布。',
    },
  ]
})
const submitTitle = computed(() =>
  canSubmit.value
    ? '提交后立即进入运行队列；若要先审阅参数再执行，请让智能体创建计划，在「计划」页确认后由服务端提交。'
    : '当前账号无提交任务权限（需要 task.submit）。',
)
const installedPanelGroups = computed(() => {
  const installed = new Set(
    panelOptions.value.filter((option) => option.installed).map((option) => option.name),
  )
  const groups: Record<string, { label: string; databases: string[] }> = {}
  for (const [key, group] of Object.entries(panelGroups.value)) {
    const databases = group.databases.filter((name) => installed.has(name))
    if (databases.length) groups[key] = { label: group.label, databases }
  }
  return groups
})
let previousFocus: HTMLElement | null = null

watch(
  [() => props.open, () => props.initialSeq],
  async ([open, seq], [prevOpen, prevSeq]) => {
    if (open && (!prevOpen || seq !== prevSeq)) {
      if (!prevOpen) {
        previousFocus = document.activeElement as HTMLElement | null
      }
      taskType.value = 'analyze'
      inputMode.value = 'ids'
      samples.value = ''
      scope.value = ''
      selectedPathogen.value = ''
      preview.value = null
      previewError.value = ''
      previewSeq += 1
      previewing.value = false
      curateStep.value = 'scope'
      sheetFile.value = null
      if (sheetInput.value) sheetInput.value.value = ''
      selectedPipeline.value = ''
      speciesMode.value = ''
      speciesEscalation.value = ''
      speciesModeMax.value = ''
      speciesDbs.value = []
      customSpeciesDb.value = ''
      taxonomyValidation.value = ''
      error.value = ''
      panelsLoaded.value = false
      speciesLoaded.value = false
      speciesLoading.value = false
      speciesSeq += 1
      applyInitial()
      if (taskType.value === 'curate') void loadSpecies()
      const loadToken = panelsGuard.next()
      await loadPanels(loadToken)
      await nextTick()
      if (!props.open || !panelsGuard.isCurrent(loadToken)) return
      if (taskType.value === 'curate') pathogenCombobox.value?.focus()
      else firstField.value?.focus()
    } else {
      panelsGuard.invalidate()
      previewSeq += 1
      previewing.value = false
      speciesSeq += 1
      speciesLoading.value = false
      previousFocus?.focus()
    }
  },
)

async function loadPanels(token = panelsGuard.next()) {
  panelsLoading.value = true
  panelsError.value = false
  try {
    const [data, pipeRes] = await Promise.all([
      api.selectionPanels(),
      api.listPipelines().catch(() => null),
    ])
    if (!props.open || !panelsGuard.isCurrent(token)) return
    if (pipeRes) {
      pipelines.value = pipeRes.items.filter((row) => row.valid)
      defaultPipelineName.value = pipeRes.default
    } else {
      pipelines.value = []
      defaultPipelineName.value = 'full'
    }
    panelGroups.value = data.panel_groups
    panelOptions.value = data.panel_options
    gsideDatabases.value = Array.isArray(data.gside_databases) ? data.gside_databases : []
    const installed = new Set(
      data.panel_options.filter((option) => option.installed).map((option) => option.name),
    )
    // 只保留已安装库：未安装库不出现在抽屉中，也不能被默认选中后带入任务。
    defaultPanels.value = Object.values(data.panels)
      .flat()
      .filter((name) => installed.has(name))
    selectedPanels.value = [...defaultPanels.value]
    panelsLoaded.value = true
  } catch {
    if (!props.open || !panelsGuard.isCurrent(token)) return
    // 旧服务端没有选择接口：沿用管理员默认值（空选择）。
    panelGroups.value = {}
    panelOptions.value = []
    gsideDatabases.value = []
    pipelines.value = []
    defaultPipelineName.value = 'full'
    defaultPanels.value = []
    selectedPanels.value = []
    panelsError.value = true
  } finally {
    if (panelsGuard.isCurrent(token)) panelsLoading.value = false
  }
}

function panelOption(name: string): PanelOption | undefined {
  return panelOptions.value.find((item) => item.name === name)
}

function panelTitle(name: string): string {
  const option = panelOption(name)
  const description = option?.description || name
  const group = option?.category_label ? `${option.category_label} · ` : ''
  const action = selectedPanels.value.includes(name) ? '点击取消本次选择' : '点击加入本次选择'
  return `${group}${description}；${action}`
}

function togglePanel(name: string) {
  selectedPanels.value = selectedPanels.value.includes(name)
    ? selectedPanels.value.filter((item) => item !== name)
    : [...selectedPanels.value, name]
}

function resetPanels() {
  selectedPanels.value = [...defaultPanels.value]
}

function openSheetPicker() {
  sheetInput.value?.click()
}

function pickSheet(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  if (!file.name.toLowerCase().endsWith('.xlsx')) {
    error.value = '仅支持 .xlsx 登记表；请下载模板填写后上传。'
    input.value = ''
    return
  }
  if (file.size > MAX_SHEET_BYTES) {
    error.value = `登记表过大（${fmtBytes(file.size)}），上限 5 MB。`
    input.value = ''
    return
  }
  sheetFile.value = file
  inputMode.value = 'sheet'
  error.value = ''
}

function clearSheet() {
  sheetFile.value = null
  if (sheetInput.value) sheetInput.value.value = ''
}

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' && props.open && !busy.value) emit('close')
}

onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))

async function submit() {
  if (!canSubmit.value) {
    error.value = '当前账号无提交任务权限'
    return
  }
  if (taskType.value === 'curate' && !canCurate.value) {
    error.value = '当前账号无权提交 curate 任务；请重新选择任务类型。'
    return
  }
  if (taskType.value === 'curate') {
    if (!preview.value || curateStep.value !== 'preview') {
      error.value = '请先预览候选清单，再提交 curate。'
      return
    }
    if (curateBlocked.value) {
      error.value = '没有可纳入的菌株（empty_candidate）：发布门会拒绝发布。请先补齐元数据后重新预览。'
      return
    }
  }
  if (taskType.value === 'analyze') {
    if (inputMode.value === 'ids' && !samples.value.trim()) {
      error.value = '请填写测序数据 ID，或切换到 XLSX 登记表。'
      return
    }
    if (inputMode.value === 'sheet' && !sheetFile.value) {
      error.value = '请选择填写后的 XLSX 登记表。'
      return
    }
  }
  if (busy.value) return
  if (taskType.value === 'analyze') {
    addCustomSpeciesDb()
  }
  busy.value = true
  error.value = ''
  try {
    let task: TaskRow
    if (taskType.value === 'analyze' && inputMode.value === 'sheet' && sheetFile.value) {
      const sheetOpts: {
        pipeline?: string
        species_mode?: string
        species_escalation?: boolean
        species_mode_max?: string
        species_db?: string[]
        taxonomy_validation?: boolean
      } = {}
      if (selectedPipeline.value) sheetOpts.pipeline = selectedPipeline.value
      if (speciesMode.value) sheetOpts.species_mode = speciesMode.value
      if (speciesEscalation.value) {
        sheetOpts.species_escalation = speciesEscalation.value === 'true'
      }
      if (speciesModeMax.value) sheetOpts.species_mode_max = speciesModeMax.value
      if (speciesDbs.value.length) sheetOpts.species_db = [...speciesDbs.value]
      if (taxonomyValidation.value) {
        sheetOpts.taxonomy_validation = taxonomyValidation.value === 'true'
      }
      task = await api.importSampleSheet(
        sheetFile.value,
        panelsLoaded.value ? selectedPanels.value : undefined,
        sheetOpts,
      )
    } else {
      const payload: {
        task_type: string
        samples: string
        scope: string
        panel_databases?: string[]
        species_mode?: string
        species_escalation?: boolean
        species_mode_max?: string
        species_db?: string[]
        taxonomy_validation?: boolean
        pipeline?: string
      } = {
        task_type: taskType.value,
        samples: taskType.value === 'analyze' ? samples.value : '',
        scope: taskType.value === 'curate' ? scope.value : '',
      }
      if (panelsLoaded.value && taskType.value === 'analyze') {
        // panel_databases 只属于 analyze；curate 的 CurateParams 是 extra=forbid，带上会被拒。
        payload.panel_databases = selectedPanels.value
      }
      if (taskType.value === 'analyze') {
        // 只有用户显式选择的项才发送；空值沿用部署 config.yaml 默认。
        if (selectedPipeline.value) payload.pipeline = selectedPipeline.value
        if (speciesMode.value) payload.species_mode = speciesMode.value
        if (speciesEscalation.value) {
          payload.species_escalation = speciesEscalation.value === 'true'
        }
        if (speciesModeMax.value) payload.species_mode_max = speciesModeMax.value
        if (speciesDbs.value.length) payload.species_db = [...speciesDbs.value]
        if (taxonomyValidation.value) {
          payload.taxonomy_validation = taxonomyValidation.value === 'true'
        }
      }
      task = await api.submitTask(payload)
    }
    toast.ok(`任务已提交：${task.task_id.slice(0, 12)}…`)
    emit('created', task.task_id)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '提交失败'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="!busy && emit('close')" />
      <aside
        class="drawer drawer--task"
        :class="{ 'drawer--task--wide': inCuratePreview }"
        role="dialog"
        aria-modal="true"
        aria-labelledby="task-drawer-title"
      >
        <div class="task-pane__bar">
          <span
            class="task-pane__title"
            title="手动提交 analyze/curate。若要审阅参数再执行，请让智能体创建计划，在「计划」页确认。"
          >
            <Icon name="plus" :size="14" />
            <span id="task-drawer-title">提交任务</span>
          </span>
          <span class="task-pane__spacer" />
          <button
            class="icon-btn task-icon-btn"
            type="button"
            aria-label="关闭"
            title="关闭（Esc）"
            :disabled="busy"
            @click="emit('close')"
          >
            <Icon name="x" :size="16" />
          </button>
        </div>

        <form class="task-pane__body" @submit.prevent="submit">
          <section class="task-section">
            <div class="task-section__head">
              <span class="task-section__label" title="analyze：测序分析；curate：构建本地流行特征库（需审批）">
                任务类型
              </span>
              <span class="task-hint" title="analyze 运行标准分析管线；curate 构建本地流行特征库，进入等待审批，需人工签批。">
                <Icon name="info" :size="13" />
              </span>
            </div>
            <div class="task-choice" role="radiogroup" aria-label="任务类型">
              <button
                v-for="option in taskTypeOptions"
                :key="option.value"
                type="button"
                role="radio"
                class="task-choice__btn"
                :class="{ 'is-active': taskType === option.value }"
                :aria-checked="taskType === option.value"
                :title="option.hint"
                @click="taskType = option.value"
              >
                <Icon :name="option.icon" :size="16" />
                <span class="task-choice__name">{{ option.label }}</span>
                <span class="task-choice__code mono">{{ option.code }}</span>
              </button>
            </div>
            <p v-if="!canSubmit" class="task-inline-error" title="需要 task.submit 权限">
              当前账号无提交任务权限
            </p>
          </section>

          <template v-if="taskType === 'analyze'">
            <section class="task-section">
              <div class="task-section__head">
                <span
                  class="task-section__label"
                  title="已登记 ID：填写 samples.tsv 的 sample 列（数据集/测序数据 ID，非 isolate、非路径）。XLSX 登记表：下载模板填写后上传；上传本身不写 samples.tsv，由任务首步合并登记并分析。"
                >
                  测序数据
                </span>
                <span
                  class="task-hint"
                  title="已登记 ID 与 XLSX 登记表二选一。XLSX 模板列：sample/species/R1/R2/longread/assembly/isolate/platform/specimen；物种码示例：SEN=肠道沙门菌、SBO=邦戈尔沙门菌、SAL=沙门菌属、SDY/SFL/SBY/SSO=志贺菌 4 群、ECO 等。"
                >
                  <Icon name="info" :size="13" />
                </span>
              </div>
              <div class="task-choice task-choice--tabs" role="tablist" aria-label="测序数据来源">
                <button
                  type="button"
                  role="tab"
                  class="task-choice__btn"
                  :class="{ 'is-active': inputMode === 'ids' }"
                  :aria-selected="inputMode === 'ids'"
                  title="已登记 ID：填 samples.tsv 的 sample 列，多个用逗号或换行分隔；须已登记。"
                  @click="inputMode = 'ids'"
                >
                  <Icon name="clipboard-list" :size="15" />
                  <span class="task-choice__name">已登记 ID</span>
                </button>
                <button
                  type="button"
                  role="tab"
                  class="task-choice__btn"
                  :class="{ 'is-active': inputMode === 'sheet' }"
                  :aria-selected="inputMode === 'sheet'"
                  title="XLSX 登记表：下载模板填写 sample/species/R1/R2/longread/assembly/isolate/platform/specimen 后上传；路径可写绝对路径或相对 $BACMAP_HOME，须在本机存在；上限 5 MB / 1000 行。"
                  @click="inputMode = 'sheet'"
                >
                  <Icon name="file-text" :size="15" />
                  <span class="task-choice__name">XLSX 登记表</span>
                </button>
              </div>

              <div v-if="inputMode === 'ids'" class="task-field">
                <label
                  class="task-field__label"
                  for="task-samples"
                  title="填写 samples.tsv 第一列 sample 的值（数据集/测序数据 ID，不是 isolate 列或文件路径）；多个用逗号或换行分隔。须已登记。"
                >
                  测序数据 ID
                </label>
                <textarea
                  id="task-samples"
                  ref="firstField"
                  v-model="samples"
                  class="textarea textarea--mono task-control"
                  rows="4"
                  placeholder="SAM-TYP-001&#10;SAM-TYP-002"
                  spellcheck="false"
                  title="samples.tsv 的 sample 列值；逗号或换行分隔；须已登记。"
                />
              </div>

              <div v-else class="task-field">
                <div class="task-sheetbar">
                  <a
                    class="btn btn--ghost btn--sm task-btn"
                    :href="sheetTemplateUrl"
                    download="bacmap_samples_template.xlsx"
                    title="下载 XLSX 模板（samples + 填写说明：sample/species/R1/R2/longread/assembly/isolate/platform/specimen；无需 checksum）。"
                  >
                    <Icon name="download" :size="13" />
                    下载模板
                  </a>
                  <button
                    class="btn btn--ghost btn--sm task-btn"
                    type="button"
                    :disabled="busy"
                    title="选择填写后的 XLSX 登记表；上传后创建 analyze 任务，由任务首步合并进 samples.tsv 并开始分析。"
                    @click="openSheetPicker"
                  >
                    <Icon name="upload" :size="13" />
                    {{ sheetFile ? '更换 XLSX' : '选择 XLSX' }}
                  </button>
                  <button
                    v-if="sheetFile"
                    class="icon-btn task-icon-btn"
                    type="button"
                    :disabled="busy"
                    aria-label="移除 XLSX"
                    title="移除已选登记表"
                    @click="clearSheet"
                  >
                    <Icon name="x" :size="14" />
                  </button>
                  <input
                    ref="sheetInput"
                    class="sheet-import__input"
                    type="file"
                    accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    @change="pickSheet"
                  />
                </div>
                <div
                  v-if="sheetFile"
                  class="task-file"
                  :title="`已选登记表：${sheetFile.name}（${fmtBytes(sheetFile.size)}）`"
                >
                  <Icon name="file-text" :size="14" />
                  <span class="task-file__name mono">{{ sheetFile.name }}</span>
                  <span class="muted">{{ fmtBytes(sheetFile.size) }}</span>
                </div>
              </div>
            </section>

            <section class="task-section">
              <div class="task-section__head">
                <span
                  class="task-section__label"
                  title="默认值由管理员在「数据库管理」设置；这里只显示本机已安装的筛查数据库，选择只影响本次任务。未安装库可在「数据库管理」安装后再选；未选任何面板时本次运行关闭全部通用面板。"
                >
                  筛查数据库
                </span>
                <button
                  v-if="panelsLoaded && defaultPanels.length"
                  class="task-link"
                  type="button"
                  title="恢复管理员默认面板选择（仅已安装库）"
                  @click="resetPanels"
                >
                  <Icon name="refresh-cw" :size="12" />
                  默认
                </button>
                <span
                  class="task-hint"
                  title="点击数据库按钮切换本次选择；未安装的数据库不会显示，请在「数据库管理」安装。"
                >
                  <Icon name="info" :size="13" />
                </span>
              </div>
              <span v-if="panelsLoading" class="task-loading" title="正在读取数据库目录…">
                <span class="spinner" />
                读取中
              </span>
              <div v-else-if="Object.keys(installedPanelGroups).length" class="task-panel-groups">
                <div v-for="(group, key) in installedPanelGroups" :key="key" class="task-panel-group">
                  <span class="task-group-label" :title="group.label">{{ group.label }}</span>
                  <div class="task-chips">
                    <button
                      v-for="name in group.databases"
                      :key="name"
                      type="button"
                      class="task-chip"
                      :class="{ 'is-active': selectedPanels.includes(name) }"
                      :aria-pressed="selectedPanels.includes(name)"
                      :title="panelTitle(name)"
                      @click="togglePanel(name)"
                    >
                      <Icon :name="selectedPanels.includes(name) ? 'check' : 'plus'" :size="12" />
                      <span class="mono">{{ name }}</span>
                    </button>
                  </div>
                </div>
              </div>
              <span
                v-else-if="panelsError"
                class="task-loading"
                title="服务端没有返回数据库选项，将使用管理员默认值"
              >
                使用管理员默认
              </span>
              <span
                v-else
                class="task-loading"
                title="本机尚未安装任何通用筛查数据库；可在「数据库管理」安装后回到此处选择。本次提交不启用通用筛查面板。"
              >
                暂无已安装数据库
              </span>
            </section>

            <section v-if="pipelines.length" class="task-section">
              <div class="task-section__head">
                <span
                  class="task-section__label"
                  title="选择本次运行使用的流程模板；留空则使用管理员在「流程编排」设定的默认流程。"
                >
                  分析流程模板
                </span>
                <span
                  class="task-hint"
                  title="管理员可在「管理后台 → 流程编排」通过拖拽 .smk 模块自定义流程模板并设置默认流程。"
                >
                  <Icon name="info" :size="13" />
                </span>
              </div>
              <div class="task-options">
                <label class="task-option" for="task-pipeline-template">
                  <span class="task-option__label">流程模板</span>
                  <select
                    id="task-pipeline-template"
                    v-model="selectedPipeline"
                    class="select task-select"
                  >
                    <option value="">管理员默认（{{ defaultPipelineName }}）</option>
                    <option v-for="tpl in pipelines" :key="tpl.name" :value="tpl.name">
                      {{ tpl.title }} ({{ tpl.name }}){{ tpl.is_default ? ' · 默认' : '' }}
                    </option>
                  </select>
                </label>
              </div>
            </section>

            <section class="task-section">
              <div class="task-section__head">
                <span
                  class="task-section__label"
                  title="本次 analyze 的物种鉴定与组装验证选项；保留「部署默认」即跟随 config.yaml，只对本次任务生效。"
                >
                  鉴定与验证
                </span>
                <span
                  class="task-hint"
                  title="species_mode（marker/ani/mash/sourmash/gtdbtk/all）、升档开关、升档上限与 taxonomy_validation（CheckM2 + GTDB-Tk）均可逐任务覆盖；验证需要本机安装独立 taxonomy 环境并配置数据库，缺库会在预检快速失败。"
                >
                  <Icon name="info" :size="13" />
                </span>
              </div>
              <div class="task-options">
                <label
                  class="task-option"
                  for="task-species-mode"
                  title="gside scan 的物种鉴定模式；支持单档或 '+' 组合并发仲裁（如 marker+ani、marker+ani+sourmash），all 运行全部就绪档位仲裁。"
                >
                  <span class="task-option__label">物种鉴定模式</span>
                  <select
                    id="task-species-mode"
                    v-model="speciesMode"
                    class="select task-select"
                    title="选择物种鉴定档位或常用组合；也可在下方自由勾选多档；留空使用部署默认。"
                  >
                    <option value="">部署默认</option>
                    <option v-for="preset in SPECIES_MODE_PRESETS" :key="preset.value" :value="preset.value">
                      {{ preset.label }}
                    </option>
                    <option
                      v-if="speciesMode && !SPECIES_MODE_PRESETS.some((p) => p.value === speciesMode)"
                      :value="speciesMode"
                    >
                      {{ speciesMode }}（自定义组合）
                    </option>
                  </select>
                </label>
                <div class="task-option task-option--full">
                  <span class="task-option__label">多档自由组合（+）</span>
                  <div class="task-chips">
                    <button
                      v-for="tier in SINGLE_SPECIES_TIERS"
                      :key="tier"
                      type="button"
                      class="task-chip"
                      :class="{ 'is-active': activeSpeciesTiers.includes(tier) }"
                      @click="toggleSpeciesTier(tier)"
                    >
                      {{ tier }}
                    </button>
                    <button
                      type="button"
                      class="task-chip"
                      :class="{ 'is-active': speciesMode === 'all' }"
                      @click="speciesMode = speciesMode === 'all' ? '' : 'all'"
                    >
                      all
                    </button>
                  </div>
                </div>
                <div class="task-option task-option--full">
                  <span class="task-option__label">指定 gside 库（可选）</span>
                  <div v-if="gsideDatabases.length" class="task-chips">
                    <button
                      v-for="db in gsideDatabases"
                      :key="db.selector"
                      type="button"
                      class="task-chip"
                      :class="{ 'is-active': speciesDbs.includes(db.selector) }"
                      :title="`${db.selector}${db.ready ? '（已就绪）' : '（未就绪）'}${db.description ? ' · ' + db.description : ''}`"
                      @click="toggleSpeciesDb(db.selector)"
                    >
                      <span class="mono">{{ db.selector }}</span>
                      <span v-if="!db.ready" class="task-chip__dim">未装</span>
                    </button>
                  </div>
                  <div class="task-db-input">
                    <input
                      id="task-species-db"
                      v-model="customSpeciesDb"
                      type="text"
                      class="input"
                      placeholder="自定义选择器，如 marker:cpin 或 sourmash:/data/gtdb.rocksdb"
                      @keydown.enter.prevent="addCustomSpeciesDb"
                    />
                    <button type="button" class="btn btn--ghost btn--sm" @click="addCustomSpeciesDb">
                      添加
                    </button>
                  </div>
                  <div v-if="speciesDbs.length" class="task-chips">
                    <button
                      v-for="sel in speciesDbs"
                      :key="`sel-${sel}`"
                      type="button"
                      class="task-chip is-active"
                      title="点击移除该数据库选择器"
                      @click="removeSpeciesDb(sel)"
                    >
                      <span class="mono">{{ sel }}</span> ×
                    </button>
                  </div>
                </div>
                <label
                  class="task-option"
                  for="task-species-escalation"
                  title="起始档未定种时是否按 marker→ani→mash→sourmash→gtdbtk→all 升档（受升档上限约束）；默认跟随部署配置（通常关闭）。"
                >
                  <span class="task-option__label">物种鉴定升档</span>
                  <select
                    id="task-species-escalation"
                    v-model="speciesEscalation"
                    class="select task-select"
                    title="开启后未定种时自动升档；留空使用 config.yaml 的 species_escalation。"
                  >
                    <option value="">部署默认</option>
                    <option value="true">开启</option>
                    <option value="false">关闭</option>
                  </select>
                </label>
                <label
                  class="task-option"
                  for="task-species-mode-max"
                  title="升档阶梯的最高模式；只有开启升档时生效。会走到 gtdbtk/all 时要求提供 GTDB→NCBI metadata 文件。"
                >
                  <span class="task-option__label">升档上限</span>
                  <select
                    id="task-species-mode-max"
                    v-model="speciesModeMax"
                    class="select task-select"
                    title="选择升档最高档位；留空使用 config.yaml 的 species_mode_max（默认 all）。"
                  >
                    <option value="">部署默认</option>
                    <option v-for="mode in SPECIES_MODES" :key="mode" :value="mode">
                      {{ mode }}
                    </option>
                  </select>
                </label>
                <label
                  class="task-option"
                  for="task-taxonomy-validation"
                  title="显式运行 gside validate：CheckM2 完整度/污染 + GTDB-Tk 分类，结果写入 summary.steps.taxonomy_validation；需要独立 taxonomy 环境与 CHECKM2_DB / GTDBTK_DATA_PATH 等数据库配置。"
                >
                  <span class="task-option__label">组装/分类验证</span>
                  <select
                    id="task-taxonomy-validation"
                    v-model="taxonomyValidation"
                    class="select task-select"
                    title="开启后运行 CheckM2 + GTDB-Tk；留空使用 config.yaml 的 taxonomy_validation（默认关闭）。"
                  >
                    <option value="">部署默认</option>
                    <option value="true">开启 CheckM2 + GTDB-Tk</option>
                    <option value="false">关闭</option>
                  </select>
                </label>
              </div>
            </section>
          </template>

          <template v-if="taskType === 'curate'">
            <section class="task-section">
              <div class="task-section__head">
                <span
                  class="task-section__label"
                  title="curate：先选构建范围，预览会纳入哪些菌株实体、哪些被排除及原因，确认后再提交；发布仍需人工签批。"
                >
                  本地特征库
                </span>
                <ol class="task-steps" aria-label="curate 步骤">
                  <li
                    class="task-steps__item"
                    :class="{ 'is-active': curateStep === 'scope', 'is-done': curateStep === 'preview' }"
                    :aria-current="curateStep === 'scope' ? 'step' : undefined"
                  >
                    <span class="task-steps__n mono">1</span>范围
                  </li>
                  <li
                    class="task-steps__item"
                    :class="{ 'is-active': curateStep === 'preview' }"
                    :aria-current="curateStep === 'preview' ? 'step' : undefined"
                  >
                    <span class="task-steps__n mono">2</span>预览
                  </li>
                </ol>
              </div>
            </section>

            <template v-if="curateStep === 'scope'">
              <section class="task-section task-field">
                <label
                  class="task-field__label"
                  for="task-pathogen"
                  title="按本机已分析的物种圈定范围（子串匹配）；留空表示全部已登记病原。下拉只列出已有分析结果的物种。"
                >
                  病原 <span class="mono">可选</span>
                </label>
                <SpeciesCombobox
                  id="task-pathogen"
                  ref="pathogenCombobox"
                  v-model="selectedPathogen"
                  :options="speciesOptions"
                  all-label="全部已登记病原"
                  custom-label="自定义 JSON…"
                  :loading="speciesLoading"
                  square
                  @change="onPathogenChange"
                />
                <span
                  v-if="speciesLoaded && !speciesOptions.length"
                  class="task-loading"
                  title="结果索引里还没有物种记录；可直接提交或用高级 JSON 指定范围。"
                >
                  尚无已分析结果
                </span>
              </section>

              <details class="task-advanced">
                <summary class="task-section__label" title="strains / representative_dataset 等字段只能用 JSON 表达；选物种会自动写入 pathogen，手改后下拉显示「自定义」">
                  高级 <span class="mono">scope JSON</span>
                </summary>
                <textarea
                  id="task-scope"
                  v-model="scope"
                  class="textarea textarea--mono task-control"
                  rows="6"
                  placeholder='{"pathogen": "Salmonella", "strains": ["HZCPE-01"]}'
                  spellcheck="false"
                  title="可选筛选 JSON：pathogen（物种子串）/ strains（dataset 或 isolate ID）/ representative_dataset（{isolate: dataset}）。留空表示全部已登记病原。"
                  @input="onScopeInput"
                />
              </details>
            </template>

            <section v-else-if="preview" class="task-section" aria-live="polite">
              <CurateCandidatePanel
                :view="preview"
                :interactive="true"
                :loading="previewing"
                @update:scope="onPanelScope"
                @refresh="runPreview"
              />
            </section>
          </template>

          <div v-if="error" class="form-error task-error" role="alert">{{ error }}</div>
          <div v-if="taskType === 'curate' && previewError" class="form-error task-error" role="alert">
            {{ previewError }}
          </div>
        </form>

        <div class="task-pane__foot">
          <button
            v-if="inCuratePreview"
            class="btn btn--ghost task-btn"
            type="button"
            :disabled="busy"
            title="返回修改构建范围"
            @click="curateStep = 'scope'"
          >
            <Icon name="arrow-left" :size="14" />
            返回修改
          </button>
          <button
            v-else
            class="btn btn--ghost task-btn"
            type="button"
            :disabled="busy"
            title="关闭并取消本次提交"
            @click="emit('close')"
          >
            <Icon name="x" :size="14" />
            取消
          </button>
          <button
            v-if="taskType === 'curate' && !inCuratePreview"
            class="btn btn--primary task-btn"
            type="button"
            :disabled="busy || previewing || !canCurate"
            title="只读计算：预览会纳入哪些菌株、哪些被排除及原因，不创建任务"
            @click="runPreview"
          >
            <span v-if="previewing" class="spinner" />
            <Icon v-else name="eye" :size="14" />
            {{ previewing ? '预览中…' : '下一步：预览候选' }}
          </button>
          <button
            v-else
            class="btn btn--primary task-btn"
            type="button"
            :disabled="busy || !canSubmit || (taskType === 'curate' && curateBlocked)"
            :title="
              taskType === 'curate'
                ? curateBlocked
                  ? '没有可纳入的菌株（empty_candidate）：发布门会拒绝；先补齐元数据后重新预览。'
                  : '提交 curate 任务：候选将保存并进入等待审批，需人工签批后发布。'
                : submitTitle
            "
            @click="submit"
          >
            <span v-if="busy" class="spinner" />
            <Icon v-else name="plus" :size="14" />
            {{ busy ? '提交中…' : taskType === 'curate' ? '提交 curate' : '提交任务' }}
          </button>
        </div>
      </aside>
    </template>
  </Teleport>
</template>

<style scoped>
.drawer--task {
  width: min(460px, 100vw);
  top: 0;
  height: 100dvh;
  border-left: 1px solid var(--border);
  border-radius: 0;
  background: var(--panel);
  box-shadow: var(--shadow-pop);
  transition: width var(--t-panel) var(--ease-out);
}

/* curate 预览步骤：表格需要更多宽度，抽屉加宽（移动端仍为全宽）。 */
.drawer--task.drawer--task--wide {
  width: min(760px, 100vw);
}

.task-options {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.task-option {
  display: grid;
  gap: 5px;
  min-width: 0;
}

.task-option__label {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 560;
  letter-spacing: 0.04em;
  cursor: help;
}

.task-select {
  min-height: 34px;
  height: 34px;
  padding: 0 28px 0 9px;
  border-radius: 0;
  font-size: var(--fs-xs);
}

@media (max-width: 420px) {
  .task-options {
    grid-template-columns: 1fr;
  }
}

.task-steps {
  display: inline-flex;
  gap: 4px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.task-steps__item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 0 9px;
  height: 22px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-4);
  font-size: var(--fs-2xs);
  font-weight: 560;
}

.task-steps__item.is-active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--text-1);
}

.task-steps__item.is-done {
  color: var(--text-3);
}

.task-steps__n {
  color: var(--accent);
}

.task-advanced {
  display: grid;
  gap: 8px;
}

.task-advanced > summary {
  cursor: pointer;
  list-style: none;
}

.task-advanced > summary::-webkit-details-marker {
  display: none;
}

.task-advanced > summary::before {
  content: '▸';
  display: inline-block;
  margin-right: 6px;
  color: var(--text-4);
}

.task-advanced[open] > summary::before {
  content: '▾';
}

.task-pane__bar {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 52px;
  padding: 10px 14px 10px 18px;
  border-bottom: 1px solid var(--border);
  background: var(--panel);
}

.task-pane__title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 19px;
  font-weight: 520;
  letter-spacing: -0.01em;
}

.task-pane__title svg {
  color: var(--accent);
}

.task-pane__spacer {
  flex: 1;
}

.task-pane__body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: grid;
  align-content: start;
  gap: 18px;
  padding: 18px;
}

.task-pane__foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 12px 18px;
  border-top: 1px solid var(--border);
  background: var(--panel);
}

.task-section {
  display: grid;
  gap: 9px;
}

.task-section + .task-section {
  padding-top: 16px;
  border-top: 1px solid var(--border-subtle);
}

.task-section__head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 20px;
}

.task-section__label {
  margin-right: auto;
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  cursor: help;
}

.task-hint {
  display: inline-flex;
  align-items: center;
  color: var(--text-4);
  cursor: help;
  transition: color var(--t-micro) var(--ease-out);
}

.task-hint:hover {
  color: var(--text-2);
}

.task-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0 2px;
  border: 0;
  background: transparent;
  color: var(--link);
  font: inherit;
  font-size: var(--fs-2xs);
  font-weight: 560;
  cursor: pointer;
}

.task-link:hover {
  text-decoration: underline;
  text-underline-offset: 2px;
}

.task-choice {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 6px;
}

.task-choice__btn {
  display: flex;
  align-items: center;
  gap: 7px;
  min-height: 38px;
  padding: 0 11px;
  border: 1px solid var(--border);
  border-radius: 0;
  background: var(--surface);
  color: var(--text-2);
  font: inherit;
  font-size: var(--fs-sm);
  cursor: pointer;
  text-align: left;
  transition:
    background-color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.task-choice__btn:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}

.task-choice__btn.is-active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--text-1);
  box-shadow: inset 3px 0 0 var(--accent);
}

.task-choice__btn.is-active :deep(svg) {
  color: var(--accent);
}

.task-choice__btn:focus-visible,
.task-chip:focus-visible,
.task-link:focus-visible,
.task-btn:focus-visible,
.task-icon-btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

.task-choice__name {
  flex: 1;
  font-weight: 600;
}

.task-choice__code {
  color: var(--text-4);
  font-size: var(--fs-2xs);
}

.task-field {
  display: grid;
  gap: 6px;
}

.task-field__label {
  color: var(--text-3);
  font-size: var(--fs-xs);
  font-weight: 560;
  cursor: help;
}

.task-control {
  width: 100%;
  min-height: 88px;
  border-radius: 0;
  resize: vertical;
}

.task-btn {
  border-radius: 0;
}

.task-icon-btn {
  width: 30px;
  height: 30px;
  border-radius: 0;
}

.task-sheetbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.sheet-import__input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}

.task-file {
  display: flex;
  align-items: center;
  gap: 7px;
  min-height: 34px;
  padding: 0 10px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-2);
  font-size: var(--fs-xs);
}

.task-file__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 260px;
}

.task-panel-groups {
  display: grid;
  gap: 10px;
}

.task-panel-group {
  display: grid;
  grid-template-columns: 64px minmax(0, 1fr);
  align-items: start;
  gap: 8px;
}

.task-group-label {
  padding-top: 5px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 560;
  cursor: help;
}

.task-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.task-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 28px;
  padding: 0 9px;
  border: 1px solid var(--border);
  border-radius: 0;
  background: var(--surface);
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-xs);
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}

.task-chip:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}

.task-chip.is-active {
  border-color: var(--ink);
  background: var(--ink);
  color: var(--on-ink);
}

.task-chip__dim {
  opacity: 0.65;
  font-size: 10px;
}

.task-option--full {
  grid-column: 1 / -1;
  display: grid;
  gap: 6px;
}

.task-db-input {
  display: flex;
  gap: 6px;
  align-items: center;
}

.task-db-input .input {
  flex: 1;
  min-width: 0;
}

.task-loading {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 28px;
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.task-inline-error,
.task-error {
  margin: 0;
}

.task-inline-error {
  color: var(--st-fail-text);
  font-size: var(--fs-xs);
}
</style>
