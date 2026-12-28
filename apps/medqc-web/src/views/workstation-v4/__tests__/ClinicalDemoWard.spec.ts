import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, ref } from 'vue'
import { ApiService } from '@/services/apiService'
import AiClinicalDocWorkspaceView from '../AiClinicalDocWorkspaceView.vue'
import {
  applyClinicalDemoWardContext,
  clearClinicalDemoWardContext,
  getClinicalDemoWardContext,
  getClinicalDemoWardHeadersForRequest,
  isUrlAllowedForClinicalDemoWard,
} from '@/utils/clinical-demo-ward'
import { clinicalSourceForRequest, resetClinicalSourceMode } from '@/utils/clinical-source'

const mockRouteQuery = ref<Record<string, string>>({})
const mockRouterPush = vi.fn((target: { path?: string; query?: Record<string, string> }) => {
  mockRouteQuery.value = target.query ? { ...target.query } : {}
  return Promise.resolve()
})

vi.mock('vue-router', () => ({
  useRoute: () => ({
    path: '/workstation-v5/ai-clinical-doc',
    get query() {
      return mockRouteQuery.value
    },
  }),
  useRouter: () => ({ push: mockRouterPush }),
}))

const mockFetchStatus = vi.fn()
const mockUpdateSession = vi.fn()
const mockAdvanceDay = vi.fn()
const mockResetDemo = vi.fn()

vi.mock('@/services/clinical-demo-ward-service', () => ({
  CLINICAL_DEMO_WARD_API_BASE: '/api/v1/clinical-demo-ward',
  fetchClinicalDemoWardStatus: (...args: unknown[]) => mockFetchStatus(...args),
  updateClinicalDemoWardSession: (...args: unknown[]) => mockUpdateSession(...args),
  advanceClinicalDemoWardDay: (...args: unknown[]) => mockAdvanceDay(...args),
  resetClinicalDemoWard: (...args: unknown[]) => mockResetDemo(...args),
  extractDemoWardErrorMessage: (err: unknown, fallback: string) =>
    (err as { response?: { data?: { detail?: { message?: string } } } })?.response?.data?.detail
      ?.message || fallback,
}))

vi.mock('@/api/clinicalSources', () => ({
  ensureClinicalSourceModeInitialized: vi.fn().mockResolvedValue(undefined),
}))

const mockFetchRoster = vi.fn()
const mockFetchTodos = vi.fn()

vi.mock('@/services/ward-assistant-service', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/services/ward-assistant-service')>()
  return {
    ...actual,
    fetchWardRoster: (...args: unknown[]) => mockFetchRoster(...args),
    fetchWardTodos: (...args: unknown[]) => mockFetchTodos(...args),
    markWardViewed: vi.fn().mockResolvedValue({ scope: 'global', last_viewed_at: '2026-04-04T09:30:00' }),
    updateWardPatientState: vi.fn().mockResolvedValue({}),
    createWardTodos: vi.fn().mockResolvedValue({ created: [] }),
    patchWardTodo: vi.fn().mockResolvedValue({}),
    deleteWardTodo: vi.fn().mockResolvedValue({ deleted: true }),
  }
})

vi.mock('@/services/mdt-material-service', () => ({
  listMdtVersions: vi.fn().mockResolvedValue([]),
  MdtPrepareError: class MdtPrepareError extends Error {},
}))

vi.mock('@/services/current-medical-record', () => ({
  loadCurrentMedicalRecord: vi.fn().mockResolvedValue({ documents: [] }),
}))

const StubPane = defineComponent({ template: '<div />' })

function makeDemoStatus(overrides: Record<string, unknown> = {}) {
  return {
    allowed: true,
    banner_text: '演示数据·仅供体验',
    active_session: {
      demo_mode: 'official',
      source_id: null,
      state_source_id: null,
      ward_id: '',
      demo_clock: '',
      active_milestone: null,
    },
    standard_wards: [
      {
        ward_id: 'demo_ward_surgery_a',
        ward_name: '普外科一病区 · 临床演示病区',
        department: '普外科',
        description: '合成演示病区',
        default_demo_clock: '2026-04-04T09:30:00',
        min_demo_clock: '2026-04-01T08:00:00',
        max_demo_clock: '2026-04-07T18:00:00',
        case_count: 5,
        timeline_milestones: [
          { demo_clock: '2026-04-04T09:30:00', day_label: '第4天 · 早查房', summary: 'Day 4' },
          { demo_clock: '2026-04-05T09:30:00', day_label: '第5天 · 新动态', summary: 'Day 5' },
        ],
      },
      {
        ward_id: 'demo_ward_medicine_b',
        ward_name: '呼吸与危重症医学科 · 临床演示病区',
        department: '呼吸与危重症医学科',
        description: '呼吸演示病区',
        default_demo_clock: '2026-04-04T09:30:00',
        min_demo_clock: '2026-04-02T08:00:00',
        max_demo_clock: '2026-04-06T18:00:00',
        case_count: 2,
        timeline_milestones: [],
      },
    ],
    historical_source: {
      available: false,
      reason_code: 'historical_demo_source_not_configured',
      message: '未配置独立脱敏历史病历演示源',
      wards: [],
    },
    ...overrides,
  }
}

