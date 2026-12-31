export type TaskState =
  | 'pending'
  | 'running'
  | 'paused'
  | 'awaiting_approval'
  | 'succeeded'
  | 'failed'
  | 'cancelled'

export interface Page<T> {
  items: T[]
  total: number
  offset: number
  limit: number
}

export interface AuthStatus {
  enabled: boolean
  mode: 'cookie' | 'bearer' | 'accounts' | 'personal' | 'disabled'
  authenticated: boolean
  operator: string
  login_url: string
  role?: 'admin' | 'analyst' | 'researcher' | 'user' | ''
  username?: string
  display_name?: string
  accounts_ready?: boolean
  personal_ready?: boolean
  permissions?: string[]
}

export interface WetlabWriteResult {
  task_id: string
  kind: string
  task: TaskRow
}

export interface MappingAdvice {
  job_id: string
  endpoint: string
  location: string
  data_class: string
  included_values: boolean
  columns: Array<{
    layer: string
    source_column: string
    suggested_field: string
    action: 'map' | 'keep_extra' | 'ignore'
    confidence: 'high' | 'medium' | 'low'
    reason: string
  }>
  warnings: string[]
  notes: string
}

export interface ImportJob {
  job_id: string
  kind?: 'import' | 'edit'
  target_type?: string
  target_id?: string
  base_version?: string
  payload?: Array<Record<string, unknown>>
  filename: string
  status: 'pending_review' | 'submitted' | 'rejected' | 'withdrawn'
  created_by: string
  created_at: string
  updated_at: string
  reviewed_by?: string
  reviewed_at?: string
  review_note?: string
  task_id?: string
  sheet_args?: Record<string, string>
  summary?: {
    operation?: string
    target_type?: string
    target_id?: string
    isolate_rows?: number
    specimen_rows?: number
    library_rows?: number
    lab_rows?: number
    isolates?: string[]
    specimens?: string[]
    libraries?: string[]
    isolate_fields?: string[]
    specimen_fields?: string[]
    library_fields?: string[]
    lab_fields?: string[]
  }
  errors?: string[]
}

export interface UserRow {
  user_id: string
  username: string
  role: 'admin' | 'analyst' | 'researcher' | 'user'
  display_name: string
  disabled: boolean
  created_at: string
  updated_at: string
}

export interface SpeciesSummary {
  species: string
  n_samples: number
  n_specimens: number
  n_isolates: number
  last_analysis: string
  n_with_metrics: number
}

export interface ContigBin {
  label: string
  count: number
  bp: number
}

export interface NxPoint {
  x: number
  length: number
}

export interface TopContig {
  name: string
  length: number
  gc: number | null
}

export interface AssemblyContigStats {
  source: string
  count: number
  total_length: number
  largest: number
  n50: number
  l50: number
  n75: number
  l75: number
  n90: number
  l90: number
  gc_mean: number | null
  length_bins: ContigBin[]
  gc_bins: ContigBin[]
  nx: NxPoint[]
  top_contigs: TopContig[]
}

export type PlanState =
  | 'awaiting_confirmation'
  | 'confirmed'
  | 'submitted'
  | 'rejected'
  | 'superseded'
  | 'failed'

export interface TaskRow {
  task_id: string
  task_type: string
  state: TaskState
  submitted_by: string
  created_at: string
  updated_at: string
  current_step: string | null
  message: string | null
  // v1.10.64：未结束任务带阶段/进度/ETA（终态行可能没有这些字段）
  stage?: string
  progress_pct?: number | null
  elapsed_seconds?: number | null
  eta_seconds?: number | null
  estimated?: boolean
}

/** curate 候选里一株纳入菌株的特征（服务端白名单子集；D4 已在构造时剥离）。 */
export interface CurateCandidateStrain {
  strain_id: string
  isolate_id: string
  run_id: string | null
  species?: string
  serotype?: string
  mlst_st?: string
  isolation_date?: string
  collection_date?: string
  province?: string
  city?: string
  district?: string
  sample_source?: string
  sample_type?: string
  food_category?: string
  outbreak_id?: string
}

