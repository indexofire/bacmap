<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { useAuth } from '../composables/useAuth'
import { useToast } from '../composables/useToast'
import type { PanelOption } from '../types'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: []; created: [id: string] }>()

const taskType = ref('analyze')
const samples = ref('')
const scope = ref('')
const busy = ref(false)
const error = ref('')
const panelGroups = ref<Record<string, { label: string; databases: string[] }>>({})
const panelOptions = ref<PanelOption[]>([])
const selectedPanels = ref<string[]>([])
const panelsLoading = ref(false)
const panelsLoaded = ref(false)
const firstField = ref<HTMLSelectElement>()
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
const taskTypeOptions = computed(() =>
  canCurate.value
    ? [
        { value: 'analyze', label: 'analyze · 基因组分析' },
        { value: 'curate', label: 'curate · 本地流行特征库构建' },
      ]
    : [{ value: 'analyze', label: 'analyze · 基因组分析' }],
)
let previousFocus: HTMLElement | null = null

watch(
  () => props.open,
  async (open) => {
    if (open) {
      previousFocus = document.activeElement as HTMLElement | null
      taskType.value = 'analyze'
      samples.value = ''
      scope.value = ''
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
  try {
    const data = await api.selectionPanels()
    panelGroups.value = data.panel_groups
    panelOptions.value = data.panel_options
    selectedPanels.value = Object.values(data.panels).flat()
    panelsLoaded.value = true
  } catch {
    // 旧服务端没有选择接口：沿用管理员默认值（空选择）。
    panelGroups.value = {}
    panelOptions.value = []
    selectedPanels.value = []
  } finally {
    panelsLoading.value = false
  }
}

function panelOption(name: string): PanelOption | undefined {
  return panelOptions.value.find((item) => item.name === name)
}

function togglePanel(name: string, event: Event) {
  const checked = (event.target as HTMLInputElement).checked
  if (checked && !selectedPanels.value.includes(name)) {
    selectedPanels.value = [...selectedPanels.value, name]
  } else if (!checked) {
    selectedPanels.value = selectedPanels.value.filter((item) => item !== name)
  }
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
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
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
    const task = await api.submitTask(payload)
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
      <aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="task-drawer-title">
        <div class="drawer__head">
          <div>
            <h2 id="task-drawer-title" class="drawer__title">提交任务</h2>
            <p class="card__hint" style="margin-top: 2px">
              提交后<strong>立即进入运行队列</strong>；若要先审阅参数再执行，请让智能体创建计划，
              在「计划」页确认后由服务端提交。
            </p>
          </div>
          <button class="icon-btn" type="button" aria-label="关闭" :disabled="busy" @click="emit('close')">
            <Icon name="x" />
          </button>
        </div>

        <form class="drawer__body form" @submit.prevent="submit">
          <div class="field">
            <label class="field__label" for="task-type">任务类型</label>
            <select
              id="task-type"
              ref="firstField"
              v-model="taskType"
              class="select"
              :disabled="!canSubmit"
            >
              <option v-for="option in taskTypeOptions" :key="option.value" :value="option.value">
                {{ option.label }}
              </option>
            </select>
            <p v-if="!canSubmit" class="field__hint">当前账号无提交任务权限（需要 task.submit）。</p>
            <p v-else-if="!canCurate" class="field__hint">
              普通用户仅可提交 analyze 任务；curate 需要分析员、研究员或管理员角色。
            </p>
            <p v-else class="field__hint">analyze 逐样本走分析管线；curate 构建本地流行特征库。</p>
          </div>

          <div v-if="taskType === 'analyze'" class="field">
            <label class="field__label" for="task-samples">
              样本列表
              <span class="field__optional">逗号或换行分隔</span>
            </label>
            <textarea
              id="task-samples"
              v-model="samples"
              class="textarea textarea--mono"
              rows="5"
              placeholder="SAM-TYP-001, SAM-TYP-002"
            />
            <p class="field__hint">样本必须已在 samples.tsv 登记；目录直入请使用 CLI/MCP。</p>
          </div>

          <div v-if="taskType === 'analyze'" class="field">
            <label class="field__label">
              筛查数据库
              <span class="field__optional">毒力 / 耐药 / 质粒，可多选</span>
            </label>
            <p v-if="panelsLoading" class="field__hint">正在读取数据库目录…</p>
            <div v-else-if="Object.keys(panelGroups).length" class="panel-picker">
              <div v-for="(group, key) in panelGroups" :key="key" class="panel-picker__group">
                <span class="panel-picker__label">{{ group.label }}</span>
                <label
                  v-for="name in group.databases"
                  :key="name"
                  class="panel-picker__item"
                  :title="panelOption(name)?.description || name"
                >
                  <input
                    type="checkbox"
                    :value="name"
                    :checked="selectedPanels.includes(name)"
                    @change="togglePanel(name, $event)"
                  />
                  <span class="mono">{{ name }}</span>
                  <span v-if="panelOption(name)?.installed === false" class="panel-picker__warn">
                    未安装
                  </span>
                </label>
              </div>
            </div>
            <p v-else class="field__hint">
              服务端没有返回数据库选项，将使用管理员默认值。
            </p>
            <p class="field__hint">
              默认值由管理员在「数据库管理」中设置；这里的选择只影响本次任务。
            </p>
          </div>

          <div v-if="taskType === 'curate'" class="field">
            <label class="field__label" for="task-scope">
              scope
              <span class="field__optional">JSON 对象，可选</span>
            </label>
            <textarea
              id="task-scope"
              v-model="scope"
              class="textarea textarea--mono"
              rows="5"
              placeholder='{"pathogen": "Salmonella"}'
              spellcheck="false"
            />
            <p class="field__hint">用于筛选构建范围；留空表示全部已登记病原。</p>
          </div>

          <div v-if="error" class="form-error" role="alert">{{ error }}</div>
        </form>

        <div class="drawer__foot">
          <button class="btn btn--ghost" type="button" :disabled="busy" @click="emit('close')"><Icon name="x" />
            取消
          </button>
          <button class="btn btn--primary" type="button" :disabled="busy || !canSubmit" @click="submit">
            <span v-if="busy" class="spinner" />
            <Icon v-else name="plus" />
            {{ busy ? '提交中…' : '提交任务' }}
          </button>
        </div>
      </aside>
    </template>
  </Teleport>
</template>

<style scoped>
.panel-picker {
  display: grid;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-control);
  background: var(--surface-inset);
}
.panel-picker__group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
}
.panel-picker__label {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.04em;
  min-width: 74px;
}
.panel-picker__item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: var(--fs-xs);
  color: var(--text-2);
}
.panel-picker__warn {
  color: var(--st-fail, #c0392b);
  font-size: var(--fs-2xs);
}
</style>
