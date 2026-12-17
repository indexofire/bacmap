/** Helpers for reading/writing list state in the URL query string. */
export function firstQuery(value: unknown, fallback = ''): string {
  if (Array.isArray(value)) {
    const first = value[0]
    return typeof first === 'string' ? first : fallback
  }
  return typeof value === 'string' ? value : fallback
}

export function intQuery(value: unknown, fallback = 0, min = 0): number {
  const raw = firstQuery(value, '')
  if (!raw.trim()) return fallback
  const parsed = Number(raw)
  if (!Number.isFinite(parsed)) return fallback
  const integer = Math.floor(parsed)
  return integer >= min ? integer : fallback
}

export function boolQuery(value: unknown, fallback = false): boolean {
  const raw = firstQuery(value, '')
  if (raw === '1' || raw === 'true') return true
  if (raw === '0' || raw === 'false') return false
  return fallback
}

export function queryRecordFromRoute(
  query: Record<string, unknown>,
  keys: readonly string[],
): Record<string, string> {
  const out: Record<string, string> = {}
  for (const key of keys) {
    const value = firstQuery(query[key], '')
    if (value !== '') out[key] = value
  }
  return out
}

export function sameStringRecord(
  a: Record<string, string>,
  b: Record<string, string>,
): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)])
  for (const key of keys) {
    if ((a[key] ?? '') !== (b[key] ?? '')) return false
  }
  return true
}
