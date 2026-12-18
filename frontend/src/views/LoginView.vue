<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import Icon from '../components/Icon.vue'
import BrandMark from '../components/BrandMark.vue'
import { api } from '../api'
import { useAuth } from '../composables/useAuth'
import { consoleRootPath, safeNextPath } from '../lib/navigation'

const route = useRoute()
const { auth, refreshAuth } = useAuth()
const loading = ref(true)
const submitting = ref(false)
const token = ref('')
const username = ref('')
const password = ref('')
const error = ref('')

// 只接受本控制台挂载路径：与后端 safe_next 等价并包含反斜杠/编码绕过防护。
const next = computed(() => safeNextPath(route.query.next, consoleRootPath()))

onMounted(() => void refresh())

async function refresh() {
  loading.value = true
  error.value = ''
  try {
    const current = await refreshAuth()
    if (current?.enabled && current.authenticated) {
      window.location.assign(next.value)
    }
  } catch (err) {
    error.value = err instanceof Error ? err.message : '无法获取登录状态'
  } finally {
    loading.value = false
  }
}

async function submit() {
  const accounts = auth.value?.mode === 'accounts'
  if (accounts && (!username.value.trim() || !password.value)) return
  if (!accounts && !token.value.trim()) return
  submitting.value = true
  error.value = ''
  try {
    const result = accounts
      ? await api.loginAccount(username.value.trim(), password.value, next.value)
      : await api.login(token.value.trim(), next.value)
    window.location.assign(safeNextPath(result.next, next.value))
  } catch (err) {
    error.value = err instanceof Error ? err.message : '登录失败'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="login-screen">
    <aside class="login-showcase" aria-hidden="true">
      <div class="login-showcase__brand">
        <span class="login-mark"><BrandMark :size="24" :scale="1.38" /></span>
        <div class="login-brandcopy">
          <span class="login-word">bacmap</span>
          <span class="login-tag">LOCAL GENOMIC OBSERVATORY</span>
        </div>
      </div>

      <div class="login-showcase__copy">
        <p class="login-overline">LOCAL-FIRST PATHOGEN GENOMICS</p>
        <h2 class="login-headline">每一个碱基，<br /><em>皆有迹可循。</em></h2>
        <p class="login-sub">
          从测序数据到不可变证据链，分析、审批与报告全程留在本机。
        </p>
        <ol class="login-principles">
          <li>
            <i>01</i>
            <span>
              <strong>本地计算</strong>
              <small>数据不出本地网络（ADR-16）</small>
            </span>
          </li>
          <li>
            <i>02</i>
            <span>
              <strong>确定性管线</strong>
              <small>任务、门与证据链可复现</small>
            </span>
          </li>
          <li>
            <i>03</i>
            <span>
              <strong>人工签批</strong>
              <small>可信确认面留在 bacmap</small>
            </span>
          </li>
        </ol>
      </div>

      <svg class="login-orbit" viewBox="0 0 560 560" focusable="false">
        <circle class="lo-core" cx="280" cy="280" r="230" />
        <circle class="lo-tick" cx="280" cy="280" r="262" />
        <g class="login-orbit__slow">
          <circle
            class="lo-accent"
            cx="280"
            cy="280"
            r="228"
            stroke-dasharray="320 120 22 120"
            transform="rotate(-28 280 280)"
          />
          <circle class="lo-dot" cx="280" cy="52" r="5" />
        </g>
        <g class="login-orbit__rev">
          <circle
            class="lo-aqua"
            cx="280"
            cy="280"
            r="174"
            stroke-dasharray="64 22 10 22"
            transform="rotate(16 280 280)"
          />
          <circle class="lo-dot-aqua" cx="280" cy="106" r="3.5" />
        </g>
        <circle class="lo-base" cx="280" cy="280" r="124" />
        <path
          class="lo-pulse"
          d="M 8 280 H 140 L 160 252 L 180 314 L 200 214 L 220 354 L 238 280 H 552"
        />
      </svg>

      <div class="login-showcase__foot">
        <span>LOCAL NODE</span>
        <span>D1–D4 / LOCAL ONLY</span>
      </div>
    </aside>

    <section class="login-panel" aria-labelledby="login-title">
      <div class="login-panel__top">
        <span class="login-panel__kicker">CONSOLE ACCESS</span>
        <span class="login-panel__badge">
          <span class="login-panel__dot" aria-hidden="true" />
          LOCAL
        </span>
      </div>

      <h1 id="login-title" class="login-title">登录控制台</h1>

      <p v-if="loading" class="login-hint">正在检查登录状态…</p>

      <template v-else-if="auth?.enabled && auth?.mode === 'accounts'">
        <p v-if="auth?.accounts_ready === false" class="login-hint">
          尚未创建账号。请在本机执行
          <code>bacmap user create --role admin</code> 后刷新。
        </p>
        <template v-else>
          <p class="login-hint">使用本地账号登录控制台。</p>
          <form class="login-form" @submit.prevent="submit">
            <label class="field__label" for="login-username">用户名</label>
            <input
              id="login-username"
              v-model="username"
              class="input"
              type="text"
              autocomplete="username"
              autofocus
              required
            />
            <label class="field__label" for="login-password">密码</label>
            <input
              id="login-password"
              v-model="password"
              class="input"
              type="password"
              autocomplete="current-password"
              required
            />
            <p v-if="error" class="form-error" role="alert">{{ error }}</p>
            <button
              class="btn btn--primary login-submit"
              type="submit"
              :disabled="submitting || !username.trim() || !password"
            >
              <span v-if="submitting" class="spinner" />
              <Icon v-else name="shield" />
              登录
            </button>
          </form>
          <p class="login-foot">账号与密码只保存在本机数据库。</p>
        </template>
      </template>

      <template v-else-if="auth?.enabled && auth?.mode === 'personal'">
        <p v-if="auth?.personal_ready === false" class="login-hint">
          个人模式尚未初始化。请在本机执行
          <code>bacmap personal init</code> 生成访问密钥后刷新。
        </p>
        <template v-else>
          <p class="login-hint">输入个人访问密钥（<code>bk_…</code>）进入控制台。</p>
          <form class="login-form" @submit.prevent="submit">
            <label class="field__label" for="login-token">访问密钥</label>
            <input
              id="login-token"
              v-model="token"
              class="input"
              type="password"
              autocomplete="current-password"
              autofocus
              required
            />
            <p v-if="error" class="form-error" role="alert">{{ error }}</p>
            <button
              class="btn btn--primary login-submit"
              type="submit"
              :disabled="submitting || !token.trim()"
            >
              <span v-if="submitting" class="spinner" />
              <Icon v-else name="shield" />
              登录
            </button>
          </form>
          <p class="login-foot">个人模式拥有全部功能；密钥只保存在本机。</p>
        </template>
      </template>

      <template v-else-if="auth?.enabled && auth?.mode === 'cookie'">
        <p class="login-hint">
          输入部署令牌（环境变量 <code>BACMAP_WEB_TOKEN</code>）进入本机控制台。
        </p>
        <form class="login-form" @submit.prevent="submit">
          <label class="field__label" for="login-token">访问令牌</label>
          <input
            id="login-token"
            v-model="token"
            class="input"
            type="password"
            autocomplete="current-password"
            autofocus
            required
          />
          <p v-if="error" class="form-error" role="alert">{{ error }}</p>
          <button
            class="btn btn--primary login-submit"
            type="submit"
            :disabled="submitting || !token.trim()"
          >
            <span v-if="submitting" class="spinner" />
            <Icon v-else name="shield" />
            登录
          </button>
        </form>
        <p class="login-foot">令牌只用于本机/局域网控制台登录，不会离开本机。</p>
      </template>

      <template v-else-if="auth && !auth.enabled">
        <p class="login-hint">
          鉴权未启用（未设置 <code>BACMAP_WEB_TOKEN</code>），本机用户即全权操作员，可直接进入控制台。
        </p>
        <a class="btn btn--primary login-submit" :href="next">进入控制台</a>
      </template>

      <template v-else-if="auth?.mode === 'bearer'">
        <p class="login-hint">
          当前为 <strong>bearer</strong> 模式（仅供 API 客户端）。浏览器登录需设置
          <code>BACMAP_WEB_AUTH=cookie</code> 后重启服务。
        </p>
        <a class="btn login-submit" :href="consoleRootPath()">返回控制台</a>
      </template>

      <template v-else>
        <p class="login-hint">{{ error || '无法获取登录状态。' }}</p>
        <button class="btn login-submit" type="button" @click="refresh">
          <Icon name="refresh-cw" />
          重试
        </button>
      </template>

      <p class="login-panel__meta">BACMAP CONSOLE · 本地验证 · 无外部依赖</p>
    </section>
  </div>
</template>

<style scoped>
.login-screen {
  display: grid;
  grid-template-columns: minmax(0, 1.14fr) minmax(430px, 0.86fr);
  min-height: 100dvh;
  background: var(--bg);
}

/* ---------- Showcase (left) ---------- */
.login-showcase {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 28px;
  min-height: 100dvh;
  padding: 36px 44px 30px;
  overflow: hidden;
  border-right: 1px solid var(--border-subtle);
  background:
    radial-gradient(90% 70% at 8% 6%, var(--accent-soft), transparent 58%),
    linear-gradient(155deg, var(--panel), var(--bg));
}

.login-showcase__brand,
.login-showcase__copy,
.login-showcase__foot {
  position: relative;
  z-index: 1;
}

.login-showcase__brand {
  display: flex;
  align-items: center;
  gap: 11px;
}

.login-mark {
  display: inline-grid;
  width: 34px;
  height: 34px;
  flex: none;
  border: 1px solid var(--accent-line);
  border-radius: 11px;
  place-items: center;
  background: var(--accent);
  color: var(--on-accent);
  box-shadow: 0 10px 24px -14px rgba(0, 0, 0, 0.8);
}

.login-brandcopy {
  display: flex;
  flex-direction: column;
  line-height: 1.05;
}

.login-word {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.01em;
}

.login-tag {
  margin-top: 3px;
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 8px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
}

.login-showcase__copy {
  max-width: 580px;
  margin: auto 0;
}

.login-overline {
  display: flex;
  align-items: center;
  gap: 9px;
  padding-left: 9px;
  border-left: 2px solid var(--accent);
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: 9.5px;
  font-weight: 600;
  letter-spacing: 0.17em;
  line-height: 1.2;
}

.login-headline {
  margin-top: 18px;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: clamp(42px, 5vw, 68px);
  font-weight: 680;
  letter-spacing: -0.02em;
  line-height: 1.08;
}

.login-headline em {
  color: var(--accent);
  font-family: var(--font-editorial);
  font-style: italic;
  font-weight: 500;
  letter-spacing: -0.02em;
}

.login-sub {
  max-width: 40ch;
  margin-top: 18px;
  color: var(--text-2);
  font-size: 14px;
  line-height: 1.8;
}

.login-principles {
  display: grid;
  gap: 8px;
  max-width: 390px;
  margin: 28px 0 0;
  padding: 0;
  list-style: none;
}

.login-principles li {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 9px 12px;
  border: 1px solid var(--border-subtle);
  border-radius: 12px;
  background: var(--surface-soft);
}

.login-principles i {
  color: var(--accent);
  font-family: var(--font-mono);
  font-size: 9px;
  font-style: normal;
  letter-spacing: 0.08em;
}

.login-principles span {
  display: flex;
  flex-direction: column;
  line-height: 1.35;
}

.login-principles strong {
  color: var(--text-2);
  font-size: 12.5px;
  font-weight: 600;
}

.login-principles small {
  color: var(--text-4);
  font-size: 10.5px;
}

.login-showcase__foot {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 9px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
}

.login-orbit {
  position: absolute;
  right: -150px;
  bottom: -150px;
  z-index: 0;
  width: min(64vw, 640px);
  height: auto;
  overflow: visible;
  opacity: 0.85;
  pointer-events: none;
}

.login-orbit .lo-core {
  fill: var(--accent-soft);
}

.login-orbit .lo-tick {
  fill: none;
  stroke: var(--border);
  stroke-width: 6;
  stroke-dasharray: 1 14;
  opacity: 0.75;
}

.login-orbit .lo-base {
  fill: none;
  stroke: var(--border-strong);
  stroke-width: 1;
}

.login-orbit .lo-accent {
  fill: none;
  stroke: var(--accent);
  stroke-linecap: round;
  stroke-width: 1.4;
  opacity: 0.75;
}

.login-orbit .lo-aqua {
  fill: none;
  stroke: var(--glow-aqua, #5eead4);
  stroke-linecap: round;
  stroke-width: 1;
  opacity: 0.6;
}

.login-orbit .lo-dot {
  fill: var(--accent);
}

.login-orbit .lo-dot-aqua {
  fill: var(--glow-aqua, #5eead4);
}

.login-orbit .lo-pulse {
  fill: none;
  stroke: var(--accent);
  stroke-width: 2;
  stroke-linecap: round;
  stroke-linejoin: round;
  stroke-dasharray: 16 12;
  opacity: 0.8;
  animation: hero-dash 14s linear infinite;
}

.login-orbit__slow {
  transform-box: view-box;
  transform-origin: 280px 280px;
  animation: hero-orbit 110s linear infinite;
}

.login-orbit__rev {
  transform-box: view-box;
  transform-origin: 280px 280px;
  animation: hero-orbit-rev 80s linear infinite;
}

/* ---------- Login panel (right) ---------- */
.login-panel {
  align-self: center;
  justify-self: center;
  width: min(430px, calc(100% - 48px));
  margin: 32px auto;
  padding: 34px;
  border: 1px solid var(--border);
  border-radius: 24px;
  background: var(--panel);
  box-shadow: var(--shadow-pop);
}

.login-panel__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 22px;
}

.login-panel__kicker {
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 9px;
  font-weight: 600;
  letter-spacing: 0.16em;
}

.login-panel__badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 8px;
  border: 1px solid var(--border-subtle);
  border-radius: 999px;
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: 8.5px;
  font-weight: 600;
  letter-spacing: 0.12em;
}

.login-panel__dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--st-ok-dot);
  box-shadow: 0 0 8px var(--st-ok-dot);
}

