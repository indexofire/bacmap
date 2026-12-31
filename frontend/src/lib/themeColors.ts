import { computed } from 'vue'
import { useTheme } from '../composables/useTheme'

export interface ThemeChartColors {
  accent: string
  /** Soft accent tint for chart highlights. */
  accentSoft: string
  textStrong: string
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
  chart1: string
  chart2: string
  chart3: string
  chart4: string
  chart5: string
  chart6: string
  chart7: string
  palette: string[]
  fontSans: string
  fontDisplay: string
  fontMono: string
}

/**
 * Chart palettes and typography are resolved dynamically from the active
 * theme's CSS tokens so FOLIO, FOLIO NIGHT, and third-party themes update
 * ECharts instances immediately without hard-coded theme IDs.
 */
export function useThemeColors() {
  const { resolved, cssRevision } = useTheme()
  return computed<ThemeChartColors>(() => {
    // Re-run when the html[data-theme] attribute or external CSS changes.
    void resolved.value
    void cssRevision.value
    const style = getComputedStyle(document.documentElement)
    const read = (name: string, fallback: string) =>
      style.getPropertyValue(name).trim() || fallback
    const chart1 = read('--chart-1', '#1f3a5f')
    const chart2 = read('--chart-2', '#b4371f')
    const chart3 = read('--chart-3', '#b7862b')
    const chart4 = read('--chart-4', '#5d7f5a')
    const chart5 = read('--chart-5', '#2f7f86')
    const chart6 = read('--chart-6', '#7b4b8a')
    const chart7 = read('--chart-7', '#a39171')
    return {
      accent: read('--accent', '#b4371f'),
      accentSoft: read('--chart-accent-soft', '#e9c9bd'),
      textStrong: read('--text-1', '#16150f'),
      text: read('--text-2', '#3b3a33'),
      muted: read('--text-3', '#5f5d54'),
      axis: read('--chart-axis', read('--border-strong', '#cbc3b1')),
      split: read('--chart-split', read('--border-subtle', '#ece6da')),
      tooltipBg: read('--chart-tooltip-bg', read('--surface-raised', '#ffffff')),
      tooltipBorder: read('--chart-tooltip-border', read('--border-strong', '#cbc3b1')),
      panel: read('--surface', '#fffdf8'),
      running: read('--st-running-dot', '#2759a8'),
      await: read('--st-await-dot', '#b7791f'),
      ok: read('--st-ok-dot', '#2f7d4f'),
      fail: read('--st-fail-dot', '#b42318'),
      cancel: read('--st-cancel-dot', '#6e6a60'),
      pending: read('--st-pending-dot', '#8a877c'),
      chart1,
      chart2,
      chart3,
      chart4,
      chart5,
      chart6,
      chart7,
      palette: [chart1, chart2, chart3, chart4, chart5, chart6, chart7],
      fontSans: read('--font-sans', '"Instrument Sans", system-ui, sans-serif'),
      fontDisplay: read('--font-display', '"Newsreader", Georgia, serif'),
      fontMono: read('--font-mono', '"IBM Plex Mono", ui-monospace, monospace'),
    }
  })
}
