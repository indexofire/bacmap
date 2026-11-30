import { api } from '../api'
import type { TaskRow } from '../types'

const TERMINAL = new Set([
  'succeeded',
  'failed',
  'cancelled',
  'awaiting_approval',
])

export async function waitForTask(taskId: string): Promise<TaskRow> {
  for (let attempt = 0; attempt < 40; attempt += 1) {
    const task = await api.getTask(taskId)
    if (TERMINAL.has(String(task.state))) return task
    await new Promise((resolve) => window.setTimeout(resolve, 250))
  }
  throw new Error('记录任务仍在运行，请稍后刷新')
}

export function requireSucceeded(task: TaskRow): TaskRow {
  if (String(task.state) !== 'succeeded') {
    throw new Error(task.message || `记录任务 ${task.state}`)
  }
  return task
}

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
