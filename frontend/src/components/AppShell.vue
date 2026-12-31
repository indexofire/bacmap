<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import Icon from './Icon.vue'
import ToastHost from './ToastHost.vue'
import ChatDrawer from './ChatDrawer.vue'
import TaskDrawer from './TaskDrawer.vue'
import BrandMark from './BrandMark.vue'
import SettingsDialog from './SettingsDialog.vue'
import LoginDialog from './LoginDialog.vue'
import CommandPalette from './CommandPalette.vue'
import Popover from './Popover.vue'
import { api } from '../api'
import { consoleLoginPath } from '../lib/navigation'
import { safeGetStorage, safeSetStorage } from '../lib/storage'
import type { AgentEmbedLink, TaskEvent } from '../types'
import { useToast } from '../composables/useToast'
import { useChat } from '../composables/useChat'
import { useAuth } from '../composables/useAuth'
import { useTheme } from '../composables/useTheme'
import { activeCrumbs } from '../composables/useBreadcrumbs'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import { useTaskEvents } from '../composables/useTaskEvents'

const route = useRoute()
const menuOpen = ref(false)
const settingsOpen = ref(false)
const loginOpen = ref(false)
const scrolled = ref(false)

// 侧栏折叠（只显示图标）；桌面端记忆在 localStorage，窄屏走抽屉不受影响。
const rail = ref(safeGetStorage('bacmap-sidebar-rail') === '1')
function toggleRail() {
  rail.value = !rail.value
  safeSetStorage('bacmap-sidebar-rail', rail.value ? '1' : '0')
}
const version = ref('')
const paletteOpen = ref(false)
const isMac = /Mac|iPhone|iPad/.test(navigator.platform)
let palettePreviousFocus: HTMLElement | null = null

function openPalette() {
  palettePreviousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  paletteOpen.value = true
}

function closePalette() {
  paletteOpen.value = false
  palettePreviousFocus?.focus()
  palettePreviousFocus = null
}

const navFlat = computed(() => groups.value.flatMap((group) => group.items))

function hasBlockingModalOpen(): boolean {
  if (loginOpen.value || settingsOpen.value || taskDrawerOpen.value) return true
  if (typeof document === 'undefined' || typeof document.querySelector !== 'function') {
    return false
  }
  return document.querySelector('[aria-modal="true"]') !== null
}

function onPaletteShortcut(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === 'k') {
    if (!paletteOpen.value && hasBlockingModalOpen()) return
    event.preventDefault()
    if (paletteOpen.value) closePalette()
    else openPalette()
    return
  }
  if (event.key === 'Escape' && paletteOpen.value) {
    if (event.defaultPrevented) return
    closePalette()
    return
  }
  if (
    event.key === '/' &&
    !paletteOpen.value &&
    !event.defaultPrevented &&
    !event.ctrlKey &&
    !event.metaKey &&
    !event.altKey &&
    !hasBlockingModalOpen()
  ) {
    const target = event.target as HTMLElement | null
    const inField =
      target &&
      (target.tagName === 'INPUT' ||
        target.tagName === 'TEXTAREA' ||
        target.tagName === 'SELECT' ||
        target.isContentEditable)
    if (!inField) {
      event.preventDefault()
      openPalette()
    }
  }
}

function onScroll() {
  scrolled.value = window.scrollY > 4
}

const pendingApprovals = ref(0)
let pendingTimer: ReturnType<typeof setInterval> | undefined
let pendingSeq = 0
let unmounted = false

const title = computed(() => (route.meta.title as string | undefined) ?? '控制台')
const crumbs = computed(() => {
  const extra = activeCrumbs(route.path)
  return extra.length ? extra : [{ label: title.value }]
})

const agentEmbeds = ref<AgentEmbedLink[]>([])
const { auth, isManager, hasPermission, ensureAuth } = useAuth()
const { resolved: resolvedTheme, setTheme } = useTheme()

// v1.10.102：提交抽屉全局挂载一次，任务页与特征库页共用（在当前页打开并预填）。
const {
  open: taskDrawerOpen,
  initial: taskDrawerInitial,
  seq: taskDrawerSeq,
  openTaskDrawer,
  closeTaskDrawer,
  notifyCreated: notifyTaskDrawerCreated,
} = useTaskDrawer()
const toast = useToast()
const chat = useChat()
const taskEvents = useTaskEvents()
const MAX_HANDLED_TASK_STATES = 500
const handledTaskStates = new Set<string>()
let stopTaskStateToast: (() => void) | null = null

