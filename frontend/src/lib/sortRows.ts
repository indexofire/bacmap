import type { SortOrder } from '../composables/useTableSort'

const ZH_NUMERIC_COLLATOR = new Intl.Collator('zh-Hans-CN', { numeric: true })

/**
 * 内存排序（全量加载的列表用）：与服务端 `order_clause` /
 * `sort_dicts` 语义一致——数字按数值、文本按本地化比较，
 * **缺失值（null/undefined/''/NaN）恒排最后**，不随方向翻转。
 *
 * 返回新数组，不修改入参。
 */
export function sortRows<T extends object>(
  rows: T[],
  key: keyof T & string,
  order: SortOrder,
  tiebreak?: keyof T & string,
): T[] {
  const missing = (value: unknown): boolean =>
    value === null ||
    value === undefined ||
    value === '' ||
    (typeof value === 'number' && Number.isNaN(value))

  const present: T[] = []
  const absent: T[] = []
  for (const row of rows) (missing(row[key]) ? absent : present).push(row)

  const compareValue = (left: unknown, right: unknown): number =>
    typeof left === 'number' && typeof right === 'number'
      ? left - right
      : ZH_NUMERIC_COLLATOR.compare(String(left), String(right))

  const direction = order === 'desc' ? -1 : 1
  const compareTiebreak = (a: T, b: T): number => {
    if (!tiebreak) return 0
    return ZH_NUMERIC_COLLATOR.compare(String(a[tiebreak] ?? ''), String(b[tiebreak] ?? ''))
  }
  // 与服务端 order_clause/sort_dicts 一致：同值按主键升序，缺失键行同样稳定排序。
  present.sort(
    (a, b) => compareValue(a[key], b[key]) * direction || compareTiebreak(a, b),
  )
  absent.sort(compareTiebreak)
  return [...present, ...absent]
}
