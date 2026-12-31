<script setup lang="ts">
/**
 * 本地流行特征库（v1.10.102）：发布历史 + 待签批候选 + 版本详情 + 「构建新版本」。
 *
 * - 发布历史来自 `GET /api/v1/baselines`（ADR-19 `baseline_releases`，新→旧）；从未发布时给空态与入口。
 * - 待签批/构建中的 curate 任务从任务列表里挑出来放在历史之前，签批后它会出现在历史里。
 * - 版本详情（`?version=N`）复用 `CurateCandidatePanel`：与提交前预览、审批页同一视图形状，
 *   再加一份按 病原×年份×地区×来源 的聚合快照。
 * - 「构建新版本」在**当前页**打开全局提交抽屉并预填 curate + pathogen（`?new=<pathogen>` 可深链接）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import CurateCandidatePanel from '../components/CurateCandidatePanel.vue'
import { api } from '../api'
import { useAuth } from '../composables/useAuth'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import { useToast } from '../composables/useToast'
import { useLatestRequest } from '../composables/useLatestRequest'
import { publishPageContext } from '../composables/usePageContext'
import { fmtTime, shortId } from '../lib/format'
import type { BaselineDetail, BaselineList, BaselineScope, BaselineSummary, TaskRow } from '../types'

const route = useRoute()
const router = useRouter()
const { hasPermission, role, fullAccess } = useAuth()
const { openTaskDrawer } = useTaskDrawer()
const toast = useToast()
const listGuard = useLatestRequest()
const detailGuard = useLatestRequest()
let unmounted = false

const list = ref<BaselineList | null>(null)
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const notice = ref('')
const noticeTaskId = ref('')
const pending = ref<TaskRow[]>([])
const detail = ref<BaselineDetail | null>(null)
const detailLoading = ref(false)
const detailError = ref('')

// 与提交抽屉同一判定：Role.USER 不能提交 curate。
const canBuild = computed(
  () => hasPermission('task.submit') && (fullAccess.value || (role.value !== '' && role.value !== 'user')),
)
const canApprove = computed(() => hasPermission('task.approve'))

const latest = computed<BaselineSummary | null>(() => list.value?.items[0] ?? null)
const selectedVersion = computed(() => {
  const raw = Number(Array.isArray(route.query.version) ? route.query.version[0] : route.query.version)
  return Number.isInteger(raw) && raw > 0 ? raw : null
})
const pendingApproval = computed(() =>
  pending.value.filter((task) => task.state === 'awaiting_approval'),
)
const pendingRunning = computed(() =>
  pending.value.filter((task) => task.state === 'running' || task.state === 'pending'),
)
const pendingOther = computed(() =>
  pending.value.filter(
    (task) =>
      task.state !== 'awaiting_approval' && task.state !== 'running' && task.state !== 'pending',
  ),
)
const orderedPending = computed(() => [
  ...pendingApproval.value,
  ...pendingRunning.value,
  ...pendingOther.value,
])

function pendingStateLabel(state: string): string {
  if (state === 'awaiting_approval') return '待签批'
  if (state === 'paused') return '已暂停'
  return '构建中'
}

interface StatRow {
  species: string
  year: string
  region: string
  source: string
  n: number
}

const statRows = computed<StatRow[]>(() => {
  const raw = detail.value?.stats?.by_species_year_region_source ?? {}
  return Object.entries(raw)
    .map(([key, n]) => {
      const [species, year, region, source] = key.split('|')
      return { species: species ?? '?', year: year ?? '?', region: region ?? '?', source: source ?? '?', n }
    })
    .sort((a, b) => b.n - a.n || a.species.localeCompare(b.species))
})

function scopeText(scope: BaselineScope): string {
  const parts: string[] = []
  if (scope.pathogen) parts.push(scope.pathogen)
  if (scope.strains?.length) parts.push(`${scope.strains.length} 株指定`)
  return parts.length ? parts.join(' · ') : '全部已登记病原'
}

function scopeTitle(scope: BaselineScope): string {
  const lines = [`pathogen: ${scope.pathogen ?? '—'}`]
  if (scope.strains?.length) lines.push(`strains: ${scope.strains.join(', ')}`)
  const rep = scope.representative_dataset
  if (rep && Object.keys(rep).length) lines.push(`representative_dataset: ${Object.keys(rep).length} 项`)
  return lines.join('\n')
}

async function load(silent = false) {
  const token = listGuard.next()
  if (silent) refreshing.value = true
  else loading.value = true
  try {
    const [baselines, tasks] = await Promise.all([
      api.listBaselines(),
      api.taskPage(0, 100, 'curate', 'created_at', 'desc').catch(() => null),
    ])
    if (unmounted || !listGuard.isCurrent(token)) return
    list.value = baselines
    pending.value = (tasks?.items ?? []).filter(
      (task) => !['succeeded', 'failed', 'cancelled'].includes(task.state),
    )
    error.value = ''
  } catch (err) {
    if (unmounted || !listGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载特征库失败'
  } finally {
    if (!unmounted && listGuard.isCurrent(token)) {
      loading.value = false
      refreshing.value = false
    }
  }
}

async function loadDetail(version: number | null) {
  const token = detailGuard.next()
  detail.value = null
  detailError.value = ''
  if (version === null) {
    detailLoading.value = false
    return
  }
  detailLoading.value = true
  try {
    const loaded = await api.getBaseline(version)
    if (unmounted || !detailGuard.isCurrent(token)) return
    detail.value = loaded
  } catch (err) {
    if (unmounted || !detailGuard.isCurrent(token)) return
    detailError.value = err instanceof Error ? err.message : '加载版本失败'
  } finally {
    if (!unmounted && detailGuard.isCurrent(token)) detailLoading.value = false
  }
}

function showVersion(version: number) {
  void router.push({ query: { ...route.query, version: String(version) } })
}

function closeDetail() {
  const rest = { ...route.query }
  delete rest.version
  void router.push({ query: rest })
}

function consumeNewQuery(): string | null {
  const raw = route.query.new
  if (raw === undefined) return null
  const pathogen = (Array.isArray(raw) ? raw[0] : raw) || ''
  const rest = { ...route.query }
  delete rest.new
  void router.replace({ query: rest })
  return pathogen
}

function openBuildDrawer(pathogen = '') {
  if (!canBuild.value) {
    toast.err('当前账号无权提交 curate 任务')
    return
  }
  openTaskDrawer({
    taskType: 'curate',
    scope: pathogen ? { pathogen } : {},
    onCreated: (id) => {
      if (unmounted) return
      noticeTaskId.value = id
      notice.value = '已提交 curate 任务；签批通过后会作为新版本出现在这里。'
      toast.ok(`curate 任务已提交：${shortId(id)}`)
      void load(true)
    },
  })
}

watch(selectedVersion, (value) => void loadDetail(value))

publishPageContext(() => {
  const pathogens = new Set<string>()
  for (const item of list.value?.items ?? []) {
    if (item.scope.pathogen) pathogens.add(item.scope.pathogen)
  }
  for (const row of detail.value?.view.strains ?? []) {
    if (row.species) pathogens.add(row.species)
  }
  return {
    route: route.fullPath,
    entity_type: 'baseline',
    entity_id:
      selectedVersion.value !== null
        ? `v${selectedVersion.value}`
        : latest.value
          ? `v${latest.value.version}`
          : '',
    title: '特征库',
    filters: selectedVersion.value !== null ? { version: selectedVersion.value } : undefined,
    summary: {
      selected_version: selectedVersion.value,
      latest_version: latest.value?.version ?? null,
      release_count: list.value?.items.length ?? 0,
      pathogen_count: pathogens.size,
      pending_curate_count: pending.value.length,
      awaiting_approval_count: pendingApproval.value.length,
    },
    data_class: 'D1',
  }
})

onMounted(() => {
  void load()
  void loadDetail(selectedVersion.value)
  const deepLink = consumeNewQuery()
  if (deepLink !== null) openBuildDrawer(deepLink)
})

onBeforeUnmount(() => {
  unmounted = true
  listGuard.invalidate()
  detailGuard.invalidate()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="layers" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">特征库</h1>
        <p class="pagehead__sub">
          本地流行特征库的发布版本
          <span
            class="muted"
            title="ADR-19：本辖区菌株流行病学特征的版本化集合——纳入菌株的分型/耐药/毒力、cgMLST 最近邻判定、时间/地区/来源。不是分析用参考库；D4 个人信息在构建时剥离。每个版本由 curate 任务生成候选，经发布门与人工签名后写入，已发布版本不可修改。"
          >
            <Icon name="info" :size="13" />
          </span>
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="refreshing" @click="load(true)">
          <span v-if="refreshing" class="spinner" />
          <Icon v-else name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="canBuild"
          class="btn btn--primary"
          type="button"
          title="在当前页打开提交抽屉：选范围 → 预览候选 → 提交 curate 任务（签批后发布为新版本）"
          @click="openBuildDrawer()"
        >
          <Icon name="plus" :size="14" />
          构建新版本
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="notice" class="card card--pad info-callout inline-actions" style="margin-bottom: 16px" role="status">
      <Icon name="check-circle" :size="15" />
      <span>{{ notice }}</span>
      <RouterLink v-if="noticeTaskId" class="link-cell mono" :to="`/tasks/${noticeTaskId}`">
        {{ shortId(noticeTaskId) }}
      </RouterLink>
    </div>

    <div v-if="loading" class="card card--pad"><div class="skeleton" style="height: 160px" /></div>

    <template v-else>
      <div class="kpi-grid">
        <div class="kpi">
          <div class="kpi__label"><Icon name="layers" :size="14" /> 当前版本</div>
          <div class="kpi__value">{{ latest ? `v${latest.version}` : '—' }}</div>
          <div class="kpi__foot">
            <template v-if="latest">{{ fmtTime(latest.created_at) }} · {{ latest.created_by }}</template>
            <template v-else>尚未发布</template>
          </div>
        </div>
        <div class="kpi kpi--ok">
          <div class="kpi__label"><Icon name="check" :size="14" /> 已发布版本</div>
          <div class="kpi__value">{{ list?.items.length ?? 0 }}</div>
          <div class="kpi__foot">已发布版本不可修改</div>
        </div>
        <div class="kpi">
          <div class="kpi__label"><Icon name="circle-dot" :size="14" /> 当前纳入菌株</div>
          <div class="kpi__value">{{ latest?.n_strains ?? '—' }}</div>
          <div class="kpi__foot">
            <template v-if="latest">构建时排除 {{ latest.n_excluded }} 个数据集</template>
            <template v-else>—</template>
          </div>
        </div>
        <div class="kpi" :class="{ 'kpi--alert kpi--await': pendingApproval.length }">
          <div class="kpi__label"><Icon name="clock" :size="14" /> 待签批候选</div>
          <div class="kpi__value">{{ pendingApproval.length }}</div>
          <div class="kpi__foot">
            <template v-if="pendingRunning.length && pendingOther.length">
              另有 {{ pendingRunning.length }} 个构建中、{{ pendingOther.length }} 个已暂停
            </template>
            <template v-else-if="pendingRunning.length">另有 {{ pendingRunning.length }} 个构建中</template>
            <template v-else-if="pendingOther.length">另有 {{ pendingOther.length }} 个已暂停</template>
            <template v-else>{{ canApprove ? '无待办' : '签批需 task.approve' }}</template>
          </div>
        </div>
      </div>

      <!-- 版本详情 -->
      <section v-if="selectedVersion !== null" class="card" style="margin-bottom: 20px" data-testid="baseline-detail">
        <div v-if="detailLoading" class="card__body"><div class="skeleton" style="height: 160px" /></div>
        <div v-else-if="detailError" class="card__body"><div class="form-error" role="alert">{{ detailError }}</div></div>
        <template v-else-if="detail">
          <div class="card__head baseline-detail__head">
            <h2 class="card__title">
              <Icon name="layers" :size="16" />
              v{{ detail.release.version }}
              <span v-if="latest && detail.release.version === latest.version" class="badge badge--succeeded">当前</span>
              <span v-if="detail.release.parent_version !== null" class="badge badge--superseded">替代 v{{ detail.release.parent_version }}</span>
            </h2>
            <div class="baseline-detail__meta">
              <span class="card__hint mono" :title="`发布时间 ${detail.release.created_at}`">
                {{ fmtTime(detail.release.created_at) }} · {{ detail.release.created_by }} ·
                范围 {{ scopeText(detail.release.scope) }}
                <template v-if="detail.release.source_task_id">
                  · 来源任务
                  <RouterLink class="link-cell" :to="`/tasks/${detail.release.source_task_id}`">
                    {{ shortId(detail.release.source_task_id) }}
                  </RouterLink>
                </template>
              </span>
              <button class="btn btn--ghost btn--sm" type="button" title="关闭版本详情" @click="closeDetail">
                <Icon name="x" :size="13" />
                关闭
              </button>
            </div>
          </div>
          <div class="card__body">
            <CurateCandidatePanel :view="detail.view" />
            <details v-if="statRows.length" class="baseline-stats">
              <summary class="card__hint">
                聚合统计快照（病原 × 年份 × 地区 × 来源，{{ statRows.length }} 格）
              </summary>
              <div class="table-wrap">
                <table class="table">
                  <thead>
                    <tr>
                      <th>病原</th>
                      <th>年份</th>
                      <th>地区</th>
                      <th>来源</th>
                      <th class="num">菌株数</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="row in statRows" :key="`${row.species}|${row.year}|${row.region}|${row.source}`">
                      <td>{{ row.species }}</td>
                      <td class="mono">{{ row.year }}</td>
                      <td>{{ row.region }}</td>
                      <td>{{ row.source }}</td>
                      <td class="num">{{ row.n }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </details>
          </div>
        </template>
      </section>

      <!-- 待签批 / 构建中 -->
      <section v-if="pending.length" class="card baseline-pending-card">
        <div class="card__head">
          <h2 class="card__title"><Icon name="clock" :size="16" /> 待签批与构建中的候选</h2>
          <span class="card__hint">签批通过后作为新版本进入下方历史</span>
        </div>
        <ul class="baseline-pending">
          <li v-for="task in orderedPending" :key="task.task_id" class="baseline-pending__row">
            <span class="badge" :class="`badge--${task.state}`">{{ pendingStateLabel(task.state) }}</span>
            <RouterLink class="link-cell mono" :to="`/tasks/${encodeURIComponent(task.task_id)}`">{{ shortId(task.task_id, 16) }}</RouterLink>
            <span class="mono muted">{{ fmtTime(task.created_at) }}</span>
            <span class="muted baseline-pending__msg" :title="task.message || ''">{{ task.message ? task.message.slice(0, 80) : '' }}</span>
            <RouterLink v-if="task.state === 'awaiting_approval' && canApprove" class="btn btn--ghost btn--sm" :to="`/tasks/${encodeURIComponent(task.task_id)}`" title="在任务详情页核对候选清单并签名">
              <Icon name="check" :size="13" />
              去签批
            </RouterLink>
          </li>
        </ul>
      </section>

      <!-- 发布历史 -->
      <section class="card">
        <div class="card__head">
          <h2 class="card__title"><Icon name="history" :size="16" /> 发布历史</h2>
          <span class="card__hint">{{ list?.items.length ?? 0 }} 个版本</span>
        </div>
        <div v-if="list?.items.length" class="table-wrap">
          <table class="table">
            <thead>
              <tr>
                <th>版本</th>
                <th>发布时间</th>
                <th>发布人</th>
                <th class="num">纳入菌株</th>
                <th class="num">排除</th>
                <th>范围</th>
                <th>父版本</th>
                <th>来源任务</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="item in list.items"
                :key="item.version"
                class="row-click"
                tabindex="0"
                @click="showVersion(item.version)"
                @keydown.enter="showVersion(item.version)"
              >
                <td data-label="版本">
                  <span class="mono">v{{ item.version }}</span>
                  <span v-if="latest && item.version === latest.version" class="badge badge--succeeded">当前</span>
                </td>
                <td data-label="发布时间"><span class="mono muted">{{ fmtTime(item.created_at) }}</span></td>
                <td data-label="发布人">{{ item.created_by }}</td>
                <td data-label="纳入菌株" class="num">{{ item.n_strains }}</td>
                <td data-label="排除" class="num">{{ item.n_excluded }}</td>
                <td data-label="范围" :title="scopeTitle(item.scope)">{{ scopeText(item.scope) }}</td>
                <td data-label="父版本" class="mono">{{ item.parent_version !== null ? `v${item.parent_version}` : '—' }}</td>
                <td data-label="来源任务">
                  <RouterLink v-if="item.source_task_id" class="link-cell mono" :to="`/tasks/${item.source_task_id}`" @click.stop>
                    {{ shortId(item.source_task_id) }}
                  </RouterLink>
                  <span v-else class="muted" title="直接经 CLI/库发布，无来源任务">—</span>
                </td>
                <td data-label="操作">
                  <button class="btn btn--ghost btn--sm" type="button" title="查看该版本的候选清单与聚合统计" @click.stop="showVersion(item.version)">
                    <Icon name="eye" :size="13" />
                    查看
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <EmptyState
          v-else
          title="尚未发布任何特征库版本"
          icon="layers"
          :hint="canBuild ? '构建新版本：选范围 → 预览候选 → 提交 curate 任务，签批后发布为 v1。' : '需要分析员/研究员/管理员提交 curate 任务并签批。'"
        >
          <button v-if="canBuild" class="btn btn--primary" type="button" @click="openBuildDrawer()">
            <Icon name="plus" :size="14" />
            构建新版本
          </button>
        </EmptyState>
      </section>
    </template>
  </div>
</template>

<style scoped>
.baseline-detail__head {
  flex-wrap: wrap;
}

.baseline-detail__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-left: auto;
}

.baseline-pending-card {
  margin-bottom: 20px;
  border-left: 3px solid var(--st-await-dot);
}

.baseline-pending {
  display: grid;
  margin: 0;
  padding: 0;
  list-style: none;
}

.baseline-pending__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  padding: 11px 22px;
  border-bottom: 1px solid var(--border-subtle);
  font-size: var(--fs-xs);
  transition: background-color var(--t-micro) var(--ease-out);
}

.baseline-pending__row:last-child {
  border-bottom: 0;
}

.baseline-pending__row:hover {
  background: var(--surface-hover);
}

.baseline-pending__msg {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono);
}

.baseline-stats {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
}

.baseline-stats > summary {
  margin-bottom: 10px;
  cursor: pointer;
}

.baseline-stats .table {
  font-size: var(--fs-xs);
}
</style>
