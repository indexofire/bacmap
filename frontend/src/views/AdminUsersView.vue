<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import CopyButton from '../components/CopyButton.vue'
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
type SectionKey = 'users' | 'create' | 'tokens'

const { sort, order, changeSort } = useTableSort<SortKey>('bacmap-users-sort', 'created_at')
const rows = ref<UserRow[]>([])

const orderedRows = computed(() =>
  sortRows(rows.value, sort.value, order.value, 'user_id'),
)
const activeUserCount = computed(() => rows.value.filter((row) => !row.disabled).length)
const privilegedCount = computed(
  () => rows.value.filter((row) => row.role !== 'user' && !row.disabled).length,
)

const { auth } = useAuth()
const authMode = computed(() => auth.value?.mode ?? '')

const AUTH_MODE_LABELS: Record<string, string> = {
  disabled: '未启用（本机免登录）',
  bearer: 'API 令牌（Bearer）',
  cookie: '单令牌浏览器登录',
  personal: '个人访问密钥',
  accounts: '本地账号登录',
}
const authModeLabel = computed(() => AUTH_MODE_LABELS[authMode.value] ?? authMode.value)
const loading = ref(true)
const error = ref('')
const message = ref('')
const activeSection = ref<SectionKey>('users')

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
const listGuard = useLatestRequest()
const userBusy = ref<Record<string, boolean>>({})
let unmounted = false
const resetTarget = ref<UserRow | null>(null)
const newPassword = ref('')
const resetBusy = ref(false)
const resetError = ref('')

function jumpSection(section: SectionKey) {
  activeSection.value = section
  const el = document.getElementById(`users-section-${section}`)
  el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
}

async function load() {
  if (unmounted) return
  const token = listGuard.next()
  loading.value = true
  error.value = ''
  try {
    const items = await api.listUsers()
    if (unmounted || !listGuard.isCurrent(token)) return
    rows.value = items
  } catch (err) {
    if (unmounted || !listGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载用户失败'
  } finally {
    if (!unmounted && listGuard.isCurrent(token)) loading.value = false
  }
}

async function createUser() {
  if (!username.value.trim() || password.value.length < 8 || creating.value) return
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
    if (unmounted) return
    username.value = ''
    password.value = ''
    displayName.value = ''
    role.value = 'user'
    message.value = '用户已创建'
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '创建失败'
  } finally {
    if (!unmounted) creating.value = false
  }
}

async function changeRole(user: UserRow, value: string, selectEl?: HTMLSelectElement | null) {
  if (userBusy.value[user.user_id]) {
    if (selectEl) selectEl.value = user.role
    return
  }
  userBusy.value = { ...userBusy.value, [user.user_id]: true }
  error.value = ''
  try {
    await api.setUserRole(user.user_id, value as UserRow['role'])
    if (unmounted) return
    message.value = `${user.username} 的角色已更新`
    await load()
  } catch (err) {
    if (selectEl) selectEl.value = user.role
    if (!unmounted) error.value = err instanceof Error ? err.message : '修改失败'
  } finally {
    if (!unmounted) {
      const next = { ...userBusy.value }
      delete next[user.user_id]
      userBusy.value = next
    }
  }
}

