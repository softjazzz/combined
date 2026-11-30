import { describe, expect, it } from 'vitest'
import {
  WORKSTATION_NAV,
  filterVisibleNav,
  resolveAuthorizedWorkstationPath,
  resolveDefaultWorkstationPath,
} from '@/components/layout/workstationNav'
import { isDepartmentReadonlyRoles } from '@/utils/departmentScope'

const READONLY_PERMISSIONS: Record<string, string[] | undefined> = {
  '/workstation-v5': ['admin', 'qc_manager', 'dept_qc', 'dept_director', 'doctor', 'sync_admin', 'super_admin'],
  '/workstation-v5/worklist': ['admin', 'qc_manager', 'dept_qc', 'dept_director', 'doctor', 'sync_admin', 'super_admin'],
  '/workstation-v5/records/running': ['admin', 'qc_manager', 'dept_qc', 'dept_director', 'sync_admin', 'super_admin'],
  '/workstation-v5/records/final': ['admin', 'qc_manager', 'dept_qc', 'dept_director', 'sync_admin', 'super_admin'],
  '/workstation-v5/feedback': ['admin', 'qc_manager', 'qc_staff', 'doctor', 'sync_admin', 'super_admin'],
  '/workstation-v5/rules': ['admin', 'qc_manager', 'sync_admin', 'super_admin'],
  '/workstation-v5/system-config': ['admin', 'qc_manager', 'sync_admin', 'super_admin'],
  '/workstation-v5/users': ['admin', 'sync_admin', 'super_admin'],
}

describe('departmentScope & readonly nav', () => {
  it.each([
    [['dept_qc'], true],
    [['dept_director'], true],
    [['doctor', 'dept_qc'], true],
    [['doctor', 'dept_director'], true],
    [['doctor'], false],
    [['admin', 'dept_qc'], false],
    [['qc_manager', 'dept_director'], false],
    [['super_admin'], false],
  ])('isDepartmentReadonlyRoles(%o) === %s', (roles, expected) => {
    expect(isDepartmentReadonlyRoles(roles)).toBe(expected)
  })

  it.each([[['dept_qc']], [['dept_director']], [['doctor', 'dept_qc']]])(
    '角色 %o 默认着陆首页且侧边栏仅开放 4 个只读入口',
    (roles) => {
      expect(resolveAuthorizedWorkstationPath(roles)).toBe('/workstation-v5')
      expect(resolveDefaultWorkstationPath(roles)).toBe('/workstation-v5')

      const visible = filterVisibleNav(WORKSTATION_NAV, {
        isDemoFeedbackAccount: false,
        userRoles: roles,
        resolvePermission: (to) => READONLY_PERMISSIONS[to.path],
      })
      const keys = visible.flatMap((group) => group.items.map((item) => item.key))
      expect(keys).toEqual(['home', 'worklist', 'records-running', 'records-final'])
    },
  )
})
