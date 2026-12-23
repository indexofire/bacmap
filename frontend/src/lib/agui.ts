import { ApiError, csrfToken, handleUnauthorized, parseApiError, readResponseBody } from '../api'
import { appUrl } from './format'
import type { AgUiEvent, ChatPageContext } from '../types'

/**
 * 解析单条 SSE 帧中的 `data:` 行并返回 AG-UI 事件对象。
 * 忽略注释行（`:` 前缀，如 `: keepalive`）与非 JSON / 缺 `type` 帧。
 * 注意：仅捕获 `JSON.parse` 异常，事件回调里的运行时异常绝不在此吞掉。
 */
export function parseSseFrame(frame: string): AgUiEvent | null {
  const dataLines: string[] = []
  for (const line of frame.split('\n')) {
    if (!line || line.startsWith(':')) continue
    if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''))
    }
  }
  if (!dataLines.length) return null
  let parsed: unknown
  try {
    parsed = JSON.parse(dataLines.join('\n'))
  } catch {
    // 非 JSON 帧：忽略，连接保持。
    return null
  }
  if (
    !parsed ||
    typeof parsed !== 'object' ||
    typeof (parsed as { type?: unknown }).type !== 'string'
  ) {
    return null
  }
  return parsed as AgUiEvent
}

/**
 * 增量抽取缓冲区中的完整 SSE 帧（以空行 `\n\n` 或 `\r\n\r\n` 分隔），返回未完成尾部。
 * `onEvent` 抛出的异常原样向上传播，不会被 JSON 解析兜底吞掉。
 */
export function drainSseFrames(
  buffer: string,
  onEvent: (ev: AgUiEvent) => void,
  flush = false,
): string {
  const normalized = buffer.replace(/\r\n/g, '\n')
  let rest = normalized
  for (;;) {
    const idx = rest.indexOf('\n\n')
    if (idx < 0) break
    const frame = rest.slice(0, idx)
    rest = rest.slice(idx + 2)
    const ev = parseSseFrame(frame)
    if (ev) onEvent(ev)
  }
  if (flush && rest.trim()) {
    const ev = parseSseFrame(rest)
    if (ev) onEvent(ev)
    return ''
  }
  // 保留未完成的尾部（包括跨 chunk 的单个末尾 `\r`）。
  return rest
}

/** 一次性解析完整 SSE 文本为 AG-UI 事件列表（便于单元测试与纯函数调用）。 */
export function parseSseFrames(input: string): AgUiEvent[] {
  const events: AgUiEvent[] = []
  drainSseFrames(input, (ev) => events.push(ev), true)
  return events
}

/**
 * 从字节流持续解码并派发 AG-UI SSE 事件：
 * - 正确处理跨 chunk 的多字节 UTF-8 与 CRLF 帧边界；
 * - 保证 `finally` 中释放 reader 锁，并在中止/异常时取消底层流；
 * - 若流在未主动 abort 且未收到终态事件（RUN_FINISHED / RUN_ERROR）的情况下结束，
 *   派发 `RUN_ERROR`（code: `stream_truncated`）避免截断流被误判为正常完成。
 */
export async function consumeSseStream(
  body: ReadableStream<Uint8Array>,
  opts: {
    onEvent: (ev: AgUiEvent) => void
    signal?: AbortSignal
  },
): Promise<void> {
  const reader = body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let sawTerminal = false
  let completed = false

  const dispatch = (ev: AgUiEvent) => {
    if (ev.type === 'RUN_FINISHED' || ev.type === 'RUN_ERROR') {
      sawTerminal = true
    }
    opts.onEvent(ev)
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      buffer = drainSseFrames(buffer, dispatch)
    }
    buffer += decoder.decode()
    drainSseFrames(buffer, dispatch, true)
    completed = true
  } finally {
    if (!completed) {
      try {
        await reader.cancel()
      } catch {
        // 流已关闭或出错时忽略取消失败。
      }
    }
    reader.releaseLock()
  }

  if (!sawTerminal && !opts.signal?.aborted) {
    opts.onEvent({
      type: 'RUN_ERROR',
      code: 'stream_truncated',
      message: '对话流意外中断（未收到结束事件）',
    })
  }
}

/**
 * 以 SSE 流式消费一次对话运行（AG-UI 事件逐条回调）。
 * 与 api.ts 同纪律：401 跳登录页；非 2xx 抛 ApiError；跨 chunk 拼帧。
 */
export async function streamChatRun(opts: {
  sessionId: string
  message: string
  backendId?: string
  pageContext?: ChatPageContext | null
  attachmentIds?: string[]
  signal?: AbortSignal
  onEvent: (ev: AgUiEvent) => void
}): Promise<void> {
  const body: Record<string, unknown> = { message: opts.message }
  if (opts.backendId) body.backend_id = opts.backendId
  if (opts.pageContext) body.page_context = opts.pageContext
  if (opts.attachmentIds?.length) body.attachment_ids = opts.attachmentIds

  const response = await fetch(
    appUrl(`/api/v1/chat/sessions/${encodeURIComponent(opts.sessionId)}/run`),
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        'X-CSRF-Token': csrfToken(),
      },
      credentials: 'same-origin',
      body: JSON.stringify(body),
      signal: opts.signal ?? null,
    },
  )
  if (response.status === 401) {
    handleUnauthorized()
    throw new ApiError(401, 'unauthorized', '需要登录')
  }
  if (!response.ok) {
    const errBody = await readResponseBody(response)
    throw parseApiError(response.status, response.statusText, errBody)
  }
  if (!response.body) {
    throw new ApiError(response.status, 'http_error', '响应不含流式正文')
  }

  await consumeSseStream(response.body, {
    onEvent: opts.onEvent,
    signal: opts.signal,
  })
}
