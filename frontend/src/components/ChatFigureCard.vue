<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { appUrl, shortId } from '../lib/format'
import { useChat } from '../composables/useChat'
import type { ChatFigureCard } from '../types'

const props = defineProps<{ card: ChatFigureCard; sessionId?: string }>()
const chat = useChat()
const broken = ref(false)

// 卡片绑定所属消息的会话 ID（回退当前活动会话），避免切换会话后旧消息插图指向新会话。
const sessionId = computed(() => props.sessionId || chat.activeSessionId.value || '')
const base = computed(() => {
  const sid = encodeURIComponent(sessionId.value)
  const fig = encodeURIComponent(props.card.figure_id)
  if (!sid) return ''
  if (props.card.storage === 'chat' || !props.card.run_id) {
    return appUrl(`/api/v1/chat/sessions/${sid}/artifacts/${fig}`)
  }
  const run = encodeURIComponent(props.card.run_id)
  return appUrl(`/api/v1/chat/sessions/${sid}/figures/${run}/${fig}`)
})
const png = computed(() => (base.value ? `${base.value}/png` : ''))
const pdf = computed(() => (base.value ? `${base.value}/pdf` : ''))
const panelCount = computed(() => props.card.panels?.length ?? 0)

watch(png, () => {
  broken.value = false
})
</script>

<template>
  <section class="figcard">
    <header class="figcard__head">
      <span class="figcard__title">
        <Icon name="file-text" :size="13" />
        图 {{ shortId(props.card.figure_id, 18) }}
      </span>
      <span v-if="props.card.lint_ok === true" class="figcard__ok">lint clean</span>
      <span v-else-if="props.card.lint_ok === false" class="figcard__bad">lint issues</span>
    </header>

    <p v-if="!base" class="figcard__fallback">缺少会话标识，无法加载图。</p>
    <a v-else :href="png" target="_blank" rel="noopener" class="figcard__canvas">
      <img v-if="!broken" :src="png" alt="gaxis figure" loading="lazy" @error="broken = true" />
      <span v-else class="figcard__fallback">图已生成，但预览不可用；请用 PNG/PDF 打开。</span>
    </a>

    <div class="figcard__meta">
      <span v-if="props.card.figure_kind">{{ props.card.figure_kind }}</span>
      <span v-if="panelCount">{{ panelCount }} 面板</span>
      <span v-if="props.card.analysis_run_id" class="mono">
        analysis {{ shortId(props.card.analysis_run_id, 10) }}
      </span>
      <span v-if="props.card.run_id" class="mono muted">
        run {{ shortId(props.card.run_id, 10) }}
      </span>
    </div>

    <footer v-if="base" class="figcard__actions">
      <a class="btn btn--ghost btn--sm" :href="png" target="_blank" rel="noopener">
        <Icon name="download" :size="12" /> PNG
      </a>
      <a class="btn btn--ghost btn--sm" :href="pdf" target="_blank" rel="noopener">
        <Icon name="file-text" :size="12" /> PDF
      </a>
    </footer>
  </section>
</template>

<style scoped>
.figcard {
  margin-top: 10px;
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--panel);
}
.figcard__head,
.figcard__actions {
  display: flex;
  align-items: center;
  gap: 10px;
}
.figcard__head {
  justify-content: space-between;
  margin-bottom: 8px;
}
.figcard__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-label);
  font-weight: 600;
}
.figcard__ok {
  color: var(--st-ok-dot);
  font-size: var(--fs-2xs);
}
.figcard__bad {
  color: var(--st-fail-dot);
  font-size: var(--fs-2xs);
}
.figcard__canvas {
  display: grid;
  place-items: center;
  min-height: 80px;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: #fff;
}
.figcard__canvas img {
  display: block;
  width: 100%;
  max-height: 420px;
  object-fit: contain;
}
.figcard__fallback {
  padding: 20px;
  color: var(--text-3);
  font-size: var(--fs-xs);
  text-align: center;
}
.figcard__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 8px 0;
  color: var(--text-3);
  font-size: var(--fs-2xs);
}
.figcard__actions {
  justify-content: flex-end;
}
</style>
