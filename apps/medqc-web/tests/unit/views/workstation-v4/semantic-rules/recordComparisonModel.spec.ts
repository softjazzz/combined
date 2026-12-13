import { describe, expect, it, vi } from 'vitest'
import { reviewStatusOf } from '@/views/workstation-v4/semantic-rules/batchRecordReviewModel'
import { buildRecordComparisonIssues } from '@/views/workstation-v4/semantic-rules/record-comparison-model'
import { useSemanticRulesBatchResultDrawerController } from '@/views/workstation-v4/semantic-rules/useSemanticRulesBatchResultDrawerController'
import type { SichuanBatchJob } from '@/views/workstation-v4/semantic-rules/types'

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => ({
    user: { id: 'admin-1', is_demo_account: false, role: 'super_admin' },
    userRoles: ['super_admin'],
  }),
}))

vi.mock('@/services/sichuan-rule-workspace-service', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/sichuan-rule-workspace-service')>()
  return {
    ...actual,
    getSichuanWorkspaceBatchJobRecordIdentities: vi.fn(async () => ({
      success: true,
      data: { items: [] },
    })),
  }
})

describe('buildRecordComparisonIssues', () => {
  it('旧三位泸县编号不会作为展示和反馈身份回退输出', () => {
    const job = {
      id: 'job-legacy-rule-id',
      items: [
        {
          record_ref: 'record-1',
          rule_id: 'LX0609-001',
          rule_code: 'LX0609-001',
          status: 'non_compliant',
        },
      ],
    } as unknown as SichuanBatchJob

    const [issue] = buildRecordComparisonIssues(job, { recordRef: 'record-1' })

    expect(issue?.rule_code).toBe('未知规则')
  })

  it('未执行质控点不应被解释为需要人工复核', () => {
    const job = {
      id: 'job-not-executed',
      items: [
        {
          record_id: 'visit-1',
          rule_id: 'LX0609-04-02-04',
          rule_name: '植入物信息',
          status: 'not_executed',
        },
      ],
    } as unknown as SichuanBatchJob

    const [issue] = buildRecordComparisonIssues(job, { recordId: 'visit-1' })

    expect(issue).toMatchObject({
      status: 'not_executed',
      status_text: '未执行',
      result_kind_text: '未执行',
      summary: '当前阶段未执行，不纳入正式结论。',
      suggestion: expect.stringContaining('无需按缺陷处理'),
    })
    expect(issue?.detail).not.toContain('人工复核')
  })

  it('合并同一受控文书引用，保留不同文书引用', () => {
    const job = {
      id: 'job-1',
      rule_code: 'LX0609',
      rule_name: '泸县0609',
      scope: 'running',
      status: 'completed',
      items: [
        {
          record_id: 'visit-1',
          rule_id: 'LX0609-01-01-02',
          rule_name: '主诉与第一诊断',
          status: 'non_compliant',
          findings: '主诉字数不足。',
          suggestion: '补充主诉。',
          evidence: [
            { source_type: 'admission_record', source_ref: 'src_same_document_001' },
            { source_type: 'admission_record', source_ref: 'src_same_document_001' },
            { source_type: 'admission_record', source_ref: 'src_another_document_002' },
          ],
        },
      ],
    } as unknown as SichuanBatchJob

    const [issue] = buildRecordComparisonIssues(job, { recordId: 'visit-1' })

    expect(issue?.evidences).toHaveLength(2)
    expect(issue?.evidences.map((item) => item.source_ref)).toEqual([
      'src_same_document_001',
      'src_another_document_002',
    ])
    expect(issue?.evidences.map((item) => item.quote)).toEqual(['', ''])
    expect(issue?.evidences.map((item) => item.section_field_path)).toEqual([
      'chief_complaint',
      'chief_complaint',
    ])
  })

  it('06-01-03 与 06-04-01 在对照模型中保留后端医生结论与建议，不被通用占位文案遮蔽', () => {
    const items = [
      {
        record_id: 'visit-1',
        record_ref: 'rec_1',
        rule_id: 'LX0609-06-01-03',
        rule_code: 'LX0609-06-01-03',
        rule_name: 'CT/MRI 报告完整性',
        status: 'non_compliant',
        result_status: 'non_compliant',
        is_compliant: false,
        conclusion: '患者已出院，腰椎MRI医嘱未见对应正式报告；另见肌骨彩超报告 1 份。',
        findings: '患者已出院，腰椎MRI医嘱未见对应正式报告；另见肌骨彩超报告 1 份。',
        suggestion: '请核对腰椎MRI正式报告是否已出具。',
      },
      {
        record_id: 'visit-1',
        record_ref: 'rec_1',
        rule_id: 'LX0609-06-04-01',
        rule_code: 'LX0609-06-04-01',
        rule_name: '危急值 6 小时处置',
        status: 'data_gap',
        result_status: 'data_gap',
        is_compliant: null,
        reason_code: 'linkage_unresolved',
        conclusion: '血钾 6.8 mmol/L（10:00 报告）：已见处置距报告 8 小时，本次材料中未见 6 小时内的处置记录，请复核。',
        findings: '血钾 6.8 mmol/L（10:00 报告）：已见处置距报告 8 小时，本次材料中未见 6 小时内的处置记录，请复核。',
        suggestion: '请核对 6 小时内实际处置时间并补充对应处置记录。',
      },
    ]

    const comparisonIssues = buildRecordComparisonIssues(
      { id: 'job-compare', items } as unknown as SichuanBatchJob,
      { recordId: 'visit-1', recordRef: 'rec_1' },
    )
    expect(comparisonIssues).toHaveLength(2)
    expect(comparisonIssues[0]).toMatchObject({
      rule_code: 'LX0609-06-01-03',
      summary: '患者已出院，腰椎MRI医嘱未见对应正式报告；另见肌骨彩超报告 1 份。',
      suggestion: '请核对腰椎MRI正式报告是否已出具。',
      detail: '',
    })
    expect(comparisonIssues[1]).toMatchObject({
      rule_code: 'LX0609-06-04-01',
      summary: '血钾 6.8 mmol/L（10:00 报告）：已见处置距报告 8 小时，本次材料中未见 6 小时内的处置记录，请复核。',
      suggestion: '请核对 6 小时内实际处置时间并补充对应处置记录。',
      detail: '',
    })

    const controller = useSemanticRulesBatchResultDrawerController({
      open: true,
      batchJobDetailLoading: false,
      close: vi.fn(),
      exportBatchJobReport: vi.fn(),
      getBatchJobStatusTagClass: () => '',
      getBatchJobStatusText: () => '',
      formatDateTime: () => '',
      batchJobDetail: {
        id: 'job-drawer-compare',
        rule_code: 'LX0609',
        rule_name: '泸县质控',
        rule_set_key: 'luxian_0609_qc_v1',
        scope: 'final',
        status: 'completed',
        created_at: '2026-12-13T00:00:00Z',
        total_records: 1,
        success_count: 1,
        failed_count: 0,
        items,
      } as unknown as SichuanBatchJob,
    })

    expect(controller.recordCompareIssues.value).toHaveLength(2)
    expect(controller.recordCompareIssues.value[0]).toMatchObject({
      rule_code: 'LX0609-06-01-03',
      summary: '患者已出院，腰椎MRI医嘱未见对应正式报告；另见肌骨彩超报告 1 份。',
      suggestion: '请核对腰椎MRI正式报告是否已出具。',
      detail: '',
    })
    expect(controller.recordCompareIssues.value[1]).toMatchObject({
      rule_code: 'LX0609-06-04-01',
      summary: '血钾 6.8 mmol/L（10:00 报告）：已见处置距报告 8 小时，本次材料中未见 6 小时内的处置记录，请复核。',
      suggestion: '请核对 6 小时内实际处置时间并补充对应处置记录。',
      detail: '',
    })
  })

  it('ai_suggested_compliant 归入待复核分组而非不适用或确定合规', () => {
    expect(reviewStatusOf('ai_suggested_compliant')).toBe('pending')
    expect(reviewStatusOf('ai_suggested_compliant')).not.toBe('compliant')
    expect(reviewStatusOf('ai_suggested_compliant')).not.toBe('not_applicable')
    expect(reviewStatusOf('compliant')).toBe('compliant')
    expect(reviewStatusOf('not_applicable')).toBe('not_applicable')

    const aiCompliantItem = {
      record_id: 'visit-ai-1',
      record_ref: 'rec_ai_1',
      rule_id: 'LX0609-08-01-05',
      rule_code: 'LX0609-08-01-05',
      rule_name: '出院记录诊疗经过完整性',
      status: 'ai_suggested_compliant',
      result_status: 'ai_suggested_compliant',
      is_compliant: true,
      conclusion: 'AI 初步判断未见明显问题，待质控复核。',
    }
    const notApplicableItem = {
      record_id: 'visit-ai-1',
      record_ref: 'rec_ai_1',
      rule_id: 'LX0609-04-01-01',
      rule_code: 'LX0609-04-01-01',
      rule_name: '术前小结完整性',
      status: 'not_applicable',
      result_status: 'not_applicable',
      is_compliant: null,
      conclusion: '本次就诊无手术，不适用。',
    }

    const controller = useSemanticRulesBatchResultDrawerController({
      open: true,
      batchJobDetailLoading: false,
      close: vi.fn(),
      exportBatchJobReport: vi.fn(),
      getBatchJobStatusTagClass: () => '',
      getBatchJobStatusText: () => '',
      formatDateTime: () => '',
      batchJobDetail: {
        id: 'job-ai-suggested-compliant',
        rule_code: 'LX0609',
        rule_name: '泸县质控',
        rule_set_key: 'luxian_0609_qc_v1',
        scope: 'final',
        status: 'completed',
        created_at: '2026-12-13T00:00:00Z',
        total_records: 1,
        success_count: 1,
        failed_count: 0,
        items: [aiCompliantItem, notApplicableItem],
      } as unknown as SichuanBatchJob,
    })

    controller.showAllStatuses.value = true
    const navGroups = controller.singleIssueNavGroups.value
    const uncertainGroup = navGroups.find((group) => group.key === 'uncertain')
    const notApplicableGroup = navGroups.find((group) => group.key === 'not_applicable')

    expect(uncertainGroup?.items.map((item) => item.rule_id)).toContain('LX0609-08-01-05')
    expect(notApplicableGroup?.items.map((item) => item.rule_id) || []).not.toContain(
      'LX0609-08-01-05',
    )
    expect(controller.resolveIssueReviewNavClass(aiCompliantItem)).toBe(
      'issue-review-nav-item--warning',
    )
    const reviewItem = controller.customerReviewRecords.value
      .flatMap((record) => record.items)
      .find((item) => item.ruleCode === 'LX0609-08-01-05')
    expect(reviewItem?.status).toBe('pending')
  })
})
