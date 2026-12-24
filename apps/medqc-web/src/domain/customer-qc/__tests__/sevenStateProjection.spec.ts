import { mount } from '@vue/test-utils'
import { ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'

const confirmedResultsOnlyRef = ref(false)
vi.mock('@/composables/useQcResultVisibility', () => ({
  useQcResultVisibility: () => ({
    confirmedResultsOnly: confirmedResultsOnlyRef,
    showAuthorizedIncompleteCounts: ref(false),
  }),
}))

import {
  evaluateCaseCoverageSummary,
  projectSevenState,
  resolveDedupDecision,
  resolveDedupSuppressionNote,
} from '../sevenStateProjection'
import { resolveCustomerReason } from '../reason-catalog'
import SingleRecordQcResultPanel from '@/views/workstation-v4/customer-sample-validation/SingleRecordQcResultPanel.vue'
import type { SingleRecordQcResultItem } from '@/views/workstation-v4/customer-sample-validation/single-record-result-model'
import {
  buildReviewRecords,
  cleanRuleTitle,
  REVIEW_STATUS_LABELS,
  reviewStatusOf,
  ruleChapterName,
} from '@/views/workstation-v4/semantic-rules/batchRecordReviewModel'
import BatchRecordReviewPanel from '@/views/workstation-v4/semantic-rules/components/BatchRecordReviewPanel.vue'
import BatchResultOverview from '@/views/workstation-v4/semantic-rules/components/BatchResultOverview.vue'
import { buildQcResultDebugText } from '@/views/workstation-v4/customer-sample-validation/qcResultDebugExport'
import QcRecordReviewPreview from '@/views/workstation-v4/components/qc/QcRecordReviewPreview.vue'

const previewApiMock = vi.hoisted(() => ({
  getLatestLuxian0609RecordResult: vi.fn(),
}))

vi.mock('@/services/sichuan-rule-workspace-service', () => ({
  getLatestLuxian0609RecordResult: previewApiMock.getLatestLuxian0609RecordResult,
}))

describe('sevenStateProjection & WP-E UI presentation', () => {
  it('区分七态 S01–S07 并输出具体缺项/冲突/未到期/技术异常说明（零“待核实”泛化）', () => {
    const cases: Array<[Parameters<typeof projectSevenState>[0], string, string]> = [
      [{ rule_id: 'LX0609-01-01-01', status: 'compliant' }, 'S01', '合规'],
      [{ rule_id: 'LX0609-01-01-01', status: 'non_compliant' }, 'S02', '不合规'],
      [{ rule_id: 'LX0609-04-01-01', status: 'not_applicable' }, 'S03', '不适用'],
      [
        { rule_id: 'LX0609-06-01-03', status: 'data_gap', reason_code: 'target_report_missing' },
        'S04',
        '数据不足·缺少检查报告',
      ],
      [
        { rule_id: 'LX0609-10-01-01', status: 'data_gap', reason_code: 'source_readiness_unproven' },
        'S04',
        '数据不足·无法确认经治医师变更',
      ],
      [
        { rule_id: 'LX0609-02-01-02', status: 'data_gap', reason_code: 'positive_assertion_not_explicit' },
        'S04',
        '数据不足·缺少查房医师职称依据',
      ],
      [
        { rule_id: 'LX0609-03-01-05', status: 'data_gap', reason_code: 'source_empty' },
        'S04',
        '数据不足·未取得有效会诊意见',
      ],
      [
        { rule_id: 'LX0609-08-01-04', status: 'data_gap', reason_code: 'manual_review_required' },
        'S05',
        '需人工复核·恶性肿瘤诊断存在冲突',
      ],
      [
        { rule_id: 'LX0609-06-02-01', status: 'data_gap', reason_code: 'evaluation_window_not_mature' },
        'S06',
        '暂未到评价时点·病理报告尚未到期',
      ],
      [
        { rule_id: 'LX0609-08-02-02', status: 'technical_error', reason_code: 'evidence_grounding_failed' },
        'S07',
        '技术异常·模型引用证据校验失败',
      ],
    ]

    for (const [input, expectedCode, expectedSummary] of cases) {
      const proj = projectSevenState(input)
      expect(proj.code).toBe(expectedCode)
      expect(proj.reasonSummary).toBe(expectedSummary)
      expect(proj.reasonSummary).not.toContain('待核实')
    }

    // 技术异常绝不建议医生补充或同步病历数据
    const techReason = resolveCustomerReason('LX0609-08-02-02', 'model_invalid_output', 'technical_error')
    expect(techReason.suggestion).not.toContain('请补充或同步所需数据')
    expect(techReason.suggestion).toContain('非医生书写问题')
  })

  it('精确执行 #15 B 覆盖率边界：分母为0、79.9%暂未评级、80.0%正常评级、42.9%+20数据不足与技术异常保护', () => {
    const empty = evaluateCaseCoverageSummary([], { score: 100, grade: '甲' })
    expect(empty.evaluableCoverage).toBe(0)
    expect(empty.gradeWithheld).toBe(true)
    expect(empty.scoreDisplay).toBe('暂计100分｜暂未评级')

    const items799 = [
      ...Array.from({ length: 799 }, (_, i) => ({ rule_id: `C-${i}`, status: 'compliant' })),
      ...Array.from({ length: 201 }, (_, i) => ({ rule_id: `G-${i}`, status: 'data_gap' })),
    ]
    const cov799 = evaluateCaseCoverageSummary(items799, { score: 100, grade: '甲' })
    expect(cov799.evaluableCoveragePct).toBe(79.9)
    expect(cov799.gradeWithheld).toBe(true)
    expect(cov799.scoreDisplay).toBe('暂计100分｜暂未评级')

    const items800 = [
      ...Array.from({ length: 800 }, (_, i) => ({ rule_id: `C-${i}`, status: 'compliant' })),
      ...Array.from({ length: 200 }, (_, i) => ({ rule_id: `G-${i}`, status: 'data_gap' })),
    ]
    const cov800 = evaluateCaseCoverageSummary(items800, {
      score: 100,
      grade: '甲',
      expected_rule_count: 1000,
    })
    expect(cov800.evaluableCoveragePct).toBe(80.0)
    expect(cov800.gradeWithheld).toBe(false)
    expect(cov800.scoreDisplay).toBe('100分｜甲')

    // R3-04：未知正式评价范围（既无后端权威结论也无 included_rule_ids/expected_rule_count）绝不输出正式满分等级
    const unknownScope = evaluateCaseCoverageSummary(items800, { score: 100, grade: '甲' })
    expect(unknownScope.evaluationScopeStatus).toBe('unknown')
    expect(unknownScope.gradeWithheld).toBe(true)
    expect(unknownScope.gradeWithheldReasons).toContain('evaluation_scope_unknown')
    expect(unknownScope.scoreDisplay).toBe('暂计100分｜暂未评级')

    // R3-04：5 条正式纳入规则仅返回 3 条合规（2 条缺失）-> 60.0% 暂未评级
    const missingTwo = evaluateCaseCoverageSummary(
      [
        { rule_id: 'LX0609-R1', status: 'compliant' },
        { rule_id: 'LX0609-R2', status: 'compliant' },
        { rule_id: 'LX0609-R3', status: 'compliant' },
      ],
      {
        score: 100,
        grade: '甲',
        included_rule_ids: ['LX0609-R1', 'LX0609-R2', 'LX0609-R3', 'LX0609-R4', 'LX0609-R5'],
      },
    )
    expect(missingTwo.evaluableNumerator).toBe(3)
    expect(missingTwo.evaluableDenominator).toBe(5)
    expect(missingTwo.evaluableCoverage).toBe(0.6)
    expect(missingTwo.evaluableCoveragePct).toBe(60)
    expect(missingTwo.missingResultCount).toBe(2)
    expect(missingTwo.missingResultRuleIds).toEqual(['LX0609-R4', 'LX0609-R5'])
    expect(missingTwo.gradeWithheld).toBe(true)
    expect(missingTwo.scoreDisplay).toBe('暂计100分｜暂未评级')
    expect(missingTwo.coverageSummary).toContain('可评价覆盖率60.0%')
    expect(missingTwo.coverageSummary).toContain('2项规则结果缺失')

    // R3-04：显式 not_executed 必须保留在分母，绝不虚增覆盖率
    const withNotExec = evaluateCaseCoverageSummary(
      [
        { rule_id: 'LX0609-R1', status: 'compliant' },
        { rule_id: 'LX0609-R2', status: 'compliant' },
        { rule_id: 'LX0609-R3', status: 'compliant' },
        { rule_id: 'LX0609-R4', status: 'not_executed', reason_code: 'policy_definition_pending' },
        { rule_id: 'LX0609-R5', status: 'not_executed', reason_code: 'policy_definition_pending' },
      ],
      {
        score: 100,
        grade: '甲',
        expected_rule_count: 5,
      },
    )
    expect(withNotExec.evaluableDenominator).toBe(5)
    expect(withNotExec.evaluableCoverage).toBe(0.6)
    expect(withNotExec.gradeWithheld).toBe(true)

    const items429 = [
      ...Array.from({ length: 15 }, (_, i) => ({ rule_id: `C-${i}`, status: 'compliant' })),
      ...Array.from({ length: 20 }, (_, i) => ({ rule_id: `G-${i}`, status: 'data_gap' })),
      ...Array.from({ length: 17 }, (_, i) => ({ rule_id: `NA-${i}`, status: 'not_applicable' })),
    ]
    const cov429 = evaluateCaseCoverageSummary(items429, { score: 100, grade: '甲' })
    expect(cov429.gradeWithheld).toBe(true)
    expect(cov429.scoreDisplay).toBe('暂计100分｜暂未评级')
    expect(cov429.coverageSummary).toContain('可评价覆盖率42.9%')
    expect(cov429.coverageSummary).toContain('20项数据不足')

    // 任意 technical_failure > 0 即使覆盖率 98% 也必须暂未评级
    const itemsTech = [
      ...Array.from({ length: 49 }, (_, i) => ({ rule_id: `C-${i}`, status: 'compliant' })),
      { rule_id: 'LX0609-08-02-02', status: 'technical_error', reason_code: 'model_invalid_output' },
    ]
    expect(evaluateCaseCoverageSummary(itemsTech, { score: 100, grade: '甲' }).gradeWithheld).toBe(true)
  })

  it('识别跨规则同事件防重扣提示：仅同事件免重扣，不同事件与缺失事件标识绝不误合并', () => {
    const sameCt = [
      { rule_id: 'LX0609-06-01-04', status: 'non_compliant', is_confirmed_issue: true, event_key: 'exam-1' },
      { rule_id: 'LX0609-06-01-05', status: 'non_compliant', is_confirmed_issue: true, event_key: 'exam-1' },
    ]
    expect(resolveDedupSuppressionNote(sameCt[0], sameCt)).toBe('')
    expect(resolveDedupSuppressionNote(sameCt[1], sameCt)).toBe(
      '已由主责规则 LX0609-06-01-04 扣分，不重复扣分',
    )

    // 缺失事件键（单侧/双侧）：绝不误标“已免重复扣分”，输出未证实事件身份说明
    const missingBoth = [
      { rule_id: 'LX0609-06-01-04', status: 'non_compliant', is_confirmed_issue: true },
      { rule_id: 'LX0609-06-01-05', status: 'non_compliant', is_confirmed_issue: true },
    ]
    expect(resolveDedupSuppressionNote(missingBoth[1], missingBoth)).toBe('')
    const unproven = resolveDedupDecision(missingBoth[1], missingBoth)
    expect(unproven.suppressed).toBe(false)
    expect(unproven.dedupEvidenceStatus).toBe('event_identity_unproven')
    expect(unproven.dedupEvidenceNote).toContain('缺少同事件唯一标识')

    // 不同事件键：不合并
    const diffCt = [
      { rule_id: 'LX0609-06-01-04', status: 'non_compliant', is_confirmed_issue: true, event_key: 'exam-A' },
      { rule_id: 'LX0609-06-01-05', status: 'non_compliant', is_confirmed_issue: true, event_key: 'exam-B' },
    ]
    expect(resolveDedupSuppressionNote(diffCt[1], diffCt)).toBe('')
    expect(resolveDedupDecision(diffCt[1], diffCt).dedupEvidenceStatus).toBe('none')

    // 死亡记录缺失与7天死亡讨论缺失绝不误合并
    const deathItems = [
      { rule_id: 'LX0609-04-02-06', status: 'non_compliant', is_confirmed_issue: true },
      { rule_id: 'LX0609-09-02-01', status: 'non_compliant', is_confirmed_issue: true },
    ]
    expect(resolveDedupSuppressionNote(deathItems[1], deathItems)).toBe('')

    // R3-03 反例 A (unknown_identity)：无 event_key 时即便带 linked_primary_rule_id + is_deduction_counted=false 也绝不自动免扣
    const unknownIdentity = [
      {
        rule_id: 'LX0609-06-01-04',
        status: 'non_compliant',
        is_confirmed_issue: true,
        dedup_group_key: 'ct_mri_result_recording',
      },
      {
        rule_id: 'LX0609-06-01-05',
        status: 'non_compliant',
        is_confirmed_issue: true,
        dedup_group_key: 'ct_mri_result_recording',
        linked_primary_rule_id: 'LX0609-06-01-04',
        is_deduction_counted: false,
      },
    ]
    const unknownDecision = resolveDedupDecision(unknownIdentity[1], unknownIdentity)
    expect(unknownDecision.suppressed).toBe(false)
    expect(unknownDecision.dedupEvidenceStatus).toBe('event_identity_unproven')

    // R3-03 反例 B (disabled_primary)：后端权威返回 suppressed_deductions=[] 时前端绝不本地臆造免扣说明
    const disabledPrimaryDecision = resolveDedupDecision(sameCt[1], sameCt, {
      suppressed_deductions: [],
      dedup_links: {},
      dedup_evidence_notes: {},
    })
    expect(disabledPrimaryDecision.suppressed).toBe(false)
    expect(disabledPrimaryDecision.suppressionNote).toBe('')

    // R3-03 反例 C (distinct_defects)：同一次 CT 下 06-01-01 与 06-01-04 属于独立实际缺陷，绝不自动免扣
    const distinctDefects = [
      { rule_id: 'LX0609-06-01-04', status: 'non_compliant', is_confirmed_issue: true, event_key: 'exam-1' },
      { rule_id: 'LX0609-06-01-01', status: 'non_compliant', is_confirmed_issue: true, event_key: 'exam-1' },
    ]
    expect(resolveDedupSuppressionNote(distinctDefects[1], distinctDefects)).toBe('')
    expect(resolveDedupDecision(distinctDefects[1], distinctDefects).suppressed).toBe(false)
  })

  it('P1-07：后端权威 grade_withheld/unevaluated_critical_rule_ids 绝不被本地 100% 覆盖率覆盖，且 79.99% 不进位为 80.0%', () => {
    // 79.99% 精度边界
    const items7999 = [
      ...Array.from({ length: 7999 }, (_, i) => ({ rule_id: `C-${i}`, status: 'compliant' })),
      ...Array.from({ length: 2001 }, (_, i) => ({ rule_id: `G-${i}`, status: 'data_gap' })),
    ]
    const cov7999 = evaluateCaseCoverageSummary(items7999, { score: 100, grade: '甲' })
    expect(cov7999.gradeWithheld).toBe(true)
    expect(cov7999.coverageSummary).toContain('79.99%')
    expect(cov7999.coverageSummary).not.toContain('80.0%')

    // 本地全合规 100%，但后端返回关键规则未评价 -> 前端必须严格保持暂未评级
    const allCompliant = [
      { rule_id: 'LX0609-01-01-01', status: 'compliant' },
      { rule_id: 'LX0609-01-02-01', status: 'compliant' },
    ]
    const authoritative = evaluateCaseCoverageSummary(allCompliant, {
      score: 100,
      grade: null,
      grade_withheld: true,
      grade_withheld_reasons: ['critical_rule_not_evaluated'],
      unevaluated_critical_rule_ids: ['LX0609-04-02-06'],
      score_display: '暂计100分｜暂未评级',
      coverage_summary: '可评价覆盖率100.0%，1项关键/否决规则未完成评价',
    })
    expect(authoritative.source).toBe('backend')
    expect(authoritative.gradeWithheld).toBe(true)
    expect(authoritative.scoreDisplay).toBe('暂计100分｜暂未评级')
    expect(authoritative.unevaluatedCriticalRuleIds).toEqual(['LX0609-04-02-06'])

    // 同一规则状态冲突（compliant + technical_error）顺序无关保守归并
    const conflictA = evaluateCaseCoverageSummary([
      { rule_id: 'LX0609-01-01-01', status: 'compliant' },
      { rule_id: 'LX0609-01-01-01', status: 'technical_error', reason_code: 'model_timeout' },
    ])
    const conflictB = evaluateCaseCoverageSummary([
      { rule_id: 'LX0609-01-01-01', status: 'technical_error', reason_code: 'model_timeout' },
      { rule_id: 'LX0609-01-01-01', status: 'compliant' },
    ])
    expect(conflictA.gradeWithheld).toBe(true)
    expect(conflictB.gradeWithheld).toBe(true)
    expect(conflictA.sevenStateCounts).toEqual(conflictB.sevenStateCounts)
  })

  it('在 SingleRecordQcResultPanel 中准确呈现七态、后端权威暂未评级保护与同事件/未证实事件防重徽章', async () => {
    confirmedResultsOnlyRef.value = false
    const items: SingleRecordQcResultItem[] = [
      {
        rule_id: 'LX0609-06-01-04',
        rule_name: 'CT结果24h记录',
        source_document: '病程记录',
        status: 'non_compliant',
        event_key: 'exam-100',
        conclusion: '未在24h内记录CT结果',
      },
      {
        rule_id: 'LX0609-06-01-05',
        rule_name: 'CT阳性结果分析',
        source_document: '病程记录',
        status: 'non_compliant',
        event_key: 'exam-100',
        conclusion: '阳性CT未分析',
      },
      {
        rule_id: 'LX0609-06-02-01',
        rule_name: '病理报告完整性',
        source_document: '病理报告',
        status: 'data_gap',
        reason_code: 'evaluation_window_not_mature',
        conclusion: '病理报告尚未到期',
      },
      {
        rule_id: 'LX0609-08-01-04',
        rule_name: '恶性肿瘤出院计划',
        source_document: '出院记录',
        status: 'data_gap',
        reason_code: 'manual_review_required',
        conclusion: '恶性肿瘤诊断存在冲突',
      },
      {
        rule_id: 'LX0609-08-02-02',
        rule_name: '出院前上级同意意见',
        source_document: '病程记录',
        status: 'technical_error',
        reason_code: 'evidence_grounding_failed',
        conclusion: '模型引用证据校验失败',
      },
    ]

    const wrapper = mount(SingleRecordQcResultPanel, {
      props: { items, presentationMode: 'grouped' },
      global: {
        stubs: {
          MqIcon: true,
          MqIconTile: true,
          QcResultFeedbackControl: true,
          QcRemediationSuggestion: true,
          QcRemediationCopyToggle: true,
          CriterionResultBlock: true,
          ConsultationRecommendationSummary: true,
          DischargeCourseBasisBlock: true,
          ExamLabEventResultBlock: true,
          TimelinessResultBlock: true,
        },
      },
    })

    // 覆盖率保护横幅
    const banner = wrapper.get('[data-testid="single-record-coverage-banner"]')
    expect(banner.text()).toContain('暂未评级')
    expect(banner.text()).toContain('可评价覆盖率')

    // 同事件关联防重扣提示
    expect(wrapper.get('[data-testid="single-record-dedup-note"]').text()).toContain(
      '已由主责规则 LX0609-06-01-04 扣分，不重复扣分',
    )

    // 切换“全部规则”查看七态具体原因徽章
    await wrapper.get('[data-testid="single-record-report-tab-all"]').trigger('click')
    const allText = wrapper.text()
    expect(allText).toContain('暂未到评价时点·病理报告尚未到期')
    expect(allText).toContain('需人工复核·恶性肿瘤诊断存在冲突')
    expect(allText).toContain('技术异常·模型引用证据校验失败')

    // 覆盖率 100% 但后端权威返回关键规则未评价 -> 前端仍严格展示“暂未评级”
    const authWrapper = mount(SingleRecordQcResultPanel, {
      props: {
        items: [
          {
            rule_id: 'LX0609-01-01-01',
            rule_name: '入院记录24h完成',
            source_document: '入院记录',
            status: 'compliant',
            conclusion: '按时完成',
          },
        ],
        presentationMode: 'grouped',
        coverageSummary: {
          score: 100,
          grade: null,
          grade_withheld: true,
          grade_withheld_reasons: ['critical_rule_not_evaluated'],
          unevaluated_critical_rule_ids: ['LX0609-04-02-06'],
          score_display: '暂计100分｜暂未评级',
          coverage_summary: '可评价覆盖率100.0%，1项关键/否决规则未完成评价',
        },
      },
      global: {
        stubs: {
          MqIcon: true,
          MqIconTile: true,
          QcResultFeedbackControl: true,
          QcRemediationSuggestion: true,
          QcRemediationCopyToggle: true,
          CriterionResultBlock: true,
          ConsultationRecommendationSummary: true,
          DischargeCourseBasisBlock: true,
          ExamLabEventResultBlock: true,
          TimelinessResultBlock: true,
        },
      },
    })
    const authBanner = authWrapper.get('[data-testid="single-record-coverage-banner"]')
    expect(authBanner.text()).toContain('暂计100分｜暂未评级')
    expect(authBanner.text()).toContain('1项关键/否决规则未完成评价')
  })

  it('批量页严格分离 S01–S07 七态，绝不将 S05/S06 混入数据不足或将 S05/S07 混入 pending', async () => {
    expect(reviewStatusOf('technical_error')).toBe('technical_error')
    expect(reviewStatusOf('uncertain')).toBe('manual_review')
    expect(
      reviewStatusOf({
        rule_id: 'LX0609-06-02-01',
        status: 'data_gap',
        reason_code: 'evaluation_window_not_mature',
      }),
    ).toBe('evaluation_pending')
    expect(
      reviewStatusOf({
        rule_id: 'LX0609-08-01-04',
        status: 'data_gap',
        reason_code: 'manual_review_required',
      }),
    ).toBe('manual_review')
    expect(Object.values(REVIEW_STATUS_LABELS).join('|')).not.toContain('需人工复核 / 技术异常')

    const rawBatchItems = [
      { record_ref: 'rec-1', rule_id: 'LX0609-01-01-01', rule_name: '入院记录', status: 'compliant' },
      { record_ref: 'rec-1', rule_id: 'LX0609-06-01-04', rule_name: 'CT结果记录', status: 'non_compliant', event_key: 'exam-1' },
      { record_ref: 'rec-1', rule_id: 'LX0609-04-01-01', rule_name: '术前小结', status: 'not_applicable' },
      { record_ref: 'rec-1', rule_id: 'LX0609-06-01-03', rule_name: 'CT报告完整性', status: 'data_gap', reason_code: 'target_report_missing' },
      { record_ref: 'rec-1', rule_id: 'LX0609-08-01-04', rule_name: '恶性肿瘤出院计划', status: 'data_gap', reason_code: 'manual_review_required' },
      { record_ref: 'rec-1', rule_id: 'LX0609-06-02-01', rule_name: '病理报告完整性', status: 'data_gap', reason_code: 'evaluation_window_not_mature' },
      { record_ref: 'rec-1', rule_id: 'LX0609-08-02-02', rule_name: '上级医师同意出院', status: 'technical_error', reason_code: 'evidence_grounding_failed' },
    ]
    const records = buildReviewRecords(rawBatchItems, {
      recordKey: (it) => it.record_ref,
      toReviewItem: (it) => ({
        key: `${it.record_ref}:${it.rule_id}`,
        ruleCode: it.rule_id,
        title: cleanRuleTitle(it.rule_name),
        status: reviewStatusOf(it.status),
        chapter: ruleChapterName(it.rule_id),
        summary: '',
        suggestion: '',
        evidence: [],
      }),
      identities: new Map([
        ['rec-1', { record_ref: 'rec-1', sequence: 1, department: '肿瘤科', inpatient_no: 'ZY001', doctor: '张医生', admission_date: '2026-06-01', discharge_date: '2026-06-10' }],
      ]),
    })
    expect(records).toHaveLength(1)
    expect(records[0].counts.compliant).toBe(1)
    expect(records[0].counts.non_compliant).toBe(1)
    expect(records[0].counts.not_applicable).toBe(1)
    expect(records[0].counts.data_gap).toBe(1)
    expect(records[0].counts.manual_review).toBe(1)
    expect(records[0].counts.evaluation_pending).toBe(1)
    expect(records[0].counts.technical_error).toBe(1)

    const panel = mount(BatchRecordReviewPanel, {
      props: { records, confirmedOnly: false },
    })
    expect(panel.get('[data-testid="record-review-tab-data_gap"]').text()).toContain('数据不足 1')
    expect(panel.get('[data-testid="record-review-tab-manual_review"]').text()).toContain('需人工复核 1')
    expect(panel.get('[data-testid="record-review-tab-evaluation_pending"]').text()).toContain('暂未到评价时点 1')
    expect(panel.get('[data-testid="record-review-tab-technical_error"]').text()).toContain('技术异常 1')

    await panel.get('[data-testid="record-review-tab-evaluation_pending"]').trigger('click')
    expect(panel.text()).toContain('暂未到评价时点·病理报告尚未到期')
    await panel.get('[data-testid="record-review-tab-technical_error"]').trigger('click')
    expect(panel.text()).toContain('技术异常·模型引用证据校验失败')

    const overview = mount(BatchResultOverview, {
      props: {
        model: {
          title: '批量质控任务',
          statusClass: 'is-completed',
          statusText: '已完成',
          createdAtText: '2026-12-23 10:00',
          finishedAtText: '2026-12-23 10:05',
          recordCount: 1,
          customerRuleCount: 7,
          resultCount: 7,
          outcomeText: '已完成',
          scopeText: '全量规则',
          statusPills: [],
          sevenStateCounts: { S01: 1, S02: 1, S03: 1, S04: 1, S05: 1, S06: 1, S07: 1 },
          gradeWithheldCount: 1,
        },
      },
      global: { stubs: { MqIconTile: true } },
    })
    const strip = overview.get('[data-testid="batch-overview-seven-states"]').text()
    expect(strip).toContain('确定问题 1')
    expect(strip).toContain('数据不足 1')
    expect(strip).toContain('需人工复核 1')
    expect(strip).toContain('暂未到评价时点 1')
    expect(strip).toContain('技术异常 1')
    expect(strip).toContain('合规 1')
    expect(strip).toContain('不适用 1')
  })

  it('QcRecordReviewPreview 消费后端权威 grade_withheld/unevaluated_critical_rule_ids 且不被本地 100% 覆盖率覆盖', async () => {
    confirmedResultsOnlyRef.value = false
    previewApiMock.getLatestLuxian0609RecordResult.mockResolvedValue({
      success: true,
      data: {
        schema_version: 'lx0609-single-record-result-v1',
        state: 'ready',
        reason_code: '',
        record_ref: 'rec_auth_001',
        job_id: 'job_auth_001',
        expected_rule_count: 2,
        result_rule_count: 2,
        is_complete: true,
        score: 100,
        grade: null,
        grade_withheld: true,
        grade_withheld_reasons: ['critical_rule_not_evaluated'],
        unevaluated_critical_rule_ids: ['LX0609-04-02-06'],
        score_display: '暂计100分｜暂未评级',
        coverage_summary: '可评价覆盖率100.0%，1项关键/否决规则未完成评价',
        items: [
          {
            rule_id: 'LX0609-01-01-01',
            rule_name: '入院记录24h完成',
            source_document: '入院记录',
            status: 'compliant',
            conclusion: '按时完成',
          },
        ],
      },
    })

    const preview = mount(QcRecordReviewPreview, {
      props: {
        row: {
          recordKey: 'H1|P1|V1',
          instituteId: 'H1',
          patientId: 'P1',
          visitId: 'V1',
          patientName: '患者甲',
          department: '肿瘤科',
          resultStatus: 'ready',
          resultLabel: '已完成',
        } as never,
      },
      global: {
        stubs: {
          Select: true,
          QcDiagnosticExport: true,
          HospitalLoading: true,
          CaseCommunicationPanel: true,
          QcRemediationSuggestion: true,
        },
      },
    })

    await Promise.resolve()
    await Promise.resolve()
    await preview.vm.$nextTick()
    const banner = preview.get('[data-testid="preview-coverage-banner"]')
    expect(banner.text()).toContain('暂计100分｜暂未评级')
    expect(banner.text()).toContain('1项关键/否决规则未完成评价')
  })

  it('前后端七态映射完全对齐：S07诊断码、S05冲突failure_kind、D01-D10精确子码与后端权威透传', () => {
    // 1. 嵌套诊断码触发 S07 技术异常（与后端 _collect_diagnostic_codes 合同一致）
    const techByDiag = projectSevenState({
      rule_id: 'LX0609-08-02-02',
      status: 'data_gap',
      reason_code: 'source_empty',
      metadata: {
        delivery_contract_diagnostics: {
          validation_codes: ['evidence_grounding_failed'],
        },
      },
    } as never)
    expect(techByDiag.code).toBe('S07')
    expect(techByDiag.label).toBe('技术异常')
    expect(techByDiag.reasonSummary).toBe('技术异常·模型引用证据校验失败')
    expect(techByDiag.dataGapSubcode).toBeNull()

    // 2. failure_kind 医学冲突触发 S05 需人工复核（含 decision_facts 兜底）
    const conflictRescue = projectSevenState({
      rule_id: 'LX0609-04-02-06',
      status: 'data_gap',
      reason_code: 'evidence_insufficient',
      decision_facts: { failure_kind: 'rescue_evidence_conflict' },
    } as never)
    expect(conflictRescue.code).toBe('S05')
    expect(conflictRescue.label).toBe('需人工复核')
    expect(conflictRescue.reasonSummary).toContain('需人工复核')

    // 3. data_gap_subcode 精确映射（D01..D10 + 规则特例），不再硬编码 D08
    const subcodeCases: Array<[Parameters<typeof projectSevenState>[0], string]> = [
      [{ rule_id: 'LX0609-08-01-02', status: 'data_gap', reason_code: 'source_unavailable' }, 'D01'],
      [{ rule_id: 'LX0609-03-01-01', status: 'data_gap', reason_code: 'source_empty' }, 'D03'],
      [{ rule_id: 'LX0609-06-01-03', status: 'data_gap', reason_code: 'target_report_missing' }, 'D03'],
      [{ rule_id: 'LX0609-01-01-01', status: 'data_gap', reason_code: 'document_completion_time_missing' }, 'D05'],
      [{ rule_id: 'LX0609-02-01-02', status: 'data_gap', reason_code: 'positive_assertion_not_explicit' }, 'D04'],
      [{ rule_id: 'LX0609-10-01-01', status: 'data_gap', reason_code: 'source_readiness_unproven' }, 'D08'],
      [{ rule_id: 'LX0609-06-02-01', status: 'data_gap', reason_code: 'report_not_final' }, 'D09'],
    ]
    for (const [input, expectedSubcode] of subcodeCases) {
      const proj = projectSevenState(input)
      expect(proj.code).toBe('S04')
      expect(proj.dataGapSubcode).toBe(expectedSubcode)
      expect(proj.reasonSummary).not.toContain('待核实')
    }

    // 4. 后端权威七态字段与原始状态一致时完整保留，历史记录缺字段时安全重建
    const authoritativeFromBackend = projectSevenState({
      rule_id: 'LX0609-03-01-05',
      status: 'data_gap',
      reason_code: 'source_empty',
      business_status_code: 'S04',
      business_status: 'insufficient_data',
      business_status_label: '数据不足',
      business_reason_summary: '数据不足·经核实未取得会诊记录',
      business_dimension: 'system_material',
      data_gap_subcode: 'D03',
    })
    expect(authoritativeFromBackend.code).toBe('S04')
    expect(authoritativeFromBackend.key).toBe('insufficient_data')
    expect(authoritativeFromBackend.reasonSummary).toBe('数据不足·经核实未取得会诊记录')
    expect(authoritativeFromBackend.dataGapSubcode).toBe('D03')

    // 历史兼容：无 business_status_* 字段时依据 status + reason_code 重建
    const historicalCompat = projectSevenState({
      rule_id: 'LX0609-02-01-01',
      status: 'data_gap',
      reason_code: 'document_completion_time_missing',
    })
    expect(historicalCompat.code).toBe('S04')
    expect(historicalCompat.label).toBe('数据不足')
    expect(historicalCompat.dataGapSubcode).toBe('D05')
    expect(historicalCompat.reasonSummary).toContain('数据不足')
    expect(historicalCompat.reasonSummary).not.toContain('待核实')
  })

  it('R2 一致性保护：拦截 Codex 三项残留 S01 反例、S04/S05/S06 跨态冲突与未知/异常字段，并确保调试导出一致', () => {
    const staleCompliant = {
      business_status_code: 'S01',
      business_status: 'compliant',
      business_status_label: '合规',
      business_reason_summary: '合规',
      business_dimension: 'clinical',
      data_gap_subcode: null,
    }

    // 1. Codex 三项独立反例
    const c1 = projectSevenState({
      status: 'data_gap',
      reason_code: 'source_empty',
      ...staleCompliant,
    })
    expect(c1.code).toBe('S04')
    expect(c1.label).toBe('数据不足')
    expect(c1.dataGapSubcode).toBe('D08')

    const c2 = projectSevenState({
      status: 'technical_failure',
      reason_code: 'model_invalid_output',
      ...staleCompliant,
    })
    expect(c2.code).toBe('S07')
    expect(c2.label).toBe('技术异常')
    expect(c2.dataGapSubcode).toBeNull()

    const c3 = projectSevenState({
      status: 'data_gap',
      reason_code: 'evaluation_window_not_mature',
      ...staleCompliant,
    })
    expect(c3.code).toBe('S06')
    expect(c3.label).toBe('暂未到评价时点')
    expect(c3.dataGapSubcode).toBeNull()

    // 2. S04 / S05 / S06 跨态冲突与 bare technical_failure
    const staleS04 = {
      business_status_code: 'S04',
      business_status: 'insufficient_data',
      business_status_label: '数据不足',
      business_reason_summary: '数据不足·受控来源为空',
      business_dimension: 'system_material',
      data_gap_subcode: 'D08',
    }
    expect(
      projectSevenState({
        rule_id: 'LX0609-06-02-01',
        status: 'data_gap',
        reason_code: 'evaluation_window_not_mature',
        ...staleS04,
      }).code,
    ).toBe('S06')
    expect(
      projectSevenState({
        rule_id: 'LX0609-08-01-04',
        status: 'data_gap',
        reason_code: 'manual_review_required',
        ...staleS04,
      }).code,
    ).toBe('S05')
    expect(
      projectSevenState({
        status: 'technical_failure',
        reason_code: '',
        ...staleS04,
      }).code,
    ).toBe('S07')

    // 3. 未知状态、空状态与异常类型字段绝不得误显 S01/S02/S03
    for (const badStatus of ['weird_unknown', '', undefined, 123 as unknown as string]) {
      const res = projectSevenState({
        status: badStatus,
        ...staleCompliant,
      })
      expect(['S01', 'S02', 'S03']).not.toContain(res.code)
      expect(res.code).toBe('S04')
    }

    // 4. 调试导出同样受一致性保护，不输出残留 S01
    const debugText = buildQcResultDebugText([
      {
        rule_id: 'LX0609-06-02-01',
        rule_name: '病理报告完整性',
        status: 'data_gap',
        reason_code: 'evaluation_window_not_mature',
        business_status_code: 'S01',
        business_status: 'compliant',
        business_status_label: '合规',
        business_reason_summary: '合规',
        business_dimension: 'clinical',
        data_gap_subcode: null,
      } as unknown as SingleRecordQcResultItem,
    ])
    expect(debugText).toContain('业务七态编码：S06')
    expect(debugText).toContain('业务七态状态：暂未到评价时点')
    expect(debugText).not.toContain('业务七态编码：S01')
  })
})
