<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import EmptyState from '../components/EmptyState.vue'
import CopyButton from '../components/CopyButton.vue'
import ChatWorkspace from '../components/ChatWorkspace.vue'
import { useChat } from '../composables/useChat'
import { fmtRelative as timeAgo } from '../lib/format'

const chat = useChat()
const confirmDelete = ref('')
const editingSessionId = ref('')
const editingTitle = ref('')
const savingRename = ref(false)
const enableSnippet = '[web.chat]\nmode = "builtin"'

// On narrow screens the session rail starts hidden (drawer overlay) so chat never stacks two scroll panes.
const sideOpen = ref(typeof window === 'undefined' ? true : window.innerWidth > 960)
const isNarrow = ref(typeof window === 'undefined' ? false : window.innerWidth <= 960)

function onResize() {
  const narrow = window.innerWidth <= 960
  if (narrow !== isNarrow.value) {
    isNarrow.value = narrow
    sideOpen.value = !narrow
  }
}

const activeSessionTitle = computed(() => {
  if (!chat.activeSessionId.value) return 'AI 助手'
  const found = chat.sessions.value.find((s) => s.session_id === chat.activeSessionId.value)
  return found?.title || '未命名会话'
})

const showSide = computed(() => chat.config.value?.enabled !== false && sideOpen.value)

onMounted(() => {
  chat.setChatPageActive(true)
  window.addEventListener('resize', onResize)
  if (!chat.config.value) void chat.init()
  else void chat.refreshSessions()
})

onBeforeUnmount(() => {
  chat.setChatPageActive(false)
  window.removeEventListener('resize', onResize)
})

function pickSession(id: string) {
  if (editingSessionId.value === id) return
  void chat.selectSession(id)
  if (isNarrow.value) sideOpen.value = false
}

function startFresh() {
  chat.newSession()
  if (isNarrow.value) sideOpen.value = false
}

async function startRename(id: string, currentTitle: string) {
  editingSessionId.value = id
  editingTitle.value = currentTitle
  confirmDelete.value = ''
  await nextTick()
  const el = document.querySelector<HTMLInputElement>('.chat-page__rename-input')
  el?.focus()
  el?.select()
}

function cancelRename() {
  editingSessionId.value = ''
  editingTitle.value = ''
}

async function commitRename(id: string) {
  if (savingRename.value || editingSessionId.value !== id) return
  const next = editingTitle.value.trim()
  if (!next) {
    cancelRename()
    return
  }
  savingRename.value = true
  try {
    await chat.renameSession(id, next)
    cancelRename()
  } finally {
    savingRename.value = false
  }
}

async function remove(id: string) {
  if (confirmDelete.value !== id) {
    confirmDelete.value = id
    return
  }
  confirmDelete.value = ''
  await chat.removeSession(id)
}
</script>

