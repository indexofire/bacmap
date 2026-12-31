import { appUrl } from './lib/format'
import {
  consoleBase,
  consoleLoginPath,
  consoleRootPath,
  isLoginPathname,
  safeNextPath,
} from './lib/navigation'
import type {
  AuthStatus,
  BaselineDetail,
  BaselineList,
  Capabilities,
  CurateCandidateView,
  Page,
  DatabaseStats,
  GomObject,
  IsolateDetail,
  IsolateRow,
  Overview,
  PlanRecord,
  DagArtifactPayload,
  DagView,
  ResearchClaim,
  ResearchExperiment,
  ResearchReadiness,
  ResearchCohort,
  ResearchHotspot,
  ResearchHotspotDetail,
  ResearchHotspotMatch,
  ResearchHotspotMining,
  ResearchHotspotReport,
  ResearchClaimContext,
  ResearchClaimExport,
  ResearchReference,
  ResearchWorklist,
  ResearchQueryPreview,
  ResearchQueryer,
  ResearchLedgerEntry,
  ResearchPlan,
  ResearchSession,
  ResearchSessionView,
  ResearchStudy,
  RunRow,
  RunPurgeResult,
  SampleDetail,
  SampleRow,
  SpeciesSummary,
  SpecimenDetail,
  SpecimenRow,
  TaskEvent,
  TaskRow,
  ImportJob,
  MappingAdvice,
  WetlabWriteResult,
  UserRow,
  ChatCapabilities,
  ChatSession,
  ChatMessage,
  ThemeInfo,
  SelectionOptions,
  DatabaseInstallJob,
  DatabaseStatus,
  GsideDatabaseOption,
  GsidePayload,
  GmlstPayload,
  PipelineDetailResponse,
  PipelineEdge,
  PipelineModuleSpec,
  PipelineNode,
  PipelineSummaryRow,
  PipelineValidationResult,
} from './types'

export class ApiError extends Error {
  status: number
  code: string

  constructor(status: number, code: string, message: string) {
    super(message)
    this.status = status
    this.code = code
  }
}

export function csrfToken(): string {
  if (typeof document === 'undefined') return ''
  const match = document.cookie.match(/(?:^|;\s*)bacmap_csrf=([^;]+)/)
  if (!match) return ''
  try {
    return decodeURIComponent(match[1])
  } catch {
    return match[1]
  }
}

/**
 * 401 统一跳登录页：登录接口本身的 401（密码错误）必须交给登录表单显示，
 * 不能触发整页跳转；已经在登录页时也不再跳转，避免 next 参数嵌套循环。
 */
export function handleUnauthorized(path = ''): void {
  if (path === '/auth/login' || path.startsWith('/auth/login?')) return
  if (isLoginPathname(window.location.pathname, consoleLoginPath())) return
  const raw = window.location.pathname + window.location.search
  const safe = safeNextPath(raw, consoleRootPath())
  const next = encodeURIComponent(safe.length > 512 ? consoleRootPath() : safe)
  const loginUrl = `${consoleBase()}/login?next=${next}`
  window.location.assign(appUrl(loginUrl))
}

interface ParsedResponseBody {
  body: unknown
  isEmpty: boolean
  isJson: boolean
}

async function readBodyWithStatus(response: Response): Promise<ParsedResponseBody> {
  const text = await response.text()
  if (!text) return { body: null, isEmpty: true, isJson: true }
  try {
    return { body: JSON.parse(text), isEmpty: false, isJson: true }
  } catch {
    return { body: text, isEmpty: false, isJson: false }
  }
}

export async function readResponseBody(response: Response): Promise<unknown> {
  return (await readBodyWithStatus(response)).body
}

function formatErrorPart(item: unknown): string {
  if (item === null || item === undefined) return ''
  if (typeof item === 'string') return item.trim()
  if (typeof item === 'number' || typeof item === 'boolean') return String(item)
  if (Array.isArray(item)) {
    return item.map((entry) => formatErrorPart(entry)).filter(Boolean).join('；')
  }
  if (typeof item === 'object') {
    const row = item as Record<string, unknown>
    const loc = Array.isArray(row.loc)
      ? row.loc
          .filter((part) => part !== 'body' && part !== 'query' && part !== 'path')
          .map((part) => String(part))
          .join('.')
      : ''
    const msg =
      typeof row.msg === 'string'
        ? row.msg
        : typeof row.message === 'string'
          ? row.message
          : typeof row.error === 'string'
            ? row.error
            : ''
    if (msg) return loc ? `${loc}: ${msg}` : msg
    try {
      return JSON.stringify(row)
    } catch {
      return ''
    }
  }
  return String(item)
}

function formatErrorDetail(detail: unknown): string {
  if (detail === null || detail === undefined) return ''
  if (typeof detail === 'string') return detail.trim()
  if (Array.isArray(detail)) {
    return detail.map((item) => formatErrorPart(item)).filter(Boolean).join('；')
  }
  return formatErrorPart(detail)
}

export function parseApiError(
  status: number,
  statusText: string,
  body: unknown,
  fallback = '',
): ApiError {
  const record: Record<string, unknown> =
    body && typeof body === 'object' && !Array.isArray(body)
      ? (body as Record<string, unknown>)
      : {}
  const code = String(record.code ?? 'http_error')
  let message = ''
  if (typeof record.error === 'string' && record.error.trim()) {
    message = record.error.trim()
  } else if (record.detail !== undefined && record.detail !== null) {
    message = formatErrorDetail(record.detail)
  } else if (typeof record.message === 'string' && record.message.trim()) {
    message = record.message.trim()
  } else if (typeof body === 'string' && body.trim() && body.length <= 300) {
    message = body.trim()
  }
  if (!message) message = (statusText || fallback || '请求失败').trim()
  const detailsValue = record.details
  const details = Array.isArray(detailsValue)
    ? detailsValue.map((item) => formatErrorPart(item)).filter(Boolean)
    : typeof detailsValue === 'string' && detailsValue.trim()
      ? [detailsValue.trim()]
      : []
  const suffix = details.length ? `：${details.join('；')}` : ''
  return new ApiError(status, code, (message || fallback || '请求失败') + suffix)
}

