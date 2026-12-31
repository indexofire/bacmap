<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import { api } from '../api'
import type { ResearchArtifact, ResearchLedgerEntry, ResearchSessionView } from '../types'
import { appUrl, fmtBytes, fmtTime, jsonText, shortId } from '../lib/format'
import { useAuth } from '../composables/useAuth'
import { useBreadcrumbs, type Crumb } from '../composables/useBreadcrumbs'
import { useLatestRequest } from '../composables/useLatestRequest'
import { EVIDENCE_LEVEL_OPTIONS } from '../lib/research'
import { useToast } from '../composables/useToast'

const ARTIFACT_LABELS: Record<string, string> = {
  figure: '图',
  figure_custom: '自定义图',
  figure_manifest: '图清单',
  figure_spec: '图规格',
  manuscript: '论文草案',
  report: '报告',
}

type LedgerFields = ResearchLedgerEntry & {
  event?: unknown
  payload_json?: unknown
  at?: unknown
}

type ArtifactWithSize = ResearchArtifact & { size?: number | string; size_bytes?: number | string }

const route = useRoute()
const id = String(route.params.id)
const breadcrumbs = useBreadcrumbs()
const { hasPermission } = useAuth()
const canWrite = computed(() => hasPermission('research.write'))
const sessionGuard = useLatestRequest()
const ledgerGuard = useLatestRequest()
let unmounted = false
const view = ref<ResearchSessionView | null>(null)
const ledger = ref<ResearchLedgerEntry[]>([])
const loading = ref(true)
const error = ref('')
const ledgerError = ref('')
const ledgerLoading = ref(false)
const toast = useToast()
const claimOpen = ref(false)
const claimBusy = ref(false)
const claimError = ref('')
const claimForm = ref({ wording: '', evidence_level: 'E2' })

const stat = computed(() => view.value?.stat)
const session = computed(() => view.value?.session)
const result = computed(() => view.value?.result ?? null)
const isGeneric = computed(() => Boolean(result.value?.rows.length))
const sessionTitle = computed(() => {
  const current = session.value
  if (!current) return '研究会话'
  const rows = result.value?.rows ?? []
  if (rows.length === 1) return `${rows[0].exposure} × ${rows[0].outcome}`
  if (rows.length > 1) return `${rows.length} 组暴露—表型关联`
  return current.gene && current.test_name ? `${current.gene} × ${current.test_name}` : '通用关联会话'
})
function openClaim() {
  if (!canWrite.value) return
  claimOpen.value = true
  claimError.value = ''
  const rows = result.value?.rows ?? []
  if (rows.length) {
    const row = rows[0]
    const q = fmtExp(row.q_value)
    claimForm.value.wording = `${row.exposure} 与 ${row.outcome} 相关（OR=${fmt(row.odds_ratio)}, q=${q}）`
  } else {
    const current = session.value
    claimForm.value.wording = current
      ? `${current.gene} 与 ${current.test_name} 相关`
      : '研究关联结果'
  }
}

async function createClaim() {
  if (claimBusy.value || !canWrite.value) return
  if (!claimForm.value.wording.trim()) {
    claimError.value = '请填写 Claim 表述'
    return
  }
  claimBusy.value = true
  claimError.value = ''
  try {
    const claim = await api.claimResearchFromSession({
      session_id: id,
      wording: claimForm.value.wording.trim(),
      evidence_level: claimForm.value.evidence_level,
    })
    if (unmounted) return
    claimOpen.value = false
    claimError.value = ''
    toast.ok(`Claim 草案已创建：${claim.claim_id}`)
  } catch (err) {
    if (!unmounted) {
      claimError.value = err instanceof Error ? err.message : '创建 Claim 草案失败'
    }
  } finally {
    if (!unmounted) claimBusy.value = false
  }
}

