import { computed, ref } from 'vue'
import { api } from '../api'
import type { AuthStatus } from '../types'

/**
 * Shared auth/permission state for the console.
 *
 * - The status is fetched once per navigation through the router guard and reused
 *   by every view, so permissions no longer flash or diverge between components.
 * - Permission gating is conservative: while auth is loading or `/auth/status`
 *   fails, nothing is writable. Full access is only granted when auth is
 *   explicitly disabled (local mode) or authenticated in the legacy single-token
 *   cookie/bearer modes. In accounts/personal modes an authenticated principal
 *   must have an explicit role/permission entry.
 */

const ROLE_FALLBACK_PERMISSIONS: Record<string, readonly string[]> = {
  admin: [
    'data.read',
    'data.read_all',
    'data.export',
    'task.submit',
    'task.control',
    'task.approve',
    'plan.confirm',
    'record.write',
    'import.submit',
    'import.review',
    'specimen.write',
    'data.delete',
    'research.read',
    'research.write',
    'research.hotspot_manage',
    'research.mine',
    'system.read',
    'system.manage',
    'user.manage',
    'theme.manage',
  ],
  analyst: [
    'data.read',
    'data.read_all',
    'data.export',
    'task.submit',
    'task.control',
    'task.approve',
    'plan.confirm',
    'record.write',
    'import.submit',
    'import.review',
    'specimen.write',
    'research.read',
    'research.write',
    'system.read',
  ],
  researcher: [
    'data.read',
    'data.read_all',
    'data.export',
    'task.submit',
    'task.control',
    'task.approve',
    'plan.confirm',
    'record.write',
    'import.submit',
    'import.review',
    'specimen.write',
    'research.read',
    'research.write',
    'research.hotspot_manage',
    'research.mine',
    'system.read',
  ],
  user: ['data.read', 'task.submit', 'task.control', 'import.submit'],
}

const EMPTY_PERMISSIONS: ReadonlySet<string> = new Set()

const auth = ref<AuthStatus | null>(null)
const loading = ref(false)
let inflight: Promise<AuthStatus | null> | null = null

export function hasFullAccess(status: AuthStatus | null): boolean {
  if (!status) return false
  if (status.enabled === false) return true
  if (!status.authenticated) return false
  // Legacy single-token deployments have no RBAC principals; cookie/bearer
  // tokens are the operator credential. accounts/personal always use profiles.
  return status.mode === 'cookie' || status.mode === 'bearer'
}

export async function refreshAuth(): Promise<AuthStatus | null> {
  if (inflight) return inflight
  loading.value = true
  inflight = api
    .authStatus()
    .then((status) => {
      auth.value = status
      return status
    })
    .catch(() => {
      // Old server without /auth/status or transient error: stay read-only.
      auth.value = null
      return null
    })
    .finally(() => {
      loading.value = false
      inflight = null
    })
  return inflight
}

async function ensureAuth(): Promise<AuthStatus | null> {
  if (auth.value !== null) return auth.value
  return refreshAuth()
}

const fullAccess = computed(() => hasFullAccess(auth.value))
const role = computed(() => auth.value?.role ?? '')
const permissions = computed<ReadonlySet<string>>(() => {
  const value = auth.value
  if (!value || fullAccess.value) return EMPTY_PERMISSIONS
  if (value.enabled !== true || !value.authenticated) return EMPTY_PERMISSIONS
  if (Array.isArray(value.permissions)) return new Set(value.permissions)
  // Fallback only for old servers that omit `permissions` but still carry an
  // explicit known role. Empty/missing role never maps to any permission.
  const fallback = value.role ? ROLE_FALLBACK_PERMISSIONS[value.role] : undefined
  return fallback ? new Set(fallback) : EMPTY_PERMISSIONS
})

function hasPermission(permission: string): boolean {
  return fullAccess.value || permissions.value.has(permission)
}

const isManager = computed(() => hasPermission('system.read'))

export function useAuth() {
  return {
    auth,
    loading,
    role,
    fullAccess,
    isManager,
    refreshAuth,
    ensureAuth,
    hasPermission,
  }
}
