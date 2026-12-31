<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import Icon from './Icon.vue'
import { useToast } from '../composables/useToast'

const props = withDefaults(defineProps<{ value: string; label?: string }>(), {
  label: 'ID',
})
const toast = useToast()
const copied = ref(false)
let resetTimer: ReturnType<typeof setTimeout> | undefined

async function copy() {
  try {
    await navigator.clipboard.writeText(props.value)
    copied.value = true
    if (resetTimer) clearTimeout(resetTimer)
    resetTimer = setTimeout(() => {
      copied.value = false
      resetTimer = undefined
    }, 1600)
    toast.ok('已复制到剪贴板')
  } catch {
    toast.err('复制失败，请手动选择文本')
  }
}

onBeforeUnmount(() => {
  if (resetTimer) clearTimeout(resetTimer)
})
</script>

<template>
  <button
    class="icon-btn copy-btn"
    :class="{ 'copy-btn--copied': copied }"
    type="button"
    :aria-label="`复制${label}`"
    :title="copied ? '已复制' : `复制${label}`"
    @click.stop="copy"
  >
    <Icon :name="copied ? 'check' : 'copy'" :size="13" />
  </button>
</template>

<style scoped>
.copy-btn {
  width: 28px;
  height: 28px;
  border-color: var(--border);
  border-radius: var(--r-sm);
  background: var(--surface);
  color: var(--text-3);
}

.copy-btn:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--accent);
}

.copy-btn--copied,
.copy-btn--copied:hover {
  border-color: var(--st-ok-line);
  background: var(--st-ok-bg);
  color: var(--st-ok-text);
}

@media (max-width: 640px) {
  .copy-btn {
    width: 38px;
    height: 38px;
  }
}
</style>
