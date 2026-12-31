<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ECharts } from 'echarts/core'
import Icon from './Icon.vue'
import { mountChart } from '../lib/echarts'
import { useThemeColors } from '../lib/themeColors'
import type { AssemblyContigStats, ContigBin } from '../types'

const props = defineProps<{
  stats: AssemblyContigStats | null
  quastText?: string
}>()

const colors = useThemeColors()

const chartsEl = ref<HTMLElement>()
const lengthEl = ref<HTMLElement>()
const gcEl = ref<HTMLElement>()
const nxEl = ref<HTMLElement>()
let lengthChart: ECharts | undefined
let gcChart: ECharts | undefined
let nxChart: ECharts | undefined

const palette = computed(() => ({
  lengthBar: colors.value.chart1,
  gcBar: colors.value.chart5,
  nxLine: colors.value.chart2,
  textStrong: colors.value.textStrong,
  text: colors.value.text,
  muted: colors.value.muted,
  axis: colors.value.axis,
  split: colors.value.split,
  tooltipBg: colors.value.tooltipBg,
  tooltipBorder: colors.value.tooltipBorder,
  fontSans: colors.value.fontSans,
}))

function fmtBp(value: unknown): string {
  const n = Number(value)
  if (!Number.isFinite(n) || n <= 0) return '—'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)} Mb`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)} kb`
  return `${Math.round(n)} bp`
}

function binTooltip(bins: ContigBin[]) {
  return (params: { dataIndex?: number } | Array<{ dataIndex?: number }>) => {
    const first = Array.isArray(params) ? params[0] : params
    const bin = bins[first?.dataIndex ?? 0]
    if (!bin) return ''
    return `${bin.label}<br/>${bin.count} 条 · ${fmtBp(bin.bp)}`
  }
}

function categoryAxis(labels: string[]) {
  return {
    type: 'category',
    data: labels,
    axisLabel: {
      color: palette.value.muted,
      fontFamily: palette.value.fontSans,
      fontSize: 12,
      interval: 0,
      rotate: labels.length > 7 ? 30 : 0,
    },
    axisLine: { lineStyle: { color: palette.value.axis } },
    axisTick: { show: false },
    splitLine: { show: false },
  }
}

function valueAxis() {
  return {
    type: 'value',
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: {
      color: palette.value.muted,
      fontFamily: palette.value.fontSans,
      fontSize: 12,
    },
    splitLine: { show: true, lineStyle: { color: palette.value.split } },
  }
}

const baseOption = computed(() => ({
  backgroundColor: 'transparent',
  animationDuration: 280,
  grid: { left: 10, right: 14, top: 18, bottom: 26, containLabel: true },
  tooltip: {
    trigger: 'axis',
    backgroundColor: palette.value.tooltipBg,
    borderColor: palette.value.tooltipBorder,
    textStyle: {
      color: palette.value.textStrong,
      fontFamily: palette.value.fontSans,
      fontSize: 12,
    },
  },
}))

const lengthOption = computed<Record<string, unknown>>(() => {
  const bins = props.stats?.length_bins ?? []
  return {
    ...baseOption.value,
    xAxis: categoryAxis(bins.map((bin) => bin.label)),
    yAxis: valueAxis(),
    tooltip: { ...baseOption.value.tooltip, formatter: binTooltip(bins) },
    series: [
      {
        type: 'bar',
        name: 'contig 数',
        data: bins.map((bin) => bin.count),
        barMaxWidth: 30,
        itemStyle: { color: palette.value.lengthBar, borderRadius: [3, 3, 0, 0] },
      },
    ],
  }
})

const gcOption = computed<Record<string, unknown>>(() => {
  const bins = props.stats?.gc_bins ?? []
  return {
    ...baseOption.value,
    xAxis: categoryAxis(bins.map((bin) => bin.label)),
    yAxis: valueAxis(),
    tooltip: { ...baseOption.value.tooltip, formatter: binTooltip(bins) },
    series: [
      {
        type: 'bar',
        name: 'contig 数',
        data: bins.map((bin) => bin.count),
        barMaxWidth: 30,
        itemStyle: { color: palette.value.gcBar, borderRadius: [3, 3, 0, 0] },
      },
    ],
  }
})

