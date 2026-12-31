import type { TaskEvent } from '../types'
import { shortId, stepLabel, submitterShort, taskTypeLabel } from './format'

export type WireTone = 'ok' | 'fail' | 'await' | 'run' | ''

export interface WireEntry {
  label: string
  badge: string
  badgeTone: WireTone
  summary: string
  fullText: string
  meta: string[]
  to?: string
  toneClass: string
}

const EVENT_LABELS: Record<string, string> = {
  'task.submitted': '任务提交',
  'task.step': '执行步骤',
  'task.state': '任务状态',
  'task.approval': '人工签批',
  'plan.created': '计划起草',
  'plan.revised': '计划修订',
  'plan.confirmed': '计划确认',
  'plan.submitted': '计划转任务',
  'plan.rejected': '计划驳回',
  'plan.failed': '计划失败',
  'snv.alert': 'SNV 预警',
  'genome.qc_alert': '基因组质控',
  'species.conflict': '物种冲突',
  'hotspot.match': '研究热点',
  'import.uploaded': '数据导入',
  'import.advised': '映射建议',
  'import.approved': '导入批准',
  'import.rejected': '导入驳回',
  'wetlab.proposed': '湿实验提案',
  'auth.login': '控制台登录',
  'auth.logout': '退出登录',
  'user.created': '新建账号',
  'user.updated': '账号变更',
  'chat.message': '自动解读',
}

const STATE_LABELS: Record<string, string> = {
  pending: '排队中',
  running: '运行中',
  paused: '已暂停',
  awaiting_approval: '待审批',
  succeeded: '已完成',
  failed: '已失败',
  cancelled: '已取消',
}

const GATE_LABELS: Record<string, string> = {
  analysis_claims: '分析结论门',
  baseline_release: '基线发布门',
  mining: '挖掘门',
  citation: '引用门',
}

const VERDICT_LABELS: Record<string, string> = {
  pass: '通过',
  passed: '通过',
  approve: '通过',
  approved: '通过',
  reject: '拒绝',
  rejected: '拒绝',
  fail: '未通过',
  failed: '未通过',
  warn: '需复核',
  needs_human_review: '待人工复核',
}

const PROBLEM_LABELS: Record<string, string> = {
  empty_candidate: '无可用候选菌株',
  missing_metadata: '缺少必填元数据',
  low_quality: '质控未达标',
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function stateLabel(state: string): string {
  return STATE_LABELS[state] ?? state
}

function verdictLabel(verdict: string): string {
  return VERDICT_LABELS[verdict.toLowerCase()] ?? verdict
}

function gateLabel(gate: string): string {
  return GATE_LABELS[gate] ?? gate
}

function truncate(text: string, max = 96): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (clean.length <= max) return clean
  return `${clean.slice(0, max - 1)}…`
}

function summarizeProblem(item: unknown): string {
  if (typeof item === 'string') {
    const clean = item.trim()
    return PROBLEM_LABELS[clean] ?? clean
  }
  if (isRecord(item)) {
    const msg = asString(item.message) || asString(item.reason) || asString(item.code) || asString(item.detail)
    if (msg) return PROBLEM_LABELS[msg] ?? msg
  }
  return ''
}

function describeSingleGate(obj: Record<string, unknown>): string {
  const gate = asString(obj.gate)
  if (!gate) return ''
  const verdict = asString(obj.verdict)
  const details = isRecord(obj.details) ? obj.details : {}
  const rawProblems = Array.isArray(details.problems) ? details.problems : []
  const problems = rawProblems.map(summarizeProblem).filter(Boolean).slice(0, 2)
  const parts = [gateLabel(gate)]
  if (verdict) parts.push(verdictLabel(verdict))
  const base = parts.join('：')
  if (problems.length) return `${base}（${problems.join('、')}）`
  const nArtifacts = asNumber(details.n_artifacts)
  if (nArtifacts !== null) return `${base}（${nArtifacts} 项产物）`
  return base
}

function describeSampleGateMap(obj: Record<string, unknown>): string {
  const entries = Object.entries(obj)
  if (!entries.length) return ''
  const gates: Array<{ sample: string; gate: string; verdict: string }> = []
  for (const [sample, value] of entries) {
    if (!isRecord(value) || typeof value.gate !== 'string') return ''
    gates.push({
      sample,
      gate: value.gate,
      verdict: asString(value.verdict),
    })
  }
  if (!gates.length) return ''
  const failed = gates.filter((g) => {
    const v = g.verdict.toLowerCase()
    return v !== 'pass' && v !== 'passed' && v !== 'approve' && v !== 'approved'
  })
  const firstGate = gateLabel(gates[0].gate)
  if (gates.length === 1) {
    return `${firstGate}（${gates[0].sample}）：${verdictLabel(gates[0].verdict || 'unknown')}`
  }
  if (failed.length === 0) {
    return `${firstGate}：${gates.length} 个样本全部通过`
  }
  return `${firstGate}：${gates.length} 个样本中 ${failed.length} 个未通过`
}

