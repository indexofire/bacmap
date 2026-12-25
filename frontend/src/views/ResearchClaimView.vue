<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import { api } from '../api'
import type {
  ResearchClaimContext,
  ResearchClaimExport,
  ResearchClaimReference,
  ResearchReference,
} from '../types'
import { appUrl, fmtTime, shortId } from '../lib/format'
import { useToast } from '../composables/useToast'

const route = useRoute()
const toast = useToast()
const claimId = String(route.params.id)
const context = ref<ResearchClaimContext | null>(null)
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const decision = ref<'support' | 'challenge' | 'reject' | 'approve'>('support')
const message = ref('')
const exports = ref<ResearchClaimExport[]>([])
const exportUrl = ref('')
const exportBusy = ref(false)
const exportError = ref('')
const referenceQuery = ref('')
const referenceOptions = ref<ResearchReference[]>([])
const referenceId = ref('')
const referenceRole = ref('supporting')
const referenceBusy = ref(false)
const referenceError = ref('')
const showAddReference = ref(false)
const referenceExportFormat = ref<'bibtex' | 'ris' | 'markdown'>('bibtex')
const newReference = ref({
  title: '',
  doi: '',
  pmid: '',
  authors: '',
  journal: '',
  year: null as number | null,
  url: '',
})

const claim = computed(() => context.value?.claim ?? null)
const report = computed(() => context.value?.report ?? null)
const session = computed(() => context.value?.session ?? null)
const resultRows = computed(() => session.value?.result?.rows ?? [])
const topGenes = computed(() => report.value?.summary?.genes?.enrichment ?? [])
const references = computed<ResearchClaimReference[]>(() => context.value?.references ?? [])
const claimLocked = computed(() => claim.value?.status === 'approved_for_export')
const referenceExportUrl = computed(() =>
  api.researchReferenceExportUrl({
    claim_id: claimId,
    format: referenceExportFormat.value,
  }),
)

function fmt(value: number | null | undefined): string {
  return value === null || value === undefined ? 'NA' : String(Number(value.toPrecision(3)))
}

function ciText(row: { ci_low: number | null; ci_high: number | null }): string {
  return row.ci_low !== null && row.ci_high !== null
    ? `${fmt(row.ci_low)}–${fmt(row.ci_high)}`
    : 'NA'
}

function ledgerText(value: unknown): string {
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    context.value = await api.getResearchClaimContext(claimId)
    await searchReferences()
    try {
      exports.value = await api.listResearchClaimExports(claimId, 5)
    } catch {
      exports.value = []
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载 Claim 证据失败'
  } finally {
    loading.value = false
  }
}

async function searchReferences() {
  referenceBusy.value = true
  referenceError.value = ''
  try {
    referenceOptions.value = await api.listResearchReferences(referenceQuery.value, 20)
    if (!referenceOptions.value.some((r) => r.reference_id === referenceId.value)) {
      referenceId.value = referenceOptions.value[0]?.reference_id ?? ''
    }
  } catch (err) {
    referenceError.value = err instanceof Error ? err.message : '检索文献失败'
  } finally {
    referenceBusy.value = false
  }
}

async function linkReference() {
  if (!referenceId.value) {
    referenceError.value = '请选择文献'
    return
  }
  referenceBusy.value = true
  referenceError.value = ''
  try {
    await api.linkResearchClaimReference(claimId, {
      reference_id: referenceId.value,
      role: referenceRole.value,
    })
    toast.ok('文献已绑定到 Claim')
    await load()
  } catch (err) {
    referenceError.value = err instanceof Error ? err.message : '绑定文献失败'
  } finally {
    referenceBusy.value = false
  }
}

async function unlinkReference(reference: ResearchClaimReference) {
  referenceBusy.value = true
  referenceError.value = ''
  try {
    await api.unlinkResearchClaimReference(claimId, reference.reference_id)
    toast.ok('文献已解绑')
    await load()
  } catch (err) {
    referenceError.value = err instanceof Error ? err.message : '解绑文献失败'
  } finally {
    referenceBusy.value = false
  }
}

