import { computed, ref } from 'vue'
import { api } from '../api'
import { appUrl } from '../lib/format'
import { BUILTIN_THEMES, BUILTIN_THEME_IDS } from '../themes'
import type { ThemeInfo } from '../types'

export type ThemePreference = string
export type ResolvedTheme = string

const STORAGE_KEY = 'bacmap-theme'
const SCHEME_KEY = 'bacmap-theme-scheme'
// 报告页是服务端注入主题的独立 HTML（sandbox CSP 禁脚本）：把控制台主题
// 同步到 cookie，直接访问 /samples/{id}/report 也能跟随当前主题。
const THEME_COOKIE = 'bacmap-theme'
const VALID_ID = /^[a-z][a-z0-9-]{1,31}$/
const preference = ref<ThemePreference>('dark')
const installed = ref<ThemeInfo[]>([])
const systemDark = ref(true)
const cssRevision = ref(0)
let initialized = false
const loadedCss = new Map<string, HTMLLinkElement>()

const themes = computed<ThemeInfo[]>(() =>
  [...BUILTIN_THEMES, ...installed.value].sort(
    (a, b) => a.order - b.order || a.id.localeCompare(b.id),
  ),
)

function normalize(value: string | null): ThemePreference {
  if (!value) return 'dark'
  if (value === 'system' || VALID_ID.test(value)) return value
  return 'dark'
}

function resolveTheme(): ResolvedTheme {
  if (preference.value === 'system') return systemDark.value ? 'dark' : 'light'
  return preference.value
}

function themeInfo(id: string): ThemeInfo | undefined {
  return themes.value.find((theme) => theme.id === id)
}

function schemeFor(id: string): 'dark' | 'light' | null {
  const info = themeInfo(id)
  if (info) return info.colorScheme
  if (id === 'dark') return 'dark'
  if (id === 'light' || id === 'gray' || id === 'mist') return 'light'
  return null
}

let cssCacheBust = 0

function evictThemeCss(id: string): void {
  const existing = loadedCss.get(id)
  if (existing) {
    existing.remove()
    loadedCss.delete(id)
  }
}

/** Installed themes are loaded as same-origin CSS by id. */
function ensureThemeCss(id: string): void {
  if (BUILTIN_THEME_IDS.has(id) || id === 'system') return
  if (loadedCss.has(id)) return
  const link = document.createElement('link')
  link.rel = 'stylesheet'
  const versionParam = cssCacheBust > 0 ? `?v=${cssCacheBust}` : ''
  link.href = appUrl(`/api/v1/themes/${encodeURIComponent(id)}/theme.css${versionParam}`)
  link.dataset.themeCss = id
  link.addEventListener('load', () => {
    if (loadedCss.get(id) !== link) return
    cssRevision.value += 1
    applyTheme()
  })
  link.addEventListener('error', () => {
    if (loadedCss.get(id) !== link) return
    link.remove()
    loadedCss.delete(id)
    if (resolveTheme() === id) {
      preference.value = 'dark'
      try {
        localStorage.setItem(STORAGE_KEY, 'dark')
      } catch {
        // ignore storage failures
      }
      applyTheme()
    }
  })
  document.head.appendChild(link)
  loadedCss.set(id, link)
}

function applyTheme() {
  const resolved = resolveTheme()
  ensureThemeCss(resolved)
  document.documentElement.dataset.theme = resolved
  const scheme = schemeFor(resolved)
  if (scheme) {
    document.documentElement.style.colorScheme = scheme
    try {
      localStorage.setItem(SCHEME_KEY, scheme)
    } catch {
      // localStorage 不可用时仅当前会话生效。
    }
  } else {
    document.documentElement.style.removeProperty('color-scheme')
  }
  try {
    document.cookie = `${THEME_COOKIE}=${encodeURIComponent(resolved)}; path=/; max-age=31536000; SameSite=Lax`
  } catch {
    // cookie 不可用时报告退回默认暗色主题。
  }
}

async function loadInstalledThemes(reloadId?: string): Promise<void> {
  try {
    const result = await api.listThemes()
    installed.value = result.items
      .filter((theme) => VALID_ID.test(theme.id) && !BUILTIN_THEME_IDS.has(theme.id))
      .sort((a, b) => a.order - b.order || a.id.localeCompare(b.id))
    const activeIds = new Set(installed.value.map((t) => t.id))
    for (const id of [...loadedCss.keys()]) {
      if (!activeIds.has(id) || (reloadId && id === reloadId)) evictThemeCss(id)
    }
    cssCacheBust += 1
    if (
      preference.value !== 'system' &&
      !themes.value.some((theme) => theme.id === preference.value)
    ) {
      preference.value = 'dark'
      try {
        localStorage.setItem(STORAGE_KEY, preference.value)
      } catch {
        // ignore storage failures
      }
    }
    applyTheme()
  } catch {
    // 主题目录不可用不应阻断控制台；保留内置主题和当前选择。
  }
}

export function initTheme(): void {
  if (initialized) return
  initialized = true
  try {
    preference.value = normalize(localStorage.getItem(STORAGE_KEY))
  } catch {
    preference.value = 'dark'
  }
  if (typeof window !== 'undefined' && window.matchMedia) {
    const media = window.matchMedia('(prefers-color-scheme: dark)')
    systemDark.value = media.matches
    media.addEventListener('change', (event) => {
      systemDark.value = event.matches
      if (preference.value === 'system') applyTheme()
    })
  }
  applyTheme()
  void loadInstalledThemes()
}

export function useTheme() {
  initTheme()
  const resolved = computed<ResolvedTheme>(() => resolveTheme())

  function setTheme(next: ThemePreference) {
    if (next !== 'system' && !VALID_ID.test(next)) return
    preference.value = next
    try {
      localStorage.setItem(STORAGE_KEY, next)
    } catch {
      // localStorage 不可用时仅当前会话生效。
    }
    applyTheme()
  }

  function toggle() {
    const order = themes.value.map((theme) => theme.id)
    if (!order.length) return
    const current = order.indexOf(resolved.value)
    setTheme(order[(current + 1) % order.length])
  }

  return {
    preference,
    resolved,
    cssRevision,
    themes,
    installed,
    builtins: BUILTIN_THEMES,
    setTheme,
    toggle,
    refreshThemes: loadInstalledThemes,
  }
}
