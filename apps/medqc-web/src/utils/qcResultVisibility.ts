/** 只决定结果面板的展示范围，不改变后端判定、持久化或数据授权。 */
export interface QcResultViewer {
  is_demo_account?: boolean
  roles?: readonly unknown[]
  role?: string
  demo_capabilities?: {
    can_view_all_qc_results?: boolean
    production_mutations_blocked?: boolean
    full_business_access?: boolean
  }
}

const FULL_RESULT_ROLES = new Set(['sync_admin', 'super_admin', 'developer'])
const DEMO_FULL_BUSINESS_ROLES = new Set(['admin', 'qc_manager'])
const NON_DEMO_FULL_RESULT_ROLES = new Set(['admin', 'qc_manager', 'qc_staff'])

function normalizeViewerRoles(user: QcResultViewer | null | undefined): string[] {
  if (!user) return []
  return (Array.isArray(user.roles) ? user.roles : user.role ? [user.role] : [])
    .map((role) => String(role).trim().toLowerCase())
    .filter(Boolean)
}

export function canViewAllQcResults(user: QcResultViewer | null | undefined): boolean {
  if (!user) return false
  if (typeof user.demo_capabilities?.can_view_all_qc_results === 'boolean') {
    return user.demo_capabilities.can_view_all_qc_results
  }
  const roles = normalizeViewerRoles(user)
  // 内置sync_admin也带演示标记，开发权限必须优先判断。
  if (roles.some((role) => FULL_RESULT_ROLES.has(role))) return true
  if (user.is_demo_account === true) {
    return roles.some((role) => DEMO_FULL_BUSINESS_ROLES.has(role))
  }
  if (user.is_demo_account === false) {
    return roles.some((role) => NON_DEMO_FULL_RESULT_ROLES.has(role))
  }
  return false
}

export function isDemoProductionMutationBlocked(
  user: QcResultViewer | null | undefined,
): boolean {
  if (!user) return false
  if (typeof user.demo_capabilities?.production_mutations_blocked === 'boolean') {
    return user.demo_capabilities.production_mutations_blocked
  }
  if (user.is_demo_account !== true) return false
  const roles = normalizeViewerRoles(user)
  return !roles.some((role) => FULL_RESULT_ROLES.has(role))
}

/** 仅显式标记的演示质控员（不含医生）保留单病历未完成授权计数。 */
export function canViewDemoManagerIncompleteCounts(
  user: QcResultViewer | null | undefined,
): boolean {
  if (!user || user.is_demo_account !== true) return false
  if (canViewAllQcResults(user)) return false
  const roles = normalizeViewerRoles(user)
  return roles.includes('qc_manager') && !roles.includes('doctor')
}