const scopeText = computed(() => {
  const scope = result.value?.scope
  if (!scope) return ''
  if (scope.cohort_id) return `Cohort ${scope.cohort_id}`
  const runs = Array.isArray(scope.run_ids) ? scope.run_ids.map(String) : []
  return runs.length ? `run ${runs.join(', ')}` : ''
})
function isFiniteNum(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value)
}
function fmt(value: number | null | undefined): string {
  return isFiniteNum(value) ? String(Number(value.toPrecision(3))) : 'NA'
}
function fmtExp(value: number | null | undefined): string {
  return isFiniteNum(value) ? value.toExponential(2) : 'NA'
}
function hasFiniteCi(row: {
  ci_low: number | null | undefined
  ci_high: number | null | undefined
}): boolean {
  return isFiniteNum(row.ci_low) && isFiniteNum(row.ci_high)
}
function ciText(row: {
  ci_low: number | null | undefined
  ci_high: number | null | undefined
}): string {
  return hasFiniteCi(row) ? `${fmt(row.ci_low)}–${fmt(row.ci_high)}` : 'NA'
}
const figureUrl = computed(() =>
  appUrl(`/api/v1/research/sessions/${encodeURIComponent(id)}/figure.svg`),
)
const hasFigure = computed(
  () => view.value?.artifacts.some((artifact) => artifact.kind === 'figure') ?? false,
)
const hasArtifactSize = computed(
  () => view.value?.artifacts.some((artifact) => artifactSizeBytes(artifact) !== null) ?? false,
)

function text(value: unknown): string {
  return value === null || value === undefined ? '' : String(value).trim()
}

function clip(value: string, size = 72): string {
  return value.length > size ? `${value.slice(0, size)}…` : value
}

function parsePayload(value: unknown): unknown {
  if (typeof value !== 'string') return value
  const trimmed = value.trim()
  if (!trimmed) return null
  try {
    return JSON.parse(trimmed)
  } catch {
    return null
  }
}

function payloadSummary(value: unknown): string {
  const parsed = parsePayload(value)
  if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
    const parts: string[] = []
    for (const [key, item] of Object.entries(parsed as Record<string, unknown>)) {
      if (item === null || item === undefined || item === '') continue
      if (typeof item === 'object') continue
      parts.push(`${key}=${String(item)}`)
      if (parts.length >= 3) break
    }
    if (parts.length) return clip(parts.join(' · '))
    const serialized = JSON.stringify(parsed)
    return serialized && serialized !== '{}' ? clip(serialized) : '—'
  }
  if (typeof parsed === 'string' && parsed.trim()) return clip(parsed.trim())
  if (typeof value === 'string' && value.trim()) return clip(value.trim())
  return '—'
}

function ledgerObject(entry: ResearchLedgerEntry): string {
  const fields = entry as LedgerFields
  const objectType = text(fields.object_type)
  const objectId = text(fields.object_id)
  if (objectType && objectId) return `${objectType}:${objectId}`
  if (objectType) return objectType
  if (objectId) return objectId
  return payloadSummary(fields.payload_json)
}

function ledgerEvent(entry: ResearchLedgerEntry): string {
  return text((entry as LedgerFields).event) || '—'
}

function ledgerActor(entry: ResearchLedgerEntry): string {
  return text((entry as LedgerFields).actor) || '—'
}

function ledgerAt(entry: ResearchLedgerEntry): string {
  return text((entry as LedgerFields).at)
}

function artifactLabel(kind: string): string {
  return ARTIFACT_LABELS[kind] ?? kind
}

function artifactSizeBytes(artifact: ResearchArtifact): number | null {
  const field = artifact as ArtifactWithSize
  const value = field.size ?? field.size_bytes
  const bytes = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : NaN
  return Number.isFinite(bytes) && bytes > 0 ? bytes : null
}

function artifactSize(artifact: ResearchArtifact): string {
  const bytes = artifactSizeBytes(artifact)
  return bytes === null ? '' : fmtBytes(bytes)
}

function artifactLink(kind: string): string | null {
  if (kind === 'figure')
    return appUrl(`/api/v1/research/sessions/${encodeURIComponent(id)}/figure.svg`)
  if (kind === 'report')
    return appUrl(`/api/v1/research/sessions/${encodeURIComponent(id)}/report.md`)
  if (kind === 'manuscript') {
    return appUrl(`/api/v1/research/sessions/${encodeURIComponent(id)}/manuscript.md`)
  }
  return null
}

