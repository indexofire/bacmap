<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import RunPicker from '../components/RunPicker.vue'
import { api } from '../api'
import type { GvixbLink, RunRow } from '../types'
import { appUrl, fmtTime, jsonText, runDuration, shortId } from '../lib/format'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'

interface ToolVersionRow {
  name: string
  version: string
}

interface RefDatabaseRow {
  name: string
  version: string
  checksum: string
}

const route = useRoute()
const id = String(route.params.id)
const breadcrumbs = useBreadcrumbs()
const loadGuard = useLatestRequest()
const compareGuard = useLatestRequest()
let unmounted = false

const run = ref<RunRow | null>(null)
const compareWith = ref('')
const compare = ref<Record<string, unknown> | null>(null)
const loading = ref(true)
const comparing = ref(false)
const purging = ref(false)
const confirmPurgeOpen = ref(false)
const purgeNotice = ref('')
const error = ref('')
const compareError = ref('')
const { hasPermission } = useAuth()
const isAdmin = computed(() => hasPermission('data.delete'))

const sectionLabels: Record<string, string> = {
  resolved_config: '解析后配置',
  input_files: '输入文件哈希',
  seeds: '随机种子',
  nondeterministic_steps: '非确定性步骤',
  host: '主机信息',
}

function toolVersionRows(value: unknown): ToolVersionRow[] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return []
  return Object.entries(value as Record<string, unknown>)
    .map(([name, version]) => ({
      name,
      version: typeof version === 'string' ? version : jsonText(version),
    }))
    .sort((a, b) => a.name.localeCompare(b.name))
}

function refDatabaseRows(value: unknown): RefDatabaseRow[] {
  const items: unknown[] = Array.isArray(value) ? value : []
  return items
    .filter((item): item is Record<string, unknown> => typeof item === 'object' && item !== null)
    .map((item) => ({
      name: typeof item.name === 'string' ? item.name : '—',
      version: typeof item.version === 'string' ? item.version : String(item.version ?? '—'),
      checksum: typeof item.checksum === 'string' ? item.checksum : '',
    }))
}

const toolVersions = computed(() => toolVersionRows(run.value?.tool_versions))
const refDatabases = computed(() => refDatabaseRows(run.value?.ref_databases))

function gvixbViewRows(value: unknown): GvixbLink[] {
  const items: unknown[] = Array.isArray(value) ? value : []
  return items.filter(
    (item): item is GvixbLink =>
      typeof item === 'object' && item !== null &&
      typeof (item as GvixbLink).url === 'string' &&
      typeof (item as GvixbLink).label === 'string',
  )
}

const gvixbViews = computed(() => gvixbViewRows(run.value?.gvixb_views))

// 密度控制（v1.10.69）：长清单默认折叠，按需展开。
const expanded = ref<Record<string, boolean>>({})

function isExpanded(key: string): boolean {
  return expanded.value[key] === true
}

function toggleExpanded(key: string) {
  expanded.value = { ...expanded.value, [key]: !isExpanded(key) }
}

function clippedRows<T>(key: string, rows: T[], size = 10): T[] {
  if (isExpanded(key) || rows.length <= size) return rows
  return rows.slice(0, size)
}

const strainsExpanded = computed(() => isExpanded('strains'))
const strainIds = computed(() =>
  Array.isArray(run.value?.strain_ids) ? run.value.strain_ids : [],
)
const shownStrains = computed(() => {
  const ids = strainIds.value
  if (strainsExpanded.value || ids.length <= 12) return ids
  return ids.slice(0, 12)
})

/** 旧版运行记录 start == finish：耗时显示 '—' 并解释原因。 */
function legacyDuration(runRow: RunRow): boolean {
  if (!runRow.started_at || !runRow.finished_at) return false
  const start = new Date(runRow.started_at).getTime()
  const end = new Date(runRow.finished_at).getTime()
  return !Number.isNaN(start) && !Number.isNaN(end) && end - start < 1000
}

function sectionLines(value: unknown): number {
  return jsonText(value).split('\n').length
}

/** 折叠卡片的摘要提示：对象数键、数组数项，其余给行数。 */
function sectionHint(value: unknown): string {
  if (Array.isArray(value)) return `${value.length} 项`
  if (value && typeof value === 'object') return `${Object.keys(value as Record<string, unknown>).length} 个键`
  return `${sectionLines(value)} 行`
}

