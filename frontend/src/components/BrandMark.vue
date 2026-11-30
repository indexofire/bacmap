<script setup lang="ts">
/**
 * bacmap 品牌标记：分子/菌落环簇（纯代码绘制，无描摹路径）。
 *
 * - `variant="simple"`（默认）：7 环（中心 + 6），小尺寸（16–32px）仍清晰；
 * - `variant="full"`：13 环（中心 + 6 + 外圈 6），用于 64px 以上的应用图标。
 *
 * 每个环 = 「环 + 白隙 + 中心点」，全部 24 网格、颜色跟随 `currentColor`，
 * 因此放在主题色方块里是白色环簇，放在浅底上是深色环簇。
 */
const props = withDefaults(
  defineProps<{ size?: number; scale?: number; variant?: 'simple' | 'full' }>(),
  { size: 24, scale: 1, variant: 'simple' },
)

interface Preset {
  A: number // 内圈环心距
  rings: number // 环半径
  dot: number // 中心点半径
  stroke: number
}

const PRESETS: Record<'simple' | 'full', Preset> = {
  // 7 环：小尺寸用，环更少更大
  simple: { A: 4.6, rings: 2.4, dot: 0.9, stroke: 1.05 },
  // 13 环：完整六方晶格，用于大图标
  full: { A: 3.3, rings: 1.7, dot: 0.8, stroke: 1.0 },
}

const p = PRESETS[props.variant]

// 中心 + 内圈 6（半径 A）+ 外圈 6（半径 A√3，错 30°）
const points: Array<[number, number]> = [
  [12, 12],
  ...Array.from({ length: 6 }, (_, k) => {
    const t = (Math.PI / 180) * (60 * k)
    return [12 + p.A * Math.cos(t), 12 - p.A * Math.sin(t)] as [number, number]
  }),
  ...(props.variant === 'full'
    ? Array.from({ length: 6 }, (_, k) => {
        const t = (Math.PI / 180) * (30 + 60 * k)
        const r2 = p.A * Math.sqrt(3)
        return [12 + r2 * Math.cos(t), 12 - r2 * Math.sin(t)] as [number, number]
      })
    : []),
]
</script>

<template>
  <svg
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    role="img"
    aria-label="bacmap"
  >
    <g :transform="`translate(12 12) scale(${scale}) translate(-12 -12)`">
      <g stroke="currentColor" :stroke-width="p.stroke">
        <circle v-for="([cx, cy], i) in points" :key="`r${i}`" :cx="cx" :cy="cy" :r="p.rings" />
      </g>
      <g fill="currentColor">
        <circle v-for="([cx, cy], i) in points" :key="`d${i}`" :cx="cx" :cy="cy" :r="p.dot" />
      </g>
    </g>
  </svg>
</template>
