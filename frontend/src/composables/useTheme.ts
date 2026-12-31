import { computed, ref } from 'vue'
import { api } from '../api'
import { appUrl } from '../lib/format'
import {
  BUILTIN_THEMES,
  BUILTIN_THEME_IDS,
  LEGACY_THEME_ALIASES,
  RESERVED_THEME_IDS,
} from '../themes'
import type { ThemeInfo } from '../types'

export type ThemePreference = string
export type ResolvedTheme = string

const DEFAULT_THEME = 'light'
const STORAGE_KEY = 'bacmap-theme'
const SCHEME_KEY = 'bacmap-theme-scheme'
// 报告页是服务端注入主题的独立 HTML（sandbox CSP 禁脚本）：把控制台主题
// 同步到 cookie，直接访问 /samples/{id}/report 也能跟随当前主题。
const THEME_COOKIE = 'bacmap-theme'
const VALID_ID = /^[a-z][a-z0-9-]{1,31}$/
const preference = ref<ThemePreference>(DEFAULT_THEME)
const installed = ref<ThemeInfo[]>([])
const systemDark = ref(false)
const cssRevision = ref(0)
let initialized = false
const loadedCss = new Map<string, HTMLLinkElement>()

const themes = computed<ThemeInfo[]>(() =>
  [...BUILTIN_THEMES, ...installed.value].sort(
    (a, b) => a.order - b.order || a.id.localeCompare(b.id),
  ),
)

function mapAlias(value: string): string {
  return LEGACY_THEME_ALIASES[value] ?? value
}

function normalize(value: string | null): ThemePreference {
  if (!value) return DEFAULT_THEME
  if (value === 'system') return 'system'
  if (VALID_ID.test(value)) return mapAlias(value)
  return DEFAULT_THEME
}

function resolveTheme(): ResolvedTheme {
  if (preference.value === 'system') return systemDark.value ? 'dark' : 'light'
  return mapAlias(preference.value)
}

function themeInfo(id: string): ThemeInfo | undefined {
  return themes.value.find((theme) => theme.id === id)
}

function schemeFor(id: string): 'dark' | 'light' | null {
  const mapped = mapAlias(id)
  const info = themeInfo(mapped)
  if (info) return info.colorScheme
  if (mapped === 'dark') return 'dark'
  if (mapped === 'light') return 'light'
  return null
}

let cssCacheBust = 0

function themeCssPathSuffix(id: string): string {
  return `/api/v1/themes/${encodeURIComponent(id)}/theme.css`
}

function findExistingThemeLinks(id: string): HTMLLinkElement[] {
  const suffix = themeCssPathSuffix(id)
  const nodes = document.head.querySelectorAll('link[rel="stylesheet"]')
  const matched: HTMLLinkElement[] = []
  for (const node of nodes) {
    const link = node as HTMLLinkElement
    if (link.dataset?.themeCss === id) {
      matched.push(link)
      continue
    }
    const rawHref = (link.getAttribute?.('href') ?? link.href ?? '').split(/[?#]/, 1)[0]
    if (rawHref.endsWith(suffix)) {
      matched.push(link)
    }
  }
  return matched
}

function evictThemeCss(id: string): void {
  const existing = loadedCss.get(id)
  if (existing) {
    existing.remove()
    loadedCss.delete(id)
  }
  for (const link of findExistingThemeLinks(id)) {
    link.remove()
  }
}

/** Installed themes are loaded as same-origin CSS by id. */
function ensureThemeCss(id: string): void {
  if (BUILTIN_THEME_IDS.has(id) || RESERVED_THEME_IDS.has(id)) return
  if (loadedCss.has(id)) return
  const preloaded = findExistingThemeLinks(id)
  if (preloaded.length > 0 && cssCacheBust === 0) {
    const adopted = preloaded[0]
    adopted.dataset.themeCss = id
    loadedCss.set(id, adopted)
    attachThemeCssListeners(id, adopted)
    for (const extra of preloaded.slice(1)) extra.remove()
    return
  }
  for (const stale of preloaded) stale.remove()
  const link = document.createElement('link')
  link.rel = 'stylesheet'
  const versionParam = cssCacheBust > 0 ? `?v=${cssCacheBust}` : ''
  link.href = appUrl(`/api/v1/themes/${encodeURIComponent(id)}/theme.css${versionParam}`)
  link.dataset.themeCss = id
  attachThemeCssListeners(id, link)
  document.head.appendChild(link)
  loadedCss.set(id, link)
}

function attachThemeCssListeners(id: string, link: HTMLLinkElement): void {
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
      preference.value = DEFAULT_THEME
      try {
        localStorage.setItem(STORAGE_KEY, DEFAULT_THEME)
      } catch {
        // ignore storage failures
      }
      applyTheme()
    }
  })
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
    // cookie 不可用时报告退回默认主题。
  }
}

let themeListGen = 0
const pendingReloadIds = new Set<string>()

async function loadInstalledThemes(reloadId?: string): Promise<void> {
  const token = ++themeListGen
  if (reloadId) pendingReloadIds.add(reloadId)
  try {
    const result = await api.listThemes()
    if (token !== themeListGen) return
    const rawItems = Array.isArray(result?.items) ? result.items : []
    installed.value = rawItems
      .filter((theme) => VALID_ID.test(theme.id) && !RESERVED_THEME_IDS.has(theme.id))
      .sort((a, b) => a.order - b.order || a.id.localeCompare(b.id))
    const activeIds = new Set(installed.value.map((t) => t.id))
    for (const id of [...loadedCss.keys()]) {
      if (!activeIds.has(id) || pendingReloadIds.has(id)) evictThemeCss(id)
    }
    pendingReloadIds.clear()
    cssCacheBust += 1
    if (
      preference.value !== 'system' &&
      !themes.value.some((theme) => theme.id === preference.value)
    ) {
      preference.value = DEFAULT_THEME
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
    const raw = localStorage.getItem(STORAGE_KEY)
    const mapped = normalize(raw)
    preference.value = mapped
    if (raw && raw !== mapped && raw in LEGACY_THEME_ALIASES) {
      localStorage.setItem(STORAGE_KEY, mapped)
    }
  } catch {
    preference.value = DEFAULT_THEME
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
    const canonical = next === 'system' ? 'system' : mapAlias(next)
    preference.value = canonical
    try {
      localStorage.setItem(STORAGE_KEY, canonical)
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
