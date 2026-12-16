/** 只决定结果面板的展示范围，不改变后端判定、持久化或数据授权。 */
export interface QcResultViewer {
  is_demo_account?: boolean
  roles?: readonly unknown[]
  role?: string
}

const FULL_RESULT_ROLES = new Set(['sync_admin', 'super_admin', 'developer'])
const NON_DEMO_FULL_RESULT_ROLES = new Set(['admin', 'qc_manager', 'qc_staff'])

export function canViewAllQcResults(user: QcResultViewer | null | undefined): boolean {
  if (!user) return false
  const roles = (Array.isArray(user.roles) ? user.roles : user.role ? [user.role] : [])
    .map((role) => String(role).trim().toLowerCase())
    .filter(Boolean)
  // 内置sync_admin也带演示标记，开发权限必须优先判断。
  if (roles.some((role) => FULL_RESULT_ROLES.has(role))) return true
  if (user.is_demo_account === false) {
    return roles.some((role) => NON_DEMO_FULL_RESULT_ROLES.has(role))
  }
  return false
}

/** 仅显式标记的演示质控员（不含医生）保留单病历未完成授权计数。 */
export function canViewDemoManagerIncompleteCounts(
  user: QcResultViewer | null | undefined,
): boolean {
  if (!user || user.is_demo_account !== true) return false
  if (canViewAllQcResults(user)) return false
  const roles = (Array.isArray(user.roles) ? user.roles : user.role ? [user.role] : [])
    .map((role) => String(role).trim().toLowerCase())
    .filter(Boolean)
  return roles.includes('qc_manager') && !roles.includes('doctor')
}
