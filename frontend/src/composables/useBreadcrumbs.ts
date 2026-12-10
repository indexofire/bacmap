/** 面包屑的页面级扩展：视图在有数据后调用 set()，AppShell 负责渲染。 */
import { ref } from 'vue'
import { useRoute } from 'vue-router'

export interface Crumb {
  label: string
  to?: string
}

const state = ref<{ path: string; crumbs: Crumb[] }>({ path: '', crumbs: [] })

/** 只渲染与当前路径匹配的 crumbs，避免上次页面的尾部残留。 */
export function activeCrumbs(path: string): Crumb[] {
  return state.value.path === path ? state.value.crumbs : []
}

export function useBreadcrumbs() {
  const route = useRoute()
  // 捕获组件挂载时的路径：异步加载在页面切换后才返回时，旧页面的 crumb
  // 不会覆盖新页面（AppShell 只渲染与当前 path 完全匹配的 trail）。
  const path = route.path
  function set(crumbs: Crumb[]) {
    state.value = { path, crumbs }
  }
  return { set }
}
