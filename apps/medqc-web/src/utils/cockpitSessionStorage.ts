/**
 * 临床查房驾驶舱浏览器会话存储清理工具（零外部依赖，避免 stores/auth 与视图组件层循环引用）。
 */
export const COCKPIT_SESSION_KEY_PREFIX = 'medqc_cockpit_v1_'

export function clearAllCockpitSessionStorage(): void {
  if (typeof window === 'undefined' || !window.sessionStorage) return
  try {
    const toRemove: string[] = []
    for (let i = 0; i < window.sessionStorage.length; i += 1) {
      const k = window.sessionStorage.key(i)
      if (k && k.startsWith(COCKPIT_SESSION_KEY_PREFIX)) toRemove.push(k)
    }
    for (const k of toRemove) window.sessionStorage.removeItem(k)
  } catch {
    // ignore
  }
}