/** curate 纳入检查要求的元数据字段（province 表示 province 或 city 至少一项）。 */
export type CurateMissingField = 'isolation_date' | 'province' | 'sample_source'

export interface CurateExcludedRow {
  strain_id: string
  isolate_id: string
  /** 逗号分隔的失败检查名，如 "analysis_ok" / "metadata_ok" */
  reason: string
  /** 仅预览附带：metadata_ok 时缺哪些必填字段，供面板内联补录 */
  missing?: CurateMissingField[]
}

export interface CurateRepresentativeRun {
  dataset_id: string
  run_id: string | null
  object_version: number | null
  reason: string
  /** 同一 isolate 下通过检查但未被选为代表的 dataset，可切换 */
  alternatives: string[]
}

/** 本地流行特征库已发布版本的摘要（v1.10.102）；服务端不返回 signature（审批凭证）。 */
export interface BaselineScope {
  pathogen?: string
  strains?: string[]
  representative_dataset?: Record<string, string>
}

export interface BaselineSummary {
  version: number
  created_at: string
  created_by: string
  status: string
  n_strains: number
  n_excluded: number
  scope: BaselineScope
  parent_version: number | null
  source_task_id: string | null
}

export interface BaselineStats {
  n_strains: number
  n_excluded: number
  /** 键为 "species|year|province|source" → 菌株数 */
  by_species_year_region_source: Record<string, number>
}

export interface BaselineDetail {
  release: BaselineSummary
  view: CurateCandidateView
  stats: BaselineStats
}

export interface BaselineList {
  items: BaselineSummary[]
  latest: number | null
}

/** curate 候选视图：预览（POST /curate/preview）与审批页（GET /tasks/{id}/baseline-candidate）共用。 */
export interface CurateCandidateView {
  schema: string
  scope: Record<string, unknown>
  computed_in_ms: number | null
  n_scanned: number
  n_strains: number
  n_excluded: number
  n_superseded: number
  gate: {
    gate: string
    verdict: string
    problems: string[]
    evaluated_at: string | null
    manifest_sha256: string | null
  }
  strains: CurateCandidateStrain[]
  excluded: CurateExcludedRow[]
  superseded: Array<{ isolate_id: string; dataset_id: string; reason: string }>
  representative_runs: Record<string, CurateRepresentativeRun>
}

export interface TaskEvent {
  seq: number
  event_id: string
  type: string
  occurred_at: string
  actor: string
  task_id?: string | null
  plan_id?: string | null
  data_class?: string
  payload?: Record<string, unknown> | null
}

export interface PlanTask {
  task_type: string
  [key: string]: unknown
}

export interface PlanRecord {
  plan_id: string
  version: number
  state: PlanState
  tasks: PlanTask[]
  inputs: Record<string, string>
  plan_hash: string
  rationale: string
  created_by: string
  created_at: string
  updated_at: string
  confirmed_by: string
  confirmed_at: string
  task_ids: string[]
  message: string
}

export interface GvixbLink {
  id: string
  kind: 'genome' | 'circle' | 'tree' | 'mst'
  label: string
  context: string
  url: string
  data_url: string
}

export interface RunRow {
  run_id: string
  strain_ids: string[]
  started_at: string
  finished_at?: string | null
  workflow?: string
  baseline_version?: string
  task_id?: string
  task_state?: string
  usable?: boolean
  gvixb_views?: GvixbLink[]
  [key: string]: unknown
}

export interface RunPurgeResult {
  run_id: string
  task_id: string
  purged: boolean
  dry_run: boolean
  files: number
  bytes: number
  latest_links: string[]
  already_purged: boolean
  purged_at?: string | null
}

export interface Overview {
  endpoints: Array<{
    name: string
    location: string
    base_url: string
    model: string
    enabled: boolean
  }>
  routing: Record<string, unknown>
  cloud_max_data_class: string
  versions: Record<string, string>
  paths: Record<string, string>
  sandbox: string
  task_counts: Record<string, number>
}

export type GenomeQcStatus = 'green' | 'yellow' | 'red' | 'unchecked'

export type SpeciesConflictLevel = 'none' | 'complex' | 'hard_conflict'