const sections = computed(() => {
  const current = run.value
  if (!current) return []
  const preferred = ['resolved_config', 'input_files', 'seeds', 'nondeterministic_steps', 'host']
  return preferred
    .filter((key) => key in current)
    .map((key) => ({ key, label: sectionLabels[key] ?? key, value: current[key] }))
})



async function load() {
  const token = loadGuard.next()
  loading.value = true
  error.value = ''
  try {
    const data = await api.getRun(id)
    if (unmounted || !loadGuard.isCurrent(token)) return
    run.value = data
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载运行记录失败'
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) loading.value = false
  }
}

async function compareRuns() {
  const other = compareWith.value
  if (!other || unmounted) return
  const token = compareGuard.next()
  comparing.value = true
  compareError.value = ''
  try {
    const diff = await api.compareRuns(id, other)
    if (unmounted || !compareGuard.isCurrent(token)) return
    compare.value = diff
  } catch (err) {
    if (unmounted || !compareGuard.isCurrent(token)) return
    compareError.value = err instanceof Error ? err.message : '比较失败'
    compare.value = null
  } finally {
    if (!unmounted && compareGuard.isCurrent(token)) comparing.value = false
  }
}

function purgeArtifacts() {
  if (purging.value || !isAdmin.value) return
  confirmPurgeOpen.value = true
}

async function confirmPurgeRun() {
  confirmPurgeOpen.value = false
  if (purging.value || !isAdmin.value || unmounted) return
  purging.value = true
  error.value = ''
  purgeNotice.value = ''
  try {
    const result = await api.purgeRun(id)
    if (unmounted) return
    const bytes = Number.isFinite(result.bytes) ? result.bytes : 0
    const mb = (bytes / 1024 / 1024).toFixed(1)
    purgeNotice.value = result.purged
      ? `已清理 ${result.files} 个文件（${mb} MiB）；运行记录与 GOM 保留。`
      : result.already_purged
        ? '该运行的产物此前已清理。'
        : '未找到可清理的产物目录。'
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '清理运行产物失败'
  } finally {
    if (!unmounted) purging.value = false
  }
}

onMounted(async () => {
  breadcrumbs.set([
    { label: '运行记录', to: '/runs' },
    { label: shortId(id, 18) },
  ])
  await load()
})

