/** 面包屑的页面级扩展：视图在有数据后调用 set()，AppShell 负责渲染。 */
import { getCurrentInstance, onBeforeUnmount, ref } from 'vue'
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
  // 捕获组件挂载时的路径并监听卸载：异步加载在页面切换或卸载后才返回时，
  // 绝不能覆盖全局状态，避免把新页面的面包屑清空。
  const path = route.path
  let disposed = false
  if (getCurrentInstance()) {
    onBeforeUnmount(() => {
      disposed = true
    })
  }
  function set(crumbs: Crumb[]) {
    if (disposed || route.path !== path) return
    state.value = { path, crumbs }
  }
  return { set }
}