<template>
  <div class="chat-page" :class="{ 'chat-page--side-open': showSide }">
    <div
      v-if="showSide && isNarrow"
      class="chat-page__scrim"
      aria-hidden="true"
      @click="sideOpen = false"
    />

    <aside
      v-if="chat.config.value?.enabled !== false"
      class="chat-page__side"
      :class="{ 'is-open': sideOpen, 'is-overlay': isNarrow }"
      :aria-hidden="!sideOpen"
      aria-label="历史会话"
    >
      <div class="chat-page__side-top">
        <button
          class="btn btn--primary btn--sm chat-page__new"
          type="button"
          @click="startFresh"
        >
          <Icon name="plus" :size="13" />
          <span>新对话</span>
        </button>
        <button
          v-if="isNarrow"
          class="icon-btn chat-page__side-close"
          type="button"
          title="收起会话列表"
          aria-label="收起会话列表"
          @click="sideOpen = false"
        >
          <Icon name="x" :size="15" />
        </button>
      </div>

      <div class="chat-page__side-label">
        <span>历史会话</span>
        <span v-if="chat.sessions.value.length" class="mono">{{ chat.sessions.value.length }}</span>
      </div>

      <div class="chat-page__list">
        <div
          v-for="s in chat.sessions.value"
          :key="s.session_id"
          class="chat-page__session"
          :class="{
            'chat-page__session--active': s.session_id === chat.activeSessionId.value,
            'chat-page__session--unread': chat.unreadSessionIds.value.has(s.session_id),
          }"
          role="button"
          tabindex="0"
          @click="pickSession(s.session_id)"
          @keydown.enter="pickSession(s.session_id)"
        >
          <div v-if="editingSessionId === s.session_id" class="chat-page__rename" @click.stop>
            <input
              v-model="editingTitle"
              class="input chat-page__rename-input"
              type="text"
              maxlength="120"
              aria-label="会话名称"
              placeholder="输入会话名称"
              :disabled="savingRename"
              @keydown.enter.prevent="commitRename(s.session_id)"
              @keydown.esc.prevent="cancelRename"
            />
            <button
              class="icon-btn"
              type="button"
              title="保存名称"
              aria-label="保存名称"
              :disabled="savingRename"
              @click="commitRename(s.session_id)"
            >
              <Icon name="check" :size="13" />
            </button>
            <button
              class="icon-btn"
              type="button"
              title="取消"
              aria-label="取消"
              :disabled="savingRename"
              @click="cancelRename"
            >
              <Icon name="x" :size="13" />
            </button>
          </div>
          <template v-else>
            <span
              v-if="chat.unreadSessionIds.value.has(s.session_id)"
              class="chat-page__unread-dot"
              title="有新消息"
              aria-label="有新消息"
            />
            <div class="chat-page__session-main">
              <span class="chat-page__session-title">{{ s.title || '未命名会话' }}</span>
              <span class="chat-page__session-meta">{{ timeAgo(s.updated_at) }}</span>
            </div>
            <button
              class="icon-btn chat-page__session-act"
              type="button"
              title="重命名会话"
              aria-label="重命名会话"
              @click.stop="startRename(s.session_id, s.title || '')"
            >
              <Icon name="edit" :size="13" />
            </button>
            <button
              class="icon-btn chat-page__session-del"
              :class="{ 'chat-page__session-del--confirm': confirmDelete === s.session_id }"
              type="button"
              :title="confirmDelete === s.session_id ? '再次点击确认删除' : '删除会话'"
              aria-label="删除会话"
              @click.stop="remove(s.session_id)"
            >
              <Icon name="trash" :size="13" />
            </button>
          </template>
        </div>

        <p v-if="!chat.sessions.value.length" class="chat-page__empty muted">
          暂无历史会话，可在右侧直接提问。
        </p>

        <button
          v-if="chat.sessionsHasMore.value"
          class="btn btn--ghost btn--sm chat-page__more"
          type="button"
          :disabled="chat.sessionsLoading.value"
          @click="chat.loadMoreSessions()"
        >
          <Icon name="chevron-down" :size="12" />
          {{ chat.sessionsLoading.value ? '加载中…' : '加载更多会话' }}
        </button>
      </div>
    </aside>

    <div class="chat-page__main">
      <div v-if="!chat.config.value && chat.configError.value" class="chat-page__off">
        <EmptyState
          icon="alert-triangle"
          title="AI 助手初始化失败"
          :hint="chat.configError.value"
        >
          <div class="inline-actions" style="justify-content: center; margin-top: 12px">
            <button class="btn btn--primary" type="button" @click="chat.init()">
              <Icon name="refresh-cw" />
              重试
            </button>
          </div>
        </EmptyState>
      </div>
      <div v-else-if="!chat.config.value" class="chat-page__off">
        <div class="skeleton" style="height: 180px; max-width: 560px; width: 100%; margin: 0 auto" />
        <p class="muted" style="margin-top: 12px">正在初始化 AI 助手（加载会话库与端点配置）…</p>
      </div>
      <div v-else-if="chat.config.value.enabled === false" class="chat-page__off">
        <EmptyState
          icon="message-square"
          title="AI 助手未启用"
          hint="在 $BACMAP_HOME/config.toml 中启用后重启 Web 进程。"
        >
          <div class="inline-actions" style="justify-content: center; margin-top: 12px">
            <pre class="mono" style="margin: 0">{{ enableSnippet }}</pre>
            <CopyButton :value="enableSnippet" label="配置片段" />
          </div>
        </EmptyState>
      </div>
      <ChatWorkspace v-else mode="page" :hide-new-button="sideOpen && !isNarrow">
        <template #bar-left>
          <button
            class="icon-btn chat-page__rail-toggle"
            type="button"
            :title="sideOpen ? '收起历史会话' : '展开历史会话'"
            :aria-label="sideOpen ? '收起历史会话' : '展开历史会话'"
            :aria-expanded="sideOpen"
            @click="sideOpen = !sideOpen"
          >
            <Icon :name="sideOpen ? 'chevron-left' : 'history'" :size="15" />
          </button>
          <h1 class="chat-page__title" :title="activeSessionTitle">
            {{ activeSessionTitle }}
          </h1>
        </template>
      </ChatWorkspace>
    </div>
  </div>
