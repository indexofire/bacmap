<script setup lang="ts">
import { computed } from 'vue'
import { displaySpecies, isBinomial } from '../lib/format'

interface TaxonSegment {
  text: string
  italic: boolean
}

const props = defineProps<{ value: string | null | undefined; fallback?: string }>()
const text = computed(() => displaySpecies(props.value, props.fallback ?? '—'))
const italic = computed(() => isBinomial(props.value))

/**
 * 微生物学双名排版：拉丁属/种/亚种加词使用 Newsreader 斜体衬线，
 * 亚种秩词（subsp. / ssp. / var. / sp. / spp.）及血清型/菌株后缀保持正体。
 */
const segments = computed<TaxonSegment[] | null>(() => {
  if (!italic.value) return null
  const raw = text.value

  const spMatch = raw.match(/^([A-Z][a-z]+)(\s+(?:sp|spp)\.(?:.*))$/)
  if (spMatch && spMatch[1] && spMatch[2]) {
    return [
      { text: spMatch[1], italic: true },
      { text: spMatch[2], italic: false },
    ]
  }

  const binMatch = raw.match(/^([A-Z][a-z]+\s+[a-z]+)(.*)$/)
  if (!binMatch || !binMatch[1]) return null
  const binomial = binMatch[1]
  const rest = binMatch[2] ?? ''
  if (!rest) return null

  const subMatch = rest.match(
    /^(\s+(?:subsp\.|ssp\.|var\.|pv\.|bv\.|f\.\s+sp\.)\s+)([a-z]+)(.*)$/,
  )
  if (subMatch && subMatch[1] && subMatch[2]) {
    const parts: TaxonSegment[] = [
      { text: binomial, italic: true },
      { text: subMatch[1], italic: false },
      { text: subMatch[2], italic: true },
    ]
    if (subMatch[3]) parts.push({ text: subMatch[3], italic: false })
    return parts
  }

  return [
    { text: binomial, italic: true },
    { text: rest, italic: false },
  ]
})
</script>

<template>
  <span v-if="segments" class="species-name">
    <template v-for="(seg, index) in segments" :key="index">
      <i v-if="seg.italic" class="species-name__taxon">{{ seg.text }}</i>
      <span v-else class="species-name__qualifier">{{ seg.text }}</span>
    </template>
  </span>
  <i v-else-if="italic" class="species-name species-name__taxon">{{ text }}</i>
  <span v-else class="species-name">{{ text }}</span>
</template>

<style scoped>
.species-name__taxon {
  font-family: var(--font-display);
  font-style: italic;
  letter-spacing: 0.005em;
}

.species-name__qualifier {
  font-family: var(--font-sans);
  font-style: normal;
}
</style>