const nxOption = computed<Record<string, unknown>>(() => {
  const points = props.stats?.nx ?? []
  return {
    ...baseOption.value,
    grid: { left: 10, right: 18, top: 18, bottom: 26, containLabel: true },
    xAxis: {
      type: 'category',
      data: points.map((point) => `${point.x}%`),
      axisLabel: {
        color: palette.value.muted,
        fontFamily: palette.value.fontSans,
        fontSize: 12,
        interval: 3,
      },
      axisLine: { lineStyle: { color: palette.value.axis } },
      axisTick: { show: false },
      splitLine: { show: false },
    },
    yAxis: {
      ...valueAxis(),
      axisLabel: {
        color: palette.value.muted,
        fontFamily: palette.value.fontSans,
        fontSize: 12,
        formatter: (value: number) => fmtBp(value),
      },
    },
    tooltip: {
      ...baseOption.value.tooltip,
      formatter: (params: { dataIndex?: number } | Array<{ dataIndex?: number }>) => {
        const first = Array.isArray(params) ? params[0] : params
        const point = points[first?.dataIndex ?? 0]
        if (!point) return ''
        return `累计 ${point.x}%<br/>${fmtBp(point.length)}`
      },
    },
    series: [
      {
        type: 'line',
        name: 'Nx',
        data: points.map((point) => point.length),
        showSymbol: false,
        smooth: false,
        itemStyle: { color: palette.value.nxLine },
        lineStyle: { color: palette.value.nxLine, width: 2 },
        areaStyle: { color: palette.value.nxLine, opacity: 0.1 },
      },
    ],
  }
})

const kpis = computed(() => {
  const s = props.stats
  if (!s) return []
  return [
    { label: '总长度', value: fmtBp(s.total_length), hint: `${s.count} 条 contig` },
    { label: '最长 contig', value: fmtBp(s.largest), hint: 'N0' },
    { label: 'N50', value: fmtBp(s.n50), hint: `L50 ${s.l50} 条覆盖 50%` },
    { label: 'N75', value: fmtBp(s.n75), hint: `L75 ${s.l75} 条覆盖 75%` },
    { label: 'N90', value: fmtBp(s.n90), hint: `L90 ${s.l90} 条覆盖 90%` },
    {
      label: 'GC 平均',
      value: s.gc_mean != null ? `${s.gc_mean.toFixed(2)}%` : '—',
      hint: '按 contig 长度加权',
    },
  ]
})

let unmounted = false
let renderSeq = 0
let rendering = false
let rerenderRequested = false
let resizeObserver: ResizeObserver | null = null

function disposeChart(chart: ECharts | undefined): void {
  if (chart && !chart.isDisposed()) chart.dispose()
}

async function syncChart(
  el: HTMLElement | undefined,
  current: ECharts | undefined,
  option: Record<string, unknown>,
  seq: number,
): Promise<ECharts | undefined> {
  if (unmounted || seq !== renderSeq || !el) {
    disposeChart(current)
    return undefined
  }
  if (current && !current.isDisposed() && current.getDom() === el) {
    current.setOption(option)
    return current
  }
  disposeChart(current)
  const mounted = await mountChart(el, option)
  if (unmounted || seq !== renderSeq) {
    disposeChart(mounted)
    return undefined
  }
  return mounted
}

async function renderCharts() {
  if (unmounted) return
  if (rendering) {
    rerenderRequested = true
    return
  }
  rendering = true
  try {
    do {
      rerenderRequested = false
      const seq = ++renderSeq
      await nextTick()
      if (unmounted || seq !== renderSeq) break
      const nextLength = await syncChart(lengthEl.value, lengthChart, lengthOption.value, seq)
      if (unmounted || seq !== renderSeq) {
        disposeChart(nextLength)
        break
      }
      lengthChart = nextLength
      const nextGc = await syncChart(gcEl.value, gcChart, gcOption.value, seq)
      if (unmounted || seq !== renderSeq) {
        disposeChart(nextGc)
        break
      }
      gcChart = nextGc
      const nextNx = await syncChart(nxEl.value, nxChart, nxOption.value, seq)
      if (unmounted || seq !== renderSeq) {
        disposeChart(nextNx)
        break
      }
      nxChart = nextNx
    } while (rerenderRequested && !unmounted)
  } finally {
    rendering = false
  }
}

function onResize() {
  if (lengthChart && !lengthChart.isDisposed()) lengthChart.resize()
  if (gcChart && !gcChart.isDisposed()) gcChart.resize()
  if (nxChart && !nxChart.isDisposed()) nxChart.resize()
}

function syncResizeObserver() {
  resizeObserver?.disconnect()
  resizeObserver = null
  if (unmounted || typeof ResizeObserver === 'undefined' || !chartsEl.value) return
  resizeObserver = new ResizeObserver(() => onResize())
  resizeObserver.observe(chartsEl.value)
}

watch(chartsEl, () => {
  syncResizeObserver()
})

onMounted(() => {
  window.addEventListener('resize', onResize)
  syncResizeObserver()
  void renderCharts()
})

onBeforeUnmount(() => {
  unmounted = true
  renderSeq += 1
  rerenderRequested = false
  window.removeEventListener('resize', onResize)
  resizeObserver?.disconnect()
  resizeObserver = null
  disposeChart(lengthChart)
  lengthChart = undefined
  disposeChart(gcChart)
  gcChart = undefined
  disposeChart(nxChart)
  nxChart = undefined
})

