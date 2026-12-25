<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Icon from './Icon.vue'
import ChatPlanCard from './ChatPlanCard.vue'
import ChatFigureCard from './ChatFigureCard.vue'
import ChatUiActionCard from './ChatUiActionCard.vue'
import ChatDataCard from './ChatDataCard.vue'
import TaskProgressSteps from './TaskProgressSteps.vue'
import { api } from '../api'
import { renderSafeMarkdown } from '../lib/markdown'
import { consoleBase, consoleRootPath } from '../lib/navigation'
import { useChat } from '../composables/useChat'
import { useTaskEvents } from '../composables/useTaskEvents'
import type {
  ChatAttachmentUpload,
  ChatCard,
  ChatDataCard as DataCardT,
  ChatFigureCard as FigureCardT,
  ChatPlanCard as PlanCardT,
  ChatTaskRefCard,
  ChatUiActionCard as UiActionCardT,
} from '../types'
import { shortId } from '../lib/format'

const props = defineProps<{ mode: 'drawer' | 'page' }>()
const emit = defineEmits<{ close: [] }>()

const chat = useChat()
const taskEvents = useTaskEvents()
const route = useRoute()
const router = useRouter()
const input = ref('')
const attachments = ref<ChatAttachmentUpload[]>([])
const attachInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
let creatingSession = false
let manualSessionSwitch = false
let uploadGeneration = 0
// 抽屉被拖窄（或窄屏）时，会话/后端两个下拉挤不下：收进「…」弹层
const root = ref<HTMLElement | null>(null)
const narrow = ref(false)
const moreOpen = ref(false)
let resizeObserver: ResizeObserver | null = null

function measure() {
  const w = root.value?.clientWidth ?? 0
  narrow.value = w > 0 && w < 430
  if (!narrow.value) moreOpen.value = false
}

function onWorkspaceKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && moreOpen.value) {
    event.preventDefault()
    moreOpen.value = false
  }
}

onMounted(async () => {
  if (typeof ResizeObserver !== 'undefined' && root.value) {
    resizeObserver = new ResizeObserver(measure)
    resizeObserver.observe(root.value)
  }
  window.addEventListener('keydown', onWorkspaceKeydown)
  measure()
  // 抽屉关闭时本组件被卸载，重新打开会重新挂载：直接定位到最新消息，
  // 而不是停在会话最前面（会话没有变化时增量 watcher 不会触发）。
  await nextTick()
  const el = feed.value
  if (el) el.scrollTop = el.scrollHeight
  pinnedBottom.value = true
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onWorkspaceKeydown)
  resizeObserver?.disconnect()
  resizeObserver = null
})
const feed = ref<HTMLElement | null>(null)
const pinnedBottom = ref(true)

// 步级实时推送：订阅全局事件流，并回填对话中出现的任务引用卡。
void taskEvents.ensureStream()
watch(
  () =>
    chat.messages.value
      .flatMap((m) => m.cards)
      .filter((c) => c.kind === 'bacmap.task_ref')
      .map((c) => (c as ChatTaskRefCard).task_id)
      .join(','),
  (ids) => {
    for (const id of ids.split(',').filter(Boolean)) void taskEvents.backfill(id)
  },
  { immediate: true },
)

function taskState(taskId: string, fallback: string): string {
  return taskEvents.states[taskId] ?? fallback
}

const backends = computed(() => chat.config.value?.backends ?? [])
// 只有一个后端时下拉框没有信息量：直接不显示（不可用则用一行提示代替）
const multiBackend = computed(() => backends.value.length > 1)
const soleBackend = computed(() => (backends.value.length === 1 ? backends.value[0] : null))
const activeBackend = computed(
  () => backends.value.find((b) => b.id === chat.selectedBackendId.value) ?? null,
)
const supportsAttachments = computed(() => activeBackend.value?.supports_attachments !== false)
const contextRedacted = computed(() => chat.runtimeMeta.value?.context_redacted === true)
const contextRedactedByCeiling = computed(() => {
  const ceiling = chat.runtimeMeta.value?.data_class_ceiling?.toUpperCase()
  return ceiling === 'D0' || ceiling === 'D1'
})
const pageContext = computed(() => chat.effectivePageContext(route))

const contextLabel = computed(() => {
  const ctx = pageContext.value
  if (!ctx) return ''
  const head = ctx.title || ctx.entity_type
  return ctx.entity_id ? `${head} · ${ctx.entity_id}` : head
})

