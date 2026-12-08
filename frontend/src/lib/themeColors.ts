import { computed } from 'vue'
import { useTheme } from '../composables/useTheme'

export interface ThemeChartColors {
  accent: string
  /** Light end of the accent ramp, used for gradient bar fills. */
  accentSoft: string
  text: string
  muted: string
  axis: string
  split: string
  tooltipBg: string
  tooltipBorder: string
  panel: string
  running: string
  await: string
  ok: string
  fail: string
  cancel: string
  pending: string
}

/**
 * Chart palettes are resolved from the active theme's CSS tokens rather than
 * from a hard-coded theme id.  A third-party theme that defines the standard
 * tokens gets charts for free.
 */
export function useThemeColors() {
  const { resolved, cssRevision } = useTheme()
  return computed<ThemeChartColors>(() => {
    // Re-run when the html[data-theme] attribute changes.
    void resolved.value
    void cssRevision.value
    const style = getComputedStyle(document.documentElement)
    const read = (name: string, fallback: string) =>
      style.getPropertyValue(name).trim() || fallback
    return {
      accent: read('--accent', '#5e6ad2'),
      accentSoft: read('--chart-accent-soft', read('--accent', '#5e6ad2')),
      text: read('--text-2', '#d0d6e0'),
      muted: read('--text-3', '#8a8f98'),
      axis: read('--chart-axis', read('--border', 'rgba(255,255,255,.08)')),
      split: read('--chart-split', read('--border-subtle', 'rgba(255,255,255,.05)')),
      tooltipBg: read('--chart-tooltip-bg', read('--panel', '#0f1011')),
      tooltipBorder: read('--chart-tooltip-border', read('--border', 'rgba(255,255,255,.12)')),
      panel: read('--panel', '#0f1011'),
      running: read('--st-running-dot', '#6aa1ff'),
      await: read('--st-await-dot', '#e8b64a'),
      ok: read('--st-ok-dot', '#2fbe77'),
      fail: read('--st-fail-dot', '#e5484d'),
      cancel: read('--st-cancel-dot', '#5c6167'),
      pending: read('--st-pending-dot', '#8a8f98'),
    }
  })
}
