/**
 * Console mount / navigation helpers.
 *
 * Native deployments serve the SPA at `/console/`; the DSH reverse proxy serves
 * it under a configurable mount (e.g. `/bacmap/console/`) and injects
 * `__BACMAP_MOUNT__` / `__BACMAP_ROUTER_BASE__`. Every redirect, login `next`
 * target, 401 handler and chunk-reload must go through these helpers so the
 * mount prefix is never hard-coded in business code.
 */

function normalizedMount(): string {
  const raw = (window.__BACMAP_MOUNT__ ?? '').trim()
  if (!raw || raw === '/') return ''
  const prefixed = raw.startsWith('/') ? raw : `/${raw}`
  return prefixed.replace(/\/+$/, '')
}

/** Router base including trailing slash: `/console/` or `/bacmap/console/`. */
export function consoleRootPath(): string {
  const raw = (window.__BACMAP_ROUTER_BASE__ ?? '').trim()
  let base = raw || `${normalizedMount()}/console/`
  if (!base.startsWith('/')) base = `/${base}`
  if (!base.endsWith('/')) base = `${base}/`
  return base
}

/** Console base without trailing slash: `/console` or `/bacmap/console`. */
export function consoleBase(): string {
  return consoleRootPath().replace(/\/+$/, '') || '/console'
}

/** Build a path inside the console mount from a router-relative or root path. */
export function consolePath(path = ''): string {
  const relative = path.replace(/^\/+/, '')
  return `${consoleRootPath()}${relative}`
}

/** Login page path (with mount prefix); no query string. */
export function consoleLoginPath(): string {
  return `${consoleBase()}/login`
}

function hasUnsafeChars(value: string): boolean {
  return /[\u0000-\u001f\u007f\\]/.test(value)
}

function decodeRepeated(value: string): string | null {
  let current = value
  for (let i = 0; i < 3; i += 1) {
    try {
      const next = decodeURIComponent(current)
      if (next === current) return current
      current = next
    } catch {
      return null
    }
  }
  return current
}

/**
 * Validate a post-login redirect target. Mirrors the server-side `safe_next`
 * hardening and adds a mount-aware origin/path check:
 * - absolute URLs / protocol-relative targets are rejected;
 * - raw or percent-encoded backslashes and control characters are rejected;
 * - the resolved URL must stay on this origin and inside the console mount;
 * - redirecting back to the login page falls back to the console root.
 */
export function safeNextPath(raw: unknown, fallback = consoleRootPath()): string {
  const value = typeof raw === 'string' ? raw : ''
  if (!value || value.length > 512) return fallback
  if (!value.startsWith('/') || value.startsWith('//')) return fallback
  if (hasUnsafeChars(value)) return fallback
  // Reject encoded backslash/control encodings (including double-encoded forms).
  const decodedRaw = decodeRepeated(value)
  if (!decodedRaw || hasUnsafeChars(decodedRaw)) return fallback
  if (/%5c/i.test(value) || /%0[0-9a-f]/i.test(value) || /%1[0-9a-f]/i.test(value)) {
    return fallback
  }

  let parsed: URL
  try {
    parsed = new URL(value, window.location.origin)
  } catch {
    return fallback
  }
  if (parsed.origin !== window.location.origin) return fallback
  if (parsed.username || parsed.password) return fallback

  const root = consoleRootPath()
  const base = consoleBase()
  if (parsed.pathname !== base && !parsed.pathname.startsWith(root)) return fallback
  const loginPath = consoleLoginPath()
  if (parsed.pathname === loginPath || parsed.pathname.startsWith(`${loginPath}/`)) {
    return fallback
  }
  const decodedPath = decodeRepeated(parsed.pathname)
  if (!decodedPath || hasUnsafeChars(decodedPath)) return fallback
  if (!decodedPath.startsWith(root) && decodedPath !== base) return fallback
  return `${parsed.pathname}${parsed.search}${parsed.hash}`
}

/** Full URL for a path inside the console, including the reverse-proxy mount. */
export function consoleUrl(path = ''): string {
  return consolePath(path)
}
