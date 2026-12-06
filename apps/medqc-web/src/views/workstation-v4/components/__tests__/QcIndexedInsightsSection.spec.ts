import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import QcIndexedInsightsSection from '../QcIndexedInsightsSection.vue'

const mocks = vi.hoisted(() => ({
  fetchDepartmentDefectSummary: vi.fn(),
  fetchLlmDailyStats: vi.fn(),
  fetchJobRuleBreakdown: vi.fn(),
  fetchJobEvaluationItems: vi.fn(),
}))

vi.mock('@/api/qcAnalytics', () => ({
  fetchDepartmentDefectSummary: mocks.fetchDepartmentDefectSummary,
  fetchLlmDailyStats: mocks.fetchLlmDailyStats,
  fetchJobRuleBreakdown: mocks.fetchJobRuleBreakdown,
  fetchJobEvaluationItems: mocks.fetchJobEvaluationItems,
}))

describe('QcIndexedInsightsSection', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.fetchDepartmentDefectSummary.mockResolvedValue({
      source: 'qc_evaluation_items',
      institute_id: 'HOSP1',
      department: null,
      rule_set_key: 'luxian_0609_qc_v1',
      days: null,
      total_groups: 2,
      groups: [
        {
          institute_id: 'HOSP1',
          department: '重症医学科(ICU)',
          total_items: 100,
          evaluated_items: 50,
          defect_items: 15,
          data_gap_items: 5,
          defect_rate: 0.3,
        },
        {
          institute_id: 'HOSP1',
          department: '心血管内科',
          total_items: 80,
          evaluated_items: 40,
          defect_items: 4,
          data_gap_items: 2,
          defect_rate: 0.1,
        },
      ],
    })
    mocks.fetchLlmDailyStats.mockResolvedValue({
      days: 30,
      summary: {
        total_calls: 49074,
        success_calls: 48800,
        error_calls: 274,
        success_rate: 0.9944,
        input_tokens: 200_000_000,
        output_tokens: 68_343_637,
        total_tokens: 268_343_637,
        cached_input_tokens: 50_000_000,
        avg_latency_ms: 2150,
      },
      items: [
        {
          stat_date: '2026-12-06',
          provider_code: 'dashscope',
          model: 'qwen3.8-flash',
          business_scene: 'qc',
          total_calls: 1200,
          success_calls: 1195,
          error_calls: 5,
          success_rate: 0.9958,
          input_tokens: 1_000_000,
          output_tokens: 200_000,
          total_tokens: 1_200_000,
          cached_input_tokens: 300_000,
          avg_latency_ms: 1900,
        },
      ],
    })
    mocks.fetchJobRuleBreakdown.mockResolvedValue({
      job_id: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
      root_job_id: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
      source: 'qc_evaluation_items',
      total_rules: 82,
      total_items: 410,
      total_defects: 33,
      rules: [
        {
          rule_id: 'LX0609-08-01-05',
          rule_name: '出院记录诊疗经过完整性',
          total_count: 5,
          compliant: 2,
          non_compliant: 3,
          not_applicable: 0,
          data_gap: 0,
          technical_error: 0,
          not_executed: 0,
          tokens_total: 4200,
          defect_rate: 0.6,
        },
      ],
    })
    mocks.fetchJobEvaluationItems.mockResolvedValue({
      job_id: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
      root_job_id: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
      total: 3,
      page: 1,
      page_size: 10,
      items: [
        {
          id: 'item-1',
          job_id: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
          root_job_id: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
          institute_id: 'HOSP1',
          patient_id: 'P1',
          visit_id: 'V1',
          record_id: 'V1',
          department: '重症医学科(ICU)',
          scene: 'final',
          rule_set_key: 'luxian_0609_qc_v1',
          rule_set_version: 'v1',
          rule_id: 'LX0609-08-01-05',
          rule_name: '出院记录诊疗经过完整性',
          status: 'non_compliant',
          reason_code: 'requirement_violated',
          defect_level: '乙级',
          score_deduct: 2,
          executor_type: 'llm',
          tokens_total: 1400,
          duration_seconds: 1.5,
          facts_json: null,
          evaluated_at: '2026-12-06T08:00:00Z',
        },
      ],
    })
  })

  it('loads department defect summary and LLM daily stats and emits department click', async () => {
    const wrapper = mount(QcIndexedInsightsSection, {
      props: { ruleSetKey: 'luxian_0609_qc_v1' },
      global: { stubs: { 'a-button': true } },
    })
    await flushPromises()

    expect(mocks.fetchDepartmentDefectSummary).toHaveBeenCalledTimes(1)
    expect(mocks.fetchLlmDailyStats).toHaveBeenCalledWith({ days: 30 }, expect.any(AbortSignal))
    expect(wrapper.find('[data-testid="indexed-department-summary"]').text()).toContain('重症医学科(ICU)')
    expect(wrapper.find('[data-testid="indexed-department-summary"]').text()).toContain('30.0%')
    expect(wrapper.find('[data-testid="indexed-llm-daily-stats"]').text()).toContain('49,074')
    expect(wrapper.find('[data-testid="indexed-llm-daily-stats"]').text()).toContain('2.68亿')

    await wrapper.find('.insights-dept-row').trigger('click')
    expect(wrapper.emitted('selectDepartment')?.[0]).toEqual(['重症医学科(ICU)'])
  })

  it('loads job rule breakdown and paginated items when a valid jobId UUID is provided', async () => {
    const wrapper = mount(QcIndexedInsightsSection, {
      props: {
        jobId: '542afd4c-7fd4-4449-bf32-a8f2cf0a27d7',
        ruleSetKey: 'luxian_0609_qc_v1',
      },
      global: { stubs: { 'a-button': true } },
    })
    await flushPromises()

    expect(mocks.fetchJobRuleBreakdown).toHaveBeenCalledTimes(1)
    expect(mocks.fetchJobEvaluationItems).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[data-testid="indexed-job-panel"]').text()).toContain('LX0609-08-01-05')
    expect(wrapper.find('[data-testid="indexed-job-panel"]').text()).toContain('requirement_violated')
  })

  it('gracefully hides LLM panel when user lacks permission (403)', async () => {
    mocks.fetchLlmDailyStats.mockRejectedValue(new Error('403 Forbidden'))
    const wrapper = mount(QcIndexedInsightsSection, {
      global: { stubs: { 'a-button': true } },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="indexed-llm-daily-stats"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="indexed-department-summary"]').exists()).toBe(true)
  })
})