const isAdmin = computed(() => hasPermission('user.manage'))
const canManageThemes = computed(() => hasPermission('theme.manage'))
const canSubmitTask = computed(() => hasPermission('task.submit'))
const canUseManagerApis = computed(
  () =>
    isManager.value &&
    auth.value !== null &&
    (!auth.value.enabled || auth.value.authenticated),
)
const chatEnabled = computed(() => chat.config.value?.enabled === true)
const canUseSse = computed(
  () =>
    auth.value !== null &&
    (!auth.value.enabled || auth.value.authenticated) &&
    (hasPermission('data.read') || hasPermission('data.read_all')),
)
const showChatToggle = computed(() => chatEnabled.value && route.path !== '/chat')

const operatorLabel = computed(() => {
  if (!auth.value) return '本地'
  if (!auth.value.enabled) return '本机全权'
  if (auth.value.authenticated) return auth.value.operator || '已登录'
  return '未登录'
})

const operatorInitial = computed(() => {
  const name = operatorLabel.value.trim()
  return name ? name[0].toUpperCase() : 'B'
})

type NavItem = { to: string; label: string; icon: string; exact?: boolean }

const groups = computed(() => {
  const workbench: NavItem[] = [
    { to: '/', label: '仪表盘', icon: 'dashboard', exact: true },
    { to: '/tasks', label: '任务', icon: 'tasks' },
    { to: '/plans', label: '计划', icon: 'plans' },
  ]
  if (isManager.value) {
    workbench.push({ to: '/research', label: '研究', icon: 'flask-conical' })
  }
  if (chatEnabled.value) {
    workbench.push({ to: '/chat', label: 'AI 助手', icon: 'message-square' })
  }
  const evidence: NavItem[] = [
    { to: '/specimens', label: '样本', icon: 'test-tube' },
    { to: '/isolates', label: '菌株', icon: 'circle-dot' },
    { to: '/samples', label: '测序数据', icon: 'activity' },
    { to: '/imports', label: '数据导入', icon: 'upload' },
  ]
  if (isManager.value) {
    evidence.push(
      { to: '/runs', label: '运行记录', icon: 'history' },
      { to: '/records', label: '数据记录', icon: 'database' },
      { to: '/baselines', label: '特征库', icon: 'layers' },
      { to: '/gom', label: 'GOM', icon: 'server' },
    )
  }
  const system: NavItem[] = [{ to: '/search', label: '检索', icon: 'search' }]
  if (isManager.value) {
    system.unshift({ to: '/overview', label: '系统概览', icon: 'monitor' })
  }
  if (isAdmin.value) {
    system.push(
      { to: '/admin/pipelines', label: '流程编排', icon: 'plans' },
      { to: '/admin/databases', label: '数据库管理', icon: 'database' },
      { to: '/admin/users', label: '用户管理', icon: 'users' },
    )
  }
  const base = [
    { label: '工作台', icon: 'dashboard', items: workbench },
    { label: '证据链', icon: 'dna', items: evidence },
    { label: '系统', icon: 'monitor', items: system },
  ]
  if (agentEmbeds.value.length && isManager.value) {
    base.push({
      label: '智能体对话',
      icon: 'terminal',
      items: agentEmbeds.value.map((e, i) => ({
        to: `/agent/${i}`,
        label: e.name,
        icon: 'terminal',
      })),
    })
  }
  return base
})

watch(
  () => route.fullPath,
  () => {
    menuOpen.value = false
  },
)

watch(canUseManagerApis, (ready) => {
  pendingSeq += 1
  if (ready) {
    void loadPending()
  } else {
    pendingApprovals.value = 0
  }
})

watch(canUseSse, (ready) => {
  if (ready) {
    void taskEvents.ensureStream()
  } else {
    taskEvents.closeTaskEvents()
  }
})