async function loadLedger() {
  const token = ledgerGuard.next()
  ledgerLoading.value = true
  ledgerError.value = ''
  try {
    const entries = await api.getResearchLedger(id)
    if (unmounted || !ledgerGuard.isCurrent(token)) return
    ledger.value = entries
  } catch (err) {
    if (unmounted || !ledgerGuard.isCurrent(token)) return
    ledgerError.value = err instanceof Error ? err.message : '加载证据链 ledger 失败'
  } finally {
    if (!unmounted && ledgerGuard.isCurrent(token)) ledgerLoading.value = false
  }
}

async function load() {
  const token = sessionGuard.next()
  loading.value = true
  error.value = ''
  try {
    const [sessionResult] = await Promise.allSettled([
      api.getResearchSession(id),
      loadLedger(),
    ])
    if (unmounted || !sessionGuard.isCurrent(token)) return
    if (sessionResult.status === 'rejected') {
      error.value =
        sessionResult.reason instanceof Error ? sessionResult.reason.message : '加载研究会话失败'
      return
    }
    const sessionView = sessionResult.value
    view.value = sessionView
    const current = sessionView.session
    const crumbs: Crumb[] = [{ label: '研究', to: '/research' }]
    if (current?.study_id) {
      crumbs.push({
        label: shortId(current.study_id, 18),
        to: `/research/studies/${encodeURIComponent(current.study_id)}`,
      })
    }
    crumbs.push({
      label: current ? `${current.gene} × ${current.test_name}` : shortId(id, 18),
    })
    breadcrumbs.set(crumbs)
  } finally {
    if (!unmounted && sessionGuard.isCurrent(token)) loading.value = false
  }
}

onMounted(() => {
  breadcrumbs.set([
    { label: '研究', to: '/research' },
    { label: shortId(id, 18) },
  ])
  void load()
})

