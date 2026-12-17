/**
 * Monotonic request generation guard.
 *
 * API helpers in this app use plain `fetch` without an AbortSignal, so views
 * accept the latest response only by comparing a generation token captured
 * before the request was started. This removes the classic "slow old response
 * overwrites new filter state" race without changing backend endpoints.
 */
export function useLatestRequest() {
  let generation = 0

  function next(): number {
    generation += 1
    return generation
  }

  function isCurrent(token: number): boolean {
    return token === generation
  }

  function invalidate(): void {
    generation += 1
  }

  return { next, isCurrent, invalidate }
}