export interface SpeciesTierResult {
  tier: string
  species: string | null
  ncbi_species?: string | null
  confidence: string | null
  status: 'ok' | 'unknown' | 'error'
  database: string | null
  metric: string | null
  error: string | null
}

export interface SpeciesAttemptRow {
  mode?: string
  species?: string | null
  confidence?: string | null
  error?: string | null
}

export interface SampleRow {
  sample_id: string
  verdict: string
  species_mode?: string | null
  species_basis?: string[]
  species_supporting?: string[]
  species_agreement?: string | null
  species_scope?: string | null
  species_conflict_level?: SpeciesConflictLevel
  species_conflict_summary?: string | null
  species_ambiguity_reason?: string | null
  species_dbs?: string[]
  species_escalated?: boolean
  species_attempts?: SpeciesAttemptRow[]
  species_tier_results?: SpeciesTierResult[]
  genome_size: number | null
  contigs: number | null
  gc_pct: number | null
  qc_status?: GenomeQcStatus | null
  checkm2_completeness?: number | null
  checkm2_contamination?: number | null
  qc_reasons?: string[]
  qc_blocked?: boolean
  st: string
  serovar: string
  n_card: number
  n_vfdb: number
  n_victors?: number
  n_virulence?: number
  n_amr?: number
  n_amr_panels?: number
  amr_counts?: Record<string, number>
  amr_genes?: string[]
  n_plasmid: number
  ipaH?: string
  pathotype?: string
  card_genes: string[]
  vfdb_genes: string[]
  victors_genes?: string[]
  virulence_genes?: string[]
  plasmids: string[]
  specimen_id?: string
  isolate_id?: string
  owner_user_id?: string
  analysis_date?: string
  prelim?: boolean
}

export interface SampleDetail {
  digest: SampleRow & { has_report: boolean; has_prelim_report?: boolean; prelim?: boolean }
  steps: Record<string, unknown>
  summary: Record<string, unknown>
  gvixb?: GvixbLink[]
}

export interface LibraryRow {
  library_id: string
  sample?: string
  isolate?: string
  specimen?: string
  species?: string
  platform?: string
  metadata?: Record<string, unknown>
  metadata_specimen_id?: string
  metadata_isolate_id?: string
  [key: string]: unknown
}

export interface IsolateRow {
  isolate_id: string
  specimen_id?: string | null
  lineage_id?: string | null
  passage?: number | null
  n_libraries?: number
  libraries?: LibraryRow[]
  owner_user_id?: string | null
  species?: string
  sts?: string[]
  serotypes?: string[]
  n_results?: number
  last_analysis?: string
  [key: string]: unknown
}

export interface SpecimenRow {
  specimen_id: string
  origin?: string
  note?: string
  n_isolates?: number
  owner_user_id?: string | null
  species?: string
  sample_type?: string
  n_results?: number
  last_analysis?: string
  [key: string]: unknown
}

export interface SpecimenDetail {
  specimen: SpecimenRow
  isolates: IsolateRow[]
  libraries?: LibraryRow[]
  metadata?: Record<string, unknown> | null
  lab_results?: LabResultRow[]
}

export interface LabResultRow {
  id: string
  strain_id: string
  subject_type?: string
  subject_id?: string
  category: string
  test_name: string
  result: string
  unit?: string
  method?: string
  interpretation?: string
  tested_date?: string
  lab?: string
  notes?: string
  [key: string]: unknown
}

export interface IsolateDetail {
  isolate: IsolateRow
  specimen: SpecimenRow | null
  libraries: LibraryRow[]
  metadata: Record<string, unknown> | null
  lab_results: LabResultRow[]
}

export interface GomObject {
  object_id: string
  object_type: string
  version: number
  strain_id?: string
  created_at: string
  payload_keys?: string[]
  payload?: Record<string, unknown>
  gvixb_views?: GvixbLink[]
  [key: string]: unknown
}

export interface ResearchSession {
  session_id: string
  run_id: string
  gene: string
  test_name: string
  analysis_type?: string
  spec?: Record<string, unknown>
  run_ids?: string[]
  profile: string
  status: string
  data_class: number
  created_by: string
  created_at: string
  updated_at: string
  label: string
  study_id: string
  cohort_id: string
  plan_id: string
  note: string
  [key: string]: unknown
}

