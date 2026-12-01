import { describe, expect, it } from 'vitest'
import { isGlobalSystemAdminUser } from '@/utils/globalAdminScope'

describe('isGlobalSystemAdminUser', () => {
  it.each([
    [['sync_admin'], 'HOSP-A', true],
    [['super_admin'], 'HOSP-A', true],
    [['sync_admin'], null, true],
    [['super_admin'], '', true],
    [['admin'], null, true],
    [['admin'], '', true],
    [['admin'], '   ', true],
    [['admin', 'qc_manager'], null, true],
  ])('全局系统管理员判定为 true: roles=%j institute=%j', (roles, instituteId, expected) => {
    expect(isGlobalSystemAdminUser(roles, instituteId)).toBe(expected)
  })

  it.each([
    [['admin'], 'HOSP-A', false],
    [['admin', 'qc_manager'], '510521001', false],
    [['qc_manager'], null, false],
    [['doctor'], null, false],
    [['dept_qc'], 'HOSP-A', false],
    [[], null, false],
    [null, null, false],
  ])('非全局管理员或绑定院区 admin 判定为 false: roles=%j institute=%j', (roles, instituteId, expected) => {
    expect(isGlobalSystemAdminUser(roles, instituteId)).toBe(expected)
  })
})
