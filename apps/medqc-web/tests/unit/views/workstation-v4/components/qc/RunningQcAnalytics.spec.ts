import fs from 'node:fs'
import path from 'node:path'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  request: vi.fn(),
  getRaw: vi.fn(),
  postRaw: vi.fn(),
  requestRaw: vi.fn(),
}))

const authState = vi.hoisted(() => ({
  user: {
    id: 'u-qcmgr',
    email: 'qc@hospital.local',
    is_demo_account: false,
    roles: ['qc_manager'] as string[],
    department: '',
  },
  get userRoles() {
    return this.user.roles
  },
}))

vi.mock('@/services/apiService', () => ({
  apiClient: { request: apiMocks.request },
  ApiService: {
    getRaw: apiMocks.getRaw,
    postRaw: apiMocks.postRaw,
    requestRaw: apiMocks.requestRaw,
  },
}))

vi.mock('@/api/clinicalSources', () => ({
  clinicalSourcesApi: {
    options: vi.fn(async () => ({
      mode: 'fixed_donghua_cdm',
      default_source: 'independent_cdm',
      sources: [{ id: 'independent_cdm', name: '东华CDM', enabled: true }],
    })),
  },
}))

vi.mock('@/stores/auth', () => ({
  useAuthStore: () => authState,
}))

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return {
    ...actual,
    useRoute: () => ({
      path: '/workstation-v5/records/running',
      fullPath: '/workstation-v5/records/running',
      query: {},
    }),
  }
})

import { formatAnalyticsPercent } from '@/services/running-qc-analytics-service'
import QcRecordResultListView from '@/views/workstation-v4/QcRecordResultListView.vue'
import RunningQcAnalyticsTab from '@/views/workstation-v4/components/qc/RunningQcAnalyticsTab.vue'
import RunningQcTaskRecordsTab from '@/views/workstation-v4/components/qc/RunningQcTaskRecordsTab.vue'

