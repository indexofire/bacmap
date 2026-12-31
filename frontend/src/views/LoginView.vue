<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import Icon from '../components/Icon.vue'
import BrandMark from '../components/BrandMark.vue'
import { api } from '../api'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import { consoleRootPath, safeNextPath } from '../lib/navigation'

const route = useRoute()
const { auth, refreshAuth } = useAuth()
const refreshGuard = useLatestRequest()
let unmounted = false
const loading = ref(true)
const submitting = ref(false)
const token = ref('')
const username = ref('')
const password = ref('')
const error = ref('')

// 只接受本控制台挂载路径：与后端 safe_next 等价并包含反斜杠/编码绕过防护。
const next = computed(() => safeNextPath(route.query.next, consoleRootPath()))

onMounted(() => void refresh())
onBeforeUnmount(() => {
  unmounted = true
  refreshGuard.invalidate()
})

async function refresh() {
  const token = refreshGuard.next()
  loading.value = true
  error.value = ''
  try {
    const current = await refreshAuth()
    if (unmounted || !refreshGuard.isCurrent(token)) return
    if (current?.enabled && current.authenticated) {
      window.location.assign(next.value)
    }
  } catch (err) {
    if (unmounted || !refreshGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '无法获取登录状态'
  } finally {
    if (!unmounted && refreshGuard.isCurrent(token)) loading.value = false
  }
}

async function submit() {
  if (submitting.value || unmounted) return
  const accounts = auth.value?.mode === 'accounts'
  if (accounts && (!username.value.trim() || !password.value)) return
  if (!accounts && !token.value.trim()) return
  submitting.value = true
  error.value = ''
  try {
    const result = accounts
      ? await api.loginAccount(username.value.trim(), password.value, next.value)
      : await api.login(token.value.trim(), next.value)
    if (unmounted) return
    window.location.assign(safeNextPath(result.next, next.value))
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '登录失败'
  } finally {
    if (!unmounted) submitting.value = false
  }
}
</script>

<template>
  <div class="login-screen">
    <aside class="login-showcase" aria-hidden="true">
      <div class="login-showcase__brand">
        <span class="brand-mark"><BrandMark :size="20" :scale="1.24" /></span>
        <div class="login-brandcopy">
          <span class="login-word">bacmap</span>
          <span class="login-tag">PATHOGEN GENOMICS · LOCAL</span>
        </div>
      </div>

      <div class="login-showcase__copy">
        <p class="overline overline--accent login-overline">LOCAL-FIRST PATHOGEN GENOMICS</p>
        <h2 class="login-headline">病原基因组，<br /><em>留在本地。</em></h2>
        <p class="login-sub">
          从测序读段、确定性生信管线到不可变证据链，分析、人工签批与报告全部留在本机工作站。
        </p>

        <figure class="login-plate">
          <!-- Single-play fine-line phylogenetic cladogram & colony plate -->
          <svg class="login-phylo" viewBox="0 0 460 156" fill="none" focusable="false">
            <line x1="16" y1="78" x2="86" y2="78" class="phylo-branch phylo-b1" />
            <path d="M86 30 V126" class="phylo-branch phylo-b1" />
            <line x1="86" y1="30" x2="184" y2="30" class="phylo-branch phylo-b2" />
            <path d="M184 14 V48" class="phylo-branch phylo-b2" />
            <line x1="184" y1="14" x2="310" y2="14" class="phylo-branch phylo-b3" />
            <line x1="184" y1="48" x2="262" y2="48" class="phylo-branch phylo-b3" />
            <path d="M262 36 V60" class="phylo-branch phylo-b4" />
            <line x1="262" y1="36" x2="346" y2="36" class="phylo-branch phylo-b4" />
            <line x1="262" y1="60" x2="328" y2="60" class="phylo-branch phylo-b4" />

            <line x1="86" y1="126" x2="152" y2="126" class="phylo-branch phylo-b2" />
            <path d="M152 96 V142" class="phylo-branch phylo-b2" />
            <line x1="152" y1="96" x2="240" y2="96" class="phylo-branch phylo-b3" />
            <path d="M240 82 V110" class="phylo-branch phylo-b3" />
            <line x1="240" y1="82" x2="338" y2="82" class="phylo-branch phylo-b4" />
            <line x1="240" y1="110" x2="300" y2="110" class="phylo-branch phylo-b4" />
            <line x1="152" y1="142" x2="286" y2="142" class="phylo-branch phylo-b3" />

            <circle cx="310" cy="14" r="3.5" class="phylo-leaf" />
            <circle cx="346" cy="36" r="4.5" class="phylo-leaf phylo-leaf--accent" />
            <circle cx="328" cy="60" r="4.5" class="phylo-leaf phylo-leaf--accent" />
            <circle cx="338" cy="82" r="3.5" class="phylo-leaf" />
            <circle cx="300" cy="110" r="3.5" class="phylo-leaf" />
            <circle cx="286" cy="142" r="3.5" class="phylo-leaf" />

            <text x="362" y="40" class="phylo-label phylo-label--accent">ST11 · Δ2 SNP</text>
            <text x="344" y="64" class="phylo-label phylo-label--accent">ST11 · 聚集预警</text>
            <text x="322" y="18" class="phylo-label">K. pneumoniae</text>
            <text x="350" y="86" class="phylo-label">S. enterica</text>
            <text x="312" y="114" class="phylo-label">E. coli O157</text>
            <text x="298" y="146" class="phylo-label">V. parahaemolyticus</text>
          </svg>
          <figcaption class="login-plate__cap">
            图版 · 本地 cgMLST 与核心 SNP 溯源图谱（零外网连接）
          </figcaption>
        </figure>

        <ol class="login-principles">
          <li>
            <span class="mono">01</span>
            <div>
              <strong>本地计算</strong>
              <small>D3 / D4 敏感数据绝不出本地网络（ADR-16）</small>
            </div>
          </li>
          <li>
            <span class="mono">02</span>
            <div>
              <strong>确定性管线</strong>
              <small>任务、版本化 GOM 对象与运行证据链可复现</small>
            </div>
          </li>
          <li>
            <span class="mono">03</span>
            <div>
              <strong>人工签批</strong>
              <small>基线发布与高风险写操作经可信界面签字确认</small>
            </div>
          </li>
        </ol>
      </div>

      <footer class="login-showcase__foot mono">
        <span>LOCAL WORKSTATION</span>
        <span>D1–D4 · ADR-16 · ZERO REMOTE ASSETS</span>
      </footer>
    </aside>

    <main class="login-stage">
      <section class="login-panel" aria-labelledby="login-title">
        <div class="login-panel__top">
          <span class="overline">CONSOLE ACCESS</span>
          <span class="login-panel__badge mono">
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
            <p class="login-hint">使用本地账号进入控制台。</p>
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
            <p class="login-foot">账号与密码仅保存在本机数据库。</p>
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
            <p class="login-foot">个人模式拥有全部功能；密钥仅保存在本机。</p>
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
          <p class="login-foot">令牌仅用于本机/局域网控制台登录，不会离开本机。</p>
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
          <a class="btn btn--ghost login-submit" :href="consoleRootPath()">返回控制台</a>
        </template>

        <template v-else>
          <p class="login-hint">{{ error || '无法获取登录状态。' }}</p>
          <button class="btn btn--ghost login-submit" type="button" @click="refresh">
            <Icon name="refresh-cw" />
            重试
          </button>
        </template>

        <p class="login-panel__meta mono">BACMAP CONSOLE · 本地验证 · 无外部依赖</p>
      </section>
    </main>
  </div>
</template>

<style scoped>
.login-screen {
  display: grid;
  grid-template-columns: minmax(0, 1.18fr) minmax(420px, 0.82fr);
  min-height: 100dvh;
  background: var(--bg);
}

/* ---------- Editorial Showcase (left) ---------- */
.login-showcase {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 28px;
  min-height: 100dvh;
  padding: 36px 56px 32px;
  border-right: 1px solid var(--border);
  background: var(--panel);
}

.login-showcase__brand {
  display: flex;
  align-items: center;
  gap: 11px;
}

.login-brandcopy {
  display: flex;
  flex-direction: column;
  line-height: 1;
}

.login-word {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 24px;
  font-weight: 500;
  letter-spacing: -0.02em;
}

.login-tag {
  margin-top: 3px;
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 9px;
  letter-spacing: 0.14em;
  text-transform: uppercase;
}

.login-showcase__copy {
  max-width: 580px;
  margin: auto 0;
}

.login-overline {
  margin-bottom: 14px;
}

.login-headline {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: clamp(44px, 5vw, var(--fs-hero));
  font-weight: 480;
  font-variation-settings: "opsz" 72;
  letter-spacing: -0.02em;
  line-height: 1.08;
}

.login-headline em {
  color: var(--accent);
  font-style: italic;
  font-weight: 450;
}

.login-sub {
  max-width: 44ch;
  margin-top: 18px;
  color: var(--text-3);
  font-size: 15px;
  line-height: 1.75;
}

.login-plate {
  margin: 28px 0 0;
  padding: 18px 20px 14px;
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
}

.login-phylo {
  display: block;
  width: 100%;
  max-width: 460px;
  height: auto;
}

.phylo-branch {
  stroke: var(--text-2);
  stroke-width: 1.2;
  stroke-linecap: square;
  stroke-dasharray: 240;
  stroke-dashoffset: 240;
  animation: draw-line 1.4s var(--ease-out) forwards;
}

.phylo-b2 {
  animation-delay: 180ms;
}
.phylo-b3 {
  animation-delay: 360ms;
}
.phylo-b4 {
  animation-delay: 520ms;
}

.phylo-leaf {
  fill: var(--surface);
  stroke: var(--text-1);
  stroke-width: 1.3;
  opacity: 0;
  animation: fade-dot 320ms var(--ease-out) 860ms forwards;
}

.phylo-leaf--accent {
  fill: var(--accent);
  stroke: var(--accent);
}

.phylo-label {
  fill: var(--text-3);
  font-family: var(--font-mono);
  font-size: 10px;
  opacity: 0;
  animation: fade-dot 360ms var(--ease-out) 960ms forwards;
}

.phylo-label--accent {
  fill: var(--accent);
  font-weight: 500;
}

@keyframes draw-line {
  to {
    stroke-dashoffset: 0;
  }
}

@keyframes fade-dot {
  to {
    opacity: 1;
  }
}

.login-plate__cap {
  margin-top: 10px;
  color: var(--text-3);
  font-family: var(--font-display);
  font-size: 13px;
  font-style: italic;
}

.login-principles {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
  margin: 24px 0 0;
  padding: 0;
  list-style: none;
}

.login-principles li {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.login-principles span {
  color: var(--accent);
  font-size: 11px;
  font-weight: 500;
}

.login-principles strong {
  display: block;
  color: var(--text-1);
  font-size: 13px;
  font-weight: 600;
}

.login-principles small {
  display: block;
  margin-top: 2px;
  color: var(--text-3);
  font-size: 12px;
  line-height: 1.5;
}

.login-showcase__foot {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
  color: var(--text-4);
  font-size: 10.5px;
  letter-spacing: 0.1em;
}

/* ---------- Login stage & card (right) ---------- */
.login-stage {
  display: grid;
  place-items: center;
  padding: 32px 24px;
  background: var(--bg);
}

.login-panel {
  width: min(420px, 100%);
  padding: 34px 32px 28px;
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
  background: var(--surface);
  box-shadow: var(--shadow-pop);
}

.login-panel__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 22px;
}

.login-panel__badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 9px;
  border: 1px solid var(--border);
  border-radius: 999px;
  color: var(--text-3);
  font-size: 10px;
  letter-spacing: 0.1em;
}