onBeforeUnmount(() => {
  unmounted = true
  sessionGuard.invalidate()
  ledgerGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="detail-back-row">
          <RouterLink to="/research" class="detail-back">
            <Icon name="arrow-left" :size="13" />
            返回研究
          </RouterLink>
        </div>
        <span class="pagehead__overline"><Icon name="chart" :size="14" /> 工作台</span>
        <h1 class="pagehead__title">{{ sessionTitle }}</h1>
        <p class="pagehead__sub">
          {{ isGeneric ? '多暴露/多表型通用关联统计、报告与论文草案。' : '确定性 AMR 关联统计、图、报告与论文草案。' }}
        </p>
        <p v-if="scopeText" class="pagehead__sub session-scope">
          <span class="mono">{{ scopeText }}</span>
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="session?.study_id && canWrite"
          class="btn btn--ghost"
          type="button"
          @click="openClaim"
        >
          <Icon name="file-text" />
          创建 Claim 草案
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section v-if="claimOpen && canWrite" class="card claim-draft-card" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="plus" /> 创建 Claim 草案</h2>
        <span class="card__hint">待审核队列</span>
      </div>
      <div class="card__body form">
        <p class="muted">
          以本会话的关联结果作为证据，Claim 进入 Study 的待审核队列；不会自动成立。
        </p>
        <div v-if="claimError" class="form-error">{{ claimError }}</div>
        <div class="field">
          <label class="field__label" for="session-claim-wording">表述</label>
          <textarea
            id="session-claim-wording"
            v-model="claimForm.wording"
            class="textarea"
            rows="3"
          />
        </div>
        <div class="field" style="max-width: 240px">
          <label class="field__label" for="session-claim-level">证据等级</label>
          <select id="session-claim-level" v-model="claimForm.evidence_level" class="select">
            <option
              v-for="option in EVIDENCE_LEVEL_OPTIONS"
              :key="option.value"
              :value="option.value"
            >
              {{ option.label }}
            </option>
          </select>
        </div>
        <div class="form__actions">
          <button class="btn btn--ghost" type="button" @click="claimOpen = false"><Icon name="x" :size="14" />取消</button>
          <button class="btn btn--primary" type="button" :disabled="claimBusy" @click="createClaim">
            <span v-if="claimBusy" class="spinner" />
            <Icon v-else name="check" />
            创建 Claim 草案
          </button>
        </div>
      </div>
    </section>

    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 220px" /></div>
    <div v-else-if="!view" class="card card--pad">
      <EmptyState
        title="无法加载研究会话"
        :hint="error || '会话不存在或无权访问。'"
        icon="alert-circle"
      >
        <button class="btn btn--ghost btn--sm" type="button" @click="load"><Icon name="refresh-cw" :size="14" />重试</button>
      </EmptyState>
    </div>

    <template v-else-if="view && session">
      <div class="article-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> 图与产物</h2>
              <div class="inline-actions">
                <a class="btn btn--ghost btn--sm" :href="appUrl(`/api/v1/research/sessions/${encodeURIComponent(id)}/report.md`)" target="_blank" rel="noopener">
                  <Icon name="file-text" /> 报告 Markdown
                </a>
                <a class="btn btn--ghost btn--sm" :href="appUrl(`/api/v1/research/sessions/${encodeURIComponent(id)}/manuscript.md`)" target="_blank" rel="noopener">
                  <Icon name="file-text" /> 论文草案
                </a>
              </div>
            </div>
            <div class="card__body">
              <figure v-if="hasFigure" class="figure figure-block">
                <div class="figure-canvas">
                  <img :src="figureUrl" alt="标准关联图" class="figure-canvas__img" loading="lazy" />
                </div>
                <figcaption class="figure-caption">
                  <span class="figure-caption__text">
                    标准关联图 — 白底 SVG，保留原始配色与宽高比；标签较小时请在新窗口打开查看。
                  </span>
                  <a class="btn btn--ghost btn--sm figure-caption__open" :href="figureUrl" target="_blank" rel="noopener">
                    <Icon name="external-link" />
                    在新窗口打开
                  </a>
                </figcaption>
              </figure>
              <p v-else class="muted">还没有标准图。</p>
            </div>
          </section>

          <section v-if="isGeneric" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="share" /> 关联结果</h2>
              <span class="card__hint">{{ result?.rows.length ?? 0 }} 组 · BH q 值</span>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead>
                  <tr>
                    <th>暴露</th>
                    <th>结局</th>
                    <th class="num">OR（95% CI）</th>
                    <th class="num">p</th>
                    <th class="num">q</th>
                    <th class="num">n</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(row, index) in result?.rows ?? []" :key="`${row.exposure}-${row.outcome}-${index}`">
                    <td data-label="暴露">
                      <span>{{ row.exposure }}</span>
                      <span class="muted mono"> · {{ row.exposure_kind }}</span>
                    </td>
                    <td data-label="结局">{{ row.outcome }}</td>
                    <td data-label="OR（95% CI）" class="num">{{ fmt(row.odds_ratio) }}（{{ ciText(row) }}）</td>
                    <td data-label="p" class="num">{{ fmt(row.p_value) }}</td>
                    <td data-label="q" class="num">{{ fmt(row.q_value) }}</td>
                    <td data-label="n" class="num">{{ row.n }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="card__foot">
              <p v-if="result?.diagnostics?.length" class="card__hint" style="margin-bottom: 6px">
                诊断：{{ result.diagnostics.join('; ') }}
              </p>
              <p class="card__hint">
                关联不等于因果；未做克隆群/混杂校正。完整解释见报告与论文草案。
              </p>
            </div>
          </section>

          <section v-if="stat" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="chart" /> 统计结果</h2>
              <span class="card__hint">2 × 2 列联表</span>
            </div>
            <div class="kpi-grid stat-ribbon">
              <div class="kpi stat-kpi">
                <span class="kpi__label">样本量 n</span>
                <strong class="kpi__value">{{ stat.n }}</strong>
              </div>
              <div class="kpi stat-kpi">
                <span class="kpi__label">比值比 OR</span>
                <strong class="kpi__value">{{ fmt(stat.odds_ratio) }}</strong>
                <span v-if="hasFiniteCi(stat)" class="kpi__foot">
                  95% CI {{ fmt(stat.ci_low) }}–{{ fmt(stat.ci_high) }}
                </span>
              </div>
              <div class="kpi stat-kpi">
                <span class="kpi__label">p 值</span>
                <strong class="kpi__value">{{ fmt(stat.p_value) }}</strong>
              </div>
            </div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>组</th><th class="num">计数</th></tr></thead>
                <tbody>
                  <tr><td data-label="组">gene+ / resistant</td><td data-label="计数" class="num">{{ stat.table.gene_pos_resistant }}</td></tr>
                  <tr><td data-label="组">gene+ / susceptible</td><td data-label="计数" class="num">{{ stat.table.gene_pos_susceptible }}</td></tr>
                  <tr><td data-label="组">gene- / resistant</td><td data-label="计数" class="num">{{ stat.table.gene_neg_resistant }}</td></tr>
                  <tr><td data-label="组">gene- / susceptible</td><td data-label="计数" class="num">{{ stat.table.gene_neg_susceptible }}</td></tr>
                </tbody>
              </table>
            </div>
            <div v-if="stat.diagnostics?.length" class="card__foot">
              <p class="card__hint">诊断：{{ stat.diagnostics.join('; ') }}</p>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="shield-check" /> 证据链</h2>
              <span class="card__hint">{{ ledgerLoading ? '加载中…' : `${ledger.length} 条` }}</span>
            </div>
            <div v-if="ledgerError" class="form-error" style="margin: 12px 16px" role="alert">
              {{ ledgerError }}
              <button class="btn btn--ghost btn--sm" type="button" @click="loadLedger"><Icon name="refresh-cw" :size="14" />重试</button>
            </div>
            <div v-if="ledger.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>事件</th><th>对象</th><th>操作者</th><th>时间</th></tr></thead>
                <tbody>
                  <tr v-for="(entry, index) in ledger" :key="entry.seq ?? index">
                    <td data-label="事件">{{ ledgerEvent(entry) }}</td>
                    <td data-label="对象" class="mono">{{ ledgerObject(entry) }}</td>
                    <td data-label="操作者">{{ ledgerActor(entry) }}</td>
                    <td data-label="时间" class="mono muted">{{ fmtTime(ledgerAt(entry)) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else-if="!ledgerError && !ledgerLoading" class="muted section-empty">
              还没有 ledger 记录。
            </p>
          </section>
        </div>

        <aside class="article-aside">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="file-text" /> 会话概况</h2>
              <span class="card__hint">D{{ session.data_class }}</span>
            </div>
            <div class="card__body">
              <div class="session-id-row">
                <LongId :value="session.session_id" :head="12" :tail="8" label="会话 ID" />
                <p class="card__hint" style="margin-top: 6px">
                  <RouterLink
                    v-if="session.run_id"
                    class="link-cell"
                    :to="`/runs/${encodeURIComponent(session.run_id)}`"
                  >
                    run {{ session.run_id }}
                  </RouterLink>
                  <span v-else>run —</span>
                  · {{ session.status }} · profile {{ session.profile }}
                </p>
              </div>
              <dl class="statuslist">
                <div class="statuslist__row"><dt>分析类型</dt><dd><code>{{ session.analysis_type || 'association' }}</code></dd></div>
                <div v-if="scopeText" class="statuslist__row"><dt>数据范围</dt><dd class="mono">{{ scopeText }}</dd></div>
                <div class="statuslist__row"><dt>标签</dt><dd>{{ session.label || '—' }}</dd></div>
                <div class="statuslist__row"><dt>创建者</dt><dd>{{ session.created_by }}</dd></div>
                <div class="statuslist__row"><dt>创建时间</dt><dd class="mono">{{ fmtTime(session.created_at) }}</dd></div>
                <div v-if="session.study_id" class="statuslist__row">
                  <dt>Study</dt>
                  <dd>
                    <RouterLink
                      class="link-cell"
                      :to="`/research/studies/${encodeURIComponent(session.study_id)}`"
                    >
                      {{ session.study_id }}
                    </RouterLink>
                  </dd>
                </div>
                <div v-if="session.cohort_id" class="statuslist__row">
                  <dt>Cohort</dt>
                  <dd><code>{{ session.cohort_id }}</code></dd>
                </div>
                <div v-if="session.plan_id" class="statuslist__row">
                  <dt>Plan</dt>
                  <dd><code>{{ session.plan_id }}</code></dd>
                </div>
                <div v-if="session.note" class="statuslist__row"><dt>说明</dt><dd>{{ session.note }}</dd></div>
              </dl>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> 全部产物</h2>
              <span class="card__hint">{{ view.artifacts.length }} 项</span>
            </div>
            <div v-if="view.artifacts.length" class="table-wrap">
              <table class="table table--compact">
                <thead>
                  <tr>
                    <th>类型</th>
                    <th>sha256</th>
                    <th v-if="hasArtifactSize" class="num">大小</th>
                    <th>打开</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="art in view.artifacts" :key="`${art.kind}-${art.sha256}`">
                    <td data-label="类型" :title="art.kind">{{ artifactLabel(art.kind) }}</td>
                    <td data-label="sha256" class="mono muted text-2xs" :title="art.sha256">{{ art.sha256.slice(0, 12) }}…</td>
                    <td v-if="hasArtifactSize" data-label="大小" class="num muted">{{ artifactSize(art) || '—' }}</td>
                    <td data-label="打开">
                      <a v-if="artifactLink(art.kind)" class="link-cell" :href="artifactLink(art.kind)!" target="_blank" rel="noopener">打开</a>
                      <span v-else class="muted">—</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-else class="empty" style="padding: 24px"><p class="empty__hint">还没有产物。</p></div>
          </section>
        </aside>
      </div>

      <details class="card dev-details">
        <summary class="dev-details__summary">
          <span class="dev-details__label">
            <Icon name="chevron-right" class="dev-details__chevron" :size="14" />
            原始会话 JSON
          </span>
          <span class="card__hint">默认折叠</span>
        </summary>
        <div class="card__body">
          <pre class="code-block">{{ jsonText(view) }}</pre>
        </div>
      </details>
    </template>
  </div>
</template>

<style scoped>
.detail-back-row {
  margin-bottom: 10px;
}

.detail-back {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--text-3);
  font-size: var(--fs-xs);
  font-weight: 550;
  transition: color var(--t-micro) var(--ease-out);
}

.detail-back:hover {
  color: var(--accent);
}

.session-scope {
  margin-top: 6px;
  font-size: var(--fs-xs);
}

.claim-draft-card {
  border-top: 2px solid var(--accent);
}

.session-id-row {
  padding-bottom: 12px;
  margin-bottom: 6px;
  border-bottom: 1px solid var(--border-subtle);
}

.section-empty {
  padding: 18px 22px;
  font-size: var(--fs-sm);
}

.stat-ribbon {
  grid-template-columns: repeat(3, minmax(0, 1fr));
  margin-bottom: 0;
  border-top: 0;
}

.stat-kpi {
  padding: 14px 18px;
  background: var(--panel);
}

.stat-kpi .kpi__value {
  margin-top: 6px;
  font-size: var(--fs-2xl);
}

.figure-block {
  margin: 0;
}

.figure-canvas {
  padding: 14px;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-inset);
}

.figure-canvas__img {
  display: block;
  width: 100%;
  max-width: 100%;
  height: auto;
}

.figure-caption {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
}

.figure-caption__text {
  flex: 1 1 260px;
}

.figure-caption__open {
  font-family: var(--font-sans);
  font-style: normal;
}

.dev-details {
  margin-top: var(--sp-5);
}

.dev-details__summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 16px var(--sp-5);
  color: var(--text-2);
  font-size: var(--fs-sm);
  font-weight: 600;
  cursor: pointer;
  list-style: none;
}

.dev-details__summary::-webkit-details-marker {
  display: none;
}

.dev-details__label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.dev-details__chevron {
  color: var(--text-3);
  transition: transform var(--t-micro) var(--ease-out);
}

.dev-details[open] .dev-details__summary {
  border-bottom: 1px solid var(--border-subtle);
}

.dev-details[open] .dev-details__chevron {
  transform: rotate(90deg);
}

@media (max-width: 640px) {
  .stat-ribbon {
    grid-template-columns: 1fr;
  }
}
</style>
