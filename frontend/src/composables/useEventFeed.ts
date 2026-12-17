import { computed, ref } from 'vue'
import { api } from '../api'
import type { TaskEvent } from '../types'
import { useLatestRequest } from './useLatestRequest'

export interface EventFeedOptions {
  taskId?: string
  planId?: string
  pageLimit?: number
  /** Number of newest events rendered in the timeline. */
  displayLimit?: number
  /** Maximum pages fetched in one refresh loop (safety guard). */
  maxPages?: number
}

/**
 * Cursor-based event feed for task/plan detail timelines.
 *
 * `/api/v1/events` returns events in ascending `seq` order and accepts
 * `after`. The feed follows `last_seq` across pages for the first load, then
 * only requests events after the stored cursor on subsequent refreshes. A
 * generation guard makes sure an older refresh never overwrites newer data.
 * Rendering keeps the newest `displayLimit` events with an explicit "load
 * older" affordance so long tasks never lose their latest state.
 */
export function useEventFeed(options: EventFeedOptions) {
  const pageLimit = Math.max(1, Math.min(options.pageLimit ?? 200, 500))
  const maxPages = Math.max(1, options.maxPages ?? 500)
  const requestGuard = useLatestRequest()

  const events = ref<TaskEvent[]>([])
  const total = ref(0)
  const cursor = ref(0)
  const initialized = ref(false)
  const displayLimit = ref(Math.max(1, options.displayLimit ?? 200))
  const bySeq = new Map<number, TaskEvent>()

  const visibleEvents = computed(() => events.value.slice(0, displayLimit.value))
  const hasMoreOlder = computed(() => events.value.length > displayLimit.value)

  function scopeParams(): { task_id?: string; plan_id?: string } {
    if (options.taskId) return { task_id: options.taskId }
    if (options.planId) return { plan_id: options.planId }
    return {}
  }

  function reset(): void {
    requestGuard.invalidate()
    bySeq.clear()
    events.value = []
    total.value = 0
    cursor.value = 0
    initialized.value = false
    displayLimit.value = Math.max(1, options.displayLimit ?? 200)
  }

  function loadOlder(): void {
    displayLimit.value += pageLimit
  }

  /**
   * Fetch all missing events from the current cursor. Returns newly fetched
   * events (useful for feeding the shared step store) or `[]` when a newer
   * request superseded this one.
   */
  async function refresh(): Promise<TaskEvent[]> {
    const token = requestGuard.next()
    let after = initialized.value ? cursor.value : 0
    let lastCursor = after
    const fetched: TaskEvent[] = []
    for (let page = 0; page < maxPages; page += 1) {
      const body = await api.listEvents({
        ...scopeParams(),
        after,
        limit: pageLimit,
      })
      if (!requestGuard.isCurrent(token)) return []
      for (const event of body.events) {
        bySeq.set(event.seq, event)
        fetched.push(event)
      }
      if (body.events.length) {
        const lastSeq = Number(body.events[body.events.length - 1]?.seq ?? after)
        lastCursor = Math.max(
          lastCursor,
          Number(body.last_seq ?? 0),
          Number.isFinite(lastSeq) ? lastSeq : 0,
        )
        after = lastCursor
        if (body.events.length < pageLimit) break
      } else {
        if (Number(body.last_seq ?? 0) > lastCursor) {
          lastCursor = Number(body.last_seq)
        }
        break
      }
    }
    if (!requestGuard.isCurrent(token)) return []
    cursor.value = lastCursor
    initialized.value = true
    const sorted = Array.from(bySeq.values()).sort((a, b) => b.seq - a.seq)
    events.value = sorted
    total.value = sorted.length
    return fetched
  }

  return {
    events,
    visibleEvents,
    total,
    cursor,
    initialized,
    displayLimit,
    hasMoreOlder,
    loadOlder,
    reset,
    refresh,
  }
}