.login-panel__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--st-ok-dot);
}

.login-title {
  margin: 0 0 14px;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 30px;
  font-weight: 500;
  letter-spacing: -0.015em;
  line-height: 1.16;
}

.login-hint {
  margin: 0 0 22px;
  color: var(--text-3);
  font-size: var(--fs-sm);
  line-height: 1.65;
}

.login-form {
  display: grid;
  gap: 10px;
}

.login-form .field__label {
  margin-top: 4px;
  margin-bottom: 0;
}

.login-form .input {
  height: 40px;
}

.login-submit {
  width: 100%;
  height: 40px;
  margin-top: 10px;
}

.login-foot {
  margin: 18px 0 0;
  color: var(--text-4);
  font-size: var(--fs-xs);
  line-height: 1.6;
}

.login-panel__meta {
  margin: 22px 0 0;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
  color: var(--text-4);
  font-size: 10.5px;
  letter-spacing: 0.08em;
}

@media (max-width: 980px) {
  .login-screen {
    grid-template-columns: 1fr;
    grid-template-rows: auto 1fr;
  }

  .login-showcase {
    min-height: auto;
    justify-content: flex-start;
    gap: 18px;
    padding: 22px 24px 24px;
    border-right: 0;
    border-bottom: 1px solid var(--border);
  }

  .login-showcase__copy {
    margin: 0;
  }

  .login-headline {
    font-size: clamp(28px, 7vw, 38px);
  }

  .login-sub,
  .login-plate,
  .login-principles,
  .login-showcase__foot {
    display: none;
  }

  .login-stage {
    padding: 24px 16px 40px;
  }

  .login-panel {
    padding: 26px 22px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .phylo-branch {
    stroke-dashoffset: 0;
    animation: none;
  }
  .phylo-leaf,
  .phylo-label {
    opacity: 1;
    animation: none;
  }
}
</style>
