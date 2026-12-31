<script setup lang="ts">
/**
 * Self-authored floating popover positioned via @floating-ui/dom.
 * Handles Escape, outside click, automatic viewport flip/shift, and
 * restores focus to the trigger element when dismissed.
 */
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { autoUpdate, computePosition, flip, offset, shift, type Placement } from '@floating-ui/dom'

const props = withDefaults(
  defineProps<{
    placement?: Placement
    offsetPx?: number
    label?: string
    role?: string
  }>(),
  {
    placement: 'bottom-end',
    offsetPx: 8,
    label: '菜单',
    role: 'menu',
  },
)

const open = ref(false)
const triggerWrap = ref<HTMLElement | null>(null)
const panelEl = ref<HTMLElement | null>(null)
const panelStyle = ref<Record<string, string>>({
  position: 'fixed',
  top: '0px',
  left: '0px',
})

let stopAutoUpdate: (() => void) | null = null
let openSeq = 0
let unmounted = false

function triggerTarget(): HTMLElement | null {
  const wrap = triggerWrap.value
  if (!wrap) return null
  return (wrap.firstElementChild as HTMLElement | null) ?? wrap
}

async function updatePosition(seq = openSeq) {
  const reference = triggerTarget()
  const floating = panelEl.value
  if (!reference || !floating) return
  const pos = await computePosition(reference, floating, {
    strategy: 'fixed',
    placement: props.placement,
    middleware: [offset(props.offsetPx), flip({ padding: 12 }), shift({ padding: 12 })],
  })
  if (unmounted || !open.value || seq !== openSeq) return
  panelStyle.value = {
    position: 'fixed',
    top: `${Math.round(pos.y)}px`,
    left: `${Math.round(pos.x)}px`,
  }
}

function cleanup() {
  stopAutoUpdate?.()
  stopAutoUpdate = null
  window.removeEventListener('keydown', onKeyDown, true)
  document.removeEventListener('pointerdown', onPointerDown, true)
}

function close(restoreFocus = false) {
  if (!open.value) return
  open.value = false
  if (restoreFocus) {
    const el = triggerTarget()
    el?.focus()
  }
}

function toggle() {
  open.value = !open.value
}

function onKeyDown(event: KeyboardEvent) {
  if (!open.value) return
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    close(true)
  }
}

function onPointerDown(event: PointerEvent) {
  if (!open.value) return
  const target = event.target as Node | null
  if (!target) return
  if (triggerWrap.value?.contains(target)) return
  if (panelEl.value?.contains(target)) return
  close(false)
}

watch(open, async (isOpen) => {
  const seq = ++openSeq
  cleanup()
  if (!isOpen) return
  await nextTick()
  if (unmounted || !open.value || seq !== openSeq) return
  const reference = triggerTarget()
  const floating = panelEl.value
  if (!reference || !floating) return
  await updatePosition(seq)
  if (unmounted || !open.value || seq !== openSeq) return
  stopAutoUpdate = autoUpdate(reference, floating, () => {
    void updatePosition(seq)
  })
  window.addEventListener('keydown', onKeyDown, true)
  document.addEventListener('pointerdown', onPointerDown, true)
})

onBeforeUnmount(() => {
  unmounted = true
  openSeq += 1
  cleanup()
})

defineExpose({ open, close, toggle })
</script>

<template>
  <span ref="triggerWrap" class="popover-trigger">
    <slot name="trigger" :open="open" :toggle="toggle" :close="close" />
  </span>
  <Teleport to="body">
    <div
      v-if="open"
      ref="panelEl"
      class="popover-panel"
      :style="panelStyle"
      :role="role"
      :aria-label="label"
    >
      <slot :close="close" />
    </div>
  </Teleport>
</template>

<style scoped>
.popover-trigger {
  display: inline-flex;
  align-items: center;
}
</style>
