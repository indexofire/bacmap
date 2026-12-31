<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import { ApiError, api } from '../api'
import type { ResearchReference } from '../types'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useToast } from '../composables/useToast'

const toast = useToast()
const { hasPermission } = useAuth()
const canWrite = computed(() => hasPermission('research.write'))
const loadGuard = useLatestRequest()
let unmounted = false
const LIST_LIMIT = 200
const rows = ref<ResearchReference[]>([])
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const query = ref('')
const filtersOpen = ref(false)
const showAdd = ref(false)
const showImport = ref(false)
const importFormat = ref<'auto' | 'bibtex' | 'ris'>('auto')
const importText = ref('')
const lookupDoi = ref('')
const lookupPmid = ref('')
const lookupBusy = ref(false)
const lookupError = ref('')
const lookupAvailable = ref(false)
const lookupChecked = ref(false)
const importResult = ref<{
  parsed: number
  imported: number
  deduplicated: number
  errors: string[]
} | null>(null)
const form = ref({
  title: '',
  doi: '',
  pmid: '',
  authors: '',
  journal: '',
  year: null as number | null,
  url: '',
})

const exportLinks = computed(() => [
  { label: 'BibTeX', href: api.researchReferenceExportUrl({ q: query.value, format: 'bibtex' }) },
  { label: 'RIS', href: api.researchReferenceExportUrl({ q: query.value, format: 'ris' }) },
  { label: 'Markdown', href: api.researchReferenceExportUrl({ q: query.value, format: 'markdown' }) },
])
const doiCount = computed(() => rows.value.filter((row) => Boolean(row.doi)).length)
const pmidCount = computed(() => rows.value.filter((row) => Boolean(row.pmid)).length)

