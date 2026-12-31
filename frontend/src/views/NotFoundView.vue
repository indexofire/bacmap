<script setup lang="ts">
import { RouterLink, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'

const router = useRouter()
</script>

<template>
  <article class="notfound-plate" aria-labelledby="notfound-code">
    <div class="notfound__overline overline overline--accent">
      <Icon name="alert-circle" :size="14" />
      <span>ERRATUM · 页面不存在</span>
    </div>

    <h1 id="notfound-code" class="notfound__code">404</h1>

    <div class="notfound__rule" aria-hidden="true">
      <span class="notfound__rule-mark" />
    </div>

    <p class="notfound__note">
      此条目未收录于当前卷册，所请求的控制台页面不存在或已迁移。
    </p>

    <p class="notfound__desc">
      这个地址没有对应的控制台页面。请检查链接路径，或从仪表盘重新开始。
    </p>

    <div class="notfound__actions">
      <RouterLink to="/" class="btn btn--primary">
        <Icon name="home" :size="15" />
        返回仪表盘
      </RouterLink>
      <button class="btn btn--ghost" type="button" @click="router.back()">
        <Icon name="arrow-left" :size="15" />
        返回上一页
      </button>
    </div>

    <footer class="notfound__colophon mono">
      <span>FOLIO · COLOPHON</span>
      <span>BACMAP LOCAL PATHOGEN GENOMICS CONSOLE</span>
    </footer>
  </article>
</template>

<style scoped>
.notfound-plate {
  display: flex;
  flex-direction: column;
  align-items: center;
  max-width: 680px;
  margin: clamp(28px, 6vh, 72px) auto 0;
  padding: clamp(24px, 4vw, 44px) var(--sp-4);
  text-align: center;
  animation: page-in 240ms var(--ease-out) both;
}

.notfound__overline {
  margin-bottom: 22px;
}

.notfound__code {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: clamp(120px, 22vw, 240px);
  font-weight: 400;
  font-variation-settings: "opsz" 72;
  letter-spacing: -0.04em;
  line-height: 0.9;
  user-select: none;
}

.notfound__rule {
  position: relative;
  width: 100%;
  height: 1px;
  margin: var(--sp-6) 0 var(--sp-6);
  background: var(--border);
}

.notfound__rule-mark {
  position: absolute;
  top: 50%;
  left: 50%;
  width: 8px;
  height: 8px;
  border: 1px solid var(--accent);
  background: var(--bg);
  transform: translate(-50%, -50%) rotate(45deg);
}

.notfound__note {
  max-width: 48ch;
  color: var(--text-2);
  font-family: var(--font-display);
  font-size: clamp(18px, 2vw, 22px);
  font-style: italic;
  line-height: 1.5;
  text-wrap: balance;
}

.notfound__desc {
  max-width: 56ch;
  margin-top: var(--sp-3);
  color: var(--text-3);
  font-size: var(--fs-sm);
  line-height: 1.65;
  text-wrap: balance;
}

.notfound__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: var(--sp-3);
  margin-top: var(--sp-6);
}

.notfound__colophon {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px 18px;
  margin-top: var(--sp-10);
  padding-top: var(--sp-4);
  border-top: 1px solid var(--border-subtle);
  width: 100%;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  letter-spacing: 0.08em;
}
</style>
