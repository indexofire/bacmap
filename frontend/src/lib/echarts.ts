import type { ECharts } from 'echarts/core'

let cached: Promise<typeof import('echarts/core')> | null = null

export async function echartsCore(): Promise<typeof import('echarts/core')> {
  if (!cached) {
    cached = (async () => {
      const [core, charts, components, renderers] = await Promise.all([
        import('echarts/core'),
        import('echarts/charts'),
        import('echarts/components'),
        import('echarts/renderers'),
      ])
      core.use([
        charts.PieChart,
        charts.BarChart,
        charts.LineChart,
        components.TooltipComponent,
        components.LegendComponent,
        components.GridComponent,
        components.DatasetComponent,
        components.GraphicComponent,
        renderers.CanvasRenderer,
      ])
      return core
    })().catch((err) => {
      cached = null
      throw err
    })
  }
  return cached
}

function readEditorialChartDefaults(): Record<string, unknown> {
  if (typeof document === 'undefined') return {}
  const style = getComputedStyle(document.documentElement)
  const read = (name: string, fallback: string) =>
    style.getPropertyValue(name).trim() || fallback
  return {
    color: [
      read('--chart-1', '#1f3a5f'),
      read('--chart-2', '#b4371f'),
      read('--chart-3', '#b7862b'),
      read('--chart-4', '#5d7f5a'),
      read('--chart-5', '#2f7f86'),
      read('--chart-6', '#7b4b8a'),
      read('--chart-7', '#a39171'),
    ],
    textStyle: {
      fontFamily: read('--font-sans', '"Instrument Sans", system-ui, sans-serif'),
      fontSize: 12,
    },
  }
}

export async function mountChart(
  el: HTMLElement,
  option: Record<string, unknown>,
): Promise<ECharts> {
  const core = await echartsCore()
  const chart =
    core.getInstanceByDom(el) ?? core.init(el, undefined, { renderer: 'canvas' })
  chart.setOption({ ...readEditorialChartDefaults(), ...option })
  return chart
}
