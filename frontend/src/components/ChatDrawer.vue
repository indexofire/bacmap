<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useChat } from '../composables/useChat'
import { safeGetStorage, safeSetStorage } from '../lib/storage'
import ChatWorkspace from './ChatWorkspace.vue'

/**
 * AI 助手侧栏容器（唯一的浮层宿主）。
 *
 * 设计约定（v1.10.62 走查后收敛）：
 * - 一致的心智模型：**所有宽度下都是浮层**，不再在 ≥1200px 挤压主内容
 *   （旧实现给 `.main` 加 margin-right，1440 宽的表格列被压到换行断词）；
 * - 可拖动改宽（360–720px，记忆在 localStorage），键盘 ←/→ 也能调；
 * - Esc 关闭、打开即聚焦输入框、关闭后焦点回到触发按钮；窄屏按 dialog 处理
 *   并锁滚动；过渡动画遵守 prefers-reduced-motion。
 */
const chat = useChat()

const WIDTH_KEY = 'bacmap-chat-drawer-width'
const MIN_WIDTH = 360
const MAX_WIDTH = 720
const NARROW_QUERY = '(max-width: 1199px)'
// 只有内容区能容下「侧栏 + 助手」时才推挤主内容（≥1740px）；
// 1280/1440 一律浮层，避免表格列被压到断词。
const WIDE_QUERY = '(min-width: 1740px)'

function clampWidth(value: number): number {
  return Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, Math.round(value)))
}

const storedWidth = Number(safeGetStorage(WIDTH_KEY) ?? '')
const width = ref(clampWidth(Number.isFinite(storedWidth) && storedWidth > 0 ? storedWidth : 420))
const isNarrow = ref(window.matchMedia(NARROW_QUERY).matches)
const isWide = ref(window.matchMedia(WIDE_QUERY).matches)
const resizing = ref(false)

let restoreFocusTo: HTMLElement | null = null
let narrowQuery: MediaQueryList | null = null
let wideQuery: MediaQueryList | null = null
let stopResize: (() => void) | null = null

const panelStyle = computed(() => (isNarrow.value ? {} : { width: `${width.value}px` }))

function close() {
  chat.setDrawer(false)
}

async function focusComposer() {
  await nextTick()
  const el = document.querySelector<HTMLTextAreaElement>('.chat-dock__panel textarea')
  el?.focus({ preventScroll: true })
}

function onNarrowChange(event: MediaQueryListEvent) {
  isNarrow.value = event.matches
  syncScrollLock()
}

function onWideChange(event: MediaQueryListEvent) {
  isWide.value = event.matches
  syncPush()
}

/** 宽屏时把主内容让出助手宽度（CSS 变量驱动，避免直接改布局类名）。 */
function syncPush() {
  const push = chat.drawerOpen.value && !isNarrow.value && isWide.value
  document.documentElement.style.setProperty('--chat-dock-push', push ? `${width.value}px` : '0px')
}

function syncScrollLock() {
  const lock = chat.drawerOpen.value && isNarrow.value
  document.body.style.overflow = lock ? 'hidden' : ''
}

function applyWidth(value: number) {
  width.value = clampWidth(value)
  syncPush()
}

function resetWidth() {
  applyWidth(420)
  safeSetStorage(WIDTH_KEY, String(width.value))
}

function onResizeStart(event: PointerEvent) {
  if (isNarrow.value) return
  event.preventDefault()
  stopResize?.()
  resizing.value = true
  const startX = event.clientX
  const startWidth = width.value
  const target = event.currentTarget as HTMLElement
  target.setPointerCapture?.(event.pointerId)

  const onMove = (move: PointerEvent) => {
    applyWidth(startWidth + (startX - move.clientX))
  }
  const cleanup = () => {
    resizing.value = false
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    window.removeEventListener('pointercancel', onUp)
    if (stopResize === cleanup) stopResize = null
  }
  const onUp = () => {
    safeSetStorage(WIDTH_KEY, String(width.value))
    cleanup()
  }
  stopResize = cleanup
  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
  window.addEventListener('pointercancel', onUp)
}

function onResizeKey(event: KeyboardEvent) {
  if (isNarrow.value) return
  const step = event.shiftKey ? 64 : 16
  if (event.key === 'ArrowLeft') {
    event.preventDefault()
    applyWidth(width.value + step)
  } else if (event.key === 'ArrowRight') {
    event.preventDefault()
    applyWidth(width.value - step)
  } else if (event.key === 'Home') {
    event.preventDefault()
    applyWidth(MIN_WIDTH)
  } else if (event.key === 'End') {
    event.preventDefault()
    applyWidth(MAX_WIDTH)
  } else {
    return
  }
  safeSetStorage(WIDTH_KEY, String(width.value))
}

function hasHigherOverlayOpen(): boolean {
  const overlays = document.querySelectorAll<HTMLElement>(
    '[role="dialog"], [aria-modal="true"], .colmenu__pop, .dag-preview',
  )
  for (const el of overlays) {
    if (el.id === 'chat-dock-panel') continue
    if (el.offsetParent !== null || getComputedStyle(el).position === 'fixed') {
      return true
    }
  }
  return false
}

function onKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape' || event.defaultPrevented || !chat.drawerOpen.value) return
  if (hasHigherOverlayOpen()) return
  close()
}

watch(
  () => chat.drawerOpen.value,
  async (open) => {
    syncScrollLock()
    syncPush()
    if (open) {
      restoreFocusTo =
        document.activeElement instanceof HTMLElement ? document.activeElement : null
      await focusComposer()
    } else {
      const target =
        restoreFocusTo ?? document.querySelector<HTMLElement>('.chat-toggle')
      restoreFocusTo = null
      target?.focus?.({ preventScroll: true })
    }
  },
)

onMounted(() => {
  narrowQuery = window.matchMedia(NARROW_QUERY)
  narrowQuery.addEventListener('change', onNarrowChange)
  wideQuery = window.matchMedia(WIDE_QUERY)
  wideQuery.addEventListener('change', onWideChange)
  window.addEventListener('keydown', onKeydown)
  if (chat.drawerOpen.value) void focusComposer()
  syncScrollLock()
  syncPush()
})

onBeforeUnmount(() => {
  stopResize?.()
  narrowQuery?.removeEventListener('change', onNarrowChange)
  wideQuery?.removeEventListener('change', onWideChange)
  window.removeEventListener('keydown', onKeydown)
  document.body.style.overflow = ''
  document.documentElement.style.setProperty('--chat-dock-push', '0px')
})
</script>

<template>
  <Teleport to="body">
    <Transition name="chat-dock">
      <div
        v-if="chat.drawerOpen.value"
        class="chat-dock"
        :class="{ 'chat-dock--narrow': isNarrow, 'chat-dock--resizing': resizing }"
      >
        <div class="chat-dock__scrim" aria-hidden="true" @click="close" />
        <aside
          id="chat-dock-panel"
          class="chat-dock__panel"
          :style="panelStyle"
          role="dialog"
          :aria-modal="isNarrow ? 'true' : undefined"
          aria-label="AI 助手"
        >
          <div
            v-if="!isNarrow"
            class="chat-dock__resizer"
            role="separator"
            aria-orientation="vertical"
            :aria-valuenow="width"
            :aria-valuemin="MIN_WIDTH"
            :aria-valuemax="MAX_WIDTH"
            aria-label="调整助手宽度"
            tabindex="0"
            title="拖动或 ←/→ 调整宽度（双击复位）"
            @pointerdown="onResizeStart"
            @keydown="onResizeKey"
            @dblclick="resetWidth"
          />
          <ChatWorkspace mode="drawer" @close="close" />
        </aside>
      </div>
    </Transition>
  </Teleport>
</template>

<style scoped>
.chat-dock {
  position: fixed;
  inset: 0;
  z-index: 60;
  pointer-events: none;
}
.chat-dock__scrim {
  display: none;
}
.chat-dock__panel {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  height: 100dvh;
  display: flex;
  flex-direction: column;
  min-width: 0;
  pointer-events: auto;
  background: var(--panel);
  border-left: 1px solid var(--border);
  border-radius: 0;
  box-shadow: var(--chat-panel-shadow, var(--shadow-pop));
}
.chat-dock--resizing .chat-dock__panel {
  user-select: none;
}
.chat-dock--resizing :deep(iframe) {
  pointer-events: none;
}
.chat-dock__resizer {
  position: absolute;
  top: 0;
  bottom: 0;
  left: -3px;
  width: 7px;
  cursor: col-resize;
  background: transparent;
  z-index: 2;
  touch-action: none;
}
.chat-dock__resizer::after {
  content: '';
  position: absolute;
  top: 50%;
  left: 2px;
  width: 2px;
  height: 48px;
  transform: translateY(-50%);
  border-radius: 999px;
  background: var(--border-strong);
  opacity: 0;
  transition:
    opacity var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}
.chat-dock__resizer:hover::after,
.chat-dock__resizer:focus-visible::after,
.chat-dock--resizing .chat-dock__resizer::after {
  opacity: 1;
}
.chat-dock__resizer:focus-visible::after,
.chat-dock--resizing .chat-dock__resizer::after {
  background: var(--accent);
}
.chat-dock__resizer:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: -1px;
}

.chat-dock-enter-active,
.chat-dock-leave-active {
  transition:
    opacity var(--t-panel) var(--ease-out),
    transform var(--t-panel) var(--ease-out);
}
.chat-dock-enter-from,
.chat-dock-leave-to {
  opacity: 0;
  transform: translateX(16px);
}

/* 窄屏：全屏 sheet（覆盖顶栏，故顶部自带标题栏）；锁滚动在脚本里。 */
.chat-dock--narrow .chat-dock__scrim {
  display: block;
  position: absolute;
  inset: 0;
  background: var(--scrim);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
}
.chat-dock--narrow .chat-dock__panel {
  top: 0;
  width: 100%;
  border-left: none;
  border-radius: 0;
}
.chat-dock--narrow.chat-dock-enter-from,
.chat-dock--narrow.chat-dock-leave-to {
  transform: translateY(12px);
}

@media (prefers-reduced-motion: reduce) {
  .chat-dock-enter-active,
  .chat-dock-leave-active {
    transition: none;
  }
}
</style>
