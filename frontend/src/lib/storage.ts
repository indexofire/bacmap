/**
 * 安全的 localStorage 访问封装：隐私模式、存储配额满或非浏览器环境均静默降级，
 * 避免模块顶层求值或界面交互抛出 SecurityError / QuotaExceededError。
 */

export function safeGetStorage(key: string): string | null {
  try {
    return typeof localStorage !== 'undefined' ? localStorage.getItem(key) : null
  } catch {
    return null
  }
}

export function safeSetStorage(key: string, value: string): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(key, value)
  } catch {
    // 存储受限时忽略，仅本会话生效
  }
}

export function safeRemoveStorage(key: string): void {
  try {
    if (typeof localStorage !== 'undefined') localStorage.removeItem(key)
  } catch {
    // 存储受限时忽略
  }
}
