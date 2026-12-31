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

const PCT_RUN = /(?:%[0-9a-fA-F]{2})+/g
const MAX_DECODE_PASSES = 12

function decodePercentIteratively(value: string): string | null {
  let current = value
  for (let i = 0; i < MAX_DECODE_PASSES; i += 1) {
    let invalidUtf8 = false
    const next = current.replace(PCT_RUN, (run) => {
      try {
        return decodeURIComponent(run)
      } catch {
        invalidUtf8 = true
        return run
      }
    })
    if (invalidUtf8) return null
    if (next === current) return current
    current = next
  }
  // Reject pathologically deep (>12 layers) nested percent-encoding.
  return null
}

export function isLoginPathname(pathname: string, loginPath = consoleLoginPath()): boolean {
  const normalized = pathname.replace(/\/{2,}/g, '/').replace(/\/+$/, '').toLowerCase()
  const target = loginPath.replace(/\/{2,}/g, '/').replace(/\/+$/, '').toLowerCase()
  return normalized === target || normalized.startsWith(`${target}/`)
}

/**
 * Validate a post-login redirect target. Mirrors the server-side `safe_next`
 * hardening and adds a mount-aware origin/path check:
 * - absolute URLs / protocol-relative targets are rejected;
 * - raw or percent-encoded backslashes and control characters are rejected;
 * - encoded slash/dot-segment traversal (`%2f..%2f`, `%252e%252e`) cannot escape the console mount;
 * - valid URLs containing encoded literal `%` (`%25`, e.g. `?q=95%25`) are preserved;
 * - redirecting back to the login page (raw or percent-encoded) falls back to the console root.
 */
export function safeNextPath(raw: unknown, fallback = consoleRootPath()): string {
  const value = typeof raw === 'string' ? raw : ''
  if (!value || value.length > 512) return fallback
  if (!value.startsWith('/') || value.startsWith('//')) return fallback
  if (hasUnsafeChars(value)) return fallback
  // Reject encoded backslash/control encodings across arbitrary nesting depths,
  // while stopping cleanly when a decoded `%25` yields a literal `%`.
  const decodedRaw = decodePercentIteratively(value)
  if (!decodedRaw || hasUnsafeChars(decodedRaw)) return fallback
  if (
    /%5c/i.test(value) ||
    /%0[0-9a-f]/i.test(value) ||
    /%1[0-9a-f]/i.test(value) ||
    /%7f/i.test(value)
  ) {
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
  if (isLoginPathname(parsed.pathname, loginPath)) {
    return fallback
  }
  const decodedPath = decodePercentIteratively(parsed.pathname)
  if (!decodedPath || hasUnsafeChars(decodedPath)) return fallback
  if (!decodedPath.startsWith('/') || decodedPath.startsWith('//')) return fallback
  if (/(?:^|\/)\.\.(?:\/|$)/.test(decodedPath)) return fallback

  let normalizedDecoded: URL
  try {
    normalizedDecoded = new URL(decodedPath, window.location.origin)
  } catch {
    return fallback
  }
  if (normalizedDecoded.origin !== window.location.origin) return fallback
  if (normalizedDecoded.pathname !== base && !normalizedDecoded.pathname.startsWith(root)) {
    return fallback
  }
  if (isLoginPathname(normalizedDecoded.pathname, loginPath)) {
    return fallback
  }
  return `${parsed.pathname}${parsed.search}${parsed.hash}`
}

/** Full URL for a path inside the console, including the reverse-proxy mount. */
export function consoleUrl(path = ''): string {
  return consolePath(path)
}