async function toggleDisabled(user: UserRow) {
  if (userBusy.value[user.user_id]) return
  userBusy.value = { ...userBusy.value, [user.user_id]: true }
  error.value = ''
  try {
    await api.setUserDisabled(user.user_id, !user.disabled)
    if (unmounted) return
    message.value = `${user.username} 已${user.disabled ? '启用' : '停用'}`
    await load()
  } catch (err) {
    if (!unmounted) error.value = err instanceof Error ? err.message : '操作失败'
  } finally {
    if (!unmounted) {
      const next = { ...userBusy.value }
      delete next[user.user_id]
      userBusy.value = next
    }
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
  activeSection.value = 'tokens'
  void nextTick(() => {
    document.getElementById('users-section-tokens')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  })
  try {
    const items = await api.listUserTokens(user.user_id)
    if (unmounted || !tokensGuard.isCurrent(token) || selected.value?.user_id !== user.user_id) return
    tokens.value = items
  } catch (err) {
    if (unmounted || !tokensGuard.isCurrent(token)) return
    error.value = err instanceof Error ? err.message : '加载令牌失败'
  }
}

async function createToken() {
  const target = selected.value
  if (!target || tokenBusy.value) return
  const token = tokensGuard.next()
  tokenBusy.value = true
  error.value = ''
  try {
    const result = await api.createUserToken(target.user_id, tokenName.value.trim())
    if (unmounted || !tokensGuard.isCurrent(token) || selected.value?.user_id !== target.user_id) return
    // 明文令牌只在创建时返回一次：先落地展示再刷新列表，避免列表刷新失败导致密钥永久丢失。
    newToken.value = result.token
    tokenName.value = ''
    try {
      const items = await api.listUserTokens(target.user_id)
      if (unmounted || !tokensGuard.isCurrent(token) || selected.value?.user_id !== target.user_id) return
      tokens.value = items
    } catch (refreshErr) {
      if (!unmounted && tokensGuard.isCurrent(token)) {
        error.value =
          refreshErr instanceof Error
            ? `令牌已创建（请先复制上方密钥），但刷新列表失败：${refreshErr.message}`
            : '令牌已创建（请先复制上方密钥），但刷新列表失败'
      }
    }
  } catch (err) {
    if (!unmounted && tokensGuard.isCurrent(token)) {
      error.value = err instanceof Error ? err.message : '创建令牌失败'
    }
  } finally {
    if (!unmounted) tokenBusy.value = false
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
    if (unmounted || !tokensGuard.isCurrent(token) || selected.value?.user_id !== target.user_id) return
    tokens.value = items
  } catch (err) {
    if (!unmounted && tokensGuard.isCurrent(token)) {
      error.value = err instanceof Error ? err.message : '吊销失败'
    }
  } finally {
    if (!unmounted) tokenBusy.value = false
  }
}

onMounted(() => void load())
onBeforeUnmount(() => {
  unmounted = true
  listGuard.invalidate()
  tokensGuard.invalidate()
})
</script>

<template>
  <div>
    <header class="pagehead">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="users" :size="14" /></span>
          系统
        </div>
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
    </header>

    <div v-if="error" class="form-error users-alert" role="alert">{{ error }}</div>
    <div v-if="message" class="form-success users-alert" role="status">{{ message }}</div>

    <section v-if="authMode && authMode !== 'accounts'" class="card card--pad info-callout users-alert">
      <h2 class="card__title"><Icon name="shield" /> 账号登录未启用</h2>
      <p class="users-callout-body">
        当前鉴权模式：{{ authModeLabel }}。这里创建的账号需设置
        <code>BACMAP_WEB_AUTH=accounts</code>
        并重启 Web 进程后才能用于登录。
      </p>
    </section>

    <section class="kpi-grid" aria-label="账号概览">
      <div class="kpi">
        <div class="kpi__label"><Icon name="users" /> 用户总数</div>
        <div class="kpi__value">{{ rows.length }}</div>
        <div class="kpi__foot">已登记本地账号</div>
      </div>
      <div class="kpi kpi--ok">
        <div class="kpi__label"><Icon name="check-circle" /> 启用账号</div>
        <div class="kpi__value">{{ activeUserCount }}</div>
        <div class="kpi__foot">可正常登录与调用</div>
      </div>
      <div class="kpi">
        <div class="kpi__label"><Icon name="shield-check" /> 审核 / 管理角色</div>
        <div class="kpi__value">{{ privilegedCount }}</div>
        <div class="kpi__foot">admin / researcher / analyst</div>
      </div>
      <div class="kpi">
        <div class="kpi__label"><Icon name="lock" /> 鉴权模式</div>
        <div class="kpi__value kpi__value--mode">{{ authMode || '—' }}</div>
        <div class="kpi__foot">{{ authModeLabel || '加载中…' }}</div>
      </div>
    </section>

    <div class="settings-layout">
      <nav class="settings-nav" aria-label="用户管理分区">
        <button
          type="button"
          class="settings-nav__item"
          :class="{ 'is-active': activeSection === 'users' }"
          @click="jumpSection('users')"
        >
          <Icon name="users" :size="15" />
          <span>用户列表</span>
          <span class="settings-nav__meta mono">{{ rows.length }}</span>
        </button>
        <button
          type="button"
          class="settings-nav__item"
          :class="{ 'is-active': activeSection === 'create' }"
          @click="jumpSection('create')"
        >
          <Icon name="plus" :size="15" />
          <span>创建用户</span>
        </button>
        <button
          type="button"
          class="settings-nav__item"
          :class="{ 'is-active': activeSection === 'tokens' }"
          @click="jumpSection('tokens')"
        >
          <Icon name="key" :size="15" />
          <span>API 令牌</span>
          <span v-if="selected" class="settings-nav__meta mono">{{ selected.username }}</span>
        </button>
      </nav>

      <div class="stack">
        <section id="users-section-users" class="card users-section">
          <div class="card__head">
            <h2 class="card__title"><Icon name="users" /> 用户列表</h2>
            <span class="card__hint">{{ rows.length }} 个账号 · 支持列头排序</span>
          </div>
          <div v-if="loading" class="card__body">
            <div class="skeleton" style="height: 220px" />
          </div>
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
                      class="select users-role-select"
                      :value="row.role"
                      :disabled="row.username === 'system' || !!userBusy[row.user_id]"
                      @change="changeRole(row, ($event.target as HTMLSelectElement).value, $event.target as HTMLSelectElement)"
                    >
                      <option value="user">user</option>
                      <option value="analyst">analyst</option>
                      <option value="researcher">researcher</option>
                      <option value="admin">admin</option>
                    </select>
                  </td>
                  <td data-label="状态">
                    <span class="badge" :class="row.disabled ? 'badge--cancelled' : 'badge--succeeded'">
                      <span class="badge__dot" aria-hidden="true" />
                      {{ row.disabled ? '已停用' : '正常' }}
                    </span>
                  </td>
                  <td data-label="创建时间" class="mono nowrap">{{ row.created_at.slice(0, 10) }}</td>
                  <td data-label="操作">
                    <div class="inline-actions">
                      <button class="btn btn--ghost btn--sm" type="button" @click="resetPassword(row)">
                        <Icon name="lock" />
                        重置密码
                      </button>
                      <button
                        class="btn btn--ghost btn--sm"
                        :class="{ 'users-btn-active': selected?.user_id === row.user_id }"
                        type="button"
                        @click="openTokens(row)"
                      >
                        <Icon name="key" />
                        令牌
                      </button>
                      <button class="btn btn--ghost btn--sm" type="button" :disabled="!!userBusy[row.user_id]" @click="toggleDisabled(row)">
                        <Icon :name="row.disabled ? 'play' : 'ban'" />
                        {{ row.disabled ? '启用' : '停用' }}
                      </button>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <EmptyState
            v-else
            title="还没有用户"
            hint="用下方表单创建，或在本机执行 bacmap user create <用户名> --role admin；角色决定权限（admin / researcher / analyst / user）。"
            icon="shield"
          />
        </section>

        <section id="users-section-create" class="card users-section">
          <div class="card__head">
            <h2 class="card__title"><Icon name="plus" /> 创建用户</h2>
            <span class="card__hint">初始密码至少 8 位</span>
          </div>
          <div class="card__body">
            <form class="form" @submit.prevent="createUser">
              <div class="meta-grid">
                <div class="field">
                  <label class="field__label" for="new-username">用户名</label>
                  <input id="new-username" v-model="username" class="input" autocomplete="off" />
                </div>
                <div class="field">
                  <label class="field__label" for="new-display">
                    显示名
                    <span class="field__optional">（可选）</span>
                  </label>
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
                  <select id="new-role" v-model="role" class="select">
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
          </div>
        </section>

        <section id="users-section-tokens" class="card users-section">
          <template v-if="selected">
            <div class="card__head">
              <h2 class="card__title"><Icon name="key" /> {{ selected.username }} 的 API 令牌</h2>
              <button class="btn btn--ghost btn--sm" type="button" @click="selected = null">
                <Icon name="x" />
                关闭
              </button>
            </div>
            <div class="card__body stack">
              <div v-if="newToken" class="token-reveal" role="status">
                <div class="token-reveal__copy">
                  <span class="overline overline--accent">新令牌只显示一次</span>
                  <code class="mono token-reveal__value">{{ newToken }}</code>
                </div>
                <CopyButton :value="newToken" label="API 令牌" />
              </div>
              <form class="token-create" @submit.prevent="createToken">
                <input v-model="tokenName" class="input" placeholder="令牌用途，如 cli-laptop" />
                <button class="btn btn--primary" type="submit" :disabled="tokenBusy">
                  <span v-if="tokenBusy" class="spinner" />
                  <Icon v-else name="plus" />
                  创建令牌
                </button>
              </form>
              <div v-if="tokens.length" class="table-wrap">
                <table class="table table--compact">
                  <thead>
                    <tr>
                      <th scope="col">令牌 ID</th>
                      <th scope="col">用途</th>
                      <th scope="col">状态</th>
                      <th scope="col" style="width: 100px">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr v-for="token in tokens" :key="String(token.id)">
                      <td data-label="令牌 ID" class="mono">{{ token.id }}</td>
                      <td data-label="用途">{{ token.name || '未命名' }}</td>
                      <td data-label="状态">
                        <span class="badge" :class="token.revoked ? 'badge--cancelled' : 'badge--succeeded'">
                          <span class="badge__dot" aria-hidden="true" />
                          {{ token.revoked ? '已吊销' : '有效' }}
                        </span>
                      </td>
                      <td data-label="操作">
                        <button
                          v-if="!token.revoked"
                          class="btn btn--danger btn--sm"
                          type="button"
                          :disabled="tokenBusy"
                          @click="revokeToken(String(token.id))"
                        >
                          <Icon name="ban" />
                          吊销
                        </button>
                        <span v-else class="muted text-xs">—</span>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <p v-else class="card__hint">还没有令牌。</p>
            </div>
          </template>
          <template v-else>
            <div class="card__head">
              <h2 class="card__title"><Icon name="key" /> API 令牌</h2>
              <span class="card__hint">按用户签发与吊销</span>
            </div>
            <div class="card__body">
              <p class="muted text-sm">
                在上方用户列表中点击任一账号的「令牌」按钮，即可查看历史令牌、签发新令牌或立即吊销。
              </p>
            </div>
          </template>
        </section>
      </div>
    </div>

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

<style scoped>
.users-alert {
  margin-bottom: var(--sp-4);
}

.users-callout-body {
  margin-top: 8px;
  color: var(--text-2);
  font-size: var(--fs-sm);
  line-height: 1.6;
}

.kpi__value--mode {
  font-size: clamp(20px, 2vw, var(--fs-xl));
  line-height: 1.25;
}

.settings-nav__meta {
  margin-left: auto;
  color: var(--text-4);
  font-size: var(--fs-2xs);
}

.users-section {
  scroll-margin-top: calc(var(--topbar-height) + 20px);
}

.users-role-select {
  width: auto;
  min-width: 126px;
  min-height: 32px;
  padding: 4px 28px 4px 10px;
  font-size: var(--fs-xs);
}

.users-btn-active {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--accent);
}

.token-reveal {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  padding: 12px 14px;
  border: 1px solid var(--accent-line);
  border-left: 3px solid var(--accent);
  border-radius: var(--r-ctl);
  background: var(--accent-soft);
}

.token-reveal__copy {
  display: grid;
  gap: 4px;
  min-width: 0;
}

.token-reveal__value {
  font-size: var(--fs-xs);
  word-break: break-all;
}

.token-create {
  display: flex;
  flex-wrap: wrap;
  gap: var(--sp-2);
}

.token-create .input {
  flex: 1 1 220px;
}
</style>