const sampleDashboard = {
  scope: {
    scene: 'running',
    source_id: 'independent_cdm',
    preset: 'latest',
    start_date: '2026-04-08',
    end_date: '2026-04-08',
    anchor_date: '2026-04-08',
    comparison_period: { start_date: '2026-04-07', end_date: '2026-04-07', days_with_data: 1 },
    cohort_mode: 'formal',
    department: null,
    doctor: null,
    rule_id: null,
    evaluation_cutoff: '2026-04-08T00:00:00+08:00',
    data_cutoff_time: '2026-04-08T01:45:00+08:00',
    official_run_id: 'run-official-08',
    official_trigger_mode: 'scheduled',
    official_task_status: 'completed',
  },
  trial_isolation: {
    cohort_mode: 'formal',
    formal_case_count: 6,
    trial_case_count: 1,
    excluded_from_formal_ranking: true,
    notice: '正式统计已严格隔离 1 份推定在院试评病历。',
  },
  available_dates: ['2026-04-08', '2026-04-07'],
  available_departments: ['心血管内科', '骨科'],
  available_doctors: ['张明医生', '赵强医生'],
  overview: {
    qc_date: '2026-04-08',
    is_multi_day: false,
    start_date: '2026-04-08',
    end_date: '2026-04-08',
    days_with_data: 1,
    inpatient_cases: 6,
    should_qc_cases: 6,
    completed_cases: 4,
    partial_completed_cases: 1,
    failed_cases: 1,
    not_run_cases: 0,
    effective_evaluated_cases: 5,
    qc_coverage_rate: 0.6667,
    rule_decided_count: 8,
    rule_returned_count: 20,
    rule_decided_rate: 0.4,
    confirmed_issue_cases: 3,
    confirmed_issue_case_rate: 0.6,
    confirmed_issue_total: 5,
    today_new_issues: 2,
    persisting_issues: 3,
    today_rectified_issues: 1,
    unverifiable_issues: 0,
    reviewable_issues: 4,
    rectification_rate: 0.25,
    unverifiable_by_cause: {},
    seven_state_totals: { S01_compliant: 5, S02_confirmed_defect: 3, S04_data_gap: 10, S07_technical_error: 2 },
    range_summary: {
      daily_stock_open_issues: 5,
      avg_daily_open_issues: 5,
      range_new_issues: 2,
      range_dedup_issues: 5,
      range_rectified_issues: 1,
      range_reviewable_issues: 4,
      range_unverifiable_issues: 0,
      range_rectification_rate: 0.25,
    },
    yesterday_comparison: {
      has_baseline: true,
      baseline_date: '2026-04-07',
      inpatient_cases_delta: 1,
      should_qc_cases_delta: 1,
      qc_coverage_rate_delta: -0.1,
      confirmed_issue_cases_delta: 1,
      confirmed_issue_case_rate_delta: 0.1,
      confirmed_issue_total_delta: 1,
      today_new_issues_delta: 2,
      persisting_issues_delta: 0,
      today_rectified_issues_delta: 1,
      unverifiable_issues_delta: 0,
      rectification_rate_delta: 0.25,
    },
  },
  departments: [
    {
      entity_key: '骨科',
      verified: true,
      rank: 1,
      department: '骨科',
      inpatient_cases: 1,
      should_qc_cases: 1,
      qc_cases: 1,
      issue_cases: 1,
      issue_rate: 1.0,
      confirmed_issue_total: 3,
      range_dedup_issues: 3,
      new_issues: 1,
      persisting_issues: 2,
      rectified_issues: 0,
      reviewable_issues: 2,
      unverifiable_issues: 0,
      rectification_rate: 0,
      top_defects: [{ rule_id: 'LX0609-04-01-04', rule_name: '术前小结内容不完整', count: 1 }],
    },
  ],
  unverified_department: {
    entity_key: '__UNVERIFIED__',
    verified: false,
    rank: null,
    department: '未核实科室归属（不参与排名）',
    inpatient_cases: 1,
    should_qc_cases: 1,
    qc_cases: 1,
    issue_cases: 1,
    issue_rate: 1.0,
    confirmed_issue_total: 1,
    range_dedup_issues: 1,
    new_issues: 1,
    persisting_issues: 0,
    rectified_issues: 0,
    reviewable_issues: 0,
    unverifiable_issues: 0,
    rectification_rate: null,
    top_defects: [],
  },
  doctors: [
    {
      entity_key: '赵强医生',
      verified: true,
      rank: 1,
      doctor: '赵强医生',
      departments: ['骨科'],
      inpatient_cases: 1,
      should_qc_cases: 1,
      qc_cases: 1,
      issue_cases: 1,
      issue_rate: 1.0,
      confirmed_issue_total: 3,
      range_dedup_issues: 3,
      new_issues: 1,
      persisting_issues: 2,
      rectified_issues: 0,
      reviewable_issues: 2,
      unverifiable_issues: 0,
      rectification_rate: 0,
      top_defects: [{ rule_id: 'LX0609-04-01-04', rule_name: '术前小结内容不完整', count: 1 }],
    },
  ],
  unverified_doctor: null,
  rules: [
    {
      rank: 1,
      is_top10: true,
      rule_id: 'LX0609-04-01-04',
      rule_name: '术前小结内容不完整',
      qc_point: '术前小结内容不完整',
      source_document: '术前小结',
      applicable_evaluated_count: 1,
      compliant_count: 0,
      confirmed_defect_count: 1,
      affected_patient_count: 1,
      defect_rate: 1.0,
      not_applicable_count: 0,
      data_gap_count: 0,
      manual_review_count: 0,
      not_due_count: 0,
      technical_error_count: 0,
      not_executed_count: 0,
      department_distribution: [{ department: '骨科', confirmed_defect_count: 1, affected_patient_count: 1, department_verified: true }],
      prev_confirmed_defect_count: 1,
      delta_confirmed_defect_count: 0,
      prev_defect_rate: 1.0,
      delta_defect_rate: 0,
    },
  ],
  top10_rules: [],
  trends: {
    daily_series: [
      {
        qc_date: '2026-04-07',
        inpatient_cases: 5,
        effective_evaluated_cases: 5,
        confirmed_issue_cases: 2,
        confirmed_issue_case_rate: 0.4,
        confirmed_issue_total: 4,
        new_issues: 0,
        persisting_issues: 4,
        rectified_issues: 0,
        reviewable_issues: 4,
        unverifiable_issues: 0,
        rectification_rate: 0,
      },
      {
        qc_date: '2026-04-08',
        inpatient_cases: 6,
        effective_evaluated_cases: 5,
        confirmed_issue_cases: 3,
        confirmed_issue_case_rate: 0.6,
        confirmed_issue_total: 5,
        new_issues: 2,
        persisting_issues: 3,
        rectified_issues: 1,
        reviewable_issues: 4,
        unverifiable_issues: 0,
        rectification_rate: 0.25,
      },
    ],
    top_defect_trends: [],
  },
  aging: {
    anchor_date: '2026-04-08',
    total_open_issues: 5,
    buckets: [
      { bucket: 'within_1d', label: '1天以内', issue_count: 2, patient_count: 2, ratio: 0.4 },
      { bucket: 'days_2_3', label: '2至3天', issue_count: 1, patient_count: 1, ratio: 0.2 },
      { bucket: 'days_4_7', label: '4至7天', issue_count: 1, patient_count: 1, ratio: 0.2 },
      { bucket: 'over_7d', label: '超过7天', issue_count: 1, patient_count: 1, ratio: 0.2 },
    ],
  },
  metric_definitions: {
    rectification_rate: {
      label: '可复核整改率',
      numerator: '已整改',
      denominator: '已整改 + 持续未整改',
      formula: '已整改 / 可复核总数',
      note: '严禁使用今日已整改/今日问题总数。',
    },
  },
}

