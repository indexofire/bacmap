import { onBeforeUnmount, ref, watch } from 'vue'
import type { ChatPageContext } from '../types'

/**
 * 视图主动发布的富页面上下文（filters / selected_ids / summary / data_class）。
 * 单例保存当前挂载视图的上下文，视图卸载时仅清理自己发布的版本，避免路由切换竞态。
 */
export const livePageContext = ref<ChatPageContext | null>(null)

let nextOwnerId = 0
let activeOwner = 0

export function publishPageContext(getter: () => ChatPageContext | null): () => void {
  const ownerId = ++nextOwnerId
  let disposed = false

  const stop = watch(
    getter,
    (next) => {
      if (disposed) return
      if (next) {
        activeOwner = ownerId
        livePageContext.value = next
      } else if (activeOwner === ownerId) {
        livePageContext.value = null
      }
    },
    { immediate: true },
  )

  const cleanup = () => {
    if (disposed) return
    disposed = true
    stop()
    if (activeOwner === ownerId) {
      livePageContext.value = null
    }
  }

  onBeforeUnmount(cleanup)
  return cleanup
}