async function addReference() {
  if (!newReference.value.title.trim()) {
    referenceError.value = '请填写文献标题'
    return
  }
  referenceBusy.value = true
  referenceError.value = ''
  try {
    const reference = await api.createResearchReference({
      title: newReference.value.title.trim(),
      doi: newReference.value.doi.trim(),
      pmid: newReference.value.pmid.trim(),
      authors: newReference.value.authors.trim(),
      journal: newReference.value.journal.trim(),
      year:
        typeof newReference.value.year === 'number' &&
        Number.isFinite(newReference.value.year)
          ? Math.trunc(newReference.value.year)
          : null,
      url: newReference.value.url.trim(),
    })
    await api.linkResearchClaimReference(claimId, {
      reference_id: reference.reference_id,
      role: referenceRole.value,
    })
    toast.ok(`文献已登记并绑定：${reference.reference_id}`)
    newReference.value = {
      title: '',
      doi: '',
      pmid: '',
      authors: '',
      journal: '',
      year: null,
      url: '',
    }
    showAddReference.value = false
    await load()
  } catch (err) {
    referenceError.value = err instanceof Error ? err.message : '登记文献失败'
  } finally {
    referenceBusy.value = false
  }
}

async function exportEvidence() {
  exportBusy.value = true
  exportError.value = ''
  try {
    const payload = await api.exportResearchClaim(claimId)
    exportUrl.value = api.researchClaimEvidenceUrl(claimId, payload.export_id)
    toast.ok(`证据已导出：${payload.export_id}`)
    exports.value = await api.listResearchClaimExports(claimId, 5)
  } catch (err) {
    exportError.value = err instanceof Error ? err.message : '导出证据失败'
  } finally {
    exportBusy.value = false
  }
}

async function review() {
  busy.value = true
  error.value = ''
  try {
    await api.reviewResearchClaim(claimId, {
      decision: decision.value,
      message: message.value.trim(),
    })
    toast.ok('Claim 审核已提交')
    message.value = ''
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '提交审核失败'
  } finally {
    busy.value = false
  }
}

