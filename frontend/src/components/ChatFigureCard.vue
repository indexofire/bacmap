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
  <figure class="figcard">
    <div class="figcard__kicker">
      <span class="overline overline--accent">
        <Icon name="file-text" :size="12" />
        图表印版
      </span>
      <span v-if="props.card.lint_ok === true" class="figcard__lint figcard__ok">lint clean</span>
      <span v-else-if="props.card.lint_ok === false" class="figcard__lint figcard__bad">lint issues</span>
    </div>

    <header class="figcard__head">
      <span class="figcard__title">
        图 {{ shortId(props.card.figure_id, 18) }}
      </span>
    </header>

    <p v-if="!base" class="figcard__fallback">缺少会话标识，无法加载图。</p>
    <a v-else :href="png" target="_blank" rel="noopener" class="figcard__canvas">
      <img v-if="!broken" :src="png" alt="gaxis figure" loading="lazy" @error="broken = true" />
      <span v-else class="figcard__fallback">图已生成，但预览不可用；请用 PNG/PDF 打开。</span>
    </a>

    <figcaption
      v-if="props.card.figure_kind || panelCount || props.card.analysis_run_id || props.card.run_id"
      class="figcard__meta"
    >
      <span v-if="props.card.figure_kind">{{ props.card.figure_kind }}</span>
      <span v-if="panelCount">{{ panelCount }} 面板</span>
      <span v-if="props.card.analysis_run_id" class="mono figcard__id">
        analysis {{ shortId(props.card.analysis_run_id, 10) }}
      </span>
      <span v-if="props.card.run_id" class="mono figcard__id muted">
        run {{ shortId(props.card.run_id, 10) }}
      </span>
    </figcaption>

    <footer v-if="base" class="figcard__actions">
      <a class="btn btn--ghost btn--sm" :href="png" target="_blank" rel="noopener">
        <Icon name="download" :size="12" /> PNG
      </a>
      <a class="btn btn--ghost btn--sm" :href="pdf" target="_blank" rel="noopener">
        <Icon name="file-text" :size="12" /> PDF
      </a>
    </footer>
  </figure>
</template>

<style scoped>
.figcard {
  margin: var(--sp-2) 0;
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  border-radius: var(--r-card);
  background: var(--surface);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.figcard__kicker {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.figcard__head,
.figcard__actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.figcard__head {
  justify-content: space-between;
  padding-bottom: var(--sp-2);
  border-bottom: 1px solid var(--border-subtle);
}
.figcard__title {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 17px;
  font-weight: 520;
  letter-spacing: -0.01em;
  line-height: 1.25;
}
.figcard__lint {
  padding: 1px 8px;
  border: 1px solid transparent;
  border-radius: 999px;
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  font-weight: 500;
}
.figcard__ok {
  color: var(--st-ok-text);
  background: var(--st-ok-bg);
  border-color: var(--st-ok-line);
}
.figcard__bad {
  color: var(--st-fail-text);
  background: var(--st-fail-bg);
  border-color: var(--st-fail-line);
}
.figcard__canvas {
  display: grid;
  place-items: center;
  min-height: 84px;
  padding: var(--sp-2);
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: #fff;
  transition: border-color var(--t-micro) var(--ease-out);
}
.figcard__canvas:hover {
  border-color: var(--border-strong);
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
  align-items: baseline;
  gap: 4px 12px;
  color: var(--text-3);
  font-family: var(--font-display);
  font-size: var(--fs-sm);
  font-style: italic;
  line-height: 1.45;
}
.figcard__id {
  font-style: normal;
  font-size: var(--fs-2xs);
}
.figcard__actions {
  justify-content: flex-end;
  padding-top: var(--sp-2);
  border-top: 1px solid var(--border-subtle);
}
</style>
