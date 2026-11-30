import { effectiveRoles } from '@/utils/effectiveRoles'

export const DEPARTMENT_READONLY_ROLES = ['dept_qc', 'dept_director'] as const
const MANAGEMENT_ROLES = new Set([
  'admin',
  'qc_manager',
  'qc_staff',
  'sync_admin',
  'super_admin',
])

/**
 * 科室质控员（dept_qc）与科室主任（dept_director）纯只读科室范围判断。
 * 若同时具备全院/院区管理角色，仍按管理角色放行，不降级为只读。
 */
export function isDepartmentReadonlyRoles(
  userRoles: readonly string[] | undefined | null,
): boolean {
  const roles = effectiveRoles([...(userRoles ?? [])])
  if (roles.some((role) => MANAGEMENT_ROLES.has(role))) {
    return false
  }
  return roles.some((role) =>
    DEPARTMENT_READONLY_ROLES.includes(role as (typeof DEPARTMENT_READONLY_ROLES)[number]),
  )
}
