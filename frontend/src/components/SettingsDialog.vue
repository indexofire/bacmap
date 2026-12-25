<script setup lang="ts">
/**
 * 设置弹层：主题切换 + 第三方主题安装（管理员）+ 界面语言提示 + 关于信息。
 * 侧栏底部「设置」按钮打开；Esc / 点遮罩关闭。
 */
import { onBeforeUnmount, onMounted, ref } from 'vue'
import ConfirmDialog from './ConfirmDialog.vue'
import Icon from './Icon.vue'
import { api } from '../api'
import { useTheme } from '../composables/useTheme'
import { useToast } from '../composables/useToast'
import { applyDensity, readDensity, type Density } from '../lib/prefs'
import type { ThemeInfo } from '../types'

const props = defineProps<{
  open: boolean
  version?: string
  canManageThemes?: boolean
}>()
const emit = defineEmits<{ close: [] }>()

const { resolved: resolvedTheme, themes, setTheme, refreshThemes } = useTheme()
const toast = useToast()
const panel = ref<HTMLElement | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const installError = ref('')
const themeToDelete = ref<ThemeInfo | null>(null)
const deletingTheme = ref(false)
const density = ref<Density>(readDensity())

const THEME_ICONS: Record<string, string> = {
  dark: 'moon',
  light: 'sun',
  gray: 'grid',
  mist: 'layers',
}

function iconFor(theme: ThemeInfo): string {
  return THEME_ICONS[theme.id] ?? 'grid'
}

function pick(id: string) {
  setTheme(id)
}

function pickDensity(value: Density) {
  density.value = value
  applyDensity(value)
}

function requestClose() {
  if (uploading.value || deletingTheme.value) return
  emit('close')
}

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' && props.open) requestClose()
}
onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))

function openInstall() {
  installError.value = ''
  fileInput.value?.click()
}

async function onFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  uploading.value = true
  installError.value = ''
  try {
    const installed = await api.installTheme(file)
    await refreshThemes(installed.id)
    setTheme(installed.id)
    toast.ok(`主题已安装：${installed.name}`)
  } catch (error) {
    installError.value = error instanceof Error ? error.message : '主题安装失败'
  } finally {
    uploading.value = false
    input.value = ''
  }
}

function removeTheme(theme: ThemeInfo) {
  themeToDelete.value = theme
}

async function confirmRemoveTheme() {
  const theme = themeToDelete.value
  if (!theme || deletingTheme.value) return
  deletingTheme.value = true
  try {
    await api.deleteTheme(theme.id)
    if (resolvedTheme.value === theme.id) setTheme('dark')
    await refreshThemes()
    toast.ok(`已删除主题：${theme.name}`)
    themeToDelete.value = null
  } catch (error) {
    toast.err(error instanceof Error ? error.message : '主题删除失败')
  } finally {
    deletingTheme.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="requestClose" />
      <div ref="panel" class="modal modal--settings" role="dialog" aria-modal="true" aria-labelledby="settings-title">
        <div class="modal__head">
          <h2 id="settings-title" class="modal__title">设置</h2>
          <button
            class="icon-btn"
            type="button"
            aria-label="关闭"
            :disabled="uploading || deletingTheme"
            @click="requestClose"
          >
            <Icon name="x" :size="15" />
          </button>
        </div>

        <div class="settings-block">
          <div class="settings-block__label">主题</div>
          <div class="theme-choices" role="radiogroup" aria-label="主题">
            <div v-for="theme in themes" :key="theme.id" class="theme-choice-row">
              <button
                type="button"
                role="radio"
                :aria-checked="resolvedTheme === theme.id"
                class="theme-choice"
                :class="{ 'is-active': resolvedTheme === theme.id }"
                @click="pick(theme.id)"
              >
                <span
                  class="theme-choice__swatch"
                  :style="{ background: theme.swatch }"
                />
                <span class="theme-choice__text">
                  <strong>
                    {{ theme.name }}
                    <span v-if="!theme.builtin" class="theme-choice__badge">第三方</span>
                  </strong>
                  <small>{{ theme.description || theme.author || '自定义主题' }}</small>
                </span>
                <Icon :name="iconFor(theme)" :size="14" />
              </button>
              <button
                v-if="canManageThemes && !theme.builtin"
                type="button"
                class="icon-btn theme-choice__remove"
                :aria-label="`删除主题 ${theme.name}`"
                :title="`删除主题 ${theme.name}`"
                @click.stop="removeTheme(theme)"
              >
                <Icon name="trash" :size="14" />
              </button>
            </div>
          </div>

          <div v-if="canManageThemes" class="theme-install">
            <button
              type="button"
              class="btn btn--ghost btn--sm"
              :disabled="uploading"
              @click="openInstall"
            >
              <Icon name="upload" :size="13" />
              {{ uploading ? '安装中…' : '安装第三方主题' }}
            </button>
            <input
              ref="fileInput"
              type="file"
              accept=".zip,application/zip"
              hidden
              @change="onFile"
            />
            <p class="settings-note">
              管理员可安装全局主题；zip 内需包含 <code>theme.json</code> 与
              <code>theme.css</code>，仅允许本地 CSS，不允许外联资源。
            </p>
            <p v-if="installError" class="form-error" role="alert">{{ installError }}</p>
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
  <ConfirmDialog
    :open="!!themeToDelete"
    :title="`删除第三方主题「${themeToDelete?.name || ''}」？`"
    message="删除后该主题将从控制台移除并刷新主题列表。"
    confirm-label="删除主题"
    danger
    :busy="deletingTheme"
    @confirm="confirmRemoveTheme"
    @cancel="themeToDelete = null"
  />
</template>

<style scoped>
.theme-choice-row {
  display: flex;
  align-items: stretch;
  gap: 6px;
}
.theme-choice-row .theme-choice {
  flex: 1;
}
.theme-choice__swatch {
  width: 24px;
  height: 24px;
  flex: none;
  border: 1px solid var(--border-strong);
  border-radius: 7px;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.25);
}
.theme-choice__badge {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 5px;
  border: 1px solid var(--border);
  border-radius: 999px;
  color: var(--text-3);
  font-size: 10px;
  font-weight: 500;
  vertical-align: 1px;
}
.theme-choice__remove {
  align-self: center;
  color: var(--text-4);
}
.theme-install {
  margin-top: 10px;
  display: grid;
  gap: 6px;
}
.theme-install .settings-note {
  display: block;
  margin: 0;
  padding-left: 0;
}
</style>