const contextTooltip = computed(() => {
  const ctx = pageContext.value
  if (!ctx) return ''
  const lines: string[] = []
  if (contextRedacted.value) {
    lines.push('上下文已按策略脱敏（端点数据分级限制）')
  } else if (contextRedactedByCeiling.value) {
    lines.push(
      `当前端点数据上限为 ${chat.runtimeMeta.value?.data_class_ceiling}，敏感页面上下文将被自动脱敏`,
    )
  } else {
    lines.push(chat.includePageContext.value ? '点击不再附带页面上下文' : '点击附带页面上下文')
  }
  lines.push(`页面：${ctx.title || ctx.entity_type}（${ctx.route}）`)
  if (ctx.data_class) lines.push(`数据级别：${ctx.data_class}`)
  if (ctx.filters && Object.keys(ctx.filters).length) {
    const pairs = Object.entries(ctx.filters)
      .filter(([, v]) => v !== undefined && v !== null && v !== '')
      .map(([k, v]) => `${k}=${String(v)}`)
    if (pairs.length) lines.push(`筛选：${pairs.join('，')}`)
  }
  if (ctx.selected_ids?.length) {
    lines.push(`焦点对象：${ctx.selected_ids.slice(0, 6).join(', ')}${ctx.selected_ids.length > 6 ? '…' : ''}`)
  }
  if (ctx.summary && Object.keys(ctx.summary).length) {
    const pairs = Object.entries(ctx.summary)
      .filter(([, v]) => v !== undefined && v !== null && v !== '')
      .slice(0, 6)
      .map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(',') : String(v)}`)
    if (pairs.length) lines.push(`摘要：${pairs.join(' · ')}`)
  }
  return lines.join('\n')
})

const livePhaseLabel = computed(() => {
  if (!chat.streaming.value) return ''
  return chat.activeStep.value || chat.runtimeMeta.value?.phase || ''
})

const starters = [
  '查看最近的分析任务状态',
  '列出已登记的参考基因组',
  '帮我规划一次基因组分析',
]

function isPlanCard(card: ChatCard): card is PlanCardT {
  return card.kind === 'bacmap.plan_card'
}
function isTaskRef(card: ChatCard): card is ChatTaskRefCard {
  return card.kind === 'bacmap.task_ref'
}
function isFigureRef(card: ChatCard): card is FigureCardT {
  return card.kind === 'bacmap.figure_ref'
}
function isUiActionCard(card: ChatCard): card is UiActionCardT {
  return ('type' in card && card.type === 'bacmap.ui_action') || card.kind === 'bacmap.ui_action'
}
function isDataCard(card: ChatCard): card is DataCardT {
  return 'type' in card && card.type === 'bacmap.data_card'
}
function cardKey(card: ChatCard, index: number): string {
  if (isPlanCard(card)) return `plan:${card.plan_id}:${card.version}`
  if (isTaskRef(card)) return `task:${card.task_id}`
  if (isFigureRef(card)) return `fig:${card.run_id ?? ''}:${card.figure_id}`
  if (isUiActionCard(card)) {
    return `ui:${card.action}:${card.route ?? ''}:${card.entity_type ?? ''}:${card.entity_id ?? ''}:${card.task_type ?? ''}:${card.label}:${index}`
  }
  if (isDataCard(card)) {
    return `data:${card.kind}:${card.title}:${card.rows?.length ?? card.items?.length ?? 0}:${index}`
  }
  return `${card.type ?? card.kind ?? 'card'}:${index}`
}

const mdCache = new Map<string, string>()
const MAX_MD_CACHE = 200
function md(text: string): string {
  const cached = mdCache.get(text)
  if (cached !== undefined) return cached
  const rendered = renderSafeMarkdown(text)
  if (mdCache.size >= MAX_MD_CACHE) {
    const oldest = mdCache.keys().next().value
    if (oldest !== undefined) mdCache.delete(oldest)
  }
  mdCache.set(text, rendered)
  return rendered
}

function onMarkdownClick(event: MouseEvent) {
  if (event.defaultPrevented || event.button !== 0) return
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  const target = event.target instanceof Element ? event.target.closest('a[href]') : null
  if (!(target instanceof HTMLAnchorElement)) return
  if (target.target === '_blank' || target.hasAttribute('download')) return
  const rawHref = target.getAttribute('href') ?? ''
  if (!rawHref.startsWith('/') || rawHref.startsWith('//')) return

  const base = consoleBase()
  const rootPath = consoleRootPath()
  let candidate = ''
  if (rawHref === base || rawHref === rootPath) {
    candidate = '/'
  } else if (rawHref.startsWith(rootPath)) {
    candidate = `/${rawHref.slice(rootPath.length)}`
  } else if (
    !rawHref.startsWith('/api/') &&
    !rawHref.startsWith('/static/') &&
    !rawHref.startsWith('/reports/') &&
    !rawHref.startsWith('/gvixb/')
  ) {
    const resolved = router.resolve(rawHref)
    if (resolved.name && resolved.name !== 'not-found') {
      candidate = rawHref
    }
  }
  if (!candidate) return
  event.preventDefault()
  void router.push(candidate)
}

function onScroll() {
  const el = feed.value
  if (!el) return
  pinnedBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight < 60
}

watch(
  () =>
    chat.messages.value
      .map((m) => `${m.content.length}:${m.thinking.length}:${m.tool_calls.length}:${m.cards.length}`)
      .join(','),
  async () => {
    if (!pinnedBottom.value) return
    await nextTick()
    const el = feed.value
    if (el) el.scrollTop = el.scrollHeight
  },
)

watch(
  () => chat.activeSessionId.value,
  (nextId, previousId) => {
    const explicit = manualSessionSwitch
    manualSessionSwitch = false
    // 首次上传/发送时 ensureSession 会从「新对话」创建会话；这不是用户切换会话，
    // 保留输入与附件。其余显式切换（侧栏/新对话）清空组件本地草稿。
    if (explicit || !((creatingSession || chat.sessionCreating.value) && !previousId && nextId)) {
      input.value = ''
      attachments.value = []
      uploadGeneration += 1
      uploading.value = false
    }
  },
  { flush: 'sync' },
)

watch(
  () => chat.activeSessionId.value,
  async () => {
    await nextTick()
    const el = feed.value
    if (el) el.scrollTop = el.scrollHeight
    pinnedBottom.value = true
  },
)

async function ensureComposerSession(): Promise<string | null> {
  if (chat.activeSessionId.value) return chat.activeSessionId.value
  creatingSession = true
  try {
    return await chat.ensureSession()
  } finally {
    creatingSession = false
  }
}

async function submit() {
  const text = input.value
  if ((!text.trim() && !attachments.value.length) || chat.streaming.value || uploading.value) return
  const files = attachments.value.slice()
  input.value = ''
  attachments.value = []
  const accepted = await chat.sendMessage(text, pageContext.value, files)
  if (!accepted) {
    // 提交未能启动（例如创建会话失败）：回填用户输入与已上传附件。
    if (!input.value) input.value = text
    if (files.length) {
      const known = new Set(attachments.value.map((item) => item.attachment_id))
      attachments.value = [
        ...attachments.value,
        ...files.filter((item) => !known.has(item.attachment_id)),
      ]
    }
  }
}

function pickAttachment() {
  if (!supportsAttachments.value) return
  attachInput.value?.click()
}

async function onAttachment(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0]
  const inputEl = event.target as HTMLInputElement
  inputEl.value = ''
  if (!file || uploading.value || !supportsAttachments.value) return
  if (!/\.(csv|tsv)$/i.test(file.name)) {
    chat.error.value = '只支持 CSV/TSV 附件'
    return
  }
  if (file.size > MAX_ATTACHMENT_BYTES) {
    chat.error.value = '附件超过 20 MB'
    return
  }
  uploading.value = true
  chat.error.value = ''
  const generation = uploadGeneration
  try {
    const sessionId = await ensureComposerSession()
    if (!sessionId || generation !== uploadGeneration) return
    if (chat.activeSessionId.value !== sessionId) return
    const uploaded = await api.uploadChatAttachment(sessionId, file)
    if (generation !== uploadGeneration || chat.activeSessionId.value !== sessionId) return
    attachments.value.push(uploaded)
  } catch (err) {
    if (generation === uploadGeneration) {
      chat.error.value = err instanceof Error ? err.message : '附件上传失败'
    }
  } finally {
    if (generation === uploadGeneration) uploading.value = false
  }
}

function removeAttachment(id: string) {
  attachments.value = attachments.value.filter((item) => item.attachment_id !== id)
}

function onEnter(event: KeyboardEvent) {
  if (event.shiftKey || event.isComposing) return
  event.preventDefault()
  submit()
}

function switchMode() {
  if (props.mode === 'drawer') {
    chat.setDrawer(false)
    void router.push('/chat')
  } else {
    chat.setDrawer(true)
    void router.push('/')
  }
}


function pickSession(id: string) {
  if (!id) {
    startNewSession()
    return
  }
  manualSessionSwitch = true
  const before = chat.activeSessionId.value
  void chat.selectSession(id)
  if (chat.activeSessionId.value === before) manualSessionSwitch = false
}

function startNewSession() {
  if (chat.activeSessionId.value === '') {
    chat.newSession()
    input.value = ''
    attachments.value = []
    uploadGeneration += 1
    uploading.value = false
    return
  }
  manualSessionSwitch = true
  const ok = chat.newSession()
  if (!ok) manualSessionSwitch = false
}

function onSessionPick(event: Event) {
  const target = event.target as HTMLSelectElement
  const id = target.value
  pickSession(id)
  if (chat.activeSessionId.value !== id) {
    target.value = chat.activeSessionId.value
  }
}

function backendLabel(id: string): string {
  const b = backends.value.find((x) => x.id === id)
  if (!b) return id
  return b.available ? b.name : `${b.name}（不可用）`
}
</script>

<template>
  <div ref="root" class="ws" :class="`ws--${mode}`">
    <div class="ws__bar">
      <span v-if="mode === 'drawer'" class="ws__title">
        <Icon name="message-square" :size="14" />
        <span>AI 助手</span>
      </span>
      <select
        v-if="mode === 'drawer' && chat.sessions.value.length && !narrow"
        class="input ws__sessions"
        :value="chat.activeSessionId.value"
        :disabled="chat.streaming.value"
        title="切换会话"
        aria-label="切换会话"
        @change="onSessionPick"
      >
        <option value="">新对话</option>
        <option v-for="s in chat.sessions.value" :key="s.session_id" :value="s.session_id">
          {{ s.title || '未命名会话' }}
        </option>
      </select>
      <button
        v-if="mode === 'drawer' && !narrow && chat.sessionsHasMore.value"
        class="icon-btn"
        type="button"
        :disabled="chat.sessionsLoading.value"
        title="加载更多会话"
        aria-label="加载更多会话"
        @click="chat.loadMoreSessions()"
      >
        <Icon name="chevron-down" :size="14" />
      </button>
      <select
        v-if="multiBackend && !narrow"
        class="input ws__backend"
        :value="chat.selectedBackendId.value"
        title="对话后端"
        @change="chat.setBackend(($event.target as HTMLSelectElement).value)"
      >
        <option v-for="b in backends" :key="b.id" :value="b.id" :disabled="!b.available" :title="b.reason">
          {{ backendLabel(b.id) }}
        </option>
      </select>
      <span
        v-if="soleBackend && !soleBackend.available"
        class="ws__backend-warn"
        :title="soleBackend.reason"
      >
        <Icon name="alert-circle" :size="12" />
        {{ soleBackend.reason || '当前对话后端不可用' }}
      </span>
      <span v-if="chat.runtimeMeta.value?.endpoint" class="ws__runtime mono" title="当前端点与数据级别上限">
        {{ chat.runtimeMeta.value.endpoint }} · {{ chat.runtimeMeta.value.data_class_ceiling }}
      </span>
      <button
        v-if="narrow"
        class="icon-btn ws__more-btn"
        type="button"
        title="会话与后端"
        aria-label="会话与后端"
        :aria-expanded="moreOpen"
        @click="moreOpen = !moreOpen"
      >
        <Icon name="more-horizontal" />
      </button>
      <div v-if="narrow && moreOpen" class="ws__more" role="dialog" aria-label="会话与后端">
        <div v-if="multiBackend" class="ws__more-section">
          <div class="ws__more-label">后端</div>
          <button
            v-for="b in backends"
            :key="b.id"
            type="button"
            class="ws__more-item"
            :class="{ 'is-active': chat.selectedBackendId.value === b.id }"
            :disabled="!b.available"
            :title="b.reason || b.name"
            @click="chat.setBackend(b.id); moreOpen = false"
          >
            {{ backendLabel(b.id) }}
          </button>
        </div>
        <div v-if="mode === 'drawer' && chat.sessions.value.length" class="ws__more-section">
          <div class="ws__more-label">会话</div>
          <button
            type="button"
            class="ws__more-item"
            :class="{ 'is-active': !chat.activeSessionId.value }"
            @click="startNewSession(); moreOpen = false"
          >
            新对话
          </button>
          <button
            v-for="s in chat.sessions.value"
            :key="s.session_id"
            type="button"
            class="ws__more-item"
            :class="{ 'is-active': chat.activeSessionId.value === s.session_id }"
            :title="s.title || '未命名会话'"
            @click="pickSession(s.session_id); moreOpen = false"
          >
            {{ s.title || '未命名会话' }}
          </button>
          <button
            v-if="chat.sessionsHasMore.value"
            type="button"
            class="ws__more-item muted"
            :disabled="chat.sessionsLoading.value"
            @click="chat.loadMoreSessions()"
          >
            {{ chat.sessionsLoading.value ? '加载中…' : '加载更多会话' }}
          </button>
        </div>
        <div v-if="chat.runtimeMeta.value?.endpoint" class="ws__more-meta mono">
          {{ chat.runtimeMeta.value.endpoint }} · {{ chat.runtimeMeta.value.data_class_ceiling }}
        </div>
      </div>

      <span class="ws__spacer" />
      <button class="icon-btn" type="button" title="新对话" aria-label="新对话" @click="startNewSession()">
        <Icon name="plus" />
      </button>
      <button
        class="icon-btn"
        type="button"
        :title="mode === 'drawer' ? '独立页面' : '右侧抽屉'"
        :aria-label="mode === 'drawer' ? '独立页面' : '右侧抽屉'"
        @click="switchMode"
      >
        <Icon :name="mode === 'drawer' ? 'maximize' : 'minimize'" />
      </button>
      <button
        v-if="mode === 'drawer'"
        class="icon-btn"
        type="button"
        title="关闭"
        aria-label="关闭"
        @click="emit('close')"
      >
        <Icon name="x" />
      </button>
    </div>

    <div
      ref="feed"
      class="ws__feed"
      role="log"
      aria-live="polite"
      :aria-busy="chat.streaming.value ? 'true' : 'false'"
      aria-label="对话记录"
      @scroll="onScroll"
    >
      <div v-if="!chat.messages.value.length" class="ws__empty">
        <Icon name="message-square" :size="28" />
        <p class="ws__empty-title">bacmap 内置助手</p>
        <p class="muted ws__empty-sub">问数据、查任务、规划分析——结果直接引用样本/任务/计划标识。</p>
        <ul class="ws__limits">
          <li>
            <Icon name="shield" :size="12" />
            <span>只读工具：写操作仍需你在控制台确认（计划不会自动执行）</span>
          </li>
          <li v-if="chat.runtimeMeta.value?.endpoint">
            <Icon name="server" :size="12" />
            <span class="mono">
              端点 {{ chat.runtimeMeta.value.endpoint }} · 数据上限
              {{ chat.runtimeMeta.value.data_class_ceiling || 'D1' }}
            </span>
          </li>
        </ul>
        <div class="ws__starters">
          <button
            v-for="s in starters"
            :key="s"
            class="ws__starter"
            type="button"
            @click="input = s"
          >
            {{ s }}
          </button>
        </div>
      </div>

      <div
        v-for="msg in chat.messages.value"
        :key="msg.message_id"
        class="ws__msg"
        :class="`ws__msg--${msg.role}`"
      >
        <template v-if="msg.role === 'user'">
          <div class="ws__bubble ws__bubble--user">{{ msg.content }}</div>
        </template>
        <template v-else>
          <details v-if="msg.thinking" class="ws__thinking" :open="Boolean(msg.thinkingActive)">
            <summary>思考过程（{{ msg.thinking.length }} 字符）</summary>
            <div class="ws__thinking-body">{{ msg.thinking }}</div>
          </details>

          <div v-if="msg.tool_calls.length" class="ws__tools">
            <details v-for="call in msg.tool_calls" :key="call.id" class="ws__tool">
              <summary>
                <span class="mono">{{ call.name }}</span>
                <span v-if="!call.done" class="ws__tool-running">
                  {{ call.phase === 'args' ? '准备参数…' : '执行中…' }}
                </span>
              </summary>
              <pre v-if="call.args" class="ws__tool-pre">{{ call.args }}</pre>
              <pre v-if="call.result" class="ws__tool-pre ws__tool-pre--result">{{ call.result.slice(0, 2000) }}</pre>
            </details>
          </div>

          <div
            v-if="msg.content"
            class="ws__bubble ws__bubble--assistant ws__md"
            @click="onMarkdownClick"
            v-html="md(msg.content)"
          />
          <div v-else-if="msg.streaming" class="ws__bubble ws__bubble--assistant muted">…</div>

          <template v-for="(card, ci) in msg.cards" :key="cardKey(card, ci)">
            <ChatPlanCard v-if="isPlanCard(card)" :card="card" :page-context="pageContext" />
            <template v-else-if="isTaskRef(card)">
              <RouterLink class="ws__taskref mono" :to="`/tasks/${card.task_id}`">
                <Icon name="tasks" :size="12" />
                任务 {{ shortId(card.task_id, 10) }}
                <span v-if="taskState(card.task_id, card.state ?? '')" class="muted">
                  {{ taskState(card.task_id, card.state ?? '') }}
                </span>
              </RouterLink>
              <TaskProgressSteps :task-id="card.task_id" />
            </template>
            <ChatFigureCard v-else-if="isFigureRef(card)" :card="card" :session-id="msg.session_id" />
            <ChatUiActionCard v-else-if="isUiActionCard(card)" :card="card" />
            <ChatDataCard v-else-if="isDataCard(card)" :card="card" />
          </template>
        </template>
      </div>

      <div v-if="chat.loadingSession.value" class="muted ws__loading">加载会话…</div>
    </div>

    <div class="ws__composer">
      <div v-if="chat.queueWaiting.value || livePhaseLabel" class="ws__status-row">
        <span v-if="chat.queueWaiting.value" class="ws__queue">
          <span class="ws__queue-dot" /> 模型槽位排队中…
        </span>
        <span v-if="livePhaseLabel" class="ws__phase mono" title="当前执行阶段">
          <span class="ws__phase-dot" /> {{ livePhaseLabel }}
        </span>
      </div>
      <button
        v-if="pageContext"
        class="ws__ctx"
        :class="{
          'ws__ctx--on': chat.includePageContext.value && !contextRedacted && !contextRedactedByCeiling,
          'ws__ctx--dim': contextRedacted || contextRedactedByCeiling,
        }"
        type="button"
        :title="contextTooltip"
        @click="chat.includePageContext.value = !chat.includePageContext.value"
      >
        附带上下文: {{ contextLabel }}
        <span v-if="!chat.includePageContext.value" class="muted">(已停用)</span>
        <span v-else-if="contextRedacted" class="muted">(上下文已按策略脱敏)</span>
        <span v-else-if="contextRedactedByCeiling" class="muted">
          ({{ chat.runtimeMeta.value?.data_class_ceiling }} 端点将脱敏)
        </span>
      </button>
      <div v-if="chat.error.value" class="ws__error" role="alert">
        {{ chat.error.value }}
        <button class="icon-btn" type="button" aria-label="关闭错误" @click="chat.error.value = ''">
          <Icon name="x" :size="12" />
        </button>
      </div>
      <div v-if="attachments.length" class="ws__attachments">
        <span v-for="item in attachments" :key="item.attachment_id" class="ws__attachment">
          {{ item.filename }}
          <button
            type="button"
            class="ws__attachment-x"
            :aria-label="`移除 ${item.filename}`"
            @click="removeAttachment(item.attachment_id)"
          >
            <Icon name="x" :size="10" />
          </button>
        </span>
      </div>
      <div class="ws__inputrow">
        <input
          ref="attachInput"
          type="file"
          accept=".csv,.tsv"
          class="ws__attach-input"
          @change="onAttachment"
        />
        <button
          class="btn btn--ghost ws__attach"
          type="button"
          :title="supportsAttachments ? '上传 CSV/TSV，用于 gaxis 出图' : '当前对话后端不支持上传附件'"
          :disabled="uploading || !supportsAttachments"
          @click="pickAttachment"
        >
          <Icon :name="uploading ? 'refresh-cw' : 'upload'" :size="14" />
        </button>
        <textarea
          v-model="input"
          class="input ws__input"
          rows="2"
          aria-label="消息输入框"
          placeholder="输入消息，Enter 发送，Shift+Enter 换行"
          @keydown.enter="onEnter"
        />
        <button
          v-if="chat.streaming.value"
          class="btn btn--danger ws__send"
          type="button"
          title="停止"
          @click="chat.stopStreaming()"
        >
          <Icon name="square" :size="14" />
        </button>
        <button
          v-else
          class="btn btn--primary ws__send"
          type="button"
          title="发送"
          :disabled="(!input.trim() && !attachments.length) || uploading"
          @click="submit"
        >
          <Icon name="send" :size="14" />
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ws {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  background: var(--panel);
  color: var(--text-1);
}
.ws__bar {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  padding: var(--sp-2) var(--sp-3);
  min-height: 44px;
  border-bottom: 1px solid var(--border);
}
.ws__more-btn[aria-expanded='true'] {
  background: var(--surface-hover);
  color: var(--text-1);
}
.ws__more {
  position: absolute;
  top: calc(100% - 4px);
  right: var(--sp-3);
  z-index: 20;
  display: grid;
  gap: 8px;
  width: min(260px, calc(100% - 24px));
  max-height: 60vh;
  overflow-y: auto;
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--panel);
  box-shadow: var(--shadow-pop);
}
.ws__more-section {
  display: grid;
  gap: 2px;
}
.ws__more-label {
  padding: 2px 4px;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}
.ws__more-item {
  padding: 6px 8px;
  border: 0;
  border-radius: var(--r-ctl);
  background: transparent;
  color: var(--text-2);
  font: inherit;
  font-size: var(--fs-sm);
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ws__more-item:hover:not(:disabled) {
  background: var(--surface-hover);
  color: var(--text-1);
}
.ws__more-item.is-active {
  background: var(--accent-soft);
  color: var(--text-1);
}
.ws__more-item:disabled {
  color: var(--text-4);
  cursor: not-allowed;
}
.ws__more-meta {
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
  color: var(--text-3);
  font-size: var(--fs-2xs);
}
.ws__title {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  gap: var(--sp-1);
  font-size: var(--fs-label);
  font-weight: 600;
  color: var(--text-1);
  white-space: nowrap;
}
.ws__title svg {
  color: var(--accent);
}
.ws__backend {
  max-width: 150px;
  min-width: 0;
  flex: 0 1 auto;
  font-size: var(--fs-caption);
  padding: 2px var(--sp-2);
}
.ws__sessions {
  max-width: 120px;
  min-width: 0;
  flex: 0 1 auto;
  font-size: var(--fs-caption);
  padding: 2px var(--sp-2);
}
.ws__runtime {
  font-size: var(--fs-caption);
  color: var(--text-3);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  padding: 0 var(--sp-1);
}
.ws__spacer {
  flex: 1;
}
.ws__feed {
  flex: 1;
  overflow-y: auto;
  padding: var(--sp-3);
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  scroll-behavior: smooth;
}
.ws__empty {
  margin: auto;
  text-align: center;
  color: var(--text-3);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--sp-2);
  max-width: 340px;
}
.ws__empty-title {
  margin: 0;
  font-size: var(--fs-body);
  font-weight: 600;
  color: var(--text-1);
}
.ws__empty-sub {
  margin: 0;
  line-height: 1.6;
}
.ws__limits {
  list-style: none;
  margin: var(--sp-2) 0 0;
  padding: var(--sp-2) var(--sp-3);
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
  text-align: left;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: var(--surface-soft);
  font-size: var(--fs-caption);
}
.ws__limits li {
  display: flex;
  align-items: flex-start;
  gap: var(--sp-2);
  line-height: 1.5;
}
.ws__limits svg {
  flex-shrink: 0;
  margin-top: 2px;
  color: var(--text-3);
}
.ws__starters {
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
  margin-top: var(--sp-2);
}
.ws__starter {
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-2);
  border-radius: var(--r-ctl);
  padding: var(--sp-2) var(--sp-3);
  cursor: pointer;
  font-size: var(--fs-label);
}
.ws__starter:hover {
  border-color: var(--control-border-hover);
  background: var(--surface-hover);
}
.ws__msg {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ws__msg--user {
  align-items: flex-end;
}
.ws__bubble {
  max-width: 88%;
  border-radius: var(--r-card);
  padding: var(--sp-2) var(--sp-3);
  font-size: var(--fs-body);
  line-height: 1.55;
  word-break: break-word;
}
.ws__bubble--user {
  background: var(--accent);
  color: var(--on-accent);
  white-space: pre-wrap;
}
.ws__bubble--assistant {
  background: var(--surface);
  border: 1px solid var(--border);
  align-self: flex-start;
  max-width: 100%;
}
.ws__md :deep(p) {
  margin: 0 0 var(--sp-2);
}
.ws__md :deep(p:last-child) {
  margin-bottom: 0;
}
.ws__md :deep(pre) {
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  padding: var(--sp-2);
  overflow-x: auto;
  font-family: var(--font-mono);
  font-size: var(--fs-caption);
}
.ws__md :deep(code) {
  font-family: var(--font-mono);
  font-size: 0.92em;
  background: var(--code-bg);
  border-radius: var(--r-sm);
  padding: 0 3px;
}
.ws__md :deep(pre code) {
  background: none;
  padding: 0;
}
.ws__md :deep(.md-table-wrap) {
  max-width: 100%;
  overflow-x: auto;
  margin: 0 0 var(--sp-2);
}
.ws__md :deep(.md-table-wrap:last-child) {
  margin-bottom: 0;
}
.ws__md :deep(table) {
  border-collapse: collapse;
  font-size: var(--fs-caption);
}
.ws__md :deep(th),
.ws__md :deep(td) {
  border: 1px solid var(--border);
  padding: 2px var(--sp-2);
}
.ws__md :deep(a) {
  color: var(--link);
}
.ws__md :deep(h3),
.ws__md :deep(h4),
.ws__md :deep(h5),
.ws__md :deep(h6) {
  margin: var(--sp-2) 0 var(--sp-1);
  font-size: var(--fs-body);
}
.ws__md :deep(ul),
.ws__md :deep(ol) {
  margin: 0 0 var(--sp-2);
  padding-left: var(--sp-5);
}
.ws__thinking summary,
.ws__tool summary {
  cursor: pointer;
  color: var(--text-3);
  font-size: var(--fs-caption);
  display: flex;
  gap: var(--sp-2);
  align-items: center;
}
.ws__thinking-body {
  color: var(--text-3);
  font-size: var(--fs-caption);
  white-space: pre-wrap;
  border-left: 2px solid var(--border);
  padding-left: var(--sp-2);
  margin-top: var(--sp-1);
}
.ws__tools {
  display: flex;
  flex-direction: column;
  gap: var(--sp-1);
}
.ws__tool-running {
  color: var(--st-running-text);
  font-size: var(--fs-caption);
}
.ws__tool-pre {
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  padding: var(--sp-2);
  font-family: var(--font-mono);
  font-size: var(--fs-caption);
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 180px;
  overflow: auto;
}
.ws__taskref {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-1);
  color: var(--link);
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  padding: 1px var(--sp-2);
  font-size: var(--fs-caption);
  align-self: flex-start;
}
.ws__composer {
  border-top: 1px solid var(--border);
  padding: var(--sp-2) var(--sp-3);
  display: flex;
  flex-direction: column;
  gap: var(--sp-2);
}
.ws__status-row {
  display: flex;
  align-items: center;
  gap: var(--sp-2);
  flex-wrap: wrap;
}
.ws__queue {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  color: var(--st-await-text);
  font-size: var(--fs-caption);
}
.ws__queue-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--st-await-dot);
  animation: ws-pulse 1.2s infinite;
}
.ws__phase {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 1px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-faint);
  color: var(--st-running-text);
  font-size: var(--fs-2xs);
}
.ws__phase-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--st-running-dot);
  animation: ws-pulse 1.2s infinite;
}
@keyframes ws-pulse {
  50% {
    opacity: 0.3;
  }
}
.ws__ctx {
  align-self: flex-start;
  border: 1px solid var(--border);
  background: var(--surface-faint);
  color: var(--text-3);
  border-radius: 999px;
  padding: 1px var(--sp-2);
  font-size: var(--fs-caption);
  cursor: pointer;
}
.ws__ctx--on {
  color: var(--accent);
  border-color: var(--accent-line);
}
.ws__ctx--dim {
  opacity: 0.65;
  border-style: dashed;
}
.ws__error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
  background: var(--st-fail-bg);
  border: 1px solid var(--st-fail-line);
  color: var(--st-fail-text);
  border-radius: var(--r-ctl);
  padding: var(--sp-1) var(--sp-2);
  font-size: var(--fs-caption);
}
.ws__inputrow {
  display: flex;
  gap: var(--sp-2);
  align-items: flex-end;
}
.ws__input {
  flex: 1;
  resize: none;
  font-size: var(--fs-body);
}
.ws__send {
  flex-shrink: 0;
}
.ws__loading {
  text-align: center;
  font-size: var(--fs-caption);
}
.ws__attach-input {
  display: none;
}
.ws__attach {
  flex: 0 0 auto;
  width: 34px;
  padding: 0;
}
.ws__attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 0 0 6px;
}
.ws__attachment {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 100%;
  padding: 2px 6px;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--surface-faint);
  color: var(--text-2);
  font-size: var(--fs-2xs);
}
.ws__attachment-x {
  display: inline-grid;
  place-items: center;
  border: 0;
  background: transparent;
  color: var(--text-4);
  cursor: pointer;
  padding: 0;
}

</style>
