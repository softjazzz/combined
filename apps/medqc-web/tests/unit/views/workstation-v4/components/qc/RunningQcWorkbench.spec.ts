/* eslint-disable vue/one-component-per-file */
import fs from 'node:fs'
import path from 'node:path'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const apiMocks = vi.hoisted(() => ({
  request: vi.fn(),
  getRaw: vi.fn(),
  postRaw: vi.fn(),
  requestRaw: vi.fn(),
}))

const authState = vi.hoisted(() => ({
  user: {
    id: 'u-qc-manager',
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
  apiClient: {
    request: apiMocks.request,
  },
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

import RunningQcOverviewStrip from '@/views/workstation-v4/components/qc/RunningQcOverviewStrip.vue'
import RunningQcWorkbenchSection from '@/views/workstation-v4/components/qc/RunningQcWorkbenchSection.vue'
import RunningQcHistoricalSnapshotDrawer from '@/views/workstation-v4/components/qc/RunningQcHistoricalSnapshotDrawer.vue'
import QcRecordResultListView from '@/views/workstation-v4/QcRecordResultListView.vue'
import {
  evaluateManualRecheckEligibility,
  type RunningQcOverview,
  type RunningQcRecordsPage,
  type RunningRecordItem,
  type RunningRecordTrackingResponse,
} from '@/services/running-qc-service'
import { WORKSTATION_NAV, filterVisibleNav } from '@/components/layout/workstationNav'

const ModalStub = defineComponent({
  name: 'AModalStub',
  props: {
    open: { type: Boolean, default: false },
    wrapClassName: { type: String, default: '' },
  },
  emits: ['update:open'],
  setup(props, { slots }) {
    return () =>
      props.open
        ? h('div', { class: props.wrapClassName, 'data-modal-open': 'true' }, slots.default?.())
        : null
  },
})

const DrawerStub = defineComponent({
  name: 'ADrawerStub',
  props: { open: { type: Boolean, default: false } },
  emits: ['close'],
  setup(props, { slots }) {
    return () =>
      props.open
        ? h('aside', { 'data-drawer-open': 'true' }, [slots.title?.(), slots.default?.()])
        : null
  },
})

const ResultDrawerStub = defineComponent({
  name: 'QCRecordResultComparisonDrawer',
  props: {
    open: { type: Boolean, default: false },
    focus: { type: Object, default: null },
  },
  emits: ['close'],
  setup(props) {
    return () => h('div', { 'data-testid': 'result-drawer-stub', 'data-open': String(props.open) })
  },
})

const MedicalDrawerStub = defineComponent({
  name: 'CurrentMedicalRecordDrawer',
  props: {
    record: { type: Object, default: null },
  },
  emits: ['close'],
  setup(props) {
    return () =>
      h('div', {
        'data-testid': 'medical-drawer-stub',
        'data-visit-id': props.record?.visitId ?? '',
      })
  },
})

function sampleOverview(): RunningQcOverview {
  return {
    qc_date: '2026-12-29',
    latest_qc_time: '2026-12-29T02:18:00+08:00',
    evaluation_cutoff: '2026-12-29T00:00:00+08:00',
    task_status: 'completed',
    trigger_mode: 'scheduled',
    data_cutoff_time: '2026-12-28T23:55:00+08:00',
    data_warnings: ['3 份病历床号来源尚未完成同步，列表已标注为“未同步”。'],
    trial_only_notice: '含推定在院试评名单，试评结果严格隔离，不计入正式质控评分与科室排名。',
    counts: {
      enrolled_cases: 128,
      confirmed_issue_cases: 24,
      new_issues: 9,
      persisting_issues: 18,
      rectified_issues: 11,
      unverifiable_issues: 4,
      uncompleted_or_abnormal: 2,
    },
    schedule: {
      enabled: false,
      timezone: 'Asia/Shanghai',
      evaluation_cutoff_time: '00:00',
      run_time: '02:00',
      next_due: null,
      last_run_status: 'disabled',
      can_edit: true,
    },
  }
}

function sampleRecords(): RunningRecordItem[] {
  return [
    {
      record_key: '["H1","P-LONG","V-LONG-45"]',
      institute_id: 'H1',
      patient_id: 'P-LONG',
      visit_id: 'V-LONG-45',
      source_id: 'independent_cdm',
      bed_no: '12',
      bed_reliable: true,
      patient_name: '陈长住',
      sex: '男',
      age: 72,
      inpat_no: 'IP20260001',
      department: '心血管内科',
      attending_doctor: '王医生',
      admission_date: '2026-11-10',
      admission_datetime: '2026-11-10T09:15:00+08:00',
      los_days: 49,
      roster_status: 'VERIFIED',
      verified_inpatient: true,
      is_trial: false,
      latest_qc_time: '2026-12-29T02:18:00+08:00',
      evaluation_cutoff: '2026-12-29T00:00:00+08:00',
      qc_status: 'completed',
      current_issue_count: 2,
      new_issue_count: 1,
      persisting_issue_count: 1,
      rectified_issue_count: 1,
      unverifiable_issue_count: 1,
      abnormal_count: 0,
      rule_ids_with_issues: ['LX0609-01-01-01', 'LX0609-02-01-01'],
    },
    {
      record_key: '["H1","P-TRIAL","V-HIGH-02"]',
      institute_id: 'H1',
      patient_id: 'P-TRIAL',
      visit_id: 'V-HIGH-02',
      source_id: 'independent_cdm',
      bed_no: '99-stale',
      bed_reliable: false,
      patient_name: '林试评',
      sex: '女',
      age: 58,
      inpat_no: 'IP20260002',
      department: '呼吸内科',
      attending_doctor: '李医生',
      admission_date: '2026-12-27',
      los_days: 2,
      roster_status: 'HIGH',
      verified_inpatient: false,
      is_trial: true,
      latest_qc_time: '2026-12-29T02:18:00+08:00',
      evaluation_cutoff: '2026-12-29T00:00:00+08:00',
      qc_status: 'completed',
      current_issue_count: 1,
      new_issue_count: 1,
      persisting_issue_count: 0,
      rectified_issue_count: 0,
      unverifiable_issue_count: 0,
      abnormal_count: 0,
      rule_ids_with_issues: ['LX0609-01-02-01'],
    },
    {
      record_key: '["H1","P-OUT","V-OUT-03"]',
      institute_id: 'H1',
      patient_id: 'P-OUT',
      visit_id: 'V-OUT-03',
      source_id: 'independent_cdm',
      bed_no: null,
      bed_reliable: false,
      patient_name: '赵已出院',
      sex: '男',
      age: 61,
      inpat_no: 'IP20260003',
      department: '神经内科',
      attending_doctor: '张医生',
      admission_date: '2026-12-20',
      los_days: 9,
      roster_status: 'OUT',
      verified_inpatient: false,
      is_trial: false,
      latest_qc_time: '2026-12-28T02:10:00+08:00',
      evaluation_cutoff: '2026-12-28T00:00:00+08:00',
      qc_status: 'completed',
      current_issue_count: 0,
      new_issue_count: 0,
      persisting_issue_count: 0,
      rectified_issue_count: 1,
      unverifiable_issue_count: 0,
      abnormal_count: 0,
      rule_ids_with_issues: [],
    },
    {
      record_key: '["H1","P-CONFLICT","V-CONF-04"]',
      institute_id: 'H1',
      patient_id: 'P-CONFLICT',
      visit_id: 'V-CONF-04',
      source_id: 'independent_cdm',
      bed_no: null,
      bed_reliable: false,
      patient_name: '周冲突',
      department: '骨科',
      roster_status: 'CONFLICT',
      verified_inpatient: false,
      is_trial: false,
      qc_status: 'blocked',
      current_issue_count: 0,
      new_issue_count: 0,
      persisting_issue_count: 0,
      rectified_issue_count: 0,
      unverifiable_issue_count: 0,
      abnormal_count: 1,
      rule_ids_with_issues: [],
    },
  ]
}

function sampleRecordsPage(): RunningQcRecordsPage {
  return {
    items: sampleRecords(),
    total: 4,
    page: 1,
    page_size: 15,
    qc_date: '2026-12-29',
    evaluation_cutoff: '2026-12-29T00:00:00+08:00',
    data_cutoff_time: '2026-12-28T23:55:00+08:00',
    available_dates: ['2026-12-29', '2026-12-28', '2026-12-27'],
    departments: ['心血管内科', '呼吸内科', '神经内科', '骨科'],
    doctors: ['王医生', '李医生', '张医生'],
  }
}

function sampleTracking(): RunningRecordTrackingResponse {
  return {
    case_ref: {
      institute_id: 'H1',
      patient_id: 'P-LONG',
      visit_id: 'V-LONG-45',
      source_id: 'independent_cdm',
    },
    roster_status: 'VERIFIED',
    is_trial: false,
    summary: {
      current_open: 2,
      new_count: 1,
      persisting_count: 1,
      rectified_count: 1,
      unverifiable_count: 1,
    },
    tracks: [
      {
        track_id: 'tr-1',
        rule_id: 'LX0609-02-01-01',
        rule_name: '48小时主治医师首次查房记录',
        issue_object_key: 'senior_round:first',
        issue_summary: '未见主治医师首次查房记录。',
        status: 'new',
        first_seen_at: '2026-12-29T02:18:00+08:00',
        last_checked_at: '2026-12-29T02:18:00+08:00',
        consecutive_days: 1,
        historical_timeliness_defect: true,
        missing_doc_resolved: false,
      },
      {
        track_id: 'tr-2',
        rule_id: 'LX0609-01-01-02',
        rule_name: '入院记录现病史完整性',
        issue_object_key: 'admission_record:doc-1',
        issue_summary: '现病史缺少既往诊治经过描述。',
        status: 'persisting',
        first_seen_at: '2026-12-27T02:12:00+08:00',
        last_checked_at: '2026-12-29T02:18:00+08:00',
        consecutive_days: 3,
        deduction_counted_once: true,
      },
      {
        track_id: 'tr-3',
        rule_id: 'LX0609-01-02-01',
        rule_name: '8小时首次病程记录时限',
        issue_object_key: 'first_course:timeliness',
        issue_summary: '首次病程记录已于超时后补写完成。',
        status: 'rectified',
        first_seen_at: '2026-12-27T02:12:00+08:00',
        last_checked_at: '2026-12-29T02:18:00+08:00',
        rectified_at: '2026-12-28T02:15:00+08:00',
        consecutive_days: 1,
        historical_timeliness_defect: true,
        missing_doc_resolved: true,
      },
      {
        track_id: 'tr-4',
        rule_id: 'LX0609-06-03-01',
        rule_name: '辅助检查结果分析记录',
        issue_object_key: 'exam:ct-1',
        issue_summary: '本轮检查报告同步延迟，暂无法核验。',
        status: 'unverifiable',
        latest_result_status: 'data_gap',
        first_seen_at: '2026-12-28T02:15:00+08:00',
        last_checked_at: '2026-12-29T02:18:00+08:00',
        consecutive_days: 2,
        unverifiable_reason: '检查报告同步未覆盖至评价截止时刻',
      },
    ],
    history_runs: [
      {
        run_id: 'run-3',
        qc_date: '2026-12-29',
        evaluation_cutoff: '2026-12-29T00:00:00+08:00',
        trigger_mode: 'scheduled',
        current_issue_count: 2,
        new_issue_count: 1,
        persisting_issue_count: 1,
        rectified_issue_count: 1,
        unverifiable_issue_count: 1,
      },
      {
        run_id: 'run-2',
        qc_date: '2026-12-28',
        evaluation_cutoff: '2026-12-28T00:00:00+08:00',
        trigger_mode: 'scheduled',
        current_issue_count: 1,
        new_issue_count: 0,
        persisting_issue_count: 1,
        rectified_issue_count: 1,
        unverifiable_issue_count: 1,
      },
      {
        run_id: 'run-1',
        qc_date: '2026-12-27',
        evaluation_cutoff: '2026-12-27T00:00:00+08:00',
        trigger_mode: 'scheduled',
        current_issue_count: 2,
        new_issue_count: 2,
        persisting_issue_count: 0,
        rectified_issue_count: 0,
        unverifiable_issue_count: 0,
      },
    ],
  }
}

const mountedWrappers: Array<{ unmount: () => void }> = []

function setupDefaultRunningApiMocks() {
  apiMocks.request.mockImplementation(async (config: { method?: string; url?: string; data?: unknown }) => {
    const url = String(config.url || '')
    const method = String(config.method || 'GET').toUpperCase()
    if (url === '/api/v1/qc/running/overview') {
      return { status: 200, data: { success: true, data: sampleOverview() } }
    }
    if (url === '/api/v1/qc/running/records') {
      return { status: 200, data: { success: true, data: sampleRecordsPage() } }
    }
    if (url.includes('/tracking')) {
      return { status: 200, data: { success: true, data: sampleTracking() } }
    }
    if (url === '/api/v1/qc/running/schedule' && method === 'GET') {
      return { status: 200, data: { success: true, data: sampleOverview().schedule } }
    }
    if (url === '/api/v1/qc/running/schedule' && method === 'PUT') {
      return {
        status: 200,
        data: {
          success: true,
          data: {
            ...sampleOverview().schedule,
            ...(config.data as Record<string, unknown>),
          },
        },
      }
    }
    if (url === '/api/v1/qc/running/rules-matrix') {
      return {
        status: 200,
        data: {
          success: true,
          data: {
            rule_set_key: 'luxian_0609_qc_v1',
            summary: {
              total_active_rules: 55,
              total_paused_rules: 28,
              executable_count: 39,
              terminal_only_count: 6,
              blocked_count: 10,
            },
            items: [
              {
                rule_id: 'LX0609-01-01-01',
                rule_name: '24小时入院记录',
                group: 'B',
                running_status: 'adapted',
                executable_in_running: true,
                source_keys: ['admission_record'],
              },
              {
                rule_id: 'LX0609-08-01-01',
                rule_name: '24小时出院记录',
                group: 'E',
                running_status: 'terminal_only',
                executable_in_running: false,
                note: '终末专属规则，不纳入运行质控与运行评分分母',
              },
            ],
          },
        },
      }
    }
    if (url === '/api/v1/qc/running/jobs/manual' && method === 'POST') {
      const refs = ((config.data as { record_refs?: unknown[] })?.record_refs ?? [])
      return {
        status: 200,
        data: {
          success: true,
          data: {
            job_id: 'run-manual-001',
            status: 'completed',
            trigger_mode: 'manual',
            accepted_count: refs.length,
            completed_count: refs.length,
            rejected_count: 0,
          },
        },
      }
    }
    return { status: 404, data: { success: false, message: 'Not Found' } }
  })
}

describe('Running QC V7.1 Workbench', () => {
  beforeEach(() => {
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    )
    vi.clearAllMocks()
    authState.user = {
      id: 'u-qc-manager',
      email: 'qc@hospital.local',
      is_demo_account: false,
      roles: ['qc_manager'],
      department: '',
    }
    setupDefaultRunningApiMocks()
    apiMocks.getRaw.mockResolvedValue({
      data: { records: [], departments: [], total: 0, page: 1 },
    })
    apiMocks.postRaw.mockResolvedValue({
      data: { records: [], qc_summary: { total_records: 0, ready_records: 0, status_counts: {} } },
    })
  })

  afterEach(() => {
    mountedWrappers
      .splice(0)
      .reverse()
      .forEach((wrapper) => wrapper.unmount())
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
  })

  it('RunningQcOverviewStrip 展示6项核心指标、时间口径、试评与数据提示，并对受限角色隐藏工程异常态', async () => {
    const fullWrapper = mount(RunningQcOverviewStrip, {
      attachTo: document.body,
      props: {
        overview: sampleOverview(),
        confirmedResultsOnly: false,
        canManageSchedule: true,
      },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(fullWrapper)

    expect(fullWrapper.findAll('[data-testid^="running-qc-metric-"]')).toHaveLength(6)
    expect(fullWrapper.get('[data-testid="running-qc-metric-enrolled"]').text()).toContain('128')
    expect(fullWrapper.get('[data-testid="running-qc-metric-confirmed_cases"]').text()).toContain('24')
    expect(fullWrapper.get('[data-testid="running-qc-metric-new_issues"]').text()).toContain('9')
    expect(fullWrapper.get('[data-testid="running-qc-metric-persisting_issues"]').text()).toContain('18')
    expect(fullWrapper.get('[data-testid="running-qc-metric-rectified_issues"]').text()).toContain('11')
    expect(fullWrapper.get('[data-testid="running-qc-metric-uncompleted_or_abnormal"]').text()).toContain('2')
    expect(fullWrapper.get('[data-testid="running-qc-trial-notice"]').text()).toContain('试评')
    expect(fullWrapper.get('[data-testid="running-qc-data-warning"]').text()).toContain('未同步')

    // 管理员打开并保存凌晨定时配置（使用 mq-modal）
    await fullWrapper.get('[data-testid="running-qc-schedule-trigger"]').trigger('click')
    await flushPromises()
    expect(fullWrapper.find('.mq-modal').exists()).toBe(true)
    expect(fullWrapper.get('[data-testid="running-qc-schedule-cutoff-input"]').attributes('disabled')).toBeUndefined()
    await fullWrapper.get('[data-testid="running-qc-schedule-save"]').trigger('click')
    await flushPromises()
    expect(apiMocks.request).toHaveBeenCalledWith(
      expect.objectContaining({
        method: 'PUT',
        url: '/api/v1/qc/running/schedule',
        data: expect.objectContaining({
          timezone: 'Asia/Shanghai',
          evaluation_cutoff_time: '00:00',
          run_time: '02:00',
        }),
      }),
    )
    expect(fullWrapper.emitted('schedule-updated')).toHaveLength(1)

    // 打开55条规则适配说明只读弹窗
    await fullWrapper.get('[data-testid="running-qc-rules-matrix-trigger"]').trigger('click')
    await flushPromises()
    expect(fullWrapper.get('[data-testid="running-qc-rules-matrix-modal"]').text()).toContain('LX0609-01-01-01')
    expect(fullWrapper.get('[data-testid="running-qc-rules-matrix-modal"]').text()).toContain('LX0609-08-01-01')

    // 受限/演示角色：隐藏未完成及异常指标卡，定时配置弹窗禁止写操作
    const restrictedWrapper = mount(RunningQcOverviewStrip, {
      attachTo: document.body,
      props: {
        overview: sampleOverview(),
        confirmedResultsOnly: true,
        canManageSchedule: false,
      },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(restrictedWrapper)

    expect(restrictedWrapper.findAll('[data-testid^="running-qc-metric-"]')).toHaveLength(5)
    expect(restrictedWrapper.find('[data-testid="running-qc-metric-uncompleted_or_abnormal"]').exists()).toBe(false)
    await restrictedWrapper.get('[data-testid="running-qc-schedule-trigger"]').trigger('click')
    await flushPromises()
    expect(restrictedWrapper.find('[data-testid="running-qc-schedule-readonly-tip"]').exists()).toBe(true)
    expect(restrictedWrapper.get('[data-testid="running-qc-schedule-save"]').attributes('disabled')).toBeDefined()
  })

  it('临床角色不显示排程，试评只说明一次，保留独立的来源异常', () => {
    const overview = sampleOverview()
    overview.data_warnings = [
      '包含隔离试评队列（HIGH），统计与正式在院队列严格分开。',
      '当前包含高可信推定在院（HIGH）试评病历，仅用于隔离试评，不计入正式质控评分与科室排名。',
      '部分病程未同步',
    ]
    const wrapper = mount(RunningQcOverviewStrip, {
      props: { overview, canViewSchedule: false },
    })
    mountedWrappers.push(wrapper)
    expect(wrapper.find('[data-testid="running-qc-schedule-trigger"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="running-qc-trial-notice"]').text()).toContain('不计入正式评分')
    expect(wrapper.findAll('[data-testid="running-qc-data-warning"]')).toHaveLength(1)
    expect(wrapper.text()).toContain('部分病程未同步')
    expect(wrapper.text()).not.toContain('HIGH')
  })

  it('提交遇到 503 时沿用原请求继续，收到明确结果后新复查另取编号', async () => {
    const wrapper = mount(RunningQcWorkbenchSection, {
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: false, readonlyDepartmentMode: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()
    const open = async () => {
      await wrapper.get('input[aria-label="选择运行病历 陈长住"]').setValue(true)
      await wrapper.get('[data-testid="running-qc-batch-recheck"]').trigger('click')
      await flushPromises()
    }
    const submit = async () => {
      await wrapper.get('[data-testid="running-qc-recheck-confirm"]').trigger('click')
      await flushPromises()
    }
    await open()
    apiMocks.request.mockRejectedValueOnce({ response: { status: 503 } })
    await submit()
    expect(wrapper.get('[data-testid="running-qc-recheck-retry"]').text()).toContain('提交结果尚未确认')
    await submit()
    await open()
    await submit()
    const payloads = apiMocks.request.mock.calls
      .filter(([config]) => config.url === '/api/v1/qc/running/jobs/manual')
      .map(([config]) => config.data)
    expect(payloads).toHaveLength(3)
    expect(payloads[0].request_id).toBeTruthy()
    expect(payloads[1]).toEqual(payloads[0])
    expect(payloads[2].request_id).not.toBe(payloads[0].request_id)
  })

  it.each([
    { tech: 1, gaps: 14, missed: 0, expected: '技术异常 1 项', scope: '40 项', restricted: false },
    { tech: 0, gaps: 1, missed: 16, expected: '未复查 16 项', scope: '24 项', restricted: false },
    { tech: 1, gaps: 14, missed: 0, expected: '已完成 1/1 份', scope: '40 项', restricted: true },
  ])('复查回执区分规则范围、异常与资料不足 $expected', async ({ tech, gaps, missed, expected, scope, restricted }) => {
    const wrapper = mount(RunningQcWorkbenchSection, {
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: restricted, readonlyDepartmentMode: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('input[aria-label="选择运行病历 陈长住"]').setValue(true)
    await wrapper.get('[data-testid="running-qc-batch-recheck"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="running-qc-recheck-modal"]').text()).toContain('原定时任务')
    apiMocks.request.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: {
          status: 'completed', accepted_count: 1, completed_count: 1,
          evaluated_rule_count: 40 - missed, uncovered_rule_count: missed,
          data_gap_rule_count: gaps, technical_error_rule_count: tech,
          results: [{ technical_error_labels: tech ? ['术者查房'] : [], original_rule_count: 40 }],
          message: '复查成功',
        },
      },
    })
    await wrapper.get('[data-testid="running-qc-recheck-confirm"]').trigger('click')
    await flushPromises()
    const banner = wrapper.get('[data-testid="running-qc-recheck-banner"]')
    expect(banner.text()).toContain(expected)
    expect(banner.text()).toContain(scope)
    expect(banner.text()).not.toContain('复查成功')
    if (restricted) expect(banner.text()).not.toMatch(/技术异常|数据不足|术者查房/)
    else if (tech) expect(banner.text()).toContain('术者查房')
    expect(banner.text()).toContain('原定时任务 40 项')
    if (!restricted) {
      expect(banner.text()).toContain(`数据不足 ${gaps} 项`)
      expect(banner.classes()).toContain('running-qc-banner--warning')
    }
  })

  it.each([
    ['failed', 1, 0, '执行失败，完成 0/1'],
    ['partial_failed', 2, 1, '部分完成，完成 1/2'],
    ['completed', 1, 1, '已完成 1/1 份'],
    ['rejected', 0, 0, '未受理'],
  ])('复查按结构化回执展示 %s，兼容旧接口固定成功文案', async (status, accepted, completed, label) => {
    const wrapper = mount(RunningQcWorkbenchSection, {
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: false, readonlyDepartmentMode: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('input[aria-label="选择运行病历 陈长住"]').setValue(true)
    await wrapper.get('[data-testid="running-qc-batch-recheck"]').trigger('click')
    await flushPromises()
    apiMocks.request.mockResolvedValueOnce({
      status: 200,
      data: {
        success: true,
        data: {
          status,
          accepted_count: accepted,
          completed_count: completed,
          message: '手动运行病历质控执行完成',
        },
      },
    })
    await wrapper.get('[data-testid="running-qc-recheck-confirm"]').trigger('click')
    await flushPromises()
    const banner = wrapper.get('[data-testid="running-qc-recheck-banner"]')
    expect(banner.text()).toContain(label)
    expect(banner.text()).not.toContain('执行完成')
    await wrapper.get('[data-testid="running-qc-filter-reset"]').trigger('click')
    expect(wrapper.find('[data-testid="running-qc-recheck-banner"]').exists()).toBe(false)
  })

  it('RunningQcWorkbenchSection 不施加默认入院日期截断、可靠床号严格校验、并支持跨日追踪与批量手动复查拦截', async () => {
    const wrapper = mount(RunningQcWorkbenchSection, {
      attachTo: document.body,
      props: {
        sourceId: 'independent_cdm',
        confirmedResultsOnly: false,
        readonlyDepartmentMode: false,
      },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub, ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()

    // 1. 首次查询严禁携带默认 admission_start / admission_end 截断参数
    const recordsCall = apiMocks.request.mock.calls.find(
      ([cfg]) => (cfg as { url?: string }).url === '/api/v1/qc/running/records',
    )
    expect(recordsCall).toBeDefined()
    const queryParams = (recordsCall?.[0] as { params?: Record<string, unknown> })?.params ?? {}
    expect(queryParams).not.toHaveProperty('admission_start')
    expect(queryParams).not.toHaveProperty('admission_end')

    // 长期住院患者（49天）默认可见
    expect(wrapper.text()).toContain('陈长住')
    expect(wrapper.text()).toContain('住院 49 天')

    // 2. 床号仅 bed_reliable === true 时展示，否则展示“未同步”而不展示过期 bed_no
    const bedCells = wrapper.findAll('[data-testid="running-qc-bed-cell"]').map((el) => el.text())
    expect(bedCells[0]).toBe('12床')
    expect(bedCells[1]).toBe('未同步')
    expect(wrapper.text()).not.toContain('99-stale')

    // 3. 在院状态分层与试评隔离标签清晰呈现
    const rosterBadges = wrapper.findAll('[data-testid="running-qc-roster-badge"]').map((el) => el.text())
    expect(rosterBadges).toEqual(['权威在院', '推定试评', '已出院', '状态冲突'])

    // 4. 跨日整改追踪抽屉：展示连续天数、不重复扣分、历史超时保留及3日历次快照
    await wrapper.findAll('[data-testid="running-qc-open-tracking"]')[0]!.trigger('click')
    await flushPromises()
    const trackingDrawer = wrapper.get('[data-testid="running-qc-tracking-drawer"]')
    expect(trackingDrawer.text().replace(/\s+/g, ' ')).toContain('连续检出 3 个质控日 · 不重复扣分')
    // 仅已整改/已补写的超时问题展示“曾超时已补写”，未闭环的“当日新增”时限缺件绝不误标为已补写
    const timelinessBadges = trackingDrawer.findAll(
      '[data-testid="running-qc-historical-timeliness-badge"]',
    )
    expect(timelinessBadges).toHaveLength(1)
    expect(timelinessBadges[0]!.text()).toContain('曾超时已补写')
    const trackCards = trackingDrawer.findAll('[data-testid="running-qc-track-card"]')
    expect(trackCards[0]!.text()).toContain('当日新增')
    expect(trackCards[0]!.text()).not.toContain('曾超时已补写')
    expect(trackingDrawer.text()).toContain('暂无法复核（未自动视为已整改）')
    expect(trackingDrawer.findAll('[data-testid="running-qc-history-run"]')).toHaveLength(3)

    // 5. 批量手动复查自动拦截 OUT / CONFLICT 并仅提交合规的在院病历
    await wrapper.get('input[aria-label="选择运行病历 陈长住"]').setValue(true)
    await wrapper.get('input[aria-label="选择运行病历 赵已出院"]').setValue(true)
    await wrapper.get('input[aria-label="选择运行病历 周冲突"]').setValue(true)
    await wrapper.get('[data-testid="running-qc-batch-recheck"]').trigger('click')
    await flushPromises()

    const blockedNotice = wrapper.get('[data-testid="running-qc-recheck-blocked-notice"]')
    expect(blockedNotice.text()).toContain('赵已出院')
    expect(blockedNotice.text()).toContain('周冲突')
    expect(wrapper.get('[data-testid="running-qc-recheck-confirm"]').text()).toContain('确认复查 1 份')

    await wrapper.get('[data-testid="running-qc-recheck-confirm"]').trigger('click')
    await flushPromises()
    expect(apiMocks.request).toHaveBeenCalledWith(
      expect.objectContaining({
        method: 'POST',
        url: '/api/v1/qc/running/jobs/manual',
        data: expect.objectContaining({
          source_id: 'independent_cdm',
          record_refs: [{ institute_id: 'H1', patient_id: 'P-LONG', visit_id: 'V-LONG-45' }],
        }),
      }),
    )

    // 6. 单独点击已出院病历手动复查时完全拦截，确认按钮禁用
    await wrapper.findAll('[data-testid="running-qc-row-recheck"]')[2]!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="running-qc-recheck-confirm"]').attributes('disabled')).toBeDefined()
  })

  it('evaluateManualRecheckEligibility 精确区分可复查、试评与自动拦截（OUT/CONFLICT/LEAVING）', () => {
    const records = sampleRecords()
    const leavingRecord: RunningRecordItem = {
      ...records[0]!,
      visit_id: 'V-LEAVING',
      record_key: '["H1","P-L","V-LEAVING"]',
      roster_status: 'LEAVING',
    }
    const result = evaluateManualRecheckEligibility([...records, leavingRecord])
    expect(result.eligible.map((item) => item.visit_id)).toEqual(['V-LONG-45', 'V-HIGH-02'])
    expect(result.blocked.map((entry) => entry.item.visit_id)).toEqual([
      'V-OUT-03',
      'V-CONF-04',
      'V-LEAVING',
    ])
    expect(result.hasTrialCases).toBe(true)
  })

  it('QcRecordResultListView 在 running 模式下接入新工作台并 100% 复用结果详情与病历查看抽屉，final 模式零调用运行接口', async () => {
    const runningWrapper = mount(QcRecordResultListView, {
      attachTo: document.body,
      props: { carePhase: 'inpatient' },
      global: {
        stubs: {
          QCRecordResultComparisonDrawer: ResultDrawerStub,
          CurrentMedicalRecordDrawer: MedicalDrawerStub,
          QcRecordResultAnalysisPanel: true,
          QcRecordReviewPreview: true,
          AModal: ModalStub,
          Modal: ModalStub,
          ADrawer: DrawerStub,
          Drawer: DrawerStub,
        },
      },
    })
    mountedWrappers.push(runningWrapper)
    await flushPromises()

    expect(runningWrapper.find('[data-testid="running-qc-overview-strip"]').exists()).toBe(true)
    expect(runningWrapper.find('[data-testid="running-qc-workbench-section"]').exists()).toBe(true)

    // 点击「查看结果」打开复用的 QCRecordResultComparisonDrawer
    await runningWrapper.findAll('[data-testid="running-qc-open-result"]')[0]!.trigger('click')
    await flushPromises()
    const resultDrawer = runningWrapper.getComponent(ResultDrawerStub)
    expect(resultDrawer.props('open')).toBe(true)
    expect(resultDrawer.props('focus')).toMatchObject({
      instituteId: 'H1',
      patientId: 'P-LONG',
      visitId: 'V-LONG-45',
    })

    // 点击「查看病历」打开复用的 CurrentMedicalRecordDrawer
    await runningWrapper.findAll('[data-testid="running-qc-open-record"]')[0]!.trigger('click')
    await flushPromises()
    const medicalDrawer = runningWrapper.getComponent(MedicalDrawerStub)
    expect(medicalDrawer.props('record')).toMatchObject({
      instituteId: 'H1',
      patientId: 'P-LONG',
      visitId: 'V-LONG-45',
    })

    // 终末病历质控（discharged）完全不触发运行质控 API，DOM 保持原有终末视图
    apiMocks.request.mockClear()
    const finalWrapper = mount(QcRecordResultListView, {
      attachTo: document.body,
      props: { carePhase: 'discharged' },
      global: {
        stubs: {
          QCRecordResultComparisonDrawer: ResultDrawerStub,
          CurrentMedicalRecordDrawer: MedicalDrawerStub,
          QcRecordResultAnalysisPanel: true,
          QcRecordReviewPreview: true,
        },
      },
    })
    mountedWrappers.push(finalWrapper)
    await flushPromises()
    expect(finalWrapper.find('[data-testid="running-qc-overview-strip"]').exists()).toBe(false)
    expect(finalWrapper.find('[data-testid="running-qc-workbench-section"]').exists()).toBe(false)
    expect(apiMocks.request).not.toHaveBeenCalled()
  })

  it('doctor 角色可访问运行病历质控导航入口，且不扩大终末病历质控权限', async () => {
    const { default: router } = await import('@/router')
    const runningPerms = router.resolve('/workstation-v5/records/running').meta.permission as string[]
    const finalPerms = router.resolve('/workstation-v5/records/final').meta.permission as string[]
    expect(runningPerms).toContain('doctor')
    expect(finalPerms).not.toContain('doctor')

    const doctorNavKeys = filterVisibleNav(WORKSTATION_NAV, {
      isDemoFeedbackAccount: false,
      userRoles: ['doctor'],
      resolvePermission: (to) => router.resolve(to).meta.permission as string[] | undefined,
    }).flatMap((group) => group.items.map((item) => item.key))

    expect(doctorNavKeys).toContain('records-running')
    expect(doctorNavKeys).not.toContain('records-final')
  })

  it('running-qc-workbench.css 严格遵守 V7.1 Token 规范（零硬编码十六进制色值、零旧 --workstation-* 变量）', () => {
    const cssPath = path.resolve(
      process.cwd(),
      'src/views/workstation-v4/styles/running-qc-workbench.css',
    )
    const css = fs.readFileSync(cssPath, 'utf-8')
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/)
    expect(css).not.toContain('--workstation-')
    expect(css).toContain('var(--mq-')
  })

  it('P0-01 回归：整例失败、部分失败、资料待核与正常无问题严格分离，严禁以绿色无确定问题误导', async () => {
    apiMocks.request.mockImplementation(async (config: { url?: string }) => {
      const url = String(config.url || '')
      if (url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              ...sampleRecordsPage(),
              total: 4,
              items: [
                {
                  ...sampleRecords()[0]!,
                  record_key: '["H1","SIM016","SIM-V016"]',
                  patient_id: 'SIM016',
                  visit_id: 'SIM-V016',
                  patient_name: '模拟患者16',
                  qc_status: 'failed',
                  current_issue_count: 0,
                  new_issue_count: 0,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  unverifiable_issue_count: 0,
                  abnormal_count: 0,
                  has_material_gap: false,
                  is_clean_pass: false,
                },
                {
                  ...sampleRecords()[0]!,
                  record_key: '["H1","SIM015","SIM-V015"]',
                  patient_id: 'SIM015',
                  visit_id: 'SIM-V015',
                  patient_name: '模拟患者15',
                  qc_status: 'partial_failed',
                  current_issue_count: 1,
                  new_issue_count: 1,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  unverifiable_issue_count: 0,
                  abnormal_count: 0,
                  has_material_gap: false,
                  is_clean_pass: false,
                },
                {
                  ...sampleRecords()[0]!,
                  record_key: '["H1","SIM011","SIM-V011"]',
                  patient_id: 'SIM011',
                  visit_id: 'SIM-V011',
                  patient_name: '模拟患者11',
                  qc_status: 'completed',
                  current_issue_count: 0,
                  new_issue_count: 0,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  unverifiable_issue_count: 0,
                  abnormal_count: 1,
                  data_gap_count: 1,
                  has_material_gap: true,
                  is_clean_pass: false,
                },
                {
                  ...sampleRecords()[0]!,
                  record_key: '["H1","SIM009","SIM-V009"]',
                  patient_id: 'SIM009',
                  visit_id: 'SIM-V009',
                  patient_name: '模拟患者09',
                  qc_status: 'completed',
                  current_issue_count: 0,
                  new_issue_count: 0,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  unverifiable_issue_count: 0,
                  abnormal_count: 0,
                  data_gap_count: 0,
                  has_material_gap: false,
                  is_clean_pass: true,
                },
              ],
            },
          },
        }
      }
      if (url === '/api/v1/qc/running/rules-matrix') {
        return { status: 200, data: { success: true, data: { items: [] } } }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const wrapper = mount(RunningQcWorkbenchSection, {
      attachTo: document.body,
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub, ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()

    const rows = wrapper.findAll('[data-testid="running-qc-records-table"] tbody tr')
    expect(rows).toHaveLength(4)

    // SIM016 整例失败：显示“未完成，待重试”，绝无绿色“无确定问题”
    expect(rows[0]!.text()).toContain('未完成，待重试')
    expect(rows[0]!.text()).not.toContain('无确定问题')
    expect(rows[0]!.find('.running-qc-pill--success').exists()).toBe(false)

    // SIM015 部分失败：显示“部分完成”并保留“确定问题 1”
    expect(rows[1]!.text()).toContain('部分完成')
    expect(rows[1]!.text()).toContain('确定问题 1')
    expect(rows[1]!.find('.running-qc-pill--success').exists()).toBe(false)

    // SIM011 资料待核：显示“有资料待核”，绝无绿色“无确定问题”
    expect(rows[2]!.text()).toContain('有资料待核')
    expect(rows[2]!.text()).not.toContain('无确定问题')
    expect(rows[2]!.find('.running-qc-pill--success').exists()).toBe(false)

    // SIM009 完整执行且无问题：正常显示绿色“无确定问题”
    expect(rows[3]!.text()).toContain('无确定问题')
    expect(rows[3]!.find('.running-qc-pill--success').exists()).toBe(true)
  })

  it('P1-04 回归：历史质控日打开整改追踪透传 qc_date，分区展示当日状态与后续变化', async () => {
    const trackingCalls: Array<Record<string, unknown>> = []
    apiMocks.request.mockImplementation(async (config: { url?: string; params?: Record<string, unknown> }) => {
      const url = String(config.url || '')
      if (url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              ...sampleRecordsPage(),
              qc_date: '2026-12-26',
              available_dates: ['2026-12-30', '2026-12-26'],
            },
          },
        }
      }
      if (url.includes('/tracking')) {
        trackingCalls.push(config.params || {})
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'P-LONG', visit_id: 'V-LONG-45' },
              roster_status: 'VERIFIED',
              is_trial: false,
              selected_qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              snapshot_available: true,
              summary: { current_open: 0, new_count: 0, persisting_count: 0, rectified_count: 0, unverifiable_count: 0 },
              tracks: [],
              subsequent_tracks: [
                {
                  track_id: 'tr-sub-1',
                  rule_id: 'LX0609-03-01-05',
                  rule_name: '会诊意见的具体处置',
                  issue_summary: '处置栏仅记录遵嘱执行',
                  status: 'persisting',
                  first_seen_date: '2026-12-27',
                  last_checked_date: '2026-12-30',
                  consecutive_days: 4,
                  change_type: 'newly_discovered_after',
                  change_label: '2026-12-27 首次发现（晚于所选日 2026-12-26）',
                },
              ],
              history_runs: [],
            },
          },
        }
      }
      if (url === '/api/v1/qc/running/rules-matrix') {
        return { status: 200, data: { success: true, data: { items: [] } } }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const wrapper = mount(RunningQcWorkbenchSection, {
      attachTo: document.body,
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub, ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()

    await wrapper.findAll('[data-testid="running-qc-open-tracking"]')[0]!.trigger('click')
    await flushPromises()

    expect(trackingCalls).toHaveLength(1)
    expect(trackingCalls[0]).toMatchObject({ qc_date: '2026-12-26' })
    expect(wrapper.find('[data-testid="running-qc-tracking-historical-banner"]').exists()).toBe(true)
    const asOfSection = wrapper.get('[data-testid="running-qc-tracking-asof-section"]')
    expect(asOfSection.text()).toContain('截至所选质控日（2026-12-26）状态')
    expect(asOfSection.findAll('[data-testid="running-qc-track-card"]')).toHaveLength(0)

    const subsequentSection = wrapper.get('[data-testid="running-qc-tracking-subsequent-section"]')
    expect(subsequentSection.text()).toContain('2026-12-26 之后的后续变化')
    expect(subsequentSection.text()).toContain('LX0609-03-01-05')
    expect(subsequentSection.text()).toContain('2026-12-27 首次发现')
  })

  it('P1-05 回归：勾选病历后切换任务记录或统计分析再返回，页头、表格与批量按钮选择状态完全清空一致', async () => {
    const wrapper = mount(QcRecordResultListView, {
      attachTo: document.body,
      props: { carePhase: 'inpatient' },
      global: {
        stubs: {
          QCRecordResultComparisonDrawer: ResultDrawerStub,
          CurrentMedicalRecordDrawer: MedicalDrawerStub,
          QcRecordResultAnalysisPanel: true,
          QcRecordReviewPreview: true,
          RunningQcAnalyticsTab: defineComponent({ name: 'RunningQcAnalyticsTabStub', template: '<div data-testid="analytics-stub" />' }),
          RunningQcTaskRecordsTab: defineComponent({ name: 'RunningQcTaskRecordsTabStub', template: '<div data-testid="tasks-stub" />' }),
          AModal: ModalStub,
          Modal: ModalStub,
          ADrawer: DrawerStub,
          Drawer: DrawerStub,
        },
      },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()

    // 勾选 1 份病历：页头“质控所选 1”与表格“批量手动复查 (1)”完全同步
    const checkbox = wrapper.get('input[aria-label="选择运行病历 陈长住"]')
    await checkbox.setValue(true)
    await flushPromises()

    const headerBtn = wrapper.get('[data-testid="run-selected-qc-trigger"]')
    const batchBtn = wrapper.get('[data-testid="running-qc-batch-recheck"]')
    expect(headerBtn.text()).toContain('质控所选 1')
    expect(headerBtn.attributes('disabled')).toBeUndefined()
    expect(batchBtn.text()).toContain('批量手动复查 (1)')
    expect(batchBtn.attributes('disabled')).toBeUndefined()

    // 点击页头“质控所选 1”应打开统一复查确认窗，展示完整名单
    await headerBtn.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="running-qc-recheck-eligible-list"]').text()).toContain('陈长住')

    // 切到“任务记录”再返回“质控结果”：页头、表格勾选、批量按钮全部清零一致
    await wrapper.get('[data-testid="running-qc-tab-tasks"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="running-qc-tab-results"]').trigger('click')
    await flushPromises()

    const headerBtnAfter = wrapper.get('[data-testid="run-selected-qc-trigger"]')
    const batchBtnAfter = wrapper.get('[data-testid="running-qc-batch-recheck"]')
    expect(headerBtnAfter.text().trim()).toBe('质控所选')
    expect(headerBtnAfter.attributes('disabled')).toBeDefined()
    expect(batchBtnAfter.attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('tbody tr input[type="checkbox"]:checked')).toHaveLength(0)

    // 再次勾选后切“统计分析”再返回，同样清空不残留
    await wrapper.get('input[aria-label="选择运行病历 陈长住"]').setValue(true)
    await flushPromises()
    expect(wrapper.get('[data-testid="run-selected-qc-trigger"]').text()).toContain('质控所选 1')
    await wrapper.get('[data-testid="running-qc-tab-analytics"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="running-qc-tab-results"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="run-selected-qc-trigger"]').text().trim()).toBe('质控所选')
    expect(wrapper.get('[data-testid="run-selected-qc-trigger"]').attributes('disabled')).toBeDefined()
  })

  it('P0-03 R2 回归：同日手动复查最新状态独立展示，不改动概览及行内冻结统计口径', async () => {
    const overviewWithRecheck = {
      ...sampleOverview(),
      counts: {
        ...sampleOverview().counts,
        confirmed_issue_cases: 7,
        rectified_issues: 2,
      },
      latest_recheck_summary: {
        updated_cases: 1,
        rectified_cases: 1,
        resolved_to_zero_cases: 1,
        latest_recheck_at: '2026-12-30T23:50:00+08:00',
      },
    }
    const stripWrapper = mount(RunningQcOverviewStrip, {
      attachTo: document.body,
      props: { overview: overviewWithRecheck, loading: false, confirmedResultsOnly: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(stripWrapper)
    await flushPromises()

    expect(stripWrapper.get('[data-testid="running-qc-metric-rectified_issues"]').text()).toContain('2')
    expect(stripWrapper.get('[data-testid="running-qc-metric-confirmed_cases"]').text()).toContain('7')
    const recheckNote = stripWrapper.get('[data-testid="running-qc-recheck-summary-note"]')
    expect(recheckNote.text()).toContain('当日冻结统计保持不变')
    expect(recheckNote.text()).toContain('1 份')

    apiMocks.request.mockImplementation(async (config: { url?: string }) => {
      const url = String(config.url || '')
      if (url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              ...sampleRecordsPage(),
              items: [
                {
                  ...sampleRecords()[0]!,
                  current_issue_count: 1,
                  rectified_issue_count: 0,
                  latest_recheck_status: {
                    has_update: true,
                    qc_date: '2026-12-30',
                    rechecked_at: '2026-12-30T23:50:00+08:00',
                    job_id: 'manual-running-1',
                    current_issue_count: 0,
                    new_issue_count: 0,
                    persisting_issue_count: 0,
                    rectified_issue_count: 1,
                    unverifiable_issue_count: 0,
                    status_label: '手动复查已整改（当前无未闭环）',
                  },
                },
              ],
            },
          },
        }
      }
      if (url === '/api/v1/qc/running/rules-matrix') {
        return { status: 200, data: { success: true, data: { items: [] } } }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const wbWrapper = mount(RunningQcWorkbenchSection, {
      attachTo: document.body,
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub, ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(wbWrapper)
    await flushPromises()

    const firstRow = wbWrapper.findAll('tbody tr')[0]!
    expect(firstRow.get('[data-testid="running-qc-defect-status"]').text()).toContain('确定问题 1')
    expect(firstRow.get('[data-testid="running-qc-latest-recheck-badge"]').text()).toContain(
      '手动复查已整改（当前无未闭环）',
    )
  })

  it('P1-04 R2 回归：历史质控日点击查看结果与查看病历严格走当日快照接口，不静默回退最新结果或当前病历', async () => {
    const requestedUrls: string[] = []
    apiMocks.request.mockImplementation(async (config: { url?: string; params?: Record<string, unknown> }) => {
      const url = String(config.url || '')
      requestedUrls.push(url)
      if (url === '/api/v1/qc/running/overview') {
        return { status: 200, data: { success: true, data: { ...sampleOverview(), qc_date: '2026-12-26' } } }
      }
      if (url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              ...sampleRecordsPage(),
              qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              available_dates: ['2026-12-30', '2026-12-26'],
              items: [
                {
                  ...sampleRecords()[0]!,
                  patient_id: 'SIM001',
                  visit_id: 'SIM-V001',
                  patient_name: '模拟患者01',
                  qc_date: '2026-12-26',
                  latest_job_id: 'sim-batch-2026-12-26',
                  current_issue_count: 0,
                  new_issue_count: 0,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  is_clean_pass: true,
                  has_material_gap: false,
                },
              ],
            },
          },
        }
      }
      if (url.includes('/snapshot-result')) {
        expect(config.params?.qc_date).toBe('2026-12-26')
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'SIM001', visit_id: 'SIM-V001' },
              qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              snapshot_available: true,
              snapshot_mode: 'frozen_daily_snapshot',
              snapshot_notice: null,
              has_document_snapshot: false,
              document_snapshot_notice: '所选质控日（2026-12-26）未保存当日病历原文快照，当日病历快照不可回看。',
              job_id: 'sim-batch-2026-12-26',
              record_ref: null,
              evaluation_cutoff: '2026-12-26T00:00:00+08:00',
              completed_at: '2026-12-26T02:00:00+08:00',
              qc_execution_status: 'completed',
              read_only: true,
              summary: {
                current_issue_count: 0,
                new_issue_count: 0,
                persisting_issue_count: 0,
                rectified_issue_count: 0,
                unverifiable_issue_count: 0,
              },
              items: [
                {
                  rule_id: 'LX0609-03-01-05',
                  rule_name: '会诊意见的具体处置',
                  source_document: '请会诊执行记录',
                  status: 'compliant',
                  business_status_code: 'S01',
                },
              ],
              result_payload: null,
            },
          },
        }
      }
      if (url === '/api/v1/qc/running/rules-matrix') {
        return { status: 200, data: { success: true, data: { items: [] } } }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const wrapper = mount(QcRecordResultListView, {
      attachTo: document.body,
      props: { carePhase: 'inpatient' },
      global: {
        stubs: {
          QCRecordResultComparisonDrawer: ResultDrawerStub,
          CurrentMedicalRecordDrawer: MedicalDrawerStub,
          QcRecordResultAnalysisPanel: true,
          QcRecordReviewPreview: true,
          RunningQcAnalyticsTab: true,
          RunningQcTaskRecordsTab: true,
          AModal: ModalStub,
          Modal: ModalStub,
          ADrawer: DrawerStub,
          Drawer: DrawerStub,
        },
      },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()

    // 1. 历史日点击“查看结果”：打开当日快照抽屉（0 项问题），未触发 latest-result 或结果对照抽屉
    await wrapper.get('[data-testid="running-qc-open-result"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="running-qc-historical-result-ready"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="running-qc-historical-result-ready"]').text()).toContain('2026-12-26')
    expect(wrapper.get('[data-testid="running-qc-historical-result-ready"]').text()).toContain('符合要求')
    expect(wrapper.get('[data-testid="result-drawer-stub"]').attributes('data-open')).toBe('false')
    expect(requestedUrls.some((u) => u.includes('latest-result'))).toBe(false)

    // 2. 历史日点击“查看病历”：明确提示当日快照不可回看，未自动打开当前病历抽屉
    await wrapper.get('[data-testid="running-qc-open-record"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="running-qc-historical-record-unavailable"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="running-qc-historical-record-unavailable"]').text()).toContain(
      '当日快照不可回看',
    )
    expect(wrapper.get('[data-testid="medical-drawer-stub"]').attributes('data-visit-id')).toBe('')

    // 3. 只有用户显式点击“查看当前最新病历”独立入口后，才打开当前病历抽屉
    await wrapper.get('[data-testid="running-qc-open-current-record-explicit"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="medical-drawer-stub"]').attributes('data-visit-id')).toBe('SIM-V001')
  })

  it('R3-T09 回归：定时重试失败独立展示警示横幅，绝不覆盖当日有效正式批次状态', async () => {
    const overviewWithFailedRetry: RunningQcOverview = {
      ...sampleOverview(),
      qc_date: '2026-12-30',
      task_status: 'partial_failed',
      has_official_daily_batch: true,
      has_failed_scheduled_retry: true,
      latest_scheduled_attempt: {
        run_id: 'run-retry-failed-1',
        job_id: 'job-retry-failed-1',
        qc_date: '2026-12-30',
        task_status: 'failed',
        attempted_at: '2026-12-30T03:30:00+08:00',
        is_official_batch: false,
        overrode_official_batch: false,
        error_summary: 'CDM 数据库连接超时',
      },
    }

    const fullWrapper = mount(RunningQcOverviewStrip, {
      attachTo: document.body,
      props: {
        overview: overviewWithFailedRetry,
        confirmedResultsOnly: false,
      },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(fullWrapper)
    await flushPromises()

    // 顶层正式批次状态仍为原有效正式批次（部分异常完成），不被后续失败重试覆盖成执行异常
    expect(fullWrapper.get('[data-testid="running-qc-task-status"]').text()).toContain('部分异常完成')
    expect(fullWrapper.get('[data-testid="running-qc-task-status"]').text()).not.toContain('执行异常')

    const retryBanner = fullWrapper.get('[data-testid="running-qc-failed-retry-banner"]')
    expect(retryBanner.text()).toContain('最新定时重试失败 · 仍展示当日有效正式批次')
    expect(retryBanner.text()).toContain('CDM 数据库连接超时')

    // 受限医生视角不泄露工程异常详情，但同样清晰提示仍展示当日有效正式批次
    const restrictedWrapper = mount(RunningQcOverviewStrip, {
      attachTo: document.body,
      props: {
        overview: overviewWithFailedRetry,
        confirmedResultsOnly: true,
      },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(restrictedWrapper)
    await flushPromises()

    const restrictedRetryBanner = restrictedWrapper.get('[data-testid="running-qc-failed-retry-banner"]')
    expect(restrictedRetryBanner.text()).toContain('最新定时重试失败 · 仍展示当日有效正式批次')
    expect(restrictedRetryBanner.text()).not.toContain('CDM 数据库连接超时')
  })

  it('R3-T08/T03 回归：失败复查与有效复查严格分离，严禁误报已完成或已闭环，且保留前次有效复查', async () => {
    const overviewFailedRecheck: RunningQcOverview = {
      ...sampleOverview(),
      qc_date: '2026-12-30',
      latest_recheck_summary: {
        completed_cases: 0,
        updated_cases: 0,
        failed_cases: 1,
        rectified_cases: 0,
        resolved_to_zero_cases: 0,
        latest_attempt_status: 'failed',
        latest_attempt_at: '2026-12-30T15:10:00+08:00',
        latest_valid_recheck_at: null,
        latest_recheck_at: null,
      },
    }

    const stripWrapper = mount(RunningQcOverviewStrip, {
      attachTo: document.body,
      props: { overview: overviewFailedRecheck, confirmedResultsOnly: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub } },
    })
    mountedWrappers.push(stripWrapper)
    await flushPromises()

    const recheckNote = stripWrapper.get('[data-testid="running-qc-recheck-summary-note"]')
    expect(recheckNote.text()).toContain('最近手动复查失败')
    expect(recheckNote.text()).toContain('未计入已完成复查')
    expect(recheckNote.text()).not.toContain('已完成手动补充复查')

    apiMocks.request.mockImplementation(async (config: { url?: string }) => {
      const url = String(config.url || '')
      if (url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              ...sampleRecordsPage(),
              total: 2,
              items: [
                {
                  ...sampleRecords()[0]!,
                  record_key: '["H1","SIM013","SIM-V013"]',
                  patient_id: 'SIM013',
                  visit_id: 'SIM-V013',
                  patient_name: '模拟患者13',
                  qc_status: 'completed',
                  current_issue_count: 2,
                  new_issue_count: 2,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  latest_recheck_attempt: {
                    status: 'failed',
                    attempted_at: '2026-12-30T15:10:00+08:00',
                    job_id: 'manual-failed-013',
                    completed_count: 0,
                    error_reason: '模型调用超时',
                    status_label: '最近手动复查失败',
                  },
                  latest_valid_recheck: null,
                  latest_recheck_status: {
                    has_update: false,
                    status: 'failed',
                    attempted_at: '2026-12-30T15:10:00+08:00',
                    rechecked_at: null,
                    job_id: 'manual-failed-013',
                    completed_count: 0,
                    error_reason: '模型调用超时',
                    status_label: '最近手动复查失败',
                  },
                },
                {
                  ...sampleRecords()[0]!,
                  record_key: '["H1","SIM003","SIM-V003"]',
                  patient_id: 'SIM003',
                  visit_id: 'SIM-V003',
                  patient_name: '模拟患者03',
                  qc_status: 'completed',
                  current_issue_count: 3,
                  new_issue_count: 3,
                  persisting_issue_count: 0,
                  rectified_issue_count: 0,
                  latest_valid_recheck: {
                    has_update: true,
                    status: 'completed',
                    qc_date: '2026-12-30',
                    rechecked_at: '2026-12-30T10:20:00+08:00',
                    job_id: 'manual-ok-morning',
                    technical_error_rule_count: 1,
                    uncovered_rule_count: 16,
                    current_issue_count: 1,
                    new_issue_count: 0,
                    persisting_issue_count: 1,
                    rectified_issue_count: 2,
                    unverifiable_issue_count: 0,
                    status_label: '手动复查已整改（剩 1 项）',
                  },
                  latest_recheck_attempt: {
                    status: 'failed',
                    attempted_at: '2026-12-30T16:40:00+08:00',
                    job_id: 'manual-failed-afternoon',
                    completed_count: 0,
                    error_reason: '接口超时',
                    status_label: '最近手动复查失败',
                  },
                },
              ],
            },
          },
        }
      }
      if (url === '/api/v1/qc/running/rules-matrix') {
        return { status: 200, data: { success: true, data: { items: [] } } }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const wbWrapper = mount(RunningQcWorkbenchSection, {
      attachTo: document.body,
      props: { sourceId: 'independent_cdm', confirmedResultsOnly: false },
      global: { stubs: { AModal: ModalStub, Modal: ModalStub, ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(wbWrapper)
    await flushPromises()

    const rows = wbWrapper.findAll('tbody tr')
    expect(rows).toHaveLength(2)

    // T08 仅失败复查：仅显示警示徽标“最近手动复查失败”，严禁显示“已复核/已整改/已闭环”
    const failedRow = rows[0]!
    expect(failedRow.get('[data-testid="running-qc-recheck-attempt-failed-badge"]').text()).toBe(
      '最近手动复查失败',
    )
    expect(failedRow.find('[data-testid="running-qc-latest-recheck-badge"]').exists()).toBe(false)
    expect(failedRow.text()).not.toContain('已复核')
    expect(failedRow.text()).not.toContain('已整改')
    expect(failedRow.text()).not.toContain('已闭环')

    // T03 上午有效复查 + 下午失败复查：两者独立展示，前次有效复查不被覆盖
    const preservedRow = rows[1]!
    expect(preservedRow.text()).toContain('技术异常 1 项')
    expect(preservedRow.text()).toContain('未复查 16 项')
    expect(preservedRow.get('[data-testid="running-qc-latest-recheck-badge"]').text()).toContain(
      '手动复查已整改（剩 1 项）',
    )
    expect(preservedRow.get('[data-testid="running-qc-recheck-attempt-failed-badge"]').text()).toBe(
      '最近手动复查失败',
    )
  })

  it('R3-T12/T20/T11 回归：真实历史病历原文快照按权威 qc_date 加载（含 frozen_daily_snapshot），零 source_view=current，422/503 如实报错', async () => {
    const requestLog: Array<{ url: string; params?: Record<string, unknown> }> = []
    apiMocks.request.mockImplementation(async (config: { url?: string; params?: Record<string, unknown> }) => {
      const url = String(config.url || '')
      requestLog.push({ url, params: config.params })
      if (url === '/api/v1/qc/running/overview') {
        return { status: 200, data: { success: true, data: { ...sampleOverview(), qc_date: '2026-12-26' } } }
      }
      if (url === '/api/v1/qc/running/records') {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              ...sampleRecordsPage(),
              qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              available_dates: ['2026-12-30', '2026-12-26'],
              items: [
                {
                  ...sampleRecords()[0]!,
                  patient_id: 'SIM020',
                  visit_id: 'SIM-V020',
                  patient_name: '模拟患者20',
                  qc_date: '2026-12-26',
                  // 故意填入最新日批次号，验证前端历史回看绝不盲传可能错配的 job_id
                  latest_job_id: 'sim-batch-2026-12-30',
                },
              ],
            },
          },
        }
      }
      if (url.includes('/snapshot-result')) {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'SIM020', visit_id: 'SIM-V020' },
              qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              snapshot_available: true,
              snapshot_mode: 'frozen_daily_snapshot',
              has_document_snapshot: true,
              document_snapshot_captured_at: '2026-12-26T00:05:00+08:00',
              job_id: 'sim-batch-2026-12-26',
              evaluation_cutoff: '2026-12-26T00:00:00+08:00',
              completed_at: '2026-12-26T02:00:00+08:00',
              read_only: true,
              summary: {
                current_issue_count: 1,
                new_issue_count: 1,
                persisting_issue_count: 0,
                rectified_issue_count: 0,
                unverifiable_issue_count: 0,
              },
              items: [
                {
                  rule_id: 'LX0609-01-01-01',
                  rule_name: '24小时入院记录',
                  status: 'non_compliant',
                  business_status_code: 'S02',
                  summary_text: '入院记录主诉时间缺失',
                },
              ],
              result_payload: null,
            },
          },
        }
      }
      if (url.includes('/snapshot-documents')) {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'SIM020', visit_id: 'SIM-V020' },
              qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              job_id: 'sim-batch-2026-12-26',
              evaluation_cutoff: '2026-12-26T00:00:00+08:00',
              captured_at: '2026-12-26T00:05:00+08:00',
              snapshot_available: true,
              source_view: 'historical_snapshot',
              read_only: true,
              documents: [
                {
                  document_id: 'doc-adm-1226',
                  title: '入院记录',
                  document_type: 'admission_record',
                  record_time: '2026-12-25T14:20:00+08:00',
                  content: '主诉：反复胸闷气促3天（12月26日冻结历史原文）。',
                },
                {
                  document_id: 'doc-course-1226',
                  title: '首次病程记录',
                  document_type: 'first_course',
                  record_time: '2026-12-25T18:10:00+08:00',
                  content: '病例特点：老年男性，拟诊冠心病。',
                },
              ],
            },
          },
        }
      }
      if (url === '/api/v1/qc/running/rules-matrix') {
        return { status: 200, data: { success: true, data: { items: [] } } }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const wrapper = mount(QcRecordResultListView, {
      attachTo: document.body,
      props: { carePhase: 'inpatient' },
      global: {
        stubs: {
          QCRecordResultComparisonDrawer: ResultDrawerStub,
          CurrentMedicalRecordDrawer: MedicalDrawerStub,
          QcRecordResultAnalysisPanel: true,
          QcRecordReviewPreview: true,
          RunningQcAnalyticsTab: true,
          RunningQcTaskRecordsTab: true,
          AModal: ModalStub,
          Modal: ModalStub,
          ADrawer: DrawerStub,
          Drawer: DrawerStub,
        },
      },
    })
    mountedWrappers.push(wrapper)
    await flushPromises()

    await wrapper.get('[data-testid="running-qc-open-record"]').trigger('click')
    await flushPromises()

    // 验证仅传权威 qc_date，不盲传错配 job_id，且零 latest-result / source_view=current
    const snapResultReq = requestLog.find((item) => item.url.includes('/snapshot-result'))
    const snapDocsReq = requestLog.find((item) => item.url.includes('/snapshot-documents'))
    expect(snapResultReq?.params?.qc_date).toBe('2026-12-26')
    expect(snapResultReq?.params?.job_id).toBeUndefined()
    expect(snapDocsReq?.params?.qc_date).toBe('2026-12-26')
    expect(snapDocsReq?.params?.job_id).toBeUndefined()
    expect(requestLog.some((item) => item.url.includes('latest-result'))).toBe(false)
    expect(requestLog.some((item) => item.params?.source_view === 'current')).toBe(false)

    // 验证真实历史冻结原文渲染且未打开当前病历抽屉
    expect(wrapper.find('[data-testid="running-qc-historical-record-ready"]').exists()).toBe(true)
    const docCards = wrapper.findAll('[data-testid="running-qc-historical-document-card"]')
    expect(docCards).toHaveLength(2)
    expect(docCards[0]!.text()).toContain('入院记录')
    expect(docCards[0]!.text()).toContain('12月26日冻结历史原文')
    expect(docCards[1]!.text()).toContain('首次病程记录')
    expect(wrapper.get('[data-testid="medical-drawer-stub"]').attributes('data-visit-id')).toBe('')

    // T11 / 503 异常处理：服务端返回 422 批次错配或 503 读取异常时如实提示错误，不伪装成无快照
    apiMocks.request.mockRejectedValueOnce({
      response: { status: 422, data: { detail: '传入批次号与 2026-12-26 正式冻结批次不匹配' } },
    })
    const errDrawer = mount(RunningQcHistoricalSnapshotDrawer, {
      attachTo: document.body,
      props: {
        open: true,
        mode: 'result',
        record: sampleRecords()[0]!,
        qcDate: '2026-12-26',
        sourceId: 'independent_cdm',
      },
      global: { stubs: { ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(errDrawer)
    await flushPromises()
    expect(errDrawer.get('[data-testid="running-qc-historical-snapshot-error"]').text()).toContain(
      '传入批次号与 2026-12-26 正式冻结批次不匹配',
    )
    expect(errDrawer.find('[data-testid="running-qc-historical-result-unavailable"]').exists()).toBe(false)
  })

  it('R3-T13 回归：受限医生打开历史快照无可见 S02 问题时展示服务端 visibility_notice，绝不推定全部符合要求', async () => {
    authState.user = {
      id: 'u-doctor',
      email: 'doctor@hospital.local',
      is_demo_account: false,
      roles: ['doctor'],
      department: '心血管内科',
    }
    apiMocks.request.mockImplementation(async (config: { url?: string }) => {
      const url = String(config.url || '')
      if (url.includes('/snapshot-result')) {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'P-LONG', visit_id: 'V-LONG-45' },
              qc_date: '2026-12-26',
              latest_qc_date: '2026-12-30',
              is_historical_view: true,
              snapshot_available: true,
              snapshot_mode: 'frozen_daily_snapshot',
              visibility_notice: '当前视角仅展示已确认问题（S02），无可见项不代表全部合规。',
              has_document_snapshot: true,
              job_id: 'sim-batch-2026-12-26',
              evaluation_cutoff: '2026-12-26T00:00:00+08:00',
              completed_at: '2026-12-26T02:00:00+08:00',
              read_only: true,
              summary: {
                current_issue_count: 0,
                new_issue_count: 0,
                persisting_issue_count: 0,
                rectified_issue_count: 0,
                unverifiable_issue_count: 0,
              },
              items: [],
              result_payload: null,
            },
          },
        }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    const drawerWrapper = mount(RunningQcHistoricalSnapshotDrawer, {
      attachTo: document.body,
      props: {
        open: true,
        mode: 'result',
        record: sampleRecords()[0]!,
        qcDate: '2026-12-26',
        sourceId: 'independent_cdm',
        confirmedResultsOnly: true,
      },
      global: { stubs: { ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(drawerWrapper)
    await flushPromises()

    const notice = drawerWrapper.get('[data-testid="running-qc-historical-visibility-notice"]')
    expect(notice.text()).toContain('当前视角仅展示已确认问题（S02），无可见项不代表全部合规。')
    expect(drawerWrapper.findAll('[data-testid="running-qc-historical-rule-item"]')).toHaveLength(0)
    expect(drawerWrapper.text()).not.toContain('全部符合要求')
    expect(drawerWrapper.find('[data-testid="running-qc-switch-to-historical-record"]').exists()).toBe(true)
  })

  it('R4 回归：完整结果损坏降级至 071 时展示明确降级提示；失败病例已保存原文时可直接回看历史原文快照', async () => {
    apiMocks.request.mockImplementation(async (config: { url?: string }) => {
      const url = String(config.url || '')
      if (url.includes('/records/V-LONG-45/snapshot-result')) {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'P-LONG', visit_id: 'V-LONG-45' },
              qc_date: '2026-12-30',
              latest_qc_date: '2026-12-30',
              is_historical_view: false,
              snapshot_available: true,
              snapshot_mode: 'frozen_daily_snapshot',
              result_degraded: true,
              degraded_reason: 'canonical_result_envelope_invalid',
              snapshot_notice:
                '所选质控日（2026-12-30 · 批次 sim-batch-2026-12-30）完整批次结果快照读取异常（canonical_result_envelope_invalid），已降级展示当日 071 冻结日报事实。',
              has_document_snapshot: true,
              job_id: 'sim-batch-2026-12-30',
              evaluation_cutoff: '2026-12-30T00:00:00+08:00',
              completed_at: '2026-12-30T02:00:00+08:00',
              read_only: true,
              summary: {
                current_issue_count: 1,
                new_issue_count: 1,
                persisting_issue_count: 0,
                rectified_issue_count: 0,
                unverifiable_issue_count: 0,
              },
              items: [
                {
                  rule_id: 'LX0609-03-01-05',
                  rule_name: '会诊意见的具体处置',
                  status: 'non_compliant',
                  business_status_code: 'S02',
                  summary_text: '071 冻结日报缺陷事实',
                },
              ],
              result_payload: null,
            },
          },
        }
      }
      if (url.includes('/records/SIM-V016/snapshot-result')) {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'SIM016', visit_id: 'SIM-V016' },
              qc_date: '2026-12-30',
              latest_qc_date: '2026-12-30',
              is_historical_view: false,
              snapshot_available: false,
              snapshot_mode: 'unavailable',
              snapshot_notice:
                '该病历在所选质控日（2026-12-30）未完成质控执行，当日结果快照不可回看，已禁止展示其他日期或最新结果。',
              has_document_snapshot: true,
              document_snapshot_notice: null,
              job_id: 'sim-batch-2026-12-30',
              evaluation_cutoff: '2026-12-30T00:00:00+08:00',
              qc_execution_status: 'failed',
              read_only: true,
              summary: {
                current_issue_count: 0,
                new_issue_count: 0,
                persisting_issue_count: 0,
                rectified_issue_count: 0,
                unverifiable_issue_count: 0,
              },
              items: [],
              result_payload: null,
            },
          },
        }
      }
      if (url.includes('/records/SIM-V016/snapshot-documents')) {
        return {
          status: 200,
          data: {
            success: true,
            data: {
              case_ref: { institute_id: 'H1', patient_id: 'SIM016', visit_id: 'SIM-V016' },
              qc_date: '2026-12-30',
              is_historical_view: false,
              snapshot_available: true,
              source_view: 'historical_snapshot',
              read_only: true,
              documents: [
                {
                  document_id: 'SIM-V016-snapshot-body',
                  title: '当日冻结病历快照',
                  document_type: 'frozen_material_snapshot',
                  content: 'SIM016 失败病例已保存的冻结病历原文',
                },
              ],
            },
          },
        }
      }
      return { status: 404, data: { success: false, message: 'Not Found' } }
    })

    // 1. 损坏结果降级至 071 时展示明确降级提示横幅
    const degradedDrawer = mount(RunningQcHistoricalSnapshotDrawer, {
      attachTo: document.body,
      props: {
        open: true,
        mode: 'result',
        record: sampleRecords()[0]!,
        qcDate: '2026-12-30',
        sourceId: 'independent_cdm',
      },
      global: { stubs: { ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(degradedDrawer)
    await flushPromises()

    const degradedBanner = degradedDrawer.get('[data-testid="running-qc-historical-degraded-notice"]')
    expect(degradedBanner.text()).toContain('已降级展示冻结日报事实')
    expect(degradedBanner.text()).toContain('canonical_result_envelope_invalid')

    // 2. 失败病例 SIM016 在结果视图中显式提供回看当日病历原文快照入口，在病历视图中直接渲染已保存原文
    const failedRec = {
      ...sampleRecords()[0]!,
      patient_id: 'SIM016',
      visit_id: 'SIM-V016',
      patient_name: '模拟失败患者16',
      qc_status: 'failed',
    }
    const failedResultDrawer = mount(RunningQcHistoricalSnapshotDrawer, {
      attachTo: document.body,
      props: {
        open: true,
        mode: 'result',
        record: failedRec,
        qcDate: '2026-12-30',
        sourceId: 'independent_cdm',
      },
      global: { stubs: { ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(failedResultDrawer)
    await flushPromises()
    expect(failedResultDrawer.find('[data-testid="running-qc-historical-result-unavailable"]').exists()).toBe(true)
    expect(failedResultDrawer.find('[data-testid="running-qc-switch-to-historical-record"]').exists()).toBe(true)

    const failedRecordDrawer = mount(RunningQcHistoricalSnapshotDrawer, {
      attachTo: document.body,
      props: {
        open: true,
        mode: 'record',
        record: failedRec,
        qcDate: '2026-12-30',
        sourceId: 'independent_cdm',
      },
      global: { stubs: { ADrawer: DrawerStub, Drawer: DrawerStub } },
    })
    mountedWrappers.push(failedRecordDrawer)
    await flushPromises()
    expect(failedRecordDrawer.get('[data-testid="running-qc-historical-document-content"]').text()).toContain(
      'SIM016 失败病例已保存的冻结病历原文',
    )
  })

  it('独立在院数据源不可用或无午夜封存快照时展示红色告警横幅并以占位符替代虚假零值', () => {
    const unavailableOverview: RunningQcOverview = {
      ...sampleOverview(),
      qc_date: '2026-12-31',
      latest_qc_time: null,
      evaluation_cutoff: '2026-12-31T00:00:00+08:00',
      data_cutoff_time: null,
      task_status: 'source_unavailable',
      trigger_mode: 'scheduled',
      source_unavailable: true,
      inpatient_source_status: 'no_frozen_snapshot',
      source_error_code: 'inpatient_roster_no_frozen_snapshot',
      source_error_message: '指定午夜截面（2026-12-31T00:00:00+08:00）尚无已封存在院底册快照，不能按零患者处理',
      data_warnings: [],
      counts: {
        enrolled_cases: 0,
        confirmed_issue_cases: 0,
        new_issues: 0,
        persisting_issues: 0,
        rectified_issues: 0,
        unverifiable_issues: 0,
        uncompleted_or_abnormal: 0,
      },
      schedule: null,
    }

    const wrapper = mount(RunningQcOverviewStrip, {
      props: {
        overview: unavailableOverview,
        loading: false,
        canViewSchedule: true,
        canManageSchedule: false,
      },
    })
    mountedWrappers.push(wrapper)

    expect(wrapper.get('[data-testid="running-qc-task-status"]').text()).toContain('数据源不可用')
    const banner = wrapper.get('[data-testid="running-qc-source-unavailable-banner"]')
    expect(banner.text()).toContain('独立在院数据源不可用')
    expect(banner.text()).toContain('尚无已封存在院底册快照')

    const metricValues = wrapper
      .findAll('.running-qc-metric-card__value')
      .map((node) => node.text().trim())
    expect(metricValues.length).toBeGreaterThan(0)
    expect(metricValues.every((text) => text === '—')).toBe(true)
  })
})
