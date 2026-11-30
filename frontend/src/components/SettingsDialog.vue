<script setup lang="ts">
/**
 * 设置弹层：主题切换（与顶栏旧下拉同一套 token）+ 界面语言提示 + 关于信息。
 * 侧栏底部「设置」按钮打开；Esc / 点遮罩关闭。
 */
import { onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from './Icon.vue'
import { useTheme } from '../composables/useTheme'
import { applyDensity, readDensity, type Density } from '../lib/prefs'

const props = defineProps<{ open: boolean; version?: string }>()
const emit = defineEmits<{ close: [] }>()

const { resolved: resolvedTheme, setTheme } = useTheme()
const themes = [
  { id: 'dark', label: 'INK', hint: '暗色仪器', icon: 'moon' },
  { id: 'light', label: 'PAPER', hint: '浅色文档', icon: 'sun' },
  { id: 'gray', label: 'CONCRETE', hint: '瑞士灰', icon: 'grid' },
] as const

const panel = ref<HTMLElement | null>(null)
const density = ref<Density>(readDensity())
function pickDensity(value: Density) {
  density.value = value
  applyDensity(value)
}

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' && props.open) emit('close')
}
onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))

function pick(id: 'dark' | 'light' | 'gray') {
  setTheme(id)
}
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="emit('close')" />
      <div ref="panel" class="modal modal--settings" role="dialog" aria-modal="true" aria-labelledby="settings-title">
        <div class="modal__head">
          <h2 id="settings-title" class="modal__title">设置</h2>
          <button class="icon-btn" type="button" aria-label="关闭" @click="emit('close')">
            <Icon name="x" :size="15" />
          </button>
        </div>

        <div class="settings-block">
          <div class="settings-block__label">主题</div>
          <div class="theme-choices" role="radiogroup" aria-label="主题">
            <button
              v-for="t in themes"
              :key="t.id"
              type="button"
              role="radio"
              :aria-checked="resolvedTheme === t.id"
              class="theme-choice"
              :class="{ 'is-active': resolvedTheme === t.id }"
              @click="pick(t.id)"
            >
              <span class="theme-choice__swatch" :class="`theme-menu__swatch--${t.id}`" />
              <span class="theme-choice__text">
                <strong>{{ t.label }}</strong>
                <small>{{ t.hint }}</small>
              </span>
              <Icon :name="t.icon" :size="14" />
            </button>
          </div>
        </div>

        <div class="settings-block">
          <div class="settings-block__label">表格密度</div>
          <div class="segmented" role="radiogroup" aria-label="表格密度">
            <button
              type="button"
              role="radio"
              :aria-checked="density === 'comfortable'"
              class="segmented__item"
              :class="{ 'is-active': density === 'comfortable' }"
              @click="pickDensity('comfortable')"
            >
              舒适
            </button>
            <button
              type="button"
              role="radio"
              :aria-checked="density === 'compact'"
              class="segmented__item"
              :class="{ 'is-active': density === 'compact' }"
              @click="pickDensity('compact')"
            >
              紧凑
            </button>
          </div>
        </div>

        <div class="settings-block">
          <div class="settings-block__label">本地性</div>
          <p class="settings-note">
            <Icon name="shield" :size="14" />
            数据不出本地网络（ADR-16）；分析、报告与证据链都在本机完成。
          </p>
        </div>

        <div class="settings-block">
          <div class="settings-block__label">界面</div>
          <p class="settings-note">
            <Icon name="info" :size="14" />
            <span>
              界面语言见 <code>[ui] language</code>（或环境变量
              <code>BACMAP_LANG</code>）；侧栏可用标题栏右侧按钮折叠为纯图标。
            </span>
          </p>
        </div>

        <p class="settings-version mono">bacmap v{{ version || '—' }}</p>
      </div>
    </template>
  </Teleport>
</template>
