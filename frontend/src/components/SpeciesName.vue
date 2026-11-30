<script setup lang="ts">
import { computed } from 'vue'
import { displaySpecies, isBinomial } from '../lib/format'

const props = defineProps<{ value: string | null | undefined; fallback?: string }>()
const text = computed(() => displaySpecies(props.value, props.fallback ?? '—'))
const italic = computed(() => isBinomial(props.value))
</script>

<template>
  <i v-if="italic">{{ text }}</i>
  <span v-else>{{ text }}</span>
</template>
