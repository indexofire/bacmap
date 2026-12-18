<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { appUrl, fmtBytes } from '../lib/format'
import { useAuth } from '../composables/useAuth'
import { useToast } from '../composables/useToast'
import type { PanelOption, TaskRow } from '../types'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: []; created: [id: string] }>()

type InputMode = 'ids' | 'sheet'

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
const panelsLoading = ref(false)
const panelsLoaded = ref(false)
const panelsError = ref(false)
const firstField = ref<HTMLTextAreaElement>()
const toast = useToast()
const { role, hasPermission, fullAccess } = useAuth()
const canSubmit = computed(() => hasPermission('task.submit'))
// Server rejects curate (and other write task types) from Role.USER; only offer
// task types this principal may actually submit.
const canCurate = computed(
  () =>
    canSubmit.value &&
    (fullAccess.value || (role.value !== '' && role.value !== 'user')),
)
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
  () => props.open,
  async (open) => {
    if (open) {
      previousFocus = document.activeElement as HTMLElement | null
      taskType.value = 'analyze'
      inputMode.value = 'ids'
      samples.value = ''
      scope.value = ''
      sheetFile.value = null
      if (sheetInput.value) sheetInput.value.value = ''
      error.value = ''
      panelsLoaded.value = false
      await loadPanels()
      await nextTick()
      firstField.value?.focus()
    } else {
      previousFocus?.focus()
    }
  },
)

async function loadPanels() {
  panelsLoading.value = true
  panelsError.value = false
  try {
    const data = await api.selectionPanels()
    panelGroups.value = data.panel_groups
    panelOptions.value = data.panel_options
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
    // 旧服务端没有选择接口：沿用管理员默认值（空选择）。
    panelGroups.value = {}
    panelOptions.value = []
    defaultPanels.value = []
    selectedPanels.value = []
    panelsError.value = true
  } finally {
    panelsLoading.value = false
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
  busy.value = true
  error.value = ''
  try {
    let task: TaskRow
    if (taskType.value === 'analyze' && inputMode.value === 'sheet' && sheetFile.value) {
      task = await api.importSampleSheet(
        sheetFile.value,
        panelsLoaded.value ? selectedPanels.value : undefined,
      )
    } else {
      const payload: {
        task_type: string
        samples: string
        scope: string
        panel_databases?: string[]
      } = {
        task_type: taskType.value,
        samples: samples.value,
        scope: scope.value,
      }
      if (panelsLoaded.value) payload.panel_databases = selectedPanels.value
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
      <aside class="drawer drawer--task" role="dialog" aria-modal="true" aria-labelledby="task-drawer-title">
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
          </template>

          <section v-if="taskType === 'curate'" class="task-section task-field">
            <label
              class="task-field__label"
              for="task-scope"
              title="可选 JSON 对象；按 pathogen/strains 等筛选构建范围；留空表示全部已登记病原。"
            >
              scope <span class="mono">JSON · 可选</span>
            </label>
            <textarea
              id="task-scope"
              v-model="scope"
              class="textarea textarea--mono task-control"
              rows="6"
              placeholder='{"pathogen": "Salmonella"}'
              spellcheck="false"
              title="可选筛选 JSON，例如 {&quot;pathogen&quot;:&quot;Salmonella&quot;}；留空表示全部已登记病原。"
            />
          </section>

          <div v-if="error" class="form-error task-error" role="alert">{{ error }}</div>
        </form>

        <div class="task-pane__foot">
          <button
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
            class="btn btn--primary task-btn"
            type="button"
            :disabled="busy || !canSubmit"
            :title="submitTitle"
            @click="submit"
          >
            <span v-if="busy" class="spinner" />
            <Icon v-else name="plus" :size="14" />
            {{ busy ? '提交中…' : '提交任务' }}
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
}

.task-pane__bar {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 44px;
  padding: 6px 10px 6px 14px;
  border-bottom: 1px solid var(--border);
}

.task-pane__title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--text-1);
  font-size: var(--fs-label);
  font-weight: 600;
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
  gap: 16px;
  padding: 14px;
}

.task-pane__foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 10px 14px;
  border-top: 1px solid var(--border);
}

.task-section {
  display: grid;
  gap: 8px;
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
  letter-spacing: 0.06em;
  text-transform: uppercase;
  cursor: help;
}

.task-hint {
  display: inline-flex;
  align-items: center;
  color: var(--text-4);
  cursor: help;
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
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-2xs);
  cursor: pointer;
}

.task-link:hover {
  color: var(--text-1);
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
  padding: 0 10px;
  border: 1px solid var(--border);
  border-radius: 0;
  background: var(--surface-soft);
  color: var(--text-2);
  font: inherit;
  font-size: var(--fs-label);
  cursor: pointer;
  text-align: left;
  transition:
    background-color var(--t-micro) ease-out,
    border-color var(--t-micro) ease-out,
    color var(--t-micro) ease-out;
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

.task-choice__btn:focus-visible,
.task-chip:focus-visible,
.task-link:focus-visible,
.task-btn:focus-visible,
.task-icon-btn:focus-visible {
  outline: none;
  box-shadow: 0 0 0 3px var(--focus-ring);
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
  background: var(--surface-soft);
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
  gap: 8px;
}

.task-panel-group {
  display: grid;
  grid-template-columns: 64px minmax(0, 1fr);
  align-items: start;
  gap: 8px;
}

.task-group-label {
  padding-top: 5px;
  color: var(--text-4);
  font-size: var(--fs-2xs);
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
  background: var(--surface-soft);
  color: var(--text-3);
  font: inherit;
  font-size: var(--fs-xs);
  cursor: pointer;
  transition:
    background-color var(--t-micro) ease-out,
    border-color var(--t-micro) ease-out,
    color var(--t-micro) ease-out;
}

.task-chip:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}

.task-chip.is-active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--text-1);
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
  color: var(--st-fail-text, #c0392b);
  font-size: var(--fs-xs);
}

</style>