const sampleDrilldown = {
  scope: {
    preset: 'latest',
    start_date: '2026-04-08',
    end_date: '2026-04-08',
    anchor_date: '2026-04-08',
    cohort_mode: 'formal',
    department: null,
    doctor: null,
    rule_id: null,
    issue_state: 'open',
    aging_bucket: null,
  },
  total: 1,
  page: 1,
  page_size: 100,
  patient_count: 1,
  patients: [
    {
      institute_id: 'SYN_HOSP_01',
      patient_id: 'P_AGING',
      visit_id: 'V_AGING',
      patient_name: '周长龄',
      inpat_no: 'IP004',
      bed_no: '08',
      department: '骨科',
      department_verified: true,
      attending_doctor: '赵强医生',
      doctor_verified: true,
      roster_status: 'VERIFIED',
      is_trial: false,
      issue_count: 1,
      max_age_days: 11,
      rule_ids: ['LX0609-04-01-04'],
    },
  ],
  items: [
    {
      id: 'iss-1',
      track_id: 'tr-aging-over7',
      qc_date: '2026-04-08',
      institute_id: 'SYN_HOSP_01',
      patient_id: 'P_AGING',
      visit_id: 'V_AGING',
      patient_name: '周长龄',
      inpat_no: 'IP004',
      bed_no: '08',
      department: '骨科',
      department_display: '骨科',
      department_verified: true,
      attending_doctor: '赵强医生',
      doctor_display: '赵强医生',
      doctor_verified: true,
      roster_status: 'VERIFIED',
      is_trial: false,
      rule_id: 'LX0609-04-01-04',
      rule_name: '术前小结内容不完整',
      source_document: '术前小结',
      issue_object_key: 'surgery:S01',
      issue_state: 'persisting',
      business_status_code: 'S02',
      first_seen_date: '2026-03-28',
      rectified_at: null,
      age_days: 10,
      aging_bucket: 'over_7d',
      aging_bucket_label: '超过7天',
      consecutive_days: 11,
      historical_timeliness_defect: false,
      missing_doc_resolved: false,
      unverifiable_cause_label: '',
      summary_text: '术前小结缺少麻醉风险评估。',
      evidence_excerpt: '术前小结仅记录拟行手术名称。',
      remediation_suggestion: '请补充术前讨论结论与风险评估。',
    },
  ],
  abnormal_cases: [],
}

