import { api } from '../api'
import type { RunRow } from '../types'

/** Backend `/runs` ceiling is 200 rows per request. */
export const RUN_PAGE_LIMIT = 200

export function runMatchesQuery(run: RunRow, query: string): boolean {
  const q = query.trim().toLowerCase()
  if (!q) return true
  const haystack = [
    run.run_id,
    run.task_id ?? '',
    run.workflow ?? '',
    run.task_state ?? '',
    run.started_at ?? '',
    ...(run.strain_ids ?? []),
  ]
    .join(' ')
    .toLowerCase()
  return haystack.includes(q)
}

export interface RunScanOptions {
  query?: string
  includeIncomplete?: boolean
  /** Stop scanning after collecting this many matching rows. */
  maxMatches?: number
  /** Polled between pages; abort cooperative scans (view unmount / newer query). */
  isCancelled?: () => boolean
  onPage?: (loaded: number, total: number) => void
}

export interface RunScanResult {
  items: RunRow[]
  /** Total runs returned by the server (not the number of matches). */
  total: number
  scanned: number
  truncated: boolean
}

/**
 * Loop `/runs` pages (ordered newest first) and filter client-side.
 *
 * The backend has no search/strain filter, only offset/limit/sort. Looping
 * pages is therefore the only correct way to find an older run by sample ID
 * or task ID. Callers may cap matches to keep broad searches responsive.
 */
export async function scanRuns(options: RunScanOptions = {}): Promise<RunScanResult> {
  const query = options.query ?? ''
  const maxMatches = options.maxMatches ?? Number.POSITIVE_INFINITY
  const items: RunRow[] = []
  let offset = 0
  let total = 0
  let truncated = false
  for (let pageIndex = 0; pageIndex < 10000; pageIndex += 1) {
    if (options.isCancelled?.()) break
    const page = await api.runsPage(offset, RUN_PAGE_LIMIT, 'started_at', 'desc')
    if (options.isCancelled?.()) break
    total = page.total
    for (const run of page.items) {
      if (options.includeIncomplete === false && run.usable === false) continue
      if (!runMatchesQuery(run, query)) continue
      if (items.length >= maxMatches) {
        truncated = true
        break
      }
      items.push(run)
    }
    if (truncated) break
    offset += page.items.length
    options.onPage?.(Math.min(offset, total), total)
    if (page.items.length === 0 || offset >= total) break
  }
  return { items, total, scanned: Math.min(offset, total), truncated }
}

/** Find the first matching run, scanning pages until found. */
export async function findRun(
  predicate: (run: RunRow) => boolean,
  isCancelled?: () => boolean,
): Promise<RunRow | null> {
  let offset = 0
  for (let pageIndex = 0; pageIndex < 10000; pageIndex += 1) {
    if (isCancelled?.()) return null
    const page = await api.runsPage(offset, RUN_PAGE_LIMIT, 'started_at', 'desc')
    if (isCancelled?.()) return null
    const hit = page.items.find(predicate)
    if (hit) return hit
    offset += page.items.length
    if (page.items.length === 0 || offset >= page.total) return null
  }
  return null
}
