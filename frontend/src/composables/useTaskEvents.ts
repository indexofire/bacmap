import { reactive, ref } from 'vue'
import { api } from '../api'
import { appUrl } from '../lib/format'
import type { TaskEvent } from '../types'

/**
 * 管线步级实时进度共享存储。
 *
 * 后端 StepWatcher 在分析运行期间把每个落盘子步骤写成富化 ``task.step`` 事件
 * （payload: {step, subject, result, artifact}）。本 composable 提供两条摄取通道：
 *
 * 1. ``ingest(events)``——页面轮询（如任务详情页）顺手喂入，零额外开销；
 * 2. ``ensureStream()``——全局 SSE 单例（对话卡片等长生命周期 UI 用），
 *    断线由浏览器 EventSource 自动重连（Last-Event-ID 续传）。
 *
 * 事件是观察不是真相：同一 (step, subject) 覆盖式合并，丢失时页面刷新后
 * 由 ``backfill`` 重新拉取。
 */

export interface StepEntry {
  step: string
  subject: string
  result: Record<string, unknown>
  artifact?: string
  occurred_at?: string
}

/** taskId → `${subject}:${step}` → StepEntry */
const progress = reactive<Record<string, Record<string, StepEntry>>>({})
/** taskId → 最新任务状态（task.state 事件） */
const states = reactive<Record<string, string>>({})
/** subject（样本/组）→ 最近出现该主体的 taskId（样本页反查运行中任务用） */
const subjectIndex = reactive<Record<string, string>>({})
/** taskId → 上次已读取事件的 seq 游标（增量 backfill 用） */
const taskCursors: Record<string, number> = {}
const streaming = ref(false)

/** 展示顺序与中文标签（与后端 step_watch.STEP_SPECS 对齐）。 */
export const STEP_ORDER: Array<[string, string]> = [
  ['species', '物种鉴定'],
  ['assembly', '组装质控'],
  ['mlst', 'MLST 分型'],
  ['serotype', '血清型/基因型'],
  ['amr', '耐药检测'],
  ['vfdb', '毒力基因筛查（VFDB）'],
  ['victors', '毒力基因筛查（Victors）'],
  ['card', '耐药基因筛查（CARD）'],
  ['argannot', '耐药基因筛查（ARG-ANNOT）'],
  ['bacmet2', '耐药基因筛查（BacMet2）'],
  ['ncbi', '耐药基因筛查（NCBI）'],
  ['megares', '耐药基因筛查（MEGARes）'],
  ['resfinder', '耐药基因筛查（ResFinder）'],
  ['plasmid', '质粒筛查'],
  ['prelim_summary', '初步汇总'],
  ['final_summary', '最终汇总'],
  ['report', '完整报告'],
  ['cgmlst', 'cgMLST 队列'],
]

function safeSeq(value: unknown, fallback = 0): number {
  if (value === null || value === undefined || value === '') return fallback
  const n = Number(value)
  return Number.isFinite(n) && n >= 0 ? n : fallback
}

function stepIndex(step: string): number {
  const idx = STEP_ORDER.findIndex(([key]) => key === step)
  return idx >= 0 ? idx : STEP_ORDER.length
}

function ingestEvent(ev: TaskEvent): void {
  if (!ev.task_id) return
  if (ev.type === 'task.state') {
    const state = typeof ev.payload?.state === 'string' ? ev.payload.state : ''
    if (state) states[ev.task_id] = state
    return
  }
  if (ev.type !== 'task.step') return
  const step = typeof ev.payload?.step === 'string' ? ev.payload.step : ''
  if (!step || !STEP_ORDER.some(([key]) => key === step)) return
  const subject = typeof ev.payload?.subject === 'string' ? ev.payload.subject : ''
  const result =
    typeof ev.payload?.result === 'object' && ev.payload.result !== null
      ? (ev.payload.result as Record<string, unknown>)
      : {}
  const artifact = typeof ev.payload?.artifact === 'string' ? ev.payload.artifact : undefined
  const bucket = (progress[ev.task_id] ??= {})
  bucket[`${subject}:${step}`] = {
    step,
    subject,
    result,
    artifact,
    occurred_at: ev.occurred_at,
  }
  if (subject) subjectIndex[subject] = ev.task_id
}

