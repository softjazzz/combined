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
  resolveDedupSuppressionNote,
} from '../sevenStateProjection'
import { resolveCustomerReason } from '../reason-catalog'
import SingleRecordQcResultPanel from '@/views/workstation-v4/customer-sample-validation/SingleRecordQcResultPanel.vue'
import type { SingleRecordQcResultItem } from '@/views/workstation-v4/customer-sample-validation/single-record-result-model'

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
    const cov800 = evaluateCaseCoverageSummary(items800, { score: 100, grade: '甲' })
    expect(cov800.evaluableCoveragePct).toBe(80.0)
    expect(cov800.gradeWithheld).toBe(false)
    expect(cov800.scoreDisplay).toBe('100分｜甲')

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

  it('识别跨规则同事件防重扣提示且不误合并独立死亡讨论缺陷', () => {
    const ctItems = [
      { rule_id: 'LX0609-06-01-04', status: 'non_compliant', is_confirmed_issue: true },
      { rule_id: 'LX0609-06-01-05', status: 'non_compliant', is_confirmed_issue: true },
    ]
    expect(resolveDedupSuppressionNote(ctItems[0], ctItems)).toBe('')
    expect(resolveDedupSuppressionNote(ctItems[1], ctItems)).toBe(
      '已由主责规则 LX0609-06-01-04 扣分，不重复扣分',
    )

    const deathItems = [
      { rule_id: 'LX0609-04-02-06', status: 'non_compliant', is_confirmed_issue: true },
      { rule_id: 'LX0609-09-02-01', status: 'non_compliant', is_confirmed_issue: true },
    ]
    expect(resolveDedupSuppressionNote(deathItems[1], deathItems)).toBe('')
  })

  it('在 SingleRecordQcResultPanel 中准确呈现七态、具体原因、暂未评级保护与关联防重扣徽章', async () => {
    confirmedResultsOnlyRef.value = false
    const items: SingleRecordQcResultItem[] = [
      {
        rule_id: 'LX0609-06-01-04',
        rule_name: 'CT结果24h记录',
        source_document: '病程记录',
        status: 'non_compliant',
        conclusion: '未在24h内记录CT结果',
      },
      {
        rule_id: 'LX0609-06-01-05',
        rule_name: 'CT阳性结果分析',
        source_document: '病程记录',
        status: 'non_compliant',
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

    // 关联防重扣提示
    expect(wrapper.get('[data-testid="single-record-dedup-note"]').text()).toContain(
      '已由主责规则 LX0609-06-01-04 扣分，不重复扣分',
    )

    // 切换“全部规则”查看七态具体原因徽章
    await wrapper.get('[data-testid="single-record-report-tab-all"]').trigger('click')
    const allText = wrapper.text()
    expect(allText).toContain('暂未到评价时点·病理报告尚未到期')
    expect(allText).toContain('需人工复核·恶性肿瘤诊断存在冲突')
    expect(allText).toContain('技术异常·模型引用证据校验失败')
  })
})
