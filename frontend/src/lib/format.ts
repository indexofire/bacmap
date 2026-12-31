export function fmtTime(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
}

const RELATIVE_UNITS: ReadonlyArray<readonly [Intl.RelativeTimeFormatUnit, number]> = [
  ['year', 365 * 24 * 3600],
  ['month', 30 * 24 * 3600],
  ['day', 24 * 3600],
  ['hour', 3600],
  ['minute', 60],
  ['second', 1],
]

let relativeTimeFormatter: Intl.RelativeTimeFormat | null = null

function getRelativeTimeFormatter(): Intl.RelativeTimeFormat {
  if (!relativeTimeFormatter) {
    relativeTimeFormatter = new Intl.RelativeTimeFormat('zh-CN', { numeric: 'auto' })
  }
  return relativeTimeFormatter
}

export function fmtRelative(value: string | null | undefined): string {
  if (!value) return '—'
  const then = new Date(value).getTime()
  if (Number.isNaN(then)) return value
  const seconds = Math.round((then - Date.now()) / 1000)
  const abs = Math.abs(seconds)
  const formatter = getRelativeTimeFormatter()
  for (const [unit, size] of RELATIVE_UNITS) {
    if (abs >= size || unit === 'second') {
      return formatter.format(Math.round(seconds / size), unit)
    }
  }
  return value
}

/** 秒 → 人话时长：48s / 12m / 1h23m / 2d4h（进度 ETA 与已运行时长共用）。 */
export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '—'
  const s = Math.round(seconds)
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  if (m < 60) return `${m}m`
  const h = Math.floor(m / 60)
  if (h < 24) return m % 60 ? `${h}h${String(m % 60).padStart(2, '0')}m` : `${h}h`
  const d = Math.floor(h / 24)
  return h % 24 ? `${d}d${h % 24}h` : `${d}d`
}

export function shortId(value: string | null | undefined, size = 12): string {
  if (!value) return '—'
  return value.length > size ? `${value.slice(0, size)}…` : value
}

/** 引擎写入的 `current_step` 是封闭枚举；UI 层显示人话，未知值退回原文。 */
const STEP_LABELS: Record<string, string> = {
  register_inputs: '登记输入',
  prelim_ready: '初步结果就绪',
  pipeline: '管线执行',
  sandbox: '沙箱执行',
  draft: '起草',
  curate_build: '知识库构建',
  run_record: '运行归档',
  ingest_and_gates: '入库与门禁',
  record: '数据录入',
  research_session: '研究会话',
  advstats_sandbox: '高级统计',
  species: '物种鉴定',
  assembly: '组装质控',
  mlst: 'MLST 分型',
  serotype: '血清型',
  amr: '耐药基因',
  vfdb: '毒力基因',
  victors: 'Victors 毒力库',
  card: 'CARD 耐药库',
  argannot: 'ARG-ANNOT 耐药库',
  bacmet2: 'BacMet2 耐药库',
  ncbi: 'NCBI 耐药库',
  megares: 'MEGARes 耐药库',
  resfinder: 'ResFinder 耐药库',
  plasmid: '质粒',
  prelim_summary: '初步汇总',
  final_summary: '最终汇总',
  report: '报告生成',
  cgmlst: 'cgMLST',
}

export function stepLabel(step: string | null | undefined): string {
  if (!step) return '—'
  return STEP_LABELS[step] ?? TASK_TYPE_LABELS[step] ?? step
}

/** 表格里展示提交人：把 `actor via plan <id>@v1` 折叠成人话，原文放 title。 */
export function submitterShort(value: string | null | undefined): string {
  const raw = (value ?? '').trim()
  if (!raw) return '—'
  const viaPlan = raw.match(/^(.+?)\s+via\s+plan\s+([0-9a-f]{6,})(?:@v?(\d+))?$/i)
  if (viaPlan) {
    const plan = shortId(viaPlan[2], 8)
    return `${viaPlan[1]} · 计划 ${plan}${viaPlan[3] ? ` v${viaPlan[3]}` : ''}`
  }
  const mcp = raw.match(/^mcp-[a-z]+:([a-z-]+):(.+)$/i)
  if (mcp) return `MCP(${mcp[1]}) · ${mcp[2]}`
  return raw
}

export function jsonText(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

export function fmtBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let n = value
  let i = 0
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024
    i++
  }
  return `${n.toFixed(i === 0 ? 0 : 1)} ${units[i]}`
}

/** Prefix a root-absolute app URL for the DSH reverse-proxy mount. */
export function appUrl(path: string): string {
  if (!path.startsWith('/')) return path
  const raw = (typeof window !== 'undefined' ? window.__BACMAP_MOUNT__ : '')?.trim() ?? ''
  if (!raw || raw === '/') return path
  const prefixed = raw.startsWith('/') ? raw : `/${raw}`
  const mount = prefixed.replace(/\/+$/, '')
  if (!mount) return path
  if (
    path === mount ||
    path.startsWith(`${mount}/`) ||
    path.startsWith(`${mount}?`) ||
    path.startsWith(`${mount}#`)
  ) {
    return path
  }
  return `${mount}${path}`
}

/** 任务类型 → 中文标签；未知值退回原文。 */
export const TASK_TYPE_LABELS: Record<string, string> = {
  analyze: '分析',
  reanalyze: '重分析',
  curate: '本地库构建',
  mine: '挖掘',
  write: '写作',
  record: '数据录入',
  research: '研究',
}

export function taskTypeLabel(type: string | null | undefined): string {
  if (!type) return '—'
  return TASK_TYPE_LABELS[type] ?? type
}

const TASK_TYPE_ICONS: Record<string, string> = {
  analyze: 'dna',
  reanalyze: 'refresh-cw',
  curate: 'database',
  mine: 'microscope',
  write: 'file-text',
  record: 'clipboard-list',
  research: 'flask-conical',
}

/** 任务类型 → 稳定图标名，用于任务表与详情页的类型徽标。 */
export function taskTypeIcon(type: string | null | undefined): string {
  if (!type) return 'activity'
  return TASK_TYPE_ICONS[type] ?? 'activity'
}

/** 物种名展示：下划线转空格；非拉丁双名（如 DEC 代码）原样输出。 */
export function displaySpecies(value: string | null | undefined, fallback = '—'): string {
  if (!value) return fallback
  return value.replace(/_/g, ' ')
}

/** 拉丁双名判定：Genus species（首字母大写属名 + 小写种加词）。 */
export function isBinomial(value: string | null | undefined): boolean {
  if (!value) return false
  return /^[A-Z][a-z]+ [a-z]+/.test(value.replace(/_/g, ' '))
}

/** 运行起止 → 人话时长；无开始时间或旧版 start==finish（区间 < 1s）返回 '—'。 */
export function runDuration(
  started?: string | null,
  finished?: string | null,
): string {
  if (!started) return '—'
  if (!finished) return '运行中'
  const start = new Date(started).getTime()
  const end = new Date(finished).getTime()
  if (Number.isNaN(start) || Number.isNaN(end) || end - start < 1000) return '—'
  return fmtDuration((end - start) / 1000)
}
