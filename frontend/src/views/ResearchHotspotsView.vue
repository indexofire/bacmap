<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import { api } from '../api'
import type { ResearchHotspot } from '../types'
import { fmtTime } from '../lib/format'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useToast } from '../composables/useToast'
import { useAuth } from '../composables/useAuth'

const toast = useToast()
const router = useRouter()
const loadGuard = useLatestRequest()
let unmounted = false
const LIST_LIMIT = 200
const rows = ref<ResearchHotspot[]>([])
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const showCreate = ref(false)
const form = ref({ title: '', question: '', tags: '' })
const searchQuery = ref('')
const unreadOnly = ref(false)
const filtersOpen = ref(false)
const { hasPermission } = useAuth()
const canManage = computed(() => hasPermission('research.hotspot_manage'))

const totalQueryers = computed(() =>
  rows.value.reduce((sum, row) => sum + (row.queryer_count || 0), 0),
)
const totalMatches = computed(() =>
  rows.value.reduce((sum, row) => sum + (row.match_count || 0), 0),
)
const totalUnread = computed(() =>
  rows.value.reduce((sum, row) => sum + (row.unread_count || 0), 0),
)
const unreadHotspotCount = computed(
  () => rows.value.filter((row) => (row.unread_count || 0) > 0).length,
)
const filteredRows = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return rows.value.filter((row) => {
    if (unreadOnly.value && !(row.unread_count > 0)) return false
    if (!q) return true
    const haystack = [row.title, row.question, row.hotspot_id, ...(row.tags ?? [])]
      .filter(Boolean)
      .join(' ')
      .toLowerCase()
    return haystack.includes(q)
  })
})

async function load() {
  const token = loadGuard.next()
  loading.value = true
  error.value = ''
  try {
    const items = await api.listResearchHotspots(LIST_LIMIT, false)
    if (unmounted || !loadGuard.isCurrent(token)) return
    rows.value = items
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载研究热点失败'
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) loading.value = false
  }
}

async function create() {
  if (busy.value || !canManage.value) return
  if (!form.value.title.trim()) return
  busy.value = true
  error.value = ''
  try {
    const hotspot = await api.createResearchHotspot({
      title: form.value.title.trim(),
      question: form.value.question.trim(),
      tags: form.value.tags
        .split(/[,，\s]+/)
        .map((tag) => tag.trim())
        .filter(Boolean),
    })
    if (unmounted) return
    toast.ok(`研究热点已创建：${hotspot.title}`)
    form.value = { title: '', question: '', tags: '' }
    showCreate.value = false
    await router.push(`/research/hotspots/${encodeURIComponent(hotspot.hotspot_id)}`)
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '创建研究热点失败'
  } finally {
    if (!unmounted) busy.value = false
  }
}

function open(event: Event, id: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(`/research/hotspots/${encodeURIComponent(id)}`)
}

