import { ref } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'
import { api } from '../api'
import { streamChatRun } from '../lib/agui'
import { useToast } from './useToast'
import type {
  AgUiEvent,
  ChatAttachmentUpload,
  ChatCapabilities,
  ChatCard,
  ChatFigureCard,
  ChatMessage,
  ChatPageContext,
  ChatPlanCard,
  ChatSession,
  ChatTaskRefCard,
} from '../types'

const config = ref<ChatCapabilities | null>(null)
const drawerOpen = ref(localStorage.getItem('bacmap-chat-drawer') === '1')
const sessions = ref<ChatSession[]>([])
const sessionsLoading = ref(false)
const sessionsHasMore = ref(false)
const SESSION_PAGE_SIZE = 50
const activeSessionId = ref('')
const messages = ref<ChatMessage[]>([])
const streaming = ref(false)
const sessionCreating = ref(false)
const queueWaiting = ref(false)
const runtimeMeta = ref<{
  endpoint?: string
  location?: string
  data_class_ceiling?: string
} | null>(null)
const selectedBackendId = ref('builtin')
const includePageContext = ref(true)
const error = ref('')
const loadingSession = ref(false)

let initialized = false
let controller: AbortController | null = null
/** Bumped on every user-initiated session switch/new so late responses are ignored. */
let sessionGeneration = 0
let ensureSessionPromise: Promise<string | null> | null = null
let sessionsRequestGeneration = 0

function persistDrawer() {
  localStorage.setItem('bacmap-chat-drawer', drawerOpen.value ? '1' : '0')
}

function toggleDrawer() {
  drawerOpen.value = !drawerOpen.value
  persistDrawer()
}

function setDrawer(open: boolean) {
  drawerOpen.value = open
  persistDrawer()
}

