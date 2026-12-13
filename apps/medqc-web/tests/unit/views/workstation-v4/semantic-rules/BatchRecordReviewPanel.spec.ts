import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import BatchRecordReviewPanel from '@/views/workstation-v4/semantic-rules/components/BatchRecordReviewPanel.vue'
import { buildCustomerQcDisplayModel } from '@/views/workstation-v4/semantic-rules/customer-qc-display-model'
import type { BatchJobRecordResultPayload } from '@/services/sichuan-rule-workspace-service'
import type { ReviewItem, ReviewRecord } from '@/views/workstation-v4/semantic-rules/batchRecordReviewModel'

type LoadedResult = BatchJobRecordResultPayload & { reviewItems: ReviewItem[] }

function makeRecord(overrides: Partial<ReviewRecord> = {}): ReviewRecord {
  return {
    key: 'record-1',
    sequence: 1,
    title: '病历 001',
    department: '心内科',
    inpatientNo: 'INP-001',
    doctor: '张医生',
    admissionDate: '2026-06-01',
    dischargeDate: '2026-06-05',
    counts: {
      non_compliant: 0,
      data_gap: 0,
      compliant: 0,
      not_applicable: 0,
      pending: 0,
      paused: 0,
    },
    failedCount: 0,
    items: [],
    ...overrides,
  }
}

function makeFailedResult(overrides: Partial<LoadedResult> = {}): LoadedResult {
  return {
    schema_version: '1.0',
    state: 'technical_error',
    reason_code: 'material_capture_failed',
    failure_stage: 'material_capture',
    record_ref: 'record-1',
    job_id: 'job-1',
    items: [],
    reviewItems: [],
    expected_rule_count: 2,
    execution_rule_count: 2,
    result_rule_count: 0,
    completed_rule_count: 0,
    executable_result_count: 0,
    paused_placeholder_count: 0,
    confirmed_issue_count: 0,
    is_complete: false,
    execution_status: 'failed',
    failed_rule_ids: ['LX0609-06-01-03', 'LX0609-06-04-01'],
    failed_rule_count: 2,
    failed_rules: [
      {
        rule_id: 'LX0609-06-01-03',
        reason_code: 'material_capture_failed',
        error_category: 'material',
      },
      {
        rule_id: 'LX0609-06-04-01',
        reason_code: 'material_capture_failed',
        error_category: 'material',
      },
    ],
    ...overrides,
  }
}

