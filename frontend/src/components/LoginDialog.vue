<script setup lang="ts">
/**
 * 登录弹层：侧栏底部「登录」打开。
 *
 * 复用 `/api/v1/auth/login` 的三种凭据形态（与服务端 `accounts` / `personal` /
 * `cookie|bearer` 一致），登录成功后整页回到当前路由（会话 cookie 由服务端设置）。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api } from '../api'
import type { AuthStatus } from '../types'
import { consoleRootPath, safeNextPath } from '../lib/navigation'

const props = defineProps<{ open: boolean; auth: AuthStatus | null }>()
const emit = defineEmits<{ close: []; done: [] }>()

const username = ref('')
const password = ref('')
const token = ref('')
const busy = ref(false)
const error = ref('')
const firstField = ref<HTMLInputElement>()

const mode = computed(() => props.auth?.mode ?? 'bearer')
const isAccounts = computed(() => mode.value === 'accounts')
const isPersonal = computed(() => mode.value === 'personal')

const canSubmit = computed(() => {
  if (busy.value) return false
  if (isAccounts.value) return !!username.value.trim() && !!password.value
  return !!token.value.trim()
})

function reset() {
  username.value = ''
  password.value = ''
  token.value = ''
  error.value = ''
  busy.value = false
}

watch(
  () => props.open,
  async (open) => {
    if (!open) return
    reset()
    await nextTick()
    firstField.value?.focus()
  },
)

function onKey(event: KeyboardEvent) {
  if (event.key === 'Escape' && props.open && !busy.value) emit('close')
}
onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))

async function submit() {
  if (!canSubmit.value) return
  busy.value = true
  error.value = ''
  const next = safeNextPath(
    `${window.location.pathname}${window.location.search}`,
    consoleRootPath(),
  )
  try {
    const result = isAccounts.value
      ? await api.loginAccount(username.value.trim(), password.value, next)
      : await api.login(token.value.trim(), next)
    window.location.assign(safeNextPath(result.next, next))
    emit('done')
  } catch (err) {
    error.value = err instanceof Error ? err.message : '登录失败'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <template v-if="open">
      <div class="overlay" @click="!busy && emit('close')" />
      <div class="modal modal--login" role="dialog" aria-modal="true" aria-labelledby="login-dialog-title">
        <div class="modal__head">
          <h2 id="login-dialog-title" class="modal__title">登录控制台</h2>
          <button class="icon-btn" type="button" aria-label="关闭" :disabled="busy" @click="emit('close')">
            <Icon name="x" :size="15" />
          </button>
        </div>

        <form class="form" @submit.prevent="submit">
          <template v-if="isAccounts">
            <div class="field">
              <label class="field__label" for="login-username">用户名</label>
              <input
                id="login-username"
                ref="firstField"
                v-model="username"
                class="input"
                autocomplete="username"
                required
              />
            </div>
            <div class="field">
              <label class="field__label" for="login-password">密码</label>
              <input
                id="login-password"
                v-model="password"
                class="input"
                type="password"
                autocomplete="current-password"
                required
              />
            </div>
            <p v-if="auth?.accounts_ready === false" class="settings-note login-dialog__note">
              <Icon name="alert-circle" :size="14" />
              <span>尚未创建账号：先在本机执行 <code>bacmap user create --role admin</code>。</span>
            </p>
          </template>

          <template v-else>
            <div class="field">
              <label class="field__label" for="login-token">
                {{ isPersonal ? '访问密钥' : '访问令牌' }}
                <span class="field__optional">{{ isPersonal ? 'bk_…' : 'Bearer' }}</span>
              </label>
              <input
                id="login-token"
                ref="firstField"
                v-model="token"
                type="password"
                class="input input--mono"
                autocomplete="current-password"
                :placeholder="isPersonal ? 'bk_…' : '粘贴访问令牌'"
                required
              />
            </div>
            <p v-if="isPersonal && auth?.personal_ready === false" class="settings-note login-dialog__note">
              <Icon name="alert-circle" :size="14" />
              <span>尚未初始化个人模式：执行 <code>bacmap personal init</code> 生成密钥。</span>
            </p>
          </template>

          <div v-if="error" class="form-error" role="alert">{{ error }}</div>

          <div class="form__actions login-dialog__foot">
            <button class="btn btn--ghost" type="button" :disabled="busy" @click="emit('close')">
              <Icon name="x" :size="14" />
              取消
            </button>
            <button class="btn btn--primary" type="submit" :disabled="!canSubmit">
              <span v-if="busy" class="spinner" />
              <Icon v-else name="log-in" :size="14" />
              登录
            </button>
          </div>
        </form>
      </div>
    </template>
  </Teleport>
</template>

<style scoped>
.login-dialog__note {
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-left: 2px solid var(--accent);
  border-radius: var(--r-ctl);
  background: var(--surface);
}

.login-dialog__note .icon {
  margin-top: 2px;
  color: var(--accent);
}

.login-dialog__foot {
  margin-top: 4px;
  padding-top: 14px;
  border-top: 1px solid var(--border-subtle);
}
</style>