/** Extract a single readable error line from plain-text error or Python traceback. */
function extractPlainLine(raw: string): string {
  const text = raw.trim()
  if (!text) return ''
  const lines = text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => {
      if (!line) return false
      if (line.startsWith('File "') || line.startsWith('Traceback')) return false
      return !/^[~\s^]+$/.test(line)
    })
  if (!lines.length) return ''
  // If multi-line traceback-like output, prefer the final error line unless line 1 is already concise Chinese.
  const chosen = lines.length > 1 && /[A-Za-z_]*Error:|Exception:/.test(lines[lines.length - 1])
    ? lines[lines.length - 1]
    : lines[0]
  return chosen
}

function summarizeParsedJson(parsed: unknown): string {
  if (parsed === null || parsed === undefined) return ''
  if (typeof parsed === 'string') return extractPlainLine(parsed)
  if (typeof parsed === 'number' || typeof parsed === 'boolean') return String(parsed)
  if (Array.isArray(parsed)) {
    if (parsed.length === 0) return ''
    const scalars = parsed
      .map((item) => {
        if (typeof item === 'string') return item.trim()
        if (isRecord(item)) {
          return asString(item.message) || asString(item.reason) || asString(item.sample_id) || asString(item.name)
        }
        return ''
      })
      .filter(Boolean)
    if (scalars.length) {
      const preview = scalars.slice(0, 2).join('、')
      return scalars.length > 2 ? `${preview} 等 ${scalars.length} 项` : preview
    }
    return `共 ${parsed.length} 项记录`
  }
  if (!isRecord(parsed)) return ''
  const keys = Object.keys(parsed)
  if (!keys.length) return ''

  // 1. Direct gate verdict object
  if (typeof parsed.gate === 'string') {
    return describeSingleGate(parsed)
  }

  // 2. Wrapped { gates: { ... } }
  if (isRecord(parsed.gates)) {
    const sampleSummary = describeSampleGateMap(parsed.gates)
    if (sampleSummary) return sampleSummary
    for (const value of Object.values(parsed.gates)) {
      if (isRecord(value) && typeof value.gate === 'string') {
        return describeSingleGate(value)
      }
    }
  }

  // 3. Map of sample_id -> gate verdict
  const sampleMapSummary = describeSampleGateMap(parsed)
  if (sampleMapSummary) return sampleMapSummary

  // 4. Explicit textual message / error / reason / summary / detail
  for (const key of ['summary', 'reason', 'error', 'message', 'detail']) {
    const v = parsed[key]
    if (typeof v === 'string' && v.trim()) {
      return summarizeMessageString(v)
    }
  }

  // 5. Domain-specific structured counts (curate / registration / record / import)
  const bits: string[] = []
  const version = asNumber(parsed.released_version) ?? asNumber(parsed.version)
  if (version !== null) bits.push(`版本 v${version}`)
  const included = asNumber(parsed.included) ?? (Array.isArray(parsed.included) ? parsed.included.length : null)
  const excluded = asNumber(parsed.excluded) ?? (Array.isArray(parsed.excluded) ? parsed.excluded.length : null)
  if (included !== null) bits.push(`纳入 ${included} 株`)
  if (excluded !== null) bits.push(`排除 ${excluded} 株`)
  const registered = asNumber(parsed.registered) ?? (Array.isArray(parsed.registered) ? parsed.registered.length : null)
  if (registered !== null) bits.push(`登记 ${registered} 株`)
  const skipped = asNumber(parsed.skipped) ?? (Array.isArray(parsed.skipped) ? parsed.skipped.length : null)
  if (skipped !== null && skipped > 0) bits.push(`跳过 ${skipped} 项`)
  const samples = asNumber(parsed.n_samples) ?? (Array.isArray(parsed.samples) ? parsed.samples.length : null)
  if (samples !== null && !bits.length) bits.push(`${samples} 个样本`)
  const count = asNumber(parsed.count) ?? asNumber(parsed.total)
  if (count !== null && !bits.length) bits.push(`共 ${count} 条`)
  const verdict = asString(parsed.verdict)
  if (verdict) bits.push(verdictLabel(verdict))
  const status = asString(parsed.status)
  if (status && !bits.length) bits.push(STATE_LABELS[status] ?? VERDICT_LABELS[status] ?? status)
  if (bits.length) return bits.join(' · ')

  // 6. Fallback: extract up to 2 simple scalar fields, never printing raw JSON braces
  const scalarBits: string[] = []
  for (const [k, v] of Object.entries(parsed)) {
    if (typeof v === 'string' && v.trim() && !v.trim().startsWith('{') && !v.trim().startsWith('[')) {
      scalarBits.push(`${k}: ${truncate(v, 36)}`)
    } else if (typeof v === 'number' && Number.isFinite(v)) {
      scalarBits.push(`${k}: ${v}`)
    }
    if (scalarBits.length >= 2) break
  }
  return scalarBits.join(' · ')
}