onMounted(async () => {
  window.addEventListener('keydown', onPaletteShortcut)
  window.addEventListener('scroll', onScroll, { passive: true })
  onScroll()
  stopTaskStateToast = taskEvents.onTaskStateEvent(onTaskStateToast)
  void ensureAuth()
  if (canUseManagerApis.value) {
    void loadPending()
  }
  if (canUseSse.value) {
    void taskEvents.ensureStream()
  }
  pendingTimer = setInterval(() => void loadPending(), 60_000)
  try {
    const cap = await api.capabilities()
    if (unmounted) return
    version.value = cap.bacmap_version
    const embeds = cap.agent_embeds
    agentEmbeds.value = Array.isArray(embeds) ? embeds : []
    void chat.init(cap.chat)
  } catch {
    // 版本号是装饰信息，失败不打断控制台。
  }
})

onBeforeUnmount(() => {
  unmounted = true
  pendingSeq += 1
  palettePreviousFocus = null
  window.removeEventListener('keydown', onPaletteShortcut)
  window.removeEventListener('scroll', onScroll)
  stopTaskStateToast?.()
  stopTaskStateToast = null
  taskEvents.closeTaskEvents()
  if (pendingTimer) {
    clearInterval(pendingTimer)
    pendingTimer = undefined
  }
})

async function loadPending() {
  const seq = ++pendingSeq
  if (unmounted || !canUseManagerApis.value) {
    pendingApprovals.value = 0
    return
  }
  try {
    const stats = await api.stats()
    if (unmounted || seq !== pendingSeq || !canUseManagerApis.value) return
    pendingApprovals.value = stats.tasks.by_state.awaiting_approval ?? 0
  } catch {
    // 统计接口不可用时保持上次计数，不打断导航。
  }
}

function onTaskStateToast(data: TaskEvent) {
  const state = typeof data.payload?.state === 'string' ? data.payload.state : ''
  if (!data.task_id || !['succeeded', 'failed', 'cancelled'].includes(state)) return
  const key = `${data.task_id}:${state}`
  if (handledTaskStates.has(key)) return
  if (handledTaskStates.size >= MAX_HANDLED_TASK_STATES) {
    const oldest = handledTaskStates.values().next().value
    if (oldest !== undefined) handledTaskStates.delete(oldest)
  }
  handledTaskStates.add(key)
  const label = state === 'succeeded' ? '已完成' : state === 'failed' ? '失败' : '已取消'
  const text = `任务 ${data.task_id.slice(0, 10)} ${label}`
  if (state === 'succeeded') toast.ok(text)
  else toast.err(text)
}

function toggleLightDark() {
  setTheme(resolvedTheme.value === 'dark' ? 'light' : 'dark')
}

const fullBleed = computed(() => Boolean(route.meta.fullBleed))

async function logout() {
  taskEvents.closeTaskEvents()
  try {
    await api.logout()
  } catch {
    // 会话已过期时登出也会失败；无论如何回到登录页。
  }
  window.location.assign(consoleLoginPath())
}
</script>