const sampleTasks = {
  total: 2,
  official_date_count: 1,
  trial_date_count: 1,
  items: [
    {
      id: 'run-official-08',
      run_key: 'scheduled:08',
      batch_job_id: 'job-official-08',
      qc_date: '2026-04-08',
      evaluation_cutoff: '2026-04-08T00:00:00+08:00',
      data_cutoff_time: '2026-04-08T01:45:00+08:00',
      trigger_mode: 'scheduled',
      task_status: 'completed',
      batch_role: 'official',
      batch_role_label: '每日混合批次',
      cohort_mode: 'formal',
      included_in_trial_stats: true,
      included_in_official_stats: true,
      version_relation: '正式与试评按病例分别统计',
      official_run_id: 'run-official-08',
      is_trial: false,
      formal_cases: 6,
      trial_cases: 1,
      enrolled_cases: 7,
      completed_cases: 5,
      partial_completed_cases: 1,
      failed_cases: 1,
      confirmed_issue_cases: 3,
      new_issues: 2,
      persisting_issues: 3,
      rectified_issues: 1,
      unverifiable_issues: 0,
      data_warnings: [],
      started_at: '2026-04-08T02:00:00+08:00',
      finished_at: '2026-04-08T02:15:00+08:00',
      created_by: null,
    },
    {
      id: 'run-manual-08',
      run_key: 'manual:08',
      batch_job_id: 'job-manual-08',
      qc_date: '2026-04-08',
      evaluation_cutoff: '2026-04-08T10:30:00+08:00',
      data_cutoff_time: '2026-04-08T10:30:00+08:00',
      trigger_mode: 'manual',
      task_status: 'completed',
      batch_role: 'supplemental',
      batch_role_label: '手动补充复查',
      included_in_official_stats: false,
      version_relation: '补充复查批次（不重复计入当日汇总）',
      official_run_id: 'run-official-08',
      is_trial: false,
      formal_cases: 1,
      trial_cases: 0,
      enrolled_cases: 1,
      completed_cases: 1,
      partial_completed_cases: 0,
      failed_cases: 0,
      confirmed_issue_cases: 1,
      new_issues: 0,
      persisting_issues: 1,
      rectified_issues: 0,
      unverifiable_issues: 0,
      data_warnings: [],
      started_at: '2026-04-08T10:30:00+08:00',
      finished_at: '2026-04-08T10:31:00+08:00',
      created_by: 'u-qcmgr',
    },
  ],
  schedule: {
    enabled: false,
    timezone: 'Asia/Shanghai',
    evaluation_cutoff_time: '00:00',
    run_time: '02:00',
  },
}

const trialTask = {
  ...sampleTasks.items[0],
  id: 'trial-07',
  qc_date: '2026-04-07',
  cohort_mode: 'trial',
  is_trial: true,
  batch_role: 'trial',
  batch_role_label: '每日试评批次',
  version_relation: '仅计入试评统计，不纳入正式统计',
  included_in_official_stats: false,
  formal_cases: 0,
  trial_cases: 7,
  official_run_id: null,
}