</template>

<style scoped>
.chat-page {
  position: relative;
  display: flex;
  flex: 1 1 auto;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--bg);
}

.chat-page__scrim {
  position: absolute;
  inset: 0;
  z-index: 24;
  background: var(--scrim);
}

.chat-page__side {
  display: flex;
  flex-direction: column;
  width: 0;
  flex-shrink: 0;
  overflow: hidden;
  border-right: 0;
  background: var(--panel);
  transition: width var(--t-panel) var(--ease-out);
}

.chat-page__side.is-open {
  width: 244px;
  border-right: 1px solid var(--border);
}

.chat-page__side.is-overlay {
  position: absolute;
  inset: 0 auto 0 0;
  z-index: 25;
  width: min(272px, 84vw);
  border-right: 1px solid var(--border);
  box-shadow: var(--shadow-pop);
  transform: translateX(-102%);
  transition: transform var(--t-panel) var(--ease-out);
}

.chat-page__side.is-overlay.is-open {
  transform: translateX(0);
}

.chat-page__side-top {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  padding: 10px 12px;
  min-height: 49px;
  border-bottom: 1px solid var(--border-subtle);
}

.chat-page__new {
  flex: 1;
  justify-content: center;
  height: 32px;
}

.chat-page__side-close {
  width: 30px;
  height: 30px;
}

.chat-page__side-label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-shrink: 0;
  padding: 12px 14px 6px;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.12em;
  text-transform: uppercase;
}

.chat-page__list {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 8px 16px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  scrollbar-width: thin;
  scrollbar-color: var(--border) transparent;
}

.chat-page__list::-webkit-scrollbar {
  width: 6px;
}
.chat-page__list::-webkit-scrollbar-track {
  background: transparent;
}
.chat-page__list::-webkit-scrollbar-thumb {
  border-radius: 999px;
  background: var(--border);
}

.chat-page__session {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--sp-1);
  border-radius: var(--r-ctl);
  padding: 8px 10px;
  cursor: pointer;
  border: 1px solid transparent;
  transition:
    background-color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out);
}

.chat-page__session:hover {
  background: var(--surface-hover);
}

.chat-page__session--active {
  background: var(--surface-hover);
  color: var(--text-1);
}

.chat-page__session--active::before {
  position: absolute;
  top: 7px;
  bottom: 7px;
  left: 0;
  width: 2px;
  border-radius: 2px;
  background: var(--accent);
  content: '';
}

.chat-page__session-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.chat-page__session-title {
  font-size: var(--fs-sm);
  color: var(--text-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-page__session-meta {
  font-family: var(--font-mono);
  font-size: var(--fs-2xs);
  color: var(--text-4);
}

.chat-page__unread-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--accent);
}

.chat-page__session--unread .chat-page__session-title {
  font-weight: 600;
}

.chat-page__rename {
  display: flex;
  align-items: center;
  gap: 4px;
  width: 100%;
}

.chat-page__rename-input {
  flex: 1;
  min-width: 0;
  min-height: 28px;
  height: 28px;
  padding: 0 8px;
  font-size: var(--fs-xs);
}

.chat-page__session-act,
.chat-page__session-del {
  width: 26px;
  height: 26px;
  border-color: transparent;
  visibility: hidden;
}

.chat-page__session:hover .chat-page__session-act,
.chat-page__session:focus-within .chat-page__session-act,
.chat-page__session:hover .chat-page__session-del,
.chat-page__session:focus-within .chat-page__session-del,
.chat-page__session-del--confirm {
  visibility: visible;
}

.chat-page__session-del--confirm {
  color: var(--st-fail-text);
  border-color: var(--st-fail-line);
  background: var(--st-fail-bg);
}

.chat-page__more {
  margin: 8px 4px 2px;
  justify-content: center;
}

.chat-page__empty {
  padding: 10px 6px;
  font-size: var(--fs-xs);
  line-height: 1.55;
  text-wrap: balance;
}

.chat-page__main {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: var(--bg);
}

.chat-page__rail-toggle {
  width: 30px;
  height: 30px;
}

.chat-page__title {
  margin: 0;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 18px;
  font-weight: 500;
  letter-spacing: -0.01em;
}

.chat-page__off {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: var(--sp-6);
  text-align: center;
}
</style>
