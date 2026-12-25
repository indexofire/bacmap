<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import EmptyState from '../components/EmptyState.vue'
import Icon from '../components/Icon.vue'
import SortableTh from '../components/SortableTh.vue'
import { api } from '../api'
import { useTableSort } from '../composables/useTableSort'
import { sortRows } from '../lib/sortRows'
import { useAuth } from '../composables/useAuth'
import { useLatestRequest } from '../composables/useLatestRequest'
import type { UserRow } from '../types'

type SortKey = 'username' | 'role' | 'disabled' | 'created_at' | 'updated_at'
const { sort, order, changeSort } = useTableSort<SortKey>('bacmap-users-sort', 'created_at')
const rows = ref<UserRow[]>([])

const orderedRows = computed(() =>
  sortRows(rows.value, sort.value, order.value, 'user_id'),
)
const { auth } = useAuth()
const authMode = computed(() => auth.value?.mode ?? '')

const AUTH_MODE_LABELS: Record<string, string> = {
  disabled: '未启用（本机免登录）',
  bearer: 'API 令牌（Bearer）',
  cookie: '单令牌浏览器登录',
  personal: '个人访问密钥',
}
const authModeLabel = computed(() => AUTH_MODE_LABELS[authMode.value] ?? authMode.value)
const loading = ref(true)
const error = ref('')
const message = ref('')

const username = ref('')
const password = ref('')
const displayName = ref('')
const role = ref<UserRow['role']>('user')
const creating = ref(false)

const selected = ref<UserRow | null>(null)
const tokens = ref<Array<Record<string, unknown>>>([])
const tokenName = ref('')
const newToken = ref('')
const tokenBusy = ref(false)
const tokensGuard = useLatestRequest()
const resetTarget = ref<UserRow | null>(null)
const newPassword = ref('')
const resetBusy = ref(false)
const resetError = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    rows.value = await api.listUsers()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载用户失败'
  } finally {
    loading.value = false
  }
}

async function createUser() {
  if (!username.value.trim() || password.value.length < 8) return
  creating.value = true
  error.value = ''
  message.value = ''
  try {
    await api.createUser({
      username: username.value.trim(),
      password: password.value,
      role: role.value,
      display_name: displayName.value.trim(),
    })
    username.value = ''
    password.value = ''
    displayName.value = ''
    role.value = 'user'
    message.value = '用户已创建'
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '创建失败'
  } finally {
    creating.value = false
  }
}

async function changeRole(user: UserRow, value: string, selectEl?: HTMLSelectElement | null) {
  try {
    await api.setUserRole(user.user_id, value as UserRow['role'])
    message.value = `${user.username} 的角色已更新`
    await load()
  } catch (err) {
    if (selectEl) selectEl.value = user.role
    error.value = err instanceof Error ? err.message : '修改失败'
  }
}

async function toggleDisabled(user: UserRow) {
  try {
    await api.setUserDisabled(user.user_id, !user.disabled)
    message.value = `${user.username} 已${user.disabled ? '启用' : '停用'}`
    await load()
  } catch (err) {
    error.value = err instanceof Error ? err.message : '操作失败'
  }
}

function resetPassword(user: UserRow) {
  resetTarget.value = user
  newPassword.value = ''
  resetError.value = ''
}

async function confirmResetPassword() {
  const user = resetTarget.value
  if (!user || resetBusy.value) return
  if (newPassword.value.length < 8) {
    resetError.value = '新密码至少 8 位'
    return
  }
  resetBusy.value = true
  resetError.value = ''
  try {
    await api.resetUserPassword(user.user_id, newPassword.value)
    message.value = `${user.username} 的密码已重置`
    resetTarget.value = null
    newPassword.value = ''
  } catch (err) {
    resetError.value = err instanceof Error ? err.message : '重置失败'
  } finally {
    resetBusy.value = false
  }
}

