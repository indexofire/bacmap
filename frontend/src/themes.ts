import type { ThemeInfo } from './types'

/** Built-in themes compiled into the console bundle. */
export const BUILTIN_THEMES: readonly ThemeInfo[] = [
  {
    id: 'dark',
    name: 'INK',
    description: '暗色仪器',
    author: 'bacmap',
    version: '1.0.0',
    colorScheme: 'dark',
    order: 0,
    swatch: '#08090a',
    builtin: true,
  },
  {
    id: 'light',
    name: 'PAPER',
    description: '浅色文档',
    author: 'bacmap',
    version: '1.0.0',
    colorScheme: 'light',
    order: 1,
    swatch: '#ffffff',
    builtin: true,
  },
  {
    id: 'gray',
    name: 'CONCRETE',
    description: '瑞士灰',
    author: 'bacmap',
    version: '1.0.0',
    colorScheme: 'light',
    order: 2,
    swatch:
      'repeating-linear-gradient(90deg, #111 0 4px, #bdbdb5 4px 8px, #f1f1eb 8px 12px)',
    builtin: true,
  },
  {
    id: 'mist',
    name: 'MIST',
    description: '多彩水彩',
    author: 'bacmap',
    version: '1.0.0',
    colorScheme: 'light',
    order: 3,
    swatch:
      'linear-gradient(135deg, #3b6cf6 0%, #8b5cf6 34%, #06b6d4 62%, #10b981 82%, #f59e0b 100%)',
    builtin: true,
  },
]

export const BUILTIN_THEME_IDS = new Set(BUILTIN_THEMES.map((theme) => theme.id))
export const RESERVED_THEME_IDS = new Set([...BUILTIN_THEME_IDS, 'system'])
