import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

export function usePolling(
  fn: () => Promise<void> | void,
  intervalMs: number,
  active: () => boolean,
) {
  const busy = ref(false)
  let timer: number | undefined
  let mounted = false
  let stopped = false

  function clearTimer() {
    if (timer !== undefined) {
      window.clearTimeout(timer)
      timer = undefined
    }
  }

  function schedule() {
    if (!mounted || stopped || timer !== undefined || busy.value || !active()) return
    timer = window.setTimeout(tick, intervalMs)
  }

  async function tick() {
    timer = undefined
    if (stopped) return
    if (active() && !busy.value) {
      busy.value = true
      try {
        await fn()
      } catch {
        // 页面自行展示错误；轮询不叠加 toast。
      } finally {
        busy.value = false
      }
    }
    schedule()
  }

  onMounted(() => {
    mounted = true
    stopped = false
    schedule()
  })

  onBeforeUnmount(() => {
    stopped = true
    mounted = false
    clearTimer()
  })

  watch(
    () => active(),
    (on) => {
      if (on) schedule()
      else clearTimer()
    },
  )

  return { busy }
}