onMounted(() => void load())
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="crumbs">
          <RouterLink to="/research" class="muted">研究</RouterLink>
          <Icon name="chevron-right" :size="12" />
          <span>Claim</span>
        </div>
        <span class="pagehead__icon"><Icon name="shield-check" :size="25" /></span>
        <h1 class="pagehead__title">{{ claim?.wording || 'Claim 证据' }}</h1>
        <p v-if="claim" class="muted">
          <span class="mono">{{ shortId(claim.claim_id, 18) }}</span>
          · {{ claim.claim_type }} · {{ claim.evidence_level }} · <code>{{ claim.status }}</code>
        </p>
      </div>
      <div class="pagehead__actions">
        <RouterLink
          v-if="claim?.study_id"
          class="btn btn--ghost"
          :to="`/research/studies/${encodeURIComponent(claim.study_id)}`"
        >
          <Icon name="arrow-left" /> 返回 Study
        </RouterLink>
        <button
          class="btn btn--ghost"
          type="button"
          :disabled="exportBusy"
          @click="exportEvidence"
        >
          <span v-if="exportBusy" class="spinner" />
          <Icon v-else name="download" />
          导出证据
        </button>
        <a
          v-if="exportUrl"
          class="btn btn--ghost"
          :href="exportUrl"
          target="_blank"
          rel="noopener"
        >
          <Icon name="download" /> 下载导出
        </a>
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" /> 刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="exportError" class="form-error" style="margin-bottom: 16px">{{ exportError }}</div>

    <div v-if="loading" class="card"><div class="card__body"><div class="skeleton" style="height: 240px" /></div></div>

    <template v-else-if="context && claim">
      <div class="detail-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="shield-check" /> Claim</h2>
              <span class="card__hint">创建者 {{ claim.created_by }} · {{ fmtTime(claim.created_at) }}</span>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row"><dt>Claim ID</dt><dd><LongId :value="claim.claim_id" :head="12" :tail="5" /></dd></div>
                <div class="statuslist__row"><dt>Study</dt><dd>
                  <RouterLink v-if="claim.study_id" class="link-cell" :to="`/research/studies/${encodeURIComponent(claim.study_id)}`">
                    {{ claim.study_id }}
                  </RouterLink>
                  <span v-else>—</span>
                </dd></div>
                <div class="statuslist__row"><dt>类型</dt><dd><code>{{ claim.claim_type }}</code></dd></div>
                <div class="statuslist__row"><dt>证据等级</dt><dd><code>{{ claim.evidence_level }}</code></dd></div>
                <div class="statuslist__row"><dt>状态</dt><dd><code>{{ claim.status }}</code></dd></div>
                <div v-if="claim.reviewed_by" class="statuslist__row"><dt>审核人</dt><dd>{{ claim.reviewed_by }} · {{ fmtTime(claim.reviewed_at) }}</dd></div>
                <div v-if="claim.message" class="statuslist__row"><dt>审核意见</dt><dd>{{ claim.message }}</dd></div>
              </dl>
            </div>
          </section>

          <section v-if="report" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="file-text" /> 热点报告证据</h2>
              <a
                class="btn btn--ghost btn--sm"
                :href="appUrl(report.download_url || api.researchHotspotReportUrl(report.hotspot_id, report.report_id))"
                target="_blank"
                rel="noopener"
              >
                <Icon name="download" /> 下载报告
              </a>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row"><dt>报告 ID</dt><dd class="mono">{{ report.report_id }}</dd></div>
                <div class="statuslist__row"><dt>SHA256</dt><dd class="mono break">{{ report.sha256 }}</dd></div>
                <div class="statuslist__row"><dt>背景模式</dt><dd><code>{{ report.background }}</code></dd></div>
                <div class="statuslist__row"><dt>生成时间</dt><dd class="mono">{{ fmtTime(report.created_at) }}</dd></div>
                <div class="statuslist__row"><dt>命中 / 菌株 / 背景</dt><dd class="mono">
                  {{ report.summary.n_matches }} / {{ report.summary.n_unique_strains }} / {{ report.summary.n_background }}
                </dd></div>
                <div class="statuslist__row"><dt>热点</dt><dd>
                  <RouterLink class="link-cell" :to="`/research/hotspots/${encodeURIComponent(report.hotspot_id)}`">
                    {{ report.hotspot_id }}
                  </RouterLink>
                </dd></div>
              </dl>
              <div v-if="topGenes.length" class="table-wrap" style="margin-top: 12px">
                <table class="table">
                  <thead><tr><th>基因</th><th>命中</th><th>背景</th><th>OR (95% CI)</th><th>q</th></tr></thead>
                  <tbody>
                    <tr v-for="row in topGenes" :key="row.gene">
                      <td><code>{{ row.gene }}</code></td>
                      <td>{{ row.in_matches }}/{{ row.match_total }} ({{ row.match_pct }}%)</td>
                      <td>{{ row.in_background }}/{{ row.background_total }} ({{ row.background_pct }}%)</td>
                      <td><span class="mono">{{ fmt(row.odds_ratio) }}</span> <span class="muted">({{ ciText(row) }})</span></td>
                      <td><span class="mono">{{ row.q_value !== null ? row.q_value.toExponential(2) : 'NA' }}</span></td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </section>

          <section v-if="session" class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="chart" /> 研究会话证据</h2>
              <RouterLink class="btn btn--ghost btn--sm" :to="`/research/sessions/${encodeURIComponent(session.session.session_id)}`">
                <Icon name="external-link" /> 打开会话
              </RouterLink>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row"><dt>会话 ID</dt><dd class="mono">{{ session.session.session_id }}</dd></div>
                <div class="statuslist__row"><dt>分析类型</dt><dd><code>{{ session.session.analysis_type }}</code></dd></div>
                <div class="statuslist__row"><dt>状态</dt><dd><code>{{ session.session.status }}</code></dd></div>
                <div class="statuslist__row"><dt>标签</dt><dd>{{ session.session.label || '—' }}</dd></div>
              </dl>
              <div v-if="resultRows.length" class="table-wrap" style="margin-top: 12px">
                <table class="table">
                  <thead><tr><th>暴露</th><th>结局</th><th>OR (95% CI)</th><th>p</th><th>q</th><th>n</th></tr></thead>
                  <tbody>
                    <tr v-for="(row, index) in resultRows" :key="`${row.exposure}-${row.outcome}-${index}`">
                      <td>{{ row.exposure }}</td>
                      <td>{{ row.outcome }}</td>
                      <td><span class="mono">{{ fmt(row.odds_ratio) }}</span> <span class="muted">({{ ciText(row) }})</span></td>
                      <td class="mono">{{ row.p_value !== null ? row.p_value.toExponential(2) : 'NA' }}</td>
                      <td class="mono">{{ row.q_value !== null ? row.q_value.toExponential(2) : 'NA' }}</td>
                      <td class="mono">{{ row.n }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </section>

          <section v-if="!report && !session" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="database" /> 原始证据</h2></div>
            <div class="card__body">
              <pre class="json-block">{{ JSON.stringify(claim.evidence, null, 2) }}</pre>
            </div>
          </section>

          <section v-if="exports.length" class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="history" /> 导出历史</h2></div>
            <div class="table-wrap">
              <table class="table">
                <thead><tr><th>导出 ID</th><th>时间</th><th>SHA256</th><th>下载</th></tr></thead>
                <tbody>
                  <tr v-for="item in exports" :key="item.export_id">
                    <td class="mono">{{ item.export_id }}</td>
                    <td class="mono muted">{{ fmtTime(item.created_at) }}</td>
                    <td class="mono">{{ item.sha256.slice(0, 12) }}</td>
                    <td>
                      <a
                        class="link-cell"
                        :href="api.researchClaimEvidenceUrl(claimId, item.export_id)"
                        target="_blank"
                        rel="noopener"
                      >下载</a>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="book-open" /> 参考文献</h2>
              <div class="inline-actions">
                <select v-model="referenceExportFormat" class="input select--sm" aria-label="参考文献导出格式">
                  <option value="bibtex">BibTeX</option>
                  <option value="ris">RIS</option>
                  <option value="markdown">Markdown</option>
                </select>
                <a
                  class="btn btn--ghost btn--sm"
                  :href="referenceExportUrl"
                  target="_blank"
                  rel="noopener"
                >
                  <Icon name="download" /> 导出参考文献
                </a>
                <span class="card__hint">
                  {{ references.length }} 条 · {{ claimLocked ? '已锁定' : '可编辑' }}
                </span>
              </div>
            </div>
            <div v-if="referenceError" class="form-error" style="margin: 12px 16px">{{ referenceError }}</div>
            <div v-if="references.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>文献</th><th>作者/期刊</th><th>年份</th><th>DOI/PMID</th><th>角色</th><th v-if="!claimLocked">操作</th></tr></thead>
                <tbody>
                  <tr v-for="ref in references" :key="ref.reference_id">
                    <td class="research-wrap">
                      <strong>{{ ref.title }}</strong>
                      <div class="muted mono" style="font-size: var(--fs-2xs)">{{ ref.reference_id }}</div>
                    </td>
                    <td class="research-wrap">
                      {{ ref.authors || '—' }}
                      <div class="muted">{{ ref.journal || '—' }}</div>
                    </td>
                    <td><span class="mono">{{ ref.year ?? '—' }}</span></td>
                    <td class="mono break">{{ ref.doi || ref.pmid || '—' }}</td>
                    <td><code>{{ ref.role }}</code></td>
                    <td v-if="!claimLocked">
                      <button class="btn btn--ghost btn--sm" type="button" :disabled="referenceBusy" @click="unlinkReference(ref)"><Icon name="unlink" :size="14" />解绑</button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted" style="padding: 16px">尚未绑定文献。</p>
            <div v-if="!claimLocked" class="card__body form">
              <div class="form-grid">
                <div class="field">
                  <label class="field__label" for="ref-query">检索文献</label>
                  <input id="ref-query" v-model="referenceQuery" class="input" placeholder="标题/作者/DOI/PMID" @keyup.enter="searchReferences" />
                </div>
                <div class="field">
                  <label class="field__label" for="ref-select">选择</label>
                  <select id="ref-select" v-model="referenceId" class="input">
                    <option value="">请选择</option>
                    <option v-for="ref in referenceOptions" :key="ref.reference_id" :value="ref.reference_id">
                      {{ ref.title }} · {{ ref.year || '' }}
                    </option>
                  </select>
                </div>
                <div class="field">
                  <label class="field__label" for="ref-role">引用角色</label>
                  <select id="ref-role" v-model="referenceRole" class="input">
                    <option value="supporting">supporting</option>
                    <option value="contrasting">contrasting</option>
                    <option value="method">method</option>
                    <option value="background">background</option>
                  </select>
                </div>
              </div>
              <div class="form__actions">
                <button class="btn btn--ghost" type="button" :disabled="referenceBusy" @click="searchReferences"><Icon name="search" :size="14" />搜索</button>
                <button class="btn btn--ghost" type="button" @click="showAddReference = !showAddReference"><Icon name="plus" :size="14" />登记新文献</button>
                <button class="btn btn--primary" type="button" :disabled="referenceBusy || !referenceId" @click="linkReference"><Icon name="link" :size="14" />绑定文献</button>
              </div>
            </div>
            <div v-if="showAddReference && !claimLocked" class="card__body form">
              <div class="form-grid">
                <div class="field field--wide">
                  <label class="field__label" for="new-ref-title">标题</label>
                  <input id="new-ref-title" v-model="newReference.title" class="input" />
                </div>
                <div class="field">
                  <label class="field__label" for="new-ref-authors">作者</label>
                  <input id="new-ref-authors" v-model="newReference.authors" class="input" />
                </div>
                <div class="field">
                  <label class="field__label" for="new-ref-journal">期刊</label>
                  <input id="new-ref-journal" v-model="newReference.journal" class="input" />
                </div>
                <div class="field">
                  <label class="field__label" for="new-ref-year">年份</label>
                  <input id="new-ref-year" v-model.number="newReference.year" class="input" type="number" min="0" max="3000" />
                </div>
                <div class="field">
                  <label class="field__label" for="new-ref-doi">DOI</label>
                  <input id="new-ref-doi" v-model="newReference.doi" class="input" />
                </div>
                <div class="field">
                  <label class="field__label" for="new-ref-pmid">PMID</label>
                  <input id="new-ref-pmid" v-model="newReference.pmid" class="input" />
                </div>
                <div class="field field--wide">
                  <label class="field__label" for="new-ref-url">URL</label>
                  <input id="new-ref-url" v-model="newReference.url" class="input" />
                </div>
              </div>
              <div class="form__actions">
                <button class="btn btn--primary" type="button" :disabled="referenceBusy || !newReference.title.trim()" @click="addReference"><Icon name="link" :size="14" />登记并绑定</button>
              </div>
            </div>
          </section>

          <section class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="share" /> 证据边</h2></div>
            <div v-if="context.edges.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>关系</th><th>目标</th><th>原因</th><th>创建者</th><th>时间</th></tr></thead>
                <tbody>
                  <tr v-for="edge in context.edges" :key="edge.edge_id">
                    <td><code>{{ edge.edge_type }}</code></td>
                    <td class="mono">{{ edge.dst_type }}:{{ shortId(edge.dst_id, 18) }}</td>
                    <td class="research-wrap">{{ edge.reason || '—' }}</td>
                    <td>{{ edge.created_by || '—' }}</td>
                    <td class="mono muted">{{ fmtTime(edge.created_at) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <EmptyState v-else title="没有证据边" hint="该 Claim 尚未绑定报告、会话或热点。" icon="link" />
          </section>

          <section class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="clipboard-list" /> 审核账本</h2></div>
            <div v-if="context.ledger.length" class="table-wrap">
              <table class="table">
                <thead><tr><th>事件</th><th>操作者</th><th>时间</th><th>载荷</th></tr></thead>
                <tbody>
                  <tr v-for="(row, index) in context.ledger" :key="index">
                    <td><code>{{ row.event }}</code></td>
                    <td>{{ row.actor }}</td>
                    <td class="mono muted">{{ fmtTime(row.at as string) }}</td>
                    <td class="research-wrap mono">{{ ledgerText(row.payload_json ?? row.payload) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="muted" style="padding: 20px">暂无账本记录。</p>
          </section>
        </div>

        <aside class="stack">
          <section class="card">
            <div class="card__head"><h2 class="card__title"><Icon name="shield-check" /> 人工审核</h2></div>
            <div class="card__body form">
              <div class="field">
                <label class="field__label" for="claim-decision">决定</label>
                <select id="claim-decision" v-model="decision" class="input">
                  <option value="support">support</option>
                  <option value="challenge">challenge</option>
                  <option value="reject">reject</option>
                  <option value="approve">approve</option>
                </select>
              </div>
              <div class="field">
                <label class="field__label" for="claim-message">意见</label>
                <textarea id="claim-message" v-model="message" class="input" rows="4" placeholder="可选：审核意见/依据" />
              </div>
              <button class="btn btn--primary" type="button" :disabled="busy" @click="review">
                <span v-if="busy" class="spinner" />
                <Icon v-else name="check" />
                提交审核
              </button>
              <p class="muted">Claim 不会自动批准；所有决定写入账本。</p>
            </div>
          </section>
        </aside>
      </div>
    </template>
  </div>
</template>

<style scoped>
.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
}
.field--wide {
  grid-column: 1 / -1;
}
.break {
  overflow-wrap: anywhere;
}
.json-block {
  margin: 0;
  max-height: 360px;
  overflow: auto;
  font-size: var(--fs-xs);
}
.research-wrap {
  max-width: 46ch;
  overflow-wrap: anywhere;
  white-space: normal;
}
</style>
