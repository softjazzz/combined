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
  // 超级管理员/开发运维即使带演示标记，也保留全量七状态与内部诊断视角。
  if (roles.some((role) => FULL_RESULT_ROLES.has(role))) return true
  // 非超管功能演示账号保留全业务操作权，但结果展示收口为客户面向已确认医疗结论。
  if (user.is_demo_account === true) return false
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

/** 默认功能演示账号统一隐藏“未完成 / 暂停占位 / 质控部分完成”等内部工程计数。 */
export function canViewDemoManagerIncompleteCounts(
  _user: QcResultViewer | null | undefined,
): boolean {
  return false
}
