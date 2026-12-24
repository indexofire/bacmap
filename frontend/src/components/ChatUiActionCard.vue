<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import Icon from './Icon.vue'
import { entityRoutePath, isSafeInternalRoute } from '../lib/agui'
import { useTaskDrawer } from '../composables/useTaskDrawer'
import type { ChatUiActionCard } from '../types'

const props = defineProps<{ card: ChatUiActionCard }>()
const router = useRouter()
const { openTaskDrawer } = useTaskDrawer()

const targetRoute = computed<string | null>(() => {
  if (props.card.action === 'ui_navigate') {
    const raw = typeof props.card.route === 'string' ? props.card.route.trim() : ''
    return isSafeInternalRoute(raw) ? raw : null
  }
  if (props.card.action === 'ui_open_entity') {
    if (typeof props.card.route === 'string' && isSafeInternalRoute(props.card.route.trim())) {
      return props.card.route.trim()
    }
    return entityRoutePath(props.card.entity_type ?? '', props.card.entity_id ?? '')
  }
  return null
})

const canExecute = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') {
    return !props.card.task_type || props.card.task_type === 'analyze' || props.card.task_type === 'curate'
  }
  return targetRoute.value !== null
})

const iconName = computed(() => {
  if (props.card.action === 'ui_prefill_task_drawer') return 'sliders'
  return 'arrow-up-right'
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
      taskType: props.card.task_type ?? 'analyze',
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
    void router.push({ path: routePath, query: props.card.query })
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
      :title="canExecute ? subtitle : '无效或不受支持的站内路由'"
      @click="execute"
    >
      <span class="ui-act__icon"><Icon :name="iconName" :size="14" /></span>
      <span class="ui-act__copy">
        <span class="ui-act__label">{{ card.label || '打开页面' }}</span>
        <span class="ui-act__sub mono">{{ subtitle }}</span>
      </span>
    </button>
  </div>
</template>

<style scoped>
.ui-act {
  margin: var(--sp-1) 0;
  align-self: flex-start;
  max-width: 100%;
}
.ui-act__btn {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  max-width: 100%;
  padding: var(--sp-2) var(--sp-3);
  border: 1px solid var(--accent-line);
  border-radius: var(--r-ctl);
  background: var(--accent-soft);
  color: var(--text-1);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background-color var(--t-micro) ease-out, border-color var(--t-micro) ease-out;
}
.ui-act__btn:hover:not(:disabled) {
  background: var(--surface-hover);
  border-color: var(--accent);
}
.ui-act__btn:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.ui-act__icon {
  display: inline-flex;
  flex-shrink: 0;
  color: var(--accent);
}
.ui-act__copy {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.ui-act__label {
  font-size: var(--fs-label);
  font-weight: 600;
  color: var(--text-1);
}
.ui-act__sub {
  font-size: var(--fs-2xs);
  color: var(--text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
