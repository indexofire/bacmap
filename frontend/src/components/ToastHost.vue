<script setup lang="ts">
import Icon from './Icon.vue'
import { useToast } from '../composables/useToast'

const toast = useToast()
</script>

<template>
  <div class="toast-stack" aria-live="polite" aria-atomic="false">
    <div
      v-for="item in toast.items"
      :key="item.id"
      class="toast"
      :class="`toast--${item.kind}`"
      role="status"
    >
      <Icon
        class="toast__lead-icon"
        :name="item.kind === 'ok' ? 'check-circle' : item.kind === 'err' ? 'x-circle' : 'alert-circle'"
      />
      <span class="toast__msg">{{ item.message }}</span>
      <button
        class="icon-btn toast__close"
        type="button"
        aria-label="关闭通知"
        title="关闭通知"
        @click="toast.dismiss(item.id)"
      >
        <Icon class="toast__close-icon" name="x" :size="12" />
      </button>
    </div>
  </div>
</template>

<style scoped>
.toast-stack {
  pointer-events: none;
}

.toast {
  pointer-events: auto;
}

.toast--info {
  border-left-color: var(--accent);
}

.toast--info .toast__lead-icon {
  color: var(--accent);
}

.toast__msg {
  flex: 1;
  min-width: 0;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.toast__close {
  flex: none;
  margin: -2px -4px 0 auto;
  color: var(--text-4);
}

.toast__close:hover,
.toast__close:focus-visible {
  color: var(--text-1);
}

.toast__close .toast__close-icon {
  width: 12px;
  height: 12px;
  margin-top: 0;
  color: currentColor;
}
</style>
