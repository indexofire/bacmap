/**
 * 全局「提交任务」抽屉（v1.10.102）。
 *
 * 抽屉由 AppShell 挂载一次，任一页面都能在**当前页**打开并预填（任务页：空白；
 * 特征库页：curate + pathogen），创建后的回调由打开方决定（任务页跳详情，特征库页提示）。
 * `seq` 每次打开递增，抽屉据此在 open 变化时重新应用 `initial`。
 */
import { computed, reactive } from 'vue'

export interface TaskDrawerInitial {
  taskType?: 'analyze' | 'curate'
  scope?: Record<string, unknown>
}

export interface OpenTaskDrawerOptions extends TaskDrawerInitial {
  onCreated?: (id: string) => void
}

interface DrawerState {
  open: boolean
  seq: number
  initial: TaskDrawerInitial
  onCreated: ((id: string) => void) | null
}

const state = reactive<DrawerState>({ open: false, seq: 0, initial: {}, onCreated: null })

export function useTaskDrawer() {
  const open = computed(() => state.open)
  const initial = computed(() => state.initial)
  const seq = computed(() => state.seq)

  function openTaskDrawer(options: OpenTaskDrawerOptions = {}) {
    state.initial = { taskType: options.taskType, scope: options.scope }
    state.onCreated = options.onCreated ?? null
    state.seq += 1
    state.open = true
  }

  function closeTaskDrawer() {
    state.open = false
    state.onCreated = null
  }

  function notifyCreated(id: string) {
    state.open = false
    const callback = state.onCreated
    state.onCreated = null
    callback?.(id)
  }

  return { open, initial, seq, openTaskDrawer, closeTaskDrawer, notifyCreated }
}