export interface ResearchStat {
  session_id: string
  table: Record<string, number>
  odds_ratio: number | null
  ci_low: number | null
  ci_high: number | null
  p_value: number | null
  n: number
  diagnostics: string[]
  [key: string]: unknown
}

export interface ResearchArtifact {
  session_id: string
  kind: string
  path: string
  sha256: string
  created_at: string
}

export interface ResearchAssociationRow {
  exposure: string
  exposure_kind: string
  outcome: string
  table: Record<string, number>
  odds_ratio: number | null
  ci_low: number | null
  ci_high: number | null
  p_value: number | null
  q_value: number | null
  n: number
  diagnostics: string[]
}

export interface ResearchAssociationResult {
  analysis_type: string
  scope: Record<string, unknown>
  spec: Record<string, unknown>
  rows: ResearchAssociationRow[]
  diagnostics: string[]
}

export interface ResearchSessionView {
  session: ResearchSession
  stat: ResearchStat | null
  result?: ResearchAssociationResult | null
  artifacts: ResearchArtifact[]
}

export interface ResearchStudy {
  study_id: string
  question: string
  pathogen_scope: string
  data_class: number
  status: string
  [key: string]: unknown
}

export interface ResearchCohort {
  cohort_id: string
  study_id: string
  name?: string
  status: string
  n_members?: number
  members?: Array<{ isolate_id: string; dataset_id?: string; run_id?: string }>
  [key: string]: unknown
}

export interface ResearchPlan {
  plan_id: string
  study_id: string
  cohort_id?: string
  status: string
  spec?: Record<string, unknown>
  plan_hash?: string
  [key: string]: unknown
}

export interface ResearchClaim {
  claim_id: string
  study_id: string
  claim_type: string
  evidence_level: string
  status: string
  wording: string
  evidence?: Record<string, unknown>
  reviewed_by?: string
  reviewed_at?: string
  message?: string
  created_by?: string
  created_at?: string
  updated_at?: string
  [key: string]: unknown
}

export interface ResearchHotspot {
  hotspot_id: string
  title: string
  question: string
  owner_user_id: string
  status: 'active' | 'archived'
  tags: string[]
  created_at: string
  updated_at: string
  queryer_count: number
  match_count: number
  unread_count: number
}

export interface ResearchQueryer {
  queryer_id: string
  hotspot_id: string
  name: string
  dsl: Record<string, unknown>
  dsl_version: number
  active: boolean
  created_by: string
  created_at: string
  updated_at: string
  last_run_at: string
  last_match_at: string
  match_count: number
}

export interface ResearchHotspotMatch {
  match_id: string
  hotspot_id: string
  queryer_id: string
  queryer_name: string
  queryer_version: number
  subject_type: string
  subject_id: string
  run_id: string
  specimen_id: string
  isolate_id: string
  evidence: {
    queryer_name?: string
    task_id?: string
    summary?: Record<string, unknown>
  }
  matched_at: string
  seen_at: string
  dismissed_at: string
}

export interface ResearchHotspotDetail {
  hotspot: ResearchHotspot
  queryers: ResearchQueryer[]
  matches: ResearchHotspotMatch[]
  match_total: number
  promotion?: { study_id?: string; cohort_id?: string; plan_id?: string }
  events: Array<{
    event_id: string
    event_type: string
    actor: string
    payload: Record<string, unknown>
    created_at: string
  }>
}

export interface ResearchHotspotMining {
  hotspot_id: string
  queryer_id: string
  background: 'all' | 'same_species'
  n_matches: number
  n_unique_strains: number
  n_indexed_matches: number
  n_background: number
  missing_subjects: number
  genes: {
    distribution: Array<{ name: string; count: number; pct: number }>
    enrichment: Array<{
      gene: string
      in_matches: number
      match_total: number
      match_pct: number
      in_background: number
      background_total: number
      background_pct: number
      odds_ratio: number | null
      ci_low: number | null
      ci_high: number | null
      p_value: number | null
      q_value: number | null
      lift: number | null
    }>
  }
  gene_pairs: Array<{ genes: string[]; count: number; pct: number }>
  lab_tests: Array<{
    test_name: string
    resistant: number
    susceptible: number
    intermediate: number
    total: number
  }>
  species: Array<{ name: string; count: number; pct: number }>
  mlst_st: Array<{ name: string; count: number; pct: number }>
  province: Array<{ name: string; count: number; pct: number }>
  sample_source: Array<{ name: string; count: number; pct: number }>
  temporal: Array<{ name: string; count: number; pct: number }>
  warnings: string[]
  guard: string
}

