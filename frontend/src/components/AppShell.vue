<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import Icon from './Icon.vue'
import ToastHost from './ToastHost.vue'
import ChatDrawer from './ChatDrawer.vue'
import BrandMark from './BrandMark.vue'
import SettingsDialog from './SettingsDialog.vue'
import LoginDialog from './LoginDialog.vue'
import CommandPalette from './CommandPalette.vue'
import { api } from '../api'
import { appUrl } from '../lib/format'
import { consoleLoginPath } from '../lib/navigation'
import type { AgentEmbedLink } from '../types'
import { useToast } from '../composables/useToast'
import { useChat } from '../composables/useChat'
import { useAuth } from '../composables/useAuth'
import { activeCrumbs } from '../composables/useBreadcrumbs'

const route = useRoute()
const menuOpen = ref(false)
const settingsOpen = ref(false)
const loginOpen = ref(false)
// 侧栏折叠（只显示图标）；桌面端记忆在 localStorage，窄屏走抽屉不受影响。
const rail = ref(localStorage.getItem('bacmap-sidebar-rail') === '1')
function toggleRail() {
  rail.value = !rail.value
  localStorage.setItem('bacmap-sidebar-rail', rail.value ? '1' : '0')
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

function onPaletteShortcut(event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault()
    if (paletteOpen.value) closePalette()
    else openPalette()
    return
  }
  if (event.key === 'Escape' && paletteOpen.value) {
    closePalette()
    return
  }
  if (event.key === '/' && !paletteOpen.value) {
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
const pendingApprovals = ref(0)
let pendingTimer: ReturnType<typeof setInterval> | undefined

const title = computed(() => (route.meta.title as string | undefined) ?? '控制台')
const crumbs = computed(() => {
  const extra = activeCrumbs(route.path)
  return extra.length ? extra : [{ label: title.value }]
})

const agentEmbeds = ref<AgentEmbedLink[]>([])
const { auth, isManager, hasPermission, ensureAuth } = useAuth()
const toast = useToast()
const chat = useChat()
const handledTaskStates = new Set<string>()
let eventSource: EventSource | undefined

const isAdmin = computed(() => hasPermission('user.manage'))
const canManageThemes = computed(() => hasPermission('theme.manage'))
const canUseManagerApis = computed(
  () =>
    isManager.value &&
    auth.value !== null &&
    (!auth.value.enabled || auth.value.authenticated),
)
const chatEnabled = computed(() => chat.config.value?.enabled === true)
const showChatToggle = computed(() => chatEnabled.value && route.path !== '/chat')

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
      { to: '/gom', label: 'GOM', icon: 'server' },
    )
  }
  const system: NavItem[] = [{ to: '/search', label: '检索', icon: 'search' }]
  if (isManager.value) {
    system.unshift({ to: '/overview', label: '系统概览', icon: 'monitor' })
  }
  if (isAdmin.value) {
    system.push(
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
  if (ready) {
    void loadPending()
    void startTaskStream()
  } else {
    pendingApprovals.value = 0
  }
})

onMounted(async () => {
  window.addEventListener('keydown', onPaletteShortcut)
  void ensureAuth()
  if (canUseManagerApis.value) {
    void loadPending()
    void startTaskStream()
  }
  pendingTimer = setInterval(() => void loadPending(), 60_000)
  try {
    const cap = await api.capabilities()
    version.value = cap.bacmap_version
    const embeds = cap.agent_embeds
    agentEmbeds.value = Array.isArray(embeds) ? embeds : []
    void chat.init(cap.chat)
  } catch {
    // 版本号是装饰信息，失败不打断控制台。
  }
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onPaletteShortcut)
  eventSource?.close()
  eventSource = undefined
  if (pendingTimer) clearInterval(pendingTimer)
})

async function loadPending() {
  if (!canUseManagerApis.value) {
    pendingApprovals.value = 0
    return
  }
  try {
    const stats = await api.stats()
    pendingApprovals.value = stats.tasks.by_state.awaiting_approval ?? 0
  } catch {
    // 统计接口不可用时保持上次计数，不打断导航。
  }
}

async function startTaskStream() {
  if (eventSource) return
  try {
    const { max_seq } = await api.listEvents({ limit: 1 })
    eventSource = new EventSource(appUrl(`/api/v1/events/stream?after=${max_seq}`))
    eventSource.addEventListener('task.state', (event) => {
      try {
        const data = JSON.parse((event as MessageEvent<string>).data) as {
          task_id?: string
          payload?: { state?: string }
        }
        const state = data.payload?.state ?? ''
        if (!data.task_id || !['succeeded', 'failed', 'cancelled'].includes(state)) return
        const key = `${data.task_id}:${state}`
        if (handledTaskStates.has(key)) return
        handledTaskStates.add(key)
        const label =
          state === 'succeeded' ? '已完成' : state === 'failed' ? '失败' : '已取消'
        const text = `任务 ${data.task_id.slice(0, 10)} ${label}`
        if (state === 'succeeded') toast.ok(text)
        else toast.err(text)
      } catch {
        // 忽略非 JSON/未知事件，SSE 连接保持。
      }
    })
  } catch {
    // 统计/事件接口不可用（旧服务或未登录）时不提示，不影响控制台。
  }
}

