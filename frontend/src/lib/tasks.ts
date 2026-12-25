import { api } from '../api'
import type { TaskRow } from '../types'

/** Terminal states for record/write task waits. `awaiting_approval` is NOT terminal. */
const TERMINAL = new Set(['succeeded', 'failed', 'cancelled'])

export interface WaitForTaskOptions {
  /** Number of polls before returning a recoverable `pending` outcome. Default 40. */
  attempts?: number
  /** Delay between polls in milliseconds. Default 250. */
  intervalMs?: number
  /** Injectable sleeper so tests can use a fake clock. */
  sleep?: (ms: number) => Promise<void>
  /** Return true when the caller has unmounted / aborted waiting. */
  shouldCancel?: () => boolean
}

export type TaskWaitOutcome = 'succeeded' | 'failed' | 'cancelled' | 'pending'

export interface TaskWaitResult {
  outcome: TaskWaitOutcome
  taskId: string
  task: TaskRow | null
  /** Sanitized single-line reason (never a raw traceback). */
  reason: string
  awaitingApproval: boolean
}

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    globalThis.setTimeout(resolve, ms)
  })
}

/**
 * Poll a submitted record/write task until it reaches a terminal state or the
 * polling budget expires.
 *
 * Timeout is NOT failure: the server may still finish the task, so callers
 * receive `{ outcome: 'pending' }` with the task ID and must keep a pending
 * lock instead of re-submitting (which would create duplicate records).
 */
export async function waitForTask(
  taskId: string,
  options: WaitForTaskOptions = {},
): Promise<TaskWaitResult> {
  const attempts = Math.max(1, Math.floor(options.attempts ?? 40))
  const intervalMs = Math.max(0, options.intervalMs ?? 250)
  const sleep = options.sleep ?? defaultSleep
  const shouldCancel = options.shouldCancel
  let last: TaskRow | null = null
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (shouldCancel?.()) break
    const task = await api.getTask(taskId)
    if (shouldCancel?.()) break
    last = task
    const state = String(task.state)
    if (state === 'succeeded') {
      return {
        outcome: 'succeeded',
        taskId,
        task,
        reason: '',
        awaitingApproval: false,
      }
    }
    if (state === 'failed') {
      return {
        outcome: 'failed',
        taskId,
        task,
        reason: failureReason(task.message) || '任务失败（未记录可读原因，请打开任务页查看详情）',
        awaitingApproval: false,
      }
    }
    if (state === 'cancelled') {
      return {
        outcome: 'cancelled',
        taskId,
        task,
        reason: failureReason(task.message) || '任务已取消',
        awaitingApproval: false,
      }
    }
    if (state === 'awaiting_approval') {
      return {
        outcome: 'pending',
        taskId,
        task,
        reason: '任务等待审批；请先到任务页完成审批，无需重复提交。',
        awaitingApproval: true,
      }
    }
    if (attempt < attempts - 1) {
      await sleep(intervalMs)
      if (shouldCancel?.()) break
    }
  }
  return {
    outcome: 'pending',
    taskId,
    task: last,
    reason: '任务仍在处理中，请稍后在任务页查看结果；无需重复提交。',
    awaitingApproval: false,
  }
}

export function requireSucceeded(task: TaskRow): TaskRow {
  if (String(task.state) !== 'succeeded') {
    if (task.state === 'failed' || task.state === 'cancelled') {
      throw new Error(failureReason(task.message) || `记录任务 ${task.state}`)
    }
    throw new Error(`记录任务尚未完成（${task.state}）`)
  }
  return task
}

export { TERMINAL as TERMINAL_TASK_STATES }

/** 把任务失败消息压缩成一行可读原因：去掉 traceback 行，优先取最后的 Error 行。 */
export function failureReason(message?: string | null): string {
  const text = (message ?? '').trim()
  if (!text || text === '{}' || text === '[]') return ''
  try {
    JSON.parse(text)
    return ''
  } catch {
    // 非 JSON 文本继续解析
  }

  let head = ''
  let body = text
  const fullWidth = text.indexOf('：')
  const ascii = text.indexOf(': ')
  const at = fullWidth >= 0 && (ascii < 0 || fullWidth < ascii) ? fullWidth : ascii
  const sepLen = fullWidth >= 0 && (ascii < 0 || fullWidth < ascii) ? 1 : 2
  if (at > 0 && at <= 40) {
    head = text.slice(0, at).trim()
    body = text.slice(at + sepLen)
  }

  const lines = body
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => {
      if (!line) return false
      if (line.startsWith('File "') || line.startsWith('Traceback')) return false
      return !/^[~\s^]+$/.test(line)
    })

  let line = ''
  if (lines.length) {
    const errorLines = lines.filter((l) => /(Error|Exception|错误|失败|non-zero exit)/i.test(l))
    line = errorLines.length ? errorLines[errorLines.length - 1] : lines[0]
  }

  const result = line ? (head ? `${head} · ${line}` : line) : head
  return result.length > 140 ? `${result.slice(0, 140)}…` : result
}