describe('Running QC Daily Analytics & Task Records (V7.1)', () => {
  it('区分零分母、真实零值与缺少字段', () => {
    expect(formatAnalyticsPercent(null)).toBe('不可计算')
    expect(formatAnalyticsPercent(0)).toBe('0.0%')
    expect(formatAnalyticsPercent(undefined)).toBe('—')
  })

  beforeEach(() => {
    vi.clearAllMocks()
    authState.user.roles = ['qc_manager']
    apiMocks.request.mockImplementation(async (cfg: { url?: string }) => {
      if (cfg.url === '/api/v1/qc/running/analytics/dashboard') {
        return { status: 200, data: { success: true, data: sampleDashboard } }
      }
      if (cfg.url === '/api/v1/qc/running/analytics/drilldown') {
        return { status: 200, data: { success: true, data: sampleDrilldown } }
      }
      if (cfg.url === '/api/v1/qc/running/tasks') {
        const tasks = { ...sampleTasks, total: 3, trial_date_count: 2, items: [...sampleTasks.items, trialTask] }
        return { status: 200, data: { success: true, data: tasks } }
      }
      if (cfg.url === '/api/v1/qc/running/overview') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              qc_date: '2026-04-08',
              latest_qc_time: '2026-04-08T02:15:00+08:00',
              evaluation_cutoff: '2026-04-08T00:00:00+08:00',
              task_status: 'completed',
              trigger_mode: 'scheduled',
              data_cutoff_time: '2026-04-08T01:45:00+08:00',
              data_warnings: [],
              trial_only_notice: '',
              counts: {
                enrolled_cases: 6,
                confirmed_issue_cases: 3,
                new_issues: 2,
                persisting_issues: 3,
                rectified_issues: 1,
                unverifiable_issues: 0,
                uncompleted_or_abnormal: 2,
              },
              schedule: {
                enabled: false,
                timezone: 'Asia/Shanghai',
                evaluation_cutoff_time: '00:00',
                run_time: '02:00',
              },
            },
          },
        }
      }
      if (cfg.url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              items: [],
              total: 0,
              page: 1,
              page_size: 20,
              qc_date: '2026-04-08',
              evaluation_cutoff: '2026-04-08T00:00:00+08:00',
              data_cutoff_time: '2026-04-08T01:45:00+08:00',
              available_dates: ['2026-04-08'],
              departments: [],
              doctors: [],
            },
          },
        }
      }
      return { status: 200, data: { success: true, data: {} } }
    })
  })

  it('RunningQcAnalyticsTab 完整展示概览、未核实单列、整改时长分桶、逐级下钻并保留筛选返回位置', async () => {
    const wrapper = mount(RunningQcAnalyticsTab, {
      props: {
        sourceId: 'independent_cdm',
        confirmedResultsOnly: false,
        readonlyDepartmentMode: false,
        lockedDepartment: '',
        isDoctorOnly: false,
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('任务执行覆盖率')
    expect(wrapper.text()).toContain('66.7%')
    const ruleResults = wrapper.get('[data-testid="rqa-rule-results"]').text()
    expect(ruleResults).toContain('40.0%')
    expect(ruleResults).toContain('8/20')
    expect(ruleResults).toMatch(/数据不足（项）\s*10/)
    expect(ruleResults).toMatch(/技术异常（项）\s*2/)
    expect(wrapper.text()).toContain('连续检出 11 个质控日')
    expect(wrapper.text()).toContain('距首次发现 10 天')
    expect(wrapper.get('[data-testid="rqa-overview-kpis"]').text()).toContain('4/6')
    expect(wrapper.get('[data-testid="rqa-kpi-issue-cases"]').text()).toContain('3/5')
    expect(wrapper.text()).toContain('未核实科室归属（不参与排名）')
    expect(wrapper.find('[data-testid="rqa-aging-over_7d"]').text()).toContain('超过7天')
    expect(wrapper.find('[data-testid="rqa-drill-evidence"]').text()).toContain('术前小结仅记录拟行手术名称')

    // 点击科室行下钻，验证面包屑出现且可返回上一级
    await wrapper.find('[data-testid="rqa-dept-row-骨科"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="rqa-drill-breadcrumb"]').text()).toContain('科室：骨科')

    await wrapper.find('[data-testid="rqa-drill-back"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="rqa-drill-breadcrumb"]').exists()).toBe(false)
  })

  it.each([0, null])('七态返回数 %s 时不显示伪造比例，受限视角隐藏规则统计', async (returned) => {
    const overview = {
      ...sampleDashboard.overview,
      rule_decided_count: returned,
      rule_returned_count: returned,
      rule_decided_rate: null,
      seven_state_totals: { S04_data_gap: 0, S07_technical_error: 0 },
    }
    apiMocks.request.mockResolvedValueOnce({
      status: 200, data: { success: true, data: { ...sampleDashboard, overview } },
    })
    const wrapper = mount(RunningQcAnalyticsTab, {
      props: {
        sourceId: 'independent_cdm',
        confirmedResultsOnly: false,
        readonlyDepartmentMode: false,
        lockedDepartment: '',
        isDoctorOnly: false,
      },
    })
    await flushPromises()
    const values = wrapper.get('[data-testid="rqa-rule-results"]').findAll('.rqa-range-strip__value')
    expect(values.map(node => node.text())).toEqual(returned === null
      ? ['不可计算', '—', '—', '—']
      : ['不可计算', '0/0', '0', '0'])
    await wrapper.setProps({ confirmedResultsOnly: true })
    expect(wrapper.find('[data-testid="rqa-rule-results"]').exists()).toBe(false)
  })

  it('RunningQcTaskRecordsTab 分离混合、试评和手动批次，并按默认队列跳转', async () => {
    const wrapper = mount(RunningQcTaskRecordsTab, {
      props: {
        sourceId: 'independent_cdm',
        confirmedResultsOnly: false,
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('每日混合批次')
    expect(wrapper.text()).toContain('正式与试评分列')
    expect(wrapper.text()).toContain('2 个试评日')
    const trial = wrapper.get('[data-testid="running-qc-task-row-trial-07"]')
    expect(trial.text()).toContain('每日试评批次')
    expect(trial.text()).toContain('计入试评统计')
    expect(trial.text()).not.toContain('每日正式批次')
    expect(wrapper.text()).toContain('手动补充复查')
    expect(wrapper.text()).toContain('不重复计入')
    const only = wrapper.get('[data-testid="running-qc-official-only"]')
    await only.setValue(true)
    expect(wrapper.get('tbody').text()).toContain('每日混合批次')
    expect(wrapper.get('tbody').text()).not.toContain('每日试评批次')
    expect(wrapper.get('tbody').text()).not.toContain('手动补充复查')
    await only.setValue(false)
    expect(wrapper.get('tbody').text()).toContain('手动补充复查')

    await wrapper.find('[data-testid="running-qc-task-inspect-2026-04-08"]').trigger('click')
    expect(wrapper.emitted('inspect-date')?.[0]).toEqual(['2026-04-08', 'formal'])
  })

  it('RunningQcTaskRecordsTab 在受限角色缺逐例明细（scope_unverifiable）时展示无法核实且不输出 null', async () => {
    apiMocks.request.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: {
          total: 1,
          official_date_count: 1,
          items: [
            {
              ...sampleTasks.items[0],
              id: 'run-legacy-no-snaps',
              scope_unverifiable: true,
              scope_visibility_note: '该历史批次缺少逐例明细，无法拆分到当前角色权限范围核实',
              formal_cases: null,
              trial_cases: null,
              enrolled_cases: null,
              completed_cases: null,
              partial_completed_cases: null,
              failed_cases: null,
              confirmed_issue_cases: null,
              new_issues: null,
              persisting_issues: null,
              rectified_issues: null,
              unverifiable_issues: null,
            },
          ],
          schedule: sampleTasks.schedule,
        },
      },
    })
    const wrapper = mount(RunningQcTaskRecordsTab, {
      props: {
        sourceId: 'independent_cdm',
        confirmedResultsOnly: false,
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('无法核实')
    expect(wrapper.text()).toContain('缺逐例明细')
    expect(wrapper.text()).not.toContain('null')
  })

  it('QcRecordResultListView 在 running 模式下提供「质控结果｜统计分析｜任务记录」三页签并可平滑切换', async () => {
    apiMocks.getRaw.mockResolvedValue({ success: true, data: { items: [], total: 0 } })
    apiMocks.postRaw.mockResolvedValue({ success: true, data: { total_records: 0, ready_records: 0 } })

    const Stub = defineComponent({ setup: () => () => h('div') })
    const wrapper = mount(QcRecordResultListView, {
      props: { carePhase: 'inpatient' },
      global: {
        stubs: {
          QCRecordResultComparisonDrawer: Stub,
          CurrentMedicalRecordDrawer: Stub,
          QcRunSelectedControl: Stub,
          RunningInspectionPanel: Stub,
        },
      },
    })
    await flushPromises()

    expect(wrapper.find('[data-testid="running-qc-tab-results"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="running-qc-tab-analytics"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="running-qc-tab-tasks"]').exists()).toBe(true)

    await wrapper.find('[data-testid="running-qc-tab-analytics"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="running-qc-analytics-tab"]').exists()).toBe(true)

    await wrapper.find('[data-testid="running-qc-tab-tasks"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="running-qc-tasks-tab"]').exists()).toBe(true)
    apiMocks.request.mockClear()
    await wrapper.get('[data-testid="running-qc-task-inspect-2026-04-07"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="rqa-cohort-trial"]').classes()).toContain('is-active')
    for (const endpoint of ['dashboard', 'drilldown']) {
      const calls = apiMocks.request.mock.calls.filter(([cfg]) => cfg.url.endsWith('/analytics/' + endpoint))
      expect(calls).toHaveLength(1)
      expect(calls[0][0].params).toMatchObject({ qc_date: '2026-04-07', preset: 'date', cohort_mode: 'trial' })
    }
    await wrapper.get('[data-testid="rqa-cohort-formal"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="rqa-cohort-formal"]').classes()).toContain('is-active')
    expect(apiMocks.request.mock.lastCall?.[0].params).toMatchObject({
      qc_date: '2026-04-07', preset: 'date', cohort_mode: 'formal',
    })
  })

  it('running-qc-analytics.css 严格遵循 V7.1 规范：零硬编码十六进制色值', () => {
    const cssPath = path.resolve(
      process.cwd(),
      'src/views/workstation-v4/styles/running-qc-analytics.css',
    )
    const cssText = fs.readFileSync(cssPath, 'utf-8')
    expect(cssText).not.toMatch(/#[0-9a-fA-F]{3,8}\b/)
  })
})