.login-title {
  margin: 0 0 10px;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 660;
  letter-spacing: -0.01em;
  line-height: 1.2;
}

.login-hint {
  margin: 0 0 20px;
  color: var(--text-3);
  font-size: var(--fs-sm);
  line-height: 1.7;
}

.login-hint code {
  padding: 1px 5px;
  border: 1px solid var(--border-subtle);
  border-radius: 5px;
  background: var(--code-bg);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: var(--fs-xs);
}

.login-form {
  display: grid;
  gap: 10px;
}

.login-form .field__label {
  margin-top: 2px;
  margin-bottom: 0;
  color: var(--text-3);
  font-size: var(--fs-xs);
  font-weight: 550;
  letter-spacing: 0.02em;
}

.login-form .input {
  height: 42px;
  padding: 0 13px;
  border-radius: 11px;
}

.login-submit {
  justify-content: center;
  width: 100%;
  height: 42px;
  margin-top: 8px;
  border-radius: 11px;
}

.login-foot {
  margin: 18px 0 0;
  color: var(--text-4);
  font-size: var(--fs-2xs);
  line-height: 1.6;
}

.login-panel__meta {
  margin: 22px 0 0;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 8.5px;
  letter-spacing: 0.08em;
}

@media (max-width: 980px) {
  .login-screen {
    grid-template-columns: 1fr;
  }

  .login-showcase {
    min-height: auto;
    gap: 18px;
    padding: 24px 24px 22px;
    border-right: 0;
    border-bottom: 1px solid var(--border-subtle);
  }

  .login-showcase__copy {
    margin: 4px 0 0;
  }

  .login-headline {
    margin-top: 10px;
    font-size: clamp(28px, 7vw, 40px);
  }

  .login-sub,
  .login-principles,
  .login-showcase__foot,
  .login-orbit {
    display: none;
  }

  .login-panel {
    width: min(430px, calc(100% - 32px));
    margin: 24px auto 36px;
    padding: 28px 24px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .login-orbit__slow,
  .login-orbit__rev {
    animation: none;
  }
}
</style>