describe('BatchRecordReviewPanel 医生受限视图与未完成兜底', () => {
  it('医生加载中只显示加载提示，不提前显示未发现已确认的质控问题', () => {
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord()],
        jobId: 'job-1',
        confirmedOnly: true,
        activeRecordLoading: true,
        activeRecordResult: null,
      },
    })

    expect(wrapper.find('[data-testid="record-review-job-record-loading"]').text()).toContain(
      '正在读取本轮任务的单病历结果…',
    )
    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="record-review-tab-non_compliant"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('本次未发现已确认的质控问题')
  })

  it('医生单病历结果读取失败时只显示中性暂不可查看提示，隐藏原始错误和假阳性无问题文案', () => {
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord()],
        jobId: 'job-1',
        confirmedOnly: true,
        activeRecordLoading: false,
        activeRecordError: 'HTTP 500 internal stack trace: db timeout',
        activeRecordResult: null,
      },
    })

    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').text()).toBe(
      '本次结果暂不可查看',
    )
    expect(wrapper.text()).not.toContain('HTTP 500')
    expect(wrapper.text()).not.toContain('db timeout')
    expect(wrapper.text()).not.toContain('本次未发现已确认的质控问题')
  })

  it('医生查看资料准备失败且零确定问题的病例时，隐藏未完成计数与失败详情并显示中性提示', () => {
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord({ failedCount: 2 })],
        jobId: 'job-1',
        confirmedOnly: true,
        showAuthorizedIncompleteCounts: false,
        activeRecordLoading: false,
        activeRecordResult: makeFailedResult(),
      },
    })

    const leftCard = wrapper.find('[data-testid="record-review-record-1"]')
    expect(leftCard.text()).not.toContain('未完成')
    expect(wrapper.find('[data-testid="record-review-job-record-summary"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="record-review-failed-rules"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').text()).toBe(
      '本次结果暂不可查看',
    )
    expect(wrapper.text()).not.toContain('资料准备失败')
    expect(wrapper.text()).not.toContain('未完成 2 项')
    expect(wrapper.text()).not.toContain('本次未发现已确认的质控问题')
  })

  it('演示质控管理员查看同一未完成病例时保留未完成项数，仍隐藏失败规则明细与无问题误导文案', () => {
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord({ failedCount: 2 })],
        jobId: 'job-1',
        confirmedOnly: true,
        showAuthorizedIncompleteCounts: true,
        activeRecordLoading: false,
        activeRecordResult: makeFailedResult({
          state: 'ready',
          failure_stage: undefined,
          executable_result_count: 2,
          failed_rule_count: 2,
          is_complete: false,
        }),
      },
    })

    expect(wrapper.find('[data-testid="record-review-job-record-counts"]').text()).toContain(
      '未完成 2 项',
    )
    expect(wrapper.find('[data-testid="record-review-failed-rules"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').text()).toBe(
      '本次结果暂不可查看',
    )
    expect(wrapper.text()).not.toContain('本次未发现已确认的质控问题')
  })

  it('管理员查看同一失败病例时仍完整展示失败状态、未完成数与未完成规则明细', () => {
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord({ failedCount: 2 })],
        jobId: 'job-1',
        confirmedOnly: false,
        activeRecordLoading: false,
        activeRecordResult: makeFailedResult(),
      },
    })

    expect(wrapper.find('[data-testid="record-review-record-1"]').text()).toContain('未完成 2')
    expect(wrapper.find('[data-testid="record-review-completeness-badge"]').text()).toBe(
      '资料准备失败',
    )
    expect(wrapper.find('[data-testid="record-review-job-record-counts"]').text()).toContain(
      '未完成 2 项',
    )
    const failedRules = wrapper.find('[data-testid="record-review-failed-rules"]')
    expect(failedRules.exists()).toBe(true)
    expect(failedRules.text()).toContain('LX0609-06-01-03')
    expect(failedRules.text()).toContain('LX0609-06-04-01')
    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').exists()).toBe(false)
  })

  it('医生查看完整无阻断且零确定问题的病例时展示未发现已确认质控问题，不显示全部通过', () => {
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord()],
        jobId: 'job-1',
        confirmedOnly: true,
        activeRecordLoading: false,
        activeRecordResult: {
          schema_version: '1.0',
          state: 'ready',
          record_ref: 'record-1',
          job_id: 'job-1',
          items: [],
          reviewItems: [],
          expected_rule_count: 2,
          execution_rule_count: 2,
          result_rule_count: 2,
          completed_rule_count: 2,
          executable_result_count: 2,
          paused_placeholder_count: 0,
          confirmed_issue_count: 0,
          is_complete: true,
          execution_status: 'completed',
          failed_rule_ids: [],
          failed_rule_count: 0,
          failed_rules: [],
        },
      },
    })

    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('本次未发现已确认的质控问题')
    expect(wrapper.text()).not.toContain('全部通过')
  })

  it('医生查看部分失败但已有确定问题的病例时，隐藏未完成卡片但仍展示已确认问题', () => {
    const issueItem: ReviewItem = {
      key: 'item-1',
      ruleCode: 'LX0609-06-04-01',
      title: '危急值处置时效核验',
      status: 'non_compliant',
      chapter: '检查检验',
      summary: '检验危急值超过阈值时间仍未见首次有效处置。',
      suggestion: '请补充首次有效处置时间及依据。',
      evidence: [],
    }
    const wrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [
          makeRecord({
            failedCount: 1,
            counts: {
              non_compliant: 1,
              data_gap: 0,
              compliant: 0,
              not_applicable: 0,
              pending: 0,
              paused: 0,
            },
            items: [issueItem],
          }),
        ],
        jobId: 'job-1',
        confirmedOnly: true,
        showAuthorizedIncompleteCounts: false,
        activeRecordLoading: false,
        activeRecordResult: makeFailedResult({
          state: 'ready',
          failure_stage: undefined,
          executable_result_count: 2,
          confirmed_issue_count: 1,
          result_rule_count: 1,
          completed_rule_count: 1,
          failed_rule_count: 1,
          is_complete: false,
          reviewItems: [issueItem],
        }),
      },
    })

    expect(wrapper.find('[data-testid="record-review-unavailable-notice"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="record-review-job-record-summary"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('危急值处置时效核验')
    expect(wrapper.text()).not.toContain('未完成')
    expect(wrapper.text()).not.toContain('本次未发现已确认的质控问题')
  })

  it('混合危急值病例双角色前端投影：医生只展示血钾 8 小时超时，管理员同条目展示血钾与另有待复核项血钠', () => {
    const confirmedFinding =
      '危急值项目：血钾；报告时间：2026-06-01 10:00:00；处置时间：2026-06-01 18:00:00；实际间隔 8 小时，规定时限 6 小时。'
    const pendingSummary =
      '另有待复核项：血钠（报告时间 2026-06-01 10:00:00）处置时间 2026-06-01 19:00:00，已见处置距报告 9 小时，首次有效处置时间未确认，本次材料中未见 6 小时内的处置记录，请复核。'

    const doctorDisplay = buildCustomerQcDisplayModel({
      rule_id: 'LX0609-06-04-01',
      status: 'non_compliant',
      conclusion: confirmedFinding,
      findings: confirmedFinding,
      suggestion: '请核实危急值首次有效处置超过 6 小时的原因，及时规范危急值报告后处置流程。',
      customer_display_facts: {
        verification_kind: 'critical_value_disposition_check',
        event_results: [
          {
            critical_item_names: ['血钾'],
            report_time: '2026-06-01 10:00:00',
            disposition_time: '2026-06-01 18:00:00',
            interval_hours: 8,
            outcome: 'overdue',
          },
        ],
      },
    })
    const adminDisplay = buildCustomerQcDisplayModel({
      rule_id: 'LX0609-06-04-01',
      status: 'non_compliant',
      conclusion: `${confirmedFinding}${pendingSummary}`,
      findings: `${confirmedFinding}${pendingSummary}`,
      suggestion: '请核实危急值首次有效处置超过 6 小时的原因，及时规范危急值报告后处置流程。',
      customer_display_facts: {
        verification_kind: 'critical_value_disposition_check',
        event_results: [
          {
            critical_item_names: ['血钾'],
            report_time: '2026-06-01 10:00:00',
            disposition_time: '2026-06-01 18:00:00',
            interval_hours: 8,
            outcome: 'overdue',
          },
          {
            critical_item_names: ['血钠'],
            report_time: '2026-06-01 10:00:00',
            disposition_time: '2026-06-01 19:00:00',
            interval_hours: 9,
            outcome: 'late_disposition_unconfirmed',
          },
        ],
      },
    })

    const makeMixedReviewItem = (conclusion: string, suggestion: string): ReviewItem => ({
      key: 'cv-mixed-1',
      ruleCode: 'LX0609-06-04-01',
      title: '检验危急值在报告发出后 6 小时内有处置记录',
      status: 'non_compliant',
      chapter: '检查检验',
      summary: conclusion,
      suggestion,
      evidence: [],
    })

    const doctorItem = makeMixedReviewItem(doctorDisplay.conclusion, doctorDisplay.suggestion)
    const adminItem = makeMixedReviewItem(adminDisplay.conclusion, adminDisplay.suggestion)

    const doctorWrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [
          makeRecord({
            counts: { non_compliant: 1, data_gap: 0, compliant: 0, not_applicable: 0, pending: 0, paused: 0 },
            items: [doctorItem],
          }),
        ],
        jobId: 'job-mixed-cv',
        confirmedOnly: true,
        activeRecordLoading: false,
        activeRecordResult: makeFailedResult({
          state: 'ready',
          failure_stage: undefined,
          job_id: 'job-mixed-cv',
          executable_result_count: 1,
          confirmed_issue_count: 1,
          result_rule_count: 1,
          completed_rule_count: 1,
          failed_rule_count: 0,
          failed_rule_ids: [],
          failed_rules: [],
          is_complete: true,
          execution_status: 'completed',
          reviewItems: [doctorItem],
        }),
      },
    })

    expect(doctorWrapper.text()).toContain('血钾')
    expect(doctorWrapper.text()).toContain('8 小时')
    expect(doctorWrapper.text()).not.toContain('血钠')
    expect(doctorWrapper.text()).not.toContain('未确认')
    expect(doctorWrapper.text()).not.toContain('另有待复核项')

    const adminWrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [
          makeRecord({
            counts: { non_compliant: 1, data_gap: 0, compliant: 0, not_applicable: 0, pending: 0, paused: 0 },
            items: [adminItem],
          }),
        ],
        jobId: 'job-mixed-cv',
        confirmedOnly: false,
        activeRecordLoading: false,
        activeRecordResult: makeFailedResult({
          state: 'ready',
          failure_stage: undefined,
          job_id: 'job-mixed-cv',
          executable_result_count: 1,
          confirmed_issue_count: 1,
          result_rule_count: 1,
          completed_rule_count: 1,
          failed_rule_count: 0,
          failed_rule_ids: [],
          failed_rules: [],
          is_complete: true,
          execution_status: 'completed',
          reviewItems: [adminItem],
        }),
      },
    })

    expect(adminWrapper.text()).toContain('血钾')
    expect(adminWrapper.text()).toContain('8 小时')
    expect(adminWrapper.text()).toContain('另有待复核项：血钠')
  })

  it('C07 管理员在 record-review-failed-rules 直接展示已保留 CT 报告与 exam_master 失败原因，纯医生全部隐藏且重开一致', () => {
    const preservedFindings =
      '本次材料中已见 1 份胸部CT正式报告（检查结果：肺部结节待随访）；检查执行清单（exam_master）本次读取失败，暂无法确认住院期间全部应查项目是否齐全。'
    const c07Result = makeFailedResult({
      state: 'technical_error',
      reason_code: 'source_query_error',
      failure_stage: undefined,
      failed_rule_ids: ['LX0609-06-01-03'],
      failed_rule_count: 1,
      failed_rules: [
        {
          rule_id: 'LX0609-06-01-03',
          reason_code: 'source_query_error',
          findings: preservedFindings,
        },
      ],
    })

    const adminWrapper = mount(BatchRecordReviewPanel, {
      props: {
        records: [makeRecord({ failedCount: 1 })],
        jobId: 'job-1',
        confirmedOnly: false,
        activeRecordLoading: false,
        activeRecordResult: c07Result,
      },
    })
    const failedList = adminWrapper.find('[data-testid="record-review-failed-rules"]')
    expect(failedList.exists()).toBe(true)
    expect(failedList.text()).toContain('LX0609-06-01-03')
    expect(failedList.text()).toContain('数据源读取失败')
    expect(failedList.find('[data-testid="record-review-failed-rule-findings"]').text()).toBe(
      preservedFindings,
    )

    // C08: 纯医生首次打开与刷新/重开后结果一致，隐藏失败明细并显示中性提示
    for (const pass of [1, 2]) {
      const doctorWrapper = mount(BatchRecordReviewPanel, {
        props: {
          records: [makeRecord({ failedCount: 1 })],
          jobId: 'job-1',
          confirmedOnly: true,
          showAuthorizedIncompleteCounts: false,
          activeRecordLoading: false,
          activeRecordResult: pass === 1 ? c07Result : { ...c07Result, failed_rules: [] },
        },
      })
      expect(doctorWrapper.find('[data-testid="record-review-failed-rules"]').exists()).toBe(false)
      expect(doctorWrapper.find('[data-testid="record-review-unavailable-notice"]').text()).toBe(
        '本次结果暂不可查看',
      )
      expect(doctorWrapper.text()).not.toContain('胸部CT')
      expect(doctorWrapper.text()).not.toContain('本次未发现已确认的质控问题')
    }
  })
})