<template>
  <a class="skip-link" href="#main">跳到主要内容</a>
  <div class="shell" :class="{ 'shell--rail': rail, 'shell--fullbleed': fullBleed }">
    <aside class="sidebar" :class="{ 'is-open': menuOpen }" aria-label="主导航">
      <div class="sidebar__brand">
        <span class="brand-mark"><BrandMark :size="20" :scale="1.24" /></span>
        <span class="brand-text">
          <span class="brand-word">bacmap</span>
          <span class="brand-sub">PATHOGEN GENOMICS · LOCAL</span>
        </span>
        <button
          class="sidebar__rail-toggle"
          type="button"
          :title="rail ? '展开菜单' : '收起为图标'"
          :aria-label="rail ? '展开菜单' : '收起为图标'"
          :aria-expanded="!rail"
          @click="toggleRail"
        >
          <Icon :name="rail ? 'chevron-right' : 'chevron-left'" :size="15" />
        </button>
      </div>

      <nav class="sidebar__nav">
        <div v-for="group in groups" :key="group.label" class="nav-group">
          <div class="nav-group__label">
            <span>{{ group.label }}</span>
          </div>
          <RouterLink
            v-for="item in group.items"
            :key="item.to"
            :to="item.to"
            class="nav-link"
            :title="item.label"
            :class="{ 'router-link-active': item.exact ? route.path === '/' : route.path.startsWith(item.to) }"
          >
            <Icon :name="item.icon" :size="18" />
            <span class="nav-link__label">{{ item.label }}</span>
            <span
              v-if="item.to === '/tasks' && pendingApprovals"
              class="nav-link__count nav-link__count--alert"
              :title="`${pendingApprovals} 个任务等待审批`"
            >
              {{ pendingApprovals }}
            </span>
            <span
              v-else-if="item.to === '/chat' && chat.unreadCount.value"
              class="nav-link__count nav-link__count--alert"
              :title="`${chat.unreadCount.value} 个会话有新消息`"
            >
              {{ chat.unreadCount.value > 99 ? '99+' : chat.unreadCount.value }}
            </span>
          </RouterLink>
        </div>
      </nav>

      <div class="sidebar__foot">
        <div class="sidebar__node sidebar__colophon" title="本地优先：分析、证据与报告都留在本机">
          <span class="sidebar__node-dot" aria-hidden="true" />
          <span class="sidebar__node-copy">
            <strong>LOCAL</strong>
            <small>{{ auth?.enabled ? '数据不出本机' : '本机全权' }}</small>
          </span>
          <span class="sidebar__version">v{{ version || '—' }}</span>
        </div>

        <div class="sidebar__foot-actions">
          <button
            class="side-action"
            type="button"
            title="设置（主题与表格密度）"
            aria-haspopup="dialog"
            :aria-expanded="settingsOpen"
            @click="settingsOpen = true"
          >
            <Icon name="settings-2" :size="15" />
            <span class="side-action__label">设置</span>
          </button>
          <button
            v-if="auth !== null && auth.enabled && !auth.authenticated"
            class="side-action side-action--primary"
            type="button"
            title="登录控制台"
            aria-haspopup="dialog"
            @click="loginOpen = true"
          >
            <Icon name="log-in" :size="15" />
            <span class="side-action__label">登录</span>
          </button>
        </div>
      </div>
    </aside>

    <div v-if="menuOpen" class="sidebar__scrim" @click="menuOpen = false" />

    <div class="main">
      <header class="topbar" :class="{ 'topbar--scrolled': scrolled }">
        <button
          class="icon-btn topbar__menu"
          type="button"
          aria-label="打开导航"
          @click="menuOpen = true"
        >
          <Icon name="menu" />
        </button>

        <nav class="crumbs" aria-label="面包屑">
          <RouterLink to="/">控制台</RouterLink>
          <template v-for="(crumb, index) in crumbs" :key="index">
            <span class="crumbs__sep" aria-hidden="true">/</span>
            <RouterLink v-if="crumb.to" :to="crumb.to">{{ crumb.label }}</RouterLink>
            <span v-else class="crumbs__now">{{ crumb.label }}</span>
          </template>
        </nav>

        <button
          class="topbar__search topbar__palette-btn"
          type="button"
          aria-label="搜索或跳转"
          @click="openPalette"
        >
          <Icon name="search" :size="15" />
          <span class="topbar__palette-placeholder">搜索或跳转…</span>
          <kbd class="topbar__palette-kbd">{{ isMac ? '⌘K' : 'Ctrl K' }}</kbd>
        </button>

        <button
          class="icon-btn topbar__search-mobile"
          type="button"
          aria-label="搜索或跳转"
          title="搜索或跳转"
          @click="openPalette"
        >
          <Icon name="search" :size="16" />
        </button>

        <div class="topbar__actions">
          <RouterLink
            v-if="pendingApprovals > 0"
            to="/tasks?state=awaiting_approval"
            class="topbar__pending"
            :title="`${pendingApprovals} 项任务等待人工审批`"
          >
            <span class="topbar__pending-count">{{ pendingApprovals }}</span>
            <span class="topbar__pending-text">待审批</span>
          </RouterLink>

          <button
            v-if="canSubmitTask"
            class="btn btn--primary btn--sm topbar__new-task"
            type="button"
            title="新建分析或维护任务"
            @click="openTaskDrawer()"
          >
            <Icon name="plus" :size="14" />
            <span>新建任务</span>
          </button>

          <button
            v-if="showChatToggle"
            class="chat-toggle"
            :class="{ 'chat-toggle--active': chat.drawerOpen.value }"
            type="button"
            :title="chat.drawerOpen.value ? '收起 AI 助手（Esc）' : '打开 AI 助手'"
            :aria-label="chat.drawerOpen.value ? '收起 AI 助手' : '打开 AI 助手'"
            :aria-expanded="chat.drawerOpen.value"
            aria-controls="chat-dock-panel"
            @click="chat.toggleDrawer()"
          >
            <Icon name="message-square" :size="14" />
            <span class="chat-toggle__text">助手</span>
            <span
              v-if="chat.unreadCount.value"
              class="chat-toggle__badge"
              :title="`${chat.unreadCount.value} 个会话有新消息`"
            >
              {{ chat.unreadCount.value > 99 ? '99+' : chat.unreadCount.value }}
            </span>
          </button>

          <Popover label="账户与外观" placement="bottom-end">
            <template #trigger="{ open, toggle }">
              <button
                class="operator"
                type="button"
                aria-haspopup="menu"
                :aria-expanded="open"
                :title="`${operatorLabel} · 外观与账户`"
                @click="toggle"
              >
                <span class="operator__avatar" aria-hidden="true">{{ operatorInitial }}</span>
                <span class="operator__name">{{ operatorLabel }}</span>
                <Icon name="chevron-down" :size="13" />
              </button>
            </template>
            <template #default="{ close }">
              <div class="popover-head">
                <div class="popover-head__title">{{ operatorLabel }}</div>
                <div class="popover-head__sub">
                  bacmap v{{ version || '—' }} · {{ auth?.enabled ? '本地鉴权' : '本机全权' }}
                </div>
              </div>
              <button
                class="popover-item"
                type="button"
                role="menuitem"
                @click="toggleLightDark(); close(false)"
              >
                <Icon :name="resolvedTheme === 'dark' ? 'sun' : 'moon'" :size="15" />
                <span>{{ resolvedTheme === 'dark' ? '切换至 FOLIO 纸本' : '切换至 FOLIO NIGHT 夜读' }}</span>
              </button>
              <button
                class="popover-item"
                type="button"
                role="menuitem"
                @click="close(false); settingsOpen = true"
              >
                <Icon name="settings-2" :size="15" />
                <span>外观与控制台设置</span>
              </button>
              <div v-if="auth === null || auth.enabled" class="popover-sep" role="separator" />
              <button
                v-if="auth?.enabled && auth.authenticated"
                class="popover-item popover-item--danger"
                type="button"
                role="menuitem"
                @click="close(false); logout()"
              >
                <Icon name="log-out" :size="15" />
                <span>退出登录</span>
              </button>
              <button
                v-else-if="auth === null || auth.enabled"
                class="popover-item"
                type="button"
                role="menuitem"
                @click="close(false); loginOpen = true"
              >
                <Icon name="log-in" :size="15" />
                <span>登录控制台</span>
              </button>
            </template>
          </Popover>
        </div>
      </header>

      <main id="main" class="content" :class="{ 'content--fullbleed': fullBleed }" tabindex="-1">
        <RouterView v-slot="{ Component, route: r }">
          <Transition name="page" mode="out-in">
            <component :is="Component" :key="r.path" />
          </Transition>
        </RouterView>
      </main>
    </div>

    <CommandPalette :open="paletteOpen" :nav-items="navFlat" @close="closePalette" />
    <ChatDrawer v-if="showChatToggle" />
    <TaskDrawer
      :open="taskDrawerOpen"
      :initial="taskDrawerInitial"
      :initial-seq="taskDrawerSeq"
      @close="closeTaskDrawer()"
      @created="notifyTaskDrawerCreated"
    />
    <SettingsDialog
      :open="settingsOpen"
      :version="version"
      :can-manage-themes="canManageThemes"
      @close="settingsOpen = false"
    />
    <LoginDialog :open="loginOpen" :auth="auth" @close="loginOpen = false" />
    <ToastHost />
  </div>
</template>

<style scoped>
.topbar__new-task {
  height: 32px;
  padding: 0 11px;
}

.chat-toggle__badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 999px;
  background: var(--accent);
  color: var(--on-accent);
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  line-height: 1;
}

@media (max-width: 640px) {
  .topbar__new-task span,
  .chat-toggle__text {
    display: none;
  }
  .topbar__new-task {
    width: 38px;
    height: 38px;
    padding: 0;
  }
  .operator {
    height: 38px;
    padding: 0 8px 0 6px;
  }
}
</style>