const ENTITY_ROUTES: Array<[RegExp, string]> = [
  [/^\/samples\/([^/?#]+)/, 'sample'],
  [/^\/specimens\/([^/?#]+)/, 'specimen'],
  [/^\/isolates\/([^/?#]+)/, 'isolate'],
  [/^\/runs\/([^/?#]+)/, 'run'],
  [/^\/tasks\/([^/?#]+)/, 'task'],
  [/^\/plans\/([^/?#]+)/, 'plan'],
  [/^\/research\/studies\/([^/?#]+)/, 'study'],
  [/^\/research\/sessions\/([^/?#]+)/, 'research_session'],
  [/^\/research\/hotspots\/([^/?#]+)/, 'research_hotspot'],
  [/^\/research\/claims\/([^/?#]+)/, 'research_claim'],
  [/^\/research\/references(?:\/|$)/, 'research_reference'],
]

export function pageContextFromRoute(
  route: Pick<RouteLocationNormalizedLoaded, 'fullPath' | 'path' | 'meta'>,
): ChatPageContext | null {
  const path = route.path
  for (const [pattern, entityType] of ENTITY_ROUTES) {
    const match = path.match(pattern)
    if (match) {
      return {
        route: route.fullPath,
        entity_type: entityType,
        entity_id: match[1] ? decodeURIComponent(match[1]) : '',
        title: String(route.meta.title ?? ''),
      }
    }
  }
  return null
}

async function init(cap?: ChatCapabilities) {
  const startedAt = performance.now()
  if (cap) config.value = cap
  if (!config.value) {
    try {
      config.value = await api.chatConfig()
    } catch {
      return
    }
  }
  if (!config.value?.enabled) return
  if (!config.value.backends.some((b) => b.id === selectedBackendId.value)) {
    const preferred =
      config.value.backends.find(
        (b) => b.id === config.value?.default_backend && b.available,
      ) ?? config.value.backends.find((b) => b.available)
    if (preferred) selectedBackendId.value = preferred.id
  }
  if (initialized) return
  initialized = true
  await refreshSessions()
  // 冷启动可见性（v1.10.63）：首开会话页曾出现数十秒空白，留一条可复现的耗时读数。
  console.debug(`[bacmap] chat init ${Math.round(performance.now() - startedAt)} ms`)
}

async function refreshSessions() {
  if (!config.value?.enabled) return
  const token = ++sessionsRequestGeneration
  sessionsLoading.value = true
  try {
    const body = await api.listChatSessions(SESSION_PAGE_SIZE, 0)
    if (token !== sessionsRequestGeneration) return
    sessions.value = body.items
    sessionsHasMore.value = body.items.length >= SESSION_PAGE_SIZE
  } catch {
    // 会话列表失败不打断控制台。
  } finally {
    if (token === sessionsRequestGeneration) sessionsLoading.value = false
  }
}

async function loadMoreSessions() {
  if (!config.value?.enabled || sessionsLoading.value || !sessionsHasMore.value) return
  const token = ++sessionsRequestGeneration
  sessionsLoading.value = true
  try {
    const offset = sessions.value.length
    const body = await api.listChatSessions(SESSION_PAGE_SIZE, offset)
    if (token !== sessionsRequestGeneration) return
    const known = new Set(sessions.value.map((item) => item.session_id))
    sessions.value = [
      ...sessions.value,
      ...body.items.filter((item) => !known.has(item.session_id)),
    ]
    sessionsHasMore.value = body.items.length >= SESSION_PAGE_SIZE
  } catch (exc) {
    if (token === sessionsRequestGeneration) {
      error.value = exc instanceof Error ? exc.message : '加载更多会话失败'
    }
  } finally {
    if (token === sessionsRequestGeneration) sessionsLoading.value = false
  }
}

async function selectSession(id: string): Promise<boolean> {
  if (!id) return false
  if (streaming.value) {
    error.value = '回复仍在生成，请先停止或等待完成后再切换会话。'
    return false
  }
  const generation = ++sessionGeneration
  ensureSessionPromise = null
  activeSessionId.value = id
  messages.value = []
  error.value = ''
  loadingSession.value = true
  try {
    const body = await api.getChatSession(id)
    if (generation !== sessionGeneration || activeSessionId.value !== id) return false
    messages.value = body.messages
    if (body.session.backend_id) selectedBackendId.value = body.session.backend_id
    return true
  } catch (exc) {
    if (generation !== sessionGeneration || activeSessionId.value !== id) return false
    error.value = exc instanceof Error ? exc.message : String(exc)
    messages.value = []
    activeSessionId.value = ''
    return false
  } finally {
    if (generation === sessionGeneration) loadingSession.value = false
  }
}

function newSession(): boolean {
  if (streaming.value) {
    error.value = '回复仍在生成，请先停止或等待完成后再新建对话。'
    return false
  }
  sessionGeneration += 1
  ensureSessionPromise = null
  activeSessionId.value = ''
  messages.value = []
  error.value = ''
  loadingSession.value = false
  queueWaiting.value = false
  return true
}

async function renameSession(id: string, title: string) {
  try {
    const updated = await api.updateChatSession(id, { title })
    const row = sessions.value.find((s) => s.session_id === id)
    if (row) row.title = updated.title
  } catch (exc) {
    useToast().err(exc instanceof Error ? exc.message : String(exc))
  }
}

async function removeSession(id: string) {
  if (streaming.value && activeSessionId.value === id) {
    error.value = '回复仍在生成，请先停止后再删除该会话。'
    return
  }
  try {
    await api.deleteChatSession(id)
    sessions.value = sessions.value.filter((s) => s.session_id !== id)
    if (activeSessionId.value === id) newSession()
  } catch (exc) {
    useToast().err(exc instanceof Error ? exc.message : String(exc))
  }
}

async function setBackend(id: string) {
  selectedBackendId.value = id
  const sessionId = activeSessionId.value
  if (!sessionId) return
  try {
    await api.updateChatSession(sessionId, { backend_id: id })
  } catch {
    // 后端偏好写失败不影响对话。
  }
}

function localMessage(
  role: ChatMessage['role'],
  content: string,
  sessionId: string,
): ChatMessage {
  return {
    message_id: `local-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    session_id: sessionId,
    role,
    content,
    thinking: '',
    tool_calls: [],
    cards: [],
    backend_id: '',
    created_at: new Date().toISOString(),
  }
}

function upsertCard(cards: ChatCard[], card: ChatCard): void {
  if (card.kind === 'bacmap.plan_card') {
    const plan = card as ChatPlanCard
    // 同一 plan 的 revise/get 只保留最新版本的卡片。
    const idx = cards.findIndex(
      (c) => c.kind === 'bacmap.plan_card' && (c as ChatPlanCard).plan_id === plan.plan_id,
    )
    if (idx >= 0) cards.splice(idx, 1, card)
    else cards.push(card)
    return
  }
  if (card.kind === 'bacmap.figure_ref') {
    const fig = card as ChatFigureCard
    const idx = cards.findIndex(
      (c) =>
        c.kind === 'bacmap.figure_ref' &&
        (c as ChatFigureCard).figure_id === fig.figure_id &&
        (c as ChatFigureCard).run_id === fig.run_id,
    )
    if (idx >= 0) cards.splice(idx, 1, card)
    else cards.push(card)
    return
  }
  if (card.kind === 'bacmap.task_ref') {
    const ref = card as ChatTaskRefCard
    const idx = cards.findIndex(
      (c) => c.kind === 'bacmap.task_ref' && (c as ChatTaskRefCard).task_id === ref.task_id,
    )
    if (idx >= 0) cards.splice(idx, 1, card)
    else cards.push(card)
    return
  }
  cards.push(card)
}

function applyEvent(ev: AgUiEvent, draft: ChatMessage): void {
  switch (ev.type) {
    case 'STATE_SNAPSHOT': {
      const snap = ev.snapshot as Record<string, unknown>
      runtimeMeta.value = {
        endpoint: typeof snap.endpoint === 'string' ? snap.endpoint : undefined,
        location: typeof snap.location === 'string' ? snap.location : undefined,
        data_class_ceiling:
          typeof snap.data_class_ceiling === 'string' ? snap.data_class_ceiling : undefined,
      }
      break
    }
    case 'THINKING_TEXT_MESSAGE_CONTENT':
      draft.thinking += ev.delta
      break
    case 'TEXT_MESSAGE_CONTENT':
      draft.content += ev.delta
      break
    case 'TOOL_CALL_START':
      draft.tool_calls.push({
        id: ev.toolCallId,
        name: ev.toolCallName,
        args: '',
        result: '',
        done: false,
      })
      break
    case 'TOOL_CALL_ARGS': {
      const call = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (call) call.args += ev.delta
      break
    }
    case 'TOOL_CALL_END': {
      const call = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (call) call.done = true
      break
    }
    case 'TOOL_CALL_RESULT': {
      const call = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (call) {
        call.result = ev.content
        call.done = true
      }
      break
    }
    case 'CUSTOM': {
      if (ev.name === 'bacmap.queue_status') {
        const value = ev.value as { queued?: boolean }
        queueWaiting.value = value.queued === true
      } else if (
        ev.name === 'bacmap.plan_card' ||
        ev.name === 'bacmap.task_ref' ||
        ev.name === 'bacmap.figure_ref'
      ) {
        const value = ev.value as Record<string, unknown>
        upsertCard(draft.cards, { kind: ev.name, ...value } as ChatCard)
      }
      break
    }
    case 'RUN_ERROR':
      error.value = ev.message
      break
    default:
      break
  }
}

async function ensureSession(): Promise<string | null> {
  if (activeSessionId.value) return activeSessionId.value
  if (ensureSessionPromise) return ensureSessionPromise
  const generation = sessionGeneration
  sessionCreating.value = true
  ensureSessionPromise = (async () => {
    try {
      const session = await api.createChatSession({ backend_id: selectedBackendId.value })
      if (generation === sessionGeneration) {
        activeSessionId.value = session.session_id
      }
      await refreshSessions()
      if (generation !== sessionGeneration) return null
      return session.session_id
    } catch (exc) {
      error.value = exc instanceof Error ? exc.message : String(exc)
      return null
    } finally {
      sessionCreating.value = false
      ensureSessionPromise = null
    }
  })()
  return ensureSessionPromise
}

/**
 * Send one chat message. Returns `true` once the local message/draft was
 * committed (even if the stream later errors), `false` when nothing could be
 * started so the composer can restore the user's draft/attachments.
 */
async function sendMessage(
  text: string,
  pageContext: ChatPageContext | null,
  attachments: ChatAttachmentUpload[] = [],
): Promise<boolean> {
  const content = text.trim()
  if ((!content && !attachments.length) || streaming.value) return false
  if (loadingSession.value) {
    error.value = '正在加载会话，请稍候再发送。'
    return false
  }
  // Lock synchronously before any await so rapid double submits cannot create
  // two sessions or two concurrent streams.
  streaming.value = true
  queueWaiting.value = false
  error.value = ''
  const localController = new AbortController()
  controller = localController
  let accepted = false
  let runSessionId = ''
  let draft: ChatMessage | null = null
  try {
    const sessionId = await ensureSession()
    if (!sessionId) return false
    if (localController.signal.aborted) return false
    runSessionId = sessionId
    const names = attachments.map((item) => item.filename).join('、')
    const display = content || `请分析附件：${names}`
    messages.value.push(
      localMessage('user', names ? `${display}\n\n附件：${names}` : display, runSessionId),
    )
    draft = localMessage('assistant', '', runSessionId)
    draft.streaming = true
    draft.backend_id = selectedBackendId.value
    messages.value.push(draft)
    accepted = true
    const currentDraft = draft
    await streamChatRun({
      sessionId: runSessionId,
      message: display,
      backendId: selectedBackendId.value,
      pageContext: includePageContext.value ? pageContext : null,
      attachmentIds: attachments.map((item) => item.attachment_id),
      signal: localController.signal,
      onEvent: (ev) => applyEvent(ev, currentDraft),
    })
  } catch (exc) {
    if (exc instanceof DOMException && exc.name === 'AbortError') {
      // 用户主动停止：保留已收到的内容。
    } else {
      error.value = exc instanceof Error ? exc.message : String(exc)
    }
  } finally {
    if (draft) draft.streaming = false
    if (controller === localController) controller = null
    streaming.value = false
    queueWaiting.value = false
    void refreshSessions()
    if (accepted && runSessionId) {
      // 与服务端持久化对齐（真实 message_id / tool_calls / cards）。
      // 只更新发起请求时绑定的会话，防止切换后覆盖其它会话。
      try {
        const body = await api.getChatSession(runSessionId)
        if (activeSessionId.value === runSessionId) messages.value = body.messages
      } catch {
        // 保留本地草稿，不打断。
      }
    }
  }
  return accepted
}

function stopStreaming() {
  controller?.abort()
}

async function confirmPlanCard(card: ChatPlanCard) {
  const toast = useToast()
  try {
    const rec = await api.confirmPlan(card.plan_id, {
      version: card.version,
      plan_hash: card.plan_hash,
      confirmer: 'web',
    })
    card.state = rec.state
    card.task_ids = rec.task_ids ?? []
    toast.ok(`计划 ${card.plan_id.slice(0, 8)} 已确认提交`)
  } catch (exc) {
    toast.err(exc instanceof Error ? exc.message : String(exc))
  }
}

async function rejectPlanCard(card: ChatPlanCard, reason: string) {
  const toast = useToast()
  try {
    const rec = await api.rejectPlan(card.plan_id, { version: card.version, reason })
    card.state = rec.state
    toast.info(`计划 ${card.plan_id.slice(0, 8)} 已拒绝`)
  } catch (exc) {
    toast.err(exc instanceof Error ? exc.message : String(exc))
  }
}

export function useChat() {
  return {
    config,
    drawerOpen,
    sessions,
    sessionsLoading,
    sessionsHasMore,
    activeSessionId,
    messages,
    streaming,
    sessionCreating,
    queueWaiting,
    runtimeMeta,
    selectedBackendId,
    includePageContext,
    error,
    loadingSession,
    toggleDrawer,
    setDrawer,
    pageContextFromRoute,
    init,
    refreshSessions,
    loadMoreSessions,
    selectSession,
    newSession,
    ensureSession,
    renameSession,
    removeSession,
    setBackend,
    sendMessage,
    stopStreaming,
    confirmPlanCard,
    rejectPlanCard,
  }
}
