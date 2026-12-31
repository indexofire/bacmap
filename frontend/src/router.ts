import { nextTick } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import { hasFullAccess, refreshAuth } from './composables/useAuth'
import { consolePath, consoleRootPath, safeNextPath } from './lib/navigation'

const routerBase = consoleRootPath()

const router = createRouter({
  history: createWebHistory(routerBase),
  routes: [
    {
      path: '/',
      name: 'dashboard',
      component: () => import('./views/DashboardView.vue'),
      meta: { title: '仪表盘' },
    },
    {
      path: '/tasks',
      name: 'tasks',
      component: () => import('./views/TasksView.vue'),
      meta: { title: '任务' },
    },
    {
      path: '/tasks/:id',
      name: 'task-detail',
      component: () => import('./views/TaskDetailView.vue'),
      meta: { title: '任务详情' },
    },
    {
      path: '/plans',
      name: 'plans',
      component: () => import('./views/PlansView.vue'),
      meta: { title: '计划' },
    },
    {
      path: '/plans/:id',
      name: 'plan-detail',
      component: () => import('./views/PlanDetailView.vue'),
      meta: { title: '计划详情' },
    },
    {
      path: '/chat',
      name: 'chat',
      component: () => import('./views/ChatView.vue'),
      meta: { title: 'AI 助手', fullBleed: true },
    },
    // 物种视图已并入「菌株」页（物种卡片 → 菌株列表）；旧链接重定向。
    { path: '/species', redirect: '/isolates' },
    {
      path: '/admin/users',
      name: 'admin-users',
      component: () => import('./views/AdminUsersView.vue'),
      meta: { title: '用户管理', roles: ['admin'] },
    },
    {
      path: '/admin/databases',
      name: 'admin-databases',
      component: () => import('./views/AdminDatabasesView.vue'),
      meta: { title: '数据库管理', roles: ['admin'] },
    },
    {
      path: '/admin/pipelines',
      name: 'admin-pipelines',
      component: () => import('./views/AdminPipelinesView.vue'),
      meta: { title: '流程编排', roles: ['admin'] },
    },
    {
      path: '/specimens',
      name: 'specimens',
      component: () => import('./views/SpecimensView.vue'),
      meta: { title: '样本' },
    },
    {
      path: '/specimens/:id',
      name: 'specimen-detail',
      component: () => import('./views/SpecimenDetailView.vue'),
      meta: { title: '样本详情' },
    },
    {
      path: '/isolates',
      name: 'isolates',
      component: () => import('./views/IsolatesSpeciesView.vue'),
      meta: { title: '菌株' },
    },
    {
      path: '/isolates/species/:species',
      name: 'isolate-species',
      component: () => import('./views/IsolatesView.vue'),
      meta: { title: '菌株' },
    },
    {
      path: '/isolates/:id',
      name: 'isolate-detail',
      component: () => import('./views/IsolateDetailView.vue'),
      meta: { title: '菌株详情' },
    },
    {
      path: '/samples',
      name: 'samples',
      component: () => import('./views/SamplesView.vue'),
      meta: { title: '测序数据' },
    },
    {
      path: '/samples/:id',
      name: 'sample-detail',
      component: () => import('./views/SampleDetailView.vue'),
      meta: { title: '测序数据详情' },
    },
    {
      path: '/baselines',
      name: 'baselines',
      component: () => import('./views/BaselinesView.vue'),
      meta: { title: '特征库', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/gom',
      name: 'gom',
      component: () => import('./views/GomView.vue'),
      meta: { title: 'GOM', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/gom/:id',
      name: 'gom-detail',
      component: () => import('./views/GomDetailView.vue'),
      meta: { title: 'GOM 对象', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research',
      name: 'research',
      component: () => import('./views/ResearchView.vue'),
      meta: { title: '研究', roles: ['admin', 'analyst', 'researcher'] },
    },
    // 旧版「高级研究工作台」iframe 已移除；对象管理并入 Study 页。
    { path: '/research/workbench', redirect: '/research' },
    {
      path: '/research/worklist',
      name: 'research-worklist',
      component: () => import('./views/ResearchWorklistView.vue'),
      meta: { title: '待办中心', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/references',
      name: 'research-references',
      component: () => import('./views/ResearchReferencesView.vue'),
      meta: { title: '文献库', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/hotspots',
      name: 'research-hotspots',
      component: () => import('./views/ResearchHotspotsView.vue'),
      meta: { title: '研究热点', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/hotspots/:id',
      name: 'research-hotspot',
      component: () => import('./views/ResearchHotspotView.vue'),
      meta: { title: '研究热点', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/phylo',
      name: 'research-phylo',
      component: () => import('./views/LegacyEmbedView.vue'),
      meta: {
        title: '系统发育（BEAST 规格）',
        roles: ['admin', 'analyst', 'researcher'],
        hint: 'alignment / 日期 / 分区 → BEAST XML 与验证',
        legacyPath: '/research/phylo',
      },
    },
    {
      path: '/research/stats',
      name: 'research-stats',
      component: () => import('./views/LegacyEmbedView.vue'),
      meta: {
        title: 'Logistic 关联分析',
        roles: ['admin', 'analyst', 'researcher'],
        hint: 'P1 薄链路：本地 logistic（OR / CI / p 值）',
        legacyPath: '/research/stats',
      },
    },
    {
      path: '/research/studies/:id/package',
      name: 'research-study-package',
      component: () => import('./views/LegacyEmbedView.vue'),
      meta: {
        title: 'Study 打包',
        roles: ['admin', 'analyst', 'researcher'],
        hint: '投稿包裹构建与下载',
        legacyPath: '/research/studies/:id/package',
      },
    },
    // 旧版 Study 操作台 iframe 已移除；队列/计划/断言/Experiment 均在 Study 页管理。
    {
      path: '/research/studies/:id/workbench',
      redirect: (to) => ({ name: 'research-study', params: { id: to.params.id } }),
    },
    {
      path: '/research/dag/:id',
      name: 'research-dag',
      component: () => import('./views/DagView.vue'),
      meta: { title: '研究 DAG', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/sessions/:id',
      name: 'research-session',
      component: () => import('./views/ResearchSessionView.vue'),
      meta: { title: '研究会话', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/claims/:id',
      name: 'research-claim',
      component: () => import('./views/ResearchClaimView.vue'),
      meta: { title: 'Claim 证据', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/research/studies/:id',
      name: 'research-study',
      component: () => import('./views/ResearchStudyView.vue'),
      meta: { title: 'Study', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/runs',
      name: 'runs',
      component: () => import('./views/RunsView.vue'),
      meta: { title: '运行记录', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/runs/:id',
      name: 'run-detail',
      component: () => import('./views/RunDetailView.vue'),
      meta: { title: '运行详情', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/imports',
      name: 'imports',
      component: () => import('./views/ImportView.vue'),
      meta: { title: '数据导入' },
    },
    {
      path: '/records',
      name: 'records',
      component: () => import('./views/RecordsView.vue'),
      meta: { title: '数据记录', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/overview',
      name: 'overview',
      component: () => import('./views/OverviewView.vue'),
      meta: { title: '系统概览', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/search',
      name: 'search',
      component: () => import('./views/SearchView.vue'),
      meta: { title: '检索' },
    },
    {
      path: '/agent/:idx',
      name: 'agent-embed',
      component: () => import('./views/AgentEmbedView.vue'),
      meta: { title: '智能体对话', roles: ['admin', 'analyst', 'researcher'] },
    },
    {
      path: '/login',
      name: 'login',
      component: () => import('./views/LoginView.vue'),
      meta: { title: '登录', bare: true },
    },
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: () => import('./views/NotFoundView.vue'),
      meta: { title: '未找到' },
    },
  ],
  scrollBehavior: () => ({ top: 0 }),
})

const CHUNK_RELOAD_KEY = 'bacmap-chunk-reload'

router.beforeEach(async (to) => {
  // 登录页是裸页面：由 LoginView 自行刷新状态，避免重复请求。
  if (to.meta.bare === true) return true
  // 每次导航刷新共享鉴权状态：视图挂载前权限已就绪，角色变更也无需整页刷新。
  const status = await refreshAuth()
  // 旧服务端没有 /auth/status：不拦截（与 v1.4 行为一致），视图按只读处理。
  if (!status) return true
  // 鉴权未启用 = 单机本地模式；legacy cookie/bearer 单令牌 = 部署令牌即操作员。
  // 两者都具备完整权限；accounts/personal 模式必须由显式角色匹配路由。
  if (hasFullAccess(status)) return true
  if (status.enabled && !status.authenticated) {
    return {
      path: '/login',
      query: { next: safeNextPath(consolePath(to.fullPath), consoleRootPath()) },
    }
  }
  const roles = to.meta.roles as string[] | undefined
  if (!roles?.length) return true
  if (!status.role || !roles.includes(status.role)) {
    return { path: '/', query: { denied: '1' } }
  }
  return true
})

// 升级后「点菜单没反应」的根因：浏览器缓存了旧 SPA 壳，壳里引用的按路由 chunk 已被
// 新构建删除，动态 import 直接 reject，路由切换被中止（页面停在原地、控制台只有一条
// "Failed to fetch dynamically imported module"）。这里捕获该错误并一次性整页重载，
// 让浏览器拿到新壳与新的 chunk 清单。
router.onError((error, to) => {
  const text = String((error as Error)?.message ?? error)
  const chunkFailure =
    /dynamically imported module|Importing a module script failed|Failed to fetch/i.test(text)
  if (!chunkFailure) return
  const target = to?.fullPath ?? window.location.pathname
  try {
    if (sessionStorage.getItem(CHUNK_RELOAD_KEY) === target) return // 已重载过同一目标：不再循环
    sessionStorage.setItem(CHUNK_RELOAD_KEY, target)
  } catch {
    // sessionStorage 不可用时无法去重，放弃自动重载避免无限刷新循环。
    return
  }
  window.location.assign(consoleRootPath())
})

router.afterEach((to) => {
  try {
    if (sessionStorage.getItem(CHUNK_RELOAD_KEY) === to.fullPath) {
      sessionStorage.removeItem(CHUNK_RELOAD_KEY)
    }
  } catch {
    // ignore storage errors
  }
  const title = (to.meta.title as string | undefined) ?? '控制台'
  document.title = `${title} · bacmap`
  void nextTick(() => {
    document.getElementById('main')?.focus({ preventScroll: true })
  })
})

export default router
