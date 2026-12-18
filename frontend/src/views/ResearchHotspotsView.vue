<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import LongId from '../components/LongId.vue'
import { api } from '../api'
import type { ResearchHotspot } from '../types'
import { fmtTime } from '../lib/format'
import { useToast } from '../composables/useToast'
import { useAuth } from '../composables/useAuth'

const toast = useToast()
const router = useRouter()
const LIST_LIMIT = 200
const rows = ref<ResearchHotspot[]>([])
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const showCreate = ref(false)
const form = ref({ title: '', question: '', tags: '' })
const { hasPermission } = useAuth()
const canManage = computed(() => hasPermission('research.hotspot_manage'))

async function load() {
  loading.value = true
  error.value = ''
  try {
    rows.value = await api.listResearchHotspots(LIST_LIMIT, false)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载研究热点失败'
  } finally {
    loading.value = false
  }
}

async function create() {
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
    toast.ok(`研究热点已创建：${hotspot.title}`)
    form.value = { title: '', question: '', tags: '' }
    showCreate.value = false
    await router.push(`/research/hotspots/${hotspot.hotspot_id}`)
  } catch (err) {
    error.value = err instanceof Error ? err.message : '创建研究热点失败'
  } finally {
    busy.value = false
  }
}

function open(event: Event, id: string) {
  const target = event.target
  if (target instanceof Element && target.closest('a,button')) return
  void router.push(`/research/hotspots/${id}`)
}

onMounted(() => void load())
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <span class="pagehead__icon"><Icon name="flame" :size="25" /></span>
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

    <section v-if="showCreate && canManage" class="card" style="margin-bottom: 16px">
      <div class="card__body">
        <h2 class="card__title"><Icon name="flame" /> 新建研究热点</h2>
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
              class="input"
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
      <p v-if="!loading && rows.length >= LIST_LIMIT" class="card__hint" style="padding: 10px 16px 0; margin: 0">
        仅显示最近 {{ LIST_LIMIT }} 条研究热点（服务端列表上限）。
      </p>
      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>
      <div v-else-if="rows.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <th>热点</th>
              <th>研究问题</th>
              <th>查询器</th>
              <th>命中</th>
              <th>未读</th>
              <th>更新时间</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in rows"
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
              <td data-label="查询器"><span class="mono">{{ row.queryer_count }}</span></td>
              <td data-label="命中"><span class="mono">{{ row.match_count }}</span></td>
              <td data-label="未读">
                <span v-if="row.unread_count" class="nav-link__count nav-link__count--alert">{{ row.unread_count }}</span>
                <span v-else class="muted">—</span>
              </td>
              <td data-label="更新时间"><span class="mono muted">{{ fmtTime(row.updated_at) }}</span></td>
            </tr>
          </tbody>
        </table>
      </div>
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
.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
}
.field--wide {
  grid-column: 1 / -1;
}
.tag {
  display: inline-block;
  margin: 4px 4px 0 0;
  padding: 1px 7px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
}
</style>
