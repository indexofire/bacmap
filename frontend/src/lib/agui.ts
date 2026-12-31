import { ApiError, csrfToken, handleUnauthorized, parseApiError, readResponseBody } from '../api'
import { appUrl } from './format'
import type { AgUiEvent, ChatPageContext, JsonPatchOp } from '../types'

const FORBIDDEN_PATCH_KEYS = new Set(['__proto__', 'constructor', 'prototype'])

function decodePointerSegment(raw: string): string {
  return raw.replace(/~1/g, '/').replace(/~0/g, '~')
}

function parsePointer(path: string): string[] {
  if (path === '') return []
  if (!path.startsWith('/')) {
    throw new Error(`Invalid JSON Pointer: ${path}`)
  }
  const segments = path.slice(1).split('/').map(decodePointerSegment)
  for (const seg of segments) {
    if (FORBIDDEN_PATCH_KEYS.has(seg)) {
      throw new Error(`Forbidden JSON Patch path segment: ${seg}`)
    }
  }
  return segments
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function parseArrayIndex(segment: string): number | null {
  if (!/^(?:0|[1-9]\d*)$/.test(segment)) return null
  const idx = Number(segment)
  return Number.isSafeInteger(idx) ? idx : null
}

/**
 * 纯函数实现 RFC 6902 JSON Patch（支持 add / replace / remove）：
 * - 对修改路径做浅拷贝，绝不原地修改输入 target；
 * - 严格拒绝 `__proto__` / `constructor` / `prototype` 路径段（防原型链污染）。
 */
export function applyJsonPatch<T extends Record<string, unknown>>(
  target: T,
  ops: JsonPatchOp[],
): T {
  let root: Record<string, unknown> = { ...target }
  for (const op of ops) {
    if (!op || typeof op.path !== 'string') continue
    const segments = parsePointer(op.path)
    if (op.op !== 'add' && op.op !== 'replace' && op.op !== 'remove') continue

    if (segments.length === 0) {
      if ((op.op === 'add' || op.op === 'replace') && isPlainRecord(op.value)) {
        const next: Record<string, unknown> = {}
        for (const [k, v] of Object.entries(op.value)) {
          if (FORBIDDEN_PATCH_KEYS.has(k)) {
            throw new Error(`Forbidden JSON Patch key: ${k}`)
          }
          next[k] = v
        }
        root = next
      } else if (op.op === 'remove') {
        root = {}
      }
      continue
    }

    const nextRoot: Record<string, unknown> = { ...root }
    let parent: Record<string, unknown> | unknown[] = nextRoot
    let validParent = true

    for (let i = 0; i < segments.length - 1; i += 1) {
      const seg = segments[i]
      if (Array.isArray(parent)) {
        const idx = parseArrayIndex(seg)
        if (idx === null || idx >= parent.length) {
          validParent = false
          break
        }
        const child: unknown = parent[idx]
        if (Array.isArray(child)) {
          const cloned: unknown[] = [...child]
          parent[idx] = cloned
          parent = cloned
        } else if (isPlainRecord(child)) {
          const cloned: Record<string, unknown> = { ...child }
          parent[idx] = cloned
          parent = cloned
        } else {
          validParent = false
          break
        }
      } else {
        if (!Object.prototype.hasOwnProperty.call(parent, seg)) {
          validParent = false
          break
        }
        const child: unknown = parent[seg]
        if (Array.isArray(child)) {
          const cloned: unknown[] = [...child]
          parent[seg] = cloned
          parent = cloned
        } else if (isPlainRecord(child)) {
          const cloned: Record<string, unknown> = { ...child }
          parent[seg] = cloned
          parent = cloned
        } else {
          validParent = false
          break
        }
      }
    }

    if (!validParent) continue

    const last = segments[segments.length - 1]
    if (Array.isArray(parent)) {
      if (op.op === 'add') {
        if (last === '-') {
          parent.push(op.value)
        } else {
          const idx = parseArrayIndex(last)
          if (idx !== null && idx <= parent.length) {
            parent.splice(idx, 0, op.value)
          }
        }
      } else if (op.op === 'replace') {
        const idx = parseArrayIndex(last)
        if (idx !== null && idx < parent.length) {
          parent[idx] = op.value
        }
      } else if (op.op === 'remove') {
        const idx = parseArrayIndex(last)
        if (idx !== null && idx < parent.length) {
          parent.splice(idx, 1)
        }
      }
    } else {
      if (op.op === 'add' || op.op === 'replace') {
        parent[last] = op.value
      } else if (op.op === 'remove') {
        if (Object.prototype.hasOwnProperty.call(parent, last)) {
          delete parent[last]
        }
      }
    }

    root = nextRoot
  }
  return root as T
}

/** 校验站内路由：必须以单个 `/` 开头，拒绝协议相对路径 `//`、反斜杠、控制字符与外链 scheme。 */
export function isSafeInternalRoute(route: string): boolean {
  if (!route || !route.startsWith('/')) return false
  if (route.startsWith('//') || route.startsWith('/\\')) return false
  if (/[\u0000-\u001f]/.test(route)) return false
  const pathPart = route.split(/[?#]/, 1)[0] ?? ''
  if (pathPart.includes('://') || pathPart.includes('\\')) return false
  return true
}

/** 将实体类型 + 实体 ID 映射为安全的站内路由；未知实体或空 ID 返回 null。 */
export function entityRoutePath(entityType: string, entityId: string): string | null {
  const kind = entityType.trim().toLowerCase()
  const id = entityId.trim()
  if (!kind) return null
  if (kind === 'research_reference' || kind === 'reference') {
    return '/research/references'
  }
  if (!id) return null
  const enc = encodeURIComponent(id)
  switch (kind) {
    case 'sample':
      return `/samples/${enc}`
    case 'specimen':
      return `/specimens/${enc}`
    case 'isolate':
      return `/isolates/${enc}`
    case 'run':
      return `/runs/${enc}`
    case 'task':
      return `/tasks/${enc}`
    case 'plan':
      return `/plans/${enc}`
    case 'gom':
      return `/gom/${enc}`
    case 'baseline': {
      const ver = id.replace(/^v/i, '')
      return /^\d+$/.test(ver) ? `/baselines?version=${ver}` : '/baselines'
    }
    case 'study':
    case 'research_study':
      return `/research/studies/${enc}`
    case 'session':
    case 'research_session':
      return `/research/sessions/${enc}`
    case 'hotspot':
    case 'research_hotspot':
      return `/research/hotspots/${enc}`
    case 'claim':
    case 'research_claim':
      return `/research/claims/${enc}`
    case 'dag':
      return `/research/dag/${enc}`
    default:
      return null
  }
}

/** RFC 4180 CSV 单元格格式化，并对公式注入前缀（= / + / - / @ / TAB / CR）做单引号中和。 */
export function formatCsvCell(value: string | number | boolean | null | undefined): string {
  if (value === null || value === undefined) return ''
  let text = String(value)
  if (/^[=+\-@\t\r]/.test(text)) {
    text = `'${text}`
  }
  if (/[",\r\n]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`
  }
  return text
}

/** 将表格列与行序列化为 RFC 4180 CSV 文本（CRLF 行尾）。 */
export function serializeCsv(
  columns: string[],
  rows: Array<Array<string | number | boolean | null>>,
): string {
  const lines: string[] = []
  if (columns.length) {
    lines.push(columns.map(formatCsvCell).join(','))
  }
  for (const row of rows) {
    lines.push(row.map(formatCsvCell).join(','))
  }
  return lines.join('\r\n')
}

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
  const abortedOnEntry = Boolean(opts.signal?.aborted)
  const shouldStop = (): boolean => !abortedOnEntry && Boolean(opts.signal?.aborted)

  // O(N) 增量分帧缓冲：未遇到 `\n\n` 时仅收集分片不重扫历史文本，跨 chunk 拆分 `\r\n` 保持语义等价。
  let chunks: string[] = []
  let trailingCr = false
  let trailingLf = false
  let sawTerminal = false
  let completed = false

  const dispatch = (ev: AgUiEvent) => {
    if (ev.type === 'RUN_FINISHED' || ev.type === 'RUN_ERROR') {
      sawTerminal = true
    }
    opts.onEvent(ev)
  }

  const pushChunk = (rawChunk: string): void => {
    if (!rawChunk || shouldStop()) return
    let piece = rawChunk.replace(/\r\n/g, '\n')
    if (trailingCr) {
      if (piece.startsWith('\n')) {
        trailingCr = false
      } else {
        chunks.push('\r')
        trailingLf = false
        trailingCr = false
      }
    }
    if (piece.endsWith('\r')) {
      piece = piece.slice(0, -1)
      trailingCr = true
      if (!piece) return
    }
    const boundaryFound =
      (trailingLf && piece.startsWith('\n')) || piece.indexOf('\n\n') >= 0
    if (!boundaryFound) {
      chunks.push(piece)
      trailingLf = piece.endsWith('\n')
      return
    }
    let rest = chunks.length ? `${chunks.join('')}${piece}` : piece
    chunks = []
    trailingLf = false
    for (;;) {
      if (shouldStop()) return
      const idx = rest.indexOf('\n\n')
      if (idx < 0) break
      const frame = rest.slice(0, idx)
      rest = rest.slice(idx + 2)
      const ev = parseSseFrame(frame)
      if (ev) dispatch(ev)
    }
    if (rest) {
      chunks.push(rest)
      trailingLf = rest.endsWith('\n')
    }
  }

  try {
    for (;;) {
      if (shouldStop()) break
      const { done, value } = await reader.read()
      if (done) break
      pushChunk(decoder.decode(value, { stream: true }))
      if (shouldStop()) break
    }
    if (!shouldStop()) {
      pushChunk(decoder.decode())
      if (!shouldStop()) {
        if (trailingCr) {
          chunks.push('\r')
          trailingCr = false
        }
        if (chunks.length) {
          const tail = chunks.join('')
          chunks = []
          if (tail.trim()) {
            const ev = parseSseFrame(tail)
            if (ev) dispatch(ev)
          }
        }
        completed = true
      }
    }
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
  onOpen?: () => void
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

  opts.onOpen?.()
  await consumeSseStream(response.body, {
    onEvent: opts.onEvent,
    signal: opts.signal,
  })
}