function makeRosterResponse(sourceId = 'independent_cdm', count = 1) {
  return {
    scope_title: '测试病区',
    clinical_source_id: sourceId,
    window: 'since_last',
    window_start: null,
    window_end: '2026-04-04T09:30:00',
    last_viewed_at: null,
    data_updated_at: '2026-04-04T09:30:00',
    signal_status: 'ok',
    unavailable_sources: [],
    metric_availability: { new_report: true, new_consultation: true, new_critical: true, post_op: true },
    summary: {
      new_report_count: count,
      new_consultation_count: 0,
      new_critical_count: 0,
      post_op_count: 1,
      total_inpatients: count,
      starred_count: 0,
    },
    truncated: false,
    total_authorized: count,
    cap: 200,
    patients: Array.from({ length: count }).map((_, idx) => ({
      institute_id: 'DEMO_STD_INST_01',
      patient_id: `DEMO_STD_P00${idx + 1}`,
      visit_id: `DEMO_STD_V00${idx + 1}`,
      name: `演示患者${idx + 1}`,
      sex: '男',
      age: 58,
      department: '普外科',
      bed_no: `0${idx + 1}床`,
      diagnosis: '结石性胆囊炎',
      admission_date: '2026-04-01T08:00:00',
      admission_days: 4,
      post_op_days: 2,
      is_starred: false,
      is_priority: false,
      personal_memo: '',
      shift_handover_note: '',
      shift_included: false,
      shift_sort_order: 0,
      last_viewed_at: null,
      has_unread: false,
      new_report_count: 1,
      new_consultation_count: 0,
      new_critical_count: 0,
      late_sync_count: 0,
      latest_clinical_time: '2026-04-04T08:00:00',
      latest_sync_time: '2026-04-04T08:10:00',
      open_todo_count: 0,
    })),
  }
}

function mountWorkspace() {
  return mount(AiClinicalDocWorkspaceView, {
    global: {
      stubs: {
        ADrawer: StubPane,
        MqIcon: StubPane,
        MqIconTile: StubPane,
        HospitalLoading: StubPane,
        AiClinicalDocIcon: StubPane,
        AiClinicalDocPatientPicker: StubPane,
        WardAssistantRosterPane: StubPane,
        WardAssistantPatientWorkspace: StubPane,
        WardTodoBoardPane: StubPane,
        WardWorklistsPane: StubPane,
        DischargeRecordPanel: StubPane,
        WardRoundPanel: StubPane,
        MdtSetupModal: StubPane,
        MdtMaterialView: StubPane,
        QCRecordCompareWorkbench: StubPane,
      },
    },
  })
}