onBeforeUnmount(() => {
  unmounted = true
  loadGuard.invalidate()
  compareGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="masthead-back">
          <RouterLink to="/runs" class="btn btn--ghost btn--sm">
            <Icon name="arrow-left" />
            返回运行记录
          </RouterLink>
        </div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="history" :size="14" /></span>
          证据链
        </div>
        <h1 class="pagehead__title">运行详情</h1>
        <div v-if="run" class="masthead-meta">
          <LongId :value="run.run_id" :head="12" :tail="8" label="运行 ID" />
          <span class="badge" :class="run.finished_at ? 'badge--succeeded' : 'badge--running'">
            <span class="badge__dot" />
            {{ run.finished_at ? '已完成' : '运行中' }}
          </span>
          <span v-if="run.workflow" class="masthead-meta__note mono">{{ run.workflow }}</span>
        </div>
        <p class="pagehead__sub">不可变证据：工具版本、参考库、配置与输入指纹。</p>
      </div>
      <div class="pagehead__actions">
        <button
          v-if="isAdmin"
          class="btn btn--danger"
          type="button"
          :disabled="purging || loading || !run"
          title="删除物理产物，保留运行记录与 GOM"
          @click="purgeArtifacts"
        >
          <span v-if="purging" class="spinner" />
          <Icon v-else name="trash" />
          清理产物
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="purgeNotice" class="card card--pad info-callout notice-banner" role="status">
      {{ purgeNotice }}
    </div>

    <template v-if="loading">
      <div class="card card--pad"><div class="skeleton" style="height: 220px" /></div>
    </template>

    <template v-else-if="run">
      <div class="article-grid">
        <div class="stack">
          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="terminal" /> 工具版本</h2>
              <span class="card__hint">{{ toolVersions.length }} 项</span>
            </div>
            <div v-if="toolVersions.length" class="card__body">
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr>
                      <th scope="col">工具</th>
                      <th scope="col">版本</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="item in clippedRows('tools', toolVersions)" :key="item.name">
                      <td data-label="工具"><code>{{ item.name }}</code></td>
                      <td data-label="版本" class="mono">{{ item.version }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <button
                v-if="toolVersions.length > 10"
                class="btn btn--ghost btn--sm"
                type="button"
                style="margin-top: 10px"
                @click="toggleExpanded('tools')"
              >
                {{ isExpanded('tools') ? '收起' : `显示全部（${toolVersions.length}）` }}
              </button>
            </div>
            <div v-else class="card__body"><p class="muted">无工具版本记录。</p></div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="database" /> 参考数据库</h2>
              <span class="card__hint">{{ refDatabases.length }} 项</span>
            </div>
            <div v-if="refDatabases.length" class="card__body">
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr>
                      <th scope="col">名称</th>
                      <th scope="col">版本</th>
                      <th scope="col">校验值</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="db in clippedRows('refdbs', refDatabases)" :key="db.name">
                      <td data-label="名称"><code>{{ db.name }}</code></td>
                      <td data-label="版本" class="mono">{{ db.version }}</td>
                      <td data-label="校验值" class="mono muted" :title="db.checksum || undefined">
                        {{ db.checksum ? shortId(db.checksum, 12) : '—' }}
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <button
                v-if="refDatabases.length > 10"
                class="btn btn--ghost btn--sm"
                type="button"
                style="margin-top: 10px"
                @click="toggleExpanded('refdbs')"
              >
                {{ isExpanded('refdbs') ? '收起' : `显示全部（${refDatabases.length}）` }}
              </button>
            </div>
            <div v-else class="card__body"><p class="muted">无参考数据库记录。</p></div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="layers" /> gvixb · 3D 可视化</h2>
              <span class="card__hint">仅列出本次运行的实际产物</span>
            </div>
            <div v-if="gvixbViews.length" class="card__body">
              <div class="table-wrap">
                <table class="table">
                  <tbody>
                    <tr v-for="view in clippedRows('gvixb', gvixbViews)" :key="view.id">
                      <td data-label="视图">{{ view.label }}</td>
                      <td data-label="范围" class="muted">{{ view.context }}</td>
                      <td data-label="操作"><a class="btn btn--ghost btn--sm" :href="appUrl(view.url)">查看</a></td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <button
                v-if="gvixbViews.length > 10"
                class="btn btn--ghost btn--sm"
                type="button"
                style="margin-top: 10px"
                @click="toggleExpanded('gvixb')"
              >
                {{ isExpanded('gvixb') ? '收起' : `显示全部（${gvixbViews.length}）` }}
              </button>
            </div>
            <div v-else class="card__body"><p class="muted">本次运行还没有可视化产物。</p></div>
          </section>

          <details
            v-for="section in sections"
            :key="section.key"
            class="card run-details"
            :open="sectionLines(section.value) <= 3"
          >
            <summary class="run-details__summary">
              <span class="run-details__label">
                <Icon name="chevron-right" class="run-details__chevron" :size="14" />
                <span class="card__title"><Icon name="file-text" /> {{ section.label }}</span>
              </span>
              <span class="card__hint">{{ sectionHint(section.value) }}</span>
            </summary>
            <div class="card__body">
              <pre class="code-block">{{ jsonText(section.value) }}</pre>
            </div>
          </details>

          <details class="card run-details">
            <summary class="run-details__summary">
              <span class="run-details__label">
                <Icon name="chevron-right" class="run-details__chevron" :size="14" />
                <span class="card__title"><Icon name="terminal" /> 原始记录（JSON）</span>
              </span>
              <span class="card__hint">默认折叠</span>
            </summary>
            <div class="card__body">
              <pre class="code-block">{{ jsonText(run) }}</pre>
            </div>
          </details>
        </div>

        <aside class="article-aside" aria-label="运行元数据与对比">
          <section class="card">
            <div class="card__head">
              <div class="run-head">
                <LongId :value="run.run_id" :head="12" :tail="6" label="运行 ID" />
                <span class="run-head__hint" :title="`${run.workflow || '—'} · ${fmtTime(run.started_at)}`">
                  {{ fmtTime(run.started_at) }}
                </span>
              </div>
            </div>
            <div class="card__body">
              <dl class="statuslist">
                <div class="statuslist__row">
                  <dt>工作流</dt>
                  <dd><code>{{ run.workflow || '—' }}</code></dd>
                </div>
                <div class="statuslist__row">
                  <dt>任务</dt>
                  <dd>
                    <RouterLink v-if="run.task_id" class="link-cell" :to="`/tasks/${encodeURIComponent(run.task_id)}`">
                      {{ run.task_id }}
                    </RouterLink>
                    <span v-else>—</span>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>样本</dt>
                  <dd>
                    <template v-if="strainIds.length">
                      <RouterLink
                        v-for="(strain, index) in shownStrains"
                        :key="`${strain}-${index}`"
                        class="link-cell"
                        :to="`/samples/${encodeURIComponent(strain)}`"
                      >
                        {{ strain }}<span v-if="index < shownStrains.length - 1">, </span>
                      </RouterLink>
                      <button
                        v-if="strainIds.length > 12"
                        class="btn btn--ghost btn--sm"
                        type="button"
                        style="margin-left: 6px"
                        @click="toggleExpanded('strains')"
                      >
                        {{ strainsExpanded ? '收起' : `显示全部（${strainIds.length}）` }}
                      </button>
                    </template>
                    <span v-else>—</span>
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>开始时间</dt>
                  <dd class="mono">{{ fmtTime(run.started_at) }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>结束时间</dt>
                  <dd class="mono">{{ run.finished_at ? fmtTime(run.finished_at) : '运行中' }}</dd>
                </div>
                <div class="statuslist__row">
                  <dt>耗时</dt>
                  <dd
                    class="mono"
                    :title="legacyDuration(run) ? '旧版运行记录未保存真实起止区间' : undefined"
                  >
                    {{ runDuration(run.started_at, run.finished_at) }}
                  </dd>
                </div>
                <div class="statuslist__row">
                  <dt>基线版本</dt>
                  <dd class="mono">{{ run.baseline_version || '—' }}</dd>
                </div>
              </dl>
            </div>
          </section>

          <section class="card">
            <div class="card__head">
              <h2 class="card__title"><Icon name="chart" /> 与另一运行比较</h2>
            </div>
            <div class="card__body">
              <p class="card__hint" style="margin-bottom: 14px">
                选择另一条运行记录，比较来源字段差异。
              </p>
              <form class="form" @submit.prevent="compareRuns">
                <div class="field">
                  <label class="field__label">另一个运行</label>
                  <RunPicker v-model="compareWith" :exclude-run-id="id" />
                  <p class="field__hint">可按 run ID、样本编号搜索全部运行记录，或分页加载更早记录。</p>
                </div>
                <div v-if="compareError" class="form-error" role="alert">{{ compareError }}</div>
                <div class="form__actions">
                  <button
                    class="btn btn--primary"
                    type="submit"
                    :disabled="comparing || !compareWith"
                  >
                    <span v-if="comparing" class="spinner" />
                    <Icon v-else name="chart" />
                    比较
                  </button>
                </div>
              </form>
              <div v-if="compare" style="margin-top: 16px">
                <pre class="code-block">{{ jsonText(compare) }}</pre>
              </div>
            </div>
          </section>
        </aside>
      </div>
    </template>
    <ConfirmDialog
      :open="confirmPurgeOpen"
      title="清理该运行的物理产物？"
      message="会删除结果目录中的 assembly/annotation/报告等文件；运行记录、run_manifest 哈希与 GOM 分析对象保留。若它仍是某些样本的最新结果，服务端会拒绝。"
      confirm-label="清理产物"
      danger
      :busy="purging"
      @confirm="confirmPurgeRun"
      @cancel="confirmPurgeOpen = false"
    />
  </div>
</template>

<style scoped>
.masthead-back {
  margin-bottom: 12px;
}

.masthead-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  margin-top: 10px;
}

.masthead-meta__note {
  color: var(--text-3);
  font-size: var(--fs-xs);
}

.notice-banner {
  margin-bottom: 18px;
  color: var(--text-1);
  font-size: var(--fs-sm);
}

/* 胶囊 + 复制在左，时间在右：保持一行，避免撑高卡片头。 */
.run-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 10px;
  width: 100%;
  min-width: 0;
}

.run-head__hint {
  margin-left: auto;
  overflow: hidden;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.run-details__summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 14px 22px;
  color: var(--text-2);
  cursor: pointer;
  list-style: none;
}

.run-details__summary::-webkit-details-marker {
  display: none;
}

.run-details__label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.run-details__chevron {
  color: var(--text-3);
  transition: transform var(--t-micro) var(--ease-out);
}

.run-details[open] .run-details__summary {
  border-bottom: 1px solid var(--border-subtle);
}

.run-details[open] .run-details__chevron {
  transform: rotate(90deg);
}
</style>
