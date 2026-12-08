import { ref, type Ref } from 'vue'

export type SortOrder = 'asc' | 'desc'

/**
 * 列表排序状态（所有列表页共用）。
 *
 * - 记住用户上次的选择（localStorage，key 按页面区分）；
 * - 点同一列切换 asc/desc，点新列从 asc 开始；
 * - `ariaSort` / `sortArrow` 供表头无障碍属性与箭头使用。
 *
 * 排序本身要么交给服务端（`sort`/`order` 查询参数），要么用 `sortRows()` 在
 * 内存里排（全量加载的列表）；两者对缺失值的处理一致：缺失恒排最后。
 */
export function useTableSort<K extends string>(
  storageKey: string,
  defaultKey: K,
  defaultOrder: SortOrder = 'asc',
) {
  const sort = ref(defaultKey) as Ref<K>
  const order = ref<SortOrder>(defaultOrder)

  try {
    const raw = localStorage.getItem(storageKey)
    if (raw) {
      const [key, value] = raw.split(':')
      if (key) sort.value = key as K
      order.value = value === 'desc' ? 'desc' : 'asc'
    }
  } catch {
    // 无痕模式/禁用 storage：用默认值，不记忆
  }

  function remember() {
    try {
      localStorage.setItem(storageKey, `${sort.value}:${order.value}`)
    } catch {
      // 同上
    }
  }

  function changeSort(key: K) {
    if (sort.value === key) {
      order.value = order.value === 'asc' ? 'desc' : 'asc'
    } else {
      sort.value = key
      order.value = 'asc'
    }
    remember()
  }

  function ariaSort(key: string): 'ascending' | 'descending' | 'none' {
    if (sort.value !== key) return 'none'
    return order.value === 'asc' ? 'ascending' : 'descending'
  }

  function sortArrow(key: string): string {
    if (sort.value !== key) return '↕'
    return order.value === 'asc' ? '↑' : '↓'
  }

  return { sort, order, changeSort, ariaSort, sortArrow }
}
