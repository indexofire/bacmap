<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import SpeciesName from '../components/SpeciesName.vue'
import { api } from '../api'
import type { SpeciesSummary } from '../types'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'

const breadcrumbs = useBreadcrumbs()
const items = ref<SpeciesSummary[]>([])
const loading = ref(true)
const error = ref('')
const query = ref('')
const indexed = ref(false)

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  const rows = q
    ? items.value.filter((item) => item.species.toLowerCase().includes(q))
    : items.value
  return [...rows].sort(
    (a, b) => b.n_isolates - a.n_isolates || a.species.localeCompare(b.species),
  )
})

function formatDate(value: string): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value.slice(0, 10) : date.toLocaleDateString('zh-CN')
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const data = await api.speciesSummary()
    items.value = data.items
    indexed.value = data.indexed
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载物种失败'
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  breadcrumbs.set([{ label: '菌株' }])
  void load()
})
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <div class="pagehead__overline"><span class="pagehead__icon"><Icon name="circle-dot" :size="14" /></span>证据链</div>
        <h1 class="pagehead__title">菌株</h1>
        <p class="pagehead__sub">
          按物种分组的菌株视图；点击物种卡片进入该物种的菌株列表。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="!loading && !indexed" class="card card--pad info-callout" style="margin-bottom: 16px">
      <p class="card__hint">
        结果索引尚未回填。请在本机执行
        <code>bacmap results reindex</code>，之后物种与菌株列表将走 SQL 索引。
      </p>
    </div>

    <section class="card">
      <div class="filters filters--toolbar">
        <label class="search-mini">
          <Icon name="search" />
          <input v-model="query" type="search" placeholder="搜索物种名…" />
        </label>
        <span class="filters__spacer" />
        <span class="card__hint">{{ filtered.length }} 个物种</span>
      </div>

      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>

      <div v-else-if="filtered.length" class="species-grid">
        <RouterLink
          v-for="row in filtered"
          :key="row.species"
          class="species-card"
          :to="`/isolates/species/${encodeURIComponent(row.species)}`"
        >
          <div class="species-card__head">
            <SpeciesName :value="row.species" fallback="Unknown" class="species-card__name" />
            <Icon name="chevron-right" :size="14" class="species-card__chevron" />
          </div>
          <div class="species-card__stats">
            <span class="species-card__stat">
              <strong>{{ row.n_isolates }}</strong>
              <span>菌株</span>
            </span>
            <span class="species-card__stat">
              <strong>{{ row.n_specimens }}</strong>
              <span>样本</span>
            </span>
            <span class="species-card__stat">
              <strong>{{ row.n_samples }}</strong>
              <span>测序数据</span>
            </span>
          </div>
          <div class="species-card__foot">
            <span>最近分析 {{ formatDate(row.last_analysis) }}</span>
            <span>指标 {{ row.n_with_metrics }}/{{ row.n_samples }}</span>
          </div>
        </RouterLink>
      </div>

      <EmptyState
        v-else-if="!items.length"
        title="还没有物种数据"
        hint="完成分析并写入索引后，物种会出现在这里。"
        icon="chart"
      />
      <EmptyState v-else title="没有匹配的物种" hint="调整关键词或筛选条件。" icon="search" />
    </section>
  </div>
</template>

<style scoped>
.species-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: var(--sp-3);
  padding: var(--sp-5);
}

.species-card {
  display: grid;
  gap: 12px;
  padding: 16px 18px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--surface);
  color: inherit;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}

.species-card:hover {
  border-color: var(--accent-line);
  background: var(--surface-hover);
}

.species-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}

.species-card__name {
  overflow: hidden;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: var(--fs-md);
  font-weight: 500;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.species-card__chevron {
  color: var(--text-4);
  transition:
    color var(--t-micro) var(--ease-out),
    transform var(--t-micro) var(--ease-out);
}

.species-card:hover .species-card__chevron {
  color: var(--accent);
  transform: translateX(2px);
}

.species-card__stats {
  display: flex;
  gap: 20px;
}

.species-card__stat {
  display: grid;
  gap: 2px;
}

.species-card__stat strong {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 480;
  font-variant-numeric: tabular-nums lining-nums;
  line-height: 1.05;
}

.species-card__stat span {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  letter-spacing: 0.04em;
}

.species-card__foot {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 4px 10px;
  padding-top: 10px;
  border-top: 1px solid var(--border-subtle);
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
}
</style>
