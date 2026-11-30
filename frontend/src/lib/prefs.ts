/**
 * 用户界面偏好（不属于主题的零散开关）。
 *
 * 目前只有表格密度；集中在这里避免各页各写一套 localStorage key。
 */

export type Density = 'comfortable' | 'compact'

const DENSITY_KEY = 'bacmap-density'

export function readDensity(): Density {
  try {
    return localStorage.getItem(DENSITY_KEY) === 'compact' ? 'compact' : 'comfortable'
  } catch {
    return 'comfortable'
  }
}

export function applyDensity(value: Density): void {
  document.documentElement.dataset.density = value
  try {
    localStorage.setItem(DENSITY_KEY, value)
  } catch {
    // localStorage 不可用：仅本页生效
  }
}

export function initDensity(): void {
  applyDensity(readDensity())
}
