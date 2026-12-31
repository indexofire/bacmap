<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from './Icon.vue'
import ChatPlanCard from './ChatPlanCard.vue'
import ChatFigureCard from './ChatFigureCard.vue'
import ChatUiActionCard from './ChatUiActionCard.vue'
import ChatDataCard from './ChatDataCard.vue'
import TaskProgressSteps from './TaskProgressSteps.vue'
import { api } from '../api'
import { renderSafeMarkdown } from '../lib/markdown'
import { consoleBase, consoleRootPath } from '../lib/navigation'
import { useAuth } from '../composables/useAuth'
import { useChat } from '../composables/useChat'
import { useTaskEvents } from '../composables/useTaskEvents'
import type {
  ChatAttachmentUpload,
  ChatCard,
  ChatDataCard as DataCardT,
  ChatFigureCard as FigureCardT,
  ChatPlanCard as PlanCardT,
  ChatTaskRefCard,
  ChatUiActionCard as UiActionCardT,
} from '../types'
import { shortId } from '../lib/format'

const props = defineProps<{ mode: 'drawer' | 'page'; hideNewButton?: boolean }>()
const emit = defineEmits<{ close: [] }>()

const chat = useChat()
const taskEvents = useTaskEvents()
const route = useRoute()
const router = useRouter()
const input = ref('')
const attachments = ref<ChatAttachmentUpload[]>([])
const attachInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
let creatingSession = false
let manualSessionSwitch = false
let uploadGeneration = 0
// 抽屉被拖窄（或窄屏）时，会话/后端两个下拉挤不下：收进「…」弹层
const root = ref<HTMLElement | null>(null)
const narrow = ref(false)
const moreOpen = ref(false)
let resizeObserver: ResizeObserver | null = null

function measure() {
  const w = root.value?.clientWidth ?? 0
  narrow.value = w > 0 && w < 430
  if (!narrow.value) moreOpen.value = false
}

function onWorkspaceKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && moreOpen.value) {
    event.preventDefault()
    moreOpen.value = false
  }
}

onMounted(async () => {
  if (typeof ResizeObserver !== 'undefined' && root.value) {
    resizeObserver = new ResizeObserver(measure)
    resizeObserver.observe(root.value)
  }
  window.addEventListener('keydown', onWorkspaceKeydown)
  measure()
  // 抽屉关闭时本组件被卸载，重新打开会重新挂载：直接定位到最新消息，
  // 而不是停在会话最前面（会话没有变化时增量 watcher 不会触发）。
  await nextTick()
  pinnedBottom.value = true
  scrollFeedToBottom()
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onWorkspaceKeydown)
  resizeObserver?.disconnect()
  resizeObserver = null
})
const feed = ref<HTMLElement | null>(null)
const inputEl = ref<HTMLTextAreaElement | null>(null)
const pinnedBottom = ref(true)
let programmaticScroll = false

function scrollFeedToBottom() {
  const el = feed.value
  if (!el) return
  programmaticScroll = true
  try {
    if (typeof el.scrollTo === 'function') {
      el.scrollTo({ top: el.scrollHeight, behavior: 'instant' })
    } else {
      el.scrollTop = el.scrollHeight
    }
  } finally {
    programmaticScroll = false
  }
}

function syncTextareaHeight() {
  const el = inputEl.value
  if (!el) return
  el.style.height = 'auto'
  const max = props.mode === 'page' ? 160 : 120
  const next = Math.min(el.scrollHeight, max)
  el.style.height = `${Math.max(40, next)}px`
  el.style.overflowY = el.scrollHeight > max ? 'auto' : 'hidden'
}

watch(input, () => {
  void nextTick(syncTextareaHeight)
})

const { auth, hasPermission } = useAuth()
const canUseSse = computed(
  () =>
    auth.value !== null &&
    (!auth.value.enabled || auth.value.authenticated) &&
    (hasPermission('data.read') || hasPermission('data.read_all')),
)

// 步级实时推送：仅在已通过鉴权且具备数据读权限时订阅全局事件流与回填任务卡（与 AppShell 一致）。
watch(
  canUseSse,
  (ready) => {
    if (ready) void taskEvents.ensureStream()
  },
  { immediate: true },
)
watch(
  [
    canUseSse,
    () =>
      chat.messages.value
        .flatMap((m) => m.cards)
        .filter((c) => c.kind === 'bacmap.task_ref')
        .map((c) => (c as ChatTaskRefCard).task_id)
        .join(','),
  ],
  ([ready, ids]) => {
    if (!ready) return
    for (const id of ids.split(',').filter(Boolean)) void taskEvents.backfill(id)
  },
  { immediate: true },
)

function taskState(taskId: string, fallback: string): string {
  return taskEvents.states[taskId] ?? fallback
}

const backends = computed(() => chat.config.value?.backends ?? [])
// 只有一个后端时下拉框没有信息量：直接不显示（不可用则用一行提示代替）
const multiBackend = computed(() => backends.value.length > 1)
const soleBackend = computed(() => (backends.value.length === 1 ? backends.value[0] : null))
const activeBackend = computed(
  () => backends.value.find((b) => b.id === chat.selectedBackendId.value) ?? null,
)
const supportsAttachments = computed(() => activeBackend.value?.supports_attachments !== false)
const contextRedacted = computed(() => chat.runtimeMeta.value?.context_redacted === true)
const contextRedactedByCeiling = computed(() => {
  const ceiling = chat.runtimeMeta.value?.data_class_ceiling?.toUpperCase()
  return ceiling === 'D0' || ceiling === 'D1'
})
const pageContext = computed(() => chat.effectivePageContext(route))