async function load() {
  const token = loadGuard.next()
  loading.value = true
  error.value = ''
  try {
    const items = await api.listResearchReferences(query.value.trim(), LIST_LIMIT)
    if (unmounted || !loadGuard.isCurrent(token)) return
    rows.value = items
  } catch (err) {
    if (unmounted || !loadGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载文献库失败'
  } finally {
    if (!unmounted && loadGuard.isCurrent(token)) loading.value = false
  }
}

async function addReference() {
  if (busy.value || !canWrite.value) return
  if (!form.value.title.trim()) return
  busy.value = true
  error.value = ''
  try {
    const result = await api.createResearchReference({
      title: form.value.title.trim(),
      doi: form.value.doi.trim(),
      pmid: form.value.pmid.trim(),
      authors: form.value.authors.trim(),
      journal: form.value.journal.trim(),
      year:
        typeof form.value.year === 'number' && Number.isFinite(form.value.year)
          ? Math.trunc(form.value.year)
          : null,
      url: form.value.url.trim(),
    })
    if (unmounted) return
    toast.ok(
      result.deduplicated
        ? `文献已存在，复用：${result.reference_id}`
        : `文献已登记：${result.reference_id}`,
    )
    form.value = {
      title: '',
      doi: '',
      pmid: '',
      authors: '',
      journal: '',
      year: null,
      url: '',
    }
    showAdd.value = false
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '登记文献失败'
  } finally {
    if (!unmounted) busy.value = false
  }
}

async function probeLookupAvailability() {
  try {
    const cap = await api.capabilities()
    if (unmounted) return
    if (typeof cap.literature_online === 'boolean') {
      lookupAvailable.value = cap.literature_online
      return
    }
    if (
      cap.features.includes('literature.online') ||
      cap.features.includes('literature_online')
    ) {
      lookupAvailable.value = true
      return
    }
    // 旧服务端未暴露能力位：空标识符探测不会出网；禁用返回 403，启用时
    // 后端在参数校验阶段返回 400（doi or pmid is required）。
    try {
      await api.lookupResearchReference({})
      if (!unmounted) lookupAvailable.value = true
    } catch (err) {
      if (!unmounted) lookupAvailable.value = err instanceof ApiError && err.status === 400
    }
  } catch {
    if (!unmounted) lookupAvailable.value = false
  } finally {
    if (!unmounted) lookupChecked.value = true
  }
}

async function lookupReference() {
  if (lookupBusy.value || !canWrite.value) return
  if (!lookupAvailable.value) {
    lookupError.value = '在线查询当前已关闭；需在服务端设置 BACMAP_LITERATURE_ONLINE=1 并重启。'
    return
  }
  if (!lookupDoi.value.trim() && !lookupPmid.value.trim()) {
    lookupError.value = '请输入 DOI 或 PMID'
    return
  }
  lookupBusy.value = true
  lookupError.value = ''
  try {
    const result = await api.lookupResearchReference({
      doi: lookupDoi.value.trim(),
      pmid: lookupPmid.value.trim(),
    })
    if (unmounted) return
    toast.ok(
      result.deduplicated
        ? `文献已存在，复用：${result.reference_id}`
        : `文献已导入：${result.reference_id}`,
    )
    lookupDoi.value = ''
    lookupPmid.value = ''
    await load()
  } catch (err) {
    if (!unmounted) lookupError.value = err instanceof Error ? err.message : '在线查询失败'
  } finally {
    if (!unmounted) lookupBusy.value = false
  }
}

async function importReferences() {
  if (busy.value || !canWrite.value) return
  if (!importText.value.trim()) return
  busy.value = true
  error.value = ''
  importResult.value = null
  try {
    const result = await api.importResearchReferences({
      text: importText.value,
      format: importFormat.value,
    })
    if (unmounted) return
    importResult.value = result
    toast.ok(`解析 ${result.parsed} 条，导入 ${result.imported} 条（去重 ${result.deduplicated}）`)
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '导入文献失败'
  } finally {
    if (!unmounted) busy.value = false
  }
}

onMounted(() => {
  void load()
  void probeLookupAvailability()
})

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
        <span class="pagehead__overline"><Icon name="book-open" :size="14" /> 工作台</span>
        <h1 class="pagehead__title">文献库</h1>
        <p class="pagehead__sub">
          本地登记/导入文献元数据，供 Claim 引用与投稿包导出；不联网抓取全文。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" /> 刷新
        </button>
        <button v-if="canWrite" class="btn btn--ghost" type="button" @click="showImport = !showImport">
          <Icon name="upload" /> 批量导入
        </button>
        <button v-if="canWrite" class="btn btn--primary" type="button" @click="showAdd = !showAdd">
          <Icon name="plus" /> 登记文献
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>

    <section class="kpi-grid" aria-label="文献库统计">
      <div class="kpi">
        <span class="kpi__label"><Icon name="book-open" :size="14" />已加载文献</span>
        <strong class="kpi__value">{{ rows.length >= LIST_LIMIT ? `${LIST_LIMIT}+` : rows.length }}</strong>
        <span class="kpi__foot">本地元数据索引</span>
      </div>
      <div class="kpi">
        <span class="kpi__label"><Icon name="link" :size="14" />含 DOI</span>
        <strong class="kpi__value">{{ doiCount }}</strong>
        <span class="kpi__foot">可跨平台去重</span>
      </div>
      <div class="kpi">
        <span class="kpi__label"><Icon name="file-text" :size="14" />含 PMID</span>
        <strong class="kpi__value">{{ pmidCount }}</strong>
        <span class="kpi__foot">PubMed 标识</span>
      </div>
      <div class="kpi" :class="lookupAvailable ? 'kpi--ok' : ''">
        <span class="kpi__label"><Icon name="search" :size="14" />在线查询</span>
        <strong class="kpi__value ref-kpi-status">
          {{ lookupChecked ? (lookupAvailable ? '已启用' : '仅离线') : '检测中' }}
        </strong>
        <span class="kpi__foot">BACMAP_LITERATURE_ONLINE</span>
      </div>
    </section>

    <section v-if="showAdd && canWrite" class="card form-card--accent" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="book-open" /> 登记文献</h2>
        <span class="card__hint">手工条目</span>
      </div>
      <div class="card__body form">
        <div class="form-grid">
          <div class="field field--wide">
            <label class="field__label" for="ref-title">标题</label>
            <input id="ref-title" v-model="form.title" class="input" />
          </div>
          <div class="field">
            <label class="field__label" for="ref-authors">作者</label>
            <input id="ref-authors" v-model="form.authors" class="input" placeholder="Zhang et al." />
          </div>
          <div class="field">
            <label class="field__label" for="ref-journal">期刊</label>
            <input id="ref-journal" v-model="form.journal" class="input" />
          </div>
          <div class="field">
            <label class="field__label" for="ref-year">年份</label>
            <input id="ref-year" v-model.number="form.year" class="input" type="number" min="0" max="3000" />
          </div>
          <div class="field">
            <label class="field__label" for="ref-doi">DOI</label>
            <input id="ref-doi" v-model="form.doi" class="input" />
          </div>
          <div class="field">
            <label class="field__label" for="ref-pmid">PMID</label>
            <input id="ref-pmid" v-model="form.pmid" class="input" />
          </div>
          <div class="field field--wide">
            <label class="field__label" for="ref-url">URL</label>
            <input id="ref-url" v-model="form.url" class="input" />
          </div>
        </div>
        <div class="form__actions">
          <button class="btn btn--ghost" type="button" @click="showAdd = false"><Icon name="x" :size="14" />取消</button>
          <button class="btn btn--primary" type="button" :disabled="busy || !form.title.trim()" @click="addReference">
            <span v-if="busy" class="spinner" />
            <Icon v-else name="check" />
            保存
          </button>
        </div>
      </div>
    </section>

    <section v-if="showImport && canWrite" class="card form-card--accent" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="upload" /> 批量导入 BibTeX / RIS</h2>
        <span class="card__hint">按 DOI/PMID 自动去重</span>
      </div>
      <div class="card__body form">
        <p class="muted">粘贴 BibTeX 或 RIS 文本；按 DOI/PMID 自动去重，缺少标题的条目会列入错误。</p>
        <div class="field" style="max-width: 220px">
          <label class="field__label" for="ref-import-format">格式</label>
          <select id="ref-import-format" v-model="importFormat" class="select">
            <option value="auto">auto</option>
            <option value="bibtex">bibtex</option>
            <option value="ris">ris</option>
          </select>
        </div>
        <div class="field">
          <label class="field__label" for="ref-import-text">文献文本</label>
          <textarea id="ref-import-text" v-model="importText" class="textarea textarea--mono" rows="10" spellcheck="false" />
        </div>
        <div class="form__actions">
          <button class="btn btn--ghost" type="button" @click="showImport = false"><Icon name="x" :size="14" />取消</button>
          <button class="btn btn--primary" type="button" :disabled="busy || !importText.trim()" @click="importReferences">
            <span v-if="busy" class="spinner" />
            <Icon v-else name="upload" />
            导入
          </button>
        </div>
        <div v-if="importResult" class="preview">
          <p>
            解析 <strong>{{ importResult.parsed }}</strong> 条，导入
            <strong>{{ importResult.imported }}</strong> 条，去重
            <strong>{{ importResult.deduplicated }}</strong> 条。
          </p>
          <p v-for="item in importResult.errors" :key="item" class="form-warning">{{ item }}</p>
        </div>
      </div>
    </section>

    <section v-if="canWrite" class="card" style="margin-bottom: 20px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="search" /> 在线查询 DOI/PMID</h2>
        <span class="card__hint">默认关闭；需 BACMAP_LITERATURE_ONLINE=1</span>
      </div>
      <div class="card__body form">
        <p class="muted">
          只向 Crossref/PubMed/Europe PMC 发送 DOI 或 PMID 标识符，不发送本地菌株、样本或化验数据。
        </p>
        <p v-if="lookupChecked && !lookupAvailable" class="card__hint" role="status">
          在线查询当前已关闭（服务端未启用 BACMAP_LITERATURE_ONLINE=1）；表单已禁用，可继续使用手工登记或批量导入。
        </p>
        <p v-else-if="!lookupChecked" class="card__hint" role="status">正在检查在线查询是否可用…</p>
        <div v-if="lookupError" class="form-error">{{ lookupError }}</div>
        <div class="form-grid">
          <div class="field">
            <label class="field__label" for="lookup-doi">DOI</label>
            <input
              id="lookup-doi"
              v-model="lookupDoi"
              class="input"
              placeholder="10.1000/..."
              :disabled="!lookupAvailable || lookupBusy"
            />
          </div>
          <div class="field">
            <label class="field__label" for="lookup-pmid">PMID</label>
            <input
              id="lookup-pmid"
              v-model="lookupPmid"
              class="input"
              placeholder="12345678"
              :disabled="!lookupAvailable || lookupBusy"
            />
          </div>
        </div>
        <div class="form__actions">
          <button
            class="btn btn--primary"
            type="button"
            :disabled="lookupBusy || !lookupAvailable || (!lookupDoi.trim() && !lookupPmid.trim())"
            @click="lookupReference"
          >
            <span v-if="lookupBusy" class="spinner" />
            <Icon v-else name="search" />
            查询并导入
          </button>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="card__head">
        <h2 class="card__title"><Icon name="book-open" /> 文献列表</h2>
        <span class="card__hint">{{ rows.length }}{{ rows.length >= LIST_LIMIT ? '+' : '' }} 条</span>
      </div>
      <div class="filters filters--toolbar">
        <label class="search-mini">
          <Icon name="search" />
          <input
            v-model="query"
            type="search"
            placeholder="标题/作者/DOI/PMID"
            @keyup.enter="load"
          />
        </label>
        <button class="btn btn--ghost btn--sm" type="button" :disabled="loading" @click="load">
          <Icon name="search" :size="14" />搜索
        </button>
        <button
          class="btn btn--ghost btn--sm filters__toggle"
          type="button"
          :aria-expanded="filtersOpen"
          @click="filtersOpen = !filtersOpen"
        >
          <Icon name="download" :size="13" />
          导出
        </button>
        <div class="filters__group filters__scroll" :class="{ 'is-open': filtersOpen }">
          <a
            v-for="link in exportLinks"
            :key="link.label"
            class="btn btn--ghost btn--sm"
            :href="link.href"
            target="_blank"
            rel="noopener"
          >
            <Icon name="download" /> {{ link.label }}
          </a>
        </div>
        <span class="filter-spacer" />
        <span class="card__hint filters__count">共 {{ rows.length }}{{ rows.length >= LIST_LIMIT ? '+' : '' }} 条</span>
      </div>
      <p v-if="!loading && rows.length >= LIST_LIMIT" class="card__hint" style="padding: 10px 18px 0; margin: 0">
        仅显示最近 {{ LIST_LIMIT }} 条文献（服务端文献列表上限，无总数）；可使用上方搜索限定标题/作者/DOI/PMID。
      </p>
      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 180px" /></div>
      <div v-else-if="rows.length" class="table-wrap">
        <table class="table">
          <thead><tr><th>标题</th><th>作者/期刊</th><th class="num">年份</th><th>DOI/PMID</th><th>来源</th></tr></thead>
          <tbody>
            <tr v-for="row in rows" :key="row.reference_id">
              <td data-label="标题" class="research-wrap">
                <strong>{{ row.title }}</strong>
                <div class="muted mono text-2xs">{{ row.reference_id }}</div>
              </td>
              <td data-label="作者/期刊" class="research-wrap">
                {{ row.authors || '—' }}
                <div class="muted">{{ row.journal || '—' }}</div>
              </td>
              <td data-label="年份" class="num">{{ row.year ?? '—' }}</td>
              <td data-label="DOI/PMID" class="mono break">{{ row.doi || row.pmid || '—' }}</td>
              <td data-label="来源"><code>{{ row.source }}</code></td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else title="文献库为空" hint="登记一条文献，或批量导入 BibTeX/RIS。" icon="file-text" />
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

.ref-kpi-status {
  font-size: clamp(22px, 2.2vw, 28px);
}

.form-card--accent {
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

.break {
  overflow-wrap: anywhere;
}

.research-wrap {
  max-width: 46ch;
  overflow-wrap: anywhere;
  white-space: normal;
}

.preview {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface-inset);
}

.form-warning {
  margin-top: 6px;
  color: var(--st-await-text);
  font-size: var(--fs-xs);
}
</style>