export interface ResearchHotspotReport {
  report_id: string
  hotspot_id: string
  queryer_id: string
  background: 'all' | 'same_species'
  sha256: string
  path: string
  summary: ResearchHotspotMining
  created_by: string
  created_at: string
  download_url?: string
}

export interface ResearchQueryPreview {
  count: number
  scanned: number
  truncated: boolean
  fields: string[]
  items: Array<Record<string, unknown>>
  warnings: string[]
}

export interface ResearchReference {
  reference_id: string
  doi: string
  pmid: string
  title: string
  authors: string
  journal: string
  year: number | null
  abstract: string
  url: string
  source: string
  created_by: string
  created_at: string
  updated_at: string
}

export interface ResearchClaimReference extends ResearchReference {
  role: string
  added_by: string
  added_at: string
}

export interface ResearchEvidenceEdge {
  edge_id: string
  src_type: string
  src_id: string
  edge_type: string
  dst_type: string
  dst_id: string
  reason: string
  created_by: string
  created_at: string
}

export interface ResearchClaimExport {
  export_id: string
  claim_id: string
  sha256: string
  path: string
  format: string
  created_by: string
  created_at: string
  download_url?: string
  out?: string
}

export interface ResearchWorklist {
  claims: ResearchClaim[]
  plans: ResearchPlan[]
  hotspots: ResearchHotspot[]
  imports: ImportJob[]
  task_approvals: Array<{
    task_id: string
    task_type: string
    state: string
    submitted_by: string
    created_at: string
  }>
  totals: {
    claims: number
    plans: number
    hotspots: number
    imports: number
    task_approvals: number
    total: number
  }
}

export interface ResearchClaimContext {
  claim: ResearchClaim
  edges: ResearchEvidenceEdge[]
  ledger: Array<Record<string, unknown>>
  report: ResearchHotspotReport | null
  session: ResearchSessionView | null
  references: ResearchClaimReference[]
}

export interface ResearchLedgerEntry {
  seq?: number
  object_type?: string
  object_id?: string
  action?: string
  actor?: string
  created_at?: string
  event?: string
  at?: string
  payload_json?: string
  [key: string]: unknown
}

export interface AgentEmbedLink {
  name: string
  url: string
}

export interface Capabilities {
  api_version: string
  bacmap_version: string
  plannable_task_types: string[]
  features: string[]
  agent_embeds?: AgentEmbedLink[]
  chat?: ChatCapabilities
  /** Optional capability flag for online DOI/PMID lookup (off by default). */
  literature_online?: boolean
}

export interface CountItem {
  name: string
  count: number
}

export interface SpeciesBreakdown {
  name: string
  count: number
  mlst: CountItem[]
  serotypes: CountItem[]
  amr_top: CountItem[]
  virulence_top: CountItem[]
}

export interface DatabaseStats {
  schema: string
  home: string
  tasks: {
    total: number
    by_state: Record<string, number>
    plans: number
    [key: string]: unknown
  }
  runs: { total: number; [key: string]: unknown }
  gom: { genome_objects: number; isolates: number; amr_genes: number; [key: string]: unknown }
  strains: {
    total: number
    registered?: number
    species: CountItem[]
    serotypes: CountItem[]
    mlst: CountItem[]
    amr_top: CountItem[]
    by_species?: SpeciesBreakdown[]
  }
  lab_results: { total: number; strains: number; [key: string]: unknown }
  knowledge: { entries: number; [key: string]: unknown }
  research: {
    sessions: number
    studies: number
    cohorts: number
    claims: number
    requests: number
    analyses: number
    advstats_results: number
    [key: string]: unknown
  }
  results: { sample_reports: number; [key: string]: unknown }
}

