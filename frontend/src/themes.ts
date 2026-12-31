import type { ThemeInfo } from './types'

/** Built-in themes compiled into the console bundle (FOLIO v1.10.112). */
export const BUILTIN_THEMES: readonly ThemeInfo[] = [
  {
    id: 'light',
    name: 'FOLIO',
    description: '期刊纸本',
    author: 'bacmap',
    version: '1.0.0',
    colorScheme: 'light',
    order: 0,
    swatch:
      'linear-gradient(135deg, #f6f3ec 0%, #fffdf8 52%, #16150f 52%, #b4371f 100%)',
    builtin: true,
  },
  {
    id: 'dark',
    name: 'FOLIO NIGHT',
    description: '夜读',
    author: 'bacmap',
    version: '1.0.0',
    colorScheme: 'dark',
    order: 1,
    swatch:
      'linear-gradient(135deg, #121110 0%, #1c1b18 52%, #f2ede3 52%, #f0704f 100%)',
    builtin: true,
  },
]

/** Retired built-in theme IDs mapped transparently to FOLIO light. */
export const LEGACY_THEME_ALIASES: Readonly<Record<string, string>> = {
  gray: 'light',
  mist: 'light',
}

export const BUILTIN_THEME_IDS = new Set(BUILTIN_THEMES.map((theme) => theme.id))
export const RESERVED_THEME_IDS = new Set([
  ...BUILTIN_THEME_IDS,
  ...Object.keys(LEGACY_THEME_ALIASES),
  'system',
])
