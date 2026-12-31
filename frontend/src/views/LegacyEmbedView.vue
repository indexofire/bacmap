<script setup lang="ts">
import { computed, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import { appUrl, shortId } from '../lib/format'
import { useTheme } from '../composables/useTheme'
import { useBreadcrumbs, type Crumb } from '../composables/useBreadcrumbs'

/**
 * 旧版 Jinja 工具页的控制台内嵌载体（v1.10.20）。
 *
 * 研究工作台的表单型工具（系统发育 / Logistic / 打包 / 完整工作台）仍是
 * 服务端渲染页（base.html 无 JS，表单 POST + 303 重定向闭环）。此视图把它们
 * 装进控制台外壳：保留侧边栏与主题，用沙箱 iframe 承载（allow-scripts
 * 允许页面自身脚本与主题切换、allow-forms / allow-downloads 支撑表单与导出；
 * allow-same-origin 为同源页面所需）。route.meta 声明标题与
 * 旧路径；:param 占位符用路由参数插值（URI 编码防路径注入）。
 */
const route = useRoute()
const { resolved: resolvedTheme } = useTheme()
const breadcrumbs = useBreadcrumbs()

const title = computed(() => (route.meta.title as string) ?? '')
const hint = computed(() => (route.meta.hint as string) ?? '')

const frameSrc = computed(() => {
  let path = (route.meta.legacyPath as string) ?? ''
  if (!path) return ''
  for (const [key, value] of Object.entries(route.params)) {
    const raw = Array.isArray(value) ? value[0] : value
    path = path.replaceAll(`:${key}`, encodeURIComponent(raw))
  }
  return appUrl(path)
})

function setCrumbs() {
  const crumbs: Crumb[] = [{ label: '研究', to: '/research' }]
  const studyId = String(route.params.id ?? '')
  if (studyId) {
    crumbs.push({
      label: shortId(studyId, 18),
      to: `/research/studies/${encodeURIComponent(studyId)}`,
    })
  }
  crumbs.push({ label: title.value })
  breadcrumbs.set(crumbs)
}

onMounted(setCrumbs)
watch(title, setCrumbs)
</script>

<template>
  <div>
    <header class="pagehead">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="file-text" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title">{{ title || '研究工具' }}</h1>
        <p v-if="hint" class="pagehead__sub">{{ hint }}</p>
      </div>
      <div class="pagehead__actions">
        <a v-if="frameSrc" class="btn btn--ghost btn--sm" :href="frameSrc" target="_blank" rel="noopener">
          <Icon name="external-link" :size="13" />
          独立窗口
        </a>
      </div>
    </header>

    <section class="embed-card">
      <div v-if="frameSrc" class="embed-bar">
        <span class="embed-bar__status">
          <span class="embed-bar__dot" aria-hidden="true" />
          服务端研究工具 · 同源沙箱
        </span>
        <span class="embed-bar__url mono">{{ frameSrc }}</span>
      </div>

      <iframe
        v-if="frameSrc"
        :key="resolvedTheme"
        class="embed-frame"
        :src="frameSrc"
        :title="title"
        sandbox="allow-scripts allow-forms allow-same-origin allow-downloads"
      />

      <EmptyState
        v-else
        title="未找到嵌入路径"
        hint="当前路由未声明对应的服务端工具地址，请返回研究工作台重新打开。"
        icon="file-text"
      />
    </section>
  </div>
</template>

<style scoped>
.embed-card {
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--surface);
}

.embed-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 9px 16px;
  border-bottom: 1px solid var(--border-subtle);
  background: var(--panel);
  font-size: var(--fs-xs);
  color: var(--text-3);
}

.embed-bar__status {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-weight: 550;
  color: var(--text-2);
}

.embed-bar__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent);
}

.embed-bar__url {
  overflow: hidden;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.embed-frame {
  display: block;
  width: 100%;
  height: max(720px, calc(100dvh - 240px));
  border: 0;
  background: var(--surface);
}
</style>