function ingest(events: TaskEvent[]): void {
  for (const ev of events) ingestEvent(ev)
  evictIfNeeded()
}

/**
 * 内存上界：SPA 长会话里 progress/states/subjectIndex 会随任务数单调增长。
 * 终态任务的步骤条目在卡片收起后没有持续价值——超过上限时优先逐出终态
 * 任务（按插入序最旧的在前），运行中任务最后才逐出。被逐出的任务若再次
 * 进入视野，backfill 会重新拉取，语义无损。
 */
const MAX_TRACKED_TASKS = 50
const MAX_TRACKED_STATES = 200
const TERMINAL = new Set(['succeeded', 'failed', 'cancelled'])

function evictIfNeeded(): void {
  const keys = Object.keys(progress)
  if (keys.length > MAX_TRACKED_TASKS) {
    const terminalFirst = [...keys].sort((a, b) => {
      const ta = TERMINAL.has(states[a] ?? '') ? 0 : 1
      const tb = TERMINAL.has(states[b] ?? '') ? 0 : 1
      return ta - tb
    })
    for (const key of terminalFirst.slice(0, keys.length - MAX_TRACKED_TASKS)) {
      delete progress[key]
      delete states[key]
      delete taskCursors[key]
      for (const [subject, taskId] of Object.entries(subjectIndex)) {
        if (taskId === key) delete subjectIndex[subject]
      }
    }
  }

  const stateKeys = Object.keys(states)
  if (stateKeys.length > MAX_TRACKED_STATES) {
    const candidates = stateKeys
      .filter((key) => !(key in progress))
      .sort((a, b) => {
        const ta = TERMINAL.has(states[a] ?? '') ? 0 : 1
        const tb = TERMINAL.has(states[b] ?? '') ? 0 : 1
        return ta - tb
      })
    for (const key of candidates.slice(0, stateKeys.length - MAX_TRACKED_STATES)) {
      delete states[key]
      delete taskCursors[key]
    }
  }

  const cursorKeys = Object.keys(taskCursors)
  if (cursorKeys.length > MAX_TRACKED_STATES) {
    const candidates = cursorKeys.filter((key) => !(key in progress) && !(key in states))
    for (const key of candidates.slice(0, cursorKeys.length - MAX_TRACKED_STATES)) {
      delete taskCursors[key]
    }
  }
}

const EVENT_PAGE_LIMIT = 200
const backfillInFlight = new Map<string, Promise<void>>()

/**
 * 拉取某任务的历史步级事件补齐 store（进入页面/会话时调用）。
 *
 * `/api/v1/events?after=` 是升序分页，after=0 返回最老一页；这里必须沿着
 * last_seq 连续翻页直到取完，不能固定 limit=200 只看最老一页（长任务会截断）。
 * 后续调用从上次游标增量读取，并对同一 taskId 的并发回填做单飞去重。
 */
