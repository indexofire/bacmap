<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { RouterLink } from 'vue-router'
import Icon from './Icon.vue'
import KeyValueEditor from './KeyValueEditor.vue'
import { api } from '../api'
import type { LabResultRow } from '../types'
import { waitForTask } from '../lib/tasks'

const props = defineProps<{
  subjectType: 'isolate' | 'specimen'
  subjectId: string
  initial?: LabResultRow | null
  proposal?: boolean
}>()
const emit = defineEmits<{ saved: [taskId: string]; cancel: [] }>()

const form = ref({
  category: props.initial?.category ?? '',
  test_name: props.initial?.test_name ?? '',
  result: props.initial?.result ?? '',
  unit: props.initial?.unit ?? '',
  method: props.initial?.method ?? '',
  interpretation: props.initial?.interpretation ?? '',
  standard: props.initial?.standard ?? '',
  tested_date: props.initial?.tested_date ?? '',
  tested_by: props.initial?.tested_by ?? '',
  lab: props.initial?.lab ?? '',
  notes: props.initial?.notes ?? '',
})
const extra = ref<Record<string, unknown>>(
  (props.initial?.extra as Record<string, unknown> | undefined) ?? {},
)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const pendingTaskId = ref('')
let unmounted = false

onBeforeUnmount(() => {
  unmounted = true
})

async function submit() {
  if (busy.value || pendingTaskId.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const payload = {
      ...form.value,
      extra: extra.value,
      subject_type: props.subjectType,
      subject_id: props.subjectId,
    }
    if (props.proposal) {
      const params = props.initial?.id
        ? { kind: 'lab_result_update', result_id: props.initial.id, ...payload }
        : {
            kind: 'lab_result',
            strain_id: props.subjectId,
            ...payload,
          }
      await api.proposeWetlab(params)
      emit('saved', '')
      return
    }
    const result = props.initial?.id
      ? await api.updateLabResult(props.initial.id, payload)
      : await api.addLabResult({
          ...payload,
          strain_id: props.subjectType === 'isolate' ? props.subjectId : '',
        })
    const waited = await waitForTask(result.task_id, {
      shouldCancel: () => unmounted,
    })
    if (unmounted) return
    if (waited.outcome === 'succeeded') {
      emit('saved', result.task_id)
    } else if (waited.outcome === 'pending') {
      pendingTaskId.value = waited.taskId
      notice.value = waited.reason
    } else {
      throw new Error(waited.reason)
    }
  } catch (err) {
    if (unmounted) return
    error.value = err instanceof Error ? err.message : '保存化验结果失败'
  } finally {
    if (!unmounted) busy.value = false
  }
}
</script>

<template>
  <form class="card lab-editor" @submit.prevent="submit">
    <div class="card__head lab-editor__head">
      <h3 class="card__title"><Icon name="clipboard-list" /> {{ initial?.id ? '编辑化验结果' : '新增化验结果' }}</h3>
      <span class="lab-editor__subject mono">{{ subjectType === 'isolate' ? '菌株' : '样本' }} {{ subjectId }}</span>
    </div>
    <div class="form lab-editor__body">
      <div class="meta-grid">
        <div class="field">
          <label class="field__label">类别</label>
          <input v-model="form.category" class="input" required placeholder="mic / mngs / 药敏" />
        </div>
        <div class="field">
          <label class="field__label">检验项目</label>
          <input v-model="form.test_name" class="input" required placeholder="meropenem / blaCTX-M" />
        </div>
        <div class="field">
          <label class="field__label">结果</label>
          <input v-model="form.result" class="input" required placeholder="0.25 / positive" />
        </div>
        <div class="field">
          <label class="field__label">单位</label>
          <input v-model="form.unit" class="input" placeholder="mg/L" />
        </div>
        <div class="field">
          <label class="field__label">方法</label>
          <input v-model="form.method" class="input" />
        </div>
        <div class="field">
          <label class="field__label">判读</label>
          <input v-model="form.interpretation" class="input" placeholder="S / I / R" />
        </div>
        <div class="field">
          <label class="field__label">标准</label>
          <input v-model="form.standard" class="input" placeholder="CLSI 2026" />
        </div>
        <div class="field">
          <label class="field__label">检测日期</label>
          <input v-model="form.tested_date" class="input input--mono" placeholder="2026-11-27" />
        </div>
        <div class="field">
          <label class="field__label">检测人</label>
          <input v-model="form.tested_by" class="input" />
        </div>
        <div class="field">
          <label class="field__label">实验室</label>
          <input v-model="form.lab" class="input" />
        </div>
      </div>

      <div class="lab-editor__section">
        <div class="field">
          <label class="field__label">备注</label>
          <textarea v-model="form.notes" class="textarea" rows="2" />
        </div>
        <div class="field">
          <label class="field__label">扩展字段</label>
          <KeyValueEditor v-model="extra" :disabled="busy" />
        </div>
      </div>

      <p v-if="error" class="form-error" role="alert">{{ error }}</p>
      <p v-if="notice" class="lab-editor__notice" role="status">
        {{ notice }}
        <RouterLink v-if="pendingTaskId" class="link-cell" :to="`/tasks/${pendingTaskId}`">
          查看任务 {{ pendingTaskId.slice(0, 12) }}
        </RouterLink>
      </p>

      <div class="form__actions lab-editor__foot">
        <button class="btn btn--ghost" type="button" :disabled="busy" @click="emit('cancel')">
          <Icon name="x" />
          取消
        </button>
        <button class="btn btn--primary" type="submit" :disabled="busy || !!pendingTaskId">
          <span v-if="busy" class="spinner" />
          <Icon v-else name="check" />
          {{ proposal ? '提交修改提案' : '保存化验结果' }}
        </button>
      </div>
    </div>
  </form>
</template>

<style scoped>
.lab-editor {
  background: var(--panel);
  border-color: var(--border);
}

.lab-editor__head {
  padding: 14px 20px;
  border-bottom: 1px solid var(--border-subtle);
}

.lab-editor__subject {
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--surface);
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.lab-editor__body {
  padding: 18px 20px 20px;
}

.lab-editor__section {
  display: grid;
  gap: var(--sp-4);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
}

.lab-editor__notice {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  border: 1px solid var(--border);
  border-left: 3px solid var(--accent);
  border-radius: var(--r-ctl);
  background: var(--surface);
  color: var(--text-2);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.lab-editor__foot {
  margin-top: 4px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
}
</style>
