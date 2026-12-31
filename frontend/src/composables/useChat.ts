import { computed, ref } from 'vue'
import type { RouteLocationNormalizedLoaded } from 'vue-router'
import { api } from '../api'
import { applyJsonPatch, streamChatRun } from '../lib/agui'
import { safeGetStorage, safeSetStorage } from '../lib/storage'
import { useAuth } from './useAuth'
import { livePageContext } from './usePageContext'
import { useTaskEvents } from './useTaskEvents'
import { useToast } from './useToast'
import type {
  AgUiEvent,
  ChatAttachmentUpload,
  ChatCapabilities,
  ChatCard,
  ChatDataCard,
  ChatFigureCard,
  ChatInterrupt,
  ChatMessage,
  ChatPageContext,
  ChatPlanCard,
  ChatRuntimeMeta,
  ChatSession,
  ChatTaskRefCard,
  ChatUiActionCard,
  PlanRecord,
} from '../types'

const config = ref<ChatCapabilities | null>(null)
const configError = ref('')
const drawerOpen = ref(safeGetStorage('bacmap-chat-drawer') === '1')
const sessions = ref<ChatSession[]>([])
const sessionsLoading = ref(false)
const sessionsHasMore = ref(false)
const SESSION_PAGE_SIZE = 50
const activeSessionId = ref('')
const messages = ref<ChatMessage[]>([])
const streaming = ref(false)
const sessionCreating = ref(false)
const queueWaiting = ref(false)
const activeStep = ref<string | null>(null)
const runtimeMeta = ref<ChatRuntimeMeta | null>(null)
const selectedBackendId = ref('')
const includePageContext = ref(true)
const error = ref('')
const loadingSession = ref(false)
const unreadSessionIds = ref<Set<string>>(new Set())
const unreadCount = computed(() => unreadSessionIds.value.size)
const chatPageActive = ref(false)

let initialized = false
let chatMessageSubscribed = false
let controller: AbortController | null = null
/** Bumped on every user-initiated session switch/new so late responses are ignored. */
let sessionGeneration = 0
/** Monotonic token per sendMessage / session transition so late post-stream syncs cannot clobber newer runs. */
let runSeq = 0
let ensureSessionPromise: Promise<string | null> | null = null
let sessionsRequestGeneration = 0

function markSessionRead(id: string) {
  if (!id || !unreadSessionIds.value.has(id)) return
  const next = new Set(unreadSessionIds.value)
  next.delete(id)
  unreadSessionIds.value = next
}

function markSessionUnread(id: string) {
  if (!id || unreadSessionIds.value.has(id)) return
  const next = new Set(unreadSessionIds.value)
  next.add(id)
  unreadSessionIds.value = next
}

function isChatVisible(): boolean {
  if (drawerOpen.value || chatPageActive.value) return true
  if (typeof window !== 'undefined' && /\/chat\/?$/.test(window.location.pathname)) return true
  return false
}

function setChatPageActive(active: boolean) {
  chatPageActive.value = active
  if (active && activeSessionId.value && unreadSessionIds.value.has(activeSessionId.value)) {
    const id = activeSessionId.value
    markSessionRead(id)
    if (!streaming.value) void reloadActiveSession(id)
  }
}

function persistDrawer() {
  safeSetStorage('bacmap-chat-drawer', drawerOpen.value ? '1' : '0')
}

function toggleDrawer() {
  setDrawer(!drawerOpen.value)
}

function setDrawer(open: boolean) {
  drawerOpen.value = open
  persistDrawer()
  if (open && activeSessionId.value && unreadSessionIds.value.has(activeSessionId.value)) {
    const id = activeSessionId.value
    markSessionRead(id)
    if (!streaming.value) void reloadActiveSession(id)
  }
}