async function backfill(taskId: string): Promise<void> {
  if (!taskId) return
  const existing = backfillInFlight.get(taskId)
  if (existing) return existing
  let promise: Promise<void> | null = null
  promise = (async () => {
    let cursor = safeSeq(taskCursors[taskId], 0)
    try {
      for (let page = 0; page < 200; page += 1) {
        const body = await api.listEvents({
          task_id: taskId,
          after: cursor,
          limit: EVENT_PAGE_LIMIT,
        })
        if (body.events.length) {
          ingest(body.events)
          const lastSeq = safeSeq(body.events[body.events.length - 1]?.seq, 0)
          const bodyLast = safeSeq(body.last_seq, 0)
          const nextCursor = Math.max(cursor, bodyLast, lastSeq)
          taskCursors[taskId] = nextCursor
          const advanced = nextCursor > cursor
          cursor = nextCursor
          if (body.events.length < EVENT_PAGE_LIMIT || !advanced) break
        } else {
          const bodyLast = safeSeq(body.last_seq, 0)
          if (bodyLast > cursor) {
            cursor = bodyLast
            taskCursors[taskId] = cursor
          }
          break
        }
      }
    } catch {
      // 事件接口不可用时静默——详情页自身的轮询会覆盖；保留已推进的游标。
      taskCursors[taskId] = cursor
    } finally {
      if (backfillInFlight.get(taskId) === promise) {
        backfillInFlight.delete(taskId)
      }
    }
  })()
  backfillInFlight.set(taskId, promise)
  return promise
}

/**
 * 样本页反查：运行中的分析还没有运行记录链接，扫描**最新**可见事件里该样本的
 * 步级产物（Role.USER 由服务端自动限定为自己提交的任务），找到后整量回填。
 * 后端事件接口按 seq 升序且没有倒序/主体过滤参数，因此先用 max_seq 定位尾部
 * 窗口（最近 500 个 seq），再按 task_id 使用游标回填任务历史。
 */
async function backfillSample(sampleId: string): Promise<void> {
  if (!sampleId) return
  try {
    const meta = await api.listEvents({ limit: 1 })
    const maxSeq = Number(meta.max_seq ?? 0)
    if (!Number.isFinite(maxSeq) || maxSeq <= 0) return
    const tailLimit = 500
    const after = Math.max(0, maxSeq - tailLimit)
    const body = await api.listEvents({ after, limit: tailLimit })
    ingest(body.events)
    const taskId = subjectIndex[sampleId]
    if (taskId) await backfill(taskId)
  } catch {
    // 静默：实时流仍覆盖后续步骤。
  }
}

/** 任务的步级条目按 (subject, 固定步序) 排序输出。 */
function stepsFor(taskId: string): StepEntry[] {
  const bucket = progress[taskId]
  if (!bucket) return []
  return Object.values(bucket).sort((a, b) => {
    if (a.subject !== b.subject) return a.subject.localeCompare(b.subject)
    return stepIndex(a.step) - stepIndex(b.step)
  })
}

let eventSource: EventSource | null = null
let streamEpoch = 0
let errorCount = 0
let authCheckEpoch = -1
let reconnectTimer: ReturnType<typeof setTimeout> | undefined
let reconnectAttempts = 0
let lastStreamSeq: number | null = null
const MAX_RECONNECT_ATTEMPTS = 6

export interface ChatMessageSseEvent {
  seq?: number
  event_id?: string
  type: string
  occurred_at?: string
  actor?: string
  session_id: string
  message_id?: string
  task_id?: string | null
  payload?: Record<string, unknown> | null
}

export type TaskStateListener = (ev: TaskEvent) => void
export type ChatMessageListener = (ev: ChatMessageSseEvent) => void
const taskStateListeners = new Set<TaskStateListener>()
const chatMessageListeners = new Set<ChatMessageListener>()

/** 订阅全局 SSE 推送的实时 `task.state` 事件（不会因历史 backfill 误触发）。 */
export function onTaskStateEvent(cb: TaskStateListener): () => void {
  taskStateListeners.add(cb)
  return () => {
    taskStateListeners.delete(cb)
  }
}

/** 订阅全局 SSE 推送的实时 `chat.message` 事件（共享同一条 EventSource）。 */
export function onChatMessageEvent(cb: ChatMessageListener): () => void {
  chatMessageListeners.add(cb)
  return () => {
    chatMessageListeners.delete(cb)
  }
}