const contextLabel = computed(() => {
  const ctx = pageContext.value
  if (!ctx) return ''
  const head = ctx.title || ctx.entity_type
  return ctx.entity_id ? `${head} · ${ctx.entity_id}` : head
})

const contextTooltip = computed(() => {
  const ctx = pageContext.value
  if (!ctx) return ''
  const lines: string[] = []
  if (contextRedacted.value) {
    lines.push('上下文已按策略脱敏（端点数据分级限制）')
  } else if (contextRedactedByCeiling.value) {
    lines.push(
      `当前端点数据上限为 ${chat.runtimeMeta.value?.data_class_ceiling}，敏感页面上下文将被自动脱敏`,
    )
  } else {
    lines.push(chat.includePageContext.value ? '点击不再附带页面上下文' : '点击附带页面上下文')
  }
  lines.push(`页面：${ctx.title || ctx.entity_type}（${ctx.route}）`)
  if (ctx.data_class) lines.push(`数据级别：${ctx.data_class}`)
  if (ctx.filters && Object.keys(ctx.filters).length) {
    const pairs = Object.entries(ctx.filters)
      .filter(([, v]) => v !== undefined && v !== null && v !== '')
      .map(([k, v]) => `${k}=${String(v)}`)
    if (pairs.length) lines.push(`筛选：${pairs.join('，')}`)
  }
  if (ctx.selected_ids?.length) {
    lines.push(`焦点对象：${ctx.selected_ids.slice(0, 6).join(', ')}${ctx.selected_ids.length > 6 ? '…' : ''}`)
  }
  if (ctx.summary && Object.keys(ctx.summary).length) {
    const pairs = Object.entries(ctx.summary)
      .filter(([, v]) => v !== undefined && v !== null && v !== '')
      .slice(0, 6)
      .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(',') : String(v)}`)
    if (pairs.length) lines.push(`摘要：${pairs.join(' · ')}`)
  }
  return lines.join('\n')
})

const livePhaseLabel = computed(() => {
  if (!chat.streaming.value) return ''
  return chat.activeStep.value || chat.runtimeMeta.value?.phase || ''
})

const starters = [
  '查看最近的分析任务状态',
  '汇总当前库内的物种与耐药分布',
  '列出已登记的参考基因组',
  '帮我规划一次基因组分析',
]

function isPlanCard(card: ChatCard): card is PlanCardT {
  return card.kind === 'bacmap.plan_card'
}
function isTaskRef(card: ChatCard): card is ChatTaskRefCard {
  return card.kind === 'bacmap.task_ref'
}
function isFigureRef(card: ChatCard): card is FigureCardT {
  return card.kind === 'bacmap.figure_ref'
}
function isUiActionCard(card: ChatCard): card is UiActionCardT {
  return ('type' in card && card.type === 'bacmap.ui_action') || card.kind === 'bacmap.ui_action'
}
function isDataCard(card: ChatCard): card is DataCardT {
  return 'type' in card && card.type === 'bacmap.data_card'
}
function cardKey(card: ChatCard, index: number): string {
  if (isPlanCard(card)) return `plan:${card.plan_id}:${card.version}`
  if (isTaskRef(card)) return `task:${card.task_id}`
  if (isFigureRef(card)) return `fig:${card.run_id ?? ''}:${card.figure_id}`
  if (isUiActionCard(card)) {
    return `ui:${card.action}:${card.route ?? ''}:${card.entity_type ?? ''}:${card.entity_id ?? ''}:${card.task_type ?? ''}:${card.label}:${index}`
  }
  if (isDataCard(card)) {
    return `data:${card.kind}:${card.title}:${card.rows?.length ?? card.items?.length ?? 0}:${index}`
  }
  return `${card.type ?? card.kind ?? 'card'}:${index}`
}

const mdCache = new Map<string, string>()
const MAX_MD_CACHE = 200
function md(text: string): string {
  const cached = mdCache.get(text)
  if (cached !== undefined) return cached
  const rendered = renderSafeMarkdown(text)
  if (mdCache.size >= MAX_MD_CACHE) {
    const oldest = mdCache.keys().next().value
    if (oldest !== undefined) mdCache.delete(oldest)
  }
  mdCache.set(text, rendered)
  return rendered
}

function onMarkdownClick(event: MouseEvent) {
  if (event.defaultPrevented || event.button !== 0) return
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  const target = event.target instanceof Element ? event.target.closest('a[href]') : null
  if (!(target instanceof HTMLAnchorElement)) return
  if (target.target === '_blank' || target.hasAttribute('download')) return
  const rawHref = target.getAttribute('href') ?? ''
  if (!rawHref.startsWith('/') || rawHref.startsWith('//')) return

  const base = consoleBase()
  const rootPath = consoleRootPath()
  let candidate = ''
  if (rawHref === base || rawHref === rootPath) {
    candidate = '/'
  } else if (rawHref.startsWith(rootPath)) {
    candidate = `/${rawHref.slice(rootPath.length)}`
  } else if (
    !rawHref.startsWith('/api/') &&
    !rawHref.startsWith('/static/') &&
    !rawHref.startsWith('/reports/') &&
    !rawHref.startsWith('/gvixb/')
  ) {
    const resolved = router.resolve(rawHref)
    if (resolved.name && resolved.name !== 'not-found') {
      candidate = rawHref
    }
  }
  if (!candidate) return
  event.preventDefault()
  void router.push(candidate)
}

function onScroll() {
  if (programmaticScroll) return
  const el = feed.value
  if (!el) return
  pinnedBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 60
}

watch(
  () =>
    chat.messages.value
      .map((m) => {
        const toolBytes = m.tool_calls.reduce(
          (sum, c) => sum + c.args.length + c.result.length,
          0,
        )
        return `${m.content.length}:${m.thinking.length}:${m.tool_calls.length}:${toolBytes}:${m.cards.length}`
      })
      .join(','),
  async () => {
    if (!pinnedBottom.value) return
    await nextTick()
    if (!pinnedBottom.value) return
    scrollFeedToBottom()
  },
)

watch(
  () => chat.activeSessionId.value,
  (nextId, previousId) => {
    const explicit = manualSessionSwitch
    manualSessionSwitch = false
    // 首次上传/发送时 ensureSession 会从「新对话」创建会话；这不是用户切换会话，
    // 保留输入与附件。其余显式切换（侧栏/新对话）清空组件本地草稿。
    if (explicit || !((creatingSession || chat.sessionCreating.value) && !previousId && nextId)) {
      input.value = ''
      attachments.value = []
      uploadGeneration += 1
      uploading.value = false
    }
  },
  { flush: 'sync' },
)

watch(
  () => chat.activeSessionId.value,
  async () => {
    await nextTick()
    pinnedBottom.value = true
    scrollFeedToBottom()
  },
)

watch(
  () => chat.loadingSession.value,
  async (loading, wasLoading) => {
    if (wasLoading && !loading) {
      await nextTick()
      pinnedBottom.value = true
      scrollFeedToBottom()
    }
  },
)

async function ensureComposerSession(): Promise<string | null> {
  if (chat.activeSessionId.value) return chat.activeSessionId.value
  creatingSession = true
  try {
    return await chat.ensureSession()
  } finally {
    creatingSession = false
  }
}

async function submit() {
  const text = input.value
  if ((!text.trim() && !attachments.value.length) || chat.streaming.value || uploading.value) return
  const files = attachments.value.slice()
  input.value = ''
  attachments.value = []
  const accepted = await chat.sendMessage(text, pageContext.value, files)
  if (!accepted) {
    // 提交未能启动（例如创建会话失败）：回填用户输入与已上传附件。
    if (!input.value) input.value = text
    if (files.length) {
      const known = new Set(attachments.value.map((item) => item.attachment_id))
      attachments.value = [
        ...attachments.value,
        ...files.filter((item) => !known.has(item.attachment_id)),
      ]
    }
  }
}

function pickAttachment() {
  if (!supportsAttachments.value) return
  attachInput.value?.click()
}

async function onAttachment(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0]
  const inputEl = event.target as HTMLInputElement
  inputEl.value = ''
  if (!file || uploading.value || !supportsAttachments.value) return
  if (!/\.(csv|tsv)$/i.test(file.name)) {
    chat.error.value = '只支持 CSV/TSV 附件'
    return
  }
  if (file.size > MAX_ATTACHMENT_BYTES) {
    chat.error.value = '附件超过 20 MB'
    return
  }
  uploading.value = true
  chat.error.value = ''
  const generation = uploadGeneration
  try {
    const sessionId = await ensureComposerSession()
    if (!sessionId || generation !== uploadGeneration) return
    if (chat.activeSessionId.value !== sessionId) return
    const uploaded = await api.uploadChatAttachment(sessionId, file)
    if (generation !== uploadGeneration || chat.activeSessionId.value !== sessionId) return
    attachments.value.push(uploaded)
  } catch (err) {
    if (generation === uploadGeneration) {
      chat.error.value = err instanceof Error ? err.message : '附件上传失败'
    }
  } finally {
    if (generation === uploadGeneration) uploading.value = false
  }
}

function removeAttachment(id: string) {
  attachments.value = attachments.value.filter((item) => item.attachment_id !== id)
}

function onEnter(event: KeyboardEvent) {
  if (event.shiftKey || event.isComposing) return
  event.preventDefault()
  submit()
}

function switchMode() {
  if (props.mode === 'drawer') {
    chat.setDrawer(false)
    void router.push('/chat')
  } else {
    chat.setDrawer(true)
    void router.push('/')
  }
}


function pickSession(id: string) {
  if (!id) {
    startNewSession()
    return
  }
  manualSessionSwitch = true
  const before = chat.activeSessionId.value
  void chat.selectSession(id)
  if (chat.activeSessionId.value === before) manualSessionSwitch = false
}

function startNewSession() {
  if (chat.activeSessionId.value === '') {
    chat.newSession()
    input.value = ''
    attachments.value = []
    uploadGeneration += 1
    uploading.value = false
    return
  }
  manualSessionSwitch = true
  const ok = chat.newSession()
  if (!ok) manualSessionSwitch = false
}

function onSessionPick(event: Event) {
  const target = event.target as HTMLSelectElement
  const id = target.value
  pickSession(id)
  if (chat.activeSessionId.value !== id) {
    target.value = chat.activeSessionId.value
  }
}

function backendLabel(id: string): string {
  const b = backends.value.find((x) => x.id === id)
  if (!b) return id
  return b.available ? b.name : `${b.name}（不可用）`
}
</script>

<template>
  <div ref="root" class="ws" :class="`ws--${mode}`">
    <div class="ws__bar">
      <slot name="bar-left" />
      <span v-if="mode === 'drawer'" class="ws__title">
        <Icon name="message-square" :size="14" />
        <span>AI 助手</span>
      </span>
      <select
        v-if="mode === 'drawer' && chat.sessions.value.length && !narrow"
        class="input ws__sessions"
        :value="chat.activeSessionId.value"
        :disabled="chat.streaming.value"
        title="切换会话"
        aria-label="切换会话"
        @change="onSessionPick"
      >
        <option value="">新对话</option>
        <option v-for="s in chat.sessions.value" :key="s.session_id" :value="s.session_id">
          {{ s.title || '未命名会话' }}
        </option>
      </select>
      <button
        v-if="mode === 'drawer' && !narrow && chat.sessionsHasMore.value"
        class="icon-btn"
        type="button"
        :disabled="chat.sessionsLoading.value"
        title="加载更多会话"
        aria-label="加载更多会话"
        @click="chat.loadMoreSessions()"
      >
        <Icon name="chevron-down" :size="14" />
      </button>
      <select
        v-if="multiBackend && !narrow"
        class="input ws__backend"
        :value="chat.selectedBackendId.value"
        title="对话后端"
        @change="chat.setBackend(($event.target as HTMLSelectElement).value)"
      >
        <option v-for="b in backends" :key="b.id" :value="b.id" :disabled="!b.available" :title="b.reason">
          {{ backendLabel(b.id) }}
        </option>
      </select>
      <span
        v-if="soleBackend && !soleBackend.available"
        class="ws__backend-warn"
        :title="soleBackend.reason"
      >
        <Icon name="alert-circle" :size="12" />
        {{ soleBackend.reason || '当前对话后端不可用' }}
      </span>
      <span v-if="chat.runtimeMeta.value?.endpoint" class="ws__runtime mono" title="当前端点与数据级别上限">
        {{ chat.runtimeMeta.value.endpoint }} · {{ chat.runtimeMeta.value.data_class_ceiling }}
      </span>
      <button
        v-if="narrow && (multiBackend || (mode === 'drawer' && chat.sessions.value.length) || chat.runtimeMeta.value?.endpoint)"
        class="icon-btn ws__more-btn"
        type="button"
        title="会话与后端"
        aria-label="会话与后端"
        :aria-expanded="moreOpen"
        @click="moreOpen = !moreOpen"
      >
        <Icon name="more-horizontal" />
      </button>
      <div v-if="narrow && moreOpen" class="ws__more" role="dialog" aria-label="会话与后端">
        <div v-if="multiBackend" class="ws__more-section">
          <div class="ws__more-label">后端</div>
          <button
            v-for="b in backends"
            :key="b.id"
            type="button"
            class="ws__more-item"
            :class="{ 'is-active': chat.selectedBackendId.value === b.id }"
            :disabled="!b.available"
            :title="b.reason || b.name"
            @click="chat.setBackend(b.id); moreOpen = false"
          >
            {{ backendLabel(b.id) }}
          </button>
        </div>
        <div v-if="mode === 'drawer' && chat.sessions.value.length" class="ws__more-section">
          <div class="ws__more-label">会话</div>
          <button
            type="button"
            class="ws__more-item"
            :class="{ 'is-active': !chat.activeSessionId.value }"
            @click="startNewSession(); moreOpen = false"
          >
            新对话
          </button>
          <button
            v-for="s in chat.sessions.value"
            :key="s.session_id"
            type="button"
            class="ws__more-item"
            :class="{ 'is-active': chat.activeSessionId.value === s.session_id }"
            :title="s.title || '未命名会话'"
            @click="pickSession(s.session_id); moreOpen = false"
          >
            {{ s.title || '未命名会话' }}
          </button>
          <button
            v-if="chat.sessionsHasMore.value"
            type="button"
            class="ws__more-item muted"
            :disabled="chat.sessionsLoading.value"
            @click="chat.loadMoreSessions()"
          >
            {{ chat.sessionsLoading.value ? '加载中…' : '加载更多会话' }}
          </button>
        </div>
        <div v-if="chat.runtimeMeta.value?.endpoint" class="ws__more-meta mono">
          {{ chat.runtimeMeta.value.endpoint }} · {{ chat.runtimeMeta.value.data_class_ceiling }}
        </div>
      </div>

      <span class="ws__spacer" />
      <button
        v-if="!props.hideNewButton"
        class="icon-btn"
        type="button"
        title="新对话"
        aria-label="新对话"
        @click="startNewSession()"
      >
        <Icon name="plus" />
      </button>
      <button
        class="icon-btn"
        type="button"
        :title="mode === 'drawer' ? '独立页面' : '右侧抽屉'"
        :aria-label="mode === 'drawer' ? '独立页面' : '右侧抽屉'"
        @click="switchMode"
      >
        <Icon :name="mode === 'drawer' ? 'maximize' : 'minimize'" />
      </button>
      <button
        v-if="mode === 'drawer'"
        class="icon-btn"
        type="button"
        title="关闭"
        aria-label="关闭"
        @click="emit('close')"
      >
        <Icon name="x" />
      </button>
    </div>

    <div
      ref="feed"
      class="ws__feed"
      role="log"
      aria-live="polite"
      :aria-busy="chat.streaming.value ? 'true' : 'false'"
      aria-label="对话记录"
      @scroll="onScroll"
    >
      <div class="ws__feed-inner">
        <div v-if="!chat.messages.value.length" class="ws__empty">
          <span class="ws__empty-mark" aria-hidden="true">
            <Icon name="message-square" :size="20" />
          </span>
          <p class="ws__empty-title">bacmap 内置助手</p>
          <p class="muted ws__empty-sub">问数据、查任务、规划分析——结果直接引用样本/任务/计划标识。</p>
          <ul class="ws__limits">
            <li>
              <Icon name="shield" :size="12" />
              <span>只读工具：写操作仍需你在控制台确认（计划不会自动执行）</span>
            </li>
            <li v-if="chat.runtimeMeta.value?.endpoint">
              <Icon name="server" :size="12" />
              <span class="mono">
                端点 {{ chat.runtimeMeta.value.endpoint }} · 数据上限
                {{ chat.runtimeMeta.value.data_class_ceiling || 'D1' }}
              </span>
            </li>
          </ul>
          <div class="ws__starters">
            <button
              v-for="s in starters"
              :key="s"
              class="ws__starter"
              type="button"
              @click="input = s"
            >
              <span>{{ s }}</span>
              <Icon name="arrow-right" :size="13" class="ws__starter-arrow" />
            </button>
          </div>
        </div>

        <div
          v-for="msg in chat.messages.value"
          :key="msg.message_id"
          class="ws__msg"
          :class="`ws__msg--${msg.role}`"
        >
          <template v-if="msg.role === 'user'">
            <div class="ws__bubble ws__bubble--user">{{ msg.content }}</div>
          </template>
          <template v-else>
            <div class="ws__asst-head" aria-hidden="true">
              <span class="overline overline--accent ws__asst-kicker">助手</span>
              <span class="ws__asst-rule" />
            </div>

            <details v-if="msg.thinking" class="ws__thinking" :open="Boolean(msg.thinkingActive)">
              <summary>思考过程（{{ msg.thinking.length }} 字符）</summary>
              <div class="ws__thinking-body">{{ msg.thinking }}</div>
            </details>

            <div v-if="msg.tool_calls.length" class="ws__tools">
              <details v-for="call in msg.tool_calls" :key="call.id" class="ws__tool">
                <summary>
                  <span class="mono">{{ call.name }}</span>
                  <span v-if="!call.done" class="ws__tool-running">
                    {{ call.phase === 'args' ? '准备参数…' : '执行中…' }}
                  </span>
                </summary>
                <pre v-if="call.args" class="ws__tool-pre">{{ call.args }}</pre>
                <pre v-if="call.result" class="ws__tool-pre ws__tool-pre--result">{{ call.result.slice(0, 2000) }}</pre>
              </details>
            </div>

            <div
              v-if="msg.content"
              class="ws__bubble ws__bubble--assistant ws__md"
              @click="onMarkdownClick"
              v-html="md(msg.content)"
            />
            <div v-else-if="msg.streaming" class="ws__bubble ws__bubble--assistant muted">…</div>

            <template v-for="(card, ci) in msg.cards" :key="cardKey(card, ci)">
              <ChatPlanCard v-if="isPlanCard(card)" :card="card" :page-context="pageContext" />
              <template v-else-if="isTaskRef(card)">
                <RouterLink class="ws__taskref mono" :to="`/tasks/${card.task_id}`">
                  <Icon name="tasks" :size="12" />
                  任务 {{ shortId(card.task_id, 10) }}
                  <span v-if="taskState(card.task_id, card.state ?? '')" class="muted">
                    {{ taskState(card.task_id, card.state ?? '') }}
                  </span>
                </RouterLink>
                <TaskProgressSteps :task-id="card.task_id" />
              </template>
              <ChatFigureCard v-else-if="isFigureRef(card)" :card="card" :session-id="msg.session_id" />
              <ChatUiActionCard v-else-if="isUiActionCard(card)" :card="card" />
              <ChatDataCard v-else-if="isDataCard(card)" :card="card" />
            </template>
          </template>
        </div>

        <div v-if="chat.loadingSession.value" class="muted ws__loading">加载会话…</div>
      </div>
    </div>

    <div class="ws__composer">
      <div class="ws__composer-inner">
        <div v-if="chat.queueWaiting.value || livePhaseLabel" class="ws__status-row">
          <span v-if="chat.queueWaiting.value" class="ws__queue">
            <span class="ws__queue-dot" /> 模型槽位排队中…
          </span>
          <span v-if="livePhaseLabel" class="ws__phase mono" title="当前执行阶段">
            <span class="ws__phase-dot" /> {{ livePhaseLabel }}
          </span>
        </div>
        <button
          v-if="pageContext"
          class="ws__ctx"
          :class="{
            'ws__ctx--on': chat.includePageContext.value && !contextRedacted && !contextRedactedByCeiling,
            'ws__ctx--dim': contextRedacted || contextRedactedByCeiling,
          }"
          type="button"
          :title="contextTooltip"
          @click="chat.includePageContext.value = !chat.includePageContext.value"
        >
          附带上下文: {{ contextLabel }}
          <span v-if="!chat.includePageContext.value" class="muted">(已停用)</span>
          <span v-else-if="contextRedacted" class="muted">(上下文已按策略脱敏)</span>
          <span v-else-if="contextRedactedByCeiling" class="muted">
            ({{ chat.runtimeMeta.value?.data_class_ceiling }} 端点将脱敏)
          </span>
        </button>
        <div
          v-if="activeBackend && !activeBackend.available && !chat.error.value"
          class="ws__warn"
          role="status"
        >
          <Icon name="alert-circle" :size="13" />
          <span>{{ activeBackend.reason || '当前对话后端不可用' }}</span>
        </div>
        <div v-if="chat.error.value" class="ws__error" role="alert">
          {{ chat.error.value }}
          <button class="icon-btn" type="button" aria-label="关闭错误" @click="chat.error.value = ''">
            <Icon name="x" :size="12" />
          </button>
        </div>
        <div class="ws__composer-box">
          <div v-if="attachments.length" class="ws__attachments">
            <span v-for="item in attachments" :key="item.attachment_id" class="ws__attachment mono">
              {{ item.filename }}
              <button
                type="button"
                class="ws__attachment-x"
                :aria-label="`移除 ${item.filename}`"
                @click="removeAttachment(item.attachment_id)"
              >
                <Icon name="x" :size="10" />
              </button>
            </span>
          </div>
          <textarea
            ref="inputEl"
            v-model="input"
            class="ws__input"
            rows="1"
            aria-label="消息输入框"
            placeholder="输入消息，Enter 发送，Shift+Enter 换行"
            @keydown.enter="onEnter"
          />
          <div class="ws__inputrow">
            <input
              ref="attachInput"
              type="file"
              accept=".csv,.tsv"
              class="ws__attach-input"
              @change="onAttachment"
            />
            <button
              class="btn btn--ghost btn--sm ws__attach"
              type="button"
              :title="supportsAttachments ? '上传 CSV/TSV，用于 gaxis 出图' : '当前对话后端不支持上传附件'"
              :disabled="uploading || !supportsAttachments"
              @click="pickAttachment"
            >
              <Icon :name="uploading ? 'refresh-cw' : 'upload'" :size="14" />
            </button>
            <span class="ws__composer-spacer" />
            <button
              v-if="chat.streaming.value"
              class="btn btn--danger btn--sm ws__send"
              type="button"
              title="停止"
              @click="chat.stopStreaming()"
            >
              <Icon name="square" :size="13" />
              <span>停止</span>
            </button>
            <button
              v-else
              class="btn btn--primary btn--sm ws__send"
              type="button"
              title="发送"
              :disabled="(!input.trim() && !attachments.length) || uploading"
              @click="submit"
            >
              <Icon name="send" :size="13" />
              <span>发送</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ws {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--bg);
  color: var(--text-1);
}
.ws--drawer {
  background: var(--panel);
}
.ws__bar {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: 10px 14px;
  min-height: 48px;
  background: var(--panel);
  border-bottom: 1px solid var(--border);
}
.ws--drawer .ws__bar {
  min-height: var(--topbar-height);
}
.ws--page .ws__bar {
  padding: 10px 20px;
}
.ws__more-btn[aria-expanded='true'] {
  background: var(--surface-hover);
  color: var(--text-1);
}
.ws__more {
  position: absolute;
  top: calc(100% - 4px);
  right: var(--sp-3);
  z-index: 20;
  display: grid;
  gap: 8px;
  width: min(260px, calc(100% - 24px));
  max-height: 60vh;
  overflow-y: auto;
  padding: 10px;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-card);
  background: var(--surface-raised);
  box-shadow: var(--shadow-pop);
}
.ws__more-section {
  display: grid;
  gap: 2px;
}
.ws__more-label {
  padding: 2px 4px;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
}
.ws__more-item {
  padding: 6px 8px;
  border: 0;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: var(--fs-sm);
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition:
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}
.ws__more-item:hover:not(:disabled) {
  background: var(--surface-hover);
  color: var(--text-1);
}
.ws__more-item.is-active {
  background: var(--accent-soft);
  color: var(--text-1);
  font-weight: 560;
}
.ws__more-item:disabled {
  color: var(--text-4);
  cursor: not-allowed;
}
.ws__more-meta {
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
  color: var(--text-3);
  font-size: var(--fs-2xs);
}
.ws__title {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  gap: 7px;
  font-family: var(--font-display);
  font-size: 18px;
  font-weight: 500;
  letter-spacing: -0.01em;
  color: var(--text-1);
  white-space: nowrap;
}
.ws__title svg {
  color: var(--accent);
}
.ws__backend {
  max-width: 156px;
  min-width: 0;
  min-height: 30px;
  height: 30px;
  flex: 0 1 auto;
  font-size: var(--fs-xs);
  padding: 0 8px;
  border-radius: var(--r-sm);
}
.ws__sessions {
  max-width: 132px;
  min-width: 0;
  min-height: 30px;
  height: 30px;
  flex: 0 1 auto;
  font-size: var(--fs-xs);
  padding: 0 8px;
  border-radius: var(--r-sm);
}
.ws__runtime {
  font-size: var(--fs-2xs);
  color: var(--text-3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 2px 9px;
}
.ws__spacer {
  flex: 1;
}
.ws__feed {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 0;
  scrollbar-width: thin;
  scrollbar-color: var(--border) transparent;
}
.ws__feed::-webkit-scrollbar {
  width: 6px;
}
.ws__feed::-webkit-scrollbar-track {
  background: transparent;
}
.ws__feed::-webkit-scrollbar-thumb {
  border-radius: 999px;
  background: var(--border);
}
.ws__feed-inner {
  width: 100%;
  max-width: 840px;
  min-height: 100%;
  margin: 0 auto;
  padding: var(--sp-6) var(--sp-6) var(--sp-8);
  display: flex;
  flex-direction: column;
  gap: var(--sp-5);
}
.ws--drawer .ws__feed-inner {
  max-width: 100%;
  padding: var(--sp-4) var(--sp-4) var(--sp-6);
  gap: var(--sp-4);
}
.ws__empty {
  margin: auto;
  text-align: center;
  color: var(--text-3);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-3);
  max-width: 640px;
  width: 100%;
  padding: var(--sp-3) 0;
}
.ws--drawer .ws__empty {
  max-width: 440px;
}
.ws__empty-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border: 1px solid var(--border);
  border-radius: 50%;
  background: var(--surface);
  color: var(--accent);
}
.ws__empty-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 500;
  letter-spacing: -0.015em;
  color: var(--text-1);
}
.ws__empty-sub {
  margin: 0;
  max-width: 48ch;
  font-size: var(--fs-sm);
  line-height: 1.55;
}
.ws__limits {
  list-style: none;
  margin: 0;
  padding: 8px 12px;
  width: 100%;
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 6px 18px;
  text-align: left;
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  border-radius: var(--r-ctl);
  background: var(--surface);
  font-size: var(--fs-xs);
}
.ws--drawer .ws__limits {
  flex-direction: column;
  gap: 6px;
}
.ws__limits li {
  display: flex;
  align-items: center;
  gap: 6px;
  line-height: 1.45;
}
.ws__limits svg {
  flex-shrink: 0;
  color: var(--accent);
}
.ws__starters {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  width: 100%;
  margin-top: 2px;
}
.ws--drawer .ws__starters {
  grid-template-columns: 1fr;
  gap: 6px;
}
@media (max-width: 680px) {
  .ws__starters {
    grid-template-columns: 1fr;
  }
}
.ws__starter {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  width: 100%;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-2);
  border-radius: var(--r-ctl);
  padding: 9px 12px;
  cursor: pointer;
  font-size: var(--fs-sm);
  text-align: left;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}
.ws__starter:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
  color: var(--text-1);
}
.ws__starter-arrow {
  color: var(--text-4);
  flex-shrink: 0;
  transition:
    color var(--t-micro) var(--ease-out),
    transform var(--t-micro) var(--ease-out);
}
.ws__starter:hover .ws__starter-arrow {
  color: var(--accent);
  transform: translateX(2px);
}
.ws__msg {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.ws__msg--user {
  align-items: flex-end;
}
.ws__msg--assistant {
  align-items: stretch;
}
.ws__asst-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 2px;
}
.ws__asst-kicker {
  font-size: 10px;
}
.ws__asst-rule {
  flex: 1;
  height: 1px;
  background: var(--border-subtle);
}
.ws__bubble {
  font-size: var(--fs-body);
  line-height: 1.65;
  word-break: break-word;
}
.ws__bubble--user {
  max-width: min(86%, 580px);
  padding: 10px 15px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  color: var(--text-1);
  line-height: 1.6;
  white-space: pre-wrap;
}
.ws__bubble--assistant {
  background: transparent;
  border: 0;
  border-radius: 0;
  padding: 0;
  width: 100%;
  max-width: 100%;
  color: var(--text-2);
  line-height: 1.72;
}
.ws__md :deep(p) {
  margin: 0 0 0.85em;
}
.ws__md :deep(p:last-child) {
  margin-bottom: 0;
}
.ws__md :deep(strong) {
  color: var(--text-1);
  font-weight: 600;
}
.ws__md :deep(h1),
.ws__md :deep(h2),
.ws__md :deep(h3),
.ws__md :deep(h4),
.ws__md :deep(h5),
.ws__md :deep(h6) {
  font-family: var(--font-display);
  font-weight: 520;
  color: var(--text-1);
  letter-spacing: -0.01em;
  line-height: 1.3;
  margin: 1.1em 0 0.45em;
}
.ws__md :deep(h3) {
  font-size: 18px;
}
.ws__md :deep(h4) {
  font-size: 16px;
}
.ws__md :deep(h5),
.ws__md :deep(h6) {
  font-size: var(--fs-body);
}
.ws__md :deep(:first-child) {
  margin-top: 0;
}
.ws__md :deep(blockquote) {
  margin: var(--sp-3) 0;
  padding: 4px var(--sp-4);
  border-left: 2px solid var(--accent);
  color: var(--text-3);
  font-style: italic;
}
.ws__md :deep(hr) {
  border: 0;
  border-top: 1px solid var(--border);
  margin: var(--sp-4) 0;
}
.ws__md :deep(pre) {
  margin: var(--sp-3) 0;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  padding: 12px 14px;
  overflow-x: auto;
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  line-height: 1.6;
  font-variant-numeric: tabular-nums lining-nums;
}
.ws__md :deep(code) {
  font-family: var(--font-mono);
  font-size: 0.88em;
  background: var(--surface-faint);
  border: 1px solid var(--border-subtle);
  border-radius: 4px;
  padding: 1px 5px;
  color: var(--text-1);
}
.ws__md :deep(pre code) {
  background: none;
  border: 0;
  padding: 0;
  color: inherit;
}
.ws__md :deep(.md-table-wrap) {
  max-width: 100%;
  overflow-x: auto;
  margin: var(--sp-3) 0;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
}
.ws__md :deep(.md-table-wrap:last-child) {
  margin-bottom: 0;
}
.ws__md :deep(table) {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--fs-xs);
  font-variant-numeric: tabular-nums lining-nums;
}
.ws__md :deep(th),
.ws__md :deep(td) {
  border: 0;
  border-bottom: 1px solid var(--border-subtle);
  padding: 7px 11px;
  text-align: left;
}
.ws__md :deep(th) {
  background: var(--panel);
  border-bottom: 1px solid var(--border);
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}
.ws__md :deep(tbody tr:last-child td) {
  border-bottom: 0;
}
.ws__md :deep(tbody tr:hover) {
  background: var(--surface-hover);
}
.ws__md :deep(a) {
  color: var(--link);
  text-decoration: underline;
  text-decoration-color: var(--accent-line);
  text-underline-offset: 3px;
}
.ws__md :deep(a:hover) {
  text-decoration-color: var(--accent);
}
.ws__md :deep(ul),
.ws__md :deep(ol) {
  margin: 0 0 0.85em;
  padding-left: 1.4em;
}
.ws__md :deep(li + li) {
  margin-top: 0.25em;
}
.ws__thinking summary,
.ws__tool summary {
  cursor: pointer;
  color: var(--text-3);
  font-size: var(--fs-xs);
  display: inline-flex;
  gap: var(--sp-2);
  align-items: center;
}
.ws__thinking summary:hover,
.ws__tool summary:hover {
  color: var(--text-1);
}
.ws__thinking-body {
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.55;
  white-space: pre-wrap;
  border-left: 2px solid var(--border);
  padding-left: var(--sp-3);
  margin-top: 6px;
}
.ws__tools {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ws__tool {
  border-left: 2px solid var(--border-subtle);
  padding-left: var(--sp-3);
}
.ws__tool-running {
  color: var(--st-running-text);
  font-size: var(--fs-2xs);
}
.ws__tool-pre {
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  padding: 8px 10px;
  margin: 6px 0 0;
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 180px;
  overflow: auto;
}
.ws__taskref {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--link);
  background: var(--surface);
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  border-radius: var(--r-sm);
  padding: 4px 10px;
  font-size: var(--fs-xs);
  align-self: flex-start;
  transition:
    background-color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out);
}
.ws__taskref:hover {
  background: var(--surface-hover);
  border-color: var(--border-strong);
  border-left-color: var(--accent);
}
.ws__composer {
  flex-shrink: 0;
  border-top: 1px solid var(--border-subtle);
  padding: var(--sp-3) var(--sp-6) var(--sp-4);
  background: var(--bg);
}
.ws--drawer .ws__composer {
  padding: var(--sp-2) var(--sp-3) var(--sp-3);
  background: var(--panel);
}
.ws__composer-inner {
  width: 100%;
  max-width: 840px;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.ws__composer-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px 10px 14px;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-lg);
  background: var(--surface);
  transition:
    border-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out);
}
.ws__composer-box:focus-within {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--focus-ring);
}
.ws__status-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ws__queue {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  color: var(--st-await-text);
  font-size: var(--fs-xs);
}
.ws__queue-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--st-await-dot);
  animation: ws-pulse 1.2s infinite;
}
.ws__phase {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface);
  color: var(--st-running-text);
  font-size: var(--fs-2xs);
}
.ws__phase-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--st-running-dot);
  animation: ws-pulse 1.2s infinite;
}
@keyframes ws-pulse {
  50% {
    opacity: 0.3;
  }
}
.ws__ctx {
  align-self: flex-start;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-3);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: var(--fs-xs);
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    color var(--t-micro) var(--ease-out);
}
.ws__ctx:hover {
  border-color: var(--border-strong);
}
.ws__ctx--on {
  color: var(--accent);
  border-color: var(--accent-line);
  background: var(--accent-soft);
}
.ws__ctx--dim {
  opacity: 0.65;
  border-style: dashed;
}
.ws__warn {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-2);
  background: var(--st-await-bg);
  border: 1px solid var(--st-await-line);
  border-left: 3px solid var(--st-await-dot);
  color: var(--st-await-text);
  border-radius: var(--r-ctl);
  padding: 6px 10px;
  font-size: var(--fs-xs);
  line-height: 1.45;
}
.ws__warn :deep(.icon) {
  flex-shrink: 0;
  margin-top: 2px;
}
.ws__error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  background: var(--st-fail-bg);
  border: 1px solid var(--st-fail-line);
  border-left: 3px solid var(--st-fail-dot);
  color: var(--st-fail-text);
  border-radius: var(--r-ctl);
  padding: 6px 10px;
  font-size: var(--fs-xs);
}
.ws__inputrow {
  display: flex;
  gap: var(--sp-2);
  align-items: center;
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
}
.ws__input {
  width: 100%;
  min-height: 40px;
  max-height: 160px;
  padding: 2px 0;
  border: 0;
  background: transparent;
  color: var(--text-1);
  resize: none;
  overflow-y: hidden;
  font-size: var(--fs-body);
  line-height: 1.55;
  scrollbar-width: thin;
  scrollbar-color: var(--border) transparent;
}
.ws__input::placeholder {
  color: var(--text-4);
}
.ws__input:focus,
.ws__input:focus-visible {
  outline: none;
}
.ws__composer-spacer {
  flex: 1;
}
.ws__send {
  flex-shrink: 0;
}
.ws__loading {
  text-align: center;
  font-size: var(--fs-xs);
}
.ws__attach-input {
  display: none;
}
.ws__attach {
  flex: 0 0 auto;
  width: 30px;
  padding: 0;
}
.ws__attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ws__attachment {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 100%;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--panel);
  color: var(--text-2);
  font-size: var(--fs-2xs);
}
.ws__attachment-x {
  display: inline-grid;
  place-items: center;
  border: 0;
  background: transparent;
  color: var(--text-4);
  cursor: pointer;
  padding: 0;
}
.ws__attachment-x:hover {
  color: var(--text-1);
}
</style>
