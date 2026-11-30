import { effectiveRoles } from '@/utils/effectiveRoles'

const GLOBAL_SUPER_ADMIN_ROLES = new Set(['sync_admin', 'super_admin'])

/**
 * 与后端 is_global_system_admin_principal 保持一致：
 * sync_admin / super_admin（不受院区绑定限制），或未绑定院区（institute_id 为空）的 admin。
 */
export function isGlobalSystemAdminUser(
  roles: readonly string[] | null | undefined,
  instituteId?: string | null,
): boolean {
  const raw = (roles ?? [])
    .map((role) => String(role || '').trim().toLowerCase())
    .filter(Boolean)
  const expanded = effectiveRoles(raw).map((role) => String(role || '').trim().toLowerCase())
  const allRoles = new Set([...raw, ...expanded])
  for (const superRole of GLOBAL_SUPER_ADMIN_ROLES) {
    if (allRoles.has(superRole)) {
      return true
    }
  }
  const normalizedInstitute = String(instituteId || '').trim()
  return allRoles.has('admin') && !normalizedInstitute
}