export interface DagRun {
  task_id: string
  dag_hash: string
  state: string
  data_class: number
  created_at: string
  updated_at: string
}

export interface DagNodeRow {
  task_id: string
  node_id: string
  op: string
  state: string
  cache_hit: number
  outputs_json: string
  error: string
  started_at: string
  finished_at: string
}

export interface DagArtifactRow {
  artifact_id: string
  type: string
  sha256: string
  path: string
  producer_task: string
  producer_node: string
  data_class: number
  size_bytes: number
  created_at: string
}

export interface DagView {
  run: DagRun | null
  nodes: DagNodeRow[]
  artifacts: DagArtifactRow[]
}

export interface DagArtifactPayload {
  artifact_id: string
  type: string
  value: unknown
}

// ---- Web 控制台对话（P1，AG-UI） ------------------------------------------------

export interface ChatBackendInfo {
  id: string
  name: string
  kind: 'builtin' | 'external'
  protocol: string
  available: boolean
  reason: string
  supports_attachments?: boolean
}

export interface ChatCapabilities {
  enabled: boolean
  mode: 'off' | 'builtin' | 'external' | 'both'
  default_backend: string
  backends: ChatBackendInfo[]
  can_confirm_plans: boolean
}

export interface ChatPageContext {
  route: string
  entity_type: string
  entity_id: string
  title: string
  filters?: Record<string, unknown>
  selected_ids?: string[]
  summary?: Record<string, unknown>
  data_class?: string
}

export interface JsonPatchOp {
  op: 'add' | 'replace' | 'remove' | string
  path: string
  value?: unknown
  from?: string
}

export interface ChatRuntimeMeta {
  endpoint?: string
  location?: string
  data_class_ceiling?: string
  context_redacted?: boolean
  active_route?: string
  phase?: string
  queue_waiting?: boolean
  [key: string]: unknown
}

export interface ChatInterrupt {
  type: string
  plan_id?: string
  version?: number
  plan_hash?: string
  [key: string]: unknown
}

export interface ChatSession {
  session_id: string
  owner_user_id: string
  title: string
  backend_id: string
  linked_tasks: string[]
  created_at: string
  updated_at: string
}

export interface ChatToolCall {
  id: string
  name: string
  args: string
  result: string
  done?: boolean
  phase?: 'args' | 'running' | 'done'
}

export interface ChatPlanCard {
  kind: 'bacmap.plan_card'
  plan_id: string
  version: number
  state: string
  plan_hash: string
  short_hash: string
  rationale: string
  tasks: Array<Record<string, unknown>>
  task_ids: string[]
  created_by: string
  can_confirm?: boolean
  interrupted?: boolean
  interrupt?: ChatInterrupt
}

export interface ChatTaskRefCard {
  kind: 'bacmap.task_ref'
  task_id: string
  state?: string
  plan_id?: string
}

export interface ChatFigureCard {
  kind: 'bacmap.figure_ref'
  figure_id: string
  storage?: 'run' | 'chat'
  run_id?: string
  figure_kind?: 'figure' | 'composite'
  analysis_run_id?: string | null
  lint_ok?: boolean | null
  panels?: Array<Record<string, unknown>>
}

export interface ChatUiActionCard {
  type: 'bacmap.ui_action'
  kind?: string
  action: 'ui_navigate' | 'ui_open_entity' | 'ui_prefill_task_drawer'
  label: string
  route?: string
  query?: Record<string, string>
  entity_type?: string
  entity_id?: string
  task_type?: 'analyze' | 'curate'
  scope?: Record<string, unknown>
}

export interface ChatDataCardEntityItem {
  entity_type: string
  entity_id: string
  label?: string
  badge?: string
}

export interface ChatDataCard {
  type: 'bacmap.data_card'
  kind: 'table' | 'entities' | 'curate_preview'
  title: string
  columns?: string[]
  rows?: Array<Array<string | number | boolean | null>>
  note?: string
  items?: ChatDataCardEntityItem[]
  scope?: Record<string, unknown>
  candidate?: Record<string, unknown>
}