onMounted(() => void load())
onBeforeUnmount(() => {
  unmounted = true
  loadGuard.invalidate()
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
        <span class="pagehead__overline"><Icon name="flame" :size="14" /> 工作台</span>
        <h1 class="pagehead__title">研究热点</h1>
        <p class="pagehead__sub">
          围绕一个持续关注的研究问题挂载多个查询器；新分析完成后自动重新匹配，命中数据追加到热点并提示研究者。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
        <button
          v-if="canManage"
          class="btn btn--primary"
          type="button"
          @click="showCreate = !showCreate"
        >
          <Icon name="plus" />
          新建热点
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="kpi-grid" aria-label="研究热点统计">
      <div class="kpi">
        <span class="kpi__label"><Icon name="flame" :size="14" />研究热点</span>
        <strong class="kpi__value">{{ rows.length >= LIST_LIMIT ? `${LIST_LIMIT}+` : rows.length }}</strong>
        <span class="kpi__foot">持续追踪问题</span>
      </div>
      <div class="kpi">
        <span class="kpi__label"><Icon name="search" :size="14" />查询器总数</span>
        <strong class="kpi__value">{{ totalQueryers }}</strong>
        <span class="kpi__foot">受控 DSL 规则</span>
      </div>
      <div class="kpi">
        <span class="kpi__label"><Icon name="activity" :size="14" />累计命中</span>
        <strong class="kpi__value">{{ totalMatches }}</strong>
        <span class="kpi__foot">跨运行去重记录</span>
      </div>
      <button
        type="button"
        class="kpi kpi--link kpi--await hotspot-kpi-btn"
        :class="{ 'kpi--alert': totalUnread > 0, 'is-active': unreadOnly }"
        :aria-pressed="unreadOnly"
        @click="unreadOnly = !unreadOnly"
      >
        <span class="kpi__label"><Icon name="clock" :size="14" />待阅未读</span>
        <strong class="kpi__value">{{ totalUnread }}</strong>
        <span class="kpi__foot">
          {{ unreadHotspotCount }} 个热点有更新
          <Icon name="arrow-right" :size="13" class="kpi__go" />
        </span>
      </button>
    </section>

    <section v-if="showCreate && canManage" class="card create-card" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="flame" /> 新建研究热点</h2>
        <span class="card__hint">持续匹配</span>
      </div>
      <div class="card__body form">
        <div class="form-grid">
          <div class="field">
            <label class="field__label" for="hotspot-title">标题</label>
            <input id="hotspot-title" v-model="form.title" class="input" placeholder="例如：碳青霉烯耐药新组合" />
          </div>
          <div class="field">
            <label class="field__label" for="hotspot-tags">标签（逗号分隔）</label>
            <input id="hotspot-tags" v-model="form.tags" class="input" placeholder="AMR, KPN, 2026" />
          </div>
          <div class="field field--wide">
            <label class="field__label" for="hotspot-question">研究问题</label>
            <textarea
              id="hotspot-question"
              v-model="form.question"
              class="textarea"
              rows="3"
              placeholder="例如：本地是否出现同时携带 blaNDM 与 blaKPC 的肺炎克雷伯菌？"
            />
          </div>
        </div>
        <div class="form__actions">
          <button class="btn btn--ghost" type="button" @click="showCreate = false"><Icon name="x" :size="14" />取消</button>
          <button class="btn btn--primary" type="button" :disabled="busy || !form.title.trim()" @click="create">
            <span v-if="busy" class="spinner" />
            <Icon v-else name="check" />
            创建
          </button>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="filters filters--toolbar">
        <label class="search-mini">
          <Icon name="search" />
          <input v-model="searchQuery" type="search" placeholder="搜索热点标题、问题或标签…" />
        </label>
        <button
          class="btn btn--ghost btn--sm filters__toggle"
          type="button"
          :aria-expanded="filtersOpen"
          @click="filtersOpen = !filtersOpen"
        >
          <Icon name="sliders" :size="13" />
          筛选
          <span v-if="unreadOnly" class="chip__count">1</span>
        </button>
        <div class="filters__group filters__scroll" :class="{ 'is-open': filtersOpen }">
          <button
            type="button"
            class="chip"
            :class="{ 'is-active': !unreadOnly }"
            @click="unreadOnly = false; filtersOpen = false"
          >
            全部
            <span class="chip__count">{{ rows.length }}</span>
          </button>
          <button
            type="button"
            class="chip"
            :class="{ 'is-active': unreadOnly }"
            @click="unreadOnly = true; filtersOpen = false"
          >
            仅看未读
            <span class="chip__count">{{ unreadHotspotCount }}</span>
          </button>
        </div>
        <span class="filter-spacer" />
        <span class="card__hint filters__count">共 {{ filteredRows.length }} 项</span>
      </div>

      <p v-if="!loading && rows.length >= LIST_LIMIT" class="card__hint" style="padding: 10px 18px 0; margin: 0">
        仅显示最近 {{ LIST_LIMIT }} 条研究热点（服务端列表上限）。
      </p>
      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>
      <div v-else-if="filteredRows.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>热点</th>
              <th>研究问题</th>
              <th class="num">查询器</th>
              <th class="num">命中</th>
              <th class="num">未读</th>
              <th>更新时间</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in filteredRows"
              :key="row.hotspot_id"
              class="row-click"
              tabindex="0"
              @click="open($event, row.hotspot_id)"
              @keydown.enter="open($event, row.hotspot_id)"
            >
              <td data-label="热点">
                <RouterLink class="link-cell" :to="`/research/hotspots/${row.hotspot_id}`">
                  <strong>{{ row.title }}</strong>
                </RouterLink>
                <div class="muted"><LongId :value="row.hotspot_id" :head="10" :tail="4" :copy="false" /></div>
                <span v-for="tag in row.tags" :key="tag" class="tag">{{ tag }}</span>
              </td>
              <td data-label="研究问题" class="research-wrap">{{ row.question || '—' }}</td>
              <td data-label="查询器" class="num">{{ row.queryer_count }}</td>
              <td data-label="命中" class="num">{{ row.match_count }}</td>
              <td data-label="未读" class="num">
                <span v-if="row.unread_count" class="nav-link__count nav-link__count--alert">{{ row.unread_count }}</span>
                <span v-else class="muted">—</span>
              </td>
              <td data-label="更新时间"><span class="mono muted">{{ fmtTime(row.updated_at) }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState
        v-else-if="rows.length"
        title="没有匹配的研究热点"
        hint="尝试清空搜索关键词或切换到「全部」查看所有热点。"
        icon="search"
      />
      <EmptyState
        v-else
        title="还没有研究热点"
        hint="点右上角「新建热点」，写下持续关注的问题，再为它添加查询器。"
        icon="flask-conical"
      />
    </section>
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

.hotspot-kpi-btn {
  width: 100%;
  text-align: left;
  font: inherit;
}

.hotspot-kpi-btn.is-active {
  background: var(--surface);
  box-shadow: inset 0 -2px 0 var(--accent);
}

.create-card {
  border-top: 2px solid var(--accent);
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
}

.field--wide {
  grid-column: 1 / -1;
}

.research-wrap {
  max-width: 46ch;
  overflow-wrap: anywhere;
  white-space: normal;
}

.tag {
  display: inline-block;
  margin: 4px 4px 0 0;
  padding: 1px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-inset);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
}
</style>