function clearReconnectTimer(): void {
  if (reconnectTimer !== undefined) {
    if (typeof window !== 'undefined' && typeof window.clearTimeout === 'function') {
      window.clearTimeout(reconnectTimer)
    } else {
      globalThis.clearTimeout(reconnectTimer)
    }
    reconnectTimer = undefined
  }
}

function recordStreamSeq(value: unknown): void {
  const seq = safeSeq(value, -1)
  if (seq >= 0 && (lastStreamSeq === null || seq > lastStreamSeq)) {
    lastStreamSeq = seq
  }
}

function scheduleReconnect(expectedEpoch: number): void {
  if (expectedEpoch !== streamEpoch || reconnectTimer !== undefined) return
  if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) return
  const delay = Math.min(30_000, 2_000 * 2 ** reconnectAttempts)
  reconnectAttempts += 1
  const fire = () => {
    reconnectTimer = undefined
    if (expectedEpoch !== streamEpoch) return
    void openStream(expectedEpoch, true)
  }
  reconnectTimer =
    typeof window !== 'undefined' && typeof window.setTimeout === 'function'
      ? window.setTimeout(fire, delay)
      : globalThis.setTimeout(fire, delay)
}

/** 主动关闭全局 SSE 连接（登出、权限下降、根壳卸载或 401 时调用）。 */
export function closeTaskEvents(): void {
  streamEpoch += 1
  errorCount = 0
  authCheckEpoch = -1
  reconnectAttempts = 0
  lastStreamSeq = null
  clearReconnectTimer()
  if (eventSource) {
    eventSource.close()
    eventSource = null
  }
  streaming.value = false
}