async function openTokens(user: UserRow) {
  const token = tokensGuard.next()
  selected.value = user
  tokens.value = []
  newToken.value = ''
  tokenName.value = ''
  try {
    const items = await api.listUserTokens(user.user_id)
    if (!tokensGuard.isCurrent(token) || selected.value?.user_id !== user.user_id) return
    tokens.value = items
  } catch (err) {
    if (!tokensGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载令牌失败'
  }
}

async function createToken() {
  const target = selected.value
  if (!target || tokenBusy.value) return
  const token = tokensGuard.next()
  tokenBusy.value = true
  try {
    const result = await api.createUserToken(target.user_id, tokenName.value)
    const items = await api.listUserTokens(target.user_id)
    if (!tokensGuard.isCurrent(token) || selected.value?.user_id !== target.user_id) return
    newToken.value = result.token
    tokens.value = items
  } catch (err) {
    if (tokensGuard.isCurrent(token)) {
      error.value = err instanceof Error ? err.message : '创建令牌失败'
    }
  } finally {
    tokenBusy.value = false
  }
}

async function revokeToken(tokenId: string) {
  const target = selected.value
  if (!target || tokenBusy.value) return
  const token = tokensGuard.next()
  tokenBusy.value = true
  try {
    await api.revokeUserToken(target.user_id, tokenId)
    const items = await api.listUserTokens(target.user_id)
    if (!tokensGuard.isCurrent(token) || selected.value?.user_id !== target.user_id) return
    tokens.value = items
  } catch (err) {
    if (tokensGuard.isCurrent(token)) {
      error.value = err instanceof Error ? err.message : '吊销失败'
    }
  } finally {
    tokenBusy.value = false
  }
}

onMounted(() => void load())
</script>

<template>
  <div>
    <div class="pagehead">
      <div>
        <span class="pagehead__icon"><Icon name="users" :size="25" /></span>
        <h1 class="pagehead__title">用户管理</h1>
        <p class="pagehead__sub">
          admin 管理全部；analyst 可分析、确认与审核；user 只能提交并查看自己的数据。
        </p>
      </div>
      <div class="pagehead__actions">
        <button class="btn btn--ghost" type="button" :disabled="loading" @click="load">
          <Icon name="refresh-cw" />
          刷新
        </button>
      </div>
    </div>

    <div v-if="error" class="form-error" style="margin-bottom: 16px">{{ error }}</div>
    <div v-if="message" class="card__hint" style="margin-bottom: 16px">{{ message }}</div>

    <section v-if="authMode && authMode !== 'accounts'" class="card card--pad info-callout" style="margin-bottom: 16px">
      <h2 class="card__title"><Icon name="shield" /> 账号登录未启用</h2>
      <p class="card__hint" style="margin: 6px 0 0">
        当前鉴权模式：{{ authModeLabel }}。这里创建的账号需设置
        <code>BACMAP_WEB_AUTH=accounts</code>
        并重启 Web 进程后才能用于登录。
      </p>
    </section>

    <section class="card card--pad" style="margin-bottom: 16px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="users" /> 创建用户</h2>
      </div>
      <form class="form" @submit.prevent="createUser">
        <div class="meta-grid">
          <div class="field">
            <label class="field__label" for="new-username">用户名</label>
            <input id="new-username" v-model="username" class="input" autocomplete="off" />
          </div>
          <div class="field">
            <label class="field__label" for="new-display">显示名（可选）</label>
            <input id="new-display" v-model="displayName" class="input" />
          </div>
          <div class="field">
            <label class="field__label" for="new-password">初始密码</label>
            <input
              id="new-password"
              v-model="password"
              class="input"
              type="password"
              autocomplete="new-password"
            />
          </div>
          <div class="field">
            <label class="field__label" for="new-role">角色</label>
            <select id="new-role" v-model="role" class="input">
              <option value="user">user（提交/查看自己）</option>
              <option value="analyst">analyst（分析/确认/审核）</option>
              <option value="researcher">researcher（审核 + 研究热点/挖掘）</option>
              <option value="admin">admin（全部）</option>
            </select>
          </div>
        </div>
        <div class="form__actions">
          <button
            class="btn btn--primary"
            type="submit"
            :disabled="creating || !username.trim() || password.length < 8"
          >
            <span v-if="creating" class="spinner" />
            <Icon v-else name="check" />
            创建
          </button>
        </div>
      </form>
    </section>

    <section class="card">
      <div v-if="loading" class="card__body"><div class="skeleton" style="height: 220px" /></div>
      <div v-else-if="rows.length" class="table-wrap">
        <table class="table">
          <thead>
            <tr>
              <SortableTh label="用户" field="username" :active="sort" :order="order" hint="登录名" @sort="changeSort('username')" />
              <SortableTh label="角色" field="role" :active="sort" :order="order" @sort="changeSort('role')" />
              <SortableTh label="状态" field="disabled" :active="sort" :order="order" hint="启用 / 停用" @sort="changeSort('disabled')" />
              <SortableTh label="创建时间" field="created_at" :active="sort" :order="order" @sort="changeSort('created_at')" />
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in orderedRows" :key="row.user_id">
              <td data-label="用户">
                <strong>{{ row.username }}</strong>
                <span v-if="row.display_name" class="muted"> · {{ row.display_name }}</span>
              </td>
              <td data-label="角色">
                <select
                  class="input"
                  :value="row.role"
                  :disabled="row.username === 'system'"
                  @change="changeRole(row, ($event.target as HTMLSelectElement).value, $event.target as HTMLSelectElement)"
                >
                  <option value="user">user</option>
                  <option value="analyst">analyst</option>
                  <option value="researcher">researcher</option>
                  <option value="admin">admin</option>
                </select>
              </td>
              <td data-label="状态">
                <span :class="row.disabled ? 'muted' : 'mono'">
                  {{ row.disabled ? '已停用' : '正常' }}
                </span>
              </td>
              <td data-label="创建时间">{{ row.created_at.slice(0, 10) }}</td>
              <td data-label="操作">
                <div class="inline-actions">
                  <button class="btn btn--ghost" type="button" @click="resetPassword(row)"><Icon name="lock" />
                    重置密码
                  </button>
                  <button class="btn btn--ghost" type="button" @click="openTokens(row)"><Icon name="key" />
                    令牌
                  </button>
                  <button class="btn btn--ghost" type="button" @click="toggleDisabled(row)">
                    <Icon :name="row.disabled ? 'play' : 'ban'" />
                    {{ row.disabled ? '启用' : '停用' }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <EmptyState v-else title="还没有用户" hint="用上方表单创建，或在本机执行 bacmap user create <用户名> --role admin；角色决定权限（admin / researcher / analyst / user）。" icon="shield" />
    </section>

    <section v-if="selected" class="card card--pad" style="margin-top: 16px">
      <div class="card__head">
        <h2 class="card__title"><Icon name="key" /> {{ selected.username }} 的 API 令牌</h2>
        <button class="btn btn--ghost" type="button" @click="selected = null"><Icon name="x" />关闭</button>
      </div>
      <div v-if="newToken" class="form-error" style="margin-bottom: 12px">
        新令牌只显示一次：<code class="mono">{{ newToken }}</code>
      </div>
      <form class="inline-actions" @submit.prevent="createToken">
        <input v-model="tokenName" class="input" placeholder="令牌用途，如 cli-laptop" />
        <button class="btn btn--primary" type="submit" :disabled="tokenBusy"><Icon name="plus" />创建令牌</button>
      </form>
      <ul v-if="tokens.length" style="margin-top: 12px">
        <li v-for="token in tokens" :key="String(token.id)">
          <span class="mono">{{ token.id }}</span>
          · {{ token.name || '未命名' }}
          · {{ token.revoked ? '已吊销' : '有效' }}
          <button
            v-if="!token.revoked"
            class="btn btn--ghost"
            type="button"
            @click="revokeToken(String(token.id))"
          ><Icon name="ban" />
            吊销
          </button>
        </li>
      </ul>
      <p v-else class="card__hint">还没有令牌。</p>
    </section>
    <ConfirmDialog
      :open="!!resetTarget"
      :title="`重置 ${resetTarget?.username || ''} 的密码？`"
      message="设置新的登录密码；旧密码将立即失效。"
      confirm-label="重置密码"
      :busy="resetBusy"
      :detail="resetError"
      show-reason
      reason-single-line
      reason-input-type="password"
      reason-required
      :reason-min-length="8"
      reason-label="新密码（至少 8 位）"
      reason-placeholder="输入至少 8 位新密码"
      v-model:reason="newPassword"
      @confirm="confirmResetPassword"
      @cancel="resetTarget = null"
    />
  </div>
</template>
