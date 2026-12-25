import { beforeEach, describe, expect, it } from 'vitest'
import {
  canViewAllQcResults,
  canViewDemoManagerIncompleteCounts,
  isDemoProductionMutationBlocked,
} from '@/utils/qcResultVisibility'
import {
  clinicalSourceForRequest,
  resetClinicalSourceMode,
  setClinicalSourceMode,
} from '@/utils/clinical-source'

describe('MEDQC-DEMO-FULL-ACCESS-FIX-01 前端权限与临床源头策略', () => {
  beforeEach(() => {
    resetClinicalSourceMode()
    setClinicalSourceMode('fixed_donghua_cdm')
    window.history.replaceState({}, '', '/workstation-v5/worklist')
  })

  it('功能演示账号（admin/qc_manager）收口为客户已确认结论视图，隐藏未完成/占位计数且保留生产写操作保护', () => {
    const demoAdmin = {
      roles: ['admin', 'qc_manager'],
      is_demo_account: true,
      demo_capabilities: {
        can_view_all_qc_results: false,
        production_mutations_blocked: true,
        full_business_access: true,
      },
    }
    expect(canViewAllQcResults(demoAdmin)).toBe(false)
    expect(isDemoProductionMutationBlocked(demoAdmin)).toBe(true)
    expect(canViewDemoManagerIncompleteCounts(demoAdmin)).toBe(false)

    const demoAdminFallback = { roles: ['admin', 'qc_manager'], is_demo_account: true }
    expect(canViewAllQcResults(demoAdminFallback)).toBe(false)
    expect(canViewDemoManagerIncompleteCounts(demoAdminFallback)).toBe(false)
    expect(isDemoProductionMutationBlocked(demoAdminFallback)).toBe(true)

    const demoQcFallback = { roles: ['qc_manager'], is_demo_account: true }
    expect(canViewAllQcResults(demoQcFallback)).toBe(false)
    expect(canViewDemoManagerIncompleteCounts(demoQcFallback)).toBe(false)
    expect(isDemoProductionMutationBlocked(demoQcFallback)).toBe(true)
  })

  it('纯医生（含伪造演示标记的普通医生）仍仅看确定问题 S02，不扩大权限', () => {
    const realDoctor = { roles: ['doctor'], is_demo_account: false }
    expect(canViewAllQcResults(realDoctor)).toBe(false)
    expect(isDemoProductionMutationBlocked(realDoctor)).toBe(false)

    const forgedDemoDoctor = { roles: ['doctor'], is_demo_account: true }
    expect(canViewAllQcResults(forgedDemoDoctor)).toBe(false)
    expect(isDemoProductionMutationBlocked(forgedDemoDoctor)).toBe(true)
  })

  it('正式管理与运维账号保留原权限且不受演示写限制', () => {
    expect(canViewAllQcResults({ roles: ['admin'], is_demo_account: false })).toBe(true)
    expect(isDemoProductionMutationBlocked({ roles: ['admin'], is_demo_account: false })).toBe(false)
    expect(canViewAllQcResults({ roles: ['qc_staff'], is_demo_account: false })).toBe(true)
    expect(canViewAllQcResults({ roles: ['sync_admin'], is_demo_account: true })).toBe(true)
    expect(isDemoProductionMutationBlocked({ roles: ['sync_admin'], is_demo_account: true })).toBe(false)
  })

  it('患者全景与查房要点路由接入固定东华 CDM 来源，且已登记 PDF 副本批量质控不附加冲突源头', () => {
    expect(
      clinicalSourceForRequest('/api/v1/patient-panorama/V-1001/skeleton?institute_id=%E6%9C%BA%E6%9E%84%E5%8F%B7', 'GET'),
    ).toBe('independent_cdm')
    expect(
      clinicalSourceForRequest('/api/v1/patient-panorama/V-1001/ward-round', 'GET'),
    ).toBe('independent_cdm')

    // 普通 CDM 批量质控仍携带 independent_cdm
    expect(
      clinicalSourceForRequest('/api/v1/qc/sichuan/workspace/batch-jobs', 'POST', undefined, {
        rule_set_key: 'luxian_0609_qc_v1',
        record_refs: [{ institute_id: '机构号', patient_id: 'P-1', visit_id: 'V-1' }],
      }),
    ).toBe('independent_cdm')

    // 已登记 PDF 副本批量质控不强制注入 independent_cdm，避免 422 clinical_source_selection_conflict
    expect(
      clinicalSourceForRequest('/api/v1/qc/sichuan/workspace/batch-jobs', 'POST', undefined, {
        rule_set_key: 'luxian_0609_qc_v1',
        record_refs: [{ institute_id: 'INST', patient_id: 'pdfp_001', visit_id: 'pdfv_001' }],
      }),
    ).toBeUndefined()
  })
})
