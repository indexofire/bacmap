<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import Icon from './Icon.vue'
import { entityRoutePath, isSafeInternalRoute } from '../lib/agui'
import { consoleBase, consoleRootPath } from '../lib/navigation'
import { useAuth } from '../composables/useAuth'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import type { ChatUiActionCard } from '../types'

const NON_SPA_PREFIXES = ['/api/', '/static/', '/reports/', '/gvixb/'] as const

const props = defineProps<{ card: ChatUiActionCard }>()
const router = useRouter()
const { openTaskDrawer } = useTaskDrawer()
const { role, hasPermission, fullAccess } = useAuth()

const canSubmit = computed(() => hasPermission('task.submit'))
const canCurate = computed(
  () =>
    canSubmit.value &&
    (fullAccess.value || (role.value !== '' && role.value !== 'user')),
)

function normalizeSpaRoute(raw: string): string | null {
  const trimmed = raw.trim()
  if (!isSafeInternalRoute(trimmed)) return null
  let parsed: URL
  try {
    parsed = new URL(trimmed, 'http://bacmap.local')
  } catch {
    return null
  }
  if (parsed.origin !== 'http://bacmap.local') return null
  let pathname = parsed.pathname
  const base = typeof window !== 'undefined' ? consoleBase() : '/console'
  const rootPath = typeof window !== 'undefined' ? consoleRootPath() : '/console/'
  if (pathname === base || pathname === rootPath) {
    pathname = '/'
  } else if (pathname.startsWith(rootPath)) {
    pathname = `/${pathname.slice(rootPath.length)}`
  }
  if (
    NON_SPA_PREFIXES.some(
      (prefix) => pathname === prefix.slice(0, -1) || pathname.startsWith(prefix),
    )
  ) {
    return null
  }
  const candidate = `${pathname}${parsed.search}${parsed.hash}`
  if (typeof router.resolve === 'function') {
    const resolved = router.resolve(candidate)
    if (
      resolved &&
      Array.isArray(resolved.matched) &&
      (!resolved.matched.length || resolved.name === 'not-found')
    ) {
      return null
    }
  }
  return candidate
}

const targetRoute = computed<string | null>(() => {
  if (props.card.action === 'ui_navigate') {
    const raw = typeof props.card.route === 'string' ? props.card.route : ''
    return normalizeSpaRoute(raw)
  }
  if (props.card.action === 'ui_open_entity') {
    if (typeof props.card.route === 'string') {
      const normalized = normalizeSpaRoute(props.card.route)
      if (normalized) return normalized
    }
    const fallback = entityRoutePath(props.card.entity_type ?? '', props.card.entity_id ?? '')
    return fallback ? normalizeSpaRoute(fallback) : null
  }
  return null
})

const canExecute = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') {
    const kind = props.card.task_type ?? 'analyze'
    if (kind === 'curate') return canCurate.value
    if (kind === 'analyze') return canSubmit.value
    return false
  }
  return targetRoute.value !== null
})

const disabledReason = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') {
    const kind = props.card.task_type ?? 'analyze'
    if (kind !== 'analyze' && kind !== 'curate') return '不支持的任务类型'
    if (kind === 'curate' && !canCurate.value) return '当前账号无权提交 curate 任务'
    if (!canSubmit.value) return '当前账号无提交任务权限'
  }
  return '无效或不受支持的站内路由'
})

const iconName = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') return 'sliders'
  return 'arrow-up-right'
})

const kickerLabel = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') return '任务预填'
  if (props.card.action === 'ui_open_entity') return '实体跳转'
  return '站内导航'
})

const subtitle = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') {
    const kind = props.card.task_type === 'curate' ? 'curate' : 'analyze'
    const scopeKeys =
      props.card.scope && typeof props.card.scope === 'object'
        ? Object.keys(props.card.scope)
        : []
    return scopeKeys.length ? `预填 ${kind} 任务（${scopeKeys.join(', ')}）` : `预填 ${kind} 任务`
  }
  if (props.card.action === 'ui_open_entity' && props.card.entity_type) {
    return `${props.card.entity_type}${props.card.entity_id ? ` · ${props.card.entity_id}` : ''}`
  }
  return targetRoute.value ?? '无效站内目标'
})

function execute() {
  if (!canExecute.value) return
  if (props.card.action === 'ui_prefill_task_drawer') {
    openTaskDrawer({
      taskType: props.card.task_type === 'curate' ? 'curate' : 'analyze',
      scope: props.card.scope,
    })
    return
  }
  const routePath = targetRoute.value
  if (!routePath) return
  if (
    props.card.action === 'ui_navigate' &&
    props.card.query &&
    Object.keys(props.card.query).length > 0
  ) {
    const parsed = new URL(routePath, 'http://bacmap.local')
    const mergedQuery: Record<string, string | string[]> = {}
    for (const [k, v] of parsed.searchParams.entries()) {
      const existing = mergedQuery[k]
      if (existing === undefined) mergedQuery[k] = v
      else if (Array.isArray(existing)) existing.push(v)
      else mergedQuery[k] = [existing, v]
    }
    for (const [k, v] of Object.entries(props.card.query)) {
      mergedQuery[k] = v
    }
    void router.push({
      path: parsed.pathname,
      query: mergedQuery,
      hash: parsed.hash || undefined,
    })
  } else {
    void router.push(routePath)
  }
}
</script>

<template>
  <div class="ui-act">
    <button
      class="ui-act__btn"
      type="button"
      :disabled="!canExecute"
      :title="canExecute ? subtitle : disabledReason"
      @click="execute"
    >
      <span class="ui-act__copy">
        <span class="overline overline--accent ui-act__kicker">{{ kickerLabel }}</span>
        <span class="ui-act__label">{{ card.label || '打开页面' }}</span>
        <span class="ui-act__sub mono">{{ subtitle }}</span>
      </span>
      <span class="ui-act__icon"><Icon :name="iconName" :size="14" /></span>
    </button>
  </div>
</template>

<style scoped>
.ui-act {
  margin: var(--sp-2) 0;
  align-self: flex-start;
  max-width: 100%;
}
.ui-act__btn {
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-4);
  min-width: min(260px, 100%);
  max-width: 100%;
  padding: 10px 14px;
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  border-radius: var(--r-card);
  background: var(--surface);
  color: var(--text-1);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    background-color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out);
}
.ui-act__btn:hover:not(:disabled) {
  background: var(--surface-hover);
  border-color: var(--border-strong);
  border-left-color: var(--accent);
}
.ui-act__btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.ui-act__copy {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.ui-act__kicker {
  font-size: 10px;
}
.ui-act__label {
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 520;
  letter-spacing: -0.01em;
  line-height: 1.3;
  color: var(--text-1);
}
.ui-act__sub {
  font-size: var(--fs-2xs);
  color: var(--text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ui-act__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  flex-shrink: 0;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--panel);
  color: var(--accent);
  transition:
    transform var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out);
}
.ui-act__btn:hover:not(:disabled) .ui-act__icon {
  border-color: var(--accent-line);
  transform: translate(1px, -1px);
}
</style>
