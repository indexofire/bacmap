<script setup lang="ts">
withDefaults(
  defineProps<{
    title: string
    hint?: string
    icon?: string
  }>(),
  { icon: 'file-text' },
)
</script>

<template>
  <div class="empty">
    <!-- Hairline botanical/petri-dish editorial plate illustration -->
    <svg
      class="empty__art"
      viewBox="0 0 72 72"
      fill="none"
      aria-hidden="true"
    >
      <circle cx="36" cy="36" r="29" stroke="currentColor" stroke-width="1" opacity="0.45" />
      <circle
        cx="36"
        cy="36"
        r="24"
        stroke="currentColor"
        stroke-width="0.9"
        stroke-dasharray="2 3.5"
        opacity="0.55"
      />
      <circle cx="29" cy="31" r="4.5" stroke="currentColor" stroke-width="1.1" opacity="0.8" />
      <circle cx="29" cy="31" r="1.2" fill="var(--accent)" />
      <circle cx="44" cy="28" r="2.8" stroke="currentColor" stroke-width="1" opacity="0.65" />
      <circle cx="42" cy="43" r="5.5" stroke="currentColor" stroke-width="1" opacity="0.55" />
      <circle cx="42" cy="43" r="1.3" fill="currentColor" opacity="0.6" />
      <circle cx="27" cy="44" r="2.2" stroke="currentColor" stroke-width="0.9" opacity="0.5" />
      <line x1="12" y1="36" x2="18" y2="36" stroke="currentColor" stroke-width="0.9" opacity="0.4" />
      <line x1="54" y1="36" x2="60" y2="36" stroke="currentColor" stroke-width="0.9" opacity="0.4" />
    </svg>
    <h3 class="empty__title">{{ title }}</h3>
    <p v-if="hint" class="empty__hint">{{ hint }}</p>
    <slot />
  </div>
</template>