describe('临床演示病区前端隔离与交互闭环', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    mockRouteQuery.value = {}
    mockRouterPush.mockClear()
    mockFetchStatus.mockReset()
    mockUpdateSession.mockReset()
    mockAdvanceDay.mockReset()
    mockResetDemo.mockReset()
    mockFetchRoster.mockReset().mockResolvedValue(makeRosterResponse('independent_cdm', 1))
    mockFetchTodos.mockReset().mockResolvedValue({
      clinical_source_id: 'independent_cdm',
      items: [],
      counts: { open_all: 0, today: 0, overdue: 0, tomorrow: 0, done_recent: 0 },
    })
    resetClinicalSourceMode()
    clearClinicalDemoWardContext()
  })

  it('严格限制演示请求头仅用于 AI 临床文书接口，绝不透传至质控/统计/报表接口', () => {
    applyClinicalDemoWardContext({
      mode: 'standard',
      sourceId: 'demo_standard',
      wardId: 'demo_ward_surgery_a',
      demoClock: '2026-04-04T09:30:00',
    })

    expect(isUrlAllowedForClinicalDemoWard('/api/v1/ward-assistant/roster', 'GET')).toBe(true)
    expect(isUrlAllowedForClinicalDemoWard('/api/v1/discharge-records/prepare', 'POST')).toBe(true)
    expect(isUrlAllowedForClinicalDemoWard('/api/v1/mdt-materials/prepare', 'GET')).toBe(true)
    expect(isUrlAllowedForClinicalDemoWard('/api/v1/patient-panorama/v1', 'GET')).toBe(true)
    expect(isUrlAllowedForClinicalDemoWard('/api/medical-records/workstation', 'GET')).toBe(true)

    // 严禁透传至质控、评分、医院报表或任何写接口
    expect(isUrlAllowedForClinicalDemoWard('/api/v1/qc/sichuan/workspace/batch-jobs', 'POST')).toBe(false)
    expect(isUrlAllowedForClinicalDemoWard('/api/v1/quality-reports/record-quality', 'GET')).toBe(false)
    expect(isUrlAllowedForClinicalDemoWard('/api/v1/frontpage-qc/summary', 'GET')).toBe(false)
    expect(isUrlAllowedForClinicalDemoWard('/api/medical-records/workstation/qc-summary', 'POST')).toBe(false)

    expect(getClinicalDemoWardHeadersForRequest('/api/v1/ward-assistant/roster', 'GET')).toEqual({
      'X-Clinical-Source': 'demo_standard',
      'X-Demo-Ward-Id': 'demo_ward_surgery_a',
      'X-Demo-Clock': '2026-04-04T09:30:00',
    })
    expect(getClinicalDemoWardHeadersForRequest('/api/v1/qc/sichuan/workspace/batch-jobs', 'POST')).toBeNull()
    expect(clinicalSourceForRequest('/api/v1/ward-assistant/roster', 'GET')).toBe('demo_standard')
    expect(clinicalSourceForRequest('/api/v1/quality-reports/record-quality', 'GET')).not.toBe('demo_standard')

    resetClinicalSourceMode()
    expect(getClinicalDemoWardContext().mode).toBe('official')
  })

  it('无权限账号不展示演示入口，授权账号默认关闭并可进入/推进/重置/退出及卸载清理', async () => {
    mockFetchStatus.mockResolvedValueOnce(makeDemoStatus({ allowed: false }))
    const unauthWrapper = mountWorkspace()
    await flushPromises()
    expect(unauthWrapper.find('[data-testid="demo-ward-enter-btn"]').exists()).toBe(false)
    expect(unauthWrapper.find('[data-testid="clinical-demo-ward-bar"]').exists()).toBe(false)
    unauthWrapper.unmount()

    // 授权账号：默认关闭，仅显示进入按钮
    mockFetchStatus.mockResolvedValueOnce(makeDemoStatus({ allowed: true }))
    const wrapper = mountWorkspace()
    await flushPromises()
    expect(wrapper.find('[data-testid="demo-ward-enter-btn"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="clinical-demo-ward-bar"]').exists()).toBe(false)

    // 点击进入标准演示病区
    mockUpdateSession.mockResolvedValueOnce(
      makeDemoStatus({
        active_session: {
          demo_mode: 'standard',
          source_id: 'demo_standard',
          state_source_id: 'demo:standard:demo_ward_surgery_a',
          ward_id: 'demo_ward_surgery_a',
          demo_clock: '2026-04-04T09:30:00',
          active_milestone: { demo_clock: '2026-04-04T09:30:00', day_label: '第4天 · 早查房', summary: 'Day 4' },
        },
      }),
    )
    mockFetchRoster.mockResolvedValueOnce(makeRosterResponse('demo_standard', 4))
    await wrapper.find('[data-testid="demo-ward-enter-btn"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-testid="clinical-demo-ward-bar"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="demo-ward-persistent-badge"]').text()).toContain('演示数据·仅供体验')
    expect(getClinicalDemoWardContext()).toMatchObject({
      mode: 'standard',
      sourceId: 'demo_standard',
      wardId: 'demo_ward_surgery_a',
      demoClock: '2026-04-04T09:30:00',
    })

    // 点击进入下一天 (+1天)
    mockAdvanceDay.mockResolvedValueOnce(
      makeDemoStatus({
        active_session: {
          demo_mode: 'standard',
          source_id: 'demo_standard',
          state_source_id: 'demo:standard:demo_ward_surgery_a',
          ward_id: 'demo_ward_surgery_a',
          demo_clock: '2026-04-05T09:30:00',
          active_milestone: { demo_clock: '2026-04-05T09:30:00', day_label: '第5天 · 新动态', summary: 'Day 5' },
        },
      }),
    )
    await wrapper.find('[data-testid="demo-ward-advance-day-btn"]').trigger('click')
    await flushPromises()
    expect(getClinicalDemoWardContext().demoClock).toBe('2026-04-05T09:30:00')

    // 切换至不可用的历史病历演示源：明确报 fail-closed 错误，禁用重置并阻断刷新静默回退
    mockUpdateSession.mockRejectedValueOnce({
      response: {
        status: 503,
        data: { detail: { message: '未配置独立脱敏历史病历演示源，已阻止回退至正式库' } },
      },
    })
    await wrapper.find('[data-testid="demo-ward-mode-historical"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="demo-ward-source-error"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="demo-ward-source-error"]').text()).toContain('已阻止回退至正式库')
    expect((wrapper.find('[data-testid="demo-ward-reset-btn"]').element as HTMLButtonElement).disabled).toBe(true)

    // 点击「改用标准演示」恢复标准模式后再执行重置
    mockUpdateSession.mockResolvedValueOnce(
      makeDemoStatus({
        active_session: {
          demo_mode: 'standard',
          source_id: 'demo_standard',
          state_source_id: 'demo:standard:demo_ward_surgery_a',
          ward_id: 'demo_ward_surgery_a',
          demo_clock: '2026-04-05T09:30:00',
          active_milestone: { demo_clock: '2026-04-05T09:30:00', day_label: '第5天 · 新动态', summary: 'Day 5' },
        },
      }),
    )
    await wrapper.find('[data-testid="demo-ward-fallback-standard-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="demo-ward-source-error"]').exists()).toBe(false)

    // 重置演示场景
    mockResetDemo.mockResolvedValueOnce(
      makeDemoStatus({
        active_session: {
          demo_mode: 'standard',
          source_id: 'demo_standard',
          state_source_id: 'demo:standard:demo_ward_surgery_a',
          ward_id: 'demo_ward_surgery_a',
          demo_clock: '2026-04-04T09:30:00',
          active_milestone: { demo_clock: '2026-04-04T09:30:00', day_label: '第4天 · 早查房', summary: 'Day 4' },
        },
      }),
    )
    await wrapper.find('[data-testid="demo-ward-reset-btn"]').trigger('click')
    await flushPromises()
    expect(getClinicalDemoWardContext().demoClock).toBe('2026-04-04T09:30:00')

    // 离开 AI 临床文书路由（组件卸载）时立即清空演示上下文，防止泄漏到其他业务页面
    wrapper.unmount()
    expect(getClinicalDemoWardContext().mode).toBe('official')
  })

  it('R2 慢恢复与状态核验失败时严禁先请求或暴露正式患者，确认后才按目标模式加载', async () => {
    const { setClinicalSourceMode } = await import('@/utils/clinical-source')
    setClinicalSourceMode('fixed_donghua_cdm')

    // 1. 慢响应场景：状态未返回前零正式请求、零正式哨兵渲染
    let resolveStatus!: (val: unknown) => void
    mockFetchStatus.mockReturnValueOnce(new Promise((res) => { resolveStatus = res }))
    const officialFixture = makeRosterResponse('independent_cdm', 1)
    officialFixture.patients[0].name = 'SYNTHETIC_OFFICIAL_SENTINEL'
    mockFetchRoster.mockResolvedValueOnce(officialFixture)

    const slowWrapper = mountWorkspace()
    await flushPromises()
    expect(mockFetchRoster).toHaveBeenCalledTimes(0)
    expect(mockFetchTodos).toHaveBeenCalledTimes(0)
    expect(slowWrapper.text()).not.toContain('SYNTHETIC_OFFICIAL_SENTINEL')

    resolveStatus(
      makeDemoStatus({
        active_session: {
          demo_mode: 'standard',
          source_id: 'demo_standard',
          state_source_id: 'demo:standard:demo_ward_surgery_a',
          ward_id: 'demo_ward_surgery_a',
          demo_clock: '2026-04-04T09:30:00',
          active_milestone: { demo_clock: '2026-04-04T09:30:00', day_label: '第4天 · 早查房', summary: 'Day 4' },
        },
      }),
    )
    await flushPromises()
    expect(mockFetchRoster).toHaveBeenCalled()
    expect(mockFetchRoster.mock.calls.every((c) => c[0]?.clinical_source_id === 'demo_standard')).toBe(true)
    slowWrapper.unmount()

    // 2. 状态核验 500 失败场景：严禁自动读取正式患者，展示重试按钮；重试确认 official 后正常加载
    mockFetchRoster.mockClear()
    mockFetchTodos.mockClear()
    mockFetchStatus.mockRejectedValueOnce({ response: { status: 500, data: { detail: 'status_boom' } } })
    const errWrapper = mountWorkspace()
    await flushPromises()
    expect(mockFetchRoster).toHaveBeenCalledTimes(0)
    expect(mockFetchTodos).toHaveBeenCalledTimes(0)
    expect(errWrapper.find('[data-testid="demo-ward-status-error"]').exists()).toBe(true)

    mockFetchStatus.mockResolvedValueOnce(makeDemoStatus({ allowed: false }))
    await errWrapper.find('[data-testid="demo-ward-status-retry-btn"]').trigger('click')
    await flushPromises()
    expect(errWrapper.find('[data-testid="demo-ward-status-error"]').exists()).toBe(false)
    expect(mockFetchRoster).toHaveBeenCalledTimes(1)
    errWrapper.unmount()
  })

  it.each(['pending', '401', '403', '404', '503'] as const)(
    'R3 深链状态下 /status=%s 时点击在院患者侧栏/重选/病历均禁止发起正式患者请求',
    async (state) => {
      const { setClinicalSourceMode } = await import('@/utils/clinical-source')
      const rawSpy = vi.spyOn(ApiService, 'getRaw').mockResolvedValue({ data: { items: [], total: 0 } } as never)
      setClinicalSourceMode('fixed_donghua_cdm')
      mockRouteQuery.value = {
        tool: 'ward-round',
        institute_id: 'DEMO_STD_INST_01',
        patient_id: 'DEMO_STD_P001',
        visit_id: 'DEMO_STD_V001',
      }
      if (state === 'pending') {
        mockFetchStatus.mockReturnValueOnce(new Promise(() => {}))
      } else {
        mockFetchStatus.mockRejectedValueOnce({ response: { status: Number(state) } })
      }

      const wrapper = mountWorkspace()
      await flushPromises()
      const railBtn = wrapper.find('[data-testid="ai-doc-toggle-rail"]')
      expect(railBtn.exists()).toBe(true)
      expect((railBtn.element as HTMLButtonElement).disabled).toBe(true)
      await railBtn.trigger('click')
      const reselectBtn = wrapper.find('[data-testid="ai-doc-reselect-patient"]')
      expect((reselectBtn.element as HTMLButtonElement).disabled).toBe(true)
      const docsBtn = wrapper.find('[data-testid="ai-doc-view-documents"]')
      expect((docsBtn.element as HTMLButtonElement).disabled).toBe(true)
      await flushPromises()

      expect(rawSpy).toHaveBeenCalledTimes(0)
      expect(mockFetchRoster).toHaveBeenCalledTimes(0)
      if (state !== 'pending') {
        expect(wrapper.find('[data-testid="demo-ward-status-error"]').exists()).toBe(true)
      }
      wrapper.unmount()
      rawSpy.mockRestore()
    },
  )

  it('R3 深链状态下 /status 恢复演示模式后，在院患者侧栏仅请求 demo_standard 数据源', async () => {
    const { setClinicalSourceMode } = await import('@/utils/clinical-source')
    const rawSpy = vi.spyOn(ApiService, 'getRaw').mockResolvedValue({ data: { items: [], total: 0 } } as never)
    setClinicalSourceMode('fixed_donghua_cdm')
    mockRouteQuery.value = {
      tool: 'ward-round',
      institute_id: 'DEMO_STD_INST_01',
      patient_id: 'DEMO_STD_P001',
      visit_id: 'DEMO_STD_V001',
    }
    let resolveStatus!: (val: unknown) => void
    mockFetchStatus.mockReturnValueOnce(new Promise((res) => { resolveStatus = res }))

    const wrapper = mountWorkspace()
    await flushPromises()
    expect(rawSpy).toHaveBeenCalledTimes(0)

    resolveStatus(
      makeDemoStatus({
        active_session: {
          demo_mode: 'standard',
          source_id: 'demo_standard',
          state_source_id: 'demo:standard:demo_ward_surgery_a',
          ward_id: 'demo_ward_surgery_a',
          demo_clock: '2026-04-04T09:30:00',
          active_milestone: { demo_clock: '2026-04-04T09:30:00', day_label: '第4天 · 早查房', summary: 'Day 4' },
        },
      }),
    )
    await flushPromises()
    const railBtn = wrapper.find('[data-testid="ai-doc-toggle-rail"]')
    expect((railBtn.element as HTMLButtonElement).disabled).toBe(false)
    await railBtn.trigger('click')
    await flushPromises()

    expect(rawSpy).toHaveBeenCalled()
    expect(rawSpy.mock.calls.every((c) => (c[1] as Record<string, unknown>)?.source_id === 'demo_standard')).toBe(true)
    wrapper.unmount()
    rawSpy.mockRestore()
  })
})