export type ChatCard =
  | ChatPlanCard
  | ChatTaskRefCard
  | ChatFigureCard
  | ChatUiActionCard
  | ChatDataCard
  | ({ kind?: string; type?: string } & Record<string, unknown>)

export interface ChatAttachmentUpload {
  attachment_id: string
  filename: string
  bytes: number
}

export interface ChatMessage {
  message_id: string
  session_id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  thinking: string
  tool_calls: ChatToolCall[]
  cards: ChatCard[]
  backend_id: string
  created_at: string
  streaming?: boolean
  thinkingActive?: boolean
  interrupt?: ChatInterrupt
}

export interface RunFinishedEvent {
  type: 'RUN_FINISHED'
  threadId: string
  runId: string
  result?: unknown
  outcome?: 'success' | 'interrupt'
  interrupt?: ChatInterrupt
  timestamp?: number
}

// AG-UI v0.1 wire events（camelCase 与后端 agui.py 一致）
export type AgUiEvent =
  | { type: 'RUN_STARTED'; threadId: string; runId: string; timestamp?: number }
  | RunFinishedEvent
  | { type: 'RUN_ERROR'; message: string; code?: string; timestamp?: number }
  | { type: 'THINKING_START'; title?: string; timestamp?: number }
  | { type: 'THINKING_TEXT_MESSAGE_START'; timestamp?: number }
  | { type: 'THINKING_TEXT_MESSAGE_CONTENT'; delta: string; timestamp?: number }
  | { type: 'THINKING_TEXT_MESSAGE_END'; timestamp?: number }
  | { type: 'THINKING_END'; timestamp?: number }
  | { type: 'TEXT_MESSAGE_START'; messageId: string; role?: string; timestamp?: number }
  | { type: 'TEXT_MESSAGE_CONTENT'; messageId: string; delta: string; timestamp?: number }
  | { type: 'TEXT_MESSAGE_END'; messageId: string; timestamp?: number }
  | {
      type: 'TOOL_CALL_START'
      toolCallId: string
      toolCallName: string
      parentMessageId?: string
      timestamp?: number
    }
  | { type: 'TOOL_CALL_ARGS'; toolCallId: string; delta: string; timestamp?: number }
  | { type: 'TOOL_CALL_END'; toolCallId: string; timestamp?: number }
  | {
      type: 'TOOL_CALL_RESULT'
      messageId: string
      toolCallId: string
      content: string
      role?: string
      timestamp?: number
    }
  | { type: 'STATE_SNAPSHOT'; snapshot: Record<string, unknown>; timestamp?: number }
  | { type: 'STATE_DELTA'; delta: JsonPatchOp[]; timestamp?: number }
  | { type: 'STEP_STARTED'; stepName: string; timestamp?: number }
  | { type: 'STEP_FINISHED'; stepName: string; timestamp?: number }
  | {
      type: 'ACTIVITY_SNAPSHOT'
      messageId: string
      activityType: string
      content: Record<string, unknown>
      replace?: boolean
      timestamp?: number
    }
  | {
      type: 'ACTIVITY_DELTA'
      messageId: string
      activityType: string
      patch: JsonPatchOp[]
      timestamp?: number
    }
  | { type: 'MESSAGES_SNAPSHOT'; messages: Array<Record<string, unknown>>; timestamp?: number }
  | { type: 'CUSTOM'; name: string; value: unknown; timestamp?: number }

export interface ThemeInfo {
  id: string
  name: string
  description: string
  author: string
  version: string
  colorScheme: 'dark' | 'light'
  order: number
  swatch: string
  builtin: boolean
}

export interface PanelOption {
  name: string
  category: string
  category_label: string
  description: string
  installed: boolean
  available: boolean
}

export interface SelectionSpecies {
  code: string
  display_name: string
  labels: string[]
  defaults: string[]
  effective: string[]
  databases: Array<{
    name: string
    description?: string
    kind?: string
    typing?: boolean
    installed?: boolean
    default?: boolean
    selected?: boolean
  }>
}