async function logout() {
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
  <div class="shell" :class="{ 'shell--rail': rail }">
    <aside class="sidebar" :class="{ 'is-open': menuOpen }" aria-label="主导航">
      <div class="sidebar__brand">
        <span class="brand-mark"><BrandMark :size="24" :scale="1.38" /></span>
        <span class="brand-text">
          <span class="brand-word">bacmap</span>
          <span class="brand-sub">Genomic Observatory</span>
        </span>
        <button
          class="icon-btn sidebar__rail-toggle"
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
            <Icon :name="group.icon" :size="12" />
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
            <Icon :name="item.icon" />
            <span class="nav-link__label">{{ item.label }}</span>
            <span
              v-if="item.to === '/tasks' && pendingApprovals"
              class="nav-link__count nav-link__count--alert"
              :title="`${pendingApprovals} 个任务等待审批`"
            >
              {{ pendingApprovals }}
            </span>
          </RouterLink>
        </div>
      </nav>

      <div class="sidebar__foot">
        <div class="sidebar__node" title="本地优先：分析、证据与报告都留在本机">
          <span class="sidebar__node-dot" aria-hidden="true" />
          <span class="sidebar__node-copy">
            <strong>LOCAL NODE</strong>
            <small>{{ auth?.enabled ? '数据不出本机' : '本机全权模式' }}</small>
          </span>
          <span class="sidebar__version">v{{ version || '—' }}</span>
        </div>
        <button
          class="side-action"
          type="button"
          title="设置（主题等）"
          aria-haspopup="dialog"
          :aria-expanded="settingsOpen"
          @click="settingsOpen = true"
        >
          <Icon name="settings-2" :size="16" />
          <span class="side-action__label">设置</span>
        </button>

        <button
          v-if="auth?.enabled && auth.authenticated"
          class="side-action"
          type="button"
          :title="`${auth.operator || '已登录'} · 点击登出`"
          @click="logout"
        >
          <Icon name="log-out" :size="16" />
          <span class="side-action__label">
            {{ auth.operator || '已登录' }} · 登出
          </span>
        </button>
        <button
          v-else-if="auth === null || auth.enabled"
          class="side-action side-action--primary"
          type="button"
          title="登录控制台"
          aria-haspopup="dialog"
          @click="loginOpen = true"
        >
          <Icon name="log-in" :size="16" />
          <span class="side-action__label">登录</span>
        </button>
      </div>
    </aside>

    <div v-if="menuOpen" class="sidebar__scrim" @click="menuOpen = false" />

    <div class="main">
      <header class="topbar">
        <button
          class="icon-btn topbar__menu"
          type="button"
          aria-label="打开导航"
          @click="menuOpen = true"
        >
          <Icon name="menu" />
        </button>

        <nav class="crumbs" aria-label="面包屑">
          <RouterLink to="/" class="muted">
            <Icon name="home" :size="13" />
            控制台
          </RouterLink>
          <template v-for="(crumb, index) in crumbs" :key="index">
            <Icon name="chevron-right" :size="12" />
            <RouterLink v-if="crumb.to" :to="crumb.to" class="muted">{{ crumb.label }}</RouterLink>
            <span v-else class="crumbs__now">{{ crumb.label }}</span>
          </template>
        </nav>

        <button
          class="topbar__search topbar__palette-btn"
          type="button"
          aria-label="搜索或跳转"
          @click="openPalette"
        >
          <Icon name="search" />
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
          <Icon name="search" />
        </button>

        <span class="topbar__localbadge" title="本地优先：数据不出本机">
          <span class="topbar__localdot" aria-hidden="true" />
          LOCAL
        </span>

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
          <span>AI 助手</span>
        </button>

      </header>

      <main id="main" class="content" tabindex="-1">
        <RouterView v-slot="{ Component, route: r }">
          <Transition name="page" mode="out-in">
            <component :is="Component" :key="r.path" />
          </Transition>
        </RouterView>
      </main>
    </div>

    <CommandPalette :open="paletteOpen" :nav-items="navFlat" @close="closePalette" />
    <ChatDrawer v-if="showChatToggle" />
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
