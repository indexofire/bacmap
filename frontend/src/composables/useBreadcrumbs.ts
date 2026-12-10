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
  function set(crumbs: Crumb[]) {
    state.value = { path: route.path, crumbs }
  }
  return { set }
}
