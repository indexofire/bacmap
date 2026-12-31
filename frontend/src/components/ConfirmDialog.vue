<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'

/**
 * Shared confirmation / reason dialog replacing native confirm()/prompt().
 * Supports an optional reason textarea (v-model:reason), busy lock, Escape
 * cancel, focus restoration, and explicit destructive styling.
 */
const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    message?: string
    detail?: string
    confirmLabel?: string
    cancelLabel?: string
    danger?: boolean
    busy?: boolean
    showReason?: boolean
    reason?: string
    reasonLabel?: string
    reasonPlaceholder?: string
    reasonRequired?: boolean
    reasonSingleLine?: boolean
    reasonInputType?: 'text' | 'password'
    reasonMinLength?: number
  }>(),
  {
    message: '',
    detail: '',
    confirmLabel: '确定',
    cancelLabel: '取消',
    danger: false,
    busy: false,
    showReason: false,
    reason: '',
    reasonLabel: '原因',
    reasonPlaceholder: '',
    reasonRequired: false,
    reasonSingleLine: false,
    reasonInputType: 'text',
    reasonMinLength: 0,
  },
)

const emit = defineEmits<{
  confirm: []
  cancel: []
  'update:reason': [value: string]
}>()

const titleId = `confirm-title-${Math.random().toString(36).slice(2, 8)}`
const reasonEl = ref<HTMLTextAreaElement | HTMLInputElement>()
const confirmEl = ref<HTMLButtonElement>()
const reasonInvalid = computed(() => {
  if (!props.reasonRequired) return false
  const minimum = Math.max(1, props.reasonMinLength)
  return props.reason.trim().length < minimum
})
let previousFocus: HTMLElement | null = null

function cancel() {
  if (props.busy) return
  emit('cancel')
}

function confirm() {
  if (props.busy) return
  if (reasonInvalid.value) return
  emit('confirm')
}

function onKeydown(event: KeyboardEvent) {
  if (!props.open || event.key !== 'Escape') return
  event.stopPropagation()
  cancel()
}

watch(
  () => props.open,
  async (open) => {
    if (open) {
      previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
      await nextTick()
      if (props.showReason) reasonEl.value?.focus()
      else confirmEl.value?.focus()
    } else {
      previousFocus?.focus?.({ preventScroll: true })
      previousFocus = null
    }
  },
)

onMounted(() => window.addEventListener('keydown', onKeydown, true))
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown, true))
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="cancel" />
      <div
        class="modal modal--confirm"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="titleId"
        @keydown.esc.stop="cancel"
      >
        <div class="modal__head">
          <h2 :id="titleId" class="modal__title">{{ title }}</h2>
          <button
            class="icon-btn"
            type="button"
            aria-label="关闭"
            :disabled="busy"
            @click="cancel"
          >
            <Icon name="x" :size="15" />
          </button>
        </div>

        <p v-if="message" class="confirm-dialog__message">{{ message }}</p>
        <p v-if="detail" class="form-error confirm-dialog__detail" role="alert">{{ detail }}</p>

        <div v-if="showReason" class="field">
          <label class="field__label" :for="`${titleId}-reason`">
            {{ reasonLabel }}
            <span v-if="!reasonRequired" class="field__optional">可选</span>
          </label>
          <input
            v-if="reasonSingleLine"
            :id="`${titleId}-reason`"
            ref="reasonEl"
            class="input"
            :type="reasonInputType"
            :value="reason"
            :placeholder="reasonPlaceholder"
            :autocomplete="reasonInputType === 'password' ? 'new-password' : 'off'"
            :disabled="busy"
            @input="emit('update:reason', ($event.target as HTMLInputElement).value)"
          />
          <textarea
            v-else
            :id="`${titleId}-reason`"
            ref="reasonEl"
            class="textarea"
            rows="3"
            :value="reason"
            :placeholder="reasonPlaceholder"
            :disabled="busy"
            @input="emit('update:reason', ($event.target as HTMLTextAreaElement).value)"
          />
        </div>

        <div class="form__actions confirm-dialog__foot">
          <button class="btn btn--ghost" type="button" :disabled="busy" @click="cancel">
            <Icon name="x" :size="13" />
            {{ cancelLabel }}
          </button>
          <button
            ref="confirmEl"
            class="btn"
            :class="danger ? 'btn--danger' : 'btn--primary'"
            type="button"
            :disabled="busy || reasonInvalid"
            @click="confirm"
          >
            <span v-if="busy" class="spinner" />
            <Icon v-else :name="danger ? 'ban' : 'check'" :size="13" />
            {{ confirmLabel }}
          </button>
        </div>
      </div>
    </template>
  </Teleport>
</template>

<style scoped>
.confirm-dialog__message {
  margin: 0 0 14px;
  color: var(--text-2);
  font-size: var(--fs-sm);
  line-height: 1.65;
  white-space: pre-wrap;
}

.confirm-dialog__detail {
  margin: 0 0 14px;
}

.confirm-dialog__foot {
  margin-top: 20px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
  justify-content: flex-end;
}
</style>