async function openStream(epoch: number, isReconnect: boolean): Promise<void> {
  if (epoch !== streamEpoch || streaming.value) return
  if (eventSource) {
    if (eventSource.readyState === EventSource.CLOSED) {
      eventSource = null
    } else {
      return
    }
  }
  streaming.value = true
  try {
    let after: number
    if (isReconnect && lastStreamSeq !== null) {
      after = lastStreamSeq
    } else {
      const { max_seq } = await api.listEvents({ limit: 1 })
      if (epoch !== streamEpoch || eventSource) return
      after = safeSeq(max_seq, 0)
      lastStreamSeq = after
    }
    const es = new EventSource(appUrl(`/api/v1/events/stream?after=${after}`))
    eventSource = es
    errorCount = 0

    const onStep = (event: MessageEvent<string>) => {
      try {
        const raw: unknown = JSON.parse(event.data)
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return
        const parsed = raw as TaskEvent
        recordStreamSeq(parsed.seq)
        ingestEvent(parsed)
        evictIfNeeded()
      } catch {
        // 非 JSON 或未知事件：SSE 连接保持。
      }
    }
    const onState = (event: MessageEvent<string>) => {
      let parsed: TaskEvent
      try {
        const raw: unknown = JSON.parse(event.data)
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return
        parsed = raw as TaskEvent
      } catch {
        return
      }
      recordStreamSeq(parsed.seq)
      ingestEvent(parsed)
      evictIfNeeded()
      for (const listener of taskStateListeners) {
        try {
          listener(parsed)
        } catch {
          // 单个订阅者异常不影响其他订阅者与连接保持。
        }
      }
    }

    const onChatMessage = (event: MessageEvent<string>) => {
      let raw: Record<string, unknown>
      try {
        const parsed: unknown = JSON.parse(event.data)
        if (!parsed || typeof parsed !== 'object') return
        raw = parsed as Record<string, unknown>
      } catch {
        return
      }
      recordStreamSeq(raw.seq)
      const payload =
        raw.payload && typeof raw.payload === 'object'
          ? (raw.payload as Record<string, unknown>)
          : null
      const sessionId =
        typeof raw.session_id === 'string' && raw.session_id
          ? raw.session_id
          : typeof payload?.session_id === 'string'
            ? payload.session_id
            : ''
      if (!sessionId) return
      const normalized: ChatMessageSseEvent = {
        seq: typeof raw.seq === 'number' ? raw.seq : undefined,
        event_id: typeof raw.event_id === 'string' ? raw.event_id : undefined,
        type: typeof raw.type === 'string' ? raw.type : 'chat.message',
        occurred_at: typeof raw.occurred_at === 'string' ? raw.occurred_at : undefined,
        actor: typeof raw.actor === 'string' ? raw.actor : undefined,
        session_id: sessionId,
        message_id:
          typeof raw.message_id === 'string'
            ? raw.message_id
            : typeof payload?.message_id === 'string'
              ? payload.message_id
              : undefined,
        task_id: typeof raw.task_id === 'string' ? raw.task_id : null,
        payload,
      }
      for (const listener of chatMessageListeners) {
        try {
          listener(normalized)
        } catch {
          // 单个订阅者异常不影响其他订阅者与连接保持。
        }
      }
    }

    es.addEventListener('task.step', onStep as EventListener)
    es.addEventListener('task.state', onState as EventListener)
    es.addEventListener('chat.message', onChatMessage as EventListener)
    es.onopen = () => {
      if (eventSource === es && epoch === streamEpoch) {
        errorCount = 0
        reconnectAttempts = 0
      }
    }
    es.onerror = () => {
      if (eventSource !== es || epoch !== streamEpoch) return
      errorCount += 1
      const isClosed = es.readyState === EventSource.CLOSED
      if (isClosed || errorCount >= 5) {
        es.close()
        eventSource = null
      }
      // EventSource 不暴露 HTTP 状态码：连续失败或 CLOSED 时查一次鉴权状态，
      // 避免未登录/会话过期后陷入无限 401 重连风暴；若仍已登录且连接已关闭，
      // 及时释放失效句柄并按退避重连恢复实时推送。
      if (authCheckEpoch === epoch) return
      if (errorCount >= 2 || isClosed) {
        authCheckEpoch = epoch
        void api
          .authStatus()
          .then((status) => {
            if (epoch !== streamEpoch) return
            if (status.enabled && !status.authenticated) {
              closeTaskEvents()
              return
            }
            const dropped =
              eventSource === null ||
              es.readyState === EventSource.CLOSED ||
              errorCount >= 5
            if (dropped) {
              if (eventSource === es) {
                es.close()
                eventSource = null
              }
              scheduleReconnect(epoch)
            }
          })
          .catch(() => {
            if (epoch !== streamEpoch) return
            const dropped =
              eventSource === null ||
              es.readyState === EventSource.CLOSED ||
              errorCount >= 5
            if (dropped) {
              if (eventSource === es) {
                es.close()
                eventSource = null
              }
              scheduleReconnect(epoch)
            }
          })
          .finally(() => {
            if (authCheckEpoch === epoch) authCheckEpoch = -1
          })
      }
    }
  } catch {
    // 未登录/旧服务：初始连接失败不循环重试，轮询通道仍可用；
    // 仅在已确认鉴权的退避重连期间继续按上限重试。
    if (isReconnect && epoch === streamEpoch) {
      scheduleReconnect(epoch)
    }
  } finally {
    if (epoch === streamEpoch) streaming.value = false
  }
}

/** 全局 SSE 单例：从最新 seq 起订阅 task.step / task.state。 */
async function ensureStream(): Promise<void> {
  if (eventSource) {
    if (eventSource.readyState === EventSource.CLOSED) {
      eventSource = null
    } else {
      return
    }
  }
  if (streaming.value) return
  clearReconnectTimer()
  reconnectAttempts = 0
  const epoch = ++streamEpoch
  await openStream(epoch, false)
}

export function useTaskEvents() {
  return {
    progress,
    states,
    subjectIndex,
    stepsFor,
    ingest,
    backfill,
    backfillSample,
    ensureStream,
    onTaskStateEvent,
    onChatMessageEvent,
    closeTaskEvents,
  }
}
