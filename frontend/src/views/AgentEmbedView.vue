<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import { api } from '../api'
import type { AgentEmbedLink } from '../types'

/**
 * 智能体对话嵌入（v1.10.24）：config.toml 的 [[web.agent_embed]] 配置
 * DSH / Hermes Dashboard / opencode serve 等本机智能体 web UI，控制台
 * 单窗口完成"对话 + 结果查看"。路由 /agent/:idx 对应 capabilities 的
 * agent_embeds 顺序；跨源 iframe 的 frame-src 白名单由服务端 CSP 放行。
 */
const route = useRoute()
const idx = computed(() => Number(route.params.idx ?? 0))

const embeds = ref<AgentEmbedLink[]>([])
const loading = ref(true)

onMounted(async () => {
  try {
    const caps = await api.capabilities()
    const list = caps.agent_embeds
    embeds.value = Array.isArray(list) ? list : []
  } catch {
    /* capabilities 失败 → 显示配置提示 */
  } finally {
    loading.value = false
  }
})

const embed = computed(() => embeds.value[idx.value])
const title = computed(() => embed.value?.name ?? '智能体对话')
</script>

<template>
  <div>
    <header class="pagehead">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="terminal" :size="14" /></span>
          工作台
        </div>
        <h1 class="pagehead__title">{{ title }}</h1>
        <p class="pagehead__sub">本机智能体进程 · 回环嵌入（ADR-16：数据不出本地网络）</p>
      </div>
      <div class="pagehead__actions">
        <a v-if="embed" class="btn btn--ghost btn--sm" :href="embed.url" target="_blank" rel="noopener">
          <Icon name="external-link" :size="13" />
          独立窗口
        </a>
      </div>
    </header>

    <section class="embed-card">
      <div v-if="embed" class="embed-bar">
        <span class="embed-bar__status">
          <span class="embed-bar__dot" aria-hidden="true" />
          回环嵌入
        </span>
        <span class="embed-bar__url mono">{{ embed.url }}</span>
      </div>

      <iframe v-if="embed" class="embed-frame" :src="embed.url" :title="title" />

      <div v-else-if="loading" class="embed-loading">
        <div class="skeleton" style="height: 280px" />
      </div>

      <EmptyState
        v-else
        title="未配置智能体嵌入"
        hint="未配置智能体嵌入：在 config.toml 添加 [[web.agent_embed]] 后重启 bacmap web。"
        icon="terminal"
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
  background: var(--st-ok-dot);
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
  /* 低矮容器（DSH 侧栏 iframe 等）下 100vh 会塌缩——用固定地板高度兜底 */
  height: max(720px, calc(100dvh - 240px));
  border: 0;
  background: var(--surface);
}

.embed-loading {
  padding: var(--sp-6);
}
</style>
