<script setup lang="ts">
/**
 * 设置弹层：FOLIO / FOLIO NIGHT 视觉主题卡 + 跟随系统 + 第三方主题（管理员）+ 表格密度。
 * 顶栏账户菜单或侧栏底部「设置」打开；Esc / 点遮罩关闭。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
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

const {
  preference,
  resolved: resolvedTheme,
  builtins,
  installed,
  setTheme,
  refreshThemes,
} = useTheme()
const toast = useToast()
const panel = ref<HTMLElement | null>(null)
const closeBtn = ref<HTMLButtonElement | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const installError = ref('')
const themeToDelete = ref<ThemeInfo | null>(null)
const deletingTheme = ref(false)
const density = ref<Density>(readDensity())
let previousFocus: HTMLElement | null = null
let unmounted = false

const isSystem = computed(() => preference.value === 'system')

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
  if (
    event.key !== 'Escape' ||
    !props.open ||
    themeToDelete.value !== null ||
    event.defaultPrevented
  ) {
    return
  }
  event.preventDefault()
  event.stopPropagation()
  requestClose()
}

watch(
  () => props.open,
  async (isOpen) => {
    if (isOpen) {
      installError.value = ''
      density.value = readDensity()
      previousFocus =
        typeof document !== 'undefined' &&
        typeof HTMLElement !== 'undefined' &&
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null
      await nextTick()
      if (unmounted || !props.open) return
      closeBtn.value?.focus()
    } else {
      themeToDelete.value = null
      previousFocus?.focus?.({ preventScroll: true })
      previousFocus = null
    }
  },
)

watch(
  () => props.canManageThemes,
  (allowed) => {
    if (!allowed) themeToDelete.value = null
  },
)

onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => {
  unmounted = true
  previousFocus = null
  window.removeEventListener('keydown', onKey)
})

function openInstall() {
  if (!props.canManageThemes || uploading.value) return
  installError.value = ''
  fileInput.value?.click()
}

async function onFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  if (!props.canManageThemes || uploading.value) {
    input.value = ''
    return
  }
  uploading.value = true
  installError.value = ''
  try {
    const installedTheme = await api.installTheme(file)
    if (unmounted) return
    await refreshThemes(installedTheme.id)
    if (unmounted) return
    setTheme(installedTheme.id)
    toast.ok(`主题已安装：${installedTheme.name}`)
  } catch (error) {
    if (unmounted) return
    installError.value = error instanceof Error ? error.message : '主题安装失败'
  } finally {
    if (!unmounted) uploading.value = false
    input.value = ''
  }
}

function removeTheme(theme: ThemeInfo) {
  if (!props.canManageThemes || deletingTheme.value) return
  themeToDelete.value = theme
}

async function confirmRemoveTheme() {
  const theme = themeToDelete.value
  if (!props.canManageThemes || !theme || deletingTheme.value) return
  deletingTheme.value = true
  try {
    await api.deleteTheme(theme.id)
    if (unmounted) return
    if (resolvedTheme.value === theme.id || preference.value === theme.id) {
      setTheme('light')
    }
    await refreshThemes()
    if (unmounted) return
    toast.ok(`已删除主题：${theme.name}`)
    themeToDelete.value = null
  } catch (error) {
    if (unmounted) return
    toast.err(error instanceof Error ? error.message : '主题删除失败')
  } finally {
    if (!unmounted) deletingTheme.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="requestClose" />
      <div
        ref="panel"
        class="modal modal--settings"
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-title"
      >
        <div class="modal__head">
          <div>
            <div class="overline overline--accent">外观与偏好</div>
            <h2 id="settings-title" class="modal__title">控制台设置</h2>
          </div>
          <button
            ref="closeBtn"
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
          <div class="theme-preview-grid" role="radiogroup" aria-label="内置主题">
            <button
              v-for="theme in builtins"
              :key="theme.id"
              type="button"
              role="radio"
              :aria-checked="!isSystem && resolvedTheme === theme.id"
              class="theme-card"
              :class="[
                `theme-card--${theme.id}`,
                { 'is-active': !isSystem && resolvedTheme === theme.id },
              ]"
              @click="pick(theme.id)"
            >
              <div class="theme-card__specimen" aria-hidden="true">
                <div class="theme-card__bar">
                  <span class="theme-card__dot" />
                  <span class="theme-card__rule" />
                </div>
                <div class="theme-card__headline">Aa</div>
                <div class="theme-card__lines">
                  <span />
                  <span />
                </div>
              </div>
              <div class="theme-card__meta">
                <div>
                  <strong>{{ theme.name }}</strong>
                  <small>{{ theme.description }}</small>
                </div>
                <Icon :name="theme.id === 'dark' ? 'moon' : 'sun'" :size="14" />
              </div>
            </button>
          </div>

          <button
            type="button"
            class="theme-system-row"
            :class="{ 'is-active': isSystem }"
            :aria-pressed="isSystem"
            @click="pick('system')"
          >
            <Icon name="monitor" :size="15" />
            <span class="theme-choice__text">
              <strong>跟随系统</strong>
              <small>按操作系统浅色 / 深色偏好自动切换 FOLIO 与 FOLIO NIGHT</small>
            </span>
            <Icon v-if="isSystem" name="check" :size="15" />
          </button>

          <div v-if="installed.length" class="theme-choices theme-choices--third">
            <div v-for="theme in installed" :key="theme.id" class="theme-choice-row">
              <button
                type="button"
                role="radio"
                :aria-checked="!isSystem && resolvedTheme === theme.id"
                class="theme-choice"
                :class="{ 'is-active': !isSystem && resolvedTheme === theme.id }"
                @click="pick(theme.id)"
              >
                <span class="theme-choice__swatch" :style="{ background: theme.swatch }" />
                <span class="theme-choice__text">
                  <strong>
                    {{ theme.name }}
                    <span class="theme-choice__badge">第三方</span>
                  </strong>
                  <small>{{ theme.description || theme.author || '自定义主题' }}</small>
                </span>
                <Icon name="grid" :size="14" />
              </button>
              <button
                v-if="canManageThemes"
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
              {{ uploading ? '安装中…' : '安装第三方主题包' }}
            </button>
            <input
              ref="fileInput"
              type="file"
              accept=".zip,application/zip"
              hidden
              @change="onFile"
            />
            <p class="settings-note">
              管理员可安装全局主题；zip 须含 <code>theme.json</code> 与
              <code>theme.css</code>，仅允许本地 CSS，禁止外联资源。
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
          <div class="settings-block__label">本地性声明</div>
          <p class="settings-note">
            <Icon name="shield" :size="14" />
            <span>数据不出本地网络（ADR-16）；字体与图标全部本地自托管，分析、报告与证据链均在本机完成。</span>
          </p>
        </div>

        <div class="settings-block">
          <div class="settings-block__label">界面说明</div>
          <p class="settings-note">
            <Icon name="info" :size="14" />
            <span>
              语言设置见 <code>[ui] language</code>（或环境变量
              <code>BACMAP_LANG</code>）；按 <code>⌘K</code> / <code>Ctrl K</code> 随时唤起命令面板。
            </span>
          </p>
        </div>

        <p class="settings-version mono">bacmap v{{ version || '—' }}</p>
      </div>
    </template>
  </Teleport>
  <ConfirmDialog
    :open="open && !!themeToDelete"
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
.theme-preview-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.theme-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--surface);
  color: var(--text-1);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out);
}

.theme-card:hover {
  border-color: var(--border-strong);
}

.theme-card.is-active {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--focus-ring);
}

.theme-card__specimen {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border-radius: 8px;
  border: 1px solid rgba(128, 120, 104, 0.24);
}

.theme-card--light .theme-card__specimen {
  background: #f6f3ec;
  color: #16150f;
}

.theme-card--dark .theme-card__specimen {
  background: #121110;
  color: #f2ede3;
}

.theme-card__bar {
  display: flex;
  align-items: center;
  gap: 6px;
}

.theme-card__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
}

.theme-card--light .theme-card__dot {
  background: #b4371f;
}

.theme-card--dark .theme-card__dot {
  background: #f0704f;
}

.theme-card__rule {
  flex: 1;
  height: 1px;
  background: currentColor;
  opacity: 0.16;
}

.theme-card__headline {
  font-family: var(--font-display);
  font-size: 28px;
  font-weight: 500;
  line-height: 1;
  letter-spacing: -0.02em;
}

.theme-card__lines {
  display: grid;
  gap: 4px;
}

.theme-card__lines span {
  display: block;
  height: 3px;
  border-radius: 2px;
  background: currentColor;
  opacity: 0.2;
}

.theme-card__lines span:last-child {
  width: 62%;
  opacity: 0.12;
}

.theme-card__meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 0 2px;
}

.theme-card__meta strong {
  display: block;
  font-size: var(--fs-sm);
  font-weight: 600;
  color: var(--text-1);
}

.theme-card__meta small {
  display: block;
  font-size: 11px;
  color: var(--text-3);
}

.theme-card__meta .icon {
  color: var(--text-3);
}

.theme-card.is-active .theme-card__meta .icon {
  color: var(--accent);
}

.theme-system-row {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  margin-top: 8px;
  padding: 9px 12px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  color: var(--text-2);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}

.theme-system-row:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
}

.theme-system-row.is-active {
  border-color: var(--accent);
  background: var(--accent-soft);
  color: var(--text-1);
}

.theme-system-row .icon:last-child {
  margin-left: auto;
  color: var(--accent);
}

.theme-choices--third {
  margin-top: 10px;
}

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
  margin-top: 12px;
  display: grid;
  gap: 8px;
}

.theme-install .settings-note {
  display: block;
}
</style>