const ENTITY_ROUTES: Array<[RegExp, string]> = [
  [/^\/samples\/([^/?#]+)\/?$/, 'sample'],
  [/^\/specimens\/([^/?#]+)\/?$/, 'specimen'],
  [/^\/isolates\/(?!species(?:\/|$))([^/?#]+)\/?$/, 'isolate'],
  [/^\/runs\/([^/?#]+)\/?$/, 'run'],
  [/^\/tasks\/([^/?#]+)\/?$/, 'task'],
  [/^\/plans\/([^/?#]+)\/?$/, 'plan'],
  [/^\/gom\/([^/?#]+)\/?$/, 'gom'],
  [/^\/research\/dag\/([^/?#]+)\/?$/, 'dag'],
  [/^\/research\/studies\/([^/?#]+)(?:\/package)?\/?$/, 'study'],
  [/^\/research\/sessions\/([^/?#]+)\/?$/, 'research_session'],
  [/^\/research\/hotspots\/([^/?#]+)\/?$/, 'research_hotspot'],
  [/^\/research\/claims\/([^/?#]+)\/?$/, 'research_claim'],
  [/^\/research\/references\/?$/, 'research_reference'],
]

function safeDecodeRouteSegment(raw: string): string {
  try {
    return decodeURIComponent(raw)
  } catch {
    return raw
  }
}

function stripQueryAndHash(raw: string): string {
  const q = raw.indexOf('?')
  const h = raw.indexOf('#')
  const cut = q >= 0 && h >= 0 ? Math.min(q, h) : Math.max(q, h)
  return cut >= 0 ? raw.slice(0, cut) : raw
}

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
        entity_id: match[1] ? safeDecodeRouteSegment(match[1]) : '',
        title: String(route.meta.title ?? ''),
      }
    }
  }
  return null
}

/** 合并路由推导上下文与当前挂载视图通过 `publishPageContext` 发布的富上下文。 */
export function effectivePageContext(
  route: Pick<RouteLocationNormalizedLoaded, 'fullPath' | 'path' | 'meta'>,
): ChatPageContext | null {
  const base = pageContextFromRoute(route)
  const live = livePageContext.value
  const liveMatches = live !== null && stripQueryAndHash(live.route) === route.path
  if (!base && !liveMatches) return null
  if (!liveMatches) return base
  if (!base) {
    return {
      ...live,
      route: live.route || route.fullPath,
      title: live.title || String(route.meta.title ?? ''),
    }
  }
  return {
    route: live.route || base.route,
    entity_type: live.entity_type || base.entity_type,
    entity_id: live.entity_id || base.entity_id,
    title: live.title || base.title,
    ...(live.filters ? { filters: live.filters } : {}),
    ...(live.selected_ids?.length ? { selected_ids: live.selected_ids } : {}),
    ...(live.summary ? { summary: live.summary } : {}),
    ...(live.data_class ? { data_class: live.data_class } : {}),
  }
}

/**
 * 根据当前可用后端目录解析最终选用的 backend_id：
 * - 优先保留已启用且可用的 candidate；
 * - 若 candidate 已下线或不可用，则回落到默认可用后端 → 首个可用后端；
 * - 仅当没有任何可用后端时才保留仍存在于目录中的 candidate / default / 首项，目录为空则清空。
 */
function resolveAvailableBackend(candidate?: string): string {
  const cap = config.value
  const target = (candidate ?? '').trim()
  if (!cap) return target
  const current = target ? cap.backends.find((b) => b.id === target) : undefined
  if (current?.available) return current.id
  const preferred =
    cap.backends.find((b) => b.id === cap.default_backend && b.available) ??
    cap.backends.find((b) => b.available) ??
    current ??
    cap.backends.find((b) => b.id === cap.default_backend) ??
    cap.backends[0]
  return preferred ? preferred.id : ''
}

async function init(cap?: ChatCapabilities) {
  const startedAt = performance.now()
  configError.value = ''
  if (cap) config.value = cap
  if (!config.value) {
    try {
      config.value = await api.chatConfig()
    } catch (err) {
      configError.value = err instanceof Error ? err.message : '加载 AI 助手配置失败'
      return
    }
  }
  if (!config.value?.enabled) return
  selectedBackendId.value = resolveAvailableBackend(selectedBackendId.value)
  if (initialized) return
  initialized = true
  if (!chatMessageSubscribed) {
    chatMessageSubscribed = true
    useTaskEvents().onChatMessageEvent((ev) => {
      const sid = ev.session_id
      if (!sid) return
      void refreshSessions()
      if (sid === activeSessionId.value && !streaming.value && isChatVisible()) {
        markSessionRead(sid)
        void reloadActiveSession(sid)
      } else {
        markSessionUnread(sid)
      }
    })
  }
  await refreshSessions()
  // 冷启动可见性（v1.10.63）：首开会话页曾出现数十秒空白，留一条可复现的耗时读数。
  console.debug(`[bacmap] chat init ${Math.round(performance.now() - startedAt)} ms`)
}

async function reloadActiveSession(id: string): Promise<void> {
  if (!id || streaming.value || activeSessionId.value !== id) return
  const expectedGen = sessionGeneration
  const expectedSeq = runSeq
  try {
    const body = await api.getChatSession(id)
    if (
      expectedGen !== sessionGeneration ||
      expectedSeq !== runSeq ||
      activeSessionId.value !== id ||
      streaming.value
    ) {
      return
    }
    messages.value = body.messages
    void hydratePendingPlanCards(body.messages, id, expectedGen)
  } catch {
    // 实时同步失败时保留当前消息列表，不打断浏览。
  }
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
  runSeq += 1
  ensureSessionPromise = null
  sessionCreating.value = false
  activeSessionId.value = id
  markSessionRead(id)
  messages.value = []
  runtimeMeta.value = null
  activeStep.value = null
  error.value = ''
  loadingSession.value = true
  try {
    const body = await api.getChatSession(id)
    if (generation !== sessionGeneration || activeSessionId.value !== id) return false
    messages.value = body.messages
    if (body.session.backend_id) {
      selectedBackendId.value = resolveAvailableBackend(body.session.backend_id)
    }
    void hydratePendingPlanCards(body.messages, id, generation)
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
  runSeq += 1
  ensureSessionPromise = null
  sessionCreating.value = false
  activeSessionId.value = ''
  messages.value = []
  runtimeMeta.value = null
  activeStep.value = null
  error.value = ''
  loadingSession.value = false
  queueWaiting.value = false
  selectedBackendId.value = resolveAvailableBackend(selectedBackendId.value)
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
    markSessionRead(id)
    sessions.value = sessions.value.filter((s) => s.session_id !== id)
    if (activeSessionId.value === id) newSession()
  } catch (exc) {
    useToast().err(exc instanceof Error ? exc.message : String(exc))
  }
}

async function setBackend(id: string) {
  selectedBackendId.value = id
  runtimeMeta.value = null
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
  if ('type' in card && card.type === 'bacmap.ui_action') {
    const act = card as ChatUiActionCard
    const idx = cards.findIndex(
      (c) =>
        'type' in c &&
        c.type === 'bacmap.ui_action' &&
        (c as ChatUiActionCard).action === act.action &&
        (c as ChatUiActionCard).label === act.label &&
        (c as ChatUiActionCard).route === act.route &&
        (c as ChatUiActionCard).entity_type === act.entity_type &&
        (c as ChatUiActionCard).entity_id === act.entity_id &&
        (c as ChatUiActionCard).task_type === act.task_type,
    )
    if (idx >= 0) cards.splice(idx, 1, card)
    else cards.push(card)
    return
  }
  if ('type' in card && card.type === 'bacmap.data_card') {
    const data = card as ChatDataCard
    if (data.title) {
      const idx = cards.findIndex(
        (c) =>
          'type' in c &&
          c.type === 'bacmap.data_card' &&
          (c as ChatDataCard).kind === data.kind &&
          (c as ChatDataCard).title === data.title,
      )
      if (idx >= 0) {
        cards.splice(idx, 1, card)
        return
      }
    }
    cards.push(card)
    return
  }
  cards.push(card)
}

function finalizeOpenTools(draft: ChatMessage): void {
  for (const call of draft.tool_calls) {
    if (!call.done) {
      call.done = true
      call.phase = 'done'
    }
  }
}

function markPlanInterruptOnCards(cards: ChatCard[], interrupt: ChatInterrupt): void {
  const targetPlanId = interrupt.plan_id
  for (let i = 0; i < cards.length; i += 1) {
    const card = cards[i]
    if (card.kind !== 'bacmap.plan_card') continue
    const plan = card as ChatPlanCard
    if (targetPlanId && plan.plan_id !== targetPlanId) continue
    if (interrupt.version !== undefined && plan.version !== interrupt.version) continue
    if (plan.state !== 'awaiting_confirmation') continue
    cards[i] = { ...plan, interrupted: true, interrupt }
  }
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function hasDraftContent(msg: ChatMessage | null | undefined): boolean {
  if (!msg) return false
  return Boolean(msg.content || msg.thinking || msg.tool_calls.length || msg.cards.length)
}

function isAbortError(exc: unknown, signal: AbortSignal): boolean {
  if (signal.aborted) return true
  if (
    typeof DOMException !== 'undefined' &&
    exc instanceof DOMException &&
    exc.name === 'AbortError'
  ) {
    return true
  }
  return exc instanceof Error && exc.name === 'AbortError'
}

function normalizeRuntimeMeta(snap: Record<string, unknown>): ChatRuntimeMeta {
  const next: ChatRuntimeMeta = { ...snap }
  if (typeof snap.endpoint === 'string') next.endpoint = snap.endpoint
  if (typeof snap.location === 'string') next.location = snap.location
  if (typeof snap.data_class_ceiling === 'string') {
    next.data_class_ceiling = snap.data_class_ceiling
  }
  if (typeof snap.context_redacted === 'boolean') next.context_redacted = snap.context_redacted
  if (typeof snap.active_route === 'string') next.active_route = snap.active_route
  if (typeof snap.phase === 'string') next.phase = snap.phase
  if (typeof snap.queue_waiting === 'boolean') next.queue_waiting = snap.queue_waiting
  return next
}

function applyEvent(ev: AgUiEvent, draft: ChatMessage): void {
  switch (ev.type) {
    case 'RUN_STARTED':
      draft.streaming = true
      activeStep.value = null
      break
    case 'STEP_STARTED':
      activeStep.value = ev.stepName || null
      break
    case 'STEP_FINISHED':
      if (!ev.stepName || activeStep.value === ev.stepName) {
        activeStep.value = null
      }
      break
    case 'RUN_FINISHED':
      draft.thinkingActive = false
      activeStep.value = null
      finalizeOpenTools(draft)
      if (ev.outcome === 'interrupt' && ev.interrupt) {
        draft.interrupt = ev.interrupt
        markPlanInterruptOnCards(draft.cards, ev.interrupt)
        if (ev.interrupt.plan_id) {
          patchPlanCardInMessages(ev.interrupt.plan_id, ev.interrupt.version, {
            interrupted: true,
            interrupt: ev.interrupt,
          })
        }
      }
      break
    case 'STATE_SNAPSHOT': {
      if (!isPlainObject(ev.snapshot)) break
      const meta = normalizeRuntimeMeta(ev.snapshot)
      runtimeMeta.value = meta
      if (typeof meta.queue_waiting === 'boolean') {
        queueWaiting.value = meta.queue_waiting
      }
      break
    }
    case 'STATE_DELTA': {
      if (!Array.isArray(ev.delta)) break
      try {
        const nextMeta = applyJsonPatch<ChatRuntimeMeta>(runtimeMeta.value ?? {}, ev.delta)
        runtimeMeta.value = nextMeta
        if (typeof nextMeta.queue_waiting === 'boolean') {
          queueWaiting.value = nextMeta.queue_waiting
        } else if (ev.delta.some((op) => op.path === '/queue_waiting')) {
          queueWaiting.value = false
        }
      } catch {
        // 拒绝非法或越权 JSON Patch（如原型链污染尝试），保持连接不崩。
      }
      break
    }
    case 'THINKING_START':
    case 'THINKING_TEXT_MESSAGE_START':
      draft.thinkingActive = true
      break
    case 'THINKING_TEXT_MESSAGE_CONTENT':
      draft.thinkingActive = true
      if (typeof ev.delta === 'string') draft.thinking += ev.delta
      break
    case 'THINKING_TEXT_MESSAGE_END':
    case 'THINKING_END':
      draft.thinkingActive = false
      break
    case 'TEXT_MESSAGE_START':
      draft.thinkingActive = false
      if (draft.content && !draft.content.endsWith('\n')) {
        draft.content += '\n\n'
      }
      break
    case 'TEXT_MESSAGE_CONTENT':
      draft.thinkingActive = false
      if (typeof ev.delta === 'string') draft.content += ev.delta
      break
    case 'TEXT_MESSAGE_END':
      break
    case 'TOOL_CALL_START': {
      const existing = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (existing) {
        existing.name = ev.toolCallName || existing.name
        existing.done = false
        existing.phase = 'args'
      } else {
        draft.tool_calls.push({
          id: ev.toolCallId,
          name: ev.toolCallName,
          args: '',
          result: '',
          done: false,
          phase: 'args',
        })
      }
      break
    }
    case 'TOOL_CALL_ARGS': {
      const call = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (call) {
        if (typeof ev.delta === 'string') call.args += ev.delta
        call.phase = 'args'
      }
      break
    }
    case 'TOOL_CALL_END': {
      // 参数流结束 -> 工具开始执行；直到 TOOL_CALL_RESULT（或 RUN_FINISHED/RUN_ERROR）才标记 done。
      const call = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (call && !call.done) {
        call.phase = 'running'
      }
      break
    }
    case 'TOOL_CALL_RESULT': {
      const call = draft.tool_calls.find((c) => c.id === ev.toolCallId)
      if (call) {
        call.result = typeof ev.content === 'string' ? ev.content : ''
        call.done = true
        call.phase = 'done'
      }
      break
    }
    case 'CUSTOM': {
      if (ev.name === 'bacmap.queue_status') {
        if (isPlainObject(ev.value)) {
          queueWaiting.value = ev.value.queued === true
        }
      } else if (
        ev.name === 'bacmap.plan_card' ||
        ev.name === 'bacmap.task_ref' ||
        ev.name === 'bacmap.figure_ref'
      ) {
        if (isPlainObject(ev.value)) {
          upsertCard(draft.cards, { kind: ev.name, ...ev.value } as ChatCard)
        }
      } else if (ev.name === 'bacmap.ui_action') {
        if (isPlainObject(ev.value)) {
          upsertCard(draft.cards, { ...ev.value, type: 'bacmap.ui_action' } as ChatUiActionCard)
        }
      } else if (ev.name === 'bacmap.data_card') {
        if (isPlainObject(ev.value)) {
          upsertCard(draft.cards, { ...ev.value, type: 'bacmap.data_card' } as ChatDataCard)
        }
      }
      break
    }
    case 'RUN_ERROR':
      error.value = typeof ev.message === 'string' && ev.message ? ev.message : '对话执行出错'
      draft.thinkingActive = false
      activeStep.value = null
      finalizeOpenTools(draft)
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
  let promise: Promise<string | null> | null = null
  promise = (async () => {
    try {
      const session = await api.createChatSession(
        selectedBackendId.value ? { backend_id: selectedBackendId.value } : {},
      )
      if (generation === sessionGeneration) {
        activeSessionId.value = session.session_id
      }
      await refreshSessions()
      if (generation !== sessionGeneration) return null
      return session.session_id
    } catch (exc) {
      if (generation === sessionGeneration) {
        error.value = exc instanceof Error ? exc.message : String(exc)
      }
      return null
    } finally {
      if (ensureSessionPromise === promise) {
        sessionCreating.value = false
        ensureSessionPromise = null
      }
    }
  })()
  ensureSessionPromise = promise
  return promise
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
  const mySeq = ++runSeq
  streaming.value = true
  queueWaiting.value = false
  activeStep.value = null
  error.value = ''
  const localController = new AbortController()
  controller = localController
  let accepted = false
  let aborted = false
  let streamErrored = false
  let runSessionId = ''
  let userMsgId = ''
  let draftId = ''
  let draft: ChatMessage | null = null
  try {
    const sessionId = await ensureSession()
    if (!sessionId || runSeq !== mySeq) return false
    if (localController.signal.aborted) return false
    runSessionId = sessionId
    const names = attachments.map((item) => item.filename).join('、')
    const display = content || `请分析附件：${names}`
    const userMsg = localMessage(
      'user',
      names ? `${display}\n\n附件：${names}` : display,
      runSessionId,
    )
    userMsgId = userMsg.message_id
    messages.value.push(userMsg)
    const rawDraft = localMessage('assistant', '', runSessionId)
    rawDraft.streaming = true
    rawDraft.thinkingActive = false
    rawDraft.backend_id = selectedBackendId.value
    draftId = rawDraft.message_id
    messages.value.push(rawDraft)
    // Rebind through messages.value so all streaming mutations go through the
    // reactive Vue 3 Proxy (mutating rawDraft directly bypasses reactivity).
    draft = messages.value[messages.value.length - 1]
    await streamChatRun({
      sessionId: runSessionId,
      message: display,
      backendId: selectedBackendId.value || undefined,
      pageContext: includePageContext.value ? pageContext : null,
      attachmentIds: attachments.map((item) => item.attachment_id),
      signal: localController.signal,
      onOpen: () => {
        accepted = true
      },
      onEvent: (ev) => {
        if (runSeq !== mySeq || localController.signal.aborted) return
        if (ev.type === 'RUN_ERROR') streamErrored = true
        const liveDraft =
          messages.value.find((m) => m.message_id === draftId) ?? draft
        if (liveDraft) {
          draft = liveDraft
          applyEvent(ev, liveDraft)
        }
      },
    })
  } catch (exc) {
    if (isAbortError(exc, localController.signal)) {
      // 用户主动停止：保留已收到的内容。
      aborted = true
    } else {
      streamErrored = true
      if (runSeq === mySeq) {
        error.value = exc instanceof Error ? exc.message : String(exc)
      }
    }
    if (!accepted && runSeq === mySeq && (userMsgId || draftId)) {
      messages.value = messages.value.filter(
        (m) => m.message_id !== userMsgId && m.message_id !== draftId,
      )
      draft = null
    }
  } finally {
    const liveDraft = draftId
      ? messages.value.find((m) => m.message_id === draftId) ?? draft
      : draft
    if (liveDraft) {
      liveDraft.streaming = false
      liveDraft.thinkingActive = false
      finalizeOpenTools(liveDraft)
    }
    if (controller === localController) controller = null
    if (runSeq === mySeq) {
      streaming.value = false
      queueWaiting.value = false
      activeStep.value = null
    }
    void refreshSessions()
    if (accepted && !aborted && runSessionId && runSeq === mySeq) {
      // 与服务端持久化对齐（真实 message_id / tool_calls / cards）。
      // 用 runSeq 防御竞态：若用户已发起下一轮对话或切换会话，绝不覆盖 messages.value。
      // 若流中途异常/截断且服务端未落盘该条助手回复，保留本地已收到的草稿内容。
      const expectedGen = sessionGeneration
      const draftInterrupt = liveDraft?.interrupt
      const hadPartialDraft = streamErrored && hasDraftContent(liveDraft)
      const localCount = messages.value.length
      try {
        const body = await api.getChatSession(runSessionId)
        if (runSeq === mySeq && activeSessionId.value === runSessionId && !streaming.value) {
          const synced = body.messages
          const serverMissingAssistant =
            hadPartialDraft &&
            (synced.length < localCount || synced[synced.length - 1]?.role !== 'assistant')
          if (!serverMissingAssistant) {
            if (draftInterrupt && synced.length) {
              for (let i = synced.length - 1; i >= 0; i -= 1) {
                if (synced[i].role === 'assistant') {
                  synced[i] = { ...synced[i], interrupt: synced[i].interrupt ?? draftInterrupt }
                  markPlanInterruptOnCards(synced[i].cards, draftInterrupt)
                  break
                }
              }
            }
            messages.value = synced
            void hydratePendingPlanCards(synced, runSessionId, expectedGen)
          }
        }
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

function patchPlanCardInMessages(
  planId: string,
  version: number | undefined,
  patch: Partial<ChatPlanCard>,
): void {
  let changed = false
  const nextMessages = messages.value.map((msg) => {
    if (!msg.cards.length) return msg
    let msgChanged = false
    const nextCards = msg.cards.map((c) => {
      if (c.kind !== 'bacmap.plan_card') return c
      const plan = c as ChatPlanCard
      if (plan.plan_id !== planId) return c
      if (version !== undefined && plan.version !== version) return c
      msgChanged = true
      changed = true
      return { ...plan, ...patch }
    })
    return msgChanged ? { ...msg, cards: nextCards } : msg
  })
  if (changed) messages.value = nextMessages
}

const planRefreshInFlight = new Set<string>()

async function refreshPlanCard(card: ChatPlanCard): Promise<void> {
  if (!card.plan_id || card.state !== 'awaiting_confirmation') return
  const key = `${card.plan_id}:${card.version}`
  if (planRefreshInFlight.has(key)) return
  planRefreshInFlight.add(key)
  const expectedSessionId = activeSessionId.value
  const expectedGen = sessionGeneration
  try {
    const rec = await api.getPlan(card.plan_id, card.version)
    if (sessionGeneration !== expectedGen || activeSessionId.value !== expectedSessionId) return
    const nextTaskIds = rec.task_ids ?? []
    const unchanged =
      rec.state === card.state &&
      nextTaskIds.length === (card.task_ids?.length ?? 0) &&
      nextTaskIds.every((tid, idx) => tid === card.task_ids?.[idx])
    if (!unchanged) {
      patchPlanCardInMessages(card.plan_id, card.version, {
        state: rec.state,
        task_ids: nextTaskIds,
      })
    }
    const taskEvents = useTaskEvents()
    for (const tid of nextTaskIds) {
      void taskEvents.backfill(tid)
    }
  } catch {
    // 计划已清理或无权访问时静默，不打断消息渲染。
  } finally {
    planRefreshInFlight.delete(key)
  }
}

async function hydratePendingPlanCards(
  sessionMessages: ChatMessage[],
  expectedSessionId: string,
  expectedGen: number,
): Promise<void> {
  const pending = new Map<string, ChatPlanCard>()
  for (const msg of sessionMessages) {
    for (const c of msg.cards) {
      if (c.kind !== 'bacmap.plan_card') continue
      const plan = c as ChatPlanCard
      if (plan.state !== 'awaiting_confirmation' || !plan.plan_id) continue
      pending.set(`${plan.plan_id}:${plan.version}`, plan)
    }
  }
  if (!pending.size) return
  await Promise.allSettled(
    [...pending.values()].map(async (card) => {
      if (sessionGeneration !== expectedGen || activeSessionId.value !== expectedSessionId) return
      await refreshPlanCard(card)
    }),
  )
}

const planConfirmInFlight = new Map<string, Promise<PlanRecord | null>>()
const planRejectInFlight = new Map<string, Promise<void>>()

async function confirmPlanCard(card: ChatPlanCard): Promise<PlanRecord | null> {
  const key = `${card.plan_id}:${card.version}`
  const existing = planConfirmInFlight.get(key)
  if (existing) return existing
  const toast = useToast()
  const taskEvents = useTaskEvents()
  const { auth } = useAuth()
  const confirmer = auth.value?.username || auth.value?.operator || 'web'
  const expectedSessionId = activeSessionId.value
  const expectedGen = sessionGeneration
  let promise: Promise<PlanRecord | null> | null = null
  promise = (async (): Promise<PlanRecord | null> => {
    try {
      const rec = await api.confirmPlan(card.plan_id, {
        version: card.version,
        plan_hash: card.plan_hash,
        confirmer,
      })
      const taskIds = rec.task_ids ?? []
      if (sessionGeneration === expectedGen && activeSessionId.value === expectedSessionId) {
        patchPlanCardInMessages(card.plan_id, card.version, {
          state: rec.state,
          task_ids: taskIds,
          interrupted: false,
        })
      }
      for (const tid of taskIds) {
        void taskEvents.backfill(tid)
      }
      toast.ok(`计划 ${card.plan_id.slice(0, 8)} 已确认提交`)
      return rec
    } catch (exc) {
      toast.err(exc instanceof Error ? exc.message : String(exc))
      return null
    } finally {
      if (planConfirmInFlight.get(key) === promise) {
        planConfirmInFlight.delete(key)
      }
    }
  })()
  planConfirmInFlight.set(key, promise)
  return promise
}

async function confirmAndResumePlanCard(
  card: ChatPlanCard,
  pageContext: ChatPageContext | null = null,
): Promise<boolean> {
  const expectedSessionId = activeSessionId.value
  const expectedGen = sessionGeneration
  const rec = await confirmPlanCard(card)
  if (!rec) return false
  if (sessionGeneration !== expectedGen || activeSessionId.value !== expectedSessionId) {
    return false
  }
  const taskIds = rec.task_ids ?? []
  const taskNote = taskIds.length ? `，已提交任务：${taskIds.join(', ')}` : ''
  const resumeText = `我已确认计划 ${card.plan_id}（v${card.version}）${taskNote}，请继续。`
  return sendMessage(resumeText, pageContext)
}

async function rejectPlanCard(card: ChatPlanCard, reason: string) {
  const key = `${card.plan_id}:${card.version}`
  const existing = planRejectInFlight.get(key)
  if (existing) return existing
  const toast = useToast()
  const expectedSessionId = activeSessionId.value
  const expectedGen = sessionGeneration
  let promise: Promise<void> | null = null
  promise = (async (): Promise<void> => {
    try {
      const rec = await api.rejectPlan(card.plan_id, { version: card.version, reason })
      if (sessionGeneration === expectedGen && activeSessionId.value === expectedSessionId) {
        patchPlanCardInMessages(card.plan_id, card.version, {
          state: rec.state,
          interrupted: false,
        })
      }
      toast.info(`计划 ${card.plan_id.slice(0, 8)} 已拒绝`)
    } catch (exc) {
      toast.err(exc instanceof Error ? exc.message : String(exc))
    } finally {
      if (planRejectInFlight.get(key) === promise) {
        planRejectInFlight.delete(key)
      }
    }
  })()
  planRejectInFlight.set(key, promise)
  return promise
}

export function useChat() {
  return {
    config,
    configError,
    drawerOpen,
    sessions,
    sessionsLoading,
    sessionsHasMore,
    activeSessionId,
    messages,
    streaming,
    sessionCreating,
    queueWaiting,
    activeStep,
    runtimeMeta,
    selectedBackendId,
    includePageContext,
    error,
    loadingSession,
    unreadSessionIds,
    unreadCount,
    toggleDrawer,
    setDrawer,
    setChatPageActive,
    pageContextFromRoute,
    effectivePageContext,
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
    confirmAndResumePlanCard,
    rejectPlanCard,
    refreshPlanCard,
  }
}