export interface SelectionOptions {
  panels: Record<string, string[]>
  panel_defaults: Record<string, string[]>
  panel_groups: Record<string, { label: string; databases: string[] }>
  panel_options: PanelOption[]
  all_panel_databases: string[]
  installs: DatabaseInstallJob[]
  selection_path: string
  species: SelectionSpecies[]
  databases: Array<{ name: string; description?: string; kind?: string; installed?: boolean }>
  catalog_available: boolean
  gmlst_catalog_available: boolean
}

export interface DatabaseInstallJob {
  name: string
  tool?: 'gspec' | 'gside' | 'gmlst'
  action?: 'install' | 'update'
  state: 'queued' | 'running' | 'succeeded' | 'failed'
  started_at: string
  finished_at: string
  message: string
  returncode: number | null
  output: string
}

export interface DatabaseStatusEntry {
  installed: boolean
  indexed: boolean
}

export interface DatabaseStatus {
  catalog_available: boolean
  databases: Record<string, DatabaseStatusEntry>
  gside?: Record<string, { ready: boolean }>
  gmlst?: Record<string, { downloaded: boolean; scheme_type?: string }>
  installs: DatabaseInstallJob[]
}

export interface ResearchExperiment {
  experiment_id: string
  study_id: string
  plan_id: string
  plan_hash: string
  status: string
  run_ids: string[]
  outcome: Record<string, unknown>
  deviation: string
  created_by: string
  created_at: string
  [key: string]: unknown
}

export interface ResearchReadiness {
  ready?: boolean
  gates?: Array<Record<string, unknown>>
  blockers?: string[]
  [key: string]: unknown
}

export interface GsideDatabaseOption {
  mode: string
  name: string
  selector: string
  database: string
  default: boolean
  ready: boolean
  description: string
}

export interface GsideDatabaseRow {
  mode: string
  name: string
  database: string
  selector?: string
  default: boolean
  ready: boolean
  path: string
  description: string
  size: string
  inputs: string
  installable: boolean
}

export interface GsidePayload {
  available: boolean
  databases: GsideDatabaseRow[]
  installs: DatabaseInstallJob[]
}

export interface GmlstSchemeRow {
  name: string
  organism: string
  scheme_type: string
  n_loci: number | null
  provider: string
  display_name: string
  downloaded: boolean
}

export interface GmlstPayload {
  available: boolean
  schemes: GmlstSchemeRow[]
  downloaded: number
  installs: DatabaseInstallJob[]
}

export interface PipelinePortSpec {
  name: string
  port_type: string
  label: string
  required: boolean
  multiple: boolean
}

export interface PipelineParamSpec {
  name: string
  label: string
  kind: 'boolean' | 'string' | 'number' | 'enum' | 'string_list'
  default: unknown
  choices: string[]
  min_value: number | null
  max_value: number | null
  description: string
}

export interface PipelineModuleSpec {
  id: string
  label: string
  description: string
  category: string
  smk_file: string
  builtin: boolean
  required_in_pipeline: boolean
  singleton: boolean
  inputs: PipelinePortSpec[]
  outputs: PipelinePortSpec[]
  params_schema: PipelineParamSpec[]
  target_template: string
  default_x: number
  default_y: number
}

export interface PipelineNode {
  id: string
  module: string
  x: number
  y: number
  enabled: boolean
  params: Record<string, unknown>
}

export interface PipelineEdge {
  id: string
  source: string
  source_port: string
  target: string
  target_port: string
}

export interface PipelineDefinition {
  schema?: string
  name: string
  title: string
  description: string
  builtin: boolean
  nodes: PipelineNode[]
  edges: PipelineEdge[]
}

export interface PipelineSummaryRow {
  name: string
  title: string
  description: string
  builtin: boolean
  is_default: boolean
  node_count: number
  edge_count: number
  enabled_modules: string[]
  valid: boolean
  errors: string[]
}

export interface PipelineValidationResult {
  valid: boolean
  errors: string[]
  warnings: string[]
  topological_order: string[]
  enabled_modules: string[]
  compiled_config: Record<string, unknown>
  custom_smk_files: string[]
  custom_targets: Record<string, string>
  yaml?: string
  pipeline?: PipelineDefinition
}

export interface PipelineDetailResponse {
  pipeline: PipelineDefinition
  is_default: boolean
  validation: PipelineValidationResult
  yaml: string
}