async function parseResponse<T>(
  response: Response,
  options: { path?: string; fallback?: string } = {},
): Promise<T> {
  if (response.status === 401) {
    handleUnauthorized(options.path)
    const isLoginRequest =
      options.path === '/auth/login' || Boolean(options.path?.startsWith('/auth/login?'))
    if (isLoginRequest) {
      const body = await readResponseBody(response)
      throw parseApiError(401, response.statusText, body, options.fallback)
    }
    throw new ApiError(401, 'unauthorized', '需要登录')
  }
  const { body, isEmpty, isJson } = await readBodyWithStatus(response)
  if (!response.ok) {
    throw parseApiError(response.status, response.statusText, body, options.fallback)
  }
  if (!isEmpty && !isJson) {
    throw new ApiError(
      response.status,
      'invalid_json',
      options.fallback || '服务端返回了非 JSON 响应',
    )
  }
  return body as T
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  headers.set('Accept', 'application/json')
  if (init.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  const method = (init.method ?? 'GET').toUpperCase()
  if (method !== 'GET' && method !== 'HEAD') {
    headers.set('X-CSRF-Token', csrfToken())
  }
  const response = await fetch(appUrl(`/api/v1${path}`), {
    ...init,
    headers,
    credentials: 'same-origin',
  })
  return parseResponse<T>(response, { path })
}

function json(body: unknown): RequestInit {
  return { method: 'POST', body: JSON.stringify(body) }
}

export const api = {
  authStatus: () => request<AuthStatus>('/auth/status'),
  login: (token: string, next = consoleRootPath()) =>
    request<{ ok: boolean; next: string }>('/auth/login', json({ token, next })),
  loginAccount: (username: string, password: string, next = consoleRootPath()) =>
    request<{ ok: boolean; next: string }>(
      '/auth/login',
      json({ username, password, next }),
    ),
  logout: () => request<{ ok: boolean }>('/auth/logout', json({})),

  createSpecimen: (payload: {
    specimen_id: string
    origin?: string
    note?: string
  }) => request<WetlabWriteResult>('/wetlab/specimens', json(payload)),
  createIsolate: (payload: {
    isolate_id: string
    specimen_id?: string
    lineage_id?: string | null
    passage?: number | null
  }) => request<WetlabWriteResult>('/wetlab/isolates', json(payload)),
  saveSpecimenMetadata: (id: string, data: Record<string, unknown>, replace = true) =>
    request<WetlabWriteResult>(
      `/wetlab/specimens/${encodeURIComponent(id)}/metadata`,
      json({ data, replace }),
    ),
  assignSpecimenTask: (id: string, isolates: string[], datasets: string[]) =>
    request<WetlabWriteResult>(
      `/wetlab/specimens/${encodeURIComponent(id)}/assign`,
      json({ isolates, datasets }),
    ),
  deleteSpecimenMetadata: (id: string) =>
    request<WetlabWriteResult>(
      `/wetlab/specimens/${encodeURIComponent(id)}/metadata/delete`,
      json({}),
    ),
  saveIsolateMetadata: (
    id: string,
    data: Record<string, unknown>,
    sampleId = '',
    replace = true,
  ) =>
    request<WetlabWriteResult>(
      `/wetlab/isolates/${encodeURIComponent(id)}/metadata`,
      json({ data, sample_id: sampleId, replace }),
    ),
  deleteIsolateMetadata: (id: string) =>
    request<WetlabWriteResult>(
      `/wetlab/isolates/${encodeURIComponent(id)}/metadata/delete`,
      json({}),
    ),
  saveLibraryMetadata: (id: string, data: Record<string, unknown>, replace = true) =>
    request<WetlabWriteResult>(
      `/wetlab/libraries/${encodeURIComponent(id)}/metadata`,
      json({ data, replace }),
    ),
  deleteLibraryMetadata: (id: string) =>
    request<WetlabWriteResult>(
      `/wetlab/libraries/${encodeURIComponent(id)}/metadata/delete`,
      json({}),
    ),
  addLabResult: (payload: Record<string, unknown>) =>
    request<WetlabWriteResult>('/wetlab/lab', json(payload)),
  updateLabResult: (id: string, payload: Record<string, unknown>) =>
    request<WetlabWriteResult>(
      `/wetlab/lab/${encodeURIComponent(id)}`,
      json(payload),
    ),
  deleteLabResult: (id: string) =>
    request<WetlabWriteResult>(
      `/wetlab/lab/${encodeURIComponent(id)}/delete`,
      json({}),
    ),

  listImports: (
    offset = 0,
    limit = 50,
    status = '',
    kind = '',
    sort = 'created_at',
    order: 'asc' | 'desc' = 'desc',
  ) => {
    const q = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
      sort,
      order,
    })
    if (status) q.set('status', status)
    if (kind) q.set('kind', kind)
    return request<Page<ImportJob>>(`/imports?${q.toString()}`)
  },
  getImport: (id: string) => request<ImportJob>(`/imports/${encodeURIComponent(id)}`),
  proposeWetlab: (params: Record<string, unknown>) =>
    request<ImportJob>('/wetlab/proposals', json({ params })),
  adviseImport: (id: string) =>
    request<MappingAdvice>(`/imports/${encodeURIComponent(id)}/advise`, json({})),
  previewImport: (id: string, limit = 20) =>
    request<{
      summary: ImportJob['summary']
      errors: string[]
      total?: number
      limit?: number
      rows: Array<Record<string, unknown>>
    }>(`/imports/${encodeURIComponent(id)}/preview?limit=${limit}`),

  listThemes: () => request<{ items: ThemeInfo[] }>('/themes'),
  installTheme: async (file: File) => {
    const body = new FormData()
    body.append('file', file)
    const response = await fetch(appUrl('/api/v1/themes'), {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrfToken(), Accept: 'application/json' },
      body,
      credentials: 'same-origin',
    })
    return parseResponse<ThemeInfo>(response, { path: '/themes', fallback: '主题安装失败' })
  },
  deleteTheme: (id: string) =>
    request<{ deleted: boolean }>(`/themes/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  uploadImport: async (file: File, fields: Record<string, string> = {}) => {
    const body = new FormData()
    body.append('file', file)
    for (const [key, value] of Object.entries(fields)) {
      if (value) body.append(key, value)
    }
    const response = await fetch(appUrl('/api/v1/imports'), {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrfToken(), Accept: 'application/json' },
      body,
      credentials: 'same-origin',
    })
    return parseResponse<ImportJob>(response, { path: '/imports', fallback: '上传失败' })
  },
  approveImport: (id: string, force = false) =>
    request<ImportJob>(
      `/imports/${encodeURIComponent(id)}/approve${force ? '?force_self_approval=true' : ''}`,
      json({}),
    ),
  rejectImport: (id: string, note = '') =>
    request<ImportJob>(
      `/imports/${encodeURIComponent(id)}/reject?note=${encodeURIComponent(note)}`,
      json({}),
    ),
  withdrawImport: (id: string) =>
    request<ImportJob>(`/imports/${encodeURIComponent(id)}/withdraw`, json({})),

  listUsers: () =>
    request<{ items: UserRow[] }>('/users').then((r) => r.items),
  createUser: (body: {
    username: string
    password: string
    role: UserRow['role']
    display_name?: string
  }) => request<UserRow>('/users', json(body)),
  setUserRole: (id: string, role: UserRow['role']) =>
    request<UserRow>(`/users/${encodeURIComponent(id)}/role`, {
      method: 'PATCH',
      body: JSON.stringify({ role }),
    }),
  setUserDisabled: (id: string, disabled: boolean) =>
    request<UserRow>(`/users/${encodeURIComponent(id)}/disabled`, {
      method: 'PATCH',
      body: JSON.stringify({ disabled }),
    }),
  resetUserPassword: (id: string, password: string) =>
    request<{ ok: boolean }>(`/users/${encodeURIComponent(id)}/password`, json({ password })),
  listUserTokens: (id: string) =>
    request<{ items: Array<Record<string, unknown>> }>(
      `/users/${encodeURIComponent(id)}/tokens`,
    ).then((r) => r.items),
  createUserToken: (id: string, name: string, expiresDays = 0) =>
    request<{ token: string; warning: string }>(
      `/users/${encodeURIComponent(id)}/tokens`,
      json({ name, expires_days: expiresDays }),
    ),
  revokeUserToken: (id: string, tokenId: string) =>
    request<{ ok: boolean }>(
      `/users/${encodeURIComponent(id)}/tokens/${encodeURIComponent(tokenId)}`,
      { method: 'DELETE' },
    ).then(() => undefined),

  capabilities: () => request<Capabilities>('/capabilities'),

  chatConfig: () => request<ChatCapabilities>('/chat/config'),
  listChatSessions: (limit = 50, offset = 0) =>
    request<{ items: ChatSession[] }>(`/chat/sessions?limit=${limit}&offset=${offset}`),
  createChatSession: (payload: { title?: string; backend_id?: string } = {}) =>
    request<ChatSession>('/chat/sessions', json(payload)),
  uploadChatAttachment: async (sessionId: string, file: File) => {
    const body = new FormData()
    body.append('file', file)
    const path = `/chat/sessions/${encodeURIComponent(sessionId)}/attachments`
    const response = await fetch(appUrl(`/api/v1${path}`), {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrfToken(), Accept: 'application/json' },
      body,
      credentials: 'same-origin',
    })
    return parseResponse<{ attachment_id: string; filename: string; bytes: number }>(response, {
      path,
      fallback: '附件上传失败',
    })
  },
  getChatSession: (id: string) =>
    request<{ session: ChatSession; messages: ChatMessage[] }>(
      `/chat/sessions/${encodeURIComponent(id)}`,
    ),
  updateChatSession: (id: string, payload: { title?: string; backend_id?: string }) =>
    request<ChatSession>(`/chat/sessions/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(payload),
    }),
  deleteChatSession: (id: string) =>
    request<{ deleted: boolean; session_id: string }>(
      `/chat/sessions/${encodeURIComponent(id)}`,
      { method: 'DELETE' },
    ),
  overview: () => request<Overview>('/overview'),
  stats: () => request<DatabaseStats>('/stats'),

  listTasks: (limit = 200) =>
    request<{ items: TaskRow[] }>(`/tasks?limit=${limit}`).then((r) => r.items),
  taskPage: (
    offset = 0,
    limit = 50,
    taskType = '',
    sort = 'created_at',
    order: 'asc' | 'desc' = 'desc',
  ) => {
    const q = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
      sort,
      order,
    })
    if (taskType) q.set('task_type', taskType)
    return request<Page<TaskRow>>(`/tasks?${q.toString()}`)
  },
  recordSchema: () =>
    request<{ metadata: string[]; lab_result: string[] }>('/records/schema'),
  recordPage: (offset = 0, limit = 50, sort = 'created_at', order: 'asc' | 'desc' = 'desc') =>
    request<Page<TaskRow>>(
      `/records?offset=${offset}&limit=${limit}&sort=${encodeURIComponent(sort)}&order=${order}`,
    ),
  getTask: (id: string) => request<TaskRow>(`/tasks/${encodeURIComponent(id)}`),
  // v1.10.101：curate 候选——提交前预览（只读计算）与审批页持久化候选，同一视图形状。
  previewCurate: (scope: Record<string, unknown>) =>
    request<CurateCandidateView>('/curate/preview', json({ scope })),
  taskBaselineCandidate: (id: string) =>
    request<CurateCandidateView>(`/tasks/${encodeURIComponent(id)}/baseline-candidate`),
  // v1.10.102：特征库发布历史与单个版本（与 CLI `bacmap baseline list|show` 同源）。
  listBaselines: () => request<BaselineList>('/baselines'),
  getBaseline: (version: number) => request<BaselineDetail>(`/baselines/${version}`),
  submitTask: (body: {
    task_type: string
    samples: string
    scope: string
    panel_databases?: string[]
    species_mode?: string
    species_escalation?: boolean
    species_mode_max?: string
    species_db?: string[]
    taxonomy_validation?: boolean
    pipeline?: string
  }) => request<TaskRow>('/tasks', json(body)),
  importSampleSheet: async (
    file: File,
    panelDatabases?: string[],
    options?: {
      pipeline?: string
      species_mode?: string
      species_escalation?: boolean
      species_mode_max?: string
      species_db?: string[]
      taxonomy_validation?: boolean
    },
  ) => {
    const body = new FormData()
    body.append('file', file)
    if (panelDatabases !== undefined) {
      body.append('panel_databases', panelDatabases.join(','))
      body.append('panel_databases_set', 'true')
    }
    if (options?.pipeline) body.append('pipeline', options.pipeline)
    if (options?.species_mode) body.append('species_mode', options.species_mode)
    if (options?.species_escalation !== undefined) {
      body.append('species_escalation', String(options.species_escalation))
    }
    if (options?.species_mode_max) body.append('species_mode_max', options.species_mode_max)
    if (options?.species_db && options.species_db.length) {
      body.append('species_db', options.species_db.join(','))
    }
    if (options?.taxonomy_validation !== undefined) {
      body.append('taxonomy_validation', String(options.taxonomy_validation))
    }
    const response = await fetch(appUrl('/api/v1/sample-sheet/import'), {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrfToken(), Accept: 'application/json' },
      body,
      credentials: 'same-origin',
    })
    return parseResponse<TaskRow>(response, {
      path: '/sample-sheet/import',
      fallback: '上传登记表失败',
    })
  },
  selectionOptions: () => request<SelectionOptions>('/selection/options'),
  selectionPanels: () =>
    request<
      Pick<SelectionOptions, 'panels' | 'panel_groups' | 'panel_options'> & {
        gside_databases?: GsideDatabaseOption[]
      }
    >('/selection/panels'),
  updateSelection: (body: {
    panels?: Record<string, string[]>
    species?: Record<string, string[]>
  }) => request<SelectionOptions>('/selection', { ...json(body), method: 'PUT' }),
  installDatabase: (name: string) =>
    request<DatabaseInstallJob>(
      `/selection/databases/${encodeURIComponent(name)}/install`,
      json({}),
    ),
  updateDatabase: (name: string) =>
    request<DatabaseInstallJob>(
      `/selection/databases/${encodeURIComponent(name)}/update`,
      json({}),
    ),
  selectionInstalls: () =>
    request<{ installs: DatabaseInstallJob[] }>('/selection/installs'),
  dismissFailedInstalls: (params?: { name?: string; tool?: string }) => {
    const qs = new URLSearchParams()
    if (params?.name) qs.set('name', params.name)
    if (params?.tool) qs.set('tool', params.tool)
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return request<{ dismissed: number; installs: DatabaseInstallJob[] }>(
      `/selection/installs/dismiss-failed${suffix}`,
      json({}),
    )
  },
  selectionStatus: () => request<DatabaseStatus>('/selection/status'),
  selectionGside: () => request<GsidePayload>('/selection/gside'),
  installGsideLayer: (name: string) =>
    request<DatabaseInstallJob>(
      `/selection/gside/${encodeURIComponent(name)}/install`,
      json({}),
    ),
  updateGsideLayer: (name: string) =>
    request<DatabaseInstallJob>(
      `/selection/gside/${encodeURIComponent(name)}/update`,
      json({}),
    ),
  selectionGmlst: () => request<GmlstPayload>('/selection/gmlst'),
  installGmlstScheme: (name: string) =>
    request<DatabaseInstallJob>(
      `/selection/gmlst/${encodeURIComponent(name)}/install`,
      json({}),
    ),
  updateGmlstScheme: (name: string) =>
    request<DatabaseInstallJob>(
      `/selection/gmlst/${encodeURIComponent(name)}/update`,
      json({}),
    ),
  approveTask: (
    id: string,
    body: {
      approver: string
      decision: 'approve' | 'reject'
      signature: string
      comment?: string
    },
  ) => request<TaskRow>(`/tasks/${encodeURIComponent(id)}/approve`, json(body)),
  cancelTask: (id: string) =>
    request<TaskRow>(`/tasks/${encodeURIComponent(id)}/cancel`, { method: 'POST' }),
  pauseTask: (id: string) =>
    request<TaskRow>(`/tasks/${encodeURIComponent(id)}/pause`, { method: 'POST' }),
  resumeTask: (id: string) =>
    request<TaskRow>(`/tasks/${encodeURIComponent(id)}/resume`, { method: 'POST' }),

  researchDag: (id: string) =>
    request<DagView>(`/research/dag/${encodeURIComponent(id)}`),
  researchDagArtifact: (id: string, artifactId: string) =>
    request<DagArtifactPayload>(
      `/research/dag/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(artifactId)}`,
    ),

  listPlans: (limit = 100) =>
    request<{ items: PlanRecord[] }>(`/plans?limit=${limit}`).then((r) => r.items),
  getPlan: (id: string, version?: number) =>
    request<PlanRecord>(
      `/plans/${encodeURIComponent(id)}${version ? `?version=${version}` : ''}`,
    ),
  confirmPlan: (id: string, body: { version: number; plan_hash: string; confirmer: string }) =>
    request<PlanRecord>(`/plans/${encodeURIComponent(id)}/confirm`, json(body)),
  rejectPlan: (id: string, body: { version: number; reason: string }) =>
    request<PlanRecord>(`/plans/${encodeURIComponent(id)}/reject`, json(body)),

  listRuns: (limit = 100) =>
    request<{ items: RunRow[] }>(`/runs?limit=${limit}`).then((r) => r.items),
  runsPage: (offset = 0, limit = 50, sort = 'started_at', order: 'asc' | 'desc' = 'desc') =>
    request<Page<RunRow>>(
      `/runs?offset=${offset}&limit=${limit}&sort=${encodeURIComponent(sort)}&order=${order}`,
    ),
  getRun: (id: string) => request<RunRow>(`/runs/${encodeURIComponent(id)}`),
  purgeRun: (id: string, dryRun = false) =>
    request<RunPurgeResult>(
      `/runs/${encodeURIComponent(id)}/purge${dryRun ? '?dry_run=true' : ''}`,
      json({}),
    ),
  compareRuns: (id: string, other: string) =>
    request<Record<string, unknown>>(
      `/runs/${encodeURIComponent(id)}/compare?other=${encodeURIComponent(other)}`,
    ),

  listEvents: (params: { task_id?: string; plan_id?: string; after?: number; limit?: number }) => {
    const q = new URLSearchParams()
    if (params.task_id) q.set('task_id', params.task_id)
    if (params.plan_id) q.set('plan_id', params.plan_id)
    if (params.after) q.set('after', String(params.after))
    q.set('limit', String(params.limit ?? 100))
    return request<{ events: TaskEvent[]; last_seq: number; max_seq: number }>(
      `/events?${q.toString()}`,
    )
  },

  searchPage: (params: {
    q?: string
    serotype?: string
    mlst_st?: string
    amr_gene?: string
    offset?: number
    limit?: number
  }) => {
    const q = new URLSearchParams()
    if (params.q) q.set('q', params.q)
    if (params.serotype) q.set('serotype', params.serotype)
    if (params.mlst_st) q.set('mlst_st', params.mlst_st)
    if (params.amr_gene) q.set('amr_gene', params.amr_gene)
    q.set('offset', String(params.offset ?? 0))
    q.set('limit', String(params.limit ?? 50))
    return request<Page<SampleRow>>(`/search?${q.toString()}`)
  },
  search: (params: {
    q?: string
    serotype?: string
    mlst_st?: string
    amr_gene?: string
  }) => {
    const q = new URLSearchParams()
    if (params.q) q.set('q', params.q)
    if (params.serotype) q.set('serotype', params.serotype)
    if (params.mlst_st) q.set('mlst_st', params.mlst_st)
    if (params.amr_gene) q.set('amr_gene', params.amr_gene)
    return request<{ items: SampleRow[] }>(`/search?${q.toString()}`).then((r) => r.items)
  },

  createRecord: (kind: string, body: Record<string, unknown>) =>
    request<TaskRow>(`/records/${encodeURIComponent(kind)}`, json(body)),

  listSamples: (cursor?: string, limit = 50) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (cursor) q.set('cursor', cursor)
    return request<{ items: SampleRow[]; next_cursor: string | null }>(
      `/samples?${q.toString()}`,
    )
  },
  getSample: (id: string) => request<SampleDetail>(`/samples/${encodeURIComponent(id)}`),
  samplesPage: (
    params: {
      offset?: number
      limit?: number
      sort?: string
      order?: 'asc' | 'desc'
      q?: string
      species?: string
      serotype?: string
      mlst_st?: string
      amr_gene?: string
      qc_status?: string
    } = {},
  ) => {
    const q = new URLSearchParams({
      offset: String(params.offset ?? 0),
      limit: String(params.limit ?? 50),
      sort: params.sort ?? 'sample_id',
      order: params.order ?? 'asc',
    })
    if (params.q) q.set('q', params.q)
    if (params.species) q.set('species', params.species)
    if (params.serotype) q.set('serotype', params.serotype)
    if (params.mlst_st) q.set('mlst_st', params.mlst_st)
    if (params.amr_gene) q.set('amr_gene', params.amr_gene)
    if (params.qc_status) q.set('qc_status', params.qc_status)
    return request<Page<SampleRow> & { next_cursor: string | null; indexed?: boolean }>(
      `/samples?${q.toString()}`,
    )
  },
  speciesSummary: () =>
    request<{ items: SpeciesSummary[]; indexed: boolean }>('/species'),

  listSpecimens: (limit = 200) =>
    request<{ items: SpecimenRow[] }>(`/specimens?limit=${limit}`).then((r) => r.items),
  specimensPage: (
    offset = 0,
    limit = 50,
    q = '',
    sort = 'specimen_id',
    order: 'asc' | 'desc' = 'asc',
  ) => {
    const params = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
      sort,
      order,
    })
    if (q) params.set('q', q)
    return request<Page<SpecimenRow>>(`/specimens?${params.toString()}`)
  },
  getSpecimen: (id: string) =>
    request<SpecimenDetail>(`/specimens/${encodeURIComponent(id)}`),
  searchIdentity: (q: string) =>
    request<{ specimens: SpecimenRow[]; isolates: IsolateRow[] }>(
      `/search/identity?${new URLSearchParams({ q }).toString()}`,
    ),
  searchIdentityPage: (params: {
    q: string
    specimen_offset?: number
    specimen_limit?: number
    isolate_offset?: number
    isolate_limit?: number
  }) => {
    const q = new URLSearchParams({ q: params.q })
    q.set('specimen_offset', String(params.specimen_offset ?? 0))
    q.set('specimen_limit', String(params.specimen_limit ?? 25))
    q.set('isolate_offset', String(params.isolate_offset ?? 0))
    q.set('isolate_limit', String(params.isolate_limit ?? 25))
    return request<{
      specimens: SpecimenRow[]
      isolates: IsolateRow[]
      specimen_total: number
      isolate_total: number
    }>(`/search/identity?${q.toString()}`)
  },
  assignSpecimen: (body: {
    specimen_id: string
    isolates?: string[]
    datasets?: string[]
  }) =>
    request<{ specimen_id: string; updated: number; missing: string[] }>(
      '/specimens/assign',
      json(body),
    ),
  deleteSpecimen: (id: string, force = false) =>
    request<{
      specimen_id: string
      deleted: boolean
      unlinked_isolates: number
      updated_tsv_rows: number
    }>(`/specimens/${encodeURIComponent(id)}/delete`, json({ force })),
  listIsolates: (limit = 500) =>
    request<{ items: IsolateRow[] }>(`/isolates?limit=${limit}`).then((r) => r.items),
  isolatesPage: (
    offset = 0,
    limit = 50,
    q = '',
    sort = 'isolate_id',
    order: 'asc' | 'desc' = 'asc',
    species = '',
  ) => {
    const params = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
      sort,
      order,
    })
    if (q) params.set('q', q)
    if (species) params.set('species', species)
    return request<Page<IsolateRow>>(`/isolates?${params.toString()}`)
  },
  getIsolate: (id: string) => request<IsolateDetail>(`/isolates/${encodeURIComponent(id)}`),
  deleteIsolate: (id: string) =>
    request<{ deleted: boolean; isolate_id: string }>(
      `/isolates/${encodeURIComponent(id)}/delete`,
      json({}),
    ),

  listGom: (type?: string, limit = 100) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (type) q.set('type', type)
    return request<{ items: GomObject[] }>(`/gom/objects?${q.toString()}`).then((r) => r.items)
  },
  gomPage: (
    type: string,
    offset = 0,
    limit = 50,
    sort = 'created_at',
    order: 'asc' | 'desc' = 'desc',
  ) => {
    const q = new URLSearchParams({
      offset: String(offset),
      limit: String(limit),
      sort,
      order,
    })
    if (type) q.set('type', type)
    return request<Page<GomObject>>(`/gom/objects?${q.toString()}`)
  },
  getGom: (id: string, version?: number) =>
    request<GomObject>(
      `/gom/objects/${encodeURIComponent(id)}${version ? `?version=${version}` : ''}`,
    ),

  listResearchSessions: (limit = 50) =>
    request<{ items: ResearchSession[] }>(`/research/sessions?limit=${limit}`).then((r) => r.items),
  createResearchSession: (body: {
    run_id?: string
    gene?: string
    test_name?: string
    analysis_type?: string
    spec?: Record<string, unknown>
    run_ids?: string[]
    profile?: string
    study_id?: string
    cohort_id?: string
    plan_id?: string
    note?: string
  }) => request<ResearchSessionView>('/research/sessions', json(body)),
  getResearchSession: (id: string) =>
    request<ResearchSessionView>(`/research/sessions/${encodeURIComponent(id)}`),
  getResearchLedger: (id: string) =>
    request<{ items: ResearchLedgerEntry[] }>(
      `/research/sessions/${encodeURIComponent(id)}/ledger`,
    ).then((r) => r.items),
  listResearchStudies: (limit = 50) =>
    request<{ items: ResearchStudy[] }>(`/research/studies?limit=${limit}`).then((r) => r.items),
  createResearchStudy: (body: {
    question: string
    pathogen_scope?: string
    data_class?: number
  }) => request<ResearchStudy>('/research/studies', json(body)),
  getResearchStudy: (id: string) =>
    request<ResearchStudy>(`/research/studies/${encodeURIComponent(id)}`),
  createResearchCohort: (body: {
    study_id: string
    name?: string
    rules?: Record<string, unknown>
    members: Array<{ isolate_id: string; dataset_id?: string; run_id?: string }>
  }) => request<ResearchCohort>('/research/cohorts', json(body)),
  freezeResearchCohort: (id: string) =>
    request<ResearchCohort>(`/research/cohorts/${encodeURIComponent(id)}/freeze`, json({})),
  listResearchCohorts: (studyId?: string, limit = 100) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (studyId) q.set('study_id', studyId)
    return request<{ items: ResearchCohort[] }>(`/research/cohorts?${q.toString()}`).then(
      (r) => r.items,
    )
  },
  updateResearchPlan: (id: string, body: { spec: Record<string, unknown> }) =>
    request<ResearchPlan>(`/research/plans/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  createResearchPlan: (body: {
    study_id: string
    cohort_id: string
    spec: Record<string, unknown>
  }) => request<ResearchPlan>('/research/plans', json(body)),
  freezeResearchPlan: (id: string) =>
    request<ResearchPlan>(`/research/plans/${encodeURIComponent(id)}/freeze`, json({})),
  runResearchPlan: (id: string) =>
    request<ResearchSessionView>(`/research/plans/${encodeURIComponent(id)}/run`, json({})),
  listResearchPlans: (studyId?: string, limit = 100) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (studyId) q.set('study_id', studyId)
    return request<{ items: ResearchPlan[] }>(`/research/plans?${q.toString()}`).then(
      (r) => r.items,
    )
  },
  listResearchClaims: (studyId?: string, limit = 100) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (studyId) q.set('study_id', studyId)
    return request<{ items: ResearchClaim[] }>(`/research/claims?${q.toString()}`).then(
      (r) => r.items,
    )
  },
  exportResearchClaim: (id: string) =>
    request<ResearchClaimExport>(
      `/research/claims/${encodeURIComponent(id)}/export`,
      json({}),
    ),
  listResearchClaimExports: (id: string, limit = 20) =>
    request<{ items: ResearchClaimExport[] }>(
      `/research/claims/${encodeURIComponent(id)}/exports?limit=${limit}`,
    ).then((r) => r.items),
  researchClaimEvidenceUrl: (id: string, exportId?: string) =>
    appUrl(
      `/api/v1/research/claims/${encodeURIComponent(id)}/evidence.md` +
        (exportId ? `?export_id=${encodeURIComponent(exportId)}` : ''),
    ),
  listResearchReferences: (q = '', limit = 100) => {
    const params = new URLSearchParams({ q, limit: String(limit) })
    return request<{ items: ResearchReference[] }>(
      `/research/references?${params.toString()}`,
    ).then((r) => r.items)
  },
  researchReferenceExportUrl: (params: { claim_id?: string; q?: string; format?: string }) => {
    const q = new URLSearchParams({ format: params.format ?? 'bibtex' })
    if (params.claim_id) q.set('claim_id', params.claim_id)
    if (params.q) q.set('q', params.q)
    return appUrl(`/api/v1/research/references/export?${q.toString()}`)
  },
  lookupResearchReference: (body: { doi?: string; pmid?: string }) =>
    request<ResearchReference & { deduplicated?: boolean; lookup?: Record<string, unknown> }>(
      '/research/references/lookup',
      json(body),
    ),
  importResearchReferences: (body: { text: string; format?: string }) =>
    request<{
      parsed: number
      imported: number
      deduplicated: number
      errors: string[]
      references: Array<{ reference_id: string; title: string; deduplicated: boolean }>
    }>('/research/references/import', json(body)),
  createResearchReference: (body: {
    title: string
    doi?: string
    pmid?: string
    authors?: string
    journal?: string
    year?: number | null
    abstract?: string
    url?: string
  }) => request<ResearchReference & { deduplicated?: boolean }>('/research/references', json(body)),
  linkResearchClaimReference: (claimId: string, body: { reference_id: string; role?: string }) =>
    request<{ claim_id: string; reference_id: string; role: string }>(
      `/research/claims/${encodeURIComponent(claimId)}/references`,
      json(body),
    ),
  unlinkResearchClaimReference: (claimId: string, referenceId: string) =>
    request<{ ok: boolean }>(
      `/research/claims/${encodeURIComponent(claimId)}/references/${encodeURIComponent(referenceId)}`,
      { method: 'DELETE', body: JSON.stringify({}) },
    ),
  getResearchClaimContext: (id: string) =>
    request<ResearchClaimContext>(
      `/research/claims/${encodeURIComponent(id)}/context`,
    ),
  claimResearchFromSession: (body: {
    session_id: string
    wording: string
    evidence_level?: string
  }) => request<ResearchClaim>('/research/claims/from-session', json(body)),
  createResearchClaim: (body: {
    study_id: string
    claim_type: string
    wording: string
    evidence_level: string
    evidence?: Record<string, unknown>
  }) => request<ResearchClaim>('/research/claims', json(body)),
  reviewResearchClaim: (
    id: string,
    body: { decision: 'support' | 'challenge' | 'reject' | 'approve'; message?: string },
  ) => request<ResearchClaim>(`/research/claims/${encodeURIComponent(id)}/review`, json(body)),
  listResearchExperiments: (studyId?: string, limit = 100) => {
    const q = new URLSearchParams({ limit: String(limit) })
    if (studyId) q.set('study_id', studyId)
    return request<{ items: ResearchExperiment[] }>(
      `/research/experiments?${q.toString()}`,
    ).then((r) => r.items)
  },
  createResearchExperiment: (body: {
    plan_id: string
    status: 'success' | 'failed' | 'negative' | 'deviated'
    run_ids?: string[]
    outcome?: Record<string, unknown>
    deviation?: string
  }) => request<ResearchExperiment>('/research/experiments', json(body)),
  researchReadiness: (studyId: string) =>
    request<ResearchReadiness>(
      `/research/studies/${encodeURIComponent(studyId)}/publication-readiness`,
    ),
  researchWorklist: () => request<ResearchWorklist>('/research/worklist'),
  listResearchHotspots: (limit = 100, includeArchived = false) =>
    request<{ items: ResearchHotspot[] }>(
      `/research/hotspots?limit=${limit}&include_archived=${includeArchived}`,
    ).then((r) => r.items),
  researchHotspotUnread: () =>
    request<{ items: Record<string, number>; total: number }>('/research/hotspots/unread'),
  researchHotspotMining: (
    id: string,
    params: { queryer_id?: string; background?: 'all' | 'same_species'; min_matches?: number } = {},
  ) => {
    const q = new URLSearchParams({
      background: params.background ?? 'all',
      min_matches: String(params.min_matches ?? 2),
    })
    if (params.queryer_id) q.set('queryer_id', params.queryer_id)
    return request<ResearchHotspotMining>(
      `/research/hotspots/${encodeURIComponent(id)}/mining?${q.toString()}`,
    )
  },
  generateResearchHotspotReport: (
    id: string,
    body: { queryer_id?: string; background?: 'all' | 'same_species'; min_matches?: number } = {},
  ) => request<ResearchHotspotReport>(`/research/hotspots/${encodeURIComponent(id)}/report`, json(body)),
  listResearchHotspotReports: (id: string, limit = 20) =>
    request<{ items: ResearchHotspotReport[] }>(
      `/research/hotspots/${encodeURIComponent(id)}/reports?limit=${limit}`,
    ).then((r) => r.items),
  createResearchHotspotClaim: (
    id: string,
    body: {
      study_id: string
      claim_type: string
      wording: string
      evidence_level: string
      report_id?: string
    },
  ) => request<ResearchClaim>(`/research/hotspots/${encodeURIComponent(id)}/claim`, json(body)),
  researchHotspotReportUrl: (id: string, reportId?: string) =>
    appUrl(
      `/api/v1/research/hotspots/${encodeURIComponent(id)}/report.md` +
        (reportId ? `?report_id=${encodeURIComponent(reportId)}` : ''),
    ),
  researchHotspotFields: () =>
    request<{
      items: Array<{ key: string; label: string; kind: string; ops: string[]; source: string }>
    }>('/research/hotspots/fields').then((r) => r.items),
  createResearchHotspot: (body: { title: string; question?: string; tags?: string[] }) =>
    request<ResearchHotspot>('/research/hotspots', json(body)),
  getResearchHotspot: (id: string) =>
    request<ResearchHotspotDetail>(`/research/hotspots/${encodeURIComponent(id)}`),
  updateResearchHotspot: (
    id: string,
    body: { title?: string; question?: string; tags?: string[]; status?: string },
  ) =>
    request<ResearchHotspot>(`/research/hotspots/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  scanResearchHotspot: (id: string) =>
    request<{ hotspot_id: string; queryers: Array<Record<string, unknown>>; new_matches: number }>(
      `/research/hotspots/${encodeURIComponent(id)}/scan`,
      json({}),
    ),
  listResearchHotspotMatches: (
    id: string,
    params: { queryer_id?: string; unseen_only?: boolean; limit?: number; offset?: number } = {},
  ) => {
    const q = new URLSearchParams()
    if (params.queryer_id) q.set('queryer_id', params.queryer_id)
    if (params.unseen_only) q.set('unseen_only', 'true')
    q.set('limit', String(params.limit ?? 100))
    q.set('offset', String(params.offset ?? 0))
    return request<{ items: ResearchHotspotMatch[]; total: number }>(
      `/research/hotspots/${encodeURIComponent(id)}/matches?${q.toString()}`,
    )
  },
  markResearchHotspotSeen: (id: string, matchIds?: string[]) =>
    request<{ updated: number }>(`/research/hotspots/${encodeURIComponent(id)}/seen`, json({ match_ids: matchIds ?? null })),
  promoteResearchHotspot: (id: string, body: { match_ids?: string[]; question?: string } = {}) =>
    request<{
      study: ResearchStudy
      cohort: ResearchCohort
      plan: ResearchPlan | null
      plan_warnings: string[]
      members: number
    }>(`/research/hotspots/${encodeURIComponent(id)}/promote`, json(body)),
  createResearchQueryer: (hotspotId: string, body: { name?: string; dsl: Record<string, unknown> }) =>
    request<ResearchQueryer>(`/research/hotspots/${encodeURIComponent(hotspotId)}/queryers`, json(body)),
  updateResearchQueryer: (
    id: string,
    body: { name?: string; dsl?: Record<string, unknown>; active?: boolean },
  ) =>
    request<ResearchQueryer>(`/research/queryers/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }),
  deleteResearchQueryer: (id: string) =>
    request<{ ok: boolean }>(`/research/queryers/${encodeURIComponent(id)}`, {
      method: 'DELETE',
      body: JSON.stringify({}),
    }),
  scanResearchQueryer: (id: string) =>
    request<{ queryer_id: string; scanned: number; matched: number; new_matches: number; truncated: boolean }>(
      `/research/queryers/${encodeURIComponent(id)}/scan`,
      json({}),
    ),
  previewResearchQuery: (dsl: Record<string, unknown>) =>
    request<ResearchQueryPreview>('/research/hotspots/preview', json({ dsl })),
  translateResearchQuery: (question: string) =>
    request<{ dsl: Record<string, unknown>; explanation: string; warnings: string[] }>(
      '/research/hotspots/translate',
      json({ question }),
    ),
  dismissResearchMatch: (id: string) =>
    request<{ ok: boolean }>(`/research/matches/${encodeURIComponent(id)}/dismiss`, json({})),

  // v1.10.111：可定制 analyze Snakemake 分析流程编排
  listPipelineModules: () =>
    request<{
      items: PipelineModuleSpec[]
      total: number
      custom_rules_dir_hint: string
      custom_count: number
      custom_dir_exists: boolean
    }>('/pipelines/modules'),
  listPipelines: () =>
    request<{ default: string; items: PipelineSummaryRow[]; total: number }>('/pipelines'),
  getPipeline: (name: string) =>
    request<PipelineDetailResponse>(`/pipelines/${encodeURIComponent(name)}`),
  validatePipeline: (body: {
    name?: string
    title?: string
    description?: string
    nodes?: PipelineNode[]
    edges?: PipelineEdge[]
    yaml_text?: string
  }) => request<PipelineValidationResult>('/pipelines/validate', json(body)),
  savePipeline: (
    name: string,
    body: {
      title?: string
      description?: string
      nodes?: PipelineNode[]
      edges?: PipelineEdge[]
      yaml_text?: string
      set_default?: boolean
    },
  ) =>
    request<PipelineDetailResponse>(`/pipelines/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  setDefaultPipeline: (name: string) =>
    request<{ default: string }>(`/pipelines/${encodeURIComponent(name)}/default`, json({})),
  deletePipeline: (name: string) =>
    request<{ deleted: string }>(`/pipelines/${encodeURIComponent(name)}`, {
      method: 'DELETE',
    }),
}