watch([() => props.stats, colors], () => {
  void renderCharts()
})
</script>

<template>
  <section class="card">
    <div class="card__head">
      <h2 class="card__title"><Icon name="activity" /> 组装质控</h2>
      <span class="card__hint">QUAST 汇总 + seqkit 逐 contig（含 &lt;500 bp）</span>
    </div>
    <div class="card__body">
      <template v-if="props.stats">
        <div class="qc-kpis" aria-label="组装指标">
          <div v-for="item in kpis" :key="item.label" class="qc-kpi">
            <span class="qc-kpi__label">{{ item.label }}</span>
            <strong class="qc-kpi__value">{{ item.value }}</strong>
            <span class="qc-kpi__hint mono">{{ item.hint }}</span>
          </div>
        </div>

        <div ref="chartsEl" class="qc-charts">
          <figure class="figure qc-chart">
            <div class="qc-chart__plate">
              <div ref="lengthEl" class="qc-chart__canvas" role="img" aria-label="Contig 长度分布" />
            </div>
            <figcaption>Contig 长度分布</figcaption>
          </figure>
          <figure class="figure qc-chart">
            <div class="qc-chart__plate">
              <div ref="gcEl" class="qc-chart__canvas" role="img" aria-label="GC 分布" />
            </div>
            <figcaption>GC 分布（按 contig）</figcaption>
          </figure>
          <figure class="figure qc-chart qc-chart--wide">
            <div class="qc-chart__plate">
              <div ref="nxEl" class="qc-chart__canvas" role="img" aria-label="Nx 曲线" />
            </div>
            <figcaption>Nx 曲线（累计长度）</figcaption>
          </figure>
        </div>

        <div v-if="props.stats.top_contigs.length" class="qc-top table-wrap">
          <table class="table table--compact">
            <thead>
              <tr>
                <th scope="col">最长 contig</th>
                <th scope="col" class="num">长度</th>
                <th scope="col" class="num">GC</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="contig in props.stats.top_contigs.slice(0, 5)" :key="contig.name">
                <td data-label="最长 contig"><code>{{ contig.name }}</code></td>
                <td data-label="长度" class="num">{{ fmtBp(contig.length) }}</td>
                <td data-label="GC" class="num">{{ contig.gc != null ? `${contig.gc}%` : '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>

      <details v-if="props.quastText" class="qc-raw">
        <summary class="qc-raw__summary">
          <Icon name="chevron-right" class="qc-raw__chevron" :size="14" />
          <span>原始 QUAST 汇总数据</span>
        </summary>
        <pre class="code-block">{{ props.quastText }}</pre>
      </details>

      <p v-if="!props.stats && !props.quastText" class="muted">暂无组装质控数据。</p>
    </div>
  </section>
</template>

<style scoped>
.qc-kpis {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 1px;
  margin-bottom: 20px;
  background: var(--border-subtle);
  border-top: 1px solid var(--border-subtle);
  border-bottom: 1px solid var(--border-subtle);
}

.qc-kpi {
  display: grid;
  gap: 4px;
  padding: 12px 14px;
  background: var(--surface);
}

.qc-kpi__label {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
}

.qc-kpi__value {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 20px;
  font-weight: 500;
  font-variant-numeric: tabular-nums lining-nums;
  line-height: 1.15;
}

.qc-kpi__hint {
  color: var(--text-4);
  font-size: var(--fs-2xs);
}

.qc-charts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 18px;
}

.qc-chart {
  min-width: 0;
}

.qc-chart--wide {
  grid-column: 1 / -1;
}

.qc-chart__plate {
  padding: 12px 12px 6px;
  border: 1px solid var(--border-subtle);
  border-radius: var(--r-ctl);
  background: var(--panel);
}

.qc-chart__canvas {
  width: 100%;
  height: 220px;
}

.qc-top {
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px solid var(--border-subtle);
}

.qc-raw {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
}

.qc-raw__summary {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  color: var(--text-3);
  font-size: var(--fs-xs);
  font-weight: 560;
  list-style: none;
}

.qc-raw__summary::-webkit-details-marker {
  display: none;
}

.qc-raw__summary:hover {
  color: var(--text-1);
}

.qc-raw__chevron {
  transition: transform var(--t-micro) var(--ease-out);
}

.qc-raw[open] .qc-raw__chevron {
  transform: rotate(90deg);
}

.qc-raw .code-block {
  margin-top: 12px;
}

@media (max-width: 1100px) {
  .qc-kpis {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 900px) {
  .qc-charts {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 640px) {
  .qc-kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