/**
 * Convert a raw `payload.message` / `payload.detail` (which may be a serialized JSON object,
 * gate report, traceback, or plain string) into clean, single-line Chinese prose.
 * Never returns raw `{...}` or `[...]` JSON.
 */
export function summarizeMessageString(raw: string | null | undefined): string {
  const text = (raw ?? '').trim()
  if (!text || text === '{}' || text === '[]' || text === 'null') return ''

  const looksJson = text.startsWith('{') || text.startsWith('[')
  if (looksJson) {
    try {
      const parsed: unknown = JSON.parse(text)
      return summarizeParsedJson(parsed)
    } catch {
      // Truncated JSON string (e.g. backend clipped at N chars) — try extracting readable fields via regex.
      const gateMatch = text.match(/"gate"\s*:\s*"([^"]+)"/)
      const verdictMatch = text.match(/"verdict"\s*:\s*"([^"]+)"/)
      if (gateMatch) {
        const g = gateLabel(gateMatch[1])
        return verdictMatch ? `${g}：${verdictLabel(verdictMatch[1])}` : g
      }
      const msgMatch = text.match(/"(?:message|reason|error|detail|summary)"\s*:\s*"([^"\\]{1,120})"/)
      if (msgMatch) return msgMatch[1]
      return ''
    }
  }

  // Handle "prefix: { ...json... }" strings where a short label precedes an inline JSON payload.
  const jsonAt = text.search(/[:：]\s*[\[{]/)
  if (jsonAt > 0 && jsonAt <= 48) {
    const prefix = text.slice(0, jsonAt).trim()
    const tail = text.slice(jsonAt + 1).trim()
    const tailSummary = summarizeMessageString(tail)
    if (tailSummary) return `${prefix}：${tailSummary}`
  }

  return extractPlainLine(text)
}

export function eventTypeLabel(type: string): string {
  return EVENT_LABELS[type] ?? type
}

function toneToClass(tone: WireTone): string {
  return tone ? `timeline__item--${tone}` : ''
}

function stateToTone(state: string): WireTone {
  if (state === 'succeeded') return 'ok'
  if (state === 'failed' || state === 'cancelled') return 'fail'
  if (state === 'awaiting_approval' || state === 'paused') return 'await'
  if (state === 'running') return 'run'
  return ''
}

function countRows(rows: unknown): number | null {
  if (typeof rows === 'number' && Number.isFinite(rows)) return rows
  if (isRecord(rows)) {
    const total = asNumber(rows.total)
    if (total !== null) return total
    let sum = 0
    let seen = false
    for (const v of Object.values(rows)) {
      if (typeof v === 'number' && Number.isFinite(v)) {
        sum += v
        seen = true
      }
    }
    return seen ? sum : null
  }
  return null
}

/** Format any backend `TaskEvent` into a clean editorial Live Wire card entry. */
export function formatWireEvent(ev: TaskEvent): WireEntry {
  const payload = isRecord(ev.payload) ? ev.payload : {}
  const label = eventTypeLabel(ev.type)
  const meta: string[] = []
  let badge = ''
  let badgeTone: WireTone = ''
  let summary = ''
  let to: string | undefined = ev.task_id
    ? `/tasks/${encodeURIComponent(ev.task_id)}`
    : ev.plan_id
      ? `/plans/${encodeURIComponent(ev.plan_id)}`
      : undefined

  const taskType = asString(payload.task_type)
  if (taskType) meta.push(taskTypeLabel(taskType))
  if (ev.task_id) meta.push(shortId(ev.task_id, 10))
  else if (ev.plan_id) meta.push(`计划 ${shortId(ev.plan_id, 8)}`)

  switch (ev.type) {
    case 'task.state': {
      const state = asString(payload.state) || asString(payload.to)
      badge = state ? stateLabel(state) : ''
      badgeTone = stateToTone(state)
      const msg = summarizeMessageString(asString(payload.message) || asString(payload.detail))
      if (msg) {
        summary = msg
      } else if (state) {
        const typeText = taskType ? `${taskTypeLabel(taskType)}任务` : '任务'
        summary = `${typeText}已进入「${stateLabel(state)}」状态`
      } else {
        summary = '任务状态已更新'
      }
      break
    }

    case 'task.step': {
      const step = asString(payload.step)
      const sample = asString(payload.subject) || asString(payload.sample_id) || asString(payload.sample)
      const skipped = Array.isArray(payload.skipped) ? payload.skipped.length : null
      badgeTone = 'run'
      if (sample) meta.unshift(sample)
      if (skipped !== null && skipped > 0) {
        badge = `跳过 ${skipped}`
        badgeTone = 'await'
        summary = step ? `${stepLabel(step)}跳过 ${skipped} 项输入` : `跳过 ${skipped} 项已登记或无效输入`
      } else if (step) {
        summary = `推进至「${stepLabel(step)}」`
      } else {
        summary = summarizeMessageString(asString(payload.message)) || '任务步骤推进'
      }
      break
    }

    case 'task.submitted': {
      badge = taskType ? taskTypeLabel(taskType) : '新任务'
      badgeTone = 'run'
      summary = taskType ? `已提交${taskTypeLabel(taskType)}任务` : '已提交新任务'
      const actor = submitterShort(ev.actor)
      if (actor && actor !== '—') meta.push(actor)
      break
    }

    case 'task.approval': {
      const decision = asString(payload.decision)
      const approved = decision === 'approve' || decision === 'approved'
      badge = decision ? verdictLabel(decision) : '已签批'
      badgeTone = approved ? 'ok' : decision ? 'fail' : 'await'
      const comment = summarizeMessageString(asString(payload.comment) || asString(payload.message))
      summary = comment
        ? `签批${badge}：${comment}`
        : `任务已人工签批（${badge}）`
      const actor = submitterShort(ev.actor)
      if (actor && actor !== '—') meta.push(actor)
      break
    }

    case 'snv.alert': {
      const sample = asString(payload.sample_id)
      const neighbor = asString(payload.neighbor_id)
      const snps = asNumber(payload.snps)
      const threshold = asNumber(payload.threshold)
      const species = asString(payload.species_code)
      const addr = asString(payload.snp_address)
      badge = snps !== null ? `${snps} SNPs` : '近缘预警'
      badgeTone = 'fail'
      if (species) meta.push(species)
      if (addr) meta.push(addr)
      if (sample) to = `/samples/${encodeURIComponent(sample)}`
      if (sample && neighbor && snps !== null) {
        summary = threshold !== null
          ? `${sample} 与 ${neighbor} 仅差 ${snps} SNPs（阈值 ≤ ${threshold}）`
          : `${sample} 与 ${neighbor} 仅差 ${snps} SNPs`
      } else {
        summary = '检测到近缘 SNV 聚集预警，请及时核查溯源'
      }
      break
    }

    case 'genome.qc_alert': {
      const sample = asString(payload.sample_id)
      const status = asString(payload.status).toLowerCase()
      const comp = asNumber(payload.completeness)
      const cont = asNumber(payload.contamination)
      const blocked = payload.blocked === true
      const rawReasons = Array.isArray(payload.reasons) ? payload.reasons : []
      const firstReason = rawReasons.map((r) => asString(r)).find(Boolean) ?? ''
      if (status === 'red') {
        badge = blocked ? '红灯阻断' : '质控未通过'
        badgeTone = 'fail'
      } else {
        badge = '黄灯风险'
        badgeTone = 'await'
      }
      if (comp !== null) meta.push(`完整度 ${comp.toFixed(1)}%`)
      if (cont !== null) meta.push(`污染度 ${cont.toFixed(1)}%`)
      if (sample) to = `/samples/${encodeURIComponent(sample)}`
      const prefix = sample ? `${sample} ` : ''
      if (firstReason) {
        summary = blocked ? `${prefix}${firstReason}，已阻止后续分析` : `${prefix}${firstReason}`
      } else {
        summary =
          status === 'red'
            ? blocked
              ? `${prefix}未通过 CheckM2 质控，已阻止后续分析`
              : `${prefix}未通过 CheckM2 质控`
            : `${prefix}CheckM2 质控提示风险，建议人工复核`
      }
      break
    }

    case 'species.conflict': {
      const sample = asString(payload.sample_id)
      const agreement = asString(payload.agreement)
      const species = asString(payload.species)
      const conflictText = asString(payload.conflict_summary)
      badge = agreement ? `多法冲突 ${agreement}` : '多法冲突'
      badgeTone = 'fail'
      if (sample) {
        meta.unshift(sample)
        to = `/samples/${encodeURIComponent(sample)}`
      }
      if (species) meta.push(species.replace(/_/g, ' '))
      summary = conflictText
        ? (sample && !conflictText.includes(sample) ? `${sample}：${conflictText}` : conflictText)
        : (sample ? `${sample} 多档位物种鉴定存在跨种冲突，已阻断溯源与基线入库` : '多档位物种鉴定存在跨种冲突')
      break
    }

    case 'hotspot.match': {
      const n = asNumber(payload.new_matches)
      badge = n !== null ? `+${n}` : '新命中'
      badgeTone = 'await'
      summary = n !== null ? `研究热点新增 ${n} 条菌株匹配` : '研究热点出现新匹配'
      to = '/research/hotspots'
      break
    }

    case 'import.uploaded':
    case 'import.advised':
    case 'import.approved':
    case 'import.rejected':
    case 'wetlab.proposed': {
      const filename = asString(payload.filename)
      const rows = countRows(payload.rows)
      const note = summarizeMessageString(asString(payload.note) || asString(payload.message))
      if (ev.type === 'import.approved') {
        badge = '已批准'
        badgeTone = 'ok'
      } else if (ev.type === 'import.rejected') {
        badge = '已驳回'
        badgeTone = 'fail'
      } else {
        badge = rows !== null ? `${rows} 行` : '待复核'
        badgeTone = 'await'
      }
      if (filename) summary = `${filename}${rows !== null ? `（${rows} 行）` : ''}`
      else if (note) summary = note
      else if (rows !== null) summary = `湿实验数据批次（${rows} 行）`
      else summary = `${label}已记录`
      const payloadTaskId = asString(payload.task_id)
      if (!to) to = payloadTaskId ? `/tasks/${encodeURIComponent(payloadTaskId)}` : '/imports'
      break
    }

    case 'plan.created':
    case 'plan.revised':
    case 'plan.confirmed':
    case 'plan.submitted':
    case 'plan.rejected':
    case 'plan.failed': {
      const version = asNumber(payload.version)
      if (version !== null) meta.push(`v${version}`)
      if (ev.type === 'plan.confirmed' || ev.type === 'plan.submitted') {
        badge = ev.type === 'plan.submitted' ? '已执行' : '已确认'
        badgeTone = 'ok'
      } else if (ev.type === 'plan.rejected' || ev.type === 'plan.failed') {
        badge = ev.type === 'plan.failed' ? '失败' : '已驳回'
        badgeTone = 'fail'
      } else {
        badge = ev.type === 'plan.revised' ? '已修订' : '待确认'
        badgeTone = 'await'
      }
      const msg = summarizeMessageString(asString(payload.reason) || asString(payload.error) || asString(payload.message))
      summary = msg || `${taskType ? `${taskTypeLabel(taskType)}` : ''}${label}`
      break
    }

    case 'auth.login':
    case 'auth.logout':
    case 'user.created':
    case 'user.updated': {
      const actor = submitterShort(ev.actor)
      const targetUser = asString(payload.username) || asString(payload.user)
      badgeTone = ev.type === 'auth.login' || ev.type === 'user.created' ? 'ok' : ''
      if (targetUser) meta.push(targetUser)
      else if (actor && actor !== '—') meta.push(actor)
      summary = targetUser ? `${label}：${targetUser}` : actor && actor !== '—' ? `${actor} ${label}` : label
      break
    }

    case 'chat.message': {
      badge = '新消息'
      badgeTone = 'run'
      summary = summarizeMessageString(asString(payload.message)) || '后台自动解读已生成新消息'
      to = '/chat'
      break
    }

    default: {
      const state = asString(payload.state)
      if (state) {
        badge = stateLabel(state)
        badgeTone = stateToTone(state)
      }
      summary =
        summarizeMessageString(asString(payload.message) || asString(payload.detail)) ||
        summarizeParsedJson(payload) ||
        label
      break
    }
  }

  const fullText = summary
  return {
    label,
    badge,
    badgeTone,
    summary: truncate(summary, 96),
    fullText,
    meta: [...new Set(meta)].slice(0, 3),
    to,
    toneClass: toneToClass(badgeTone),
  }
}
